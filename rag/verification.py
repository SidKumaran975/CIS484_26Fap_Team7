"""Manual identity review adapted from the student-verification branch.

Photos are private assessment records, never public static assets.
Use the existing session identity, database and faculty authorization.
"""
import base64
import binascii
import hashlib
import io
from datetime import datetime, timezone

from PIL import Image, UnidentifiedImageError

MAX_PHOTO_BYTES = 2 * 1024 * 1024
MAX_DATA_URL_LENGTH = 4 * ((MAX_PHOTO_BYTES + 2) // 3) + 23


def decode_photo(value: str) -> bytes:
    prefix = "data:image/jpeg;base64,"
    if not value.startswith(prefix) or len(value) > MAX_DATA_URL_LENGTH:
        raise ValueError("Capture a JPEG photo under 2 MB.")
    try:
        raw = base64.b64decode(value[len(prefix):], validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("The photo could not be decoded. Retake it.") from None
    if len(raw) > MAX_PHOTO_BYTES:
        raise ValueError("The photo is too large. Retake it.")
    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.format != "JPEG" or getattr(image, "n_frames", 1) != 1:
                raise ValueError("Capture a single JPEG photo.")
            w, h = image.size
            if not (320 <= w <= 4096 and 240 <= h <= 4096):
                raise ValueError("The photo must be at least 320 by 240 pixels and no larger than 4096 pixels per side.")
            image.load()
            output = io.BytesIO()
            image.convert("RGB").save(output, format="JPEG", quality=90)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ValueError("The photo could not be decoded. Retake it.") from None
    data = output.getvalue()
    if len(data) > MAX_PHOTO_BYTES:
        raise ValueError("The normalized photo is too large. Retake it.")
    return data


def validate_pair(id_image: str, face_image: str) -> tuple[bytes, bytes]:
    card, face = decode_photo(id_image), decode_photo(face_image)
    if card == face:
        raise ValueError("Use different photos for your ID card and your face.")
    return card, face


def initialize_verification(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS SESSION_VERIFICATION (
            SessionID TEXT PRIMARY KEY REFERENCES "SESSION"(SessionID) ON DELETE CASCADE,
            IDPhoto BLOB NOT NULL,
            FacePhoto BLOB NOT NULL,
            IDHash TEXT NOT NULL,
            FaceHash TEXT NOT NULL,
            CapturedAt TEXT NOT NULL,
            Status TEXT NOT NULL DEFAULT 'pending' CHECK(Status IN ('pending','approved','rejected')),
            ReviewedBy INTEGER REFERENCES "USER"(UserID),
            ReviewedAt TEXT,
            ReviewNote TEXT NOT NULL DEFAULT ''
        )
    """)


def save_verification(connection, session_id: str, student_id: int, card: bytes, face: bytes):
    initialize_verification(connection)
    row = connection.execute('SELECT UserID, SessionStatus FROM "SESSION" WHERE SessionID=?', (session_id,)).fetchone()
    if not row or row["UserID"] != student_id or row["SessionStatus"] != "active":
        raise PermissionError("This assessment session is not active for this student.")
    connection.execute(
        """INSERT INTO SESSION_VERIFICATION(SessionID, IDPhoto, FacePhoto, IDHash, FaceHash, CapturedAt)
           VALUES (?,?,?,?,?,?)""",
        (session_id, card, face, hashlib.sha256(card).hexdigest(), hashlib.sha256(face).hexdigest(),
         datetime.now(timezone.utc).isoformat()),
    )


def owned_session(connection, session_id: str, professor_id: int) -> bool:
    return connection.execute(
        """SELECT 1 FROM "SESSION" s JOIN EXAM e ON e.ExamID=s.ExamID
           JOIN COURSE co ON co.CourseID=e.CourseID
           WHERE s.SessionID=? AND co.UserID=? AND e.DeletedAt IS NULL""",
        (session_id, professor_id),
    ).fetchone() is not None


def verification_summary(connection, session_id: str):
    initialize_verification(connection)
    row = connection.execute(
        """SELECT v.Status AS status, v.CapturedAt AS captured_at, v.ReviewedAt AS reviewed_at,
                  v.ReviewNote AS note, u.DisplayName AS reviewed_by
           FROM SESSION_VERIFICATION v LEFT JOIN "USER" u ON u.UserID=v.ReviewedBy
           WHERE v.SessionID=?""", (session_id,)
    ).fetchone()
    return dict(row) if row else None


def review_verification(connection, session_id: str, professor_id: int, status: str, note: str):
    if status not in ("approved", "rejected"):
        raise ValueError("Choose approved or rejected.")
    initialize_verification(connection)
    if not owned_session(connection, session_id, professor_id):
        raise PermissionError("Verification record not found.")
    cursor = connection.execute(
        """UPDATE SESSION_VERIFICATION SET Status=?, ReviewedBy=?, ReviewedAt=?, ReviewNote=?
           WHERE SessionID=? AND Status='pending'""",
        (status, professor_id, datetime.now(timezone.utc).isoformat(), note, session_id),
    )
    if cursor.rowcount != 1:
        raise ValueError("No pending verification record for this session.")
    return verification_summary(connection, session_id)
