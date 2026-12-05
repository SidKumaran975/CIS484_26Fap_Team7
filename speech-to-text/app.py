import logging
import os
import sys
import uuid
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from datetime import datetime

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from faster_whisper import WhisperModel
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

APP_DIR = Path(__file__).resolve().parent
ROOT_DIR = APP_DIR.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from rag.analytics import AnalyticsStore
from rag.config import Settings
from rag.faculty import (
    FacultyAssessmentManager,
    load_published_exam,
    current_portal_user,
    list_published_exams,
    require_portal_student,
    require_portal_user,
)
from rag.media import MediaGenerator
from rag.index import CourseIndex
from rag.recordings import FullRecordingStore, timestamp
from rag.exam_access import can_start_exam
from rag.database import connect

RECORDINGS_DIR = Path(
    os.environ.get("RECORDINGS_DIR", APP_DIR / "recordings")
).resolve()
RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
FACULTY_PORT = int(os.environ.get("PORT", "8001"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    app.state.settings = settings
    app.state.analytics = AnalyticsStore(
        settings.analytics_db_path, settings.analytics_base_watts
    )
    with app.state.analytics.run("application_start") as run:
        with run.stage("assessment_engine_initialization"):
            app.state.manager = FacultyAssessmentManager(settings)
            app.state.media = MediaGenerator(settings)
        with run.stage("whisper_model_load"):
            model = os.environ.get("WHISPER_MODEL", "base.en")
            requested = os.environ.get("WHISPER_DEVICE", "auto")
            device = requested
            if requested == "auto":
                import ctranslate2
                device = "cuda" if ctranslate2.get_cuda_device_count() else "cpu"
            precision = os.environ.get(
                "WHISPER_COMPUTE_TYPE", "int8_float16" if device == "cuda" else "int8"
            )
            try:
                app.state.whisper = WhisperModel(model, device=device, compute_type=precision)
            except (RuntimeError, ValueError) as exc:
                if requested != "auto" or device != "cuda":
                    raise
                logging.getLogger(__name__).warning("Whisper CUDA initialization failed: %s", exc)
                device, precision = "cpu", "int8"
                app.state.whisper = WhisperModel(model, device=device, compute_type=precision)
            run.add_metric("whisper_device", device)
            run.add_metric("whisper_precision", precision)
            app.state.whisper_device = device
            app.state.whisper_precision = precision
    yield
    app.state.manager.close()
    app.state.analytics.close()


app = FastAPI(title="Capstone Oral Assessment", lifespan=lifespan)

@app.get("/accessibility/assets/{filename}")
def accessibility_asset(filename: str):
    if filename not in {"accessibility.css", "accessibility.js", "portal-theme.css"}:
        raise HTTPException(404, "Asset not found")
    return FileResponse(ROOT_DIR / "settings-and-accessibility" / filename, media_type="text/javascript" if filename.endswith(".js") else "text/css")



def require_admin(provided_token: str | None, settings: Settings) -> None:
    if settings.admin_token and provided_token != settings.admin_token:
        raise HTTPException(status_code=403, detail="Invalid administrator token")


def transcribe_audio(model: WhisperModel, audio_path: Path) -> str:
    # Short student recordings often include leading/trailing silence. VAD
    # avoids decoding that silence, while disabling cross-segment text context
    # reduces Whisper's tendency to repeat or invent phrases in quiet audio.
    segments, _ = model.transcribe(
        str(audio_path),
        language="en",
        beam_size=3,
        condition_on_previous_text=False,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
    )
    return " ".join(segment.text.strip() for segment in segments).strip()


def add_media(response: dict, media: MediaGenerator, prompt_key: str, examiner: dict | None = None) -> dict:
    response["replay_video_url"] = None
    if response.get("completed"):
        response["media_url"] = None
        response["media_error"] = None
        return response
    prompt = response.get(prompt_key, "")
    try:
        response["media_url"] = media.generate(prompt, examiner=examiner) if prompt else None
        response["media_error"] = None
    except Exception as exc:  # noqa: BLE001 - convert media errors at API boundary
        if media.settings.media_mode == "avatar":
            raise RuntimeError(f"Examiner video generation failed: {exc}") from exc
        # Explicit non-avatar diagnostic modes remain usable if media fails.
        response["media_url"] = None
        response["media_error"] = str(exc)
    if media.settings.media_mode == "avatar" and not response["media_url"]:
        raise RuntimeError("Examiner video generation did not return a video")
    return response


def faculty_portal_url(request: Request, path: str = "/") -> str:
    return f"{request.url.scheme}://{request.url.hostname}:{FACULTY_PORT}{path}"


@app.get("/")
def home(request: Request):
    user = current_portal_user(request)
    if not user:
        return RedirectResponse(faculty_portal_url(request, "/login"), status_code=303)
    if user["role"] != "student":
        return RedirectResponse(faculty_portal_url(request), status_code=303)
    page = (APP_DIR / "index.html").read_text(encoding="utf-8")
    page = page.replace('<meta name="faculty-port" content="8001">',
                        f'<meta name="faculty-port" content="{FACULTY_PORT}">')
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@app.get("/admin")
def admin_page(request: Request):
    return RedirectResponse(
        f"{request.url.scheme}://{request.url.hostname}:{FACULTY_PORT}/",
        status_code=303,
    )


@app.get('/session-recording.js')
def recording_script():
    return FileResponse(APP_DIR / 'session-recording.js', media_type='text/javascript')


@app.get("/health")
def health():
    try:
        exams = list_published_exams()
    except HTTPException:
        exams = []
    settings: Settings = app.state.settings
    return {
        "status": "ok",
        "published_exams": len(exams),
        "media_mode": settings.media_mode,
        "avatar_enabled": settings.media_mode == "avatar",
        "whisper_device": getattr(app.state, "whisper_device", None),
        "whisper_precision": getattr(app.state, "whisper_precision", None),
        "follow_up_playback": os.environ.get("FOLLOW_UP_PLAYBACK", "video"),
    }


@app.get("/api/course/status")
def course_status(_user: dict = Depends(require_portal_student)):
    exams = list_published_exams(_user["id"])
    return {"ready": bool(exams), "published_exams": len(exams),
            "message": "Published exams are ready." if exams else "A faculty member must publish an exam first."}


@app.post("/api/course/publish")
def publish_course(x_admin_token: str | None = Header(default=None)):
    require_admin(x_admin_token, app.state.settings)
    raise HTTPException(410, "Course indexing now happens from the faculty portal.")


@app.get("/api/analytics/summary")
def analytics_summary(user: dict = Depends(require_portal_user)):
    if user["role"] != "faculty":
        raise HTTPException(status_code=403, detail="Faculty only")
    return app.state.analytics.summary()


@app.get("/api/analytics/runs")
def analytics_runs(
    limit: int = 50,
    user: dict = Depends(require_portal_user),
):
    if user["role"] != "faculty":
        raise HTTPException(status_code=403, detail="Faculty only")
    return {"runs": app.state.analytics.recent_runs(limit)}


class StartSessionRequest(BaseModel):
    exam_id: str
    consent_acknowledged: bool = False


@app.get("/api/exams")
def published_exams(_user: dict = Depends(require_portal_student)):
    return {"exams": list_published_exams(_user["id"])}


@app.post("/api/sessions")
def start_session(body: StartSessionRequest, background_tasks: BackgroundTasks, user: dict = Depends(require_portal_student)):
    with connect(app.state.settings.session_db_path) as c:
        if not can_start_exam(c, body.exam_id, user["id"]):
            raise HTTPException(404, "This exam has not been assigned to you.")
    if not body.consent_acknowledged:
        raise HTTPException(400, "Exam recording and AI usage acknowledgments are required")
    engine = None
    try:
        engine = app.state.manager.engine_for_exam(body.exam_id)
        with app.state.analytics.run("session_start") as run:
            with run.stage("session_creation"):
                response = engine.start_session(user)
            run.add_metric("exam_id", body.exam_id)
            run.add_metric("course_id", engine.assessment.course_id)
            run.set_context(
                session_id=response["session_id"],
                question_id=response["question_id"],
            )
            with run.stage("examiner_media"):
                response = add_media(response, app.state.media, "prompt", engine.examiner)
                retain_question_video(response, engine.sessions)
                background_tasks.add_task(engine.evaluator.warm_up)
                background_tasks.add_task(CourseIndex.warm_up_model, engine.settings.embed_model)
                return response
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Published exam not found") from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    finally:
        if engine is not None:
            engine.close()


ANSWER_PROGRESS = {}


@app.get("/api/answers/progress/{session_id}/{interaction_id}")
def answer_progress(session_id: str, interaction_id: str, user: dict = Depends(require_portal_student)):
    # The key includes the authenticated student. No transcripts or grading data are exposed.
    job = ANSWER_PROGRESS.get((user["id"], session_id, interaction_id))
    return {"stage": job["stage"] if job else None}


@app.post("/api/answers")
async def submit_answer(
    background_tasks: BackgroundTasks,
    session_id: str = Form(...),
    audio: UploadFile | None = File(None),  # absent only when time expired without a recording
    response_start: str = Form(...),
    response_end: str = Form(...),
    interaction_id: str = Form(...),
    timed_out: bool = Form(False),
    user: dict = Depends(require_portal_student),
):
    settings: Settings = app.state.settings
    content_type = (audio.content_type or "") if audio else ""
    if audio is not None and not content_type.startswith("audio/"):
        raise HTTPException(status_code=415, detail="An audio recording is required")

    payload = await audio.read(settings.max_audio_bytes + 1) if audio else b""
    if len(payload) > settings.max_audio_bytes:
        raise HTTPException(status_code=413, detail="Audio recording is too large")
    if not payload and not timed_out:
        raise HTTPException(status_code=400, detail="Audio recording is empty")

    progress_key = (user["id"], session_id, interaction_id)
    progress = None
    try:
        engine = None
        progress = {"stage": "Opening the course index…"}
        if progress_key in ANSWER_PROGRESS:
            progress = None
            raise HTTPException(409, "This answer is already being processed.")
        ANSWER_PROGRESS[progress_key] = progress
        with app.state.analytics.run(
            "assessment_turn", session_id=session_id
        ) as run:
            run.add_metric("audio_bytes", len(payload))
            engine = await run_in_threadpool(
                app.state.manager.engine_for_session, session_id, user["id"]
            )
            start, end = timestamp(response_start), timestamp(response_end)
            with engine.sessions._connection() as c:
                active = c.execute('SELECT InteractionID, QuestionEndTime FROM INTERACTION WHERE SessionID=? AND Evaluation IS NULL',(session_id,)).fetchone()
                if not active or active[0] != interaction_id:
                    raise ValueError('This answer does not belong to the active interaction')
                if timed_out:
                    if not active[1]:
                        raise ValueError("Question playback must finish before its timer expires.")
                    elapsed = (datetime.fromisoformat(end) - datetime.fromisoformat(active[1])).total_seconds()
                    if elapsed < max(0, engine.seconds_per_question - 2):
                        raise ValueError("The question time limit has not expired.")
                full = c.execute('SELECT RecordingStatus FROM RECORDING WHERE RecordingID=?',(session_id,)).fetchone()
                status = c.execute('SELECT SessionStatus FROM "SESSION" WHERE SessionID=?',(session_id,)).fetchone()
                if not full or full[0] != 'recording' or status[0] != 'active':
                    raise ValueError('Full session recording must be active before answering')
            progress["stage"] = "Transcribing your answer…"
            def update_stage(stage):
                progress["stage"] = stage
            engine.progress_callback = update_stage
            audio_format = content_type.split(';')[0].strip().lower()
            suffix = {'audio/webm':'.webm','audio/ogg':'.ogg','audio/wav':'.wav',
                      'audio/x-wav':'.wav','audio/mpeg':'.mp3','audio/mp4':'.m4a',
                      'audio/flac':'.flac'}.get(audio_format,'.audio')
            recording_path = None
            transcript = ""
            if payload:
                recording_path = RECORDINGS_DIR / f"{uuid.uuid4()}{suffix}"
                recording_path.write_bytes(payload)
                with run.stage("speech_to_text"):
                    transcript = await run_in_threadpool(
                        transcribe_audio, app.state.whisper, recording_path
                    )
            run.add_metric("transcript_words", len(transcript.split()))
            with run.stage("assessment_engine"):
                update_stage("Evaluating your answer…")
                run.add_metric("exam_id", engine.exam_id)
                run.add_metric("course_id", engine.assessment.course_id)
                response = await run_in_threadpool(
                    engine.submit_response, session_id, transcript,
                    {"path": str(recording_path) if recording_path else None, "format": audio_format or None, "start_time":start,"end_time":end,"interaction_id":interaction_id},
                    **({"timed_out": True} if timed_out else {}),
                )
            run.set_context(question_id=response["question_id"])
            # The grade and next interaction are saved. Media does not need Qdrant.
            examiner, sessions = engine.examiner, engine.sessions
            await run_in_threadpool(engine.close)
            engine = None
            try:
                with run.stage("examiner_media"):
                    if not response["completed"]:
                        update_stage("Preparing follow-up media…" if response["action"] in {"probe", "clarify", "deepen"} else "Loading the next question…")
                    if (not response["completed"] and response["action"] in {"probe", "clarify", "deepen"}
                            and app.state.settings.media_mode == "avatar"
                            and os.environ.get("FOLLOW_UP_PLAYBACK", "video") == "audio_first"):
                        update_stage("Generating follow-up audio (voice synthesis)…")
                        url = await run_in_threadpool(
                            app.state.media.generate, response["next_prompt"], examiner, speech_only=True
                        )
                        response.update(media_url=url, media_error=None, replay_video_url=url[:-4] + ".mp4")
                        background_tasks.add_task(prepare_replay, response.copy(), examiner, sessions)
                    else:
                        if not response["completed"] and response["action"] in {"probe", "clarify", "deepen"} and app.state.settings.media_mode == "avatar":
                            update_stage("Generating follow-up video (voice synthesis and lip sync)…")
                        response = await run_in_threadpool(
                            add_media, response, app.state.media, "next_prompt", examiner
                        )
                        retain_question_video(response, sessions)
            except Exception as exc:
                # The answer is already committed. Return the next interaction,
                # never ask the student to submit the previous answer again.
                logging.getLogger(__name__).exception("Next question media failed")
                response.update(media_url=None, media_error="Your answer was saved. Retry loading the next question.", replay_video_url=None)
            return response
    except HTTPException:
        raise
    except KeyError as exc:
        raise HTTPException(
            status_code=404, detail="Assessment session not found"
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        stage = progress.get("stage", "Opening assessment") if progress else "Opening assessment"
        logging.getLogger(__name__).error("Answer processing failed at %s (%s)", stage, type(exc).__name__)
        if isinstance(exc, RuntimeError):
            detail = str(exc)
        else:
            detail = f"Answer processing failed during {stage.rstrip(chr(8230))}. Please contact your instructor if it continues."
        raise HTTPException(status_code=503, detail=detail) from exc
    finally:
        if progress is not None and ANSWER_PROGRESS.get(progress_key) is progress:
            ANSWER_PROGRESS.pop(progress_key, None)
        if engine is not None:
            await run_in_threadpool(engine.close)


@app.post("/api/sessions/{session_id}/question-media/{interaction_id}")
def retry_question_media(session_id: str, interaction_id: str, background_tasks: BackgroundTasks, user: dict = Depends(require_portal_student)):
    manager = app.state.manager
    try:
        session = manager.session_for_student(session_id, user["id"])
        if session.get("student_id") is None or session["completed"]:
            raise HTTPException(409, "No active assessment question.")
        with manager.sessions._connection() as c:
            pending = c.execute('SELECT ActualQuestionTxt FROM INTERACTION WHERE SessionID=? AND InteractionID=? AND Evaluation IS NULL',
                                (session_id, interaction_id)).fetchone()
            active = c.execute('SELECT SessionStatus FROM "SESSION" WHERE SessionID=?', (session_id,)).fetchone()
            if not pending or not active or active[0] != "active":
                raise HTTPException(409, "This question is no longer active.")
        exam, _ = load_published_exam(session["exam_id"])
        response = {"session_id": session_id, "interaction_id": interaction_id, "next_prompt": pending[0], "completed": False}
        examiner = exam.get("examiner")
        if session["follow_up_count"] and app.state.settings.media_mode == "avatar" and os.environ.get("FOLLOW_UP_PLAYBACK", "video") == "audio_first":
            url = app.state.media.generate(pending[0], examiner, speech_only=True)
            response.update(media_url=url, media_error=None, replay_video_url=url[:-4] + ".mp4")
            background_tasks.add_task(prepare_replay, response.copy(), examiner, manager.sessions)
        else:
            response = add_media(response, app.state.media, "next_prompt", examiner)
            retain_question_video(response, manager.sessions)
        return {key: response.get(key) for key in ("media_url", "media_error", "replay_video_url")}
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(403, "Assessment access denied.") from exc
    except KeyError as exc:
        raise HTTPException(404, "Assessment not found.") from exc
    except Exception as exc:
        logging.getLogger(__name__).exception("Media retry failed")
        raise HTTPException(503, "Could not load the question media. Retry or contact your instructor.") from exc


def prepare_replay(response, examiner, sessions):
    try:
        with app.state.analytics.run("follow_up_video", session_id=response["session_id"]):
            response["media_url"] = app.state.media.generate(response["next_prompt"], examiner)
            retain_question_video(response, sessions)
    except Exception:
        logging.getLogger(__name__).exception("Could not prepare follow-up video for replay")


def retain_question_video(response, sessions):
    """Keep an audit copy separate from the regenerable media cache."""
    url = response.get('media_url')
    interaction_id = response.get('interaction_id')
    if not url or not interaction_id:
        return
    source = app.state.settings.media_dir / Path(url).name
    if source.suffix != '.mp4':
        return
    destination = RECORDINGS_DIR / response['session_id'] / (interaction_id + '.mp4')
    destination.parent.mkdir(parents=True,exist_ok=True)
    shutil.copy2(source,destination)
    sessions.question_media(response['session_id'], str(destination), interaction_id=interaction_id)


class RecordingEvent(BaseModel):
    event: str
    timestamp: str
    interaction_id: str | None = None
    chunk_count: int = 0


@app.post('/api/sessions/{session_id}/recording-events')
def recording_event(session_id: str, body: RecordingEvent, user: dict = Depends(require_portal_student)):
    try:
        app.state.manager.session_for_student(session_id,user['id'])
        sessions = app.state.manager.sessions
        store = FullRecordingStore(sessions.path, RECORDINGS_DIR)
        if body.event == 'recording_start':
            store.start(session_id,body.timestamp)
        elif body.event in ('question_start','question_end'):
            with sessions._connection() as c:
                active = c.execute('SELECT RecordingStatus FROM RECORDING WHERE RecordingID=?',(session_id,)).fetchone()
                if not active or active[0] != 'recording':
                    raise ValueError('Full session recording must be active before question playback')
            sessions.timing_event(session_id,body.interaction_id,body.event,timestamp(body.timestamp))
        elif body.event in ('recording_end','recording_interrupted'):
            store.finish(session_id,body.chunk_count,body.timestamp,body.event == 'recording_interrupted')
        else:
            raise ValueError('Unknown recording event')
        return {'ok':True}
    except PermissionError as exc:
        raise HTTPException(403,str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404,'Session not found') from exc
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc


@app.post('/api/sessions/{session_id}/recording-chunks/{index}')
async def recording_chunk(session_id: str, index: int, video: UploadFile = File(...), user: dict = Depends(require_portal_student)):
    try:
        await run_in_threadpool(app.state.manager.session_for_student,session_id,user['id'])
        payload = await video.read(32 * 1024 * 1024 + 1)
        if len(payload) > 32 * 1024 * 1024:
            raise HTTPException(413,'Recording segment is too large')
        await run_in_threadpool(FullRecordingStore(app.state.manager.sessions.path,RECORDINGS_DIR).chunk,session_id,index,payload)
        return {'ok':True}
    except PermissionError as exc:
        raise HTTPException(403,str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404,'Session not found') from exc
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc


@app.head("/api/media/{filename}")
@app.get("/api/media/{filename}")
def serve_media(filename: str):
    media_dir = app.state.settings.media_dir.resolve()
    media_path = (media_dir / filename).resolve()
    if media_path.parent != media_dir or media_path.suffix not in {".wav", ".mp4"}:
        raise HTTPException(status_code=404, detail="Media not found")
    if not media_path.is_file():
        raise HTTPException(status_code=404, detail="Media not found")
    media_type = "video/mp4" if media_path.suffix == ".mp4" else "audio/wav"
    return FileResponse(media_path, media_type=media_type)
