"""Derive exam ownership from the course."""
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .database import connect


def upgrade_v8(path: Path) -> None:
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] >= 9:
            return

        folder = path.parent / 'database-backups'
        folder.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')
        with closing(sqlite3.connect(path)) as source, closing(
            sqlite3.connect(folder / f'before-exam-ownership-v9-{stamp}.sqlite3')
        ) as backup:
            source.backup(backup)

        objects = db.execute("""SELECT type,sql FROM sqlite_schema
            WHERE name='exams' OR (type='trigger' AND tbl_name='exams')
            ORDER BY type DESC""").fetchall()
        db.execute('DROP VIEW exams')
        db.execute('ALTER TABLE EXAM DROP COLUMN UserID')
        for kind, sql in objects:
            if kind == 'view':
                sql = sql.replace('UserID professor_id', """(
                    SELECT UserID FROM COURSE WHERE CourseID=e.CourseID
                ) professor_id""")
            else:
                sql = (sql.replace(',UserID,MediaVersion', ',MediaVersion')
                          .replace(',NEW.professor_id,NEW.media_version', ',NEW.media_version')
                          .replace(',UserID=excluded.UserID', ''))
            db.execute(sql)

        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('Exam ownership migration failed foreign-key validation')
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Exam ownership migration failed integrity validation')
        db.execute('SELECT * FROM exams LIMIT 0')
        db.execute('INSERT INTO schema_migrations(version) VALUES(9)')
