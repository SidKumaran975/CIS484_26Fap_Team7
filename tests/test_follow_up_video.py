"""Follow-up API returns playable avatar video and retries without regrading."""
import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from rag.analytics import AnalyticsStore
from rag.config import Settings
# Load native dependencies before the temporary Faster Whisper import stub.
import rag.faculty
from rag.database import connect
from rag.media import MediaGenerator
from rag.profiles import profile_paths
from rag.recordings import FullRecordingStore
from rag.sessions import SessionStore


class FollowUpVideoTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = Settings(session_db_path=self.root/'app.db', media_dir=self.root/'media', media_mode='avatar')
        self.sessions = SessionStore(self.settings.session_db_path)
        with connect(self.sessions.path) as db:
            db.execute("INSERT INTO users VALUES(2,'student','Student','student','hash','now')")
        environment = patch.dict(os.environ, {'RECORDINGS_DIR': str(self.root/'recordings'),
                                              'FACULTY_MEDIA_STORAGE': str(self.root/'profiles')})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('FOLLOW_UP_PLAYBACK', None)
        self.examiner = {'professor_id': 1, 'media_version': 'a'*64}
        photo, voice = profile_paths(1, 'a'*64)
        photo.parent.mkdir(parents=True)
        photo.write_bytes(b'professor photo')
        voice.write_bytes(b'professor voice')
        with patch.dict('sys.modules', {'faster_whisper': SimpleNamespace(WhisperModel=object)}):
            spec = importlib.util.spec_from_file_location('follow_up_video_app', Path(__file__).resolve().parents[1]/'speech-to-text/app.py')
            self.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.module)
        self.app = self.module.app
        self.app.dependency_overrides[self.module.require_portal_student] = lambda: {'id': 2}
        self.app.state.settings = self.settings
        self.app.state.whisper = object()
        self.app.state.analytics = AnalyticsStore(self.sessions.path, 30)
        self.addCleanup(self.app.state.analytics.close)
        self.media = MediaGenerator(self.settings)
        self.app.state.media = self.media
        renderer = patch.object(self.media, '_run', side_effect=self.render)
        self.render_mock = renderer.start()
        self.addCleanup(renderer.stop)
        generator = patch.object(self.media, 'generate', wraps=self.media.generate)
        self.generate_mock = generator.start()
        self.addCleanup(generator.stop)
        self.app.state.manager = SimpleNamespace(sessions=self.sessions,
            engine_for_session=lambda *args: self.engine,
            session_for_student=lambda sid, uid: self.sessions.get(sid))
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    @staticmethod
    def render(command, cwd, label, **kwargs):
        flag = '--outfile' if '--outfile' in command else '--output'
        Path(command[command.index(flag)+1]).write_bytes(b'finished mp4' if flag == '--outfile' else b'voice audio')

    def session_and_engine(self, action='probe'):
        session = self.sessions.create('course', student_id=2)
        sid = session['id']
        current = self.sessions.prepare_interaction(sid, 'Q1', 'Initial question')
        FullRecordingStore(self.sessions.path, self.root/'full-recordings').start(sid, '2026-01-01T00:00:00Z')
        self.sessions.timing_event(sid, current, 'question_start', '2026-01-01T00:00:00+00:00')
        self.sessions.timing_event(sid, current, 'question_end', '2026-01-01T00:00:01+00:00')
        prompt = 'Follow-up for '+action
        def submit(session_id, transcript, recording):
            turn = self.sessions.record_turn_and_update(sid, 'Q1', 'Initial question', transcript,
                {}, [], action, 0, 1, False, prompt, recording)
            following = self.sessions.prepare_interaction(sid, 'Q1', prompt)
            return {'session_id': sid, 'interaction_id': following, 'turn_id': turn,
                    'question_id': 'Q1', 'next_prompt': prompt, 'action': action, 'completed': False}
        self.engine = SimpleNamespace(submit_response=Mock(side_effect=submit), exam_id=None,
            assessment=SimpleNamespace(course_id='course'), examiner=self.examiner,
            sessions=self.sessions, close=Mock())
        return sid, current

    def answer(self, sid, interaction):
        with patch.object(self.module, 'transcribe_audio', return_value='Saved student answer'):
            response = self.client.post('/api/answers', data={'session_id': sid, 'interaction_id': interaction,
                'response_start': '2026-01-01T00:00:02Z', 'response_end': '2026-01-01T00:00:05Z'},
                files={'audio': ('answer.webm', b'speech', 'audio/webm')})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def assert_video(self, sid, interaction, result):
        self.assertTrue(result['media_url'].endswith('.mp4'))
        self.assertIsNone(result['replay_video_url'])
        self.assertIsNone(result['media_error'])
        clip = self.client.get(result['media_url'])
        self.assertEqual(clip.status_code, 200)
        self.assertEqual(clip.headers['content-type'], 'video/mp4')
        self.assertEqual(clip.content, b'finished mp4')
        with connect(self.sessions.path) as db:
            retained = db.execute('SELECT ActualQuestionVid FROM INTERACTION WHERE InteractionID=?', (interaction,)).fetchone()[0]
        self.assertEqual(Path(retained).read_bytes(), b'finished mp4')
        self.assertIn(sid, str(retained))

    def test_follow_up_actions_return_video_for_first_playback(self):
        for action in ('probe', 'clarify', 'deepen'):
            with self.subTest(action=action):
                sid, current = self.session_and_engine(action)
                self.generate_mock.reset_mock()
                result = self.answer(sid, current)
                self.assert_video(sid, result['interaction_id'], result)
                self.generate_mock.assert_called_once_with('Follow-up for '+action, examiner=self.examiner)
                self.engine.submit_response.assert_called_once()
                self.engine.close.assert_called_once()

    def test_failed_render_can_retry_without_grading_the_answer_again(self):
        sid, current = self.session_and_engine()
        def fail_video(command, cwd, label, **kwargs):
            if '--outfile' in command:
                raise RuntimeError('Wav2Lip render failed')
            self.render(command, cwd, label)
        self.render_mock.side_effect = fail_video
        result = self.answer(sid, current)
        self.assertIsNone(result['media_url'])
        self.assertIn('Your answer was saved', result['media_error'])
        with connect(self.sessions.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM CLIP_TRANS').fetchone()[0], 1)
        self.render_mock.side_effect = self.render
        with patch.object(self.module, 'load_published_exam', return_value=({'examiner': self.examiner}, None)):
            retry = self.client.post(f'/api/sessions/{sid}/question-media/{result["interaction_id"]}')
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assert_video(sid, result['interaction_id'], retry.json())
        self.engine.submit_response.assert_called_once()
        with connect(self.sessions.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM CLIP_TRANS').fetchone()[0], 1)

    def test_prepared_fixed_question_video_is_still_reused(self):
        url = self.media.generate('Prepared initial question', self.examiner)
        self.render_mock.reset_mock()
        response = self.module.add_media({'prompt': 'Prepared initial question', 'completed': False,
                                         'replay_video_url': '/stale.mp4'}, self.media, 'prompt', self.examiner)
        self.assertEqual(response['media_url'], url)
        self.assertIsNone(response['replay_video_url'])
        self.render_mock.assert_not_called()


if __name__ == '__main__':
    unittest.main()
