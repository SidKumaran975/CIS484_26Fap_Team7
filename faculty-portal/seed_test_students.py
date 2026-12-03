#!/usr/bin/env python3
"""Administrator-only setup for the access-control proof of concept."""

import argparse
from pathlib import Path

from openpyxl import load_workbook

import auth

DEFAULT_ROSTER = Path(__file__).resolve().parent / "test-rosters" / "access-control-test-roster.xlsx"


def load_credentials(path: Path) -> list[dict[str, str]]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if "Credentials" not in workbook.sheetnames:
            raise ValueError("Workbook needs a Credentials sheet.")
        sheet = workbook["Credentials"]
        header_row = None
        columns = {}
        for row_number, values in enumerate(sheet.iter_rows(min_row=1, max_row=25, values_only=True), 1):
            normalized = [str(value or "").strip().lower() for value in values]
            if all(name in normalized for name in ("name", "username", "password")):
                header_row = row_number
                columns = {name: normalized.index(name) for name in ("name", "username", "password")}
                break
        if header_row is None:
            raise ValueError("Credentials sheet needs name, username, and password headers.")
        rows = []
        for values in sheet.iter_rows(min_row=header_row + 1, values_only=True):
            row = {
                name: str((values[index] if index < len(values) else None) or "").strip()
                for name, index in columns.items()
            }
            if not any(row.values()):
                if rows:
                    break
                continue
            if not all(row.values()):
                raise ValueError("Every credential row needs a name, username, and password.")
            rows.append(row)
        if not rows:
            raise ValueError("Credentials sheet has no student rows.")
        return rows
    finally:
        workbook.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed local test student accounts from the sample workbook.")
    parser.add_argument("workbook", nargs="?", type=Path, default=DEFAULT_ROSTER)
    parser.add_argument(
        "--reset-existing",
        action="store_true",
        help="reset existing sample student passwords to the workbook values",
    )
    args = parser.parse_args()

    credentials = load_credentials(args.workbook)
    existing = {user["username"]: user for user in auth.list_users()}
    created = reset = preserved = 0
    for row in credentials:
        username = auth.normalize(row["username"])
        account = existing.get(username)
        if account and account["role"] != "student":
            raise SystemExit(f"Refusing to change non-student account: {username}")
        if not account:
            auth.create_user(username, row["name"], "student", row["password"])
            created += 1
        elif args.reset_existing:
            auth.set_password(username, row["password"])
            reset += 1
        else:
            preserved += 1

    print(f"Sample students ready: {created} created, {reset} reset, {preserved} preserved.")
    if preserved:
        print("Existing passwords were preserved. Use --reset-existing to match the workbook credentials.")


if __name__ == "__main__":
    main()
