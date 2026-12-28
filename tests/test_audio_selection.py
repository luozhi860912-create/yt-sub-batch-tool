import unittest
from unittest.mock import patch

from server import build_format_selector, check_skip_existing, classify_audio_kind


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

    def test_language_does_not_claim_original_audio(self):
        self.assertEqual(classify_audio_kind({"language": "en"}), ("unknown", "unknown"))

    def test_explicit_dub_metadata_is_preserved(self):
        self.assertEqual(classify_audio_kind({"language": "en", "format_note": "English auto dub"}), ("dub", "metadata_label"))

    def test_english_preference_does_not_skip_known_chinese_audio(self):
        found = {"srt": [], "video": [], "audio": ["episode.m4a"]}
        with patch("server.find_existing_outputs", return_value=found):
            self.assertIsNone(check_skip_existing("out", "v1", False, False, True, True, {"language": "zh"}))
            self.assertEqual(check_skip_existing("out", "v1", False, False, True, True, {"language": "en"}), ["episode.m4a"])


if __name__ == "__main__":
    unittest.main()
