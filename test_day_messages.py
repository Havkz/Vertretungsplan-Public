"""Day-message deduplication checks; no live Discord requests or pings."""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("day_updates", Path(__file__).with_name("schedule_updates.py"))
updates = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = updates
spec.loader.exec_module(updates)
send_discord_embed = updates.send_discord_embed


class DayMessageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.checker = self.make_checker()
        self.day = updates.SeitenInfo("23.11.2026 Montag", "Ballsportspiele")
        for name in ("send_discord_embed", "edit_discord_embed"):
            mock = self.enterContext(patch.object(updates, name))
            setattr(self, name, mock)
        self.send_discord_embed.return_value = "new-id"
        self.edit_discord_embed.return_value = True
        self.enterContext(patch.object(updates.time, "sleep"))

    def make_checker(self):
        checker = updates.VertretungsplanChecker.__new__(updates.VertretungsplanChecker)
        checker._cfg = {"day_message_channel_id": 123}
        checker._MESSAGE_CACHE_PATH = Path(self.directory.name) / "messages.json"
        checker._SENT_CONTENT_CACHE_PATH = Path(self.directory.name) / "content.json"
        checker._last_message_ids = checker._load_message_cache()
        checker._last_sent_content_hashes = checker._load_sent_content_cache()
        checker._first_run = True
        checker._find_day_message = Mock(return_value=None)
        return checker

    def handle(self, label="HEUTE", page=None):
        self.checker._handle_tagesnachricht(label, "fake-token", page or self.day)

    def test_day_channel_must_be_configured(self):
        self.checker._cfg = {}
        self.handle()
        self.checker._find_day_message.assert_not_called()
        self.send_discord_embed.assert_not_called()

    def test_day_message_uses_configured_channel(self):
        self.checker._cfg["day_message_channel_id"] = 456
        self.handle()
        self.assertEqual(self.send_discord_embed.call_args.args[1], 456)

    def test_today_tomorrow_interleaving_and_restart_do_not_reping(self):
        self.handle("MORGEN")
        self.handle("HEUTE")
        self.handle("MORGEN", updates.SeitenInfo("24.11.2026 Dienstag", "Andere Nachricht"))
        self.handle("HEUTE")
        self.assertEqual(self.send_discord_embed.call_count, 2)
        self.checker = self.make_checker()
        self.handle()
        self.assertEqual(self.send_discord_embed.call_count, 2)
        self.edit_discord_embed.assert_not_called()
        self.checker._find_day_message.assert_not_called()

    def test_changed_text_edits_without_new_ping(self):
        self.handle()
        self.handle(page=updates.SeitenInfo(self.day.datum, "Ballsportspiele Fußball"))
        self.send_discord_embed.assert_called_once()
        self.edit_discord_embed.assert_called_once()
        self.assertEqual(self.edit_discord_embed.call_args.args[2], "new-id")
        self.assertIn("Fußball", self.edit_discord_embed.call_args.args[3]["description"])

    def test_existing_discord_message_is_recovered_without_cache(self):
        self.checker._find_day_message.return_value = {
            "id": "old-id", "embeds": [{"title": f"{self.day.datum} – Nachrichten zum Tag",
                                         "description": "> Ballsportspiele"}],
        }
        self.handle()
        self.send_discord_embed.assert_not_called()
        self.edit_discord_embed.assert_not_called()
        self.checker = self.make_checker()
        self.handle()
        self.checker._find_day_message.assert_not_called()

    def test_unavailable_history_never_causes_a_new_ping(self):
        self.checker._find_day_message.side_effect = updates.requests.RequestException("offline")
        self.handle()
        self.send_discord_embed.assert_not_called()
        self.assertEqual(self.checker._last_message_ids, {})

    def test_failed_send_remains_retryable(self):
        self.send_discord_embed.return_value = None
        self.handle()
        self.assertEqual(self.checker._last_message_ids, {})
        self.send_discord_embed.return_value = "retry-id"
        self.handle()
        self.assertEqual(self.send_discord_embed.call_count, 2)

    def test_failed_edit_never_falls_back_to_new_ping(self):
        self.handle()
        self.edit_discord_embed.return_value = False
        corrected = updates.SeitenInfo(self.day.datum, "Korrektur")
        self.handle(page=corrected)
        self.handle(page=corrected)
        self.send_discord_embed.assert_called_once()
        self.assertEqual(self.edit_discord_embed.call_count, 2)

    def test_missing_date_does_not_send(self):
        self.handle(page=updates.SeitenInfo("", "Nachricht"))
        self.send_discord_embed.assert_not_called()

    def test_real_everyone_payload_and_role_payload(self):
        with patch.object(updates.requests, "post") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"id": "test-id"}
            send_discord_embed("fake", 1, {}, "@everyone")
            self.assertEqual(post.call_args.kwargs["json"]["content"], "@everyone")
            self.assertEqual(post.call_args.kwargs["json"]["allowed_mentions"], {"parse": ["everyone"]})
            send_discord_embed("fake", 1, {}, 123)
            self.assertEqual(post.call_args.kwargs["json"]["content"], "<@&123>")

    def test_history_search_paginates_and_ignores_other_authors(self):
        checker = self.checker
        checker._fetch_bot_user_id = Mock(return_value="bot")
        first = [{"id": str(i), "author": {"id": "other"}, "embeds": [{"title": "target"}]}
                 for i in range(100)]
        existing = {"id": "older", "author": {"id": "bot"}, "embeds": [{"title": "target"}]}
        with patch.object(updates.requests, "get", side_effect=[
            Mock(json=Mock(return_value=first)), Mock(json=Mock(return_value=[existing])),
        ]) as get:
            result = updates.VertretungsplanChecker._find_day_message(checker, "fake", "target")
            self.assertEqual(result, existing)
            self.assertEqual(get.call_count, 2)
            self.assertEqual(get.call_args.kwargs["params"]["before"], "99")


if __name__ == "__main__":
    unittest.main()
