"""Tests for the deadline refresh. Run: python3 test_feed.py"""
import unittest
import feed


class LaterDeadline(unittest.TestCase):
    def test_extension_wins(self):
        self.assertEqual(feed.later_deadline("2026-12-31", "2027-01-31"), "2027-01-31")

    def test_never_shortens(self):
        # the ad document can lag behind an extended listing
        self.assertEqual(feed.later_deadline("2027-01-31", "2026-12-31"), "2027-01-31")

    def test_missing_sides(self):
        self.assertEqual(feed.later_deadline(None, "2027-01-31"), "2027-01-31")
        self.assertEqual(feed.later_deadline("2027-01-31", None), "2027-01-31")
        self.assertIsNone(feed.later_deadline(None, None))

    def test_junk_is_ignored(self):
        self.assertEqual(feed.later_deadline("31.01.2027", "2027-01-31"), "2027-01-31")
        self.assertEqual(feed.later_deadline("", "2027-01-31"), "2027-01-31")
        self.assertIsNone(feed.later_deadline("bald", ""))

    def test_same_date(self):
        self.assertEqual(feed.later_deadline("2027-01-31", "2027-01-31"), "2027-01-31")


class RefreshRow(unittest.TestCase):
    def test_extension_reaches_a_known_row(self):
        row = {"id": "x", "deadline": "2027-01-31"}
        feed.refresh_row(row, {"id": "x", "deadline": "2026-12-31"})
        self.assertEqual(row["deadline"], "2027-01-31")

    def test_a_known_deadline_is_not_lost(self):
        # today's scrape found no date; the row keeps the one it had
        row = {"id": "x", "deadline": None}
        feed.refresh_row(row, {"id": "x", "deadline": "2027-01-31"})
        self.assertEqual(row["deadline"], "2027-01-31")

    def test_other_fields_are_not_touched(self):
        row = {"id": "x", "deadline": "2027-01-31", "title": "neu"}
        feed.refresh_row(row, {"id": "x", "deadline": "2026-12-31", "title": "alt"})
        self.assertEqual(row["title"], "neu")

    def test_missing_previous_row(self):
        row = {"id": "x", "deadline": "2027-01-31"}
        feed.refresh_row(row, None)
        self.assertEqual(row["deadline"], "2027-01-31")


class Note(unittest.TestCase):
    def test_note_mentions_the_deadline_rule(self):
        with open("feed.py", encoding="utf-8") as f:
            src = f.read()
        self.assertIn("Bewerbungsfrist", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
