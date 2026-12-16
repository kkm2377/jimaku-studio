import unittest

from publish_improved_subtitles import validate_pair


class PublicationValidationTests(unittest.TestCase):
    def test_matching_cues_pass(self):
        text = "1\n00:00:01,000 --> 00:00:02,000\nHello\n\n"
        self.assertEqual(validate_pair({"ko":text, "ja":text.replace("Hello", "こんにちは")}, 3), 1)

    def test_wrong_count_timing_or_outlier_blocks_publication(self):
        text = "1\n00:00:01,000 --> 00:00:02,000\nHello\n\n"
        for ja in ("", text.replace("00:00:02,000", "00:00:03,000"),
                   text.replace("00:00:02,000", "11:00:00,000")):
            with self.assertRaises(ValueError):
                validate_pair({"ko":text, "ja":ja}, 3)
