import unittest
from pathlib import Path

from rag.rosters import normalize_assignment_usernames, parse_account_roster, parse_assignment_workbook

ROSTER_DIR = Path(__file__).resolve().parents[1] / "faculty-portal" / "test-rosters"
ACCOUNT_ROSTER = ROSTER_DIR / "student-account-roster.csv"
ASSIGNMENT_ROSTER = ROSTER_DIR / "exam-assignment-roster.xlsx"


class RosterParsingTests(unittest.TestCase):
    def test_matching_rosters_parse_normalized_usernames(self):
        accounts = parse_account_roster(
            b"username,name,password\nStudent.One,Student One,password123\nstudent.two,Student Two,password456\n"
        )
        assignments = normalize_assignment_usernames([(6, "Student.One"), (7, "student.two")])
        self.assertEqual([row["username"] for row in accounts], assignments)

    def test_excel_assignment_template_parses_matching_usernames(self):
        accounts = parse_account_roster(ACCOUNT_ROSTER.read_bytes())
        assignments = parse_assignment_workbook(ASSIGNMENT_ROSTER.read_bytes())
        self.assertEqual([row["username"] for row in accounts], assignments)

    def test_account_roster_requires_exact_columns(self):
        with self.assertRaisesRegex(ValueError, "exactly"):
            parse_account_roster(b"username,name\nstudent,Student\n")

    def test_assignment_roster_rejects_duplicates(self):
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            normalize_assignment_usernames([(2, "student"), (3, "Student")])


if __name__ == "__main__":
    unittest.main()
