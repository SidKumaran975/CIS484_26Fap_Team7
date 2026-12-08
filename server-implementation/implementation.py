"""Normal-user setup/checks for the fresh checkout. No network downloads."""
from pathlib import Path
import hashlib
import json
import math
import os
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / 'app'

def require(ok, message):
    if not ok:
        raise RuntimeError(message)

def run(args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)

def capture(args, **kwargs):
    return subprocess.check_output([str(x) for x in args], text=True, **kwargs).strip()

def local_json(url, payload=None):
    # Do not send local model requests through a workstation/system web proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=None if payload is None else json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json'})
    with opener.open(req, timeout=180) as response:
        return json.load(response)

def embedding_check(url, model):
    result = local_json(url+'/api/embed', {'model':model,'input':['Primary key identifies a row.','Foreign key references a parent row.']})
    vectors = result.get('embeddings', [])
    require(len(vectors) == 2 and len(vectors[0]) > 0 and len(vectors[0]) == len(vectors[1]),
            f'{model} did not return two consistent embedding vectors. Obtain a compatible local embedding model.')
    require(all(all(isinstance(x,(int,float)) and math.isfinite(x) for x in v) and any(x != 0 for x in v) for v in vectors),
            f'{model} returned invalid/zero embedding vectors.')
    print(f'PASS: local embedding API, model={model}, dimensions={len(vectors[0])}. Retrieval quality still requires the assessment test.')

def model_path(variable, candidates, files):
    override = os.environ.get(variable)
    choices = [Path(override).expanduser()] if override else candidates
    for candidate in choices:
        if candidate.is_dir() and all((candidate / f).is_file() for f in files):
            return candidate.resolve()
    raise RuntimeError(f'{variable}: no complete local model found. Checked: ' + ', '.join(map(str, choices))
                       + '. Set its absolute path in server-implementation/site.env; no download is attempted.')

def checkpoint(variable, candidates, expected):
    # A separately validated existing checkpoint may be pinned explicitly per site.
    digest_key = variable.removesuffix('_CHECKPOINT') + '_SHA256'
    expected = os.environ.get(digest_key, expected).lower()
    require(len(expected) == 64 and all(c in '0123456789abcdef' for c in expected),
            f'{digest_key} must be a complete SHA-256 checksum, not a bypass flag.')
    override = os.environ.get(variable)
    choices = [Path(override).expanduser()] if override else candidates
    for candidate in choices:
        if candidate.is_file():
            with candidate.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            require(digest == expected, f'Checkpoint hash differs from the supplied handoff: {candidate}. Review before use.')
            return candidate.resolve()
    raise RuntimeError(f'{variable}: missing checkpoint. Checked: {choices}. Set the correct path in site.env.')

def atomic_text(path, content):
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(content)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

def backup_replace(source, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if source.read_bytes() == dest.read_bytes():
            return
        backup = ROOT/'migration-backups'/dest.relative_to(APP)
        require(not backup.exists(), f'Backup already exists for {dest}; inspect files before replacing again.')
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dest, backup)
    fd, temp = tempfile.mkstemp(dir=dest.parent)
    os.close(fd)
    try:
        shutil.copyfile(source, temp)
        os.chmod(temp, 0o600)
        os.replace(temp, dest)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

def setup():
    require(sys.platform == 'linux', 'Run this on the Ubuntu server, not Windows.')
    require(APP.is_dir(), f'Missing checkout: {APP}')
    require(capture(['git', '-C', APP, 'status', '--porcelain']) == '', 'Checkout has tracked/untracked changes; inspect git status before setup.')
    heads = capture(['git', 'bundle', 'list-heads', ROOT / 'capstone.bundle']).splitlines()
    main = [x.split()[0] for x in heads if x.endswith(' refs/heads/main')]
    require(len(main) == 1 and capture(['git', '-C', APP, 'rev-parse', 'HEAD']) == main[0], 'Bundle and checkout revisions differ.')
    run(['git', '-C', APP, 'bundle', 'verify', ROOT / 'capstone.bundle'])
    for tool in ['git', 'ffmpeg', 'ffprobe', 'curl']:
        require(shutil.which(tool), f'Missing preinstalled system tool: {tool}')
    for key in ['STT_PYTHON', 'MAIN_PYTHON', 'WAV2LIP_PYTHON']:
        require(Path(os.environ.get(key, '')).is_file(), f'Missing interpreter: {key}; check runtime.env.')
    run([os.environ['STT_PYTHON'], '-m', 'pip', 'check'])
    run([os.environ['STT_PYTHON'], '-c', 'import fastapi,faster_whisper,openpyxl,qdrant_client'])
    run([os.environ['MAIN_PYTHON'], '-c', 'from TTS.api import TTS; import torchaudio'])
    run([os.environ['WAV2LIP_PYTHON'], '-c', 'import cv2,torch'])
    old = Path(os.environ['STT_PYTHON']).absolute().parent.parent.parent
    home = Path.home()
    whisper = model_path('WHISPER_MODEL', [home/'capstone-gpu-fix/models/faster-whisper-base.en',
        home/'capstone-release-2026-12-05/models/faster-whisper-base.en', ROOT/'models/whisper'],
        ['model.bin', 'config.json', 'tokenizer.json'])
    # Faster Whisper 1.2.1 uses defaults when preprocessor_config.json is absent.
    # Validate the actual local CTranslate2 model instead of requiring that optional file.
    run([os.environ['STT_PYTHON'], '-c',
         'import sys; from faster_whisper import WhisperModel; '
         'WhisperModel(sys.argv[1], device="cpu", compute_type="int8", local_files_only=True); '
         'print("PASS: local Whisper model loads")', whisper])
    xtts = model_path('XTTS_MODEL_DIR', [home/'.local/share/tts/tts_models--multilingual--multi-dataset--xtts_v2',
        home/'.cache/tts/tts_models--multilingual--multi-dataset--xtts_v2',
        ROOT/'models/xdg/tts/tts_models--multilingual--multi-dataset--xtts_v2'],
        ['model.pth', 'config.json', 'vocab.json', 'speakers_xtts.pth', 'hash.md5', 'tos_agreed.txt'])
    require(xtts.parent.name == 'tts', 'XTTS cache must have its model directory immediately below a tts/ folder; review its layout.')
    wav = checkpoint('WAV2LIP_CHECKPOINT', [old/'Wav2Lip/checkpoints/wav2lip.pth', ROOT/'assets/wav2lip.pth',
        APP/'Wav2Lip/checkpoints/wav2lip.pth'], '7ab9249147fd8d7884983567883222b7a86b6f94282354887825dfee7d608999')
    face = checkpoint('S3FD_CHECKPOINT', [old/'Wav2Lip/face_detection/detection/sfd/s3fd.pth', ROOT/'assets/s3fd.pth',
        APP/'Wav2Lip/face_detection/detection/sfd/s3fd.pth'], '619a31681264d3f7f7fc7a16a42cbbe8b23f31a256f75a366e5a1bcd59b33543')
    image = ROOT/'avatar-input/image.png'
    voice = ROOT/'avatar-input/voice.wav'
    require(image.is_file() and voice.is_file(), 'Upload YOUR selected image.png and voice.wav to avatar-input/.')
    url = os.environ.get('OLLAMA_URL', 'http://127.0.0.1:11434').rstrip('/')
    require(url in ['http://127.0.0.1:11434', 'http://127.0.0.1:18434'], 'Use the documented localhost Ollama ports only.')
    tags = {m['name'] for m in local_json(url+'/api/tags').get('models', [])}
    models = {'OLLAMA_MODEL':os.environ.get('OLLAMA_MODEL','llama3'),
              'EVALUATION_MODEL':os.environ.get('EVALUATION_MODEL','qwen2.5:7b'),
              'RAG_EMBED_MODEL':os.environ.get('RAG_EMBED_MODEL','nomic-embed-text')}
    for tag in set(models.values()):
        require(tag in tags or tag+':latest' in tags, f'Missing local Ollama tag: {tag}. Existing tags: {sorted(tags)}. No pull is attempted.')
    embedding_check(url, models['RAG_EMBED_MODEL'])
    settings = {
        'STT_HOST':'127.0.0.1', 'STT_PORT':'18400', 'STUDENT_PORT':'18400', 'PORT':'18401',
        'STUDENT_URL':'', 'COOKIE_SECURE':'0', 'SESSION_HOURS':'8',
        'OLLAMA_URL':url, 'OLLAMA_HOST':url, 'OLLAMA_NO_CLOUD':'1', **models,
        'HF_HUB_OFFLINE':'1', 'TRANSFORMERS_OFFLINE':'1', 'HF_HUB_DISABLE_TELEMETRY':'1',
        'WHISPER_MODEL':str(whisper), 'WHISPER_DEVICE':'cpu', 'WHISPER_COMPUTE_TYPE':'int8',
        'MEDIA_MODE':'avatar', 'TTS_DEVICE':'cpu', 'CUDA_VISIBLE_DEVICES':'',
        'MEDIA_GENERATION_TIMEOUT':'1800', 'WAV2LIP_RESIZE_FACTOR':'3',
        'XDG_DATA_HOME':str(xtts.parent.parent), 'COQUI_TOS_AGREED':os.environ.get('COQUI_TOS_AGREED','0'),
        'REFERENCE_AUDIO_PATH':str(APP/'text-to-speech-model/voice.wav'),
        'APP_DB_PATH':str(ROOT/'data/assessment.sqlite3'),
    }
    for key, folder in {'FACULTY_EXAMS_DIR':'exams','FACULTY_COURSE_STORAGE':'courses',
        'FACULTY_INDEX_STORAGE':'indexes','FACULTY_MEDIA_STORAGE':'faculty-media','MEDIA_DIR':'media',
        'RECORDINGS_DIR':'recordings','RAG_DB_PATH':'qdrant','COURSE_CONTENT_DIR':'course-materials'}.items():
        settings[key] = str(ROOT/'data'/folder)
    for key, file in {'DB_PATH':'unused-faculty.db','SESSION_DB_PATH':'unused-sessions.sqlite3',
        'ANALYTICS_DB_PATH':'unused-analytics.sqlite3','LEGACY_FACULTY_DB_PATH':'unused-faculty.db',
        'LEGACY_SESSION_DB_PATH':'unused-sessions.sqlite3','LEGACY_ANALYTICS_DB_PATH':'unused-analytics.sqlite3'}.items():
        settings[key] = str(ROOT/'data'/file)
    child_env = {**os.environ, **settings}
    child_env.pop('TTS_HOME', None)
    actual = capture([os.environ['MAIN_PYTHON'], '-c',
        'from TTS.utils.manage import ModelManager; print(ModelManager().output_prefix)'], env=child_env)
    require(Path(actual).resolve() == xtts.parent.resolve(), f'TTS cache resolves to {actual}, not {xtts.parent}; review cache configuration.')
    # All discovery/validation above is read-only. Only now prepare the fresh checkout.
    backup_replace(image, APP/'BabAvatar.png')
    with tempfile.TemporaryDirectory(prefix='voice-prep-', dir=ROOT) as tmp:
        converted = Path(tmp)/'voice.wav'
        run(['ffmpeg','-nostdin','-v','error','-i',voice,'-ac','1','-ar','24000','-c:a','pcm_s16le',converted])
        backup_replace(converted, APP/'text-to-speech-model/voice.wav')
    backup_replace(wav, APP/'Wav2Lip/checkpoints/wav2lip.pth')
    backup_replace(face, APP/'Wav2Lip/face_detection/detection/sfd/s3fd.pth')
    (ROOT/'data').mkdir(mode=0o700, exist_ok=True)
    (ROOT/'logs').mkdir(mode=0o700, exist_ok=True)
    text = '# Generated from verified local paths. Runtime interpreters load afterward.\nunset TTS_HOME\n'
    text += ''.join(f'export {k}={shlex.quote(v)}\n' for k,v in settings.items())
    atomic_text(ROOT/'deployment.env', text)
    print('READY: local paths verified; deployment.env generated. No model generation or assessment test has passed yet.')

def verify():
    health = local_json('http://127.0.0.1:18400/health')
    require(health.get('status') == 'ok', f'Unhealthy response: {health}')
    require(health.get('avatar_enabled') is True, f'Avatar mode not enabled: {health}')
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open('http://127.0.0.1:18401/login', timeout=30) as response:
        require(response.status == 200, 'Faculty login did not respond successfully.')
    db = Path(os.environ['APP_DB_PATH'])
    require(db.is_file(), 'Fresh application database not created.')
    with sqlite3.connect(db.as_uri()+'?mode=ro', uri=True) as conn:
        require(conn.execute('PRAGMA integrity_check').fetchone()[0]=='ok','Database integrity failed.')
        require(not conn.execute('PRAGMA foreign_key_check').fetchall(),'Foreign-key violations.')
        require(conn.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0]==10,'Expected schema 10.')
    print(json.dumps(health, indent=2)); print('PASS: both portals and database schema/integrity.')

def smoke():
    require(os.environ.get('COQUI_TOS_AGREED')=='1', 'Review and accept the XTTS terms before media generation.')
    from faster_whisper import WhisperModel
    model=WhisperModel(os.environ['WHISPER_MODEL'],device='cpu',compute_type='int8',local_files_only=True)
    segments,_ = model.transcribe(os.environ['REFERENCE_AUDIO_PATH'])
    transcript=' '.join(s.text for s in segments).strip()
    require(bool(transcript), 'Whisper produced an empty transcript; check the reference recording.')
    print('PASS: local Whisper inference; transcript length:',len(transcript))
    del model
    for tag in dict.fromkeys([os.environ['OLLAMA_MODEL'],os.environ['EVALUATION_MODEL']]):
        result=local_json(os.environ['OLLAMA_URL']+'/api/generate', {'model':tag,'prompt':'Reply with OK.',
            'stream':False,'options':{'num_predict':8}})
        require(bool(result.get('response','').strip()), f'No generation response from {tag}')
    embedding_check(os.environ['OLLAMA_URL'],os.environ['RAG_EMBED_MODEL'])
    sys.path.insert(0,str(APP))
    from rag.config import Settings
    from rag.media import MediaGenerator
    url=MediaGenerator(Settings()).generate('This is the local avatar deployment check.')
    require(bool(url), 'No media URL produced.')
    print('PASS: local speech synthesis and avatar generation:',url)
    print('Open this path on the student portal through the tunnel and inspect audio/lip movement.')

if __name__ == '__main__':
    try:
        {'setup':setup,'verify':verify,'smoke':smoke}[sys.argv[1]]()
    except Exception as error:
        print(f'STOP: {type(error).__name__}: {error}',file=sys.stderr)
        sys.exit(1)
