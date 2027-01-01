"""Офлайн-тесты чистых функций: без FFmpeg, сети и Ollama."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import ad_inserter, finance  # noqa: E402
from core.face_crop import crop_filter  # noqa: E402
from core.overlays import clean_hook_text  # noqa: E402
from core.speech import find_pauses  # noqa: E402


class AdPlanTests(unittest.TestCase):
    def test_three_ads_spread_over_clip(self):
        settings = ad_inserter.ad_settings({"ad_insert": {"count": 3}})
        times = ad_inserter.plan_insert_times(57.57, settings)
        self.assertEqual(len(times), 3)
        self.assertTrue(all(3.0 <= t <= 57.57 - 3.0 for t in times))

    def test_short_clip_gets_no_ads(self):
        settings = ad_inserter.ad_settings({"ad_insert": {"count": 3}})
        self.assertEqual(ad_inserter.plan_insert_times(4.0, settings), [])


class FinanceTests(unittest.TestCase):
    def test_parse_income_and_expense(self):
        inc = finance.parse_entry("+15 TON", today="2026-12-30")
        self.assertEqual((inc["type"], inc["amount"], inc["currency"]), ("income", 15.0, "TON"))
        exp = finance.parse_entry("-300 руб реклама", today="2026-12-30")
        self.assertEqual(exp["type"], "expense")

    def test_add_delete_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"finance": {"stats_file": str(Path(tmp) / "stats.json")}}
            e = finance.add_entry("+100 руб FunPay", cfg)
            finance.add_entry("-40 руб реклама", cfg)
            rows = finance.monthly_summary(cfg)
            self.assertTrue(any(r["net"] == 60 for r in rows), rows)
            self.assertTrue(finance.delete_entry(e["id"], cfg))
            self.assertFalse(finance.delete_entry(e["id"], cfg))


class OverlayTests(unittest.TestCase):
    def test_hook_text_limited_to_six_words(self):
        out = clean_hook_text("один два три четыре пять шесть семь восемь")
        self.assertLessEqual(len(out.split()), 6)


class CropTests(unittest.TestCase):
    def test_crop_filter_centres_on_focus(self):
        expr = crop_filter(0.72, 1080 / 960)
        self.assertIn("min(iw,ih*1.12500)", expr)
        self.assertIn("0.72000*iw", expr)


class SpeechTests(unittest.TestCase):
    def test_pauses_found_between_words(self):
        words = [{"start": 0.0, "end": 0.5}, {"start": 1.2, "end": 1.6}, {"start": 1.65, "end": 2.0}]
        mids = find_pauses(words, min_pause_sec=0.35)
        self.assertEqual(len(mids), 1)
        self.assertAlmostEqual(mids[0], 0.85, places=2)


if __name__ == "__main__":
    unittest.main()
