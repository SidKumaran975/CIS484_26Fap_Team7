"""Release safety: concrete config, project-only process selection, DB copying."""
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from rag.database import connect, initialize_database

spec = importlib.util.spec_from_file_location('offline_release', Path(__file__).resolve().parents[1]/'deployment/offline_box_release.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class OfflineReleaseTests(unittest.TestCase):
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


if __name__ == '__main__':
    unittest.main()
