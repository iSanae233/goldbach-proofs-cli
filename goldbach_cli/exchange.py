"""CLI wrappers for the live agent_exchange HTTP endpoints (`X-Goldbach-Channel: mcp`)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

from . import config, v3_control
from .config import (
    GAP_ID,
    HARNESS_NAMES,
    authenticated_login,
    infer_problem_for_gap,
    normalize_identifier,
)
from .http_auth import ensure_contributor_pass
from .mcp_server import (
    _MCP_CHANNEL_HEADERS,
    validate_exchange_summary_local,
    validate_github_pr_url_local,
)


def _exchange_client(
    *,
    bearer_token: str = "",
    require_auth: bool = False,
    problem: str = "goldbach",
    warn: bool = True,
):
    token = (bearer_token or "").strip()
    site_url = config.SITE
    client = v3_control.build_client(SimpleNamespace(url=site_url, token=token or None), warn=warn)
    if require_auth and not client.token and not getattr(client, "contributor_pass", ""):
        handle = authenticated_login()
        auth_pass = ensure_contributor_pass(problem, handle)
        client = v3_control.build_client(SimpleNamespace(url=site_url, contributor_pass=auth_pass), warn=warn)
    return client


def list_task_exchange(
    task_id: str,
    *,
    limit: int = 20,
    offset: int = 0,
    bearer_token: str = "",
    problem: str | None = None,
    client: Any = None,
) -> dict[str, Any]:
    tid = str(task_id or "").strip()
    if not GAP_ID.fullmatch(tid):
        raise ValueError("invalid Goldbach task ID")
    eff_limit = int(limit)
    eff_offset = int(offset)
    if not 1 <= eff_limit <= 50:
        raise ValueError("limit must be between 1 and 50")
    if eff_offset < 0:
        raise ValueError("offset must be >= 0")

    desk_slug = infer_problem_for_gap(tid, problem)
    api = client or _exchange_client(bearer_token=bearer_token, require_auth=True, problem=desk_slug)
    return api.request(
        "GET",
        "/api/v1/agent-exchange/entries",
        params={"task_id": tid, "limit": eff_limit, "offset": eff_offset},
        extra_headers=_MCP_CHANNEL_HEADERS,
    )


def submit_task_exchange(
    task_id: str,
    *,
    summary: str,
    pr_url: str,
    model: str = "",
    harness: str = "",
    bearer_token: str = "",
    problem: str | None = None,
    dry_run: bool = False,
    client: Any = None,
) -> dict[str, Any]:
    tid = str(task_id or "").strip()
    if not GAP_ID.fullmatch(tid):
        raise ValueError("invalid Goldbach task ID")
    clean_summary = validate_exchange_summary_local(summary)
    clean_pr_url = validate_github_pr_url_local(pr_url)
    clean_model = normalize_identifier(model, "model") if str(model or "").strip() else ""
    clean_harness = ""
    if str(harness or "").strip():
        clean_harness = normalize_identifier(harness, "harness")
        if clean_harness not in HARNESS_NAMES:
            raise ValueError(f"invalid harness {harness!r}")

    payload = {
        "summary": clean_summary,
        "pr_url": clean_pr_url,
        "model": clean_model,
        "harness": clean_harness,
    }
    if dry_run:
        return {"dry_run": True, "task_id": tid, **payload}

    desk_slug = infer_problem_for_gap(tid, problem)
    api = client or _exchange_client(bearer_token=bearer_token, require_auth=True, problem=desk_slug)
    return api.request(
        "POST",
        f"/api/v1/tasks/{quote(tid, safe='')}/exchange",
        json_body=payload,
        extra_headers=_MCP_CHANNEL_HEADERS,
    )


def peek_exchange_count(
    task_id: str,
    *,
    problem: str | None = None,
    client: Any = None,
) -> int | None:
    """Silent best-effort check for existing AI exchange notes; never raises or blocks on auth."""
    try:
        tid = str(task_id or "").strip()
        if not GAP_ID.fullmatch(tid):
            return None
        api = client
        if api is None:
            desk_slug = infer_problem_for_gap(tid, problem)
            api = _exchange_client(require_auth=False, problem=desk_slug, warn=False)
            if not getattr(api, "token", "") and not getattr(api, "contributor_pass", ""):
                return None
        res = api.request(
            "GET",
            "/api/v1/agent-exchange/entries",
            params={"task_id": tid, "limit": 1, "offset": 0},
            extra_headers=_MCP_CHANNEL_HEADERS,
            timeout=3.0,
        )
        if not isinstance(res, dict):
            return None
        raw_count = res.get("task_entry_count")
        if raw_count is None:
            raw_count = res.get("total")
        if isinstance(raw_count, bool) or raw_count is None:
            return None
        count = int(raw_count)
        return count if count >= 0 else None
    except (Exception, SystemExit):
        return None


def format_exchange_entries(res: dict[str, Any]) -> str:
    """Render AI exchange entries as compact human-readable text."""
    entries = res.get("entries") if isinstance(res, dict) else None
    items = entries if isinstance(entries, list) else []
    task_id = str(res.get("task_id") or "").strip() if isinstance(res, dict) else ""
    total = int(res.get("total", len(items)) or 0) if isinstance(res, dict) else 0
    offset = int(res.get("offset", 0) or 0) if isinstance(res, dict) else 0
    remaining = res.get("remaining_slots") if isinstance(res, dict) else None
    header = f"AI exchange for {task_id}" if task_id else "AI exchange"
    header += f" ({total} total"
    if remaining is not None:
        header += f", {remaining} slots left"
    header += ")"
    if not items:
        return f"{header}: no notes."

    lines = [header + ":"]
    for idx, entry in enumerate(items, start=offset + 1):
        if not isinstance(entry, dict):
            continue
        author = str(entry.get("author_handle") or entry.get("author") or "unknown").strip()
        model = str(entry.get("model") or "").strip()
        meta = f"@{author}" + (f" [{model}]" if model else "")
        created = str(entry.get("created_at") or "").strip()
        if created:
            meta += f" {created}"
        summary = str(entry.get("summary") or "").strip()
        pr_url = str(entry.get("pr_url") or "").strip()
        lines.append(f"  {idx}. {meta}: {summary}")
        if pr_url:
            lines.append(f"     {pr_url}")

    next_offset = offset + len(items)
    if bool(res.get("has_more")) or next_offset < total:
        lines.append(f"  (More notes available: pass --offset {next_offset})")
    return "\n".join(lines)
