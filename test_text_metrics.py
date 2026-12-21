import unittest

from text_metrics import count_non_whitespace_characters


class TextMetricsTest(unittest.TestCase):
    def test_counts_non_whitespace_characters(self):
        self.assertEqual(count_non_whitespace_characters("你 好\nA\tB"), 4)
