"""Professor-defined exam rubrics. Each upload creates an immutable revision."""
import csv
import hashlib
import io
import json

CREATE_METRICS = """CREATE TABLE IF NOT EXISTS EXAM_ATTAINMENT_METRIC (
    ExamID TEXT NOT NULL REFERENCES EXAM(ExamID),
    Revision INTEGER NOT NULL CHECK (Revision > 0),
    Position INTEGER NOT NULL CHECK (Position > 0),
    Metric TEXT NOT NULL,
    Met TEXT NOT NULL,
    PartiallyMet TEXT NOT NULL,
    NotMet TEXT NOT NULL,
    PRIMARY KEY (ExamID, Revision, Position)
)"""
FIELDS = ("metric", "met", "partially_met", "not_met")
MAX_BYTES = 64 * 1024


def parse_metrics(data: bytes) -> list[tuple[str, ...]]:
    try:
        reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        header = [v.strip().lower() for v in next(reader, [])]
        if sorted(header) != sorted(FIELDS):
            raise ValueError("Use these CSV headers: metric, met, partially_met, not_met.")
        indices = [header.index(field) for field in FIELDS]
        rows, names = [], set()
        for cells in reader:
            if not any(v.strip() for v in cells):
                continue
            if len(cells) != len(header):
                raise ValueError(f"Check the number of fields on line {reader.line_num}.")
            row = tuple(cells[i].strip() for i in indices)
            if not all(row) or len(row[0]) > 120 or any(len(v) > 500 for v in row[1:]):
                raise ValueError(f"Line {reader.line_num} needs a metric (up to 120 characters) and three descriptions (up to 500 each).")
            if row[0].casefold() in names:
                raise ValueError(f"Duplicate metric on line {reader.line_num}.")
            names.add(row[0].casefold())
            rows.append(row)
    except (UnicodeError, csv.Error) as exc:
        raise ValueError("Upload a valid UTF-8 CSV. Enclose fields containing commas in double quotes.") from exc
    if not 1 <= len(rows) <= 10:
        raise ValueError("Upload between 1 and 10 metrics per exam.")
    return rows


def latest_metrics(connection, exam_id: str) -> list[dict]:
    rows = connection.execute("""
        SELECT Revision, Position, Metric, Met, PartiallyMet, NotMet
        FROM EXAM_ATTAINMENT_METRIC WHERE ExamID=? AND Revision=(
            SELECT MAX(Revision) FROM EXAM_ATTAINMENT_METRIC WHERE ExamID=?
        ) ORDER BY Position
    """, (exam_id, exam_id))
    return [dict(id=f"M{rev}_{pos}", **dict(zip(FIELDS, values)))
            for rev, pos, *values in rows]


def append_metrics(connection, exam_id, rows):
    connection.execute("BEGIN IMMEDIATE")
    revision = connection.execute(
        "SELECT COALESCE(MAX(Revision), 0) + 1 FROM EXAM_ATTAINMENT_METRIC WHERE ExamID=?", (exam_id,)
    ).fetchone()[0]
    connection.executemany(
        "INSERT INTO EXAM_ATTAINMENT_METRIC (ExamID,Revision,Position,Metric,Met,PartiallyMet,NotMet) VALUES (?,?,?,?,?,?,?)",
        [(exam_id, revision, i, *row) for i, row in enumerate(rows, start=1)]
    )
    return latest_metrics(connection, exam_id)


def question_rating_metric(question_id: str, ratings: dict) -> dict:
    # A changed rubric gets a distinct ID in saved evaluations.
    digest = hashlib.sha256(json.dumps(ratings, sort_keys=True).encode()).hexdigest()[:16]
    return {"criterion_id": f"{question_id}_A{digest}", "text": "Answer to the essential question",
            "rating_descriptions": ratings, "scope": "question"}
