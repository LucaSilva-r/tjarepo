"""Build-name mapping and the capability fields the cabinet reports."""

from __future__ import annotations

import asyncio
import unittest

from app import cabinets
from app.config import settings
from app.control import ControlHub

from tests.test_control_heartbeat import CABINET_ID, StubSocket


HEARTBEAT = (
    "H\n"
    f"id={CABINET_ID}\n"
    "serial=268410000000\n"
    "name=Front Left\n"
    "game=ST71\n"
    "build=ST7100-1-JP-MPR0-A03\n"
    "version=1.5.0\n"
    "song_inject=0\n"
    "seq=0\n"
    "have_count=0\n"
    "\n"
)


class BuildNameTests(unittest.TestCase):
    def test_series_is_what_names_the_game_not_the_variant(self) -> None:
        # Red ships as ST8100-1 and ST8100-7; both are Red.
        self.assertEqual(cabinets.game_name("ST81"), "Red")
        self.assertEqual(cabinets.game_name("ST87"), "Red")

    def test_arcade_release_order(self) -> None:
        self.assertEqual(cabinets.game_name("ST71"), "White")
        self.assertEqual(cabinets.game_name("ST91"), "Yellow")
        self.assertEqual(cabinets.game_name("S101"), "Blue")
        self.assertEqual(cabinets.game_name("S111"), "Green")

    def test_unknown_code_is_shown_raw(self) -> None:
        self.assertEqual(cabinets.game_name("ZZ99"), "ZZ99")
        self.assertEqual(cabinets.game_name(""), "")


class CapabilityFieldTests(unittest.TestCase):
    def setUp(self) -> None:
        self.old_token = settings.api_token
        settings.api_token = ""
        settings.cabinets_root.mkdir(parents=True, exist_ok=True)
        for path in settings.cabinets_root.glob("*.json"):
            path.unlink()

    def tearDown(self) -> None:
        settings.api_token = self.old_token

    def test_heartbeat_capabilities_are_stored(self) -> None:
        asyncio.run(ControlHub().cabinet(StubSocket([HEARTBEAT]), CABINET_ID))
        cab = cabinets.load(CABINET_ID)
        self.assertEqual(cab["game_name"], "White")
        self.assertEqual(cab["build"], "ST7100-1-JP-MPR0-A03")
        self.assertFalse(cab["song_inject"])


if __name__ == "__main__":
    unittest.main()
