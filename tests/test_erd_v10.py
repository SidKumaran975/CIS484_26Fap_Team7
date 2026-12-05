"""Question exam normalization preserves data and exam-wide ID constraints."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from rag.database import connect, initialize_database, update_existing_questions
from rag.erd_v10 import upgrade_v9


class QuestionExamMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'assessment.db'
        initialize_database(self.path, target_version=9)
        with connect(self.path) as db:
            db.execute("INSERT INTO users VALUES(1,'prof','Professor','faculty','hash','now')")
            db.execute("INSERT INTO courses VALUES('c',1,'CIS','Course','Fall','now')")
            for exam in ('e', 'other', 'no-bank'):
                db.execute("INSERT INTO exams(id,course_id,title,settings,questions,status) VALUES(?,'c','Exam','{}','[]','draft')", (exam,))
            db.execute("INSERT INTO QUEST_BANK VALUES('second','e','source document')")

    def question(self, db, key, exam='e', bank='e', external='Q1'):
        db.execute('''INSERT INTO QUEST_ESS(QuestionID,ExamID,BankID,ExternalQuestionID,
            QuestionText,QuestionSource,SequenceNumber,QuestionData,IsActive)
            VALUES(?,?,?,?,?,'imported',3,?,1)''',
            (key, exam, bank, external, 'Original '+key,
             json.dumps({'id': external, 'question': 'Original '+key, 'rubric': ['retained']})))

    def assert_valid(self, db):
        self.assertEqual([r[0] for r in db.execute('PRAGMA integrity_check')], ['ok'])
        self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_preserves_every_question_value_exam_and_interaction(self):
        with connect(self.path) as db:
            self.question(db, 'primary')
            self.question(db, 'secondary', bank='second', external='Q2')
            self.question(db, 'missing-link', external='Q3')
            db.execute("UPDATE QUEST_ESS SET BankID=NULL WHERE QuestionID='missing-link'")
            db.execute("DELETE FROM QUEST_BANK WHERE ExamID='no-bank'")
            # The default BankID is occupied by another exam. Recovery must
            # create a new bank without overwriting that unrelated bank.
            db.execute("INSERT INTO QUEST_BANK VALUES('no-bank','other','unrelated')")
            self.question(db, 'missing-bank', exam='no-bank', bank=None, external='Q4')
            self.question(db, 'unassigned', exam=None, bank=None, external='Q5')
            self.question(db, 'bank-only', exam=None, bank='second', external='Q6')
            db.execute("INSERT INTO assessment_sessions(id,exam_id,created_at,updated_at) VALUES('s','e','now','now')")
            db.execute("INSERT INTO assessment_turns VALUES('turn','s','Q2',1,'Actual prompt','Answer','{}','[]','move_on','','now')")
            before = {r['QuestionID']: dict(r) for r in db.execute('SELECT * FROM QUEST_ESS')}
        backup = upgrade_v9(self.path)
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM QUEST_ESS').fetchone()[0], len(before))
            self.assertEqual(db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0], 9)
            self.assertEqual(db.execute("SELECT ExamID,BankID FROM QUEST_ESS WHERE QuestionID='missing-bank'").fetchone(), ('no-bank', None))
        with connect(self.path) as db:
            self.assertNotIn('ExamID', [r['name'] for r in db.execute('PRAGMA table_info(QUEST_ESS)')])
            after = {r['QuestionID']: dict(r) for r in db.execute('SELECT * FROM QUEST_ESS')}
            self.assertEqual(before.keys(), after.keys())
            for key, row in before.items():
                for column, value in row.items():
                    if column != 'ExamID' and not (column == 'BankID' and key in ('missing-link','missing-bank')):
                        self.assertEqual(after[key][column], value, (key,column))
            associations = {r['QuestionID']: r['ExamID'] for r in db.execute('SELECT * FROM QUESTION_BANK')}
            self.assertEqual(associations, {'primary':'e','secondary':'e','missing-link':'e',
                                         'missing-bank':'no-bank','unassigned':None,'bank-only':'e'})
            self.assertEqual(tuple(db.execute('SELECT QuestionID,ActualQuestionTxt FROM INTERACTION').fetchone()), ('secondary','Actual prompt'))
            self.assertEqual(db.execute('SELECT transcript FROM assessment_turns').fetchone()[0], 'Answer')
            self.assertEqual(db.execute("SELECT ExamID FROM QUEST_BANK WHERE BankID='no-bank'").fetchone()[0], 'other')
            self.assert_valid(db)
        self.assertIsNone(upgrade_v9(self.path))
        initialize_database(self.path)
        self.assertEqual(len(list(self.path.parent.glob('database-backups/before-question-exam-v10-*'))), 1)

    def test_exam_wide_uniqueness_on_insert_update_move_and_bank_reparent(self):
        upgrade_v9(self.path)
        with connect(self.path) as db:
            db.execute("INSERT INTO QUESTION_BANK VALUES('a','e','Q1','First','imported',0,'{}',1)")
            for statement in (
                "INSERT INTO QUEST_ESS VALUES('dup','Q1','Duplicate','imported',0,'{}',1,'second')",
                "INSERT OR REPLACE INTO QUEST_ESS VALUES('replace','Q1','Duplicate','imported',0,'{}',1,'second')",
            ):
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'unique within an exam'):
                    db.execute(statement)
            db.execute("INSERT INTO QUEST_ESS VALUES('b','Q2','Second','imported',0,'{}',1,'second')")
            db.execute("INSERT INTO QUESTION_BANK VALUES('c','other','Q1','Other exam','imported',0,'{}',1)")
            for statement in (
                "UPDATE QUEST_ESS SET ExternalQuestionID='Q1' WHERE QuestionID='b'",
                "UPDATE QUEST_ESS SET BankID='second' WHERE QuestionID='c'",
                "UPDATE QUEST_BANK SET ExamID='e' WHERE BankID='other'",
                "UPDATE QUESTION_BANK SET ExamID='e' WHERE QuestionID='c'",
            ):
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'unique within an exam'):
                    db.execute(statement)
            # Valid noncolliding moves and edits are still supported.
            db.execute("UPDATE QUEST_ESS SET QuestionText='Edited' WHERE QuestionID='a'")
            db.execute("UPDATE QUEST_BANK SET ExamID='no-bank' WHERE BankID='second'")
            self.assertEqual(db.execute("SELECT ExamID FROM QUESTION_BANK WHERE QuestionID='b'").fetchone()[0], 'no-bank')
            self.assert_valid(db)

    def test_exam_edits_find_existing_question_across_all_banks(self):
        with connect(self.path) as db:
            self.question(db, 'custom-primary-key', bank='second', external='Q1')
            self.question(db, 'retired', external='Q2')
        upgrade_v9(self.path)
        questions = json.dumps([{'id':'Q1','question':'Edited in second bank','key_points':['saved']},
                                {'id':'Q3','question':'New question'}])
        with connect(self.path) as db:
            db.execute("UPDATE exams SET questions=? WHERE id='e'", (questions,))
            update_existing_questions(db, 'e', questions)
            row = db.execute("SELECT * FROM QUEST_ESS WHERE QuestionID='custom-primary-key'").fetchone()
            self.assertEqual(row['BankID'], 'second')
            self.assertEqual(row['QuestionText'], 'Edited in second bank')
            self.assertEqual(json.loads(row['QuestionData'])['key_points'], ['saved'])
            self.assertEqual(db.execute("SELECT IsActive FROM QUEST_ESS WHERE QuestionID='retired'").fetchone()[0], 0)
            self.assertEqual(len(json.loads(db.execute("SELECT questions FROM exams WHERE id='e'").fetchone()[0])), 2)
            db.execute("INSERT INTO assessment_sessions(id,exam_id,created_at,updated_at) VALUES('s','e','now','now')")
            db.execute("INSERT INTO assessment_turns VALUES('t','s','Q1',1,'Prompt','Answer','{}','[]','move_on','','now')")
            self.assertEqual(db.execute("SELECT QuestionID FROM INTERACTION WHERE InteractionID='t'").fetchone()[0], 'custom-primary-key')
            self.assert_valid(db)

    def test_exam_view_never_includes_another_exams_questions(self):
        with connect(self.path) as db:
            self.question(db, 'first', external='Q1')
            self.question(db, 'other-first', exam='other', bank='other', external='Q1')
        upgrade_v9(self.path)
        with connect(self.path) as db:
            for exam, text in (('e','Original first'), ('other','Original other-first')):
                questions = json.loads(db.execute('SELECT questions FROM exams WHERE id=?', (exam,)).fetchone()[0])
                self.assertEqual([q['question'] for q in questions], [text])
            db.execute("INSERT INTO exams(id,course_id,title,settings,questions,status) VALUES('new','c','New','{}',?,'draft')",
                       (json.dumps([{'id':'Q1','question':'New exam question'}]),))
            self.assertEqual(json.loads(db.execute("SELECT questions FROM exams WHERE id='new'").fetchone()[0]),
                             [{'id':'Q1','question':'New exam question'}])
            self.assert_valid(db)

    def test_writable_compatibility_view_preserves_bank_and_supports_reassignment(self):
        upgrade_v9(self.path)
        with connect(self.path) as db:
            db.execute("INSERT INTO QUEST_ESS VALUES('q','Q1','Question','imported',0,'{}',1,'second')")
            db.execute("UPDATE QUESTION_BANK SET QuestionText='Changed' WHERE QuestionID='q'")
            self.assertEqual(db.execute("SELECT BankID FROM QUEST_ESS WHERE QuestionID='q'").fetchone()[0], 'second')
            db.execute("UPDATE QUESTION_BANK SET ExamID='other' WHERE QuestionID='q'")
            self.assertEqual(db.execute("SELECT ExamID FROM QUESTION_BANK WHERE QuestionID='q'").fetchone()[0], 'other')
            db.execute("UPDATE QUESTION_BANK SET ExamID=NULL WHERE QuestionID='q'")
            self.assertIsNone(db.execute("SELECT BankID FROM QUEST_ESS WHERE QuestionID='q'").fetchone()[0])
            db.execute("DELETE FROM QUESTION_BANK WHERE QuestionID='q'")
            self.assertEqual(db.execute('SELECT count(*) FROM QUEST_ESS').fetchone()[0], 0)
            db.execute("DELETE FROM QUEST_BANK WHERE ExamID='no-bank'")
            db.execute("INSERT INTO QUESTION_BANK VALUES('restored','no-bank','Q1','Question','imported',0,'{}',1)")
            self.assertEqual(db.execute("SELECT ExamID FROM QUESTION_BANK WHERE QuestionID='restored'").fetchone()[0], 'no-bank')
            self.assert_valid(db)

    def test_conflicting_exam_links_abort_and_leave_original_schema_and_rows(self):
        with connect(self.path) as db:
            self.question(db, 'conflict', exam='other', bank='e')
        with self.assertRaisesRegex(ValueError, 'Conflicting question exam/bank'):
            upgrade_v9(self.path)
        with connect(self.path) as db:
            self.assertEqual(tuple(db.execute('SELECT ExamID,BankID FROM QUEST_ESS').fetchone()), ('other','e'))
            self.assertEqual(db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0], 9)
            self.assert_valid(db)

    def test_derived_duplicates_abort_without_dropping_any_questions(self):
        with connect(self.path) as db:
            self.question(db, 'a')
            self.question(db, 'b', exam=None, bank='second')
        with self.assertRaisesRegex(ValueError, 'Duplicate ExternalQuestionID within an exam'):
            upgrade_v9(self.path)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM QUEST_ESS').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0], 9)
            self.assertIn('ExamID', [r['name'] for r in db.execute('PRAGMA table_info(QUEST_ESS)')])

    def test_foreign_key_failure_rolls_back_table_views_triggers_and_repairs(self):
        with connect(self.path) as db:
            self.question(db, 'orphan')
        with connect(self.path) as db:
            db.execute('PRAGMA foreign_keys=OFF')
            db.execute("UPDATE QUEST_ESS SET BankID='missing' WHERE QuestionID='orphan'")
        with self.assertRaisesRegex(ValueError, 'foreign-key validation failed'):
            upgrade_v9(self.path)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0], 9)
            self.assertEqual(db.execute('SELECT BankID FROM QUEST_ESS').fetchone()[0], 'missing')
            self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='essential_bank_insert'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='question_exam_unique_insert'").fetchone())
            self.assertEqual(db.execute('SELECT count(*) FROM QUESTION_BANK').fetchone()[0], 1)

    def test_fresh_database_is_v10_and_preserves_extensions(self):
        fresh = Path(self.temp.name)/'fresh.db'
        initialize_database(fresh)
        with connect(fresh) as db:
            self.assertEqual(db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0], 10)
            self.assertNotIn('ExamID', [r['name'] for r in db.execute('PRAGMA table_info(QUEST_ESS)')])
            self.assert_valid(db)
        with connect(self.path) as db:
            db.execute('ALTER TABLE QUEST_ESS ADD COLUMN PrivateNote TEXT')
            db.execute('CREATE INDEX custom_question_note ON QUEST_ESS(PrivateNote)')
            self.question(db, 'extended')
            db.execute("UPDATE QUEST_ESS SET PrivateNote='retain me'")
        upgrade_v9(self.path)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT PrivateNote FROM QUEST_ESS').fetchone()[0], 'retain me')
            self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name='custom_question_note'").fetchone())
            self.assert_valid(db)


if __name__ == '__main__':
    unittest.main()
