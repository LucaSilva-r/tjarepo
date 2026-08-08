"""Standalone VSH-agent channel.

The Zucchini plugin dies with the game, so it cannot act during the gap that
matters most — after a title exits and before the next one starts. The agent is
a separate VSH plugin, which is therefore up whenever the console is.

Current agents keep an authenticated WSS connection to this module. During a
safe staged rollout, old configurations continue to long-poll the dedicated
HTTP listener and TLS-enabled agents fall back to HTTPS polling with their
configured certificate policy if a WebSocket upgrade is unavailable. Commands
are webMAN web-command paths,
executed on-console by webMAN's own handler. Agent-native verbs also report
installed HDD games, configure autoboot, launch a selected directory through
game_ext_plugin, and carry an explicitly enabled DEX debug stream.
"""

from __future__ import annotations

import asyncio
import html
import re
import time
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote, unquote

# How long a poll is held open before answering with an empty body. Long
# enough that an idle cabinet is nearly silent, short enough that the agent's
# own receive timeout never fires first.
POLL_HOLD_SECONDS = 25
# An agent that has not sent a WSS status frame or polled within this window is
# treated as gone. This tolerates two missed legacy polls or three WSS frames.
PRESENCE_SECONDS = POLL_HOLD_SECONDS * 2 + 10
MAX_INSTALLED_GAMES = 256
MAX_DIR_ENTRIES = 4096
# One pulled file. Matches ZU_FS_GET_MAX in the agent.
MAX_PULL_BYTES = 64 * 1024 * 1024

@dataclass(frozen=True)
class PushTarget:
    magic: bytes | None
    min_bytes: int
    max_bytes: int


# The only files the connector may replace on a cabinet. This mirrors
# g_push_targets in the agent,
# which is where the destination paths actually live — the connector never
# sends a path, only one of these names.
#
# Destination paths stay agent-owned so the connector can never turn a file
# upload into an arbitrary console write. The agent config is intentionally a
# separate kind from the Taiko config: it controls this channel itself, so the
# UI can give it a correspondingly strong warning.
PUSH_KINDS: dict[str, PushTarget] = {
    "agent": PushTarget(b"SCE\0", 1, 32 * 1024 * 1024),
    "mod": PushTarget(b"SCE\0", 1, 32 * 1024 * 1024),
    "config": PushTarget(None, 1, 32 * 1024 * 1024),
    "agent_config": PushTarget(None, 1, 32 * 1024 * 1024),
    # Firmware validity is authoritative only when the PS3 updater parses it.
    "firmware": PushTarget(None, 1, 512 * 1024 * 1024),
}
DEFAULT_SENSORS = {"cpu_temp": 0, "rsx_temp": 0, "fan_percent": 0}
MAX_HEALTH_BYTES = 64 * 1024
# What the operator sees when the parser found nothing it recognised.
MAX_HEALTH_TEXT = 2000

_BREAK = re.compile(r"(?i)<\s*(br|hr|/tr|/div|/h1|/h2|/p|/font|/table)[^>]*>")
_TAG = re.compile(r"<[^>]*>")
_BLANK = re.compile(r"\n{2,}")


@dataclass(frozen=True)
class StreamFrame:
    kind: Literal["text", "bytes"]
    payload: str | bytes


@dataclass
class AgentStream:
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[StreamFrame]
    token: object


def validate_game_directory(directory: str) -> str:
    """Validate one direct child name below /dev_hdd0/game."""
    if (
        not directory
        or len(directory.encode("utf-8")) >= 64
        or directory in {".", ".."}
        or any(ord(c) < 0x20 or c in "/\\" or ord(c) == 0x7F for c in directory)
    ):
        raise ValueError("Invalid installed-game directory")
    return directory


def _game_directory(value: str) -> str:
    return validate_game_directory(unquote(value))


def parse_games_report(body: bytes) -> dict[str, object]:
    """Parse the VSH agent's percent-escaped installed-game report.

    The format is deliberately line-oriented so the PS3 needs no JSON writer:

      version=1
      autoboot=<escaped directory>
      delay=15
      game<TAB>dir<TAB>title_id<TAB>title<TAB>version<TAB>has_icon
    """
    if not body or len(body) > 64 * 1024:
        raise ValueError("Bad installed-game report size")
    text = body.decode("utf-8", errors="strict")
    protocol = 0
    autoboot = ""
    delay = 15
    games: list[dict[str, object]] = []
    seen: set[str] = set()

    for raw in text.splitlines():
        if raw.startswith("version="):
            protocol = int(raw.removeprefix("version=") or "0")
        elif raw.startswith("autoboot="):
            encoded = raw.removeprefix("autoboot=")
            autoboot = _game_directory(encoded) if encoded else ""
        elif raw.startswith("delay="):
            delay = max(0, min(600, int(raw.removeprefix("delay=") or "15")))
        elif raw.startswith("game\t"):
            fields = raw.split("\t")
            if len(fields) != 6 or len(games) >= MAX_INSTALLED_GAMES:
                raise ValueError("Malformed installed-game entry")
            directory = _game_directory(fields[1])
            if directory in seen:
                continue
            seen.add(directory)
            title_id = unquote(fields[2])[:32]
            title = unquote(fields[3])[:256]
            game_version = unquote(fields[4])[:32]
            if not title_id or not title:
                raise ValueError("Installed-game entry lacks title metadata")
            games.append(
                {
                    "directory": directory,
                    "title_id": title_id,
                    "title": title,
                    "version": game_version,
                    "has_icon": fields[5] == "1",
                }
            )

    if protocol != 1:
        raise ValueError("Unsupported installed-game report version")
    games.sort(key=lambda game: (str(game["title"]).casefold(), str(game["directory"])))
    return {
        "installed_games": games,
        "autoboot_dir": autoboot,
        "autoboot_delay": delay,
    }


def validate_console_path(path: str) -> str:
    """One absolute path on the console, as the agent will accept it.

    Read-side only; the write side never takes a path. `..` is refused rather
    than resolved, which also rejects a legitimate name containing two dots in
    a row — nothing on a PS3 is named that way, and the agent applies the same
    rule, so agreeing with it is worth more than the extra reach.
    """
    if (
        not path.startswith("/")
        or len(path.encode("utf-8")) >= 448
        or ".." in path
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in path)
    ):
        raise ValueError("Invalid console path")
    return path


def list_command(path: str) -> str:
    return "ls\t" + quote(validate_console_path(path), safe="")


def fetch_command(path: str) -> str:
    return "get\t" + quote(validate_console_path(path), safe="")


def push_command(kind: str) -> str:
    if kind not in PUSH_KINDS:
        raise ValueError("Unknown push target")
    return "put\t" + kind


def parse_dir_report(body: bytes) -> dict[str, object]:
    """Parse the agent's escaped directory listing.

    Line-oriented like the installed-game report, and for the same reason:
    the console has no JSON writer.

      version=1
      path=<escaped>
      d|f<TAB>name<TAB>size<TAB>mtime
      error=1 / truncated=1
    """
    if not body or len(body) > 64 * 1024:
        raise ValueError("Bad directory listing size")
    text = body.decode("utf-8", errors="strict")
    protocol = 0
    path = ""
    failed = False
    truncated = False
    entries: list[dict[str, object]] = []

    for raw in text.splitlines():
        if raw.startswith("version="):
            protocol = int(raw.removeprefix("version=") or "0")
        elif raw.startswith("path="):
            path = unquote(raw.removeprefix("path="))
        elif raw == "error=1":
            failed = True
        elif raw == "truncated=1":
            truncated = True
        elif raw[:2] in ("d\t", "f\t"):
            fields = raw.split("\t")
            if len(fields) != 4 or len(entries) >= MAX_DIR_ENTRIES:
                raise ValueError("Malformed directory entry")
            name = unquote(fields[1])[:256]
            if not name or "/" in name:
                raise ValueError("Malformed directory entry")
            entries.append(
                {
                    "name": name,
                    "directory": fields[0] == "d",
                    "size": int(fields[2] or 0),
                    "mtime": int(fields[3] or 0),
                }
            )

    if protocol != 1:
        raise ValueError("Unsupported directory listing version")
    entries.sort(key=lambda entry: (not entry["directory"], str(entry["name"]).casefold()))
    return {"path": path, "entries": entries, "error": failed, "truncated": truncated}


def health_text(body: bytes) -> str:
    """webMAN's console-info page as plain lines.

    The agent forwards the page unparsed: it is C in VSH with no string
    library worth the name, and webMAN already read every figure on it —
    including the ones behind syscalls lv2 gates, which the agent cannot get
    on its own. Undoing the markup here costs three regexes.
    """
    if len(body) > MAX_HEALTH_BYTES:
        raise ValueError("Console info page too large")
    text = html.unescape(_TAG.sub("", _BREAK.sub("\n", body.decode("utf-8", errors="replace"))))
    text = "\n".join(line.strip() for line in text.replace("\xa0", " ").splitlines())
    return _BLANK.sub("\n", text).strip()


def _number(pattern: str, text: str, group: int = 1) -> int:
    found = re.search(pattern, text, re.IGNORECASE)
    if not found:
        return 0
    try:
        return int(found.group(group).replace(",", "").replace(".", ""))
    except ValueError:
        return 0


def _phrase(pattern: str, text: str) -> str:
    found = re.search(pattern, text, re.IGNORECASE)
    return found.group(1).strip()[:64] if found else ""


def parse_health(body: bytes) -> dict[str, object]:
    """Pull the figures worth a dashboard out of webMAN's info page.

    Every field is optional. Editions differ, several labels are translated,
    and overclocking figures only exist on builds compiled with it — so this
    anchors on the numbers and their units rather than on webMAN's wording,
    and keeps the stripped text so an operator can read whatever was missed.
    """
    text = health_text(body)
    return {
        "cpu_temp": _number(r"CPU:\s*(\d{1,3})\s*°?\s*C", text),
        "rsx_temp": _number(r"RSX:\s*(\d{1,3})\s*°?\s*C", text),
        "max_temp": _number(r"MAX:\s*(\d{1,3})\s*°?\s*C", text),
        # The fan label is localised; the raw 8-bit value beside it is not.
        "fan_percent": _number(r"(\d{1,3})\s*%\s*\(0x[0-9A-F]{1,2}\)", text),
        "mem_kb": _number(r"MEM:\s*([\d,]+)\s*KB", text),
        "gpu_mhz": _number(r"GPU:\s*([\d,]+)\s*Mhz", text),
        "vram_mhz": _number(r"VRAM:\s*([\d,]+)\s*Mhz", text),
        "hdd_free": _phrase(r"HDD:\s*([^\n]+)", text),
        "firmware": _phrase(r"Firmware:\s*([^\n]+)", text),
        # "206d 23:34:09 • 4,649 ON • 4,627 OFF (22)" — lifetime, not uptime.
        "runtime": _phrase(r"([\d,]+d\s+[\d:]+\s*•[^\n]*ON[^\n]*)", text),
        "power_ons": _number(r"([\d,]+)\s*ON\b", text),
        "text": text[:MAX_HEALTH_TEXT],
        "updated_at": int(time.time()),
    }


def launch_command(directory: str) -> str:
    return "launch\t" + quote(validate_game_directory(directory), safe="")


def autoboot_command(directory: str, delay: int) -> str:
    encoded = quote(validate_game_directory(directory), safe="") if directory else ""
    return f"autoboot\t{encoded}\t{max(0, min(600, int(delay)))}"


def parse_sensor(value: str, ceiling: int) -> int:
    """One poll-carried reading, or 0 when absent or implausible.

    The agent omits a field its syscall refused, so a missing value is normal
    and never an error. 0 also stands in for "no reading": a PS3 reporting a
    literal 0 C or a stopped fan is broken in a way this display cannot help.
    """
    if not value.isdigit():
        return 0
    number = int(value)
    return number if 0 < number <= ceiling else 0


class AgentHub:
    def __init__(self) -> None:
        self._pending: dict[str, list[str]] = {}
        self._wakeups: dict[str, asyncio.Event] = {}
        self._seen: dict[str, tuple[float, str]] = {}
        self._capabilities: dict[str, frozenset[str]] = {}
        self._sensors: dict[str, dict[str, int]] = {}
        self._health: dict[str, dict[str, object]] = {}
        # File-manager replies, keyed by (cabinet, verb). One slot per verb:
        # ponytail: two operators driving the same cabinet's file manager at
        # once would collide, which is a queue away if it ever matters.
        self._results: dict[tuple[str, str], object] = {}
        self._result_events: dict[tuple[str, str], asyncio.Event] = {}
        # WSS is owned by the main HTTPS event loop. The legacy HTTP listener
        # runs in a second Uvicorn thread during migration, while management
        # routes may be sync endpoints running in FastAPI's thread pool; use
        # call_soon_threadsafe for every cross-thread delivery.
        self._streams: dict[str, AgentStream] = {}

    def _event(self, cabinet_id: str) -> asyncio.Event:
        event = self._wakeups.get(cabinet_id)
        if event is None:
            event = asyncio.Event()
            self._wakeups[cabinet_id] = event
        return event

    def online(self, cabinet_id: str) -> bool:
        seen = self._seen.get(cabinet_id)
        return seen is not None and (time.time() - seen[0]) < PRESENCE_SECONDS

    def status(self, cabinet_id: str) -> dict[str, object]:
        seen = self._seen.get(cabinet_id)
        return {
            "agent_online": self.online(cabinet_id),
            # "xmb" or "game": what the console is doing, which is knowable
            # even while the cabinet's own control socket is down.
            "agent_state": seen[1] if seen else "",
            "agent_seen": int(seen[0]) if seen else 0,
            "agent_transport": "wss" if cabinet_id in self._streams else "poll",
            "agent_capabilities": sorted(self._capabilities.get(cabinet_id, ())),
            # Console health, 0 when the cabinet did not report it. Kept in
            # memory only: it is worth nothing once it is a minute old, so it
            # is not worth a write per poll per cabinet.
            **self.health(cabinet_id),
        }

    def health(self, cabinet_id: str) -> dict[str, object]:
        """The relayed page, with the poll's own readings laid over it.

        Both sources are webMAN's numbers in the end, but they arrive at
        different rates: the poll carries temperatures every 25 s from lv2
        directly, the page every two minutes with everything else. Whichever
        has a value wins, so a gated fan reading still shows up.
        """
        page = dict(self._health.get(cabinet_id) or {})
        merged = dict(DEFAULT_SENSORS, **page)
        for key, value in (self._sensors.get(cabinet_id) or {}).items():
            if value:
                merged[key] = value
        return {"agent_health": merged}

    def note_sensors(self, cabinet_id: str, cpu: str, rsx: str, fan: str) -> None:
        self._sensors[cabinet_id] = {
            "cpu_temp": parse_sensor(cpu, 120),
            "rsx_temp": parse_sensor(rsx, 120),
            "fan_percent": parse_sensor(fan, 100),
        }

    def note_health(self, cabinet_id: str, page: dict[str, object]) -> None:
        self._health[cabinet_id] = page

    def note_seen(self, cabinet_id: str, state: str) -> None:
        # Log the transitions only. An operator bringing up a new cabinet needs
        # to see the first poll arrive; after that this is one line per outage.
        if not self.online(cabinet_id):
            print(f"[connector] webMAN agent online: {cabinet_id} ({state})", flush=True)
        self._seen[cabinet_id] = (time.time(), state[:16])

    def note_capabilities(self, cabinet_id: str, value: str) -> None:
        self._capabilities[cabinet_id] = frozenset(
            item for item in value.split(",") if re.fullmatch(r"[a-z0-9_-]{1,32}", item)
        )

    def supports(self, cabinet_id: str, capability: str) -> bool:
        return capability in self._capabilities.get(cabinet_id, ())

    def arm(self, cabinet_id: str, verb: str) -> None:
        """Drop any stale reply and get ready for a new one.

        Called before the command is queued, never after: the agent can answer
        before the enqueueing request has resumed.
        """
        slot = (cabinet_id, verb)
        self._results.pop(slot, None)
        self._result_events.setdefault(slot, asyncio.Event()).clear()

    def note_result(self, cabinet_id: str, verb: str, value: object) -> None:
        slot = (cabinet_id, verb)
        self._results[slot] = value
        event = self._result_events.get(slot)
        if event is not None:
            event.set()

    async def collect(self, cabinet_id: str, verb: str, timeout: float) -> object | None:
        """The agent's reply to an armed command, or None if it never came."""
        slot = (cabinet_id, verb)
        event = self._result_events.get(slot)
        if event is not None and not event.is_set():
            try:
                await asyncio.wait_for(event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                return None
        return self._results.pop(slot, None)

    def enqueue(self, cabinet_id: str, path: str) -> bool:
        """Queue one web command. False when no agent is polling for it.

        Refusing to queue for an absent agent keeps the caller's fallback
        chain honest: a command parked for a console that is off would look
        delivered and then fire at an unpredictable moment.
        """
        return self.enqueue_many(cabinet_id, [path])

    def enqueue_many(self, cabinet_id: str, commands: list[str]) -> bool:
        """Queue an ordered batch that one poll drains atomically."""
        if not self.online(cabinet_id) or not commands:
            return False
        if self.send_text(cabinet_id, "\n".join(commands) + "\n"):
            return True
        self._pending.setdefault(cabinet_id, []).extend(commands)
        self._event(cabinet_id).set()
        return True

    def attach_stream(self, cabinet_id: str) -> tuple[asyncio.Queue[StreamFrame], object]:
        """Register one authenticated WSS connection, replacing an older one."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[StreamFrame] = asyncio.Queue()
        token = object()
        self._streams[cabinet_id] = AgentStream(loop, queue, token)
        queued = self._pending.pop(cabinet_id, [])
        if queued:
            queue.put_nowait(StreamFrame("text", "\n".join(queued) + "\n"))
        return queue, token

    def detach_stream(self, cabinet_id: str, token: object) -> None:
        stream = self._streams.get(cabinet_id)
        if stream is not None and stream.token is token:
            self._streams.pop(cabinet_id, None)

    def _send_stream(self, cabinet_id: str, frame: StreamFrame) -> bool:
        stream = self._streams.get(cabinet_id)
        if stream is None or stream.loop.is_closed():
            return False
        try:
            stream.loop.call_soon_threadsafe(stream.queue.put_nowait, frame)
        except RuntimeError:
            return False
        return True

    def send_text(self, cabinet_id: str, text: str) -> bool:
        return self._send_stream(cabinet_id, StreamFrame("text", text))

    def send_bytes(self, cabinet_id: str, payload: bytes) -> bool:
        return self._send_stream(cabinet_id, StreamFrame("bytes", payload))

    def stream_online(self, cabinet_id: str) -> bool:
        stream = self._streams.get(cabinet_id)
        return stream is not None and not stream.loop.is_closed()

    async def wait(self, cabinet_id: str) -> list[str]:
        """Drain queued commands, holding the poll open while there are none."""
        queued = self._pending.pop(cabinet_id, [])
        if queued:
            self._event(cabinet_id).clear()
            return queued

        event = self._event(cabinet_id)
        event.clear()
        try:
            await asyncio.wait_for(event.wait(), timeout=POLL_HOLD_SECONDS)
        except asyncio.TimeoutError:
            return []
        return self._pending.pop(cabinet_id, [])


hub = AgentHub()
