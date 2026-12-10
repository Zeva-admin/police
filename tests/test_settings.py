import unittest
from unittest.mock import patch

from settings import (
    DEFAULT_CHAT_ID,
    DEFAULT_CLAN_DISPLAY_NAME,
    DEFAULT_CLAN_TAG,
    DEFAULT_OWNER_USER_ID,
    load_settings,
)


class LoadSettingsTests(unittest.TestCase):
    def test_uses_existing_values_when_environment_is_empty(self):
        settings = load_settings({})

        self.assertEqual(settings.clan_tag, DEFAULT_CLAN_TAG)
        self.assertEqual(settings.clan_display_name, DEFAULT_CLAN_DISPLAY_NAME)
        self.assertEqual(settings.owner_user_id, DEFAULT_OWNER_USER_ID)
        self.assertEqual(settings.chat_id, DEFAULT_CHAT_ID)

    def test_reads_all_four_values_from_environment(self):
        settings = load_settings(
            {
                "CLAN_TAG": " #ABC123 ",
                "CLAN_DISPLAY_NAME": " My Clan ",
                "OWNER_USER_ID": "123456789",
                "CHAT_ID": "-1001234567890",
            }
        )

        self.assertEqual(settings.clan_tag, "#ABC123")
        self.assertEqual(settings.clan_display_name, "My Clan")
        self.assertEqual(settings.owner_user_id, 123456789)
        self.assertEqual(settings.chat_id, -1001234567890)

    def test_reads_process_environment_when_no_mapping_is_passed(self):
        values = {
            "CLAN_TAG": "#ENV123",
            "CLAN_DISPLAY_NAME": "Env Clan",
            "OWNER_USER_ID": "789",
            "CHAT_ID": "-100987",
        }
        with patch.dict("os.environ", values, clear=True):
            settings = load_settings()

        self.assertEqual(settings.clan_tag, "#ENV123")
        self.assertEqual(settings.clan_display_name, "Env Clan")
        self.assertEqual(settings.owner_user_id, 789)
        self.assertEqual(settings.chat_id, -100987)

    def test_blank_values_fall_back_to_defaults(self):
        settings = load_settings(
            {
                "CLAN_TAG": "  ",
                "CLAN_DISPLAY_NAME": "",
                "OWNER_USER_ID": "",
                "CHAT_ID": "   ",
            }
        )

        self.assertEqual(settings.clan_tag, DEFAULT_CLAN_TAG)
        self.assertEqual(settings.clan_display_name, DEFAULT_CLAN_DISPLAY_NAME)
        self.assertEqual(settings.owner_user_id, DEFAULT_OWNER_USER_ID)
        self.assertEqual(settings.chat_id, DEFAULT_CHAT_ID)

    def test_invalid_numeric_values_name_the_setting(self):
        for name in ("OWNER_USER_ID", "CHAT_ID"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, name):
                    load_settings({name: "not-a-number"})


if __name__ == "__main__":
    unittest.main()
