"""Live cabinet remote-control relay.

The connector never interprets game state. It validates browser messages and
relays one compact, authoritative input bitmask to the cabinet. The cabinet
owns edge generation and a dead-man timeout, so disconnects cannot leave a
button held.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
from dataclasses import dataclass
from threading import Lock

from fastapi import WebSocket, WebSocketDisconnect

from . import agents, auth, cabinets
from .config import settings


BUTTON_BITS = {
    "hit_side_left": 0,
    "hit_center_left": 1,
    "hit_center_right": 2,
    "hit_side_right": 3,
    "enter": 4,
    "service": 5,
    "test": 6,
    "coin": 7,
    "up": 8,
    "down": 9,
    "p2_hit_side_left": 10,
    "p2_hit_center_left": 11,
    "p2_hit_center_right": 12,
    "p2_hit_side_right": 13,
}
BUTTON_MASK = (1 << len(BUTTON_BITS)) - 1
MAX_MESSAGE_BYTES = 4096
# `H\n` heartbeats carry the cabinet's whole song inventory plus its config
# file. The cabinet builds them in a fixed 192 KiB buffer and refuses to send
# anything larger, so this only has to be a sane ceiling above that.
MAX_HEARTBEAT_BYTES = 256 * 1024
# `P\n` package-state slices come out of a 64 KiB cabinet buffer.
MAX_PACKAGE_BYTES = 96 * 1024
MAX_HEARTBEAT_CHUNK_BYTES = 8 * 1024
ITAIKO_OPERATION_TIMEOUT_SECONDS = 10.0
ITAIKO_SETTING_LIMITS = {
    **{key: 4095 for key in range(0, 4)},
    **{key: 1000 for key in range(4, 9)},
    9: 1,
    **{key: 4095 for key in range(10, 18)},
    46: 50,
}
ITAIKO_INPUT_STATES = {"disconnected", "starting", "ready", "error"}
ITAIKO_SETTINGS_STATES = {"unavailable", "idle", "reading", "saving", "error"}
# The cabinet answers a log request from its control thread, between whatever
# else that thread is doing. Generous, because the alternative is no log at all.
LOG_REQUEST_TIMEOUT_SECONDS = 20.0
# One drum per player. The cabinet numbers them in USB attach order and
# addresses them by that index; a cabinet with no ITAIKO drum simply never
# reports one, which is what hides the panel.
ITAIKO_MAX_DEVICES = 2


class ItaikoOperationFailed(RuntimeError):
    pass


class ItaikoOperationTimedOut(TimeoutError):
    pass


@dataclass
class _ItaikoOperation:
    operation_id: str
    command: str
    expected: dict[str, int]
    future: asyncio.Future[dict[str, object]]


@dataclass
class _HeartbeatChunks:
    stream: int
    total: int
    data: bytearray


def _token_ok(candidate: str) -> bool:
    expected = settings.api_token
    return not expected or hmac.compare_digest(candidate, expected)


class ControlHub:
    def __init__(self) -> None:
        self._lock = Lock()
        self._cabinets: dict[str, WebSocket] = {}
        self._operators: dict[str, WebSocket] = {}
        self._viewers: dict[str, set[WebSocket]] = {}
        self._itaiko: dict[str, dict[int, dict[str, object]]] = {}
        self._itaiko_operations: dict[tuple[str, int], _ItaikoOperation] = {}
        self._itaiko_operation_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self._heartbeat_chunks: dict[str, _HeartbeatChunks] = {}
        self._log_waiters: dict[str, list[asyncio.Future[str]]] = {}

    def status(self, cabinet_id: str) -> dict[str, bool]:
        with self._lock:
            return {
                "control_online": cabinet_id in self._cabinets,
                "control_operator": cabinet_id in self._operators,
            }

    def decorate(self, cabinet: dict) -> dict:
        """Merge live, non-persisted state onto a stored cabinet record.

        Agent presence rides along here so every endpoint and the status
        broadcast report it without each having to know about the agent hub.
        """
        cabinet_id = str(cabinet.get("cabinet_id") or "")
        with self._lock:
            drums = self._itaiko.get(cabinet_id, {})
            itaiko = [
                {"index": index, **drums[index]} for index in sorted(drums)
            ]
        return {
            **cabinet,
            **self.status(cabinet_id),
            **agents.hub.status(cabinet_id),
            "itaiko": itaiko,
        }

    async def _replace(
        self, table: dict[str, WebSocket], cabinet_id: str, websocket: WebSocket
    ) -> WebSocket | None:
        with self._lock:
            previous = table.get(cabinet_id)
            table[cabinet_id] = websocket
        if previous is not None and previous is not websocket:
            try:
                await previous.close(code=1012, reason="Connection replaced")
            except RuntimeError:
                pass
        return previous

    def _remove(
        self, table: dict[str, WebSocket], cabinet_id: str, websocket: WebSocket
    ) -> bool:
        """Drop this socket if it is still the registered one.

        Returns False when a newer connection already took the slot — the
        caller must not then announce the cabinet as offline, because it isn't.
        """
        with self._lock:
            if table.get(cabinet_id) is websocket:
                table.pop(cabinet_id, None)
                return True
        return False

    def _get(self, table: dict[str, WebSocket], cabinet_id: str) -> WebSocket | None:
        with self._lock:
            return table.get(cabinet_id)

    async def request_inventory(self, cabinet_id: str) -> bool:
        """Ask a cabinet to push a fresh `H` snapshot.

        The cabinet sends one unprompted on connect and whenever its library or
        config actually changes, so this is only for the cases the connector
        cannot infer — an operator opening a dashboard against state this
        process never saw. It is never called on a timer: the snapshot is
        ~100 KiB and the cabinet builds and sends it on the same thread that
        services remote input.
        """
        cabinet = self._get(self._cabinets, cabinet_id)
        if cabinet is None:
            return False
        try:
            await cabinet.send_text("R\n")
            return True
        except RuntimeError:
            self._remove(self._cabinets, cabinet_id, cabinet)
            return False

    async def request_log(self, cabinet_id: str) -> str | None:
        """Fetch the plugin's dbg_print ring from a cabinet.

        Cabinets on wifi cannot be reached with ProDG — the PS3 debug port is
        Ethernet-only — so this is the only way to see what the plugin did.
        The reply is the tail of the ring, which is where a failure is.
        """
        cabinet = self._get(self._cabinets, cabinet_id)
        if cabinet is None:
            return None
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        with self._lock:
            self._log_waiters.setdefault(cabinet_id, []).append(future)
        try:
            try:
                await cabinet.send_text("LOG\n")
            except (RuntimeError, WebSocketDisconnect, OSError):
                self._remove(self._cabinets, cabinet_id, cabinet)
                return None
            try:
                return await asyncio.wait_for(
                    asyncio.shield(future), timeout=LOG_REQUEST_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                return None
        finally:
            with self._lock:
                waiters = self._log_waiters.get(cabinet_id)
                if waiters is not None:
                    if future in waiters:
                        waiters.remove(future)
                    if not waiters:
                        self._log_waiters.pop(cabinet_id, None)

    def _deliver_log(self, cabinet_id: str, payload: str) -> None:
        with self._lock:
            waiters = list(self._log_waiters.get(cabinet_id, ()))
        for future in waiters:
            if not future.done():
                future.set_result(payload)

    async def request_exit(self, cabinet_id: str) -> bool:
        """Ask a cabinet to close the game.

        A PS3 title exits to XMB, but the drum is a DualShock, so an operator
        holding the remote controls can walk the cabinet back into the game
        from there. That round trip is what applies a downloaded plugin update
        — it is only read at launch — without a site visit.
        """
        cabinet = self._get(self._cabinets, cabinet_id)
        if cabinet is None:
            return False
        try:
            await cabinet.send_text("X\n")
            return True
        except RuntimeError:
            self._remove(self._cabinets, cabinet_id, cabinet)
            return False

    async def request_screenshot(self, cabinet_id: str) -> bool:
        """Ask the plugin to grab the current frame.

        This is the in-game route: webMAN refuses to capture while a game
        runs, but the plugin is inside that game and already draws overlays
        into the very surface being scanned out.
        """
        cabinet = self._get(self._cabinets, cabinet_id)
        if cabinet is None:
            return False
        try:
            await cabinet.send_text("G\n")
            return True
        except RuntimeError:
            self._remove(self._cabinets, cabinet_id, cabinet)
            return False

    @staticmethod
    def validate_itaiko_device(index: object) -> int:
        try:
            device = int(index)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid drum index") from exc
        if device < 0 or device >= ITAIKO_MAX_DEVICES:
            raise ValueError("Invalid drum index")
        return device

    def _itaiko_operation_lock(self, cabinet_id: str, device: int) -> asyncio.Lock:
        key = (cabinet_id, device)
        with self._lock:
            return self._itaiko_operation_locks.setdefault(key, asyncio.Lock())

    async def _request_itaiko_operation(
        self,
        cabinet_id: str,
        device: int,
        verb: str,
        pairs: str = "",
        expected: dict[str, int] | None = None,
    ) -> dict[str, object] | None:
        if self._get(self._cabinets, cabinet_id) is None:
            return None

        key = (cabinet_id, device)
        async with self._itaiko_operation_lock(cabinet_id, device):
            cabinet = self._get(self._cabinets, cabinet_id)
            if cabinet is None:
                return None

            operation_id = secrets.token_hex(8)
            suffix = f" {pairs}" if pairs else ""
            command = f"I2 {verb} {operation_id} {device}{suffix}\n"
            future: asyncio.Future[dict[str, object]] = (
                asyncio.get_running_loop().create_future()
            )
            operation = _ItaikoOperation(
                operation_id, command, expected or {}, future
            )
            with self._lock:
                self._itaiko_operations[key] = operation

            try:
                try:
                    await cabinet.send_text(command)
                except (RuntimeError, WebSocketDisconnect, OSError):
                    # Keep the operation alive. A reconnect sends the same
                    # idempotent command again and the mod replays its result.
                    self._remove(self._cabinets, cabinet_id, cabinet)
                try:
                    return await asyncio.wait_for(
                        asyncio.shield(future),
                        timeout=ITAIKO_OPERATION_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError as exc:
                    raise ItaikoOperationTimedOut(
                        "The cabinet did not finish the ITAIKO operation"
                    ) from exc
            finally:
                with self._lock:
                    if self._itaiko_operations.get(key) is operation:
                        self._itaiko_operations.pop(key, None)

    async def _resend_itaiko_operations(
        self, cabinet_id: str, websocket: WebSocket
    ) -> None:
        with self._lock:
            commands = [
                operation.command
                for (pending_cabinet, _), operation in self._itaiko_operations.items()
                if pending_cabinet == cabinet_id and not operation.future.done()
            ]
        for command in commands:
            await websocket.send_text(command)

    async def request_itaiko_read(
        self, cabinet_id: str, index: object
    ) -> dict[str, object] | None:
        device = self.validate_itaiko_device(index)
        return await self._request_itaiko_operation(cabinet_id, device, "READ")

    @staticmethod
    def validate_itaiko_settings(settings_value: object) -> dict[int, int]:
        if not isinstance(settings_value, dict) or not settings_value:
            raise ValueError("At least one ITAIKO setting is required")
        normalized: dict[int, int] = {}
        for raw_key, raw_value in settings_value.items():
            try:
                key = int(raw_key)
            except (TypeError, ValueError) as exc:
                raise ValueError("ITAIKO settings must be integers") from exc
            if str(key) != str(raw_key):
                raise ValueError(f"Invalid ITAIKO setting key: {raw_key}")
            if isinstance(raw_value, bool):
                raise ValueError("ITAIKO settings must be integers")
            if isinstance(raw_value, int):
                value = raw_value
            elif isinstance(raw_value, str) and raw_value.isdigit():
                value = int(raw_value)
            else:
                raise ValueError("ITAIKO settings must be integers")
            maximum = ITAIKO_SETTING_LIMITS.get(key)
            if maximum is None:
                raise ValueError(f"ITAIKO setting {key} is not remotely configurable")
            if value < 0 or value > maximum:
                raise ValueError(
                    f"ITAIKO setting {key} must be between 0 and {maximum}"
                )
            normalized[key] = value
        return normalized

    async def request_itaiko_settings(
        self, cabinet_id: str, index: object, settings_value: object
    ) -> dict[str, object] | None:
        device = self.validate_itaiko_device(index)
        normalized = self.validate_itaiko_settings(settings_value)
        pairs = " ".join(f"{key}:{normalized[key]}" for key in sorted(normalized))
        expected = {str(key): value for key, value in normalized.items()}
        return await self._request_itaiko_operation(
            cabinet_id, device, "WRITE", pairs, expected
        )

    @staticmethod
    def _parse_itaiko_frame(frame: str) -> tuple[str, int, dict[str, object]]:
        fields: dict[str, str] = {}
        for line in frame.splitlines():
            if "=" not in line:
                raise ValueError("Malformed ITAIKO status")
            key, value = line.split("=", 1)
            if key in fields:
                raise ValueError("Duplicate ITAIKO status field")
            fields[key] = value.strip()
        input_state = fields.get("input", "")
        settings_state = fields.get("settings_state", "")
        if input_state not in ITAIKO_INPUT_STATES:
            raise ValueError("Invalid ITAIKO input state")
        if settings_state not in ITAIKO_SETTINGS_STATES:
            raise ValueError("Invalid ITAIKO settings state")
        device = ControlHub.validate_itaiko_device(fields.get("dev"))
        version = fields.get("version", "")
        edition = fields.get("edition", "")
        # Which player the drum is wired to: identical drums are
        # indistinguishable over USB, so the firmware reports its USB mode.
        mode = fields.get("mode", "")
        operation_id = fields.get("request", "")
        code = fields.get("code", "")
        error = fields.get("error", "")
        if any(len(value) > 160 for value in (version, edition, mode, error)):
            raise ValueError("ITAIKO status field is too long")
        if len(operation_id) > 32 or any(
            not (char.isalnum() or char in "-_") for char in operation_id
        ):
            raise ValueError("Invalid ITAIKO operation id")
        if len(code) > 32 or any(
            not (char.isalnum() or char == "_") for char in code
        ):
            raise ValueError("Invalid ITAIKO result code")
        raw_settings: dict[str, int] = {}
        settings_line = fields.get("values", "")
        if settings_line:
            seen: set[int] = set()
            for token in settings_line.split():
                if ":" not in token:
                    continue
                raw_key, raw_value = token.split(":", 1)
                if not raw_key.isdigit() or not raw_value.isdigit():
                    continue
                key = int(raw_key)
                value = int(raw_value)
                maximum = ITAIKO_SETTING_LIMITS.get(key)
                # Inbound reports are observational. A value configured by a
                # newer firmware or another tool must not take down the whole
                # cabinet control channel; simply omit values this UI cannot
                # safely write back.
                if maximum is None or key in seen or value > maximum:
                    continue
                seen.add(key)
                raw_settings[str(key)] = value
        return fields.get("id", ""), device, {
            "input_state": input_state,
            "settings_state": settings_state,
            "version": version,
            "edition": edition,
            "mode": mode,
            "settings": raw_settings,
            "error": error,
            "operation_id": operation_id,
            "code": code,
        }

    def _complete_itaiko_operation(
        self, cabinet_id: str, device: int, status: dict[str, object]
    ) -> None:
        operation_id = str(status.get("operation_id") or "")
        if not operation_id:
            return
        key = (cabinet_id, device)
        with self._lock:
            operation = self._itaiko_operations.get(key)
        if (
            operation is None
            or operation.operation_id != operation_id
            or operation.future.done()
        ):
            return

        code = str(status.get("code") or "")
        if code in {"accepted", "attached", "snapshot", "usb_ready", "input_ready"}:
            return
        if code == "ok":
            reported = status.get("settings")
            if not isinstance(reported, dict):
                reported = {}
            mismatches = [
                key
                for key, value in operation.expected.items()
                if reported.get(key) != value
            ]
            if mismatches:
                operation.future.set_exception(
                    ItaikoOperationFailed(
                        "The drum did not confirm the saved settings: "
                        + ", ".join(mismatches)
                    )
                )
            else:
                operation.future.set_result(status)
            return
        message = str(status.get("error") or "")
        if not message:
            message = "The ITAIKO settings operation failed"
        operation.future.set_exception(ItaikoOperationFailed(message))

    def _set_itaiko(
        self, cabinet_id: str, index: int, value: dict[str, object]
    ) -> bool:
        with self._lock:
            operation = self._itaiko_operations.get((cabinet_id, index))
            reported_operation = str(value.get("operation_id") or "")
            if (
                operation is not None
                and reported_operation
                and reported_operation != operation.operation_id
            ):
                # A completion delayed by reconnect must not replace the
                # visible busy state of the newer transaction.
                return False
            drums = self._itaiko.setdefault(cabinet_id, {})
            # An unplugged drum leaves the panel rather than sitting there
            # greyed out: cabinets without ITAIKO hardware show nothing.
            if value["input_state"] == "disconnected":
                drums.pop(index, None)
            else:
                drums[index] = value
            return True

    def _take_heartbeat_chunk(self, cabinet_id: str, frame: str) -> str | None:
        header, separator, payload = frame.partition("\n\n")
        if not separator:
            raise ValueError("Malformed heartbeat chunk")
        fields: dict[str, str] = {}
        for line in header.splitlines():
            if "=" not in line:
                raise ValueError("Malformed heartbeat chunk")
            key, value = line.split("=", 1)
            if key in fields:
                raise ValueError("Duplicate heartbeat chunk field")
            fields[key] = value
        if fields.get("id") != cabinet_id:
            raise ValueError("Cabinet ID mismatch")
        try:
            stream = int(fields["stream"])
            offset = int(fields["offset"])
            total = int(fields["total"])
        except (KeyError, ValueError) as exc:
            raise ValueError("Malformed heartbeat chunk position") from exc
        if fields.get("encoding") != "hex" or len(payload) % 2:
            raise ValueError("Unsupported heartbeat chunk encoding")
        try:
            chunk = bytes.fromhex(payload)
        except ValueError as exc:
            raise ValueError("Malformed heartbeat chunk payload") from exc
        if stream < 0 or offset < 0 or total <= 0 or total > MAX_HEARTBEAT_BYTES:
            raise ValueError("Invalid heartbeat chunk bounds")
        with self._lock:
            assembly = self._heartbeat_chunks.get(cabinet_id)
            if assembly is None or assembly.stream != stream:
                if offset != 0:
                    raise ValueError("Heartbeat chunk stream starts out of order")
                assembly = _HeartbeatChunks(stream, total, bytearray())
                self._heartbeat_chunks[cabinet_id] = assembly
            if assembly.total != total or offset != len(assembly.data):
                raise ValueError("Heartbeat chunks arrived out of order")
            if len(assembly.data) + len(chunk) > total:
                raise ValueError("Heartbeat chunk exceeds declared size")
            assembly.data.extend(chunk)
            if len(assembly.data) != total:
                return None
            self._heartbeat_chunks.pop(cabinet_id, None)
            complete = bytes(assembly.data)
        try:
            message = complete.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Heartbeat is not UTF-8") from exc
        if not message.startswith("H\n"):
            raise ValueError("Chunked message is not a heartbeat")
        return message

    async def _operator_status(self, cabinet_id: str, online: bool) -> None:
        operator = self._get(self._operators, cabinet_id)
        if operator is None:
            return
        try:
            await operator.send_json({"type": "cabinet", "online": online})
        except RuntimeError:
            pass

    async def _broadcast_status(self, cabinet_id: str) -> None:
        # Reads and parses the cabinet file, which on a full library is a few
        # hundred KB of JSON — keep it off the loop thread.
        cab = await asyncio.to_thread(cabinets.load, cabinet_id)
        if cab is None:
            return
        with self._lock:
            viewers = list(self._viewers.get(cabinet_id, set()))
        dead: list[WebSocket] = []
        payload = {"type": "status", "cabinet": self.decorate(cab)}
        for viewer in viewers:
            try:
                await viewer.send_json(payload)
            except RuntimeError:
                dead.append(viewer)
        if dead:
            with self._lock:
                current = self._viewers.get(cabinet_id)
                if current is not None:
                    current.difference_update(dead)
                    if not current:
                        self._viewers.pop(cabinet_id, None)

    async def cabinet(self, websocket: WebSocket, cabinet_id: str) -> None:
        token = websocket.headers.get("authorization", "")
        if token.startswith("Bearer "):
            token = token[7:]
        if not cabinet_id or not _token_ok(token):
            await websocket.close(code=4401, reason="Unauthorized")
            return

        await websocket.accept()
        await self._replace(self._cabinets, cabinet_id, websocket)
        await websocket.send_text("READY\n")
        await self._resend_itaiko_operations(cabinet_id, websocket)
        await self._operator_status(cabinet_id, True)
        last_command = ""
        try:
            while True:
                try:
                    message = await asyncio.wait_for(
                        websocket.receive_text(), timeout=0.25
                    )
                    if self._get(self._cabinets, cabinet_id) is not websocket:
                        break
                    # `H\n` is the full heartbeat (inventory + config); `P\n` is
                    # an advisory per-song package-state slice; `T\n` is compact
                    # operation telemetry. Same grammar, same handler, different
                    # size budgets, and only `H` may replace the inventory.
                    is_heartbeat = message.startswith("H\n")
                    is_heartbeat_chunk = message.startswith("B\n")
                    is_packages = message.startswith("P\n")
                    is_itaiko = message.startswith("I2\n")
                    is_log = message.startswith("L\n")
                    limit = MAX_MESSAGE_BYTES
                    if is_heartbeat:
                        limit = MAX_HEARTBEAT_BYTES
                    elif is_heartbeat_chunk:
                        limit = MAX_HEARTBEAT_CHUNK_BYTES
                    elif is_packages:
                        limit = MAX_PACKAGE_BYTES
                    if len(message.encode("utf-8")) > limit:
                        if is_itaiko:
                            # Optional drum telemetry must not be able to tear
                            # down remote control for the entire cabinet.
                            continue
                        await websocket.close(code=1009, reason="Message too large")
                        break
                    if (
                        is_heartbeat
                        or is_heartbeat_chunk
                        or is_packages
                        or is_itaiko
                        or is_log
                        or message.startswith("T\n")
                    ):
                        frame = message[3:] if is_itaiko else message[2:]
                        reported_id = next(
                            (
                                line[3:].strip()
                                for line in frame.splitlines()
                                if line.startswith("id=")
                            ),
                            "",
                        )
                        if reported_id != cabinet_id:
                            if is_itaiko:
                                continue
                            await websocket.close(
                                code=1008, reason="Cabinet ID mismatch"
                            )
                            break
                        if is_heartbeat_chunk:
                            try:
                                complete = self._take_heartbeat_chunk(
                                    cabinet_id, frame
                                )
                            except ValueError:
                                await websocket.close(
                                    code=1008, reason="Invalid heartbeat chunk"
                                )
                                break
                            if complete is None:
                                continue
                            await asyncio.to_thread(
                                cabinets.handle_frame, complete[2:], True
                            )
                        elif is_itaiko:
                            try:
                                _, device, itaiko = self._parse_itaiko_frame(
                                    frame
                                )
                            except ValueError:
                                # ITAIKO is an optional peripheral and its
                                # firmware evolves independently. A bad drum
                                # report must never tear down cabinet control.
                                continue
                            if not self._set_itaiko(cabinet_id, device, itaiko):
                                continue
                        elif is_log:
                            # Diagnostic only: hand it to whoever asked and go
                            # straight back to receiving. Nothing persists it,
                            # so a log frame can never disturb cabinet state.
                            _, _, payload = frame.partition("\n\n")
                            self._deliver_log(cabinet_id, payload)
                            continue
                        else:
                            if is_heartbeat:
                                with self._lock:
                                    self._heartbeat_chunks.pop(cabinet_id, None)
                            # Persistent cabinet frames are parsed and written
                            # off-loop; live ITAIKO state stays in memory.
                            await asyncio.to_thread(
                                cabinets.handle_frame, frame, is_heartbeat
                            )
                        await self._broadcast_status(cabinet_id)
                        if is_itaiko:
                            # Make the status visible to event subscribers
                            # before the HTTP request is allowed to resolve.
                            self._complete_itaiko_operation(
                                cabinet_id, device, itaiko
                            )
                except asyncio.TimeoutError:
                    pass

                command = await asyncio.to_thread(cabinets.command_for, cabinet_id)
                if command != last_command:
                    await websocket.send_text("M\n" + command)
                    last_command = command
        except WebSocketDisconnect:
            pass
        finally:
            # A cabinet that reconnects registers its new socket before this
            # one finishes tearing down. Announcing offline unconditionally
            # here overwrote the new connection's online notice, leaving the
            # operator view stuck at "Cabinet offline" while frames flowed.
            if self._remove(self._cabinets, cabinet_id, websocket):
                # Keep last-known drum state through transport loss. USB did
                # not disconnect merely because the WAN did, and READY makes
                # the mod re-announce authoritative state after reconnect.
                with self._lock:
                    self._heartbeat_chunks.pop(cabinet_id, None)
                await self._operator_status(cabinet_id, False)
                await self._broadcast_status(cabinet_id)

    async def viewer(self, websocket: WebSocket, cabinet_id: str) -> None:
        if not cabinet_id:
            await websocket.close(code=4400, reason="Cabinet ID required")
            return
        await websocket.accept()
        with self._lock:
            self._viewers.setdefault(cabinet_id, set()).add(websocket)
        await self._broadcast_status(cabinet_id)
        # An operator is now looking at this cabinet: make sure what they see
        # is current rather than whatever the last change event left behind.
        cab = cabinets.load(cabinet_id)
        if cab is None or not cab["have"]:
            await self.request_inventory(cabinet_id)
        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            with self._lock:
                viewers = self._viewers.get(cabinet_id)
                if viewers is not None:
                    viewers.discard(websocket)
                    if not viewers:
                        self._viewers.pop(cabinet_id, None)

    @staticmethod
    def _parse_state(message: str) -> tuple[int, int]:
        if len(message.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise ValueError("Message too large")
        data = json.loads(message)
        if not isinstance(data, dict) or data.get("type") != "state":
            raise ValueError("Expected a state message")
        seq = int(data.get("seq", 0))
        if seq <= 0 or seq > 0x7FFFFFFF:
            raise ValueError("Invalid sequence")
        buttons = data.get("buttons", [])
        if not isinstance(buttons, list) or len(buttons) > len(BUTTON_BITS):
            raise ValueError("Invalid buttons")
        mask = 0
        for button in buttons:
            bit = BUTTON_BITS.get(str(button))
            if bit is None:
                raise ValueError(f"Unknown button: {button}")
            mask |= 1 << bit
        return seq, mask & BUTTON_MASK

    async def operator(self, websocket: WebSocket, cabinet_id: str) -> None:
        if not cabinet_id or not auth.websocket_authorized(websocket):
            await websocket.close(code=4401, reason="Unauthorized")
            return

        await websocket.accept()
        await self._replace(self._operators, cabinet_id, websocket)
        cabinet = self._get(self._cabinets, cabinet_id)
        await websocket.send_json(
            {"type": "cabinet", "online": cabinet is not None}
        )
        last_seq = 0
        try:
            while True:
                message = await websocket.receive_text()
                try:
                    seq, mask = self._parse_state(message)
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    await websocket.send_json({"type": "error", "message": str(exc)})
                    continue
                if seq <= last_seq:
                    continue
                last_seq = seq
                cabinet = self._get(self._cabinets, cabinet_id)
                if cabinet is None:
                    await websocket.send_json(
                        {"type": "cabinet", "online": False}
                    )
                    continue
                try:
                    await cabinet.send_text(f"S {seq} {mask:08x}\n")
                except RuntimeError:
                    self._remove(self._cabinets, cabinet_id, cabinet)
                    await websocket.send_json(
                        {"type": "cabinet", "online": False}
                    )
        except WebSocketDisconnect:
            pass
        finally:
            self._remove(self._operators, cabinet_id, websocket)
            cabinet = self._get(self._cabinets, cabinet_id)
            if cabinet is not None:
                try:
                    await cabinet.send_text("CLEAR\n")
                except RuntimeError:
                    self._remove(self._cabinets, cabinet_id, cabinet)


hub = ControlHub()
