"""
Faculty Exam Builder backend.

Serves the faculty page and turns uploaded course material into oral-exam
questions with Llama 3 running in Ollama.

Run:
    pip install -r requirements.txt
    ollama pull llama3
    cd faculty-portal
    python app.py
Then open http://127.0.0.1:8001/login

Port 8001 because speech-to-text/app.py (the student exam page) already uses 8000.

Faculty create courses, upload material to a course, and build exams from it:
    course -> documents -> generate (Llama 3 via Ollama) -> review -> publish

Pipeline position (matches the team's "Models used" table):
    Faculty uploads material  ->  THIS SERVER  ->  Llama 3 (Ollama)  ->  approved questions
    Published exams are saved as JSON in ./exams/ and served at GET /api/exams/{id}.
    The student side (avatar: XTTS v2 -> Wav2Lip, answers: Faster Whisper) reads from there.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
import io
import logging
import json
import random
import os
import re
import shutil
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

import auth
from auth import current_user, home_for, require_faculty, require_user
from pydantic import BaseModel, Field, TypeAdapter, ValidationError, field_validator

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from rag.analytics import AnalyticsStore, record_ollama_call
from rag.attainment_metrics import CREATE_METRICS, MAX_BYTES, append_metrics, latest_metrics, parse_metrics
from rag.config import Settings
from rag.evaluator import Evaluator
from rag.rubric import ExamCriterion, parse_rubric_csv
from rag.media import MediaGenerator
from rag.index import CourseIndex
from rag.profiles import profile_paths, save_profile
from rag.question_import import match_question_rubrics, parse_question_file
from rag.rosters import parse_account_roster, parse_assignment_workbook
from rag.sessions import SessionStore
from rag.exam_access import initialize_assignments, can_start_exam, assigned_students, assign_students, remove_assignment
from rag.verification import initialize_verification, owned_session, verification_summary, review_verification
from rag.database import database_path, initialize_database, connect, update_existing_questions, save_avatar, save_publication, read_publication

# ================= CONFIG (override with environment variables) =================
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llama3")       # same tag as the team's table
NUM_CTX = int(os.getenv("NUM_CTX", "4096"))              # leaves room for two parallel requests
NUM_PREDICT = int(os.getenv("NUM_PREDICT", "512"))
TEMPERATURE = float(os.getenv("TEMPERATURE", "0.7"))
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "300"))     # seconds per call; local CPU runs are slow
PORT = int(os.getenv("PORT", "8001"))   # 8000 is taken by speech-to-text/app.py
HOST = os.getenv("HOST", "127.0.0.1")                    # matches pipeline.py; set 0.0.0.0 to allow other machines (no login, see README)
CORS_ORIGINS = [o for o in os.getenv("CORS_ORIGINS", "").split(",") if o]  # empty = same-origin only (the page is served by this server)

CHUNK_CHARS = 1500          # ~375 tokens per chunk
CHUNKS_PER_QUESTION = 3     # ~1.1K tokens of material per prompt, well inside 8K
QUESTION_GENERATION_CONCURRENCY = max(
    1, int(os.getenv("QUESTION_GENERATION_CONCURRENCY", "2"))
)
MAX_UPLOAD_MB = 25
ALLOWED_EXT = {".pdf", ".docx", ".pptx", ".txt", ".md"}

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = database_path()
EXAMS_DIR = Path(os.getenv("FACULTY_EXAMS_DIR", BASE_DIR / "exams")).resolve()
COURSE_STORAGE_DIR = Path(
    os.getenv("FACULTY_COURSE_STORAGE", ROOT_DIR / "runtime" / "faculty-courses")
).resolve()
COURSE_INDEX_DIR = Path(
    os.getenv("FACULTY_INDEX_STORAGE", ROOT_DIR / "runtime" / "faculty-indexes")
).resolve()
ANALYTICS_DB_PATH = DB_PATH
SESSION_DB_PATH = DB_PATH
EMBED_MODEL = os.getenv("RAG_EMBED_MODEL", "nomic-embed-text")
ANALYTICS_BASE_WATTS = float(os.getenv("ANALYTICS_BASE_WATTS", "30"))
STATIC_PAGE = BASE_DIR / "index.html"   # same layout as speech-to-text/
LOGIN_PAGE = BASE_DIR / "login.html"
REPORT_PAGE = BASE_DIR / "report.html"
EXAMS_DIR.mkdir(parents=True, exist_ok=True)
COURSE_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
COURSE_INDEX_DIR.mkdir(parents=True, exist_ok=True)
ANALYTICS = AnalyticsStore(ANALYTICS_DB_PATH, ANALYTICS_BASE_WATTS)
TRANSCRIPTS = SessionStore(SESSION_DB_PATH)

# ================= DATABASE (SQLite, no setup needed) =================
def db():
    return connect(DB_PATH)


def init_db():
    initialize_database(DB_PATH)
    with db() as c:
        c.execute(CREATE_METRICS)


init_db()


def course_materials_dir(course_id: str) -> Path:
    return COURSE_STORAGE_DIR / course_id / "materials"


def course_index_dir(course_id: str) -> Path:
    return COURSE_INDEX_DIR / course_id / "qdrant"


def mark_course_index_dirty(course_id: str) -> None:
    (course_index_dir(course_id).parent / "manifest.json").unlink(missing_ok=True)


def clean_relative_path(value: str, fallback: str) -> Path:
    """Return a safe relative upload path while preserving folder structure."""
    raw = (value or fallback).replace("\\", "/").strip("/")
    parts = [part for part in PurePosixPath(raw).parts if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise HTTPException(400, "Invalid upload path.")
    safe_parts = [re.sub(r"[^A-Za-z0-9._() -]", "_", part) for part in parts]
    return Path(*safe_parts)

# ================= TEXT EXTRACTION =================
def extract_text(filename: str, data: bytes) -> str:
    ext = Path(filename).suffix.lower()
    if ext in (".txt", ".md"):
        return data.decode("utf-8", errors="ignore")
    if ext == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        return "\n\n".join((p.extract_text() or "") for p in reader.pages)
    if ext == ".docx":
        import docx
        d = docx.Document(io.BytesIO(data))
        parts = [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                parts.append(" | ".join(cell.text for cell in row.cells))
        return "\n".join(parts)
    if ext == ".pptx":
        from pptx import Presentation
        prs = Presentation(io.BytesIO(data))
        slides = []
        for n, slide in enumerate(prs.slides, 1):
            texts = [sh.text_frame.text for sh in slide.shapes if sh.has_text_frame and sh.text_frame.text.strip()]
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
                texts.append("Speaker notes: " + slide.notes_slide.notes_text_frame.text)
            if texts:
                slides.append(f"[Slide {n}]\n" + "\n".join(texts))
        return "\n\n".join(slides)
    raise ValueError(f"Unsupported file type: {ext}")


def chunk_text(text: str, size: int = CHUNK_CHARS) -> list[str]:
    """Split on paragraph boundaries, packing paragraphs up to ~size characters."""
    text = re.sub(r"[ \t]+", " ", text)
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks, cur = [], ""
    for p in paras:
        while len(p) > size:                     # very long paragraph: hard split
            if cur:
                chunks.append(cur); cur = ""
            chunks.append(p[:size]); p = p[size:]
        if len(cur) + len(p) + 2 > size and cur:
            chunks.append(cur); cur = p
        else:
            cur = f"{cur}\n\n{p}" if cur else p
    if cur:
        chunks.append(cur)
    return [c for c in chunks if len(c) > 80]    # drop slivers like page numbers


# ================= RETRIEVAL =================
# Keyword overlap, not embeddings: zero extra models to download.
# Swap in Ollama embeddings (e.g. nomic-embed-text) later if quality isn't good enough.
STOP = set("the a an and or of to in on for with is are be by as at from that this it its into how what why when which".split())


def words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if len(w) > 2 and w not in STOP}


def pick_chunks(material_ids: list[str], focus_topics: list[str], n_questions: int) -> list[list[dict]]:
    """Return one list of chunks per question, spreading questions across the material."""
    with db() as c:
        marks = ",".join("?" * len(material_ids))
        rows = c.execute(
            f"""SELECT ch.text, ch.idx, m.filename FROM chunks ch JOIN materials m ON m.id = ch.material_id
                WHERE ch.material_id IN ({marks}) ORDER BY m.uploaded_at, ch.idx""", material_ids).fetchall()
    if not rows:
        raise HTTPException(400, "No readable text in the uploaded material. Scanned PDFs need OCR first.")
    chunks = [dict(r) for r in rows]

    if focus_topics:
        q = words(" ".join(focus_topics))
        scored = sorted(chunks, key=lambda ch: len(q & words(ch["text"])), reverse=True)
        relevant = [ch for ch in scored if q & words(ch["text"])]
        pool = relevant if len(relevant) >= n_questions else scored
    else:
        pool = chunks

    # Spread question anchors evenly through the pool, then add neighbours for context.
    groups = []
    step = max(1, len(pool) // n_questions)
    for i in range(n_questions):
        anchor = (i * step) % len(pool)
        group = [pool[(anchor + k) % len(pool)] for k in range(min(CHUNKS_PER_QUESTION, len(pool)))]
        groups.append(group)
    return groups


# ================= LLAMA 3 VIA OLLAMA =================
STYLE_TEXT = {
    "conceptual": "ask the student to explain a concept in their own words",
    "application": "give a short scenario and ask the student to apply a concept to it",
    "compare": "ask the student to compare and contrast two related ideas",
    "justify": "ask the student to make and defend a decision",
}
LEVEL_TEXT = {
    "intro": "introductory: recall and define",
    "intermediate": "intermediate: explain and apply",
    "advanced": "advanced: analyze and evaluate",
}

SYSTEM_PROMPT = (
    "You write questions for spoken (oral) university exams. The student hears the question read aloud "
    "by an avatar and answers out loud, so questions must be one or two plain sentences, with no lists, "
    "code, tables, formulas, or references to figures. Use ONLY the course material provided. "
    "Respond with JSON only."
)


def build_prompt(material: list[dict], s: "GenerateRequest", style: str, avoid: list[str]) -> str:
    excerpt = "\n\n---\n\n".join(f"(from {m['filename']})\n{m['text']}" for m in material)
    follow = ('"follow_up": "one short probing question to ask after the student answers",'
              if s.include_follow_ups else "")
    avoid_txt = ("\nDo NOT repeat or closely paraphrase these existing questions:\n- " + "\n- ".join(avoid)) if avoid else ""
    return f"""COURSE: {s.course}
DIFFICULTY: {LEVEL_TEXT.get(s.difficulty, s.difficulty)}
QUESTION STYLE: {STYLE_TEXT.get(style, style)}
{"FOCUS TOPICS: " + ", ".join(s.focus_topics) if s.focus_topics else ""}

COURSE MATERIAL:
{excerpt}
{avoid_txt}

Write exactly ONE oral exam question based on the material above.
Return JSON with exactly these keys:
{{
  "question": "the question, spoken-friendly",
  "key_points": ["3 to 5 short points a strong answer must cover, taken from the material"],
  {follow}
  "source_quote": "a short sentence copied from the material that the question is based on"
}}"""


async def ask_llama(prompt: str) -> dict:
    payload = {
        "model": OLLAMA_MODEL,
        "format": "json",                         # forces valid JSON from Llama 3
        "stream": False,
        "options": {
            "num_ctx": NUM_CTX,
            "num_predict": NUM_PREDICT,
            "temperature": TEMPERATURE,
        },
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
    }
    try:
        async with httpx.AsyncClient(timeout=LLM_TIMEOUT) as client:
            r = await client.post(f"{OLLAMA_URL}/api/chat", json=payload)
    except httpx.ConnectError:
        raise HTTPException(503, f"Can't reach Ollama at {OLLAMA_URL}. Start it with 'ollama serve'.")
    except httpx.TimeoutException:
        raise HTTPException(504, f"Llama 3 took longer than {LLM_TIMEOUT:.0f}s. Try fewer questions or raise LLM_TIMEOUT.")
    if r.status_code == 404:
        raise HTTPException(503, f"Model '{OLLAMA_MODEL}' isn't pulled. Run: ollama pull {OLLAMA_MODEL}")
    r.raise_for_status()
    body = r.json()
    record_ollama_call(body, operation="question_generation", model=OLLAMA_MODEL, item_count=1)
    content = body["message"]["content"]
    return json.loads(content)


def clean_question(raw: dict, material: list[dict], include_follow_up: bool) -> Optional[dict]:
    """Validate Llama's output. Returns None if it's unusable so the caller can retry."""
    q = str(raw.get("question", "")).strip()
    kp = raw.get("key_points", [])
    if isinstance(kp, str):
        kp = [x.strip(" -•") for x in kp.split("\n") if x.strip()]
    kp = [str(x).strip() for x in kp if str(x).strip()]
    if len(q) < 15 or not kp:
        return None
    # Use the chunk Llama quoted from as the source; fall back to the first chunk.
    quote = str(raw.get("source_quote", "")).strip()
    src = next((m for m in material if quote and quote[:40].lower() in m["text"].lower()), material[0])
    out = {
        "id": "q_" + uuid.uuid4().hex[:8],
        "question": q,
        "key_points": kp[:5],
        "source_file": src["filename"],
        "source_excerpt": src["text"][:700] + ("…" if len(src["text"]) > 700 else ""),
    }
    if include_follow_up:
        out["follow_up"] = str(raw.get("follow_up", "")).strip()
    return out


async def generate_one(material, s, style, avoid, attempts=3) -> dict:
    for _ in range(attempts):
        try:
            raw = await ask_llama(build_prompt(material, s, style, avoid))
        except json.JSONDecodeError:
            continue
        q = clean_question(raw, material, s.include_follow_ups)
        if q:
            return q
    raise HTTPException(502, "Llama 3 returned unusable output three times in a row. Try again or adjust the settings.")


# ================= API MODELS =================
class CourseIn(BaseModel):
    code: str = Field(min_length=1, max_length=20)
    name: str = Field(min_length=1, max_length=120)
    term: str = Field("", max_length=40)


class GenerateRequest(BaseModel):
    course_id: str
    course: str = ""                 # filled in by the server from the course record
    title: str = Field("", max_length=200)
    seconds_per_question: int = Field(180, ge=30, le=1800)
    material_ids: list[str] = []     # empty = every document in the course
    num_questions: int = Field(5, ge=1, le=20)
    difficulty: str = "intermediate"
    styles: list[str] = ["conceptual"]
    focus_topics: list[str] = []
    include_follow_ups: bool = True
    max_follow_ups: int | None = Field(default=None, ge=0, le=20)


class RegenerateRequest(GenerateRequest):
    question_id: str


class PublishRequest(GenerateRequest):
    questions: list[dict]

    @field_validator("questions")
    @classmethod
    def validate_question_rubrics(cls, questions):
        adapter = TypeAdapter(list[ExamCriterion])
        for question in questions:
            if "rubric" in question:
                question["rubric"] = [c.model_dump() for c in adapter.validate_python(question["rubric"])]
            if "attainment_rubric" in question:
                ratings = question["attainment_rubric"]
                if (not isinstance(ratings, dict) or set(ratings) != {"met", "partial", "not_met"}
                        or any(not isinstance(v, str) or not v.strip() or len(v) > 500 for v in ratings.values())):
                    raise ValueError("Each question rubric needs three descriptions of 1 to 500 characters.")
        return questions


# ================= OWNERSHIP HELPERS =================
# Faculty only ever see their own courses. Anything else is a 404, so IDs of
# other people's courses and exams can't be probed.
def get_course(course_id: str, user: dict) -> dict:
    with db() as c:
        row = c.execute("SELECT * FROM courses WHERE id=? AND owner_id=?", (course_id, user["id"])).fetchone()
    if not row:
        raise HTTPException(404, "Course not found.")
    return dict(row)


def get_exam_row(exam_id: str, user: dict) -> dict:
    check_exam_id(exam_id)
    with db() as c:
        row = c.execute("""SELECT e.* FROM exams e JOIN courses co ON co.id = e.course_id
                           WHERE e.id=? AND co.owner_id=?""", (exam_id, user["id"])).fetchone()
    if not row:
        raise HTTPException(404, "Exam not found.")
    return dict(row)


def resolve_materials(course: dict, material_ids: list[str]) -> list[str]:
    """Every requested document must belong to this course. Empty list = all of them."""
    with db() as c:
        owned = [r["id"] for r in c.execute("SELECT id FROM materials WHERE course_id=? ORDER BY uploaded_at",
                                            (course["id"],))]
    if not owned:
        raise HTTPException(400, f"{course['code']} has no documents yet. Upload course material first.")
    if not material_ids:
        return owned
    bad = set(material_ids) - set(owned)
    if bad:
        raise HTTPException(400, "Some selected documents don't belong to this course.")
    return material_ids


def check_exam_id(exam_id: str) -> None:
    if not re.fullmatch(r"exam_[0-9a-f]{10}", exam_id):
        raise HTTPException(404, "Exam not found.")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ================= APP + PAGES =================
app = FastAPI(title="Faculty Exam Builder")

@app.get("/accessibility/assets/{filename}")
def accessibility_asset(filename: str):
    if filename not in {"accessibility.css", "accessibility.js", "portal-theme.css"}:
        raise HTTPException(404, "Asset not found")
    return FileResponse(ROOT_DIR / "settings-and-accessibility" / filename, media_type="text/javascript" if filename.endswith(".js") else "text/css")

if CORS_ORIGINS:   # only needed if the page is hosted somewhere other than this server
    app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])
app.include_router(auth.router)


@app.get("/login")
def login_page():
    # Keep the role chooser reachable so a shared browser can switch accounts.
    return FileResponse(LOGIN_PAGE, headers={"Cache-Control": "no-store"})


@app.get("/")
def index(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if user["role"] != "faculty":              # students never see the exam builder
        return RedirectResponse(home_for(user, request), status_code=303)
    return FileResponse(STATIC_PAGE, headers={"Cache-Control": "no-store"})


@app.get("/api/health", dependencies=[Depends(require_faculty)])
async def health():
    question_model_ready = False
    embedding_model_ready = False
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            tags = (await client.get(f"{OLLAMA_URL}/api/tags")).json()
        names = {m["name"].split(":")[0] for m in tags.get("models", [])}
        question_model_ready = OLLAMA_MODEL.split(":")[0] in names
        embedding_model_ready = EMBED_MODEL.split(":")[0] in names
    except Exception:
        pass
    return {"server": True, "ollama": question_model_ready and embedding_model_ready,
            "question_model_ready": question_model_ready,
            "embedding_model_ready": embedding_model_ready,
            "model": OLLAMA_MODEL, "ollama_url": OLLAMA_URL, "embedding_model": EMBED_MODEL}


@app.get("/api/analytics/summary")
def analytics_summary(user: dict = Depends(require_faculty)):
    return ANALYTICS.summary()


@app.get("/api/analytics/runs")
def analytics_runs(limit: int = 50, user: dict = Depends(require_faculty)):
    return {"runs": ANALYTICS.recent_runs(limit)}


# ---- Analytics drill-down: courses -> exams -> sessions -> attainment report ----
@app.get("/api/analytics/courses")
def analytics_courses(user: dict = Depends(require_faculty)):
    from rag.course_reports import courses_for_faculty

    with db() as connection:
        return {"courses": courses_for_faculty(connection, user["id"])}


@app.get("/api/analytics/courses/{course_id}/exams")
def analytics_course_exams(course_id: str, user: dict = Depends(require_faculty)):
    from rag.course_reports import exams_for_course

    with db() as connection:
        result = exams_for_course(connection, user["id"], course_id)
    if result is None:
        raise HTTPException(404, "Course not found.")
    return result


@app.get("/api/analytics/exams/{exam_id}/sessions")
def analytics_exam_sessions(exam_id: str, user: dict = Depends(require_faculty)):
    from rag.course_reports import sessions_for_exam

    with db() as connection:
        result = sessions_for_exam(connection, user["id"], exam_id)
    if result is None:
        raise HTTPException(404, "Exam not found.")
    return result


@app.get("/api/transcripts")
def assessment_transcripts(
    limit: int = 50, user: dict = Depends(require_faculty)
):
    """Return transcripts only for exams owned by the signed-in professor."""
    with db() as connection:
        rows = connection.execute(
            """SELECT e.id AS exam_id, e.title, co.code AS course
               FROM exams e JOIN courses co ON co.id=e.course_id
               WHERE co.owner_id=?""",
            (user["id"],),
        ).fetchall()
    exams = {
        str(row["exam_id"]): {
            "exam_title": row["title"] or "Untitled exam",
            "course": row["course"],
        }
        for row in rows
    }
    sessions = TRANSCRIPTS.list_for_exams(list(exams), limit)
    for session in sessions:
        session.update(exams.get(str(session["exam_id"]), {}))
    return {"sessions": sessions}


@app.get('/api/recordings/{recording_id}')
def student_recording(recording_id: str, user: dict = Depends(require_faculty)):
    """Serve audio only to the faculty member who owns the associated course."""
    with db() as c:
        row = c.execute('''SELECT r.AudioFilePath,r.FileFormat FROM RESP_REC r
            JOIN RESPONSE response ON response.ResponseID=r.ResponseID
            JOIN INTERACTION i ON i.InteractionID=response.InteractionID
            JOIN "SESSION" s ON s.SessionID=i.SessionID
            JOIN EXAM e ON e.ExamID=s.ExamID
            JOIN COURSE course ON course.CourseID=e.CourseID
            WHERE r.RecordingID=? AND course.UserID=? AND e.DeletedAt IS NULL''',
            (recording_id,user['id'])).fetchone()
    if not row or not Path(row['AudioFilePath']).is_file():
        raise HTTPException(404,'Recording not found.')
    path = Path(row['AudioFilePath'])
    return FileResponse(path,media_type=row['FileFormat'] or 'application/octet-stream',
                        filename=path.name,content_disposition_type='inline')
# ================= ATTAINMENT REPORT =================
@app.get('/api/full-recordings/{recording_id}')
def full_session_recording(recording_id: str, user: dict = Depends(require_faculty)):
    with db() as c:
        row = c.execute('''SELECT r.RecordingPath FROM RECORDING r JOIN "SESSION" s USING(SessionID)
            JOIN EXAM e USING(ExamID) JOIN COURSE course ON course.CourseID=e.CourseID
            WHERE r.RecordingID=? AND course.UserID=? AND e.DeletedAt IS NULL''',(recording_id,user['id'])).fetchone()
    if not row or not row[0] or not Path(row[0]).is_file():
        raise HTTPException(404,'Full recording not found')
    return FileResponse(row[0],media_type='video/webm',content_disposition_type='inline',filename='full-session.webm')


@app.get('/api/question-videos/{interaction_id}')
def question_video(interaction_id: str, user: dict = Depends(require_faculty)):
    with db() as c:
        row = c.execute('''SELECT i.ActualQuestionVid FROM INTERACTION i JOIN "SESSION" s USING(SessionID)
            JOIN EXAM e USING(ExamID) JOIN COURSE course ON course.CourseID=e.CourseID
            WHERE i.InteractionID=? AND course.UserID=? AND e.DeletedAt IS NULL''',(interaction_id,user['id'])).fetchone()
    if not row or not row[0] or not Path(row[0]).is_file():
        raise HTTPException(404,'Question video not found')
    return FileResponse(row[0],media_type='video/mp4',content_disposition_type='inline',filename='question.mp4')


@app.get("/reports/{session_id}")
def attainment_report_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if user["role"] != "faculty":
        return RedirectResponse(home_for(user, request), status_code=303)
    return FileResponse(REPORT_PAGE, headers={"Cache-Control": "no-store"})


@app.get("/api/reports/{session_id}")
def attainment_report(session_id: str, user: dict = Depends(require_faculty)):
    """One student's attainment report, only for exams the professor owns."""
    from rag.report import build_attainment_report, load_turns

    try:
        session = TRANSCRIPTS.get(session_id)
    except KeyError:
        raise HTTPException(404, "Report not found.")
    exam_id = str(session.get("exam_id") or "")
    with db() as connection:
        owned = connection.execute(
            """SELECT e.id FROM exams e JOIN courses co ON co.id=e.course_id
               WHERE e.id=? AND co.owner_id=?""",
            (exam_id, user["id"]),
        ).fetchone()
    if not owned:
        raise HTTPException(404, "Report not found.")
    try:
        with db() as connection:
            exam = read_publication(connection, exam_id)
    except KeyError:
        raise HTTPException(404, "The published exam for this report is missing.")
    report = build_attainment_report(exam, session, load_turns(TRANSCRIPTS, session_id))
    with db() as connection:
        recordings = connection.execute(
            "SELECT RecordingID, StartTime, EndTime, RecordingStatus, RecordingPath "
            "FROM RECORDING WHERE SessionID=? ORDER BY StartTime, RecordingID",
            (session_id,),
        ).fetchall()
    with db() as connection:
        report["verification"] = verification_summary(connection, session_id)
    report['recordings'] = [
        {'id': row['RecordingID'], 'start_time': row['StartTime'],
         'end_time': row['EndTime'], 'status': row['RecordingStatus'],
         'url': f"/api/full-recordings/{row['RecordingID']}" if row['RecordingPath'] else None}
        for row in recordings
    ]
    return report


class IdentityReviewRequest(BaseModel):
    status: str
    note: str = Field(default="", max_length=1000)


@app.get("/api/reports/{session_id}/verification/{kind}")
def identity_photo(session_id: str, kind: str, user: dict = Depends(require_faculty)):
    if kind not in ("id", "face"):
        raise HTTPException(404, "Verification photo not found.")
    with db() as connection:
        if not owned_session(connection, session_id, user["id"]):
            raise HTTPException(404, "Verification photo not found.")
        initialize_verification(connection)
        column = "IDPhoto" if kind == "id" else "FacePhoto"
        row = connection.execute(f"SELECT {column} FROM SESSION_VERIFICATION WHERE SessionID=?", (session_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Verification photo not found.")
        photo = bytes(row[0])
    return Response(photo, media_type="image/jpeg", headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@app.post("/api/reports/{session_id}/verification")
def review_identity(session_id: str, body: IdentityReviewRequest, user: dict = Depends(require_faculty)):
    try:
        with db() as connection:
            result = review_verification(connection, session_id, user["id"], body.status, body.note.strip())
        return {"verification": result}
    except PermissionError:
        raise HTTPException(404, "Verification record not found.") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


# ================= COURSES =================
@app.get("/api/courses")
def list_courses(user: dict = Depends(require_faculty)):
    with db() as c:
        rows = c.execute("""
            SELECT co.id, co.code, co.name, co.term, co.created_at,
              (SELECT COUNT(*) FROM materials m WHERE m.course_id = co.id) AS documents,
              (SELECT COUNT(*) FROM exams e WHERE e.course_id = co.id) AS exams,
              (SELECT COUNT(*) FROM exams e WHERE e.course_id = co.id AND e.status='published') AS published
            FROM courses co WHERE co.owner_id=? ORDER BY co.code""", (user["id"],)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/courses")
def create_course(body: CourseIn, user: dict = Depends(require_faculty)):
    cid = "crs_" + uuid.uuid4().hex[:10]
    with db() as c:
        c.execute("INSERT INTO courses VALUES (?,?,?,?,?,?)",
                  (cid, user["id"], body.code.strip().upper(), body.name.strip(), body.term.strip(), now()))
    return get_course(cid, user)


@app.put("/api/courses/{course_id}")
def update_course(course_id: str, body: CourseIn, user: dict = Depends(require_faculty)):
    get_course(course_id, user)
    with db() as c:
        c.execute("UPDATE courses SET code=?, name=?, term=? WHERE id=?",
                  (body.code.strip().upper(), body.name.strip(), body.term.strip(), course_id))
    return get_course(course_id, user)


@app.delete("/api/courses/{course_id}")
def delete_course(course_id: str, user: dict = Depends(require_faculty)):
    """Deletes the course, its documents, and its exams (including published ones)."""
    get_course(course_id, user)
    with db() as c:
        exam_ids = [r["id"] for r in c.execute("SELECT id FROM exams WHERE course_id=?", (course_id,))]
        c.execute("DELETE FROM chunks WHERE material_id IN (SELECT id FROM materials WHERE course_id=?)", (course_id,))
        c.execute("DELETE FROM materials WHERE course_id=?", (course_id,))
        c.execute("DELETE FROM exams WHERE course_id=?", (course_id,))
        c.execute("DELETE FROM courses WHERE id=?", (course_id,))
    for eid in exam_ids:
        (EXAMS_DIR / f"{eid}.json").unlink(missing_ok=True)
    shutil.rmtree(COURSE_STORAGE_DIR / course_id, ignore_errors=True)
    shutil.rmtree(COURSE_INDEX_DIR / course_id, ignore_errors=True)
    return {"ok": True, "deleted_exams": len(exam_ids)}


@app.get("/api/templates/student-account-roster.csv", dependencies=[Depends(require_faculty)])
def student_account_roster_template():
    return FileResponse(
        BASE_DIR / "test-rosters" / "student-account-roster.csv",
        media_type="text/csv",
        filename="student-account-roster.csv",
    )


@app.get("/api/templates/exam-assignment-roster.xlsx", dependencies=[Depends(require_faculty)])
def exam_assignment_roster_template():
    return FileResponse(
        BASE_DIR / "test-rosters" / "exam-assignment-roster.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="exam-assignment-roster.xlsx",
    )


@app.post("/api/courses/{course_id}/student-accounts")
async def upload_student_accounts(
    course_id: str,
    file: UploadFile = File(...),
    user: dict = Depends(require_faculty),
):
    """Create missing student accounts and enroll every listed student in the course."""
    get_course(course_id, user)
    if Path(file.filename or "").suffix.lower() != ".csv":
        raise HTTPException(400, "Student account roster must be a CSV file.")
    try:
        rows = parse_account_roster(await file.read())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    for row in rows:
        username = auth.normalize(row["username"])
        if not username.replace(".", "").replace("_", "").replace("-", "").isalnum():
            raise HTTPException(400, f"Invalid username: {row['username']}")
        if len(row["password"]) < auth.MIN_PASSWORD:
            raise HTTPException(400, f"Password for {username} must be at least {auth.MIN_PASSWORD} characters.")

    usernames = [auth.normalize(row["username"]) for row in rows]
    placeholders = ",".join("?" for _ in usernames)
    with db() as connection:
        existing = {row["UserName"]: dict(row) for row in connection.execute(
            f'SELECT UserID,UserName,Role FROM "USER" WHERE UserName IN ({placeholders})', usernames
        )}
    wrong_roles = sorted(name for name, account in existing.items() if account["Role"] != "student")
    if wrong_roles:
        raise HTTPException(409, "Faculty usernames cannot be enrolled as students: " + ", ".join(wrong_roles))

    created = 0
    for row in rows:
        username = auth.normalize(row["username"])
        if username not in existing:
            auth.create_user(username, row["name"], "student", row["password"])
            created += 1

    with db() as connection:
        student_rows = connection.execute(
            f'SELECT UserID,UserName FROM "USER" WHERE UserName IN ({placeholders})', usernames
        ).fetchall()
        for student in student_rows:
            connection.execute(
                "INSERT OR IGNORE INTO USER_COURSE(UserID,CourseID) VALUES(?,?)",
                (student["UserID"], course_id),
            )
    return {"listed": len(rows), "created": created, "preserved": len(rows) - created, "enrolled": len(rows)}


# ================= COURSE DOCUMENTS =================
@app.get("/api/courses/{course_id}/materials")
def list_materials(course_id: str, user: dict = Depends(require_faculty)):
    get_course(course_id, user)
    with db() as c:
        rows = c.execute("""SELECT m.id AS material_id, m.filename, m.relative_path, m.size, m.characters, m.uploaded_at,
                                   (SELECT COUNT(*) FROM chunks ch WHERE ch.material_id = m.id) AS chunks
                            FROM materials m WHERE m.course_id=? ORDER BY m.uploaded_at""", (course_id,)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/courses/{course_id}/materials")
async def upload_material(
    course_id: str,
    file: UploadFile = File(...),
    relative_path: str = Form(""),
    user: dict = Depends(require_faculty),
):
    get_course(course_id, user)
    upload_path = clean_relative_path(relative_path, file.filename or "upload")
    ext = upload_path.suffix.lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(400, f"Unsupported file type {ext}. Use {', '.join(sorted(ALLOWED_EXT))}.")
    data = await file.read()
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(400, f"File is over {MAX_UPLOAD_MB} MB.")
    try:
        text = extract_text(file.filename, data)
    except Exception as e:
        raise HTTPException(400, f"Couldn't read {file.filename}: {e}")
    chunks = chunk_text(text)
    if not chunks:
        raise HTTPException(400, "No readable text found. If it's a scanned PDF, run OCR on it first.")
    mid = "mat_" + uuid.uuid4().hex[:10]
    uploaded = now()
    storage_path = (course_materials_dir(course_id) / upload_path).resolve()
    materials_root = course_materials_dir(course_id).resolve()
    if materials_root not in storage_path.parents:
        raise HTTPException(400, "Invalid upload path.")
    storage_path.parent.mkdir(parents=True, exist_ok=True)
    storage_path.write_bytes(data)
    mark_course_index_dirty(course_id)
    with db() as c:
        previous = c.execute(
            "SELECT id, storage_path FROM materials WHERE course_id=? AND relative_path=?",
            (course_id, upload_path.as_posix()),
        ).fetchone()
        if previous:
            c.execute("DELETE FROM chunks WHERE material_id=?", (previous["id"],))
            c.execute("DELETE FROM materials WHERE id=?", (previous["id"],))
        c.execute("""INSERT INTO materials
                     (id, filename, uploaded_at, characters, course_id, size, relative_path, storage_path)
                     VALUES (?,?,?,?,?,?,?,?)""",
                  (mid, upload_path.name, uploaded, len(text), course_id, len(data),
                   upload_path.as_posix(), str(storage_path)))
        c.execute('UPDATE COURSE_DOC SET FileType=? WHERE DocumentID=?',(upload_path.suffix.lower(),mid))
        c.executemany("INSERT INTO chunks (material_id, idx, text) VALUES (?,?,?)",
                      [(mid, i, ch) for i, ch in enumerate(chunks)])
    return {"material_id": mid, "filename": upload_path.name, "relative_path": upload_path.as_posix(),
            "size": len(data), "chunks": len(chunks), "characters": len(text), "uploaded_at": uploaded}


@app.delete("/api/courses/{course_id}/materials/{material_id}")
def delete_material(course_id: str, material_id: str, user: dict = Depends(require_faculty)):
    get_course(course_id, user)
    with db() as c:
        row = c.execute(
            "SELECT storage_path FROM materials WHERE id=? AND course_id=?",
            (material_id, course_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Document not found.")
        c.execute("DELETE FROM materials WHERE id=? AND course_id=?", (material_id, course_id))
        c.execute("DELETE FROM chunks WHERE material_id=?", (material_id,))
        remaining = c.execute(
            "SELECT COUNT(*) FROM materials WHERE course_id=?", (course_id,)
        ).fetchone()[0]
    if row["storage_path"]:
        Path(row["storage_path"]).unlink(missing_ok=True)
    mark_course_index_dirty(course_id)
    if not remaining:
        shutil.rmtree(COURSE_INDEX_DIR / course_id, ignore_errors=True)
    return {"ok": True}


@app.get("/api/courses/{course_id}/index")
def course_index_status(course_id: str, user: dict = Depends(require_faculty)):
    get_course(course_id, user)
    manifest_path = course_index_dir(course_id).parent / "manifest.json"
    if not manifest_path.is_file():
        return {"ready": False, "course_id": course_id, "document_count": 0, "chunk_count": 0,
                "indexed_at": None, "embedding_model": EMBED_MODEL}
    status = json.loads(manifest_path.read_text(encoding="utf-8"))
    status["ready"] = (
        status.get("course_id") == course_id
        and status.get("embedding_model") == EMBED_MODEL
    )
    return status


@app.post("/api/courses/{course_id}/index")
async def rebuild_course_index(course_id: str, user: dict = Depends(require_faculty)):
    course = get_course(course_id, user)
    material_dir = course_materials_dir(course_id)
    with ANALYTICS.run("course_index") as run:
        run.add_metric("course_id", course_id)
        run.add_metric("course_code", course["code"])
        with run.stage("course_extraction_and_embedding"):
            def rebuild():
                # Construction waits for the cross-process Qdrant lock. Keep
                # the entire lifecycle off the event loop so an earlier
                # request can finish and release that lock.
                index = CourseIndex(course_index_dir(course_id), EMBED_MODEL)
                try:
                    return index.rebuild(material_dir, course_id)
                finally:
                    index.close()

            try:
                status = await run_in_threadpool(rebuild)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            except Exception as exc:
                logging.getLogger(__name__).exception("Course index rebuild failed for %s", course_id)
                detail = str(exc) if isinstance(exc, RuntimeError) else f"{type(exc).__name__}: could not build course index. Check Ollama and uploaded materials, then retry."
                raise HTTPException(503, detail) from exc
        run.add_metric("document_count", status["document_count"])
        run.add_metric("chunk_count", status["chunk_count"])
    return {**status, "ready": True}


# ================= EXAMS (faculty) =================
class AssignStudentsRequest(BaseModel):
    usernames: list[str] = Field(min_length=1, max_length=500)


@app.get("/api/exams/{exam_id}/assignments")
def exam_assignments(exam_id: str, user: dict = Depends(require_faculty)):
    try:
        with db() as c:
            return {"students": assigned_students(c, exam_id, user["id"])}
    except PermissionError:
        raise HTTPException(404, "Exam not found.") from None


@app.post("/api/exams/{exam_id}/assignments")
def add_exam_assignments(exam_id: str, body: AssignStudentsRequest, user: dict = Depends(require_faculty)):
    try:
        with db() as c:
            return {"students": assign_students(c, exam_id, user["id"], body.usernames)}
    except PermissionError:
        raise HTTPException(404, "Exam not found.") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.delete("/api/exams/{exam_id}/assignments/{student_id}")
def delete_exam_assignment(exam_id: str, student_id: int, user: dict = Depends(require_faculty)):
    try:
        with db() as c:
            return {"students": remove_assignment(c, exam_id, user["id"], student_id)}
    except PermissionError:
        raise HTTPException(404, "Exam not found.") from None


@app.get("/api/courses/{course_id}/exams")
def list_course_exams(course_id: str, user: dict = Depends(require_faculty)):
    get_course(course_id, user)
    with db() as c:
        initialize_assignments(c)
        rows = c.execute("""SELECT id AS exam_id, title, status, created_at, published_at, settings, questions,
                            (SELECT COUNT(*) FROM EXAM_ASSIGNMENT a WHERE a.ExamID=exams.id) AS assigned_students
                            FROM exams WHERE course_id=? ORDER BY created_at DESC""", (course_id,)).fetchall()
    out = []
    for r in rows:
        settings = json.loads(r["settings"] or "{}")
        out.append({"exam_id": r["exam_id"], "title": r["title"] or "Untitled exam", "status": r["status"],
                    "created_at": r["created_at"], "published_at": r["published_at"],
                    "question_count": len(json.loads(r["questions"] or "[]")),
                    "seconds_per_question": settings.get("seconds_per_question", 180),
                    "assigned_students": r["assigned_students"]})
    return out


@app.post("/api/exams/{exam_id}/assignments/xlsx")
async def upload_exam_assignments(
    exam_id: str,
    file: UploadFile = File(...),
    user: dict = Depends(require_faculty),
):
    """Add existing student accounts to an exam without removing prior assignments."""
    if Path(file.filename or "").suffix.lower() != ".xlsx":
        raise HTTPException(400, "Exam assignment roster must be an Excel .xlsx file.")
    try:
        usernames = parse_assignment_workbook(await file.read())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    try:
        with db() as connection:
            before = len(assigned_students(connection, exam_id, user["id"]))
            students = assign_students(connection, exam_id, user["id"], usernames)
    except PermissionError:
        raise HTTPException(404, "Exam not found.") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {
        "listed": len(usernames),
        "added": len(students) - before,
        "assigned_students": len(students),
        "students": students,
    }


@app.get("/api/exams/{exam_id}/edit")
def open_exam_for_editing(exam_id: str, user: dict = Depends(require_faculty)):
    row = get_exam_row(exam_id, user)
    with db() as c:
        metrics = latest_metrics(c, exam_id)
    return {"exam_id": row["id"], "course_id": row["course_id"], "status": row["status"],
            "attainment_metrics": metrics,
            "settings": json.loads(row["settings"] or "{}"), "questions": json.loads(row["questions"] or "[]")}


@app.delete("/api/exams/{exam_id}")
def delete_exam(exam_id: str, user: dict = Depends(require_faculty)):
    get_exam_row(exam_id, user)
    with db() as c:
        c.execute("DELETE FROM exams WHERE id=?", (exam_id,))
    return {"ok": True}


@app.post("/api/exams/{exam_id}/rubric/preview")
async def preview_rubric(exam_id: str, question_count: int = Form(..., ge=1, le=20), file: UploadFile = File(...), user: dict = Depends(require_faculty)):
    get_exam_row(exam_id, user)
    if Path(file.filename or "").suffix.lower() != ".csv":
        raise HTTPException(415, "Upload a CSV rubric.")
    data = await file.read(1024*1024+1)
    if len(data)>1024*1024:
        raise HTTPException(413, "CSV rubric exceeds 1 MB.")
    try:
        return {"criteria_by_question": parse_rubric_csv(data, question_count)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/templates/question-rubric.xlsx", dependencies=[Depends(require_faculty)])
def question_rubric_template():
    return FileResponse(BASE_DIR / "question-rubric.xlsx", filename="question-rubric.xlsx")


@app.get("/api/templates/question-rubric.docx", dependencies=[Depends(require_faculty)])
def question_rubric_word_template():
    return FileResponse(BASE_DIR / "question-rubric.docx", filename="question-rubric.docx")


@app.post("/api/exams/{exam_id}/question-rubrics/preview")
async def preview_question_rubrics(exam_id: str, prompts: str = Form(...),
                                   file: UploadFile = File(...), user: dict = Depends(require_faculty)):
    get_exam_row(exam_id, user)
    if Path(file.filename or "").suffix.lower() not in {".docx", ".xlsx"}:
        raise HTTPException(415, "Upload a Word or Excel question rubric.")
    data = await file.read(MAX_UPLOAD_MB * 1024 * 1024 + 1)
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"Question rubric files must be under {MAX_UPLOAD_MB} MB.")
    try:
        draft_prompts = TypeAdapter(dict[str, str]).validate_json(prompts)
    except ValidationError as exc:
        raise HTTPException(400, "The draft question list could not be read. Reopen the exam and try again.") from exc
    try:
        rows = await run_in_threadpool(parse_question_file, data, file.filename or "")
        return {"rubrics": match_question_rubrics(rows, draft_prompts)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/exams/{exam_id}/attainment-metrics")
async def upload_attainment_metrics(exam_id: str, file: UploadFile = File(...), user: dict = Depends(require_faculty)):
    get_exam_row(exam_id, user)
    if Path(file.filename or "").suffix.lower() != ".csv":
        raise HTTPException(415, "Choose a CSV file.")
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "The rubric CSV must be 64 KB or smaller.")
    try:
        rows = parse_metrics(data)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    with db() as c:
        return {"attainment_metrics": append_metrics(c, exam_id, rows)}


@app.post("/api/exams/generate")
async def generate(s: GenerateRequest, user: dict = Depends(require_faculty)):
    course = get_course(s.course_id, user)
    s.course = course["code"]
    s.material_ids = resolve_materials(course, s.material_ids)
    styles = s.styles or ["conceptual"]
    groups = pick_chunks(s.material_ids, s.focus_topics, s.num_questions)
    questions = []
    with ANALYTICS.run("question_generation") as run:
        run.add_metric("course_id", course["id"])
        run.add_metric("requested_questions", s.num_questions)
        run.add_metric("source_documents", len(s.material_ids))
        # Bound parallel requests so a local Ollama model can overlap work
        # without creating one context per requested question at once.
        semaphore = asyncio.Semaphore(QUESTION_GENERATION_CONCURRENCY)

        async def generate_bounded(index, material):
            async with semaphore:
                with run.stage("question_generation"):
                    return await generate_one(
                        material, s, styles[index % len(styles)], []
                    )

        questions = await asyncio.gather(
            *(generate_bounded(i, material) for i, material in enumerate(groups))
        )

        # Parallel calls cannot see each other's questions. Retry only a
        # duplicate, preserving the previous sequential anti-duplication rule.
        seen = []
        for index, question in enumerate(questions):
            normalized = " ".join(question["question"].casefold().split())
            if normalized in seen:
                with run.stage("question_generation_retry"):
                    question = await generate_one(
                        groups[index], s, styles[index % len(styles)],
                        [item["question"] for item in questions[:index]] +
                        [item["question"] for item in questions[index + 1:]],
                    )
                questions[index] = question
                normalized = " ".join(question["question"].casefold().split())
            seen.append(normalized)
        run.add_metric("generated_questions", len(questions))
    exam_id = "exam_" + uuid.uuid4().hex[:10]
    with db() as c:
        c.execute("INSERT INTO exams (id, course, title, settings, questions, status, created_at, published_at, course_id) "
                  "VALUES (?,?,?,?,?,?,?,?,?)",
                  (exam_id, course["code"], s.title, s.model_dump_json(), json.dumps(questions),
                   "draft", now(), None, course["id"]))
    return {"exam_id": exam_id, "questions": questions}


@app.post("/api/exams/import")
@app.post("/api/exams/import-docx", include_in_schema=False)
async def import_questions(
    course_id: str = Form(...),
    title: str = Form(""),
    seconds_per_question: int = Form(180),
    max_follow_ups: int | None = Form(None, ge=0, le=20),
    file: UploadFile = File(...),
    user: dict = Depends(require_faculty),
):
    """Create an editable draft from a faculty-authored question list."""
    course = get_course(course_id, user)
    if not 30 <= seconds_per_question <= 1800:
        raise HTTPException(400, "Time per question must be between 30 and 1800 seconds.")
    filename = Path(file.filename or "questions").name
    if Path(filename).suffix.lower() not in {".docx", ".xlsx", ".csv"}:
        raise HTTPException(400, "Premade questions must be uploaded as DOCX, XLSX, or CSV.")
    data = await file.read(MAX_UPLOAD_MB * 1024 * 1024 + 1)
    if not data:
        raise HTTPException(400, "The question document is empty.")
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"Question documents must be under {MAX_UPLOAD_MB} MB.")
    try:
        questions = await run_in_threadpool(parse_question_file, data, filename)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    with db() as c:
        material_ids = [
            row["id"]
            for row in c.execute(
                "SELECT id FROM materials WHERE course_id=? ORDER BY uploaded_at",
                (course_id,),
            )
        ]
    exam_title = title.strip() or Path(filename).stem
    settings = GenerateRequest(
        course_id=course_id,
        course=course["code"],
        title=exam_title[:200],
        seconds_per_question=seconds_per_question,
        max_follow_ups=max_follow_ups,
        material_ids=material_ids,
        num_questions=len(questions),
        include_follow_ups=any("follow_up" in question for question in questions),
    )
    exam_id = "exam_" + uuid.uuid4().hex[:10]
    with db() as c:
        c.execute(
            "INSERT INTO exams (id, course, title, settings, questions, status, created_at, published_at, course_id) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                exam_id,
                course["code"],
                settings.title,
                settings.model_dump_json(),
                json.dumps(questions),
                "draft",
                now(),
                None,
                course_id,
            ),
        )
    return {
        "exam_id": exam_id,
        "title": settings.title,
        "questions": questions,
        "question_count": len(questions),
    }


@app.post("/api/exams/{exam_id}/regenerate")
async def regenerate(exam_id: str, s: RegenerateRequest, user: dict = Depends(require_faculty)):
    row = get_exam_row(exam_id, user)
    course = get_course(row["course_id"], user)
    s.course = course["code"]
    s.material_ids = resolve_materials(course, s.material_ids)
    existing = json.loads(row["questions"])
    material = random.choice(pick_chunks(s.material_ids, s.focus_topics, max(3, s.num_questions)))
    style = random.choice(s.styles or ["conceptual"])
    with ANALYTICS.run("question_regeneration", question_id=s.question_id) as run:
        run.add_metric("course_id", course["id"])
        with run.stage("question_generation"):
            q = await generate_one(material, s, style, [x["question"] for x in existing])
    existing = [q if x["id"] == s.question_id else x for x in existing]
    with db() as c:
        c.execute("UPDATE exams SET questions=? WHERE id=?", (json.dumps(existing), exam_id))
    return q


@app.put("/api/exams/{exam_id}")
def save_draft(exam_id: str, s: PublishRequest, user: dict = Depends(require_faculty)):
    """Save edits without publishing. Students keep seeing the last published version."""
    get_exam_row(exam_id, user)
    questions_json = json.dumps(s.questions)
    with db() as c:
        update_existing_questions(c, exam_id, questions_json)
        c.execute("UPDATE exams SET title=?, settings=?, questions=? WHERE id=?",
                  (s.title, GenerateRequest(**s.model_dump(exclude={"questions"})).model_dump_json(),
                   questions_json, exam_id))
    return {"ok": True}


def professor_profile(user_id: int) -> dict | None:
    with db() as c:
        row = c.execute("SELECT version, updated_at FROM professor_media WHERE user_id=?", (user_id,)).fetchone()
    return dict(row) if row else None


@app.get("/api/profile/media")
def get_profile_media(user: dict = Depends(require_faculty)):
    profile = professor_profile(user["id"])
    return {"configured": bool(profile), **(profile or {})}


@app.post("/api/profile/media")
async def upload_profile_media(
    photo: UploadFile = File(...), voice: UploadFile = File(...),
    user: dict = Depends(require_faculty),
):
    if Path(photo.filename or "").suffix.lower() != ".png" or Path(voice.filename or "").suffix.lower() != ".wav":
        raise HTTPException(415, "Upload a PNG photo and a WAV voice recording")
    photo_bytes = await photo.read(10 * 1024 * 1024 + 1)
    voice_bytes = await voice.read(6 * 1024 * 1024 + 1)
    if len(photo_bytes) > 10 * 1024 * 1024 or len(voice_bytes) > 6 * 1024 * 1024:
        raise HTTPException(413, "Photo limit is 10 MB; voice limit is 6 MB")
    try:
        version = await run_in_threadpool(save_profile, user["id"], photo_bytes, voice_bytes)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    with db() as c:
        save_avatar(c, user["id"], version, now())
    return {"ok": True, "version": version}


@app.get("/api/profile/media/{kind}")
def preview_profile_media(kind: str, user: dict = Depends(require_faculty)):
    if kind not in {"photo", "voice"}:
        raise HTTPException(404, "Media not found")
    profile = professor_profile(user["id"])
    if not profile:
        raise HTTPException(404, "Upload your professor avatar first")
    paths = profile_paths(user["id"], profile["version"])
    path = paths[0 if kind == "photo" else 1]
    if not path.is_file():
        raise HTTPException(404, "Professor media file is missing; upload it again")
    return FileResponse(path, media_type="image/png" if kind == "photo" else "audio/wav",
                        headers={"Cache-Control": "private, no-store"})


# The two portal services share the content-addressed media directory.
PUBLISH_MEDIA = MediaGenerator(Settings())
PUBLISH_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="prepare-exam")
PUBLISH_LOCK = Lock()
PUBLISH_JOBS = {}


@app.get("/api/exams/{exam_id}/publication/{job_id}")
def publication_progress(exam_id: str, job_id: str, user: dict = Depends(require_faculty)):
    get_exam_row(exam_id, user)
    with PUBLISH_LOCK:
        job = PUBLISH_JOBS.get(exam_id)
    if not job or job[0] != job_id:
        raise HTTPException(404, "Preparation status expired. Reopen the exam to check its publication.")
    future = job[1]
    if future.done():
        return future.result()
    with PUBLISH_LOCK:
        return {"status": "preparing", **job[2]}


@app.post("/api/exams/{exam_id}/publish")
def publish(exam_id: str, s: PublishRequest, user: dict = Depends(require_faculty), background: bool = False):
    get_exam_row(exam_id, user)
    with PUBLISH_LOCK:
        previous = PUBLISH_JOBS.get(exam_id)
        if previous and not previous[1].done():
            raise HTTPException(409, "This exam is already being prepared.")
        job_id = uuid.uuid4().hex
        progress = {"completed": 0, "total": len(s.questions), "stage": "Queued for preparation."}
        future = PUBLISH_WORKER.submit(prepare_publication, exam_id, s, user, progress)
        PUBLISH_JOBS[exam_id] = (job_id, future, progress)
    if background:
        return JSONResponse({"status": "preparing", "job_id": job_id, "completed": 0, "total": len(s.questions), "stage": "Queued for preparation."}, status_code=202)
    return future.result()


def prepare_publication(exam_id: str, s: PublishRequest, user: dict, progress: dict | None = None):
    def update_progress(completed: int, stage: str):
        if progress is not None:
            with PUBLISH_LOCK:
                progress.update(completed=completed, stage=stage)
        print(f"Exam {exam_id}: {completed}/{len(s.questions)} prepared — {stage}", flush=True)

    update_progress(0, "Checking course index and examiner assets.")
    row = get_exam_row(exam_id, user)
    course = get_course(row["course_id"], user)
    if not s.questions:
        raise HTTPException(400, "No questions to publish.")
    manifest_path = course_index_dir(course["id"]).parent / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(409, "Index this course's uploaded materials before publishing the exam.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("course_id") != course["id"] or manifest.get("embedding_model") != EMBED_MODEL:
        raise HTTPException(409, "The course index is out of date. Rebuild it before publishing.")
    published = now()
    profile = professor_profile(user["id"])
    if profile and not all(p.is_file() for p in profile_paths(user["id"], profile["version"])):
        raise HTTPException(409, "Your professor media files are missing. Upload them again before publishing.")
    exam = {
        "exam_id": exam_id,
        "course_id": course["id"],
        "course": course["code"],
        "course_name": course["name"],
        "term": course["term"],
        "title": s.title,
        "seconds_per_question": s.seconds_per_question,
        "max_follow_ups": s.max_follow_ups,
        "published_at": published,
        "professor_id": user["id"],
        "prepared_media_mode": PUBLISH_MEDIA.settings.media_mode,
        "examiner": {"professor_id": user["id"], "media_version": profile["version"]} if profile else None,
        "questions": [
            {"id": q.get("id"), "question": q.get("question", ""), "key_points": q.get("key_points", []),
             "follow_up": q.get("follow_up"), "source_file": q.get("source_file"),
             **({"attainment_rubric": q["attainment_rubric"]} if "attainment_rubric" in q else {}),
             **({"rubric": q["rubric"]} if "rubric" in q else {})}
            for q in s.questions
        ],
    }
    with db() as c:
        exam["attainment_metrics"] = latest_metrics(c, exam_id)
        try:
            previous_publication = read_publication(c, exam_id)
        except KeyError:
            previous_publication = {}
    previous_questions = {str(q.get("id")): q for q in previous_publication.get("questions", []) if q.get("id")}
    reworder = Evaluator(Settings().evaluation_model)
    batch_media = os.environ.get("PUBLISH_BATCH_MEDIA", "1") == "1"
    with ANALYTICS.run("exam_media_preparation") as run:
        run.add_metric("exam_id", exam_id)
        run.add_metric("fixed_questions", len(exam["questions"]))
        for number, question in enumerate(exam["questions"], start=1):
            prompt = str(question["question"] or "").strip()
            if not prompt:
                raise HTTPException(400, f"Question {number} is empty.")
            try:
                with run.stage("prepare_question_media"):
                    previous = previous_questions.get(str(question.get("id")), {})
                    previous_prompt = str(previous.get("question") or "").strip()
                    previous_spoken = str(previous.get("spoken_prompt") or "").strip()
                    if previous_prompt == prompt and previous_spoken:
                        update_progress(0 if batch_media else number - 1, f"Reusing approved question wording {number}.")
                        spoken = previous_spoken
                    else:
                        update_progress(0 if batch_media else number - 1, f"Rewording question {number}.")
                        spoken = reworder.reword_question(prompt, [])
                    question["spoken_prompt"] = spoken
                    update_progress(0 if batch_media else number - 1, f"Question {number} wording ready; media batch pending." if batch_media else (f"Preparing audio and video for question {number}." if PUBLISH_MEDIA.settings.media_mode == "avatar" else f"Preparing question {number} in {PUBLISH_MEDIA.settings.media_mode} mode."))
                    if not batch_media:
                        media_url = PUBLISH_MEDIA.generate(spoken, exam["examiner"])
                        if PUBLISH_MEDIA.settings.media_mode != "none" and not media_url:
                            raise RuntimeError("Expected prepared media but none was produced.")
                        question["prepared_media_url"] = media_url
                        update_progress(number, f"Question {number} prepared.")
            except (OSError, ValueError, RuntimeError) as exc:
                raise HTTPException(503, f"Could not prepare question {number}: {exc}") from exc
        if batch_media:
            try:
                urls = PUBLISH_MEDIA.generate_many([q["spoken_prompt"] for q in exam["questions"]], exam["examiner"],
                                                   progress=lambda stage: update_progress(0, stage))
                for question, url in zip(exam["questions"], urls, strict=True):
                    question["prepared_media_url"] = url
            except (OSError, ValueError, RuntimeError) as exc:
                raise HTTPException(503, f"Could not prepare batch media: {exc}") from exc
    update_progress(len(s.questions), "Saving published exam.")
    published = now()
    exam["published_at"] = published
    path = EXAMS_DIR / f"{exam_id}.json"
    settings = GenerateRequest(**s.model_dump(exclude={"questions"}))
    settings.course = course["code"]
    with db() as c:
        if not c.execute("SELECT 1 FROM exams WHERE id=?", (exam_id,)).fetchone():
            raise HTTPException(404, "Exam was removed during preparation.")
        questions_json = json.dumps(s.questions)
        update_existing_questions(c, exam_id, questions_json)
        c.execute("UPDATE exams SET title=?, settings=?, questions=?, status='published', published_at=?, professor_id=?, media_version=? WHERE id=?",
                  (s.title, settings.model_dump_json(), questions_json, published,
                   user["id"], profile["version"] if profile else None, exam_id))
        save_publication(c, exam)
    # JSON remains a compatible export; the database is authoritative.
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(exam, indent=2))
    temporary.replace(path)
    display_path = path.relative_to(BASE_DIR) if path.is_relative_to(BASE_DIR) else path
    update_progress(len(s.questions), "Publication complete.")
    return {"ok": True, "status": "published", "exam_id": exam_id, "path": str(display_path)}


# ================= EXAMS (student side reads) =================
# Faculty see their own exams. Students see assigned published exams only:
# key_points is the answer key and must never reach a student's browser.
# Other pipeline stages can also read faculty-portal/exams/<id>.json from disk.
STUDENT_FIELDS = ("id", "question", "follow_up")


@app.get("/api/exams")
def list_exams(user: dict = Depends(require_user)):
    with db() as c:
        initialize_assignments(c)
        rows = c.execute("""SELECT e.id, e.title, e.published_at, co.code AS course, co.name AS course_name, co.term
                            FROM exams e JOIN courses co ON co.id = e.course_id
                            WHERE e.status='published' AND ((?='faculty' AND co.owner_id=?) OR
                                (?='student' AND EXISTS (SELECT 1 FROM EXAM_ASSIGNMENT a WHERE a.ExamID=e.id AND a.StudentID=?)))
                            ORDER BY e.published_at DESC""", (user["role"], user["id"], user["role"], user["id"])).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/exams/{exam_id}")
def get_exam(exam_id: str, user: dict = Depends(require_user)):
    check_exam_id(exam_id)
    if user["role"] == "faculty":
        get_exam_row(exam_id, user)
    try:
        with db() as c:
            if user["role"] == "student" and not can_start_exam(c, exam_id, user["id"]):
                raise HTTPException(404, "Exam not found or not assigned to you.")
            exam = read_publication(c, exam_id)
    except KeyError:
        raise HTTPException(404, "Exam not found or not published.")
    if user["role"] != "faculty":
        exam.pop("attainment_metrics", None)
        exam["questions"] = [{k: q.get(k) for k in STUDENT_FIELDS} for q in exam["questions"]]
    return exam


if __name__ == "__main__":
    import uvicorn
    print(f"Faculty Exam Builder → http://{HOST}:{PORT}/login   (Ollama: {OLLAMA_URL}, model: {OLLAMA_MODEL})")
    if auth.count_faculty() == 0:
        print("\n  !! No faculty accounts yet. Create one before signing in:")
        print("       python manage_users.py add <username> --role faculty --name \"Dr. Smith\"\n")
    uvicorn.run(app, host=HOST, port=PORT)
