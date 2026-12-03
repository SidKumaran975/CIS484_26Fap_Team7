"""Isolated API/routing tests: no real accounts, models, or database touched."""

import importlib.util
import asyncio
import threading
import time
import io
import json
import os
import sys
import tempfile
import unittest
import wave
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image
from docx import Document
from openpyxl import Workbook

from rag.config import Settings
from rag.media import MediaGenerator
from rag.profiles import profile_paths

ROOT = Path(__file__).resolve().parent.parent


def photo(color="red"):
    output = io.BytesIO()
    Image.new("RGB", (256, 256), color).save(output, format="PNG")
    return output.getvalue()


def voice():
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x10\x00" * 16000 * 6)
    return output.getvalue()


def question_document():
    output = io.BytesIO()
    document = Document()
    document.add_paragraph("Question 1: What is atomicity?")
    document.add_paragraph("Key points: all-or-nothing; rollback on failure")
    document.save(output)
    return output.getvalue()


class ProfessorMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.environment = patch.dict(os.environ, {
            "APP_DB_PATH": str(cls.root / "faculty.db"),
            "DB_PATH": str(cls.root / "faculty.db"),
            "FACULTY_EXAMS_DIR": str(cls.root / "exams"),
            "FACULTY_COURSE_STORAGE": str(cls.root / "courses"),
            "FACULTY_INDEX_STORAGE": str(cls.root / "indexes"),
            "FACULTY_MEDIA_STORAGE": str(cls.root / "profiles"),
            "ANALYTICS_DB_PATH": str(cls.root / "analytics.db"),
            "SESSION_DB_PATH": str(cls.root / "sessions.db"),
        })
        cls.environment.start()
        sys.path.insert(0, str(ROOT / "faculty-portal"))
        spec = importlib.util.spec_from_file_location("profile_test_portal", ROOT / "faculty-portal/app.py")
        cls.portal = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.portal)
        for name, role in (("prof_a", "faculty"), ("prof_b", "faculty"), ("student", "student")):
            cls.portal.auth.create_user(name, name, role, "test-password-123")

    @classmethod
    def tearDownClass(cls):
        cls.portal.ANALYTICS.close()
        cls.environment.stop()
        sys.path.remove(str(ROOT / "faculty-portal"))
        cls.temp.cleanup()

    def setUp(self):
        mode_patch = patch.dict(os.environ, {})
        mode_patch.start()
        self.addCleanup(mode_patch.stop)
        os.environ.pop("PUBLISH_BATCH_MEDIA", None)
        # Exercise real preparation/cache logic without loading the neural models.
        generator = MediaGenerator(Settings(media_mode="avatar", media_dir=self.root / self._testMethodName / "publish-media"))
        generator.avatar = self.root / "publish-avatar.png"
        generator.avatar.write_bytes(photo())
        media_patch = patch.object(self.portal, "PUBLISH_MEDIA", generator)
        media_patch.start()
        self.addCleanup(media_patch.stop)
        def render(command, cwd, label, **kwargs):
            if "--jobs-json" in command:
                jobs = json.loads(Path(command[command.index("--jobs-json") + 1]).read_text())
                for job in jobs:
                    Path(job.get("outfile") or job["output"]).write_bytes(b"prepared")
            else:
                flag = "--outfile" if "--outfile" in command else "--output"
                Path(command[command.index(flag) + 1]).write_bytes(b"prepared")
        render_patch = patch.object(generator, "_run", side_effect=render)
        self.renderer = render_patch.start()
        self.addCleanup(render_patch.stop)
        wording_patch = patch.object(self.portal.Evaluator, "reword_question", side_effect=lambda prompt, previous: "Please answer: " + prompt)
        self.reworder = wording_patch.start()
        self.addCleanup(wording_patch.stop)

    def test_background_publication_waits_for_all_fixed_clips(self):
        faculty = self.client("prof_a")
        eid = "exam_123456789a"
        payload = self.seed_exam(faculty, eid)
        payload["questions"].append({"id": "q2", "question": "Explain UDP"})
        completed = threading.Event()
        entered = threading.Event()
        render = self.renderer.side_effect
        def paused(*args, **kwargs):
            entered.set()
            if not completed.wait(5):
                raise RuntimeError("Timed out waiting for test release")
            render(*args, **kwargs)
        self.renderer.side_effect = paused
        try:
            job = faculty.post(f"/api/exams/{eid}/publish?background=true", json=payload).json()
            self.assertTrue(entered.wait(3))
            status = f"/api/exams/{eid}/publication/{job['job_id']}"
            self.assertEqual(faculty.get(status).json()["status"], "preparing")
            self.assertEqual(faculty.get(f"/api/exams/{eid}").status_code, 404)
        finally:
            completed.set()
        self.portal.PUBLISH_JOBS[eid][1].result(timeout=5)
        self.assertTrue(faculty.get(status).json()["ok"])
        self.assertEqual(self.renderer.call_count, 2)
        self.assertEqual([call.args[2] for call in self.renderer.call_args_list], ["XTTS batch", "Wav2Lip batch"])
        saved = faculty.get(f"/api/exams/{eid}").json()
        self.renderer.reset_mock()
        for q in saved["questions"]:
            self.portal.PUBLISH_MEDIA.generate(q["spoken_prompt"], saved.get("examiner"))
        self.renderer.assert_not_called()
        self.reworder.reset_mock()
        self.assertEqual(faculty.post(f"/api/exams/{eid}/publish", json=payload).status_code, 200)
        self.reworder.assert_not_called()
        self.renderer.assert_not_called()
        saved = faculty.get(f"/api/exams/{eid}").json()
        payload["questions"][1]["question"] = "Explain DNS"
        self.reworder.reset_mock()
        self.renderer.reset_mock()
        job_sizes = []
        def inspect_batch(command, cwd, label, **kwargs):
            jobs = json.loads(Path(command[command.index("--jobs-json") + 1]).read_text())
            job_sizes.append(len(jobs))
            render(command, cwd, label, **kwargs)
        self.renderer.side_effect = inspect_batch
        self.assertEqual(faculty.post(f"/api/exams/{eid}/publish", json=payload).status_code, 200)
        self.reworder.assert_called_once_with("Explain DNS", [])
        self.assertEqual(job_sizes, [1, 1])
        updated = faculty.get(f"/api/exams/{eid}").json()
        self.assertEqual(updated["questions"][0]["prepared_media_url"], saved["questions"][0]["prepared_media_url"])
        saved = updated
        payload["questions"][1]["question"] = "Explain DHCP"
        self.renderer.side_effect = RuntimeError("Failed to render")
        self.assertEqual(faculty.post(f"/api/exams/{eid}/publish", json=payload).status_code, 503)
        self.assertEqual(faculty.get(f"/api/exams/{eid}").json(), saved)

    def test_attainment_upload_publication_and_report(self):
        from rag.faculty import assessment_from_exam
        from rag.report import build_attainment_report
        faculty, student = self.client("prof_a"), self.client("student")
        eid = "exam_123456abcd"
        payload = self.seed_exam(faculty, eid)
        self.enroll_student(payload["course_id"])
        path = f"/api/exams/{eid}"
        headers = b"metric,met,partially_met,not_met\n"
        def upload(client, body):
            return client.post(path + "/attainment-metrics", files={"file": ("rubric.csv", headers + body, "text/csv")})

        row = b'Justification,"Explains why, using evidence",Names evidence only,No explanation\n'
        self.assertEqual(upload(student, row).status_code, 403)
        self.assertEqual(upload(self.client("prof_b"), row).status_code, 404)
        original = upload(faculty, row).json()["attainment_metrics"]
        self.assertEqual(upload(faculty, b"Missing criteria,,,").status_code, 400)
        self.assertEqual(faculty.get(path + "/edit").json()["attainment_metrics"], original)
        self.assertEqual(faculty.post(path + "/publish", json=payload).status_code, 200)
        published = faculty.get(path).json()
        self.assertEqual(faculty.post(path + "/assignments", json={"usernames":["student"]}).status_code, 200)
        self.assertNotIn("attainment_metrics", student.get(path).json())
        rubric = assessment_from_exam(published).questions[0].rubric
        self.assertEqual(rubric[-1].rating_descriptions["met"], "Explains why, using evidence")
        self.assertEqual(rubric[-1].id, "q1_M1_1")
        upload(faculty, b"Clarity,Clear,Somewhat clear,Unclear")
        self.assertEqual(faculty.get(path).json()["attainment_metrics"], original)
        with self.portal.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM EXAM_ATTAINMENT_METRIC WHERE ExamID=?", (eid,)).fetchone()[0], 2)
        saved = {"attainment_metrics": [{"criterion_id": rubric[-1].id, "text": rubric[-1].description,
                                        "rating_descriptions": rubric[-1].rating_descriptions}],
                 "criterion_results": [{"criterion_id": rubric[-1].id, "status": "partial"}]}
        report = build_attainment_report(published, {}, [{"question_id": "q1", "turn_number": 1, "evaluation_json": saved}])
        point = report["questions"][0]["attainment"]["key_points"][-1]
        self.assertEqual((point["text"], point["status"]), ("Justification", "partial"))

    def test_excel_question_rubrics_follow_the_matching_question(self):
        from rag.faculty import assessment_from_exam
        from rag.report import build_attainment_report

        faculty = self.client("prof_a")
        config = self.seed_exam(faculty, "exam_234567abcd")
        self.enroll_student(config["course_id"])
        template = faculty.get("/api/templates/question-rubric.xlsx")
        self.assertEqual(template.status_code, 200)
        response = faculty.post("/api/exams/import", data={"course_id": config["course_id"]},
                                files={"file": ("template.xlsx", template.content)})
        self.assertEqual(response.status_code, 200, response.text)
        exam = response.json()
        path = f"/api/exams/{exam['exam_id']}"
        questions = faculty.get(path + "/edit").json()["questions"]
        self.assertIn("attainment_rubric", questions[0])
        questions.append({"id": "q2", "question": "What does durability guarantee?", "key_points": ["Persistence"]})
        prompts = {q["id"]: q["question"] for q in questions}

        def preview(rows, client=faculty):
            book = Workbook()
            book.active.append(["Question", "Met", "Partially Met", "Not Met"])
            for row in rows:
                book.active.append(row)
            data = io.BytesIO()
            book.save(data)
            book.close()
            return client.post(path + "/question-rubrics/preview", data={"prompts": json.dumps(prompts)},
                               files={"file": ("scores.xlsx", data.getvalue())})

        rows = [[questions[1]["question"], "Committed data survives a crash", "Mentions persistence", "Says committed data is lost"],
                [questions[0]["question"], "Explains both balances roll back", "Identifies rollback", "The debit persists"]]
        self.assertEqual(preview(rows, self.client("prof_b")).status_code, 404)
        student = self.client("student")
        self.assertEqual(preview(rows, student).status_code, 403)
        self.assertEqual(preview([rows[0], ["Unknown question?", "a", "b", "c"]]).status_code, 400)
        self.assertEqual(faculty.get(path + "/edit").json()["questions"], exam["questions"])
        response = preview(rows)
        self.assertEqual(response.status_code, 200, response.text)
        for question in questions:
            question["attainment_rubric"] = response.json()["rubrics"][question["id"]]
        payload = {**config, "num_questions": 2, "questions": questions}
        self.assertEqual(faculty.put(path, json=payload).status_code, 200)
        self.assertEqual(faculty.get(path + "/edit").json()["questions"], questions)
        self.assertEqual(faculty.post(path + "/publish", json=payload).status_code, 200)
        published = faculty.get(path).json()
        self.assertEqual(faculty.post(path + "/assignments", json={"usernames":["student"]}).status_code, 200)
        self.assertTrue(all("attainment_rubric" not in q for q in student.get(path).json()["questions"]))
        scored = assessment_from_exam(published).questions
        self.assertEqual([len(q.rubric) for q in scored], [1, 1])
        self.assertEqual([q.rubric[0].rating_descriptions["met"] for q in scored], [rows[1][1], rows[0][1]])
        first = scored[0].rubric[0]
        saved = {"attainment_metrics": [{"criterion_id": first.id, "text": first.description,
                                         "scope": first.scope, "rating_descriptions": first.rating_descriptions}],
                 "criterion_results": [{"criterion_id": first.id, "status": "partial"}]}
        report = build_attainment_report(published, {}, [{"question_id": scored[0].id, "evaluation_json": saved}])
        points = [q["attainment"]["key_points"] for q in report["questions"]]
        self.assertEqual([len(items) for items in points], [1, 1])
        self.assertEqual([items[0]["status"] for items in points], ["partial", "not_assessed"])
        self.assertEqual(points[1][0]["rating_descriptions"]["met"], rows[0][1])

    def client(self, name):
        client = TestClient(self.portal.app)
        response = client.post("/api/login", json={"username": name, "password": "test-password-123"})
        self.assertEqual(response.status_code, 200)
        self.addCleanup(client.close)
        return client

    def upload(self, client, color="red", audio=None):
        return client.post("/api/profile/media", files={
            "photo": ("face.png", photo(color), "image/png"),
            "voice": ("voice.wav", voice() if audio is None else audio, "audio/wav"),
        })

    def seed_exam(self, client, exam_id):
        course = client.post("/api/courses", json={"code": "TEST", "name": "Test course"}).json()
        cid = course["id"]
        manifest = self.portal.course_index_dir(cid).parent / "manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"course_id": cid, "embedding_model": self.portal.EMBED_MODEL}))
        with self.portal.db() as db:
            db.execute("INSERT INTO exams (id,course_id,status) VALUES (?,?,'draft')", (exam_id, cid))
        return {"course_id": cid, "title": "Test", "num_questions": 1,
                "questions": [{"id": "q1", "question": "Explain TCP", "key_points": ["Reliable"]}]}

    def enroll_student(self, course_id, username="student"):
        with self.portal.db() as connection:
            student_id = connection.execute(
                'SELECT UserID FROM "USER" WHERE UserName=?', (username,)
            ).fetchone()[0]
            connection.execute(
                "INSERT OR IGNORE INTO USER_COURSE(UserID,CourseID) VALUES(?,?)",
                (student_id, course_id),
            )

    def test_access_validation_and_private_previews(self):
        self.assertEqual(TestClient(self.portal.app).get("/api/profile/media").status_code, 401)
        student = self.client("student")
        self.assertEqual(self.upload(student).status_code, 403)
        a, b = self.client("prof_a"), self.client("prof_b")
        self.assertEqual(self.upload(a, audio=b"not a WAV").status_code, 400)
        oversized = a.post("/api/profile/media", files={"photo": ("x.png", b"x" * (10 * 1024 * 1024 + 1)), "voice": ("x.wav", voice())})
        self.assertEqual(oversized.status_code, 413)
        self.assertEqual(self.upload(a).status_code, 200)
        self.assertEqual(self.upload(b, "blue").status_code, 200)
        self.assertNotEqual(a.get("/api/profile/media/photo").content, b.get("/api/profile/media/photo").content)
        self.assertEqual(student.get("/api/profile/media/voice").status_code, 403)
        self.assertEqual(a.get("/api/profile/media/voice").content, voice())

    def test_faculty_enrolls_existing_accounts_then_assigns_exam_access(self):
        faculty = self.client("prof_a")
        course = faculty.post("/api/courses", json={"code": "ROSTER", "name": "Roster Test"}).json()
        self.portal.auth.create_user("roster.new", "Roster New", "student", "roster-password")
        with patch.object(
            self.portal, "parse_assignment_workbook", return_value=["student", "missing.student"]
        ):
            rejected = faculty.post(
                f"/api/courses/{course['id']}/students/xlsx",
                files={"file": ("roster.xlsx", b"fixture", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertEqual(faculty.get(f"/api/courses/{course['id']}/students").json()["students"], [])
        with patch.object(
            self.portal, "parse_assignment_workbook", return_value=["student", "roster.new"]
        ):
            response = faculty.post(
                f"/api/courses/{course['id']}/students/xlsx",
                files={
                    "file": (
                        "roster.xlsx",
                        b"workbook fixture",
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["added"], 2)
        self.assertEqual(len(response.json()["students"]), 2)
        # Course enrollment never changes an existing account or password.
        self.assertEqual(
            TestClient(self.portal.app).post(
                "/api/login", json={"username": "student", "password": "test-password-123"}
            ).status_code,
            200,
        )

        exam_id = "exam_8888888888"
        with self.portal.db() as connection:
            connection.execute(
                "INSERT INTO exams(id,course_id,status) VALUES (?,?,'draft')", (exam_id, course["id"])
            )
            student_id = connection.execute(
                'SELECT UserID FROM "USER" WHERE UserName=?', ("student",)
            ).fetchone()[0]
            self.assertFalse(self.portal.can_start_exam(connection, exam_id, student_id))
        with patch.object(
            self.portal, "parse_assignment_workbook", return_value=["student", "roster.new"]
        ):
            response = faculty.post(
                f"/api/exams/{exam_id}/assignments/xlsx",
                files={
                    "file": (
                        "assignments.xlsx",
                        b"workbook fixture",
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["assigned_students"], 2)

    def test_overlapping_index_requests_leave_event_loop_responsive(self):
        lock = threading.Lock()
        loop_thread = threading.get_ident()
        lifecycle_threads = []

        class BlockingIndex:
            def __init__(self, *args):
                lifecycle_threads.append(threading.get_ident())
                if threading.get_ident() == loop_thread:
                    raise AssertionError("Index lock acquisition blocks the event loop")
                if not lock.acquire(timeout=2):
                    raise AssertionError("Index lock was not released")

            def rebuild(self, *args):
                time.sleep(0.1)
                return {"document_count": 1, "chunk_count": 1}

            def close(self):
                lifecycle_threads.append(threading.get_ident())
                lock.release()

        async def exercise():
            ticks = 0
            tasks = [asyncio.create_task(self.portal.rebuild_course_index("test", {}))
                     for _ in range(2)]
            while not all(task.done() for task in tasks):
                ticks += 1
                await asyncio.sleep(0.01)
            results = await asyncio.gather(*tasks)
            self.assertTrue(all(result["ready"] for result in results))
            self.assertGreater(ticks, 5)

        with patch.object(self.portal, "CourseIndex", BlockingIndex), patch.object(
            self.portal, "get_course", return_value={"id": "test", "code": "TEST"}
        ):
            asyncio.run(exercise())
        self.assertTrue(all(t != loop_thread for t in lifecycle_threads))

    def test_faculty_imports_premade_questions_as_draft(self):
        faculty = self.client("prof_a")
        course = faculty.post(
            "/api/courses", json={"code": "DOCX", "name": "Import Test"}
        ).json()
        response = faculty.post(
            "/api/exams/import-docx",
            data={
                "course_id": course["id"],
                "title": "Premade Midterm",
                "seconds_per_question": "180",
            },
            files={
                "file": (
                    "questions.docx",
                    question_document(),
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        imported = response.json()
        self.assertEqual(imported["question_count"], 1)
        self.assertEqual(imported["questions"][0]["key_points"], ["all-or-nothing", "rollback on failure"])
        draft = faculty.get(f"/api/exams/{imported['exam_id']}/edit").json()
        self.assertEqual(draft["status"], "draft")
        self.assertEqual(draft["questions"][0]["question"], "What is atomicity?")

        csv_response = faculty.post(
            "/api/exams/import",
            data={"course_id": course["id"], "title": "CSV Quiz"},
            files={
                "file": (
                    "questions.csv",
                    b"Question,Key Points\nHow does HTTPS work?,TLS; certificates\n",
                    "text/csv",
                )
            },
        )
        self.assertEqual(csv_response.status_code, 200, csv_response.text)
        self.assertEqual(csv_response.json()["question_count"], 1)

    def test_publish_snapshots_replacement_and_ownership(self):
        a, b = self.client("prof_a"), self.client("prof_b")
        first = self.upload(a).json()["version"]
        eid = "exam_0123456789"
        payload = self.seed_exam(a, eid)
        self.assertEqual(b.post(f"/api/exams/{eid}/publish", json=payload).status_code, 404)
        self.assertEqual(a.post(f"/api/exams/{eid}/publish", json=payload).status_code, 200)
        exam_path = self.portal.EXAMS_DIR / f"{eid}.json"
        saved = json.loads(exam_path.read_text())
        self.assertEqual(saved["examiner"]["media_version"], first)
        second = self.upload(a, "green").json()["version"]
        self.assertNotEqual(first, second)
        self.assertEqual(a.get(f'/api/exams/{eid}').json()['examiner']['media_version'],first)
        with self.portal.db() as db:
            owner = db.execute("SELECT id FROM users WHERE username='prof_a'").fetchone()[0]
            self.assertEqual(db.execute('SELECT count(*) FROM AVATAR WHERE UserID=?',(owner,)).fetchone()[0],1)
        self.assertEqual(json.loads(exam_path.read_text()), saved)
        self.assertTrue(all(p.is_file() for p in profile_paths(saved["professor_id"], first)))
        with self.portal.db() as db:
            row = db.execute("SELECT professor_id,media_version FROM exams WHERE id=?", (eid,)).fetchone()
        self.assertEqual(row["media_version"], first)
        self.assertEqual(a.post(f"/api/exams/{eid}/publish", json=payload).status_code, 200)
        self.assertEqual(json.loads(exam_path.read_text())["examiner"]["media_version"], second)
        self.portal.init_db()  # Migration is safe to repeat.

    def test_user_identity_fields_are_saved(self):
        self.portal.auth.create_user('identity-test','', 'student','test-password-123',
                                     first_name='Taylor',last_name='Jones',email='taylor@example.test')
        with self.portal.db() as db:
            row = db.execute('SELECT FirstName,LastName,Email,DisplayName FROM "USER" WHERE UserName=?',('identity-test',)).fetchone()
        self.assertEqual(tuple(row),('Taylor','Jones','taylor@example.test','Taylor Jones'))

    def test_user_full_name_is_split_into_first_and_last(self):
        for index,(display,first,last) in enumerate((
            ('John Smith','',''),('  John   Smith  ','',''),
            ('','John Smith',''),('John Smith','John',''),
        )):
            username=f'full-name-{index}'
            self.portal.auth.create_user(username,display,'student','test-password-123',first_name=first,last_name=last)
            with self.portal.db() as c:
                row=c.execute('SELECT FirstName,LastName FROM "USER" WHERE UserName=?',(username,)).fetchone()
            self.assertEqual(tuple(row),('John','Smith'))

    def test_saved_student_audio_can_be_played_only_by_owning_faculty(self):
        faculty=self.client('prof_a')
        eid='exam_5555555555'
        payload=self.seed_exam(faculty,eid)
        self.assertEqual(faculty.post(f'/api/exams/{eid}/publish',json=payload).status_code,200)
        store=self.portal.TRANSCRIPTS
        session=store.create(payload['course_id'],eid,initial_prompt='Explain TCP')
        recording=self.root/'student-answer.webm'
        recording.write_bytes(b'recorded student answer')
        evaluation = {"criterion_results": [{"criterion_id": "q1_R1", "status": "met",
                      "student_evidence": "Reliable delivery", "reason": "Explains reliability"}],
                      "uncertainty": "low", "misconceptions": []}
        turn=store.record_turn_and_update(session['id'],'q1','Explain TCP','Reliable delivery',evaluation,[],
                                         'move_on',1,0,True,recording={'path':str(recording),'format':'audio/webm'})
        report=faculty.get('/api/transcripts').json()
        saved=next(s for s in report['sessions'] if s['id']==session['id'])
        audio=saved['messages'][1]['recording']
        self.assertEqual(audio['url'],f'/api/recordings/{turn}')
        response=faculty.get(audio['url'])
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.content,recording.read_bytes())
        report_url = f'/api/reports/{session["id"]}'
        attainment = faculty.get(report_url)
        self.assertEqual(attainment.status_code, 200)
        self.assertEqual(attainment.json()['totals']['key_points_met'], 1)
        self.assertTrue(attainment.json()['completed'])
        self.assertTrue(all(r['url'] is None for r in attainment.json()['recordings']))
        self.assertEqual(attainment.json()['questions'][0]['exchanges'][0]['response'], 'Reliable delivery')
        self.assertEqual(faculty.get(f'/reports/{session["id"]}').status_code, 200)
        # Reports must use the database publication, not an editable draft or export.
        (self.portal.EXAMS_DIR/f'{eid}.json').unlink()
        with self.portal.db() as c:
            c.execute('UPDATE exams SET questions=? WHERE id=?',
                      (json.dumps([{'id':'new','question':'draft change'}]),eid))
        self.assertEqual(faculty.get(report_url).json(), attainment.json())
        self.assertEqual(self.client('prof_b').get(report_url).status_code, 404)
        self.assertEqual(self.client('student').get(report_url).status_code, 403)
        self.assertEqual(self.client('prof_b').get(audio['url']).status_code,404)
        self.assertEqual(self.client('student').get(audio['url']).status_code,403)
        with TestClient(self.portal.app) as anonymous:
            self.assertEqual(anonymous.get(audio['url']).status_code,401)
            self.assertEqual(anonymous.get(report_url).status_code,401)

    def test_student_upload_is_retained_and_linked_after_transcription(self):
        faculty=self.client('prof_a')
        eid='exam_6666666666'
        payload=self.seed_exam(faculty,eid)
        store=self.portal.TRANSCRIPTS
        session=store.create(payload['course_id'],eid,initial_prompt='Explain TCP')
        interaction=store.prepare_interaction(session['id'],'q1','Explain TCP')
        from rag.recordings import FullRecordingStore
        FullRecordingStore(store.path,self.root/'full-recordings').start(session['id'],'2026-01-01T00:00:00Z')
        store.timing_event(session['id'],interaction,'question_start','2026-01-01T00:00:00+00:00')
        store.timing_event(session['id'],interaction,'question_end','2026-01-01T00:00:01+00:00')
        def submit(session_id,transcript,recording):
            turn=store.record_turn_and_update(session_id,'q1','Explain TCP',transcript,{},[],
                                             'move_on',1,0,True,recording=recording)
            return {'turn_id':turn,'question_id':'q1','completed':True}
        engine=SimpleNamespace(submit_response=submit,exam_id=eid,sessions=store,
            assessment=SimpleNamespace(course_id=payload['course_id']),examiner=None,close=lambda:None)
        directory=self.root/'answer-recordings'
        with patch.dict(os.environ,{'RECORDINGS_DIR':str(directory),'RETAIN_AUDIO':'false'}), \
             patch.dict(sys.modules,{'faster_whisper':SimpleNamespace(WhisperModel=object)}):
            spec=importlib.util.spec_from_file_location('test_student_audio_app',ROOT/'speech-to-text/app.py')
            student=importlib.util.module_from_spec(spec)
            spec.loader.exec_module(student)
        student.app.dependency_overrides[student.require_portal_student]=lambda:{'id':123,'role':'student'}
        student.app.state.settings=Settings()
        student.app.state.analytics=self.portal.ANALYTICS
        student.app.state.manager=SimpleNamespace(engine_for_session=lambda *args:engine)
        student.app.state.whisper=object()
        student.app.state.media=None
        # No context manager: do not start real models in this routing test.
        client=TestClient(student.app)
        self.addCleanup(client.close)
        with patch.object(student,'transcribe_audio',return_value='Reliable delivery'):
            response=client.post('/api/answers',data={'session_id':session['id'],'interaction_id':interaction,
                'response_start':'2026-01-01T00:00:02Z','response_end':'2026-01-01T00:00:05Z'},
                                 files={'audio':('answer.webm',b'recorded speech','audio/webm')})
        self.assertEqual(response.status_code,200,response.text)
        with self.portal.db() as c:
            row=c.execute('SELECT AudioFilePath,FileFormat FROM RESP_REC WHERE ResponseID=?',
                          (response.json()['turn_id'],)).fetchone()
        self.assertEqual(Path(row['AudioFilePath']).read_bytes(),b'recorded speech')
        self.assertEqual(row['FileFormat'],'audio/webm')

    def test_full_and_question_recordings_require_owning_faculty(self):
        faculty=self.client('prof_a')
        payload=self.seed_exam(faculty,'exam_7777777777')
        self.assertEqual(faculty.post('/api/exams/exam_7777777777/publish', json=payload).status_code, 200)
        store=self.portal.TRANSCRIPTS
        session=store.create(payload['course_id'],'exam_7777777777')
        interaction=store.prepare_interaction(session['id'],'q1','Explain TCP')
        video=self.root/'audit-question.mp4'
        video.write_bytes(b'question video')
        full=self.root/'audit-full.webm'
        full.write_bytes(b'full recording')
        store.question_media(session['id'],str(video))
        with self.portal.db() as c:
            c.execute("INSERT INTO RECORDING(RecordingID,SessionID,RecordingPath,RecordingStatus) VALUES(?,?,?,'complete')",
                (session['id'],session['id'],str(full)))
        for url,expected in ((f"/api/question-videos/{interaction}",b'question video'),
                             (f"/api/full-recordings/{session['id']}",b'full recording')):
            self.assertEqual(faculty.get(url).content,expected)
            self.assertEqual(self.client('prof_b').get(url).status_code,404)
            self.assertEqual(self.client('student').get(url).status_code,403)
            with TestClient(self.portal.app) as anonymous:
                self.assertEqual(anonymous.get(url).status_code,401)
        report_url = f"/api/reports/{session['id']}"
        report = faculty.get(report_url)
        self.assertEqual(report.status_code, 200)
        recordings = report.json()['recordings']
        self.assertEqual(len(recordings), 1)
        self.assertEqual(recordings[0]['url'], f"/api/full-recordings/{session['id']}")
        self.assertEqual(recordings[0]['status'], 'complete')
        self.assertNotIn(str(full), report.text)
        self.assertEqual(self.client('prof_b').get(report_url).status_code, 404)

    def test_database_publication_survives_export_loss_and_draft_edits(self):
        faculty = self.client('prof_a')
        eid = 'exam_4444444444'
        payload = self.seed_exam(faculty,eid)
        self.enroll_student(payload['course_id'])
        self.assertEqual(faculty.post(f'/api/exams/{eid}/publish',json=payload).status_code,200)
        published = faculty.get(f'/api/exams/{eid}').json()
        (self.portal.EXAMS_DIR/f'{eid}.json').unlink()
        with self.portal.db() as c:
            c.execute('UPDATE exams SET questions=? WHERE id=?', (json.dumps([{'id':'new','question':'draft change'}]),eid))
        self.assertEqual(faculty.get(f'/api/exams/{eid}').json(),published)
        student = self.client('student')
        self.assertEqual(student.get(f'/api/exams/{eid}').status_code,404)
        self.assertEqual(faculty.post(f'/api/exams/{eid}/assignments',json={'usernames':['student']}).status_code,200)
        response = student.get(f'/api/exams/{eid}')
        self.assertEqual(response.status_code,200)
        self.assertNotIn('key_points',response.json()['questions'][0])

    def test_legacy_publish_and_media_routing_cache(self):
        # A newly created faculty account without uploads still uses legacy media.
        self.portal.auth.create_user("legacy", "Legacy", "faculty", "test-password-123")
        legacy = self.client("legacy")
        payload = self.seed_exam(legacy, "exam_1111111111")
        self.assertEqual(legacy.post("/api/exams/exam_1111111111/publish", json=payload).status_code, 200)
        self.assertIsNone(json.loads((self.portal.EXAMS_DIR / "exam_1111111111.json").read_text())["examiner"])
        a, b = self.client("prof_a"), self.client("prof_b")
        va, vb = self.upload(a).json()["version"], self.upload(b, "blue").json()["version"]
        with self.portal.db() as db:
            ids = dict(db.execute("SELECT username,id FROM users"))
        generator = MediaGenerator(Settings(media_dir=self.root / "generated", media_mode="avatar"))
        generator.avatar = self.root / "default-avatar.png"
        generator.avatar.unlink(missing_ok=True)
        with patch.object(generator, "_run") as run:
            with self.assertRaisesRegex(ValueError, "Default avatar image is missing"):
                generator.generate("Question")
            run.assert_not_called()
        commands = []
        def render(command, cwd, label):
            commands.append(command)
            output_flag = "--output" if "--output" in command else "--outfile"
            Path(command[command.index(output_flag) + 1]).write_bytes(b"media")
        ea = {"professor_id": ids["prof_a"], "media_version": va}
        eb = {"professor_id": ids["prof_b"], "media_version": vb}
        with patch.object(generator, "_run", side_effect=render):
            url_a = generator.generate("Question", ea)
            self.assertEqual(generator.generate("Question", ea), url_a)
            url_b = generator.generate("Question", eb)
            generator.avatar.write_bytes(photo())
            legacy_url = generator.generate("Question")
        self.assertEqual(len(commands), 6)
        self.assertEqual(len({url_a, url_b, legacy_url}), 3)
        face, audio = profile_paths(ids["prof_a"], va)
        self.assertEqual(commands[0][commands[0].index("--reference-audio") + 1], str(audio))
        self.assertEqual(commands[1][commands[1].index("--face") + 1], str(face))
        with self.assertRaises(ValueError):
            generator.generate("Question", {"professor_id": ids["prof_a"], "media_version": "0" * 64})
        with self.assertRaises(ValueError):
            profile_paths(1, "../../private")

    def test_faculty_can_only_read_transcripts_for_owned_exams(self):
        a, b = self.client("prof_a"), self.client("prof_b")
        exam_a, exam_b = "exam_2222222222", "exam_3333333333"
        self.seed_exam(a, exam_a)
        self.seed_exam(b, exam_b)
        session_a = self.portal.TRANSCRIPTS.create(
            "course-a",
            exam_a,
            student_id=3,
            student_username="student",
            student_name="Test Student",
            initial_prompt="Explain TCP.",
        )
        self.portal.TRANSCRIPTS.record_turn_and_update(
            session_id=session_a["id"], question_id="q1",
            prompt="Explain TCP.", transcript="TCP provides reliable delivery.",
            evaluation={}, retrieved=[], action="move_on", question_index=1,
            follow_up_count=0, completed=True,
        )
        self.portal.TRANSCRIPTS.create(
            "course-b", exam_b, student_name="Other Student",
            initial_prompt="Private prompt",
        )

        response = a.get("/api/transcripts")
        self.assertEqual(response.status_code, 200)
        sessions = response.json()["sessions"]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["exam_id"], exam_a)
        self.assertEqual(sessions[0]["student_name"], "Test Student")
        self.assertEqual(
            sessions[0]["messages"][1]["text"],
            "TCP provides reliable delivery.",
        )
        self.assertEqual(self.client("student").get("/api/transcripts").status_code, 403)


if __name__ == "__main__":
    unittest.main()
