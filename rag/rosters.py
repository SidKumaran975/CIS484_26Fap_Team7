"""Strict Excel roster parsing for course and exam access."""

from __future__ import annotations

import io
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

MAX_ROSTER_BYTES = 1_000_000


def normalize_assignment_usernames(rows: list[tuple[int, object]]) -> list[str]:
    if len(rows) > 500:
        raise ValueError("Exam assignment roster can contain at most 500 students.")
    usernames: list[str] = []
    seen: set[str] = set()
    for number, value in rows:
        username = str(value or "").strip().lower()
        if not username:
            raise ValueError(f"Row {number} needs a username.")
        if username in seen:
            raise ValueError(f"Duplicate username on row {number}: {username}")
        seen.add(username)
        usernames.append(username)
    return usernames


def parse_assignment_workbook(data: bytes) -> list[str]:
    """Read a username-only assignment list from the first sheet of an XLSX file."""
    if len(data) > MAX_ROSTER_BYTES:
        raise ValueError("Exam assignment workbook must be 1 MB or smaller.")
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except (BadZipFile, InvalidFileException, OSError, ValueError) as exc:
        raise ValueError("Exam assignment roster must be a valid .xlsx workbook.") from exc

    try:
        sheet = workbook.worksheets[0]
        header_row = None
        username_column = None
        for row_number, values in enumerate(sheet.iter_rows(min_row=1, max_row=25, values_only=True), 1):
            normalized = [str(value or "").strip().lower() for value in values]
            if "username" in normalized:
                populated = [value for value in normalized if value]
                if populated != ["username"]:
                    raise ValueError("Excel header row must contain only: username")
                header_row = row_number
                username_column = normalized.index("username")
                break
        if header_row is None or username_column is None:
            raise ValueError("Excel roster must include a username header in the first 25 rows.")

        rows: list[tuple[int, object]] = []
        for row_number, values in enumerate(
            sheet.iter_rows(min_row=header_row + 1, values_only=True), header_row + 1
        ):
            value = values[username_column] if username_column < len(values) else None
            if value is None or not str(value).strip():
                continue
            other_values = [
                cell for index, cell in enumerate(values)
                if index != username_column and cell is not None and str(cell).strip()
            ]
            if other_values:
                raise ValueError(f"Row {row_number} must contain a username only.")
            rows.append((row_number, value))
        if not rows:
            raise ValueError("Exam assignment workbook has no student rows.")
        return normalize_assignment_usernames(rows)
    finally:
        workbook.close()
