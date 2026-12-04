"""Remove redundant assessment columns while retaining question rubrics."""
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .database import connect


def upgrade_v6(path: Path) -> None:
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] >= 7:
            return

        folder = path.parent / 'database-backups'
        folder.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')
        with closing(sqlite3.connect(path)) as source, closing(
            sqlite3.connect(folder / f'before-normalization-v7-{stamp}.sqlite3')
        ) as backup:
            source.backup(backup)

        for operation in ('INSERT', 'UPDATE'):
            name = f'compat_exams_{operation}'
            sql = db.execute('SELECT sql FROM sqlite_schema WHERE name=? COLLATE NOCASE', (name,)).fetchone()[0]
            db.execute(f'DROP TRIGGER {name}')
            db.execute(sql.replace(',PromptInstructions)', ')')
                          .replace(",json_extract(NEW.settings,'$.prompt_instructions')", '')
                          .replace(',PromptInstructions=excluded.PromptInstructions', '')
                          .replace('NEW.published_at,NEW.settings,NEW.course',
                                   "NEW.published_at,json_remove(NEW.settings,'$.prompt_instructions'),NEW.course"))
        db.execute('ALTER TABLE EXAM DROP COLUMN PromptInstructions')
        db.execute("UPDATE EXAM SET SettingsJSON=json_remove(SettingsJSON,'$.prompt_instructions') WHERE json_valid(SettingsJSON)")
        db.execute('DROP TABLE IF EXISTS EXAM_ATTAINMENT_METRIC')

        update = db.execute("""SELECT sql FROM sqlite_schema
            WHERE name='compat_assessment_sessions_update'""").fetchone()[0]
        db.execute('DROP VIEW assessment_sessions')
        db.execute('DROP TRIGGER IF EXISTS session_profile_insert')
        db.execute('ALTER TABLE "SESSION" ADD COLUMN StandaloneCourseKey TEXT')
        db.execute("""UPDATE "SESSION" SET
            StandaloneCourseKey=CASE WHEN ExamID IS NULL THEN coalesce(CourseID,LegacyCourseID) END,
            StudentID=coalesce(StudentID,(SELECT StudentID FROM STUDENT
                WHERE StudentID=coalesce("SESSION".UserID,"SESSION".LegacyStudentID)))""")
        for column in ('UserID', 'CourseID', 'InstructorID', 'LegacyCourseID', 'LegacyExamID',
                       'LegacyStudentID', 'StudentUserName', 'StudentName'):
            db.execute(f'ALTER TABLE "SESSION" DROP COLUMN {column}')
        db.execute("""CREATE VIEW assessment_sessions AS SELECT s.SessionID id,
            coalesce(e.CourseID,s.StandaloneCourseKey) course_id,s.ExamID exam_id,
            s.StudentID student_id,u.UserName student_username,u.DisplayName student_name,
            s.QuestionIndex question_index,s.FollowUpCount follow_up_count,
            s.SessionStatus='completed' completed,s.CurrentPrompt current_prompt,
            s.StartTime created_at,s.UpdatedAt updated_at,s.EndTime completed_at
            FROM "SESSION" s LEFT JOIN EXAM e ON e.ExamID=s.ExamID
            LEFT JOIN "USER" u ON u.UserID=s.StudentID""")
        db.execute("""CREATE TRIGGER compat_assessment_sessions_insert
            INSTEAD OF INSERT ON assessment_sessions BEGIN
            INSERT INTO "SESSION"(SessionID,StudentID,ExamID,StandaloneCourseKey,StartTime,
                EndTime,SessionStatus,QuestionIndex,FollowUpCount,CurrentPrompt,UpdatedAt)
            VALUES(NEW.id,(SELECT StudentID FROM STUDENT WHERE StudentID=NEW.student_id),
                (SELECT ExamID FROM EXAM WHERE ExamID=NEW.exam_id),
                CASE WHEN NOT EXISTS (SELECT 1 FROM EXAM WHERE ExamID=NEW.exam_id)
                     THEN NEW.course_id END,
                NEW.created_at,NEW.completed_at,CASE WHEN NEW.completed THEN 'completed' ELSE 'active' END,
                coalesce(NEW.question_index,0),coalesce(NEW.follow_up_count,0),
                coalesce(NEW.current_prompt,''),NEW.updated_at);
            END""")
        db.execute(update)
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('Normalization failed foreign-key validation')
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Normalization failed integrity validation')
        db.execute('INSERT INTO schema_migrations(version) VALUES(7)')
