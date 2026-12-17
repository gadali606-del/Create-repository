import os
import tempfile
import unittest
from pathlib import Path

import bot


class BotTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db_path = bot.DB_PATH
        bot.DB_PATH = Path(self.temp_dir.name) / "test.sqlite3"
        self.connection = bot.connect_db()

    def tearDown(self):
        self.connection.close()
        bot.DB_PATH = self.original_db_path
        self.temp_dir.cleanup()

    def test_referrals_only_count_new_users_and_prevent_self_referral(self):
        bot.record_user(self.connection, {"id": 101, "username": "owner"})
        is_new = bot.record_user(
            self.connection, {"id": 202, "username": "friend"}, "ref_101"
        )
        self.assertTrue(is_new)
        duplicate = bot.record_user(
            self.connection, {"id": 202, "username": "friend"}, "ref_101"
        )
        self.assertFalse(duplicate)
        bot.record_user(self.connection, {"id": 303}, "ref_303")
        count = self.connection.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by = '101'"
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_channel_add_and_remove(self):
        bot.ADMIN_IDS = {"101"}
        self.assertIn("@updates", bot.admin_command(self.connection, "101", "/addchannel @updates"))
        self.assertEqual(bot.get_channels(self.connection), ["@updates"])
        bot.admin_command(self.connection, "101", "/removechannel @updates")
        self.assertEqual(bot.get_channels(self.connection), [])

    def test_non_admin_cannot_manage_channels(self):
        bot.ADMIN_IDS = {"101"}
        result = bot.admin_command(self.connection, "202", "/addchannel @updates")
        self.assertIn("للمشرف", result)
        self.assertEqual(bot.get_channels(self.connection), [])


if __name__ == "__main__":
    unittest.main()
