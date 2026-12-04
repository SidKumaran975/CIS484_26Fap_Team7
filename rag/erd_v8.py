"""Remove obsolete exam metadata and identity capture storage."""
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .database import connect


def upgrade_v7(path: Path) -> None:
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] >= 8:
            return

        folder = path.parent / 'database-backups'
        folder.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')
        with closing(sqlite3.connect(path)) as source, closing(
            sqlite3.connect(folder / f'before-normalization-v8-{stamp}.sqlite3')
        ) as backup:
            source.backup(backup)

        # Unlinked exams can still be inspected by their original course label.
        db.execute("""UPDATE EXAM SET SettingsJSON=json_set(
            coalesce(SettingsJSON,'{}'),'$.course',LegacyCourse)
            WHERE CourseID IS NULL AND LegacyCourse IS NOT NULL""")
        objects = db.execute("""SELECT type,sql FROM sqlite_schema
            WHERE name='exams' OR (type='trigger' AND tbl_name='exams')
            ORDER BY type DESC""").fetchall()
        db.execute('DROP VIEW exams')
        db.execute('ALTER TABLE EXAM DROP COLUMN LegacyCourse')
        for kind, sql in objects:
            if kind == 'view':
                sql = sql.replace('LegacyCourse course', """coalesce(
                    (SELECT CourseCode FROM COURSE WHERE CourseID=e.CourseID),
                    json_extract(e.SettingsJSON,'$.course')) course""")
            else:
                sql = sql.replace(',LegacyCourse,', ',').replace(',NEW.course,NEW.professor_id', ',NEW.professor_id')
                sql = sql.replace(',LegacyCourse=excluded.LegacyCourse', '')
                sql = sql.replace("json_remove(NEW.settings,'$.prompt_instructions')",
                    """CASE WHEN NEW.course_id IS NULL AND NEW.course IS NOT NULL
                    THEN json_set(json_remove(coalesce(NEW.settings,'{}'),'$.prompt_instructions'),'$.course',NEW.course)
                    ELSE json_remove(NEW.settings,'$.prompt_instructions') END""")
            db.execute(sql)
        db.execute('DROP TABLE IF EXISTS SESSION_VERIFICATION')
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('Normalization failed foreign-key validation')
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Normalization failed integrity validation')
        db.execute('SELECT * FROM exams LIMIT 0')
        db.execute('INSERT INTO schema_migrations(version) VALUES(8)')
