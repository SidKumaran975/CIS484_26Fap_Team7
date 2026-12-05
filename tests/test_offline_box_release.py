"""Release safety: concrete config, project-only process selection, DB copying."""
from contextlib import closing
from contextlib import redirect_stdout
import builtins
import io
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch, Mock

from rag.database import connect, initialize_database

spec = importlib.util.spec_from_file_location('offline_release', Path(__file__).resolve().parents[1]/'deployment/offline_box_release.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class OfflineReleaseTests(unittest.TestCase):
    def preflight(self, version, venv=True, missing_package=False):
        runtime = SimpleNamespace(version_info=version, version='.'.join(map(str, version)),
                                  executable='/repo/.venv-main/bin/python',
                                  prefix='/venv', base_prefix='/usr' if venv else '/venv')
        def imports(name, *args, **kwargs):
            if name == 'sys':
                return runtime
            if missing_package:
                raise ImportError('missing runtime dependency')
            self.assertIn(name, {'faster_whisper', 'ctranslate2'})
            return SimpleNamespace()
        namespace = {'__builtins__': {**vars(builtins), '__import__': imports}}
        with redirect_stdout(io.StringIO()):
            exec(release.RUNTIME_PREFLIGHT, namespace)

    def test_runtime_accepts_python_310_and_newer(self):
        for minor in (10, 11, 12, 13, 14):
            with self.subTest(minor=minor):
                self.preflight((3, minor, 0))

    def test_runtime_still_rejects_old_python_and_system_interpreter(self):
        with self.assertRaisesRegex(AssertionError, '3.10 or newer'):
            self.preflight((3,9,0))
        with self.assertRaisesRegex(AssertionError, 'venv'):
            self.preflight((3,12,0), venv=False)

    def test_runtime_still_checks_actual_package_imports(self):
        with self.assertRaises(ImportError):
            self.preflight((3,12,0), missing_package=True)

    def test_release_launch_requests_video_even_with_old_audio_first_environment(self):
        deploy = release.Release.__new__(release.Release)
        deploy.python = Path('/repo/.venv-main/bin/python')
        deploy.db = Path('/repo/runtime/app.db')
        deploy.payload = Path('/payload')
        self.assertEqual(deploy.env()['FOLLOW_UP_PLAYBACK'], 'video')

    def test_staged_source_advances_to_updated_bundle_and_preserves_dirty_edits(self):
        # The desktop host may inject Git config through empty environment
        # values which Windows subprocesses omit. Use isolated fixture config.
        with TemporaryDirectory() as directory, patch.dict(release.os.environ, {'GIT_CONFIG_COUNT': '0'}):
            root = Path(directory).resolve()
            source = root/'source'
            payload = root/'payload'
            payload.mkdir()
            release.run(['git','init','--quiet','-b','offline-box-release',source])
            def commit(text):
                (source/'note.txt').write_text(text)
                release.run(['git','-C',source,'add','note.txt'])
                release.run(['git','-C',source,'-c','user.name=Release Test',
                             '-c','user.email=test@example.invalid','commit','--quiet','-m',text])
                release.run(['git','-C',source,'bundle','create',payload/'capstone-release.bundle','offline-box-release'])
                return release.run(['git','-C',source,'rev-parse','HEAD'],capture=True)
            deploy = release.Release.__new__(release.Release)
            deploy.repo, deploy.payload, deploy.stage = source, payload, root/'staged'
            deploy.target = commit('old release')
            deploy.stage_source()
            deploy.target = commit('updated release')
            deploy.stage_source()
            self.assertEqual((deploy.stage/'note.txt').read_text(), 'updated release')
            (deploy.stage/'note.txt').write_text('keep this local edit')
            with self.assertRaisesRegex(RuntimeError, 'local edits'):
                deploy.stage_source()
            self.assertEqual((deploy.stage/'note.txt').read_text(), 'keep this local edit')

    def test_database_configuration_uses_box_paths_and_explicit_exports(self):
        with TemporaryDirectory() as directory:
            repo = Path(directory).resolve()
            startup = repo/'start-ubuntu.sh'
            startup.write_text('export MAIN_PYTHON="$ROOT_DIR/.venv-main/bin/python"\n')
            self.assertEqual(release.database_path(repo, repo), repo/'runtime/assessment.sqlite3')
            startup.write_text('export APP_DB_PATH="${APP_DB_PATH:-$ROOT_DIR/runtime/assessment.sqlite3}"\n')
            self.assertEqual(release.database_path(repo, repo), repo/'runtime/assessment.sqlite3')
            startup.write_text('export DB_PATH="runtime/custom.sqlite3"\n')
            self.assertEqual(release.database_path(repo, repo), repo/'runtime/custom.sqlite3')
            (repo/'.env').write_text('APP_DB_PATH="$HOME/my-data.sqlite3"\n')
            self.assertEqual(release.database_path(repo, repo), repo/'runtime/custom.sqlite3')
            startup.write_text('source .env\nexport APP_DB_PATH="${APP_DB_PATH:-$ROOT_DIR/runtime/assessment.sqlite3}"\n')
            self.assertEqual(release.database_path(repo, repo), repo/'my-data.sqlite3')

    def test_ambiguous_shell_configuration_is_not_executed_or_guessed(self):
        with TemporaryDirectory() as directory:
            repo = Path(directory).resolve()
            for text in ('export APP_DB_PATH="$(dangerous_command)"', 'source /some/other/config.sh'):
                (repo/'start-ubuntu.sh').write_text(text)
                with self.assertRaises(RuntimeError):
                    release.database_path(repo, repo)

    def test_process_selection_excludes_unrelated_8000_application(self):
        repo = Path('/team7/project')
        self.assertEqual(release.classify_process(repo, repo, ['python','-u','pipeline.py']), (True,True))
        self.assertEqual(release.classify_process(repo, repo/'speech-to-text', ['python','-m','uvicorn','app:app']), (True,False))
        self.assertEqual(release.classify_process(repo, repo/'faculty-portal', ['python','app.py']), (True,False))
        self.assertEqual(release.classify_process(repo, repo, ['python','-m','uvicorn','app.web_exam_api:app','--port','8000']), (False,False))
        self.assertEqual(release.classify_process(repo, Path('/another/project'), ['python','pipeline.py']), (False,False))
        self.assertEqual(release.classify_process(repo, repo, ['vim','pipeline.py']), (False,False))
        self.assertEqual(release.classify_process(repo, repo, ['grep','start-ubuntu.sh']), (False,False))

    def test_rehearsal_preserves_questions_and_does_not_modify_source_database(self):
        with TemporaryDirectory() as directory:
            source = Path(directory).resolve()/'source.sqlite3'
            initialize_database(source, target_version=9)
            with connect(source) as db:
                db.execute("INSERT INTO users VALUES(1,'prof','Professor','faculty','hash','now')")
                db.execute("INSERT INTO courses VALUES('c',1,'CIS','Course','Fall','now')")
                db.execute("INSERT INTO exams(id,course_id,title,settings,questions,status) VALUES('e','c','Exam','{}',?,'draft')",
                           (json.dumps([{'id':'Q1','question':'Keep this question'}]),))
                db.execute('UPDATE QUEST_ESS SET BankID=NULL')
            before = release.db_facts(source)
            copy = source.parent/'copy.sqlite3'
            release.snapshot(source, copy)
            initialize_database(copy)
            after = release.db_facts(copy)
            self.assertEqual(after['questions'], before['questions'])
            self.assertEqual(after['schema'], 10)
            self.assertFalse(after['has_question_exam_column'])
            self.assertEqual(release.db_facts(source)['schema'], 9)
            with self.assertRaises(RuntimeError):
                release.snapshot(source, copy)

    def test_video_only_update_does_not_write_database_or_run_migrations(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo, payload = root/'repo', root/'payload'
            repo.mkdir()
            payload.mkdir()
            (repo/'start-ubuntu.sh').write_text('server config stays here')
            (payload/'INSTALL-RESULT.json').write_text(json.dumps({'schema':10}))
            database = repo/'assessment.sqlite3'
            initialize_database(database)
            with connect(database) as db:
                db.execute("INSERT INTO users VALUES(1,'existing','Existing','faculty','retain-hash','now')")
            original = hashlib.sha256(database.read_bytes()).hexdigest()
            deploy = release.Release.__new__(release.Release)
            deploy.repo, deploy.payload, deploy.home, deploy.db = repo, payload, root, database
            deploy.target = 'new-video-commit'
            deploy.verify_payload = Mock()
            deploy.stage_source = Mock()
            deploy.stop = Mock()
            deploy.initialize = Mock(side_effect=AssertionError('Hotfix must never run database initialization'))
            deploy.git = Mock(side_effect=lambda *args: 'e9b1360c8f91386958e2a21ef31587771b14a77b' if args == ('rev-parse','HEAD')
                              else 'speech-to-text/app.py' if args == ('diff','--name-only','HEAD',deploy.target) else '')
            deploy.update_video()
            deploy.initialize.assert_not_called()
            self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), original)
            self.assertEqual(json.loads((payload/'INSTALL-RESULT.json').read_text())['commit'], deploy.target)


if __name__ == '__main__':
    unittest.main()
