import unittest

from rag.rosters import parse_account_roster, parse_assignment_roster


class RosterParsingTests(unittest.TestCase):
    def test_matching_rosters_parse_normalized_usernames(self):
        accounts = parse_account_roster(
            b"username,name,password\nStudent.One,Student One,password123\nstudent.two,Student Two,password456\n"
        )
        assignments = parse_assignment_roster(b"username\nstudent.one\nstudent.two\n")
        self.assertEqual([row["username"] for row in accounts], assignments)

    def test_account_roster_requires_exact_columns(self):
        with self.assertRaisesRegex(ValueError, "exactly"):
            parse_account_roster(b"username,name\nstudent,Student\n")

    def test_assignment_roster_rejects_duplicates(self):
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            parse_assignment_roster(b"username\nstudent\nStudent\n")


if __name__ == "__main__":
    unittest.main()
