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
from dataclasses import dataclass
from threading import Lock

from fastapi import WebSocket, WebSocketDisconnect

from . import auth, cabinets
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
# The cabinet answers a log request from its control thread, between whatever
# else that thread is doing. Generous, because the alternative is no log at all.
LOG_REQUEST_TIMEOUT_SECONDS = 20.0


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
        self._heartbeat_chunks: dict[str, _HeartbeatChunks] = {}
        self._log_waiters: dict[str, list[asyncio.Future[str]]] = {}

    def status(self, cabinet_id: str) -> dict[str, bool]:
        with self._lock:
            return {
                "control_online": cabinet_id in self._cabinets,
                "control_operator": cabinet_id in self._operators,
            }

    def decorate(self, cabinet: dict) -> dict:
        """Merge live, non-persisted state onto a stored cabinet record."""
        cabinet_id = str(cabinet.get("cabinet_id") or "")
        return {**cabinet, **self.status(cabinet_id)}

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
                    is_log = message.startswith("L\n")
                    # `I2\n` was ITAIKO drum telemetry. Support is gone, but
                    # cabinets in the field still send it, so it is dropped
                    # here rather than falling through to the size check and
                    # closing the socket on an oversized frame.
                    if message.startswith("I2\n"):
                        continue
                    limit = MAX_MESSAGE_BYTES
                    if is_heartbeat:
                        limit = MAX_HEARTBEAT_BYTES
                    elif is_heartbeat_chunk:
                        limit = MAX_HEARTBEAT_CHUNK_BYTES
                    elif is_packages:
                        limit = MAX_PACKAGE_BYTES
                    if len(message.encode("utf-8")) > limit:
                        await websocket.close(code=1009, reason="Message too large")
                        break
                    if (
                        is_heartbeat
                        or is_heartbeat_chunk
                        or is_packages
                        or is_log
                        or message.startswith("T\n")
                    ):
                        frame = message[2:]
                        reported_id = next(
                            (
                                line[3:].strip()
                                for line in frame.splitlines()
                                if line.startswith("id=")
                            ),
                            "",
                        )
                        if reported_id != cabinet_id:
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
                            # Persistent cabinet frames are parsed and
                            # written off-loop.
                            await asyncio.to_thread(
                                cabinets.handle_frame, frame, is_heartbeat
                            )
                        await self._broadcast_status(cabinet_id)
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
