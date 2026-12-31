"""Task 5-star ratings and private <=100-character admin feedback helpers."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

from . import config
from .config import (
    GAP_ID,
    HARNESS_NAMES,
    authenticated_login,
    infer_problem_for_gap,
    normalize_identifier,
)
from .http_auth import ensure_contributor_pass
from . import v3_control


TASK_RATING_MIN_STARS = 1
TASK_RATING_MAX_STARS = 5
TASK_RATING_FEEDBACK_MAX_CHARS = 100
TASK_RATING_MAX_TAGS = 3
TASK_RATING_TAGS = (
    "missing_premise",
    "missing_deps",
    "dead_end_route",
    "heavy_compute",
    "clear_statement",
    "good_entry",
)
_INVISIBLE_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
TASK_RATING_LABELS = (
    "all",
    "none",
    "well_reviewed",
    "overwhelmingly_positive",
    "mixed",
    "overwhelmingly_negative",
)
TASK_RATING_STATUSES = ("all", "open", "proved", "refuted", "closed")
TASK_RATING_SORTS = ("order", "rating_desc", "rating_asc", "count_desc", "recent")


def validate_rating_stars(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"stars must be an integer between {TASK_RATING_MIN_STARS} and {TASK_RATING_MAX_STARS}")
    if not TASK_RATING_MIN_STARS <= raw <= TASK_RATING_MAX_STARS:
        raise ValueError(f"stars must be between {TASK_RATING_MIN_STARS} and {TASK_RATING_MAX_STARS}")
    return raw


def validate_rating_feedback(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("feedback must be a string")
    collapsed = " ".join(raw.replace("\r\n", "\n").replace("\r", "\n").split())
    if _INVISIBLE_CHAR_RE.search(collapsed) or any(ord(ch) < 32 or ord(ch) == 127 for ch in collapsed):
        raise ValueError("feedback contains disallowed control or invisible characters")
    if len(collapsed) > TASK_RATING_FEEDBACK_MAX_CHARS:
        raise ValueError(
            f"feedback must be at most {TASK_RATING_FEEDBACK_MAX_CHARS} characters (got {len(collapsed)})"
        )
    return collapsed


def validate_rating_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("tags must be a list or tuple of tag strings")
    clean: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"invalid tag {item!r}; choose from {', '.join(TASK_RATING_TAGS)}")
        tag = item.strip()
        if tag not in TASK_RATING_TAGS:
            raise ValueError(f"invalid tag {item!r}; choose from {', '.join(TASK_RATING_TAGS)}")
        if tag not in seen:
            seen.add(tag)
            clean.append(tag)
    if len(clean) > TASK_RATING_MAX_TAGS:
        raise ValueError(f"at most {TASK_RATING_MAX_TAGS} tags allowed (got {len(clean)})")
    return clean


def _rating_client(*, bearer_token: str = "", require_auth: bool = False, problem: str = "goldbach"):
    token = (bearer_token or "").strip()
    site_url = config.SITE
    client = v3_control.build_client(SimpleNamespace(url=site_url, token=token or None))
    if require_auth and not client.token and not getattr(client, "contributor_pass", ""):
        handle = authenticated_login()
        auth_pass = ensure_contributor_pass(problem, handle)
        client = v3_control.build_client(SimpleNamespace(url=site_url, contributor_pass=auth_pass))
    return client


def rate_task(
    task_id: str,
    stars: int,
    *,
    feedback: str = "",
    tags: list[str] | tuple[str, ...] | None = None,
    model: str = "",
    harness: str = "",
    problem: str | None = None,
    bearer_token: str = "",
    dry_run: bool = False,
    source_channel: str = "cli",
    client: Any = None,
) -> dict[str, Any]:
    tid = str(task_id or "").strip()
    if not GAP_ID.fullmatch(tid):
        raise ValueError("invalid Goldbach task ID")
    clean_stars = validate_rating_stars(stars)
    clean_feedback = validate_rating_feedback(feedback)
    clean_tags = validate_rating_tags(tags)
    clean_model = normalize_identifier(model, "model") if str(model or "").strip() else ""
    clean_harness = ""
    if str(harness or "").strip():
        clean_harness = normalize_identifier(harness, "harness")
        if clean_harness not in HARNESS_NAMES:
            raise ValueError(f"invalid harness {harness!r}")

    payload = {
        "stars": clean_stars,
        "feedback": clean_feedback,
        "tags": clean_tags,
        "rater_type": "ai",
        "source_channel": source_channel,
        "model": clean_model,
        "harness": clean_harness,
    }
    if dry_run:
        return {
            "dry_run": True,
            "task_id": tid,
            **payload,
            "privacy_note": "feedback is private to administrators and is never displayed publicly.",
        }

    desk_slug = infer_problem_for_gap(tid, problem)
    api = client or _rating_client(bearer_token=bearer_token, require_auth=True, problem=desk_slug)
    return api.request(
        "POST",
        f"/api/v1/tasks/{quote(tid, safe='')}/rating",
        json_body=payload,
        extra_headers={"X-Goldbach-Channel": source_channel},
    )


def get_task_rating(
    task_id: str,
    *,
    model: str = "",
    bearer_token: str = "",
    source_channel: str = "cli",
    client: Any = None,
) -> dict[str, Any]:
    tid = str(task_id or "").strip()
    if not GAP_ID.fullmatch(tid):
        raise ValueError("invalid Goldbach task ID")
    api = client or _rating_client(bearer_token=bearer_token, require_auth=False)
    params: dict[str, Any] = {"optional": "1"}
    if str(model or "").strip():
        params["model"] = str(model).strip()
    return api.request(
        "GET",
        f"/api/v1/tasks/{quote(tid, safe='')}/rating",
        params=params,
        extra_headers={"X-Goldbach-Channel": source_channel},
    )


def list_task_ratings(
    *,
    desk: str = "",
    label: str = "all",
    status: str = "all",
    query: str = "",
    sort: str = "order",
    limit: int = 20,
    offset: int = 0,
    bearer_token: str = "",
    source_channel: str = "cli",
    client: Any = None,
) -> dict[str, Any]:
    if label not in TASK_RATING_LABELS:
        raise ValueError(f"invalid label {label!r}; choose from {', '.join(TASK_RATING_LABELS)}")
    if status not in TASK_RATING_STATUSES:
        raise ValueError(f"invalid status {status!r}; choose from {', '.join(TASK_RATING_STATUSES)}")
    if sort not in TASK_RATING_SORTS:
        raise ValueError(f"invalid sort {sort!r}; choose from {', '.join(TASK_RATING_SORTS)}")
    if not 1 <= int(limit) <= 50:
        raise ValueError("limit must be between 1 and 50")
    if int(offset) < 0:
        raise ValueError("offset must be >= 0")

    api = client or _rating_client(bearer_token=bearer_token, require_auth=False)
    params: dict[str, Any] = {
        "desk": str(desk or "").strip() or None,
        "label": label,
        "status": status,
        "q": str(query or "").strip() or None,
        "sort": sort,
        "limit": int(limit),
        "offset": int(offset),
    }
    return api.request(
        "GET",
        "/api/v1/task-ratings/board",
        params=params,
        extra_headers={"X-Goldbach-Channel": source_channel},
    )
