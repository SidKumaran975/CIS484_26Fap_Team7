"""Stable identifiers for per-question rubric ratings."""
import hashlib
import json


def question_rating_metric(question_id: str, ratings: dict) -> dict:
    # A changed rubric gets a distinct ID in saved evaluations.
    digest = hashlib.sha256(json.dumps(ratings, sort_keys=True).encode()).hexdigest()[:16]
    return {"criterion_id": f"{question_id}_A{digest}", "text": "Answer to the essential question",
            "rating_descriptions": ratings, "scope": "question"}
