import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from rag import faculty
from rag.database import connect, initialize_database

NOW = "2026-11-29T15:00:00+00:00"


class StudentTimeboxTests(unittest.TestCase):
    """The student page needs each exam's time limit per question for its countdown."""

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.path = Path(self.directory.name) / "assessment.sqlite3"
        initialize_database(self.path)
        with connect(self.path) as c:
            c.executescript(
                f"""
                INSERT INTO "USER"(UserID,UserName,PasswordHash,Role,DisplayName,CreatedAt)
                VALUES (1,'babik','x','faculty','Dr. Babik','{NOW}');
                INSERT INTO COURSE(CourseID,UserID,CourseCode,CourseName,Term,CreatedAt)
                VALUES ('crs_304',1,'CIS304','Enterprise Architecture','Fall 2026','{NOW}');
                INSERT INTO EXAM(ExamID,CourseID,ExamTitle,ExamStatus,CreatedAt,PublishedAt,SettingsJSON,UserID)
                VALUES ('exam_a','crs_304','Two Minute Exam','published','{NOW}','{NOW}',
                        '{{"seconds_per_question": 120}}',1),
                       ('exam_b','crs_304','Old Exam','published','{NOW}','2026-11-01T00:00:00+00:00','{{}}',1),
                       ('exam_c','crs_304','Draft Exam','draft','{NOW}',NULL,'{{"seconds_per_question": 60}}',1);
                """
            )
        patcher = mock.patch.object(faculty, "FACULTY_DB_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.directory.cleanup()

    def test_published_exams_include_time_per_question(self):
        exams = {e["exam_id"]: e for e in faculty.list_published_exams()}
        self.assertEqual(exams["exam_a"]["seconds_per_question"], 120)

    def test_exam_without_time_limit_defaults_to_three_minutes(self):
        exams = {e["exam_id"]: e for e in faculty.list_published_exams()}
        self.assertEqual(exams["exam_b"]["seconds_per_question"], 180)

    def test_unpublished_draft_does_not_change_live_time_limit(self):
        with connect(self.path) as c:
            c.execute("INSERT INTO EXAM_PUBLICATION (ExamID, PublishedAt, PayloadJSON) VALUES (?, ?, ?)",
                      ("exam_a", NOW, '{"seconds_per_question": 120}'))
            c.execute("UPDATE EXAM SET SettingsJSON=? WHERE ExamID=?",
                      ('{"seconds_per_question": 300}', "exam_a"))
        exams = {e["exam_id"]: e for e in faculty.list_published_exams()}
        self.assertEqual(exams["exam_a"]["seconds_per_question"], 120)

    def test_student_only_sees_assigned_published_exams(self):
        from rag.exam_access import assign_students, remove_assignment, can_start_exam
        with connect(self.path) as c:
            c.execute("""INSERT INTO "USER"(UserID,UserName,PasswordHash,Role,DisplayName,CreatedAt)
                         VALUES (2,'student','x','student','Student',?)""", (NOW,))
            self.assertFalse(can_start_exam(c,"exam_a",2))
            with self.assertRaises(PermissionError):
                assign_students(c,"exam_a",2,["student"])
            with self.assertRaisesRegex(ValueError, "not enrolled"):
                assign_students(c,"exam_a",1,["student"])
            c.execute("INSERT INTO USER_COURSE(UserID,CourseID) VALUES(?,?)", (2, "crs_304"))
            assign_students(c,"exam_a",1,["student"])
            assign_students(c,"exam_c",1,["student"])
            self.assertTrue(can_start_exam(c,"exam_a",2))
            self.assertFalse(can_start_exam(c,"exam_c",2))
        self.assertEqual([e["exam_id"] for e in faculty.list_published_exams(2)],["exam_a"])
        with connect(self.path) as c:
            remove_assignment(c,"exam_a",1,2)
        self.assertEqual(faculty.list_published_exams(2),[])

    def test_draft_exams_are_still_hidden(self):
        exams = [e["exam_id"] for e in faculty.list_published_exams()]
        self.assertEqual(exams, ["exam_a", "exam_b"])


if __name__ == "__main__":
    unittest.main()
