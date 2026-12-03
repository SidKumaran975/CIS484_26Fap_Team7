import csv
import io

from pydantic import BaseModel, Field

from .schemas import RubricCriterion


class ExamCriterion(BaseModel, str_strip_whitespace=True):
    criterion: str = Field(min_length=1, max_length=2000)
    met: str = Field(default="", max_length=2000)
    partial: str = Field(default="", max_length=2000)
    accepted_variations: str = Field(default="", max_length=2000)


def parse_rubric_csv(data: bytes, question_count: int) -> dict[int, list[dict]]:
    try:
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        headers = [name.strip().casefold() for name in reader.fieldnames or []]
        required = {"question number", "criterion"}
        allowed = required | {"met", "partial", "accepted variations"}
        if not required <= set(headers) <= allowed or len(headers) != len(set(headers)):
            raise ValueError("Use Question Number and Criterion columns, with optional Met, Partial, and Accepted Variations.")
        reader.fieldnames = headers
        mapped: dict[int, list[dict]] = {}
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"CSV line {reader.line_num} has the wrong number of columns.")
            if not any(value.strip() for value in row.values()):
                continue
            number = row["question number"].strip()
            if not number.isascii() or not number.isdecimal() or len(number) > 6 or not 1 <= int(number) <= question_count:
                raise ValueError(f"CSV line {reader.line_num} must reference a question from 1 to {question_count}.")
            try:
                criterion = ExamCriterion.model_validate({
                    key.replace(" ", "_"): value for key, value in row.items() if key != "question number"
                })
            except ValueError as exc:
                raise ValueError(f"CSV line {reader.line_num} needs a criterion and fields of at most 2,000 characters.") from exc
            mapped.setdefault(int(number), []).append(criterion.model_dump())
        if not mapped:
            raise ValueError("The CSV does not contain any rubric criteria.")
        return mapped
    except (UnicodeError, csv.Error) as exc:
        raise ValueError("Upload a valid UTF-8 CSV rubric.") from exc


def exam_question_criteria(raw: dict, question_id: str) -> list[RubricCriterion]:
    criteria = [ExamCriterion.model_validate(entry) for entry in raw.get("rubric") or []]
    if not criteria:
        points = [str(point).strip() for point in raw.get("key_points") or [] if str(point).strip()]
        return [
            RubricCriterion(id=f"{question_id}_R{index}", description=point)
            for index, point in enumerate(
                points or ["The response directly and accurately addresses the question."], start=1
            )
        ]
    return [
        RubricCriterion(
            id=f"{question_id}_R{index}",
            description=item.criterion,
            met=item.met,
            partial=item.partial,
            accepted_variations=item.accepted_variations,
        )
        for index, item in enumerate(criteria, start=1)
    ]
