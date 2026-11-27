import unittest
from unittest.mock import patch

import bookmark_scraper as scraper


class CategoryTests(unittest.TestCase):
    def test_full_post_corrects_weak_label_for_supplement_regimen(self):
        entry = {
            "category": "Mindset", "score": 1, "summary": "Discipline helps",
            "full_text": "Discipline helps. I take creatine and magnesium.",
        }
        self.assertEqual(1, scraper.recategorize_other([entry]))
        self.assertEqual("Health & Wellness", entry["category"])
        self.assertEqual(0, scraper.recategorize_other([entry]))

    def test_read_later_uses_subject_if_found(self):
        entry = {"summary": "Watch this later", "is_video": True}
        self.assertEqual("Read / watch later", scraper.categorize_entry(entry)[0])
        entry.update(category="Read / watch later", score=1, video_transcript="Creatine and magnesium")
        self.assertEqual(1, scraper.recategorize_other([entry]))
        self.assertEqual("Health & Wellness", entry["category"])
        self.assertEqual(("Other", 0), scraper.categorize_entry({"summary": "hmm"}))

    def test_custom_taxonomy_has_no_implicit_media_category(self):
        with patch.object(scraper, "CATEGORIES", {"Books": ["novel"]}):
            self.assertEqual(("Other", 0), scraper.categorize_entry({"is_video": True}))
            self.assertEqual(("Books", 1), scraper.categorize_entry({"summary": "a novel"}))

    def test_aging_does_not_match_packaging(self):
        self.assertEqual(("Other", 0), scraper.categorize("packaging"))
        self.assertEqual("Health & Wellness", scraper.categorize("aging")[0])
