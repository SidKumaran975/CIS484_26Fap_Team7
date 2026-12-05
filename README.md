# CIS484 Capstone — Team 7

For this Windows 11 / WSL2 installation, use `Start-Local.cmd` and see
[LOCAL-SETUP.md](LOCAL-SETUP.md) for the local environment and upgrade record.

This repository contains a local AI oral-assessment pipeline:

1. A professor creates a course, uploads files or a folder, reviews generated questions, and publishes an exam in the faculty portal.
   A professor may alternatively import premade questions from DOCX, XLSX, or CSV and review them in the same draft workflow. In the Excel template, enter one question per row with **Met**, **Partially Met**, and **Not Met** descriptions. Import the workbook to create a draft, or attach it under **Review Questions → Question rubrics (Excel)** to match existing prompts. Save or publish the reviewed draft. Optional key points supply context for questions with a rubric.
2. Uploaded files are preserved by course and embedded locally into a separate on-disk Qdrant index for that course.
3. The browser records an answer and Faster Whisper transcribes it.
4. Ollama retrieves evidence, evaluates the rubric, and creates a follow-up or
   advances to the next preloaded question.
5. XTTS and Wav2Lip can optionally speak each question through the avatar.

## Repository layout

- `pipeline.py` orchestrates all three stages.
- `text-to-speech-model/` contains the text-to-speech entry point.
- `Wav2Lip/` contains the vendored Wav2Lip source code.
- `speech-to-text/` contains the FastAPI server and browser interface.
- `rag/` contains course ingestion, retrieval, evaluation, and session logic.
- `course-materials/` is the professor-facing development folder.
- `faculty-portal/` contains the faculty upload and question-generation UI
  (port 8001). See `faculty-portal/README.md`.
- `runtime/faculty-courses/` and `runtime/faculty-indexes/` hold ignored course uploads and per-course Qdrant data.

For the portable Ubuntu/Docker deployment, follow
[`deployment/CONTAINERS.md`](deployment/CONTAINERS.md).

## Local-only files

Generated recordings, transcripts, audio, video, Python environments, and
downloaded model weights are excluded from Git. In particular, the Wav2Lip
checkpoint files must be downloaded separately and placed at:

```text
Wav2Lip/checkpoints/wav2lip.pth
Wav2Lip/face_detection/detection/sfd/s3fd.pth
```

The text-to-speech stage also expects a local reference recording at
`text-to-speech-model/Sid.wav`. Do not commit recordings that contain private
voice or assessment data. The private examiner image `BabAvatar.png` must also
be supplied locally and must not be committed.

## Running locally on macOS

The AI examiner video is the default question-delivery mode. Faster Whisper,
XTTS, and Wav2Lip all run locally; CUDA is optional on macOS. Install Ollama and
FFmpeg, create a local Python environment, and install the application
dependencies:

```bash
brew install ollama ffmpeg
brew services start ollama
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r deployment/requirements-stt.txt
python -m pip install torch torchaudio torchvision
python -m pip install -r deployment/requirements-tts.txt
python -m pip install -r deployment/requirements-wav2lip.txt
```

Pull the local question-generation, evaluation, and embedding models, then start both the faculty and student services:

```bash
ollama pull qwen2.5:7b
ollama pull nomic-embed-text
ollama pull llama3
python pipeline.py
```

When local `.venv-tts` and `.venv-wav2lip` environments exist, `pipeline.py`
selects them automatically for XTTS and Wav2Lip. `MAIN_PYTHON`,
`WAV2LIP_PYTHON`, and `STT_PYTHON` remain available as explicit overrides.

Create the first faculty account with `faculty-portal/manage_users.py`, then open `http://127.0.0.1:8001/login`. Students sign in on the same page and are redirected to the assessment interface on port 8000.

### Sprint 1 avatar behavior

The Sprint 1 XTTS voice clone and Wav2Lip examiner are connected to every
assessment turn. Avatar mode is now the default, so launch normally:

```bash
python pipeline.py
```

Avatar mode expects the private/local assets below. They are intentionally
ignored by Git and are already present on the current development Mac:

```text
BabAvatar.png
text-to-speech-model/Sid.wav
Wav2Lip/checkpoints/wav2lip.pth
Wav2Lip/face_detection/detection/sfd/s3fd.pth
```

Publishing prepares every fixed question with the selected examiner and places the
finished clips in `runtime/media` (or the shared `MEDIA_DIR`). Students can start
the new version once preparation finishes. Republish an older exam to prepare it
or to use a newly uploaded professor voice and photo.

Live follow-ups wait for voice synthesis and lip-sync rendering, then play the
finished avatar video on the first playback. The media retry uses the same
behavior without grading the saved answer again. `FOLLOW_UP_PLAYBACK=video` is
the default; explicitly setting it to `audio_first` opts into audio playback
with a background video available on replay. The recording
controls unlock after question playback. An examiner video in the report is a
rendering of the question; the session recording shows what the student saw.

At session start the assessment service asks Ollama to warm the evaluator.
`EVALUATOR_KEEP_ALIVE` controls its requested idle time (default `15m`).
Native launches automatically select CUDA for Whisper when detected and otherwise
use CPU. Set `WHISPER_DEVICE=cpu` to reserve the GPU for other models. The Analytics
view records preparation, transcription, rubric evaluation and examiner media
timings. Startup metrics include the selected Whisper device and precision.

## Orchestration

The application does not use LangChain. A small project-owned Python service
layer performs the orchestration directly:

1. FastAPI receives the recording and Faster Whisper transcribes it.
2. `AssessmentEngine` loads the current question and session state.
3. `CourseIndex` embeds the question and response through Ollama and searches
   the embedded Qdrant index.
4. `Evaluator` sends the rubric, response, and retrieved evidence to the local
   Qwen model and validates its structured result with Pydantic.
5. Deterministic Python rules decide whether to follow up or advance.
6. SQLite records the turn and progress.
7. In avatar mode, XTTS speaks the selected question using the reference voice,
   Wav2Lip animates `BabAvatar.png`, and the browser plays the generated MP4.

This keeps the offline path small, inspectable, and independent of a framework
whose APIs may change. LangChain could be added later, but it is not necessary
for this workflow.

## Local analytics

The faculty portal includes an Analytics screen. A run is recorded for course indexing, question generation, assessment-session starts, and student-answer turns. The dashboard reports:

- total latency plus per-stage timing for transcription, retrieval, model
  evaluation, XTTS, and Wav2Lip;
- process CPU time and peak resident memory;
- Ollama prompt/input tokens and generated/output tokens;
- model load, prompt-evaluation, and generation timings when Ollama returns
  them;
- run success/failure, retrieved passage counts, and non-content operational
  measurements;
- estimated watt-hours per run and in aggregate.

Analytics are stored in `runtime/analytics.sqlite3`, which is ignored by Git.
The analytics tables do not duplicate student transcript text. Electricity on
macOS is estimated using `ANALYTICS_BASE_WATTS` (30 W by default). On an NVIDIA
server, GPU draw is sampled using `nvidia-smi` and added to that base estimate.
For defensible energy reporting, calibrate the base value using an external wall
meter; the built-in figure is not a utility-grade measurement.

## Offline, locally hosted stack

No cloud model API is used. After the packages and model files have been
downloaded during setup, the application can run without internet access:

- Ollama runs the local evaluation and embedding models.
- Qwen2.5 7B is Apache-2.0 licensed and performs rubric evaluation.
- Nomic Embed Text is Apache-2.0 licensed and creates document embeddings.
- Qdrant is Apache-2.0 licensed and runs as an embedded on-disk vector store.
- Faster Whisper performs local transcription.
- XTTS and Wav2Lip provide optional local question media.

The included Wav2Lip project limits its pretrained model and training-data use
to research, academic, and personal purposes. This capstone use fits that scope,
but the avatar component would need a separate licensing review before any
commercial deployment.

## Hartman 2011 Ubuntu server

The production-ready server configuration is maintained on the
`codex/ubuntu-server-deployment` branch so the existing `main` version remains
unchanged. Server installation, GPU configuration, Nginx, HTTPS, and systemd
instructions are in [`deployment/README.md`](deployment/README.md).


### Unified database

The oral-assessment application now uses one SQLite database selected by
`APP_DB_PATH`, with the ERD entities and compatibility views for existing APIs.
See [DATABASE-SCHEMA.md](DATABASE-SCHEMA.md) for migration, storage, and rollback.


### Publication performance (attainment-report)

Unchanged essential questions reuse their previously published spoken wording. Media is content-addressed; modified question wording or changed voice/avatar/rendering inputs generate fresh media. Publication records prepared media URLs. The assessment warms Ollama's evaluator and embedding model before the first answer; `EMBED_KEEP_ALIVE` defaults to `15m`.

Default publication mode: batch generation (`python pipeline.py`). It rewords questions first, runs one XTTS process for all uncached audio, then one Wav2Lip process for all uncached video. Each model is released when its batch exits, rather than holding both on the GPU. For troubleshooting, use `PUBLISH_BATCH_MEDIA=0 python pipeline.py` (or export `PUBLISH_BATCH_MEDIA=0` before the server startup command) to restore sequential generation. Live follow-ups still use on-demand generation. Validate on the target GPU before real exams; timing improvements must be measured.


### Student verification and completion (Sprint 4)

The student must acknowledge recording, transcription and identity photo collection, then capture two separate webcam photos (student ID and face). The existing authenticated session is used; no separate Flask service or login is needed. Photos are decoded and normalized on the server and stored in the additive SESSION_VERIFICATION table in the unified assessment database, with hashes and submission time. Older attempts without verification remain readable. Faculty owners can compare the photos and approve/reject identity from the attainment report. The review is manual and does not change attainment ratings. Photo responses are private, authenticated and not cacheable. Do not commit student data or database backups. Restrict database access and follow institutional retention requirements. Camera access requires localhost or trusted HTTPS on remote browsers. After the final question, a completion screen confirms answers are complete and separately reports whether the full recording was saved; failed recording saves can be retried.


### Exam-specific access control

Published exams are private by default. In the faculty Exam Builder or the course's Exams tab, open Manage Student Access / Student Access and enter existing student usernames (comma or newline separated). Only explicitly assigned students can list or start a published exam. Removing an assignment prevents new attempts but does not erase previous reports or interrupt an already-started attempt. Existing exams must be assigned after updating; no republishing is required. Create accounts using the existing faculty-portal/manage_users.py tool (single account or CSV import). EXAM_ASSIGNMENT is an additive table in the unified SQLite database; no course enrollment system is required.
