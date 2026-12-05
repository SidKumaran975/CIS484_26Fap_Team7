"""Derive a question's exam through its bank, preserving rows and associations."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import uuid

from .database import connect
from .erd_v6 import TURN_INSERT


QUESTION_VIEW = '''CREATE VIEW QUESTION_BANK AS
 SELECT q.QuestionID,b.ExamID,q.ExternalQuestionID,q.QuestionText,
 q.QuestionSource,q.SequenceNumber,q.QuestionData,q.IsActive
 FROM QUEST_ESS q LEFT JOIN QUEST_BANK b ON b.BankID=q.BankID'''


def _default_bank(exam):
    return f'''(SELECT BankID FROM QUEST_BANK WHERE ExamID={exam}
        ORDER BY (BankID={exam}) DESC,BankID LIMIT 1)'''


def _question_adapters(db):
    # Keep the legacy eight-column API writable without storing ExamID twice.
    ensure_bank = '''INSERT INTO QUEST_BANK(BankID,ExamID)
        SELECT CASE WHEN EXISTS(SELECT 1 FROM QUEST_BANK WHERE BankID=NEW.ExamID)
               THEN 'bank:'||lower(hex(randomblob(16))) ELSE NEW.ExamID END,NEW.ExamID
        WHERE NEW.ExamID IS NOT NULL
          AND NOT EXISTS(SELECT 1 FROM QUEST_BANK WHERE ExamID=NEW.ExamID);'''
    bank = _default_bank('NEW.ExamID')
    db.execute(f'''CREATE TRIGGER compat_QUESTION_BANK_INSERT
        INSTEAD OF INSERT ON QUESTION_BANK BEGIN
        {ensure_bank}
        INSERT INTO QUEST_ESS(QuestionID,BankID,ExternalQuestionID,QuestionText,
            QuestionSource,SequenceNumber,QuestionData,IsActive)
        VALUES(NEW.QuestionID,{bank},NEW.ExternalQuestionID,NEW.QuestionText,
            NEW.QuestionSource,NEW.SequenceNumber,NEW.QuestionData,NEW.IsActive);
        END''')
    db.execute(f'''CREATE TRIGGER compat_QUESTION_BANK_UPDATE
        INSTEAD OF UPDATE ON QUESTION_BANK BEGIN
        {ensure_bank}
        UPDATE QUEST_ESS SET QuestionID=NEW.QuestionID,
            BankID=CASE WHEN NEW.ExamID IS OLD.ExamID THEN BankID ELSE {bank} END,
            ExternalQuestionID=NEW.ExternalQuestionID,QuestionText=NEW.QuestionText,
            QuestionSource=NEW.QuestionSource,SequenceNumber=NEW.SequenceNumber,
            QuestionData=NEW.QuestionData,IsActive=NEW.IsActive
        WHERE QuestionID=OLD.QuestionID;
        END''')
    db.execute('''CREATE TRIGGER compat_QUESTION_BANK_DELETE
        INSTEAD OF DELETE ON QUESTION_BANK BEGIN
        DELETE FROM QUEST_ESS WHERE QuestionID=OLD.QuestionID; END''')


def _exam_adapters(db):
    # Reuse a question in any of the exam's banks, keeping its original PK and
    # bank. External IDs are scoped to the exam, not the default bank alone.
    existing = '''SELECT q.QuestionID FROM QUEST_ESS q
        JOIN QUEST_BANK b ON b.BankID=q.BankID
        WHERE b.ExamID=NEW.id AND q.ExternalQuestionID=json_extract(value,'$.id')'''
    for operation in ('INSERT', 'UPDATE'):
        db.execute(f'''CREATE TRIGGER compat_exams_{operation}
        INSTEAD OF {operation} ON exams BEGIN
          INSERT INTO EXAM(ExamID,CourseID,ExamTitle,ExamStatus,CreatedAt,PublishedAt,
              SettingsJSON,MediaVersion,TimeLimit)
          VALUES(NEW.id,NEW.course_id,NEW.title,NEW.status,NEW.created_at,NEW.published_at,
              CASE WHEN NEW.course_id IS NULL AND NEW.course IS NOT NULL
              THEN json_set(json_remove(coalesce(NEW.settings,'{{}}'),'$.prompt_instructions'),'$.course',NEW.course)
              ELSE json_remove(NEW.settings,'$.prompt_instructions') END,
              NEW.media_version,json_extract(NEW.settings,'$.seconds_per_question'))
          ON CONFLICT(ExamID) DO UPDATE SET CourseID=excluded.CourseID,ExamTitle=excluded.ExamTitle,
              ExamStatus=excluded.ExamStatus,CreatedAt=excluded.CreatedAt,PublishedAt=excluded.PublishedAt,
              SettingsJSON=excluded.SettingsJSON,MediaVersion=excluded.MediaVersion,TimeLimit=excluded.TimeLimit;
          INSERT INTO QUEST_BANK(BankID,ExamID)
          SELECT CASE WHEN EXISTS(SELECT 1 FROM QUEST_BANK WHERE BankID=NEW.id)
                 THEN 'bank:'||lower(hex(randomblob(16))) ELSE NEW.id END,NEW.id
          WHERE NOT EXISTS(SELECT 1 FROM QUEST_BANK WHERE ExamID=NEW.id);
          UPDATE QUEST_ESS SET IsActive=0 WHERE BankID IN (SELECT BankID FROM QUEST_BANK WHERE ExamID=NEW.id);
          INSERT INTO QUEST_ESS(QuestionID,BankID,ExternalQuestionID,QuestionText,QuestionSource,
              SequenceNumber,QuestionData,IsActive)
          SELECT coalesce(({existing}),NEW.id||':'||json_extract(value,'$.id')),
              {_default_bank('NEW.id')},json_extract(value,'$.id'),
              coalesce(json_extract(value,'$.question'),json_extract(value,'$.prompt'),''),
              CASE WHEN json_extract(value,'$.source_excerpt') LIKE 'Imported from%' THEN 'imported' ELSE 'generated' END,
              CAST(key AS INTEGER),value,1 FROM json_each(coalesce(NEW.questions,'[]')) WHERE 1
          ON CONFLICT(QuestionID) DO UPDATE SET QuestionText=excluded.QuestionText,
              QuestionSource=excluded.QuestionSource,SequenceNumber=excluded.SequenceNumber,
              QuestionData=excluded.QuestionData,IsActive=1;
          DELETE FROM EXAM_DOC WHERE ExamID=NEW.id;
          INSERT INTO EXAM_DOC SELECT NEW.id,value FROM json_each(NEW.settings,'$.material_ids')
              WHERE value IN (SELECT DocumentID FROM COURSE_DOC);
        END''')


def _uniqueness(db):
    db.execute('CREATE INDEX question_bank_external ON QUEST_ESS(BankID,ExternalQuestionID)')
    for timing, operation, exclusion in (
        ('AFTER', 'INSERT', 'q.rowid<>NEW.rowid'),
        ('BEFORE', 'UPDATE OF BankID,ExternalQuestionID', 'q.rowid<>OLD.rowid'),
    ):
        suffix = operation.split()[0].lower()
        db.execute(f'''CREATE TRIGGER question_exam_unique_{suffix} {timing} {operation} ON QUEST_ESS BEGIN
            SELECT RAISE(ABORT,'ExternalQuestionID must be unique within an exam')
            WHERE EXISTS(SELECT 1 FROM QUEST_ESS q JOIN QUEST_BANK b ON b.BankID=q.BankID
                JOIN QUEST_BANK destination ON destination.ExamID=b.ExamID
                WHERE destination.BankID=NEW.BankID AND q.ExternalQuestionID=NEW.ExternalQuestionID
                  AND {exclusion}); END''')
    db.execute('''CREATE TRIGGER bank_exam_unique_update BEFORE UPDATE OF ExamID ON QUEST_BANK
        WHEN NEW.ExamID IS NOT OLD.ExamID BEGIN
        SELECT RAISE(ABORT,'ExternalQuestionID must be unique within an exam')
        WHERE EXISTS(SELECT 1 FROM QUEST_ESS moving JOIN QUEST_ESS existing
            ON existing.ExternalQuestionID=moving.ExternalQuestionID
            JOIN QUEST_BANK b ON b.BankID=existing.BankID
            WHERE moving.BankID=OLD.BankID AND b.ExamID=NEW.ExamID AND b.BankID<>OLD.BankID);
        END''')


def upgrade_v9(path: Path):
    """Back up and atomically upgrade v9; stop services before invoking this.

    Ambiguous exam/bank disagreements or duplicate external IDs abort rather
    than silently changing ownership, renaming questions, or deleting rows.
    """
    path = Path(path)
    with connect(path) as db:
        db.execute('PRAGMA foreign_keys=OFF')
        db.execute('BEGIN IMMEDIATE')
        version = db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]
        if version >= 10:
            return
        if version != 9:
            raise ValueError('Question exam migration requires schema version 9')
        folder = path.parent/'database-backups'
        folder.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')
        backup = folder/f'before-question-exam-v10-{stamp}.sqlite3'
        with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as dest:
            source.backup(dest)

        conflicts = db.execute('''SELECT q.QuestionID FROM QUEST_ESS q JOIN QUEST_BANK b ON b.BankID=q.BankID
            WHERE q.ExamID IS NOT NULL AND q.ExamID<>b.ExamID''').fetchall()
        if conflicts:
            raise ValueError(f'Conflicting question exam/bank associations: {[r[0] for r in conflicts]}')
        db.execute('''CREATE TEMP TABLE question_exam_before AS
            SELECT q.rowid original_rowid,coalesce(q.ExamID,b.ExamID) ExamID
            FROM QUEST_ESS q LEFT JOIN QUEST_BANK b ON b.BankID=q.BankID''')
        columns = [r['name'] for r in db.execute('PRAGMA table_info(QUEST_ESS)') if r['name'] != 'ExamID']
        names = ','.join('"'+name.replace('"','""')+'"' for name in columns)
        db.execute(f'CREATE TEMP TABLE questions_before AS SELECT rowid original_rowid,{names} FROM QUEST_ESS')
        counts = {r[0]: db.execute('SELECT count(*) FROM "'+r[0].replace('"','""')+'"').fetchone()[0]
                  for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()}
        # Recover precisely the case where dropping ExamID would lose ownership.
        missing = db.execute('''SELECT DISTINCT ExamID FROM QUEST_ESS
            WHERE ExamID IS NOT NULL AND BankID IS NULL''').fetchall()
        for row in missing:
            exam = row[0]
            bank = db.execute('''SELECT BankID FROM QUEST_BANK WHERE ExamID=?
                ORDER BY (BankID=?) DESC,BankID LIMIT 1''', (exam, exam)).fetchone()
            if bank is None:
                bank_id = exam
                if db.execute('SELECT 1 FROM QUEST_BANK WHERE BankID=?', (bank_id,)).fetchone():
                    bank_id = 'recovered:'+uuid.uuid4().hex
                db.execute('INSERT INTO QUEST_BANK(BankID,ExamID) VALUES(?,?)', (bank_id, exam))
                counts['QUEST_BANK'] += 1
            else:
                bank_id = bank[0]
            db.execute('UPDATE QUEST_ESS SET BankID=? WHERE ExamID=? AND BankID IS NULL', (bank_id, exam))
        # Only repaired BankID values may differ from the original snapshot.
        db.execute('''UPDATE questions_before SET BankID=(SELECT BankID FROM QUEST_ESS q
            WHERE q.rowid=questions_before.original_rowid)
            WHERE BankID IS NULL AND original_rowid IN
                (SELECT original_rowid FROM question_exam_before WHERE ExamID IS NOT NULL)''')
        duplicates = db.execute('''SELECT b.ExamID,q.ExternalQuestionID FROM QUEST_ESS q
            JOIN QUEST_BANK b ON b.BankID=q.BankID GROUP BY b.ExamID,q.ExternalQuestionID
            HAVING count(*)>1''').fetchall()
        if duplicates:
            raise ValueError(f'Duplicate ExternalQuestionID within an exam: {[tuple(r) for r in duplicates]}')

        objects = db.execute("SELECT type,name,sql FROM sqlite_schema WHERE type IN ('view','trigger')").fetchall()
        indexes = db.execute("SELECT sql FROM sqlite_schema WHERE type='index' AND tbl_name='QUEST_ESS' AND sql IS NOT NULL").fetchall()
        sql = db.execute("SELECT sql FROM sqlite_schema WHERE name='QUEST_ESS'").fetchone()[0]
        sql = re.sub(r'\bExamID TEXT REFERENCES EXAM ON DELETE CASCADE,\s*', '', sql, count=1)
        sql = re.sub(r',\s*UNIQUE\(ExamID,ExternalQuestionID\)', '', sql, count=1)
        if re.search(r'\bExamID\b', sql):
            raise ValueError('Unexpected QUEST_ESS schema; refusing to discard unknown constraints')
        for kind in ('trigger', 'view'):
            for obj in objects:
                if obj['type'] == kind:
                    db.execute(f'DROP {kind} "'+obj['name'].replace('"','""')+'"')
        # Rebuild to remove the old two-column UNIQUE constraint and the column.
        sql = re.sub(r'(?i)(CREATE TABLE\s+)("?QUEST_ESS"?)', r'\1QUEST_ESS_v10', sql, count=1)
        db.execute(sql)
        db.execute(f'INSERT INTO QUEST_ESS_v10(rowid,{names}) SELECT rowid,{names} FROM QUEST_ESS')
        db.execute('DROP TABLE QUEST_ESS')
        db.execute('ALTER TABLE QUEST_ESS_v10 RENAME TO QUEST_ESS')
        for index in indexes:
            db.execute(index[0])
        for obj in objects:
            if obj['type'] == 'view':
                sql = obj['sql']
                if obj['name'].upper() == 'QUESTION_BANK':
                    sql = QUESTION_VIEW
                elif obj['name'].lower() == 'exams':
                    # The v4 table rename rewrote this view to read QUEST_ESS
                    # directly. Its exam predicate must use the derived column.
                    sql = re.sub(r'(?i)\bFROM\s+"?QUEST_ESS"?', 'FROM QUESTION_BANK', sql)
                db.execute(sql)
        replaced = {'essential_bank_insert', 'compat_question_bank_insert', 'compat_question_bank_update',
                    'compat_question_bank_delete', 'compat_exams_insert', 'compat_exams_update',
                    'compat_assessment_turns_insert'}
        for obj in objects:
            if obj['type'] == 'trigger' and obj['name'].lower() not in replaced:
                db.execute(obj['sql'])
        _question_adapters(db)
        _exam_adapters(db)
        db.execute(TURN_INSERT)
        _uniqueness(db)

        after = f'SELECT rowid,{names} FROM QUEST_ESS'
        before = 'SELECT * FROM questions_before'
        if db.execute(before+' EXCEPT '+after).fetchall() or db.execute(after+' EXCEPT '+before).fetchall():
            raise ValueError('Question values changed during migration; rolled back')
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('Question exam migration foreign-key validation failed; rolled back')
        if db.execute('''SELECT 1 FROM question_exam_before old LEFT JOIN QUEST_ESS q ON q.rowid=old.original_rowid
            LEFT JOIN QUEST_BANK b ON b.BankID=q.BankID WHERE old.ExamID IS NOT b.ExamID''').fetchone():
            raise ValueError('Question exam association changed; rolled back')
        for table, count in counts.items():
            if db.execute('SELECT count(*) FROM "'+table.replace('"','""')+'"').fetchone()[0] != count:
                raise ValueError(f'Row count changed for {table}; rolled back')
        if [r[0] for r in db.execute('PRAGMA integrity_check')] != ['ok']:
            raise ValueError('Question exam migration integrity validation failed; rolled back')
        for obj in objects:
            if obj['type'] == 'view':
                db.execute('SELECT * FROM "'+obj['name'].replace('"','""')+'" LIMIT 0')
        db.execute('INSERT INTO schema_migrations(version) VALUES(10)')
    return backup
