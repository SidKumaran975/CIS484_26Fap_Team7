"""Offline release for the existing team7 box. No sudo, downloads or DB resets."""
import argparse
from contextlib import closing
from datetime import datetime
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import re
import shlex
import signal
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import time
import urllib.request


REPO_PART = 'CIS484_26Fap_Team7/CIS484_26Fap_Team7'
BASE = '73c22b5625319755ee3e4d8169af1735bea18c15'
GPU_BASE = 'e83b0c9ac34945947e14f1386194bf9563a3f8e7'
PREVIOUS_RELEASES = {'31796c6fde74a1c9bd4e53e2f9d889e83ca0510d',
                     'e9b1360c8f91386958e2a21ef31587771b14a77b'}
RUNTIME_PREFLIGHT = (
    'import sys; print("STT Python:", sys.version.split()[0], sys.executable, flush=True); '
    'assert sys.version_info >= (3,10), "Python 3.10 or newer is required"; '
    'assert sys.prefix != sys.base_prefix, "Expected a venv"; '
    'import faster_whisper, ctranslate2; print("PASS: .venv-main imports")'
)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(args, *, cwd=None, env=None, capture=False):
    result = subprocess.run([str(a) for a in args], cwd=cwd, env=env,
                            text=True, stdout=subprocess.PIPE if capture else None, check=True)
    return result.stdout.strip() if capture else ''


def database_path(repo, home):
    """Read simple DB exports without sourcing a launcher that starts services."""
    values = {'ROOT_DIR': str(repo), 'ROOT': str(repo), 'PROJECT_DIR': str(repo), 'HOME': str(home)}
    script = (repo/'start-ubuntu.sh').read_text()
    # Support the standard repository .env without printing any secret values.
    loads_dotenv = any('.env' in line and re.search(r'\bsource\s+|\s\.\s+', line)
                       for line in script.splitlines() if not line.lstrip().startswith('#'))
    sources = [(repo/'.env').read_text() if loads_dotenv and (repo/'.env').is_file() else '', script]
    for text in sources:
        for line in text.splitlines():
            match = re.match(r'^\s*(?:export\s+)?(APP_DB_PATH|DB_PATH)=(.*)$', line)
            if not match:
                continue
            key, expression = match.groups()
            parts = shlex.split(expression, comments=True)
            require(len(parts) == 1, f'Cannot safely resolve {key} in startup config')
            value = parts[0]
            for _ in range(5):
                value = re.sub(r'\$\{(\w+):-([^{}]*)\}',
                               lambda m: values.get(m[1]) or m[2], value)
                value = re.sub(r'\$\{(\w+)\}|\$(\w+)',
                               lambda m: values.get(m[1] or m[2], m[0]), value)
            require('$' not in value and '`' not in value, f'Cannot safely resolve {key}; inspect start-ubuntu.sh')
            values[key] = value
    # Nonstandard sourced configuration must be reviewed, not guessed.
    for line in script.splitlines():
        if re.search(r'\bsource\s+|(?:^|[;&])\s*\.\s+', line) and '.env' not in line and not line.lstrip().startswith('#'):
            raise RuntimeError('Startup sources another config file; review its database settings before deployment')
    path = Path(values.get('APP_DB_PATH') or values.get('DB_PATH') or repo/'runtime/assessment.sqlite3').expanduser()
    return (path if path.is_absolute() else repo/path).resolve()


def db_facts(path):
    require(path.is_file(), f'Existing server database not found: {path}. Refusing to create an empty replacement.')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        integrity = [r[0] for r in db.execute('PRAGMA integrity_check')]
        require(integrity == ['ok'], f'Database integrity failed: {integrity}')
        require(not db.execute('PRAGMA foreign_key_check').fetchall(), 'Database has foreign-key violations')
        schema = db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]
        require(schema is not None and 2 <= schema <= 10, f'Unsupported schema version: {schema}')
        columns = {r[1] for r in db.execute('PRAGMA table_info(QUEST_ESS)')}
        # Compare the same logical question fields across all supported schemas.
        if 'BankID' in columns and 'ExamID' in columns:
            questions = db.execute('''SELECT q.QuestionID,coalesce(q.ExamID,b.ExamID),q.ExternalQuestionID,
                q.QuestionText,q.QuestionSource,q.SequenceNumber,q.QuestionData,q.IsActive
                FROM QUEST_ESS q LEFT JOIN QUEST_BANK b ON b.BankID=q.BankID''').fetchall()
        else:
            questions = db.execute('SELECT * FROM QUESTION_BANK').fetchall()
        return {'schema': schema, 'questions': sorted(questions, key=repr),
                'has_question_exam_column': 'ExamID' in columns}


def snapshot(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    require(not destination.exists(), f'Backup already exists: {destination}')
    with closing(sqlite3.connect(source.as_uri()+'?mode=ro', uri=True)) as reader, \
         closing(sqlite3.connect(destination)) as writer:
        reader.backup(writer)


def classify_process(repo, cwd, args):
    if any('app.web_exam_api' in arg for arg in args):
        return False, False
    executable = Path(args[0]).name if args else ''
    python = executable.startswith('python')
    student = cwd == repo/'speech-to-text' and 'app:app' in args and (
        (python and 'uvicorn' in args) or executable == 'uvicorn')
    faculty = cwd == repo/'faculty-portal' and python and 'app.py' in args
    pipeline = cwd == repo and python and any(Path(arg).name == 'pipeline.py' for arg in args[1:] if arg)
    launcher = cwd == repo and executable in {'bash','sh','dash'} and any(
        Path(arg).name == 'start-ubuntu.sh' for arg in args[1:] if arg)
    return bool(student or faculty or pipeline or launcher), bool(pipeline)


def target_processes(repo, proc=Path('/proc')):
    """Identify this checkout by both working directory and exact app command."""
    result = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            args = (entry/'cmdline').read_bytes().decode().split('\0')
            cwd = (entry/'cwd').resolve()
            selected, pipeline = classify_process(repo, cwd, args)
            if selected:
                result.append((int(entry.name), args, pipeline))
        except (OSError, UnicodeError):
            continue
    return result


def listening(port):
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(('127.0.0.1', port)) == 0


class Release:
    def __init__(self, payload, repo=None):
        self.payload = Path(payload).resolve()
        self.home = Path.home()
        self.repo = Path(repo or self.home/REPO_PART).resolve()
        self.python = self.repo/'.venv-main/bin/python'
        self.stage = self.payload/'staged-source'
        self.target = (self.payload/'COMMIT.txt').read_text().strip()
        self.db = database_path(self.repo, self.home)

    def git(self, *args):
        return run(['git', '-C', self.repo, *args], capture=True)

    def env(self):
        return {**os.environ, 'STT_PYTHON': str(self.python), 'STT_PORT': '8400', 'STUDENT_PORT': '8400',
                'PORT': '8401', 'APP_DB_PATH': str(self.db), 'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1',
                'WHISPER_MODEL': str(self.payload/'models/faster-whisper-base.en'),
                'WHISPER_DEVICE': 'cuda', 'WHISPER_COMPUTE_TYPE': 'int8_float16', 'FOLLOW_UP_PLAYBACK': 'video'}

    def verify_payload(self):
        lines = (self.payload/'SHA256SUMS').read_text().splitlines()
        require(lines, 'Empty checksum manifest')
        for line in lines:
            digest, name = line.split('  ', 1)
            path = (self.payload/name).resolve()
            require(path.is_relative_to(self.payload), 'Invalid checksum path')
            with path.open('rb') as stream:
                check = hashlib.sha256()
                for chunk in iter(lambda: stream.read(4*1024*1024), b''):
                    check.update(chunk)
            require(check.hexdigest() == digest, f'Checksum mismatch: {name}')
        print('PASS: release checksums', flush=True)

    def stage_source(self):
        bundle = self.payload/'capstone-release.bundle'
        run(['git', '-C', self.repo, 'bundle', 'verify', bundle])
        if not self.stage.exists():
            run(['git', '-c', 'core.autocrlf=false', 'clone', '--quiet', '--branch', 'offline-box-release', bundle, self.stage])
        else:
            require(not run(['git','-C',self.stage,'status','--porcelain'],capture=True), 'Staged source has local edits; review before updating')
            run(['git','-C',self.stage,'fetch',bundle,'refs/heads/offline-box-release:refs/remotes/offline/release'])
            run(['git','-C',self.stage,'merge','--ff-only','refs/remotes/offline/release'])
        actual = run(['git', '-C', self.stage, 'rev-parse', 'HEAD'], capture=True)
        require(actual == self.target, 'Staged source does not match release commit')

    def initialize(self, path, source):
        run([self.python, '-c', 'import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); '
             'from rag.database import initialize_database; initialize_database(Path(sys.argv[2]))', source, path], env=self.env())

    def check(self):
        require(sys.platform == 'linux' and os.uname().machine == 'x86_64', 'This package requires Linux x86_64')
        require(self.python.is_file(), f'Missing confirmed STT environment: {self.python}')
        require(shutil.disk_usage(self.repo).free >= 6*1024**3, 'At least 6 GiB of free disk space is required')
        require(self.git('rev-parse', '--show-toplevel') == str(self.repo), 'Wrong server repository')
        require(self.git('rev-parse', 'HEAD') in {BASE, GPU_BASE, self.target} | PREVIOUS_RELEASES, 'Unexpected server commit; review before applying')
        require(not self.git('diff', '--cached', '--name-only'), 'Staged server changes need review')
        edits = self.git('diff', '--name-only').splitlines()
        require(all(p == 'speech-to-text/index.html' for p in edits), 'Unexpected tracked server edits; preserve and review them')
        if edits:
            original = self.git('show', 'HEAD:speech-to-text/index.html').replace('\r\n', '\n')
            actual = (self.repo/'speech-to-text/index.html').read_text().strip()
            require(actual == original.replace(':8001', ':8401'), 'Student page has more than the known port edits')
        run([self.python, '-c', RUNTIME_PREFLIGHT])
        run([self.python, '-m', 'pip', 'check'])
        run(['nvidia-smi'])
        self.verify_payload()
        self.stage_source()
        self.git('fetch', self.payload/'capstone-release.bundle',
                 'refs/heads/offline-box-release:refs/remotes/offline/box-release')
        self.git('merge-base', '--is-ancestor', 'HEAD', self.target)
        # A new release must never overwrite server-only untracked files.
        for path in self.git('diff', '--name-only', '--diff-filter=A', 'HEAD', self.target).splitlines():
            require(not (self.repo/path).exists(), f'Untracked server file would be replaced: {path}')
        before = db_facts(self.db)
        rehearsal_dir = self.payload/('database-rehearsal-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
        rehearsal = rehearsal_dir/'assessment.sqlite3'
        snapshot(self.db, rehearsal)
        self.initialize(rehearsal, self.stage)
        after = db_facts(rehearsal)
        require(after['schema'] == 10 and not after['has_question_exam_column'], 'Rehearsal did not produce normalized schema 10')
        require(before['questions'] == after['questions'], 'Rehearsal changed questions or their exam associations; live DB unchanged')
        print(f'DATABASE: {self.db}\nCurrent schema: {before["schema"]}; questions: {len(before["questions"])}', flush=True)
        for pid, args, _ in target_processes(self.repo):
            print('THIS PROJECT PROCESS:', pid, shlex.join(a for a in args if a), flush=True)
        print('PASS: database rehearsal -> schema 10; all questions preserved; integrity ok; foreign-key errors 0', flush=True)
        print('CHECK COMPLETE: live code and database have not been upgraded.', flush=True)

    def stop(self):
        processes = target_processes(self.repo)
        # Terminate the pipeline first so its own cleanup can stop children.
        ordered = sorted(processes, key=lambda item: not item[2])
        for pid, _, _ in ordered:
            if any(item[0] == pid for item in target_processes(self.repo)):
                print('Stopping this project PID', pid, flush=True)
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                time.sleep(0.5)
        for _ in range(20):
            if not target_processes(self.repo):
                break
            time.sleep(0.5)
        require(not target_processes(self.repo), 'A project process did not stop; no force-kill performed')
        require(not any(listening(p) for p in (8400, 8401)), 'Port 8400/8401 is occupied by another process; leave it alone and review')

    def install(self):
        self.check()
        self.stop()
        before = db_facts(self.db)
        backup = self.home/'capstone-backups'/('release-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
        backup.mkdir(parents=True)
        (self.payload/'LAST-BACKUP.txt').write_text(str(backup)+'\n')
        (backup/'previous-commit.txt').write_text(self.git('rev-parse', 'HEAD')+'\n')
        patch = self.git('diff', '--binary')
        (backup/'server-changes.patch').write_text(patch+'\n' if patch else '')
        (backup/'start-ubuntu.sh').write_bytes((self.repo/'start-ubuntu.sh').read_bytes())
        snapshot(self.db, backup/'assessment-before.sqlite3')
        (backup/'database-path.txt').write_text(str(self.db)+'\n')
        (backup/'pip-before.txt').write_text(run([self.python, '-m', 'pip', 'freeze'], capture=True))
        print('BACKUP:', backup, '\nCreating project archive; large model files may take several minutes.', flush=True)
        with tarfile.open(backup/'project-before.tar.gz', 'w:gz') as archive:
            for entry in self.repo.iterdir():
                if entry.name == '.git' or entry.name.startswith('.venv') or entry.name in {'venv', 'env'}:
                    continue
                archive.add(entry, arcname=entry.name)
        # Install only absent CUDA packages; never replace Torch's existing
        # compatible CUDA libraries with a different version.
        packages = [('nvidia-cublas-cu12', '12.8.4.1', '12.'), ('nvidia-cudnn-cu12', '9.10.2.21', '9.')]
        for name, pinned, prefix in packages:
            try:
                installed = version(name)
            except PackageNotFoundError:
                installed = None
            if installed:
                require(installed.startswith(prefix), f'{name} {installed} is incompatible; no replacement performed')
                print('Keeping existing', name, installed, flush=True)
            else:
                run([self.python, '-m', 'pip', 'install', '--no-index', '--no-deps', '--find-links', self.payload/'wheels', name+'=='+pinned])
        run([self.python, '-m', 'pip', 'check'])
        run(['bash', self.stage/'deployment/verify-offline-gpu.sh', self.python], env=self.env())
        # Restore only the known, backed-up old index port substitutions.
        self.git('fetch', self.payload/'capstone-release.bundle', 'refs/heads/offline-box-release:refs/remotes/offline/box-release')
        self.git('restore', '--', 'speech-to-text/index.html')
        try:
            self.git('merge', '--ff-only', 'refs/remotes/offline/box-release')
        except subprocess.CalledProcessError:
            patch = (backup/'server-changes.patch').read_text()
            if patch:
                subprocess.run(['git', '-C', self.repo, 'apply', '-'], input=patch, text=True, check=True)
            raise
        self.initialize(self.db, self.repo)
        after = db_facts(self.db)
        require(before['questions'] == after['questions'], 'Question preservation check failed; keep app stopped and retain backup')
        require(after['schema'] == 10 and not after['has_question_exam_column'], 'Schema validation failed')
        require((self.repo/'start-ubuntu.sh').read_bytes() == (backup/'start-ubuntu.sh').read_bytes(), 'Server launcher changed unexpectedly')
        state = {'commit': self.target, 'database': str(self.db), 'schema': 10,
                 'questions_before': len(before['questions']), 'questions_after': len(after['questions']),
                 'integrity': 'ok', 'foreign_key_errors': 0, 'gpu_decode': 'passed', 'backup': str(backup)}
        (self.payload/'INSTALL-RESULT.json').write_text(json.dumps(state, indent=2)+'\n')
        print(json.dumps(state, indent=2), flush=True)
        print('INSTALL COMPLETE: code updated; schema 10; questions preserved; GPU decode passed. App is stopped.', flush=True)

    def update_video(self):
        """Apply the video-only hotfix without installing packages or migrating DBs."""
        self.verify_payload()
        previous = self.git('rev-parse', 'HEAD')
        require(previous in PREVIOUS_RELEASES | {self.target}, 'This code-only update requires a previously installed release')
        require((self.payload/'INSTALL-RESULT.json').is_file(), 'Existing release install report is missing; review deployment first')
        require(not self.git('diff','--name-only') and not self.git('diff','--cached','--name-only'),
                'Tracked server edits need review before the code-only update')
        before = db_facts(self.db)
        require(before['schema'] == 10 and not before['has_question_exam_column'], 'Expected existing schema 10; no migration will be run')
        self.stage_source()
        self.git('fetch', self.payload/'capstone-release.bundle',
                 'refs/heads/offline-box-release:refs/remotes/offline/box-release')
        self.git('merge-base','--is-ancestor','HEAD',self.target)
        allowed = {'README.md','speech-to-text/app.py','deployment/offline_box_release.py',
                   'tests/test_follow_up_video.py','tests/test_offline_box_release.py'}
        changes = self.git('diff','--name-only','HEAD',self.target).splitlines()
        require(set(changes) <= allowed, 'Incoming hotfix contains changes outside the reviewed video/tooling files')
        for path in self.git('diff','--name-only','--diff-filter=A','HEAD',self.target).splitlines():
            require(not (self.repo/path).exists(), f'Untracked server file would be replaced: {path}')
        self.stop()
        before = db_facts(self.db)
        backup = self.home/'capstone-backups'/('video-update-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
        backup.mkdir(parents=True)
        (backup/'previous-commit.txt').write_text(previous+'\n')
        (backup/'start-ubuntu.sh').write_bytes((self.repo/'start-ubuntu.sh').read_bytes())
        self.git('bundle','create',backup/'previous-code.bundle','HEAD')
        snapshot(self.db,backup/'assessment-unchanged.sqlite3')
        self.git('merge','--ff-only','refs/remotes/offline/box-release')
        require(db_facts(self.db) == before, 'Database verification changed unexpectedly; keep app stopped')
        require((self.repo/'start-ubuntu.sh').read_bytes() == (backup/'start-ubuntu.sh').read_bytes(), 'Server launcher changed unexpectedly')
        result_file = self.payload/'INSTALL-RESULT.json'
        state = json.loads(result_file.read_text())
        state.update(commit=self.target, video_fix='video_first', video_fix_backup=str(backup))
        result_file.write_text(json.dumps(state,indent=2)+'\n')
        print('VIDEO UPDATE COMPLETE: code updated; database unchanged; no migrations or package installs. App is stopped.',flush=True)
        print('Code backup:', backup,flush=True)

    def start(self):
        require((self.payload/'INSTALL-RESULT.json').is_file(), 'Run the successful installer before starting this release')
        require(self.git('rev-parse', 'HEAD') == self.target, 'Code no longer matches this release')
        if target_processes(self.repo) or any(listening(p) for p in (8400, 8401)):
            self.status()
            raise RuntimeError('App or ports already active; no second instance started')
        env = self.env()
        libraries = run([self.python, self.repo/'rag/cuda_runtime.py'], capture=True)
        if libraries:
            env['LD_LIBRARY_PATH'] = libraries + (':'+env['LD_LIBRARY_PATH'] if env.get('LD_LIBRARY_PATH') else '')
        log_path = self.home/'capstone-app.log'
        with log_path.open('ab') as log:
            process = subprocess.Popen(['bash', 'start-ubuntu.sh'], cwd=self.repo, env=env,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        print('Started launcher PID', process.pid, '; log:', log_path, flush=True)
        for _ in range(45):
            if listening(8400) and listening(8401):
                try:
                    self.status()
                    print('START COMPLETE: both portals respond on 8400/8401.', flush=True)
                    return
                except (OSError, RuntimeError):
                    pass
            if process.poll() is not None:
                break
            time.sleep(1)
        print(log_path.read_text(errors='replace')[-12000:], flush=True)
        raise RuntimeError('Startup not verified yet. Inspect ~/capstone-app.log; do not launch another copy.')

    def status(self):
        require(self.git('rev-parse', 'HEAD') == self.target, 'Running checkout is not the release commit')
        facts = db_facts(self.db)
        require(facts['schema'] == 10 and not facts['has_question_exam_column'], 'Database is not normalized schema 10')
        for url in ('http://127.0.0.1:8400/health', 'http://127.0.0.1:8401/login'):
            with urllib.request.urlopen(url, timeout=8) as response:
                require(response.status == 200, f'Portal failed: {url}')
                if url.endswith('/health'):
                    health = json.load(response)
                    require(health.get('status') == 'ok', 'Student health status failed')
                    require(health.get('whisper_device') == 'cuda',
                            'The running app is not using CUDA; inspect startup overrides and logs')
                    require(health.get('follow_up_playback') == 'video', 'Running app still has audio-first follow-ups configured')
                    print('Running Faster Whisper:', health.get('whisper_device'), health.get('whisper_precision'), flush=True)
                    print('Follow-up playback: video',flush=True)
            print('HTTP 200:', url, flush=True)
        print('PASS: release commit matches; schema 10; integrity ok; foreign-key errors 0', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['check', 'install', 'start', 'status', 'stop', 'update-video'])
    parser.add_argument('--payload', type=Path, required=True)
    args = parser.parse_args()
    try:
        release = Release(args.payload)
        getattr(release, args.action.replace('-', '_'))()
    except (RuntimeError, OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
        print('STOP:', error, file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
