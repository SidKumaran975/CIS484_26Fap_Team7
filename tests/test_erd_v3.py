import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from rag.database import connect, initialize_database
from rag.sessions import SessionStore
from rag.recordings import FullRecordingStore


class RecordingERDTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'exam.db'

    def seed(self, version=6):
        initialize_database(self.path,target_version=version)
        with connect(self.path) as c:
            c.execute("INSERT INTO users VALUES(1,'prof','Professor','faculty','hash','now')")
            c.execute("INSERT INTO users VALUES(2,'student','Student','student','hash','now')")
            c.execute("INSERT INTO courses VALUES('course',1,'CIS','Course','Fall','now')")
            c.execute("INSERT INTO USER_COURSE VALUES(2,'course')")
            c.execute("INSERT INTO exams(id,course_id,professor_id,title,settings,questions,status) VALUES('exam','course',1,'Exam','{}',?,'published')",
                (json.dumps([{'id':'Q1','question':'Explain transactions','key_points':['atomicity']}]),))

    def test_followup_essential_question_and_selected_transcript(self):
        self.seed()
        store=SessionStore(self.path)
        s=store.create('course','exam',student_id=2)
        interaction=store.prepare_interaction(s['id'],'Q1','What happens on failure?','Explain atomicity and rollback.')
        store.timing_event(s['id'],interaction,'question_start','2026-01-01T00:00:01+00:00')
        store.timing_event(s['id'],interaction,'question_end','2026-01-01T00:00:03+00:00')
        store.record_turn_and_update(s['id'],'Q1','What happens on failure?','Rollback',{'feedback':'Correct'},[],'move_on',1,0,True,
            recording={'path':'answer.webm','format':'audio/webm','start_time':'2026-01-01T00:00:04+00:00','end_time':'2026-01-01T00:00:06+00:00','interaction_id':interaction})
        # Background lip-sync can finish after the answer has already been saved.
        store.question_media(s['id'], 'followup.mp4', interaction_id=interaction)
        with connect(self.path) as c:
            row=c.execute('SELECT * FROM INTERACTION').fetchone()
            self.assertEqual(row['ActualQuestionVid'], 'followup.mp4')
            essential=c.execute('SELECT * FROM QUEST_ESS WHERE QuestionID=?',(row['QuestionID'],)).fetchone()
            self.assertEqual(essential['BankID'],'exam')
            self.assertEqual(essential['QuestionText'],'Explain transactions')
            self.assertEqual(row['EssentialQuestion'],'Explain atomicity and rollback.')
            self.assertEqual(c.execute('SELECT count(*) FROM QUEST_ESS').fetchone()[0],1)
            self.assertEqual(row['PickedTransID'],interaction)
            self.assertGreaterEqual(row['EndTime'],'2026-01-01T00:00:06+00:00')
            c.execute('INSERT INTO CLIP_TRANS VALUES(?,?,?)',('alternate',interaction,'Alternate transcript'))
            self.assertEqual(c.execute('SELECT transcript FROM assessment_turns').fetchone()[0],'Rollback')
            c.execute('UPDATE INTERACTION SET PickedTransID=? WHERE InteractionID=?',('alternate',interaction))
            self.assertEqual(c.execute('SELECT transcript FROM assessment_turns').fetchone()[0],'Alternate transcript')
        messages=store.list_for_exams(['exam'])[0]['messages']
        self.assertEqual(messages[0]['essential_question'],'Explain atomicity and rollback.')
        self.assertEqual(messages[1]['evaluation']['feedback'],'Correct')

    def test_cross_interaction_selection_rejected(self):
        self.seed()
        store=SessionStore(self.path)
        ids=[]
        for _ in range(2):
            session=store.create('course','exam')
            ids.append(store.record_turn_and_update(session['id'],'Q1','Question','Answer',{},[],'move_on',1,0,True))
        with self.assertRaises(sqlite3.IntegrityError), connect(self.path) as c:
            c.execute('UPDATE INTERACTION SET PickedTransID=? WHERE InteractionID=?',(ids[0],ids[1]))

    def test_full_recording_retries_missing_chunks_and_interruption(self):
        self.seed()
        sessions=SessionStore(self.path)
        session=sessions.create('course','exam')
        store=FullRecordingStore(self.path,Path(self.temp.name)/'recordings')
        store.start(session['id'],'2026-01-01T00:00:00Z')
        store.chunk(session['id'],1,b'second')
        store.chunk(session['id'],1,b'second')
        with self.assertRaises(ValueError):store.chunk(session['id'],1,b'conflict')
        with self.assertRaises(ValueError):store.finish(session['id'],2,'2026-01-01T00:00:10Z',True)
        store.chunk(session['id'],0,b'first')
        with self.assertRaises(ValueError):store.finish(session['id'],2,'2026-01-01T00:00:10Z')
        store.finish(session['id'],2,'2026-01-01T00:00:10Z',True)
        with connect(self.path) as c:
            row=c.execute('SELECT * FROM RECORDING').fetchone()
            self.assertEqual(row['RecordingStatus'],'interrupted')
            self.assertEqual(Path(row['RecordingPath']).read_bytes(),b'firstsecond')
            self.assertEqual(c.execute('SELECT SessionStatus FROM "SESSION"').fetchone()[0],'interrupted')

    def test_migration_failure_rolls_back_schema(self):
        self.seed(2)
        with connect(self.path) as c:
            c.execute('PRAGMA foreign_keys=OFF')
            c.execute("UPDATE COURSE SET UserID=999")
        with self.assertRaises(ValueError):initialize_database(self.path)
        with connect(self.path) as c:
            self.assertEqual(c.execute('SELECT max(version) FROM schema_migrations').fetchone()[0],2)
            self.assertIsNone(c.execute("SELECT 1 FROM sqlite_master WHERE name='CLIP_RESP'").fetchone())

if __name__ == '__main__':
    unittest.main()
