"""Reliability around persist, FIRE, parse, and startup. No account."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from battlebuddy.memory.catalog import KnowledgeCatalog
from battlebuddy.memory.store import MemoryStore
from battlebuddy.reminders.commands import run_line
from battlebuddy.reminders.engine import STATUS_FIRED, STATUS_PENDING, Reminder, ReminderEngine
from battlebuddy.reminders.hygiene import KIND_HYGIENE, load_state, start_loop
from battlebuddy.reminders.notify import fire_banner
from battlebuddy.reminders.parse import is_clear_all, parse_clear
from battlebuddy.reminders.warn import remaining_until
from battlebuddy.session.tier import load_tier, save_tier, session_path
from battlebuddy.ui.app import remaining_seconds
from battlebuddy.voice.stt import listen_once
from battlebuddy.win_entry import main as win_main


class MemoryStoreReliabilityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.path = self.home / "memory.json"
        self.store = MemoryStore(self.path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_corrupt_json_is_quarantined_not_silently_wiped(self) -> None:
        self.path.write_text("{not json", encoding="utf-8")
        blob = self.store.load()
        self.assertEqual(blob, {"reminders": []})
        self.assertFalse(self.path.is_file())
        leftovers = list(self.home.glob("memory.json.corrupt-*"))
        self.assertEqual(len(leftovers), 1)
        self.assertEqual(leftovers[0].read_text(encoding="utf-8"), "{not json")
        engine = ReminderEngine(self.store)
        engine.schedule("check food stores", 60)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["reminders"]), 1)
        self.assertTrue(leftovers[0].is_file())

    def test_save_uses_unique_temp_and_replace(self) -> None:
        self.store.save({"reminders": []})
        self.assertTrue(self.path.is_file())
        self.assertFalse((self.home / "memory.json.tmp").exists())
        leftovers = list(self.home.glob("memory.json.*.tmp"))
        self.assertEqual(leftovers, [])

    def test_two_engines_do_not_drop_each_others_rows(self) -> None:
        first = ReminderEngine(MemoryStore(self.path))
        second = ReminderEngine(MemoryStore(self.path))
        first.schedule("food stores", 60)
        second.schedule("scout north", 90)
        texts = {item.text for item in first.list_all()}
        self.assertEqual(texts, {"food stores", "scout north"})


class EngineReliabilityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.engine = ReminderEngine(MemoryStore(Path(self._tmp.name) / "memory.json"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_status_case_still_fires(self) -> None:
        due = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.engine.store.save(
            {
                "reminders": [
                    {
                        "id": "abcd1234",
                        "text": "check food stores",
                        "due_at": due.isoformat(),
                        "created_at": due.isoformat(),
                        "status": "PENDING",
                    }
                ]
            }
        )
        fired = self.engine.fire_due()
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0].status, STATUS_FIRED)

    def test_bad_due_at_does_not_crash_fire_or_block_good_rows(self) -> None:
        now = datetime.now(timezone.utc)
        good_due = now - timedelta(seconds=1)
        self.engine.store.save(
            {
                "reminders": [
                    {
                        "id": "badrow01",
                        "text": "broken clock",
                        "due_at": "not-a-time",
                        "created_at": now.isoformat(),
                        "status": "pending",
                    },
                    {
                        "id": "goodrow1",
                        "text": "check food stores",
                        "due_at": good_due.isoformat(),
                        "created_at": now.isoformat(),
                        "status": "pending",
                    },
                ]
            }
        )
        fired = self.engine.fire_due(now)
        self.assertEqual([item.id for item in fired], ["goodrow1"])
        leftover = {item.id: item.status for item in self.engine.list_all()}
        self.assertEqual(leftover["badrow01"], STATUS_PENDING)
        self.assertEqual(leftover["goodrow1"], STATUS_FIRED)

    def test_naive_now_still_compares(self) -> None:
        self.engine.schedule("check food stores", 1)
        fired = self.engine.fire_due(datetime.now() + timedelta(seconds=5))
        self.assertEqual(len(fired), 1)

    def test_ids_are_unique_full_hex(self) -> None:
        first = self.engine.schedule("one", 30)
        second = self.engine.schedule("two", 30)
        self.assertNotEqual(first.id, second.id)
        self.assertGreaterEqual(len(first.id), 16)


class ParseAndBannerTest(unittest.TestCase):
    def test_clear_all_reminders_wipes(self) -> None:
        self.assertTrue(is_clear_all("clear all reminders"))
        self.assertTrue(is_clear_all("Clear all reminder"))
        self.assertIsNone(parse_clear("clear all reminders"))

    def test_fire_banner_keeps_braces(self) -> None:
        banner = fire_banner("loot {gold} and {silver}")
        self.assertIn("loot {gold} and {silver}", banner)
        self.assertIn("FIRE", banner)

    def test_bad_due_clocks_floor_at_zero(self) -> None:
        self.assertEqual(remaining_seconds("nope"), 0)
        self.assertEqual(remaining_until("nope"), 0)


class HygieneAndSessionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._old = os.environ.get("BATTLEBUDDY_HOME")
        os.environ["BATTLEBUDDY_HOME"] = str(self.home)
        self.engine = ReminderEngine(MemoryStore(self.home / "memory.json"))

    def tearDown(self) -> None:
        if self._old is None:
            os.environ.pop("BATTLEBUDDY_HOME", None)
        else:
            os.environ["BATTLEBUDDY_HOME"] = self._old
        self._tmp.cleanup()

    def test_pending_hygiene_recovers_when_state_file_is_corrupt(self) -> None:
        reminder = start_loop(self.engine)
        (self.home / "hygiene.json").write_text("{bad", encoding="utf-8")
        state = load_state(self.engine)
        self.assertTrue(state.active)
        self.assertEqual(state.reminder_id, reminder.id)
        leftovers = list(self.home.glob("hygiene.json.corrupt-*"))
        self.assertEqual(len(leftovers), 1)

    def test_corrupt_session_is_quarantined(self) -> None:
        path = session_path(self.home)
        path.write_text("{bad", encoding="utf-8")
        self.assertEqual(load_tier(self.home), "gentle")
        leftovers = list(self.home.glob("session.json.corrupt-*"))
        self.assertEqual(len(leftovers), 1)
        save_tier("socratic", self.home)
        self.assertEqual(load_tier(self.home), "socratic")


class CatalogAndVoiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_corrupt_catalog_does_not_crash_last_game(self) -> None:
        path = self.home / "catalog.sqlite"
        path.write_bytes(b"this is not sqlite")
        catalog = KnowledgeCatalog(self.home)
        self.assertIsNone(catalog.last_game())
        catalog.remember_game("Bellwright")
        self.assertEqual(catalog.last_game(), "Bellwright")

    def test_windows_listen_does_not_fall_through_to_sphinx(self) -> None:
        with patch("battlebuddy.voice.stt._SYSTEM", "Windows"), patch(
            "battlebuddy.voice.stt._listen_windows", return_value=None
        ) as win, patch("battlebuddy.voice.stt._listen_sphinx") as sphinx:
            self.assertIsNone(listen_once())
            win.assert_called_once()
            sphinx.assert_not_called()


class PackagingEntryTest(unittest.TestCase):
    def test_win_entry_handles_fire_flag(self) -> None:
        source = Path(__file__).resolve().parents[1] / "battlebuddy" / "win_entry.py"
        text = source.read_text(encoding="utf-8")
        self.assertIn("--fire", text)
        self.assertIn("run_fire_splash", text)
        self.assertTrue(callable(win_main))

    def test_frozen_splash_uses_exe_flag(self) -> None:
        source = Path(__file__).resolve().parents[1] / "battlebuddy" / "ui" / "app.py"
        text = source.read_text(encoding="utf-8")
        spawn = text.split("def spawn_fire_splash")[1].split("def ")[0]
        self.assertIn('getattr(sys, "frozen", False)', spawn)
        self.assertIn('"--fire"', spawn)

    def test_clear_all_reminders_cli_wipes(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            engine = ReminderEngine(MemoryStore(Path(tmp.name) / "memory.json"))
            run_line(engine, "remind me in 1 minute to check food stores")
            result = run_line(engine, "clear all reminders")
            self.assertEqual(result.kind, "clear_all")
            self.assertEqual(engine.list_all(), [])
        finally:
            tmp.cleanup()


class ReminderDataclassTest(unittest.TestCase):
    def test_from_dict_rejects_blank(self) -> None:
        self.assertIsNone(Reminder.from_dict({"id": "", "text": "x", "due_at": "t", "created_at": "t"}))


if __name__ == "__main__":
    unittest.main()
