"""Strict CSV parsing for faculty-managed student accounts and exam access."""

from __future__ import annotations

import csv
import io

MAX_ROSTER_BYTES = 1_000_000
MAX_ROSTER_ROWS = 5000


def _read(data: bytes, expected_headers: list[str]) -> list[dict[str, str]]:
    if len(data) > MAX_ROSTER_BYTES:
        raise ValueError("Roster CSV must be 1 MB or smaller.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("Roster CSV must use UTF-8 encoding.") from exc
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        headers = [str(value or "").strip().lower() for value in (reader.fieldnames or [])]
        if headers != expected_headers:
            raise ValueError(f"CSV header must be exactly: {','.join(expected_headers)}")
        rows = [{key: (value or "").strip() for key, value in row.items()} for row in reader]
    except csv.Error as exc:
        raise ValueError(f"Invalid CSV: {exc}") from exc
    rows = [row for row in rows if any(row.values())]
    if not rows:
        raise ValueError("Roster CSV has no student rows.")
    if len(rows) > MAX_ROSTER_ROWS:
        raise ValueError(f"Roster CSV can contain at most {MAX_ROSTER_ROWS} students.")
    return rows


def parse_account_roster(data: bytes) -> list[dict[str, str]]:
    rows = _read(data, ["username", "name", "password"])
    seen: set[str] = set()
    for number, row in enumerate(rows, 2):
        row["username"] = row["username"].lower()
        if not all(row.values()):
            raise ValueError(f"Row {number} needs username, name, and password.")
        if row["username"] in seen:
            raise ValueError(f"Duplicate username on row {number}: {row['username']}")
        seen.add(row["username"])
    return rows


def parse_assignment_roster(data: bytes) -> list[str]:
    rows = _read(data, ["username"])
    if len(rows) > 500:
        raise ValueError("Exam assignment roster can contain at most 500 students.")
    usernames: list[str] = []
    seen: set[str] = set()
    for number, row in enumerate(rows, 2):
        username = row["username"].lower()
        if not username:
            raise ValueError(f"Row {number} needs a username.")
        if username in seen:
            raise ValueError(f"Duplicate username on row {number}: {username}")
        seen.add(username)
        usernames.append(username)
    return usernames
