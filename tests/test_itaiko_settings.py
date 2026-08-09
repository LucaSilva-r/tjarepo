from __future__ import annotations

import asyncio
import unittest

from app.control import ControlHub, ItaikoOperationFailed


class StubCabinet:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send_text(self, message: str) -> None:
        self.messages.append(message)


def completed(operation_id: str, settings: dict[str, int]) -> dict[str, object]:
    return {
        "input_state": "ready",
        "settings_state": "idle",
        "settings": settings,
        "error": "",
        "operation_id": operation_id,
        "code": "ok",
    }


class ItaikoSettingsProtocolTests(unittest.TestCase):
    def test_v2_status_has_independent_input_and_settings_state(self) -> None:
        cabinet_id, device, status = ControlHub._parse_itaiko_frame(
            "id=front-left\n"
            "dev=1\n"
            "request=read-one\n"
            "input=ready\n"
            "settings_state=idle\n"
            "version=1.17.0\n"
            "edition=iTAIKO\n"
            "mode=KEYBOARD_P2\n"
            "values=0:80 4:30 9:1 17:4095 46:25\n"
            "code=ok\n"
            "error=\n"
        )
        self.assertEqual(cabinet_id, "front-left")
        self.assertEqual(device, 1)
        self.assertEqual(status["input_state"], "ready")
        self.assertEqual(status["settings_state"], "idle")
        self.assertEqual(status["mode"], "KEYBOARD_P2")
        self.assertEqual(
            status["settings"],
            {"0": 80, "4": 30, "9": 1, "17": 4095, "46": 25},
        )

    def test_status_ignores_unsupported_or_out_of_range_values(self) -> None:
        for values in ("18:7", "4:1001", "46:51", "9:2"):
            with self.subTest(values=values):
                _, _, status = ControlHub._parse_itaiko_frame(
                    "id=front-left\ndev=0\nrequest=\ninput=ready\n"
                    "settings_state=idle\nversion=1.17.0\nedition=iTAIKO\n"
                    f"mode=KEYBOARD_P1\nvalues={values}\ncode=snapshot\nerror=\n"
                )
                self.assertEqual(status["settings"], {})

    def test_write_uses_v2_canonical_delta_and_rejects_bad_values(self) -> None:
        hub = ControlHub()
        socket = StubCabinet()
        hub._cabinets["front-left"] = socket

        async def save_and_acknowledge() -> dict[str, object] | None:
            task = asyncio.create_task(
                hub.request_itaiko_settings(
                    "front-left", 1, {"46": 25, "0": 80, "4": 30}
                )
            )
            await asyncio.sleep(0)
            operation_id = socket.messages[0].split()[2]
            hub._complete_itaiko_operation(
                "front-left",
                1,
                completed(operation_id, {"0": 80, "4": 30, "46": 25}),
            )
            return await task

        result = asyncio.run(save_and_acknowledge())
        self.assertIsNotNone(result)
        parts = socket.messages[0].split()
        self.assertEqual(parts[:2], ["I2", "WRITE"])
        self.assertEqual(parts[3:], ["1", "0:80", "4:30", "46:25"])

        for invalid in ({"18": 7}, {"4": 1001}, {"0": 1.5}, {"9": True}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                asyncio.run(hub.request_itaiko_settings("front-left", 0, invalid))

    def test_write_fails_when_readback_does_not_match(self) -> None:
        hub = ControlHub()
        socket = StubCabinet()
        hub._cabinets["front-left"] = socket

        async def scenario() -> None:
            task = asyncio.create_task(
                hub.request_itaiko_settings("front-left", 0, {"0": 80})
            )
            await asyncio.sleep(0)
            operation_id = socket.messages[0].split()[2]
            hub._complete_itaiko_operation(
                "front-left", 0, completed(operation_id, {"0": 79})
            )
            with self.assertRaises(ItaikoOperationFailed):
                await task

        asyncio.run(scenario())

    def test_two_drums_can_read_concurrently(self) -> None:
        hub = ControlHub()
        socket = StubCabinet()
        hub._cabinets["front-left"] = socket

        async def scenario() -> None:
            first = asyncio.create_task(hub.request_itaiko_read("front-left", 0))
            second = asyncio.create_task(hub.request_itaiko_read("front-left", 1))
            await asyncio.sleep(0)
            self.assertEqual(len(socket.messages), 2)
            self.assertEqual([message.split()[3] for message in socket.messages], ["0", "1"])
            for message in socket.messages:
                parts = message.split()
                hub._complete_itaiko_operation(
                    "front-left", int(parts[3]), completed(parts[2], {"0": 80})
                )
            await asyncio.gather(first, second)

        asyncio.run(scenario())

    def test_pending_read_replays_same_v2_command_after_reconnect(self) -> None:
        hub = ControlHub()
        first_socket = StubCabinet()
        second_socket = StubCabinet()
        hub._cabinets["front-left"] = first_socket

        async def scenario() -> None:
            task = asyncio.create_task(hub.request_itaiko_read("front-left", 0))
            await asyncio.sleep(0)
            await hub._resend_itaiko_operations("front-left", second_socket)
            self.assertEqual(second_socket.messages, first_socket.messages)
            parts = first_socket.messages[0].split()
            hub._complete_itaiko_operation(
                "front-left", 0, completed(parts[2], {"0": 80})
            )
            self.assertEqual((await task)["settings"], {"0": 80})

        asyncio.run(scenario())

    def test_stale_result_cannot_replace_active_request(self) -> None:
        hub = ControlHub()
        socket = StubCabinet()
        hub._cabinets["front-left"] = socket

        async def scenario() -> None:
            task = asyncio.create_task(hub.request_itaiko_read("front-left", 0))
            await asyncio.sleep(0)
            operation_id = socket.messages[0].split()[2]
            stale = completed("stale-operation", {"0": 12})
            self.assertFalse(hub._set_itaiko("front-left", 0, stale))
            current = completed(operation_id, {"0": 80})
            self.assertTrue(hub._set_itaiko("front-left", 0, current))
            hub._complete_itaiko_operation("front-left", 0, current)
            self.assertEqual((await task)["settings"], {"0": 80})

        asyncio.run(scenario())

    def test_device_index_is_required_and_range_checked(self) -> None:
        base = (
            "id=front-left\nrequest=\ninput=ready\nsettings_state=idle\n"
            "version=\nedition=\nmode=\nvalues=0:80\ncode=snapshot\nerror=\n"
        )
        with self.assertRaises(ValueError):
            ControlHub._parse_itaiko_frame(base)
        with self.assertRaises(ValueError):
            ControlHub._parse_itaiko_frame("dev=9\n" + base)

    def test_disconnected_input_removes_only_that_drum(self) -> None:
        hub = ControlHub()
        ready = {
            "input_state": "ready",
            "settings_state": "idle",
            "settings": {},
        }
        hub._set_itaiko("front-left", 0, dict(ready))
        hub._set_itaiko("front-left", 1, dict(ready))
        hub._set_itaiko(
            "front-left",
            0,
            {"input_state": "disconnected", "settings_state": "unavailable"},
        )
        self.assertEqual(
            [entry["index"] for entry in hub.decorate({"cabinet_id": "front-left"})["itaiko"]],
            [1],
        )


if __name__ == "__main__":
    unittest.main()
