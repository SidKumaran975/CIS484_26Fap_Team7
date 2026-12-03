"""Exam-specific access grants for enrolled students; no public exams."""
from datetime import datetime, timezone


def initialize_assignments(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS EXAM_ASSIGNMENT (
            ExamID TEXT NOT NULL REFERENCES EXAM(ExamID) ON DELETE CASCADE,
            StudentID INTEGER NOT NULL REFERENCES "USER"(UserID) ON DELETE CASCADE,
            AssignedBy INTEGER REFERENCES "USER"(UserID) ON DELETE SET NULL,
            AssignedAt TEXT NOT NULL,
            PRIMARY KEY (ExamID, StudentID)
        )
    """)
    connection.execute("CREATE INDEX IF NOT EXISTS exam_assignment_student ON EXAM_ASSIGNMENT(StudentID, ExamID)")


def can_start_exam(connection, exam_id, student_id):
    initialize_assignments(connection)
    return connection.execute("""
        SELECT 1 FROM EXAM_ASSIGNMENT a JOIN EXAM e ON e.ExamID=a.ExamID
        JOIN "USER" u ON u.UserID=a.StudentID
        WHERE a.ExamID=? AND a.StudentID=? AND u.Role='student'
          AND e.ExamStatus='published' AND e.DeletedAt IS NULL
    """, (exam_id, student_id)).fetchone() is not None


def require_owner(connection, exam_id, faculty_id):
    if not connection.execute("""
        SELECT 1 FROM EXAM e JOIN COURSE c ON c.CourseID=e.CourseID
        WHERE e.ExamID=? AND e.DeletedAt IS NULL AND c.UserID=?
    """, (exam_id, faculty_id)).fetchone():
        raise PermissionError("Exam not found.")


def assigned_students(connection, exam_id, faculty_id):
    initialize_assignments(connection)
    require_owner(connection, exam_id, faculty_id)
    return [dict(row) for row in connection.execute("""
        SELECT u.UserID AS student_id, u.UserName AS username, u.DisplayName AS display_name,
               a.AssignedAt AS assigned_at
        FROM EXAM_ASSIGNMENT a JOIN "USER" u ON u.UserID=a.StudentID
        WHERE a.ExamID=? AND u.Role='student'
        ORDER BY u.DisplayName COLLATE NOCASE, u.UserName
    """, (exam_id,))]


def assign_students(connection, exam_id, faculty_id, usernames):
    initialize_assignments(connection)
    require_owner(connection, exam_id, faculty_id)
    names = list(dict.fromkeys(name.strip().lower() for name in usernames if name.strip()))
    if not names or len(names) > 500:
        raise ValueError("Enter between 1 and 500 student usernames.")
    found = {}
    for name in names:
        row = connection.execute('''SELECT u.UserID FROM "USER" u
            JOIN USER_COURSE uc ON uc.UserID=u.UserID
            JOIN EXAM e ON e.CourseID=uc.CourseID
            WHERE u.UserName=? AND u.Role='student' AND e.ExamID=?''', (name, exam_id)).fetchone()
        if row:
            found[name] = row[0]
    missing = [name for name in names if name not in found]
    if missing:
        raise ValueError("Student is not enrolled in this exam's course: " + ", ".join(missing[:10]) +
                         (" and others" if len(missing)>10 else "") + ". No assignments were changed.")
    now = datetime.now(timezone.utc).isoformat()
    connection.executemany("""
        INSERT OR IGNORE INTO EXAM_ASSIGNMENT(ExamID, StudentID, AssignedBy, AssignedAt)
        VALUES (?,?,?,?)
    """, [(exam_id, student_id, faculty_id, now) for student_id in found.values()])
    return assigned_students(connection, exam_id, faculty_id)


def remove_assignment(connection, exam_id, faculty_id, student_id):
    initialize_assignments(connection)
    require_owner(connection, exam_id, faculty_id)
    connection.execute("DELETE FROM EXAM_ASSIGNMENT WHERE ExamID=? AND StudentID=?", (exam_id, student_id))
    return assigned_students(connection, exam_id, faculty_id)
