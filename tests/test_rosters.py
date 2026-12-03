import unittest
from pathlib import Path

from openpyxl import load_workbook

from rag.rosters import normalize_assignment_usernames, parse_assignment_workbook

ROSTER_DIR = Path(__file__).resolve().parents[1] / "faculty-portal" / "test-rosters"
ACCESS_ROSTER = ROSTER_DIR / "access-control-test-roster.xlsx"


class RosterParsingTests(unittest.TestCase):
    def test_matching_rosters_parse_normalized_usernames(self):
        assignments = normalize_assignment_usernames([(6, "Student.One"), (7, "student.two")])
        self.assertEqual(["student.one", "student.two"], assignments)

    def test_access_workbook_roster_matches_credentials(self):
        assignments = parse_assignment_workbook(ACCESS_ROSTER.read_bytes())
        workbook = load_workbook(ACCESS_ROSTER, read_only=True, data_only=True)
        try:
            credentials = list(workbook["Credentials"].iter_rows(min_row=6, max_row=10, values_only=True))
        finally:
            workbook.close()
        self.assertEqual([row[2] for row in credentials], assignments)
        self.assertEqual([row[3] for row in credentials], [f"Capstone!A0{number}" for number in range(1, 6)])

    def test_assignment_roster_rejects_duplicates(self):
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            normalize_assignment_usernames([(2, "student"), (3, "Student")])


if __name__ == "__main__":
    unittest.main()
