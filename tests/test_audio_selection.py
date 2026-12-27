import unittest

from server import build_format_selector


class EnglishAudioSelectionTests(unittest.TestCase):
    def test_english_audio_is_preferred_with_a_fallback(self):
        self.assertEqual(
            build_format_selector(False, True, "1080", True),
            "bestaudio[language^=en]/bestaudio/best",
        )

    def test_video_and_audio_preference_keep_height_filter(self):
        self.assertEqual(
            build_format_selector(True, True, "720", True),
            "bestvideo[height<=720]+bestaudio[language^=en]/bestaudio/best[height<=720]/best",
        )

    def test_preference_can_be_disabled(self):
        self.assertEqual(build_format_selector(False, True, "best", False), "bestaudio/best")

    def test_no_media_returns_no_selector(self):
        self.assertIsNone(build_format_selector(False, False, "1080", True))


if __name__ == "__main__":
    unittest.main()
