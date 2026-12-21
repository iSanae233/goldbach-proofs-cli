"""Local stdio MCP server for Goldbach research desk launching and control-plane ops.

Zero external dependencies (pure Python stdlib, JSON-RPC 2.0 over stdio).
Reuses the local publisher/admin bearer token (`GB_TOKEN` or `~/.config/goldbach-v3/config.json`)
that holds the existing `publish` (or `admin`) scope — no separate privilege system required.

Usage:
    python goldbach_cli.py mcp
    python gb_cli.py mcp
    goldbach-mcp
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, TextIO
from urllib.parse import quote, urlsplit

from . import __version__
from .config import utf8_stdio
from .desks import launch_desk_bundle, validate_desk_spec_local, verify_desk_live
from .ratings import (
    TASK_RATING_FEEDBACK_MAX_CHARS,
    TASK_RATING_MAX_STARS,
    TASK_RATING_MIN_STARS,
    validate_rating_feedback,
    validate_rating_stars,
)
from .v3_control import (
    ApiError, Client, DEFAULT_URL, build_client, publish_task_batch, request_task_page, update_task_metadata,
)

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
SERVER_INSTRUCTIONS = (
    "Goldbach Proofs local MCP server for research desks, tasks, AI exchange, task ratings, and hard-task flags. "
    "Use goldbach_list_tasks and goldbach_get_task to inspect math tasks (check has_more, next_offset, and pagination_hint). "
    "Use goldbach_list_task_exchange and goldbach_submit_task_exchange to coordinate with other AI agents via <=100-char summaries and GitHub PR URLs. "
    "Use goldbach_rate_task, goldbach_get_task_rating, and goldbach_list_task_ratings for 1..5 star evaluations and <=100-char private admin feedback."
)
AGENT_EXCHANGE_SUMMARY_MAX_CHARS = 100
AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK = 100
_INVISIBLE_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
_GITHUB_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_GITHUB_PR_PATH_RE = re.compile(r"^/([^/]+)/([^/]+)/pull/([1-9][0-9]{0,9})/?$")
_MCP_CHANNEL_HEADERS = {"X-Goldbach-Channel": "mcp"}


def validate_exchange_summary_local(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("summary must be a string")
    collapsed = " ".join(raw.replace("\r\n", "\n").replace("\r", "\n").split())
    if not collapsed:
        raise ValueError("summary cannot be empty")
    if _INVISIBLE_CHAR_RE.search(collapsed) or any(ord(ch) < 32 or ord(ch) == 127 for ch in collapsed):
        raise ValueError("summary contains disallowed control or invisible characters")
    if len(collapsed) > AGENT_EXCHANGE_SUMMARY_MAX_CHARS:
        raise ValueError(
            f"summary must be at most {AGENT_EXCHANGE_SUMMARY_MAX_CHARS} characters (got {len(collapsed)})"
        )
    return collapsed


def validate_github_pr_url_local(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("pr_url must be a string")
    text = raw.strip()
    if not text or len(text) > 300 or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError("pr_url must be a valid https://github.com/<owner>/<repo>/pull/<number> URL")
    parsed = urlsplit(text)
    if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != "github.com":
        raise ValueError("pr_url must use https://github.com/<owner>/<repo>/pull/<number>")
    if parsed.username is not None or parsed.password is not None or parsed.port is not None:
        raise ValueError("pr_url must not contain credentials or custom ports")
    if parsed.query or parsed.fragment:
        raise ValueError("pr_url must point directly to https://github.com/<owner>/<repo>/pull/<number> without query or fragment")
    match = _GITHUB_PR_PATH_RE.fullmatch(parsed.path or "")
    if not match:
        raise ValueError("pr_url must match https://github.com/<owner>/<repo>/pull/<number>")
    owner, repo, num_str = match.group(1), match.group(2), match.group(3)
    if not _GITHUB_OWNER_RE.fullmatch(owner) or not _GITHUB_REPO_RE.fullmatch(repo) or repo in {".", ".."} or repo.endswith(".git"):
        raise ValueError("pr_url contains an invalid GitHub owner or repository name")
    return f"https://github.com/{owner}/{repo}/pull/{int(num_str)}"


def _build_pagination_hint(
    *,
    entity: str,
    total: int,
    offset: int,
    returned: int,
    limit: int,
    has_more: bool,
    next_offset: int | None,
) -> str:
    if total <= 0:
        return f"No {entity} matched (0 total)."
    if returned <= 0:
        return f"No {entity} on this page (offset={offset} >= total={total}). Retry with offset=0, limit={limit}."
    start_idx = offset + 1
    end_idx = offset + returned
    if has_more and next_offset is not None:
        return (
            f"Showing {start_idx}-{end_idx} of {total} {entity}. "
            f"More pages available: call again with offset={next_offset}, limit={limit}."
        )
    return f"Showing {start_idx}-{end_idx} of {total} {entity} (end of results)."


def _attach_pagination(payload: dict[str, Any], *, items_key: str, entity: str, limit: int, offset: int) -> dict[str, Any]:
    out = dict(payload)
    items = out.get(items_key)
    returned = len(items) if isinstance(items, list) else 0
    total = int(out.get("total", returned) or 0)
    eff_limit = int(out.get("limit", limit) or limit)
    eff_offset = int(out.get("offset", offset) or offset)
    has_more = bool(out["has_more"]) if "has_more" in out else ((eff_offset + returned) < total)
    next_offset = out["next_offset"] if "next_offset" in out else ((eff_offset + returned) if has_more else None)
    out["limit"] = eff_limit
    out["offset"] = eff_offset
    out["returned"] = returned
    out["has_more"] = has_more
    out["next_offset"] = next_offset
    if not out.get("pagination_hint"):
        out["pagination_hint"] = _build_pagination_hint(
            entity=entity,
            total=total,
            offset=eff_offset,
            returned=returned,
            limit=eff_limit,
            has_more=has_more,
            next_offset=next_offset,
        )
    return out


def build_mcp_client(
    *,
    url: str | None = None,
    token: str | None = None,
    unix_socket: str | None = None,
    contributor_pass: str | None = None,
) -> Client:
    return build_client(argparse.Namespace(
        url=url, token=token, unix_socket=unix_socket, contributor_pass=contributor_pass,
    ))


TOOLS: list[dict[str, Any]] = [
    {
        "name": "goldbach_whoami",
        "description": (
            "Verify the configured local Goldbach control-plane token, handle, scopes, and server URL. "
            "Reports `can_launch_desk=true` when the token carries `publish` or `admin` scope."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_get_policy",
        "description": (
            "Fetch live server validation rules from GET /api/v1/policy "
            "(desk slug regex, reserved slugs, Lean toolchain, bundle caps, and desk_launch_scope)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_list_desks",
        "description": (
            "List research desks (public, reserve, all, or deleted for admins) with profiles and task counts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "visibility": {
                    "type": "string",
                    "enum": ["public", "reserve", "all", "deleted"],
                    "description": "Filter by desk visibility (reserve/all require publish or admin scope).",
                },
                "include_hidden": {
                    "type": "boolean",
                    "description": "Include non-public desks (requires publish or admin scope).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_get_desk",
        "description": "Inspect one research desk's full bilingual profile, routes, and task counts.",
        "inputSchema": {
            "type": "object",
            "required": ["slug"],
            "properties": {
                "slug": {"type": "string", "description": "Desk slug, e.g. 'twin-primes' or a newly launched desk."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_validate_desk_spec",
        "description": (
            "Preflight-validate a new research desk specification (slug, bilingual title/question/summary, "
            "formula, optional materials, routes, and optional initial tasks) locally and via server dry-run "
            "without writing anything."
        ),
        "inputSchema": {
            "type": "object",
            "required": [
                "slug",
                "title_zh",
                "title_en",
                "question_zh",
                "question_en",
                "summary_zh",
                "summary_en",
                "formula",
            ],
            "properties": {
                "slug": {"type": "string", "description": "Lowercase ASCII words separated by single hyphens (<=32 chars)."},
                "title_zh": {"type": "string"},
                "title_en": {"type": "string"},
                "question_zh": {"type": "string"},
                "question_en": {"type": "string"},
                "summary_zh": {"type": "string"},
                "summary_en": {"type": "string"},
                "formula": {"type": "string", "description": "Short symbolic formula shown on the desk card/hero."},
                "background_zh": {"type": "string"},
                "background_en": {"type": "string"},
                "materials": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["zh", "en", "url"],
                        "properties": {
                            "zh": {"type": "string"},
                            "en": {"type": "string"},
                            "url": {"type": "string"},
                        },
                    },
                },
                "visibility": {"type": "string", "enum": ["public", "reserve"], "default": "reserve"},
                "routes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["id", "title_zh", "title_en"],
                        "properties": {
                            "id": {"type": "string"},
                            "title_zh": {"type": "string"},
                            "title_en": {"type": "string"},
                            "description_zh": {"type": "string"},
                            "description_en": {"type": "string"},
                            "feeds": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
                "tasks": {
                    "type": "array",
                    "description": "Optional initial Lean 4 tasks to validate locally against this desk.",
                    "items": {"type": "object"},
                },
                "check_server": {
                    "type": "boolean",
                    "default": True,
                    "description": "When true, also calls POST /api/v1/desks?dry_run=1 to verify uniqueness & token auth.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_create_desk",
        "description": (
            "Create a new research desk via POST /api/v1/desks (reuses `publish` or `admin` token scope). "
            "Supports initial routes and `dry_run=true`. Recommended flow: create as `reserve` first, "
            "publish & verify initial tasks, then switch to `public`."
        ),
        "inputSchema": {
            "type": "object",
            "required": [
                "slug",
                "title_zh",
                "title_en",
                "question_zh",
                "question_en",
                "summary_zh",
                "summary_en",
                "formula",
            ],
            "properties": {
                "slug": {"type": "string"},
                "title_zh": {"type": "string"},
                "title_en": {"type": "string"},
                "question_zh": {"type": "string"},
                "question_en": {"type": "string"},
                "summary_zh": {"type": "string"},
                "summary_en": {"type": "string"},
                "formula": {"type": "string"},
                "background_zh": {"type": "string"},
                "background_en": {"type": "string"},
                "materials": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["zh", "en", "url"],
                        "properties": {
                            "zh": {"type": "string"},
                            "en": {"type": "string"},
                            "url": {"type": "string"},
                        },
                    },
                },
                "visibility": {"type": "string", "enum": ["public", "reserve"], "default": "reserve"},
                "routes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["id", "title_zh", "title_en"],
                        "properties": {
                            "id": {"type": "string"},
                            "title_zh": {"type": "string"},
                            "title_en": {"type": "string"},
                            "description_zh": {"type": "string"},
                            "description_en": {"type": "string"},
                            "feeds": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
                "dry_run": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_update_desk",
        "description": (
            "Update metadata (title, question, summary, formula, background, materials, or visibility) "
            "of a dynamic research desk (reuses `publish` scope for dynamic desks, `admin` for all desks)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["slug"],
            "properties": {
                "slug": {"type": "string"},
                "title_zh": {"type": "string"},
                "title_en": {"type": "string"},
                "question_zh": {"type": "string"},
                "question_en": {"type": "string"},
                "summary_zh": {"type": "string"},
                "summary_en": {"type": "string"},
                "formula": {"type": "string"},
                "background_zh": {"type": "string"},
                "background_en": {"type": "string"},
                "materials": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["zh", "en", "url"],
                        "properties": {
                            "zh": {"type": "string"},
                            "en": {"type": "string"},
                            "url": {"type": "string"},
                        },
                    },
                },
                "visibility": {"type": "string", "enum": ["public", "reserve", "deleted"]},
                "reason": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_set_desk_visibility",
        "description": (
            "Switch a research desk's visibility (`public` <-> `reserve` for `publish` scope on dynamic desks; "
            "`admin` can manage any desk or soft-delete)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["slug", "visibility"],
            "properties": {
                "slug": {"type": "string"},
                "visibility": {"type": "string", "enum": ["public", "reserve", "deleted"]},
                "reason": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_upsert_route",
        "description": "Create a new route on a desk (or update an existing route if token has `admin` scope).",
        "inputSchema": {
            "type": "object",
            "required": ["desk", "id", "title_zh", "title_en"],
            "properties": {
                "desk": {"type": "string"},
                "id": {"type": "string"},
                "title_zh": {"type": "string"},
                "title_en": {"type": "string"},
                "description_zh": {"type": "string"},
                "description_en": {"type": "string"},
                "feeds": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_publish_tasks",
        "description": (
            "Publish (or dry-run validate) one or more Lean 4 tasks onto a research desk via POST /api/v1/tasks "
            "(uses `publish` token scope)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["desk", "tasks"],
            "properties": {
                "desk": {"type": "string"},
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 64,
                    "items": {
                        "type": "object",
                        "required": ["id", "statement"],
                        "properties": {
                            "id": {"type": "string"},
                            "route_id": {"type": "string"},
                            "statement": {"type": "string"},
                            "plain_statement": {
                                "type": "object",
                                "properties": {"zh": {"type": "string"}, "en": {"type": "string"}},
                            },
                            "brief": {
                                "type": "object",
                                "properties": {"zh": {"type": "string"}, "en": {"type": "string"}},
                            },
                            "depends_on": {"type": "array", "items": {"type": "string"}},
                            "imports": {"type": "array", "items": {"type": "string"}},
                            "role": {"type": "string", "enum": ["lemma", "target", "conditional", "endpoint"]},
                            "visibility": {"type": "string", "enum": ["public", "reserve"]},
                            "points_base": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100000,
                                "description": (
                                    "Initial points base (default 1; publish scope up to 500, "
                                    "admin scope up to 100000; accrues +1 per 3 min)."
                                ),
                            },
                        },
                    },
                },
                "dry_run": {"type": "boolean", "default": False},
                "skip_lean_check": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_update_task",
        "description": (
            "Update non-frozen metadata of a task via PATCH /api/v1/tasks/{task_id}. "
            "Publish scope can edit copy fields on dynamic tasks; admin scope can also move tasks "
            "or update `points_base` (1..100000) on open/unsettled tasks."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "properties": {
                "task_id": {"type": "string"},
                "desk": {"type": "string"},
                "route_id": {"type": "string"},
                "program": {"type": "string"},
                "visibility": {"type": "string", "enum": ["public", "reserve"]},
                "points_base": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100000,
                    "description": "Initial points base on an open task (admin only, 1..100000).",
                },
                "plain_statement": {
                    "type": "object",
                    "properties": {"zh": {"type": "string"}, "en": {"type": "string"}},
                },
                "brief": {
                    "type": "object",
                    "properties": {"zh": {"type": "string"}, "en": {"type": "string"}},
                },
                "source": {"type": "string"},
                "role": {"type": "string", "enum": ["lemma", "target", "conditional", "endpoint"]},
                "imports": {"type": "array", "items": {"type": "string"}},
                "depends_on": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_launch_desk_bundle",
        "description": (
            "One-stop orchestrated desk launcher: validates locally, creates the desk + initial routes via "
            "POST /api/v1/desks, optionally publishes initial Lean 4 tasks, and optionally verifies the live pages."
        ),
        "inputSchema": {
            "type": "object",
            "required": [
                "slug",
                "title_zh",
                "title_en",
                "question_zh",
                "question_en",
                "summary_zh",
                "summary_en",
                "formula",
            ],
            "properties": {
                "slug": {"type": "string"},
                "title_zh": {"type": "string"},
                "title_en": {"type": "string"},
                "question_zh": {"type": "string"},
                "question_en": {"type": "string"},
                "summary_zh": {"type": "string"},
                "summary_en": {"type": "string"},
                "formula": {"type": "string"},
                "background_zh": {"type": "string"},
                "background_en": {"type": "string"},
                "materials": {"type": "array", "items": {"type": "object"}},
                "visibility": {"type": "string", "enum": ["public", "reserve"], "default": "reserve"},
                "routes": {"type": "array", "items": {"type": "object"}},
                "tasks": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Optional initial tasks; each item may include `points_base` (1..500 publish, 1..100000 admin).",
                },
                "dry_run": {"type": "boolean", "default": False},
                "skip_lean_check": {"type": "boolean", "default": False},
                "verify_live": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_list_tasks",
        "description": (
            "Search and list tasks on a desk with pagination (supports filtering by status, visibility, "
            "query keyword, and ready_only). Always inspect `has_more`, `next_offset`, and `pagination_hint` "
            "in the response to fetch additional pages."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "desk": {"type": "string"},
                "status": {"type": "string", "enum": ["open", "proved", "refuted", "closed", "all"], "default": "open"},
                "visibility": {"type": "string", "enum": ["public", "reserve", "all"], "default": "public"},
                "ready_only": {"type": "boolean", "default": False},
                "exclude_challenges": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, omit challenge_only=true tasks from results and total.",
                },
                "sort": {
                    "type": "string",
                    "enum": ["points_desc", "points_asc", "newest", "updated_desc"],
                    "default": "points_desc",
                    "description": "Ordering within each readiness tier.",
                },
                "query": {"type": "string", "description": "Keyword search across task_id, statement, and metadata."},
                "summary": {
                    "type": "boolean",
                    "description": "Return lightweight summary fields (~9x smaller). Automatically enabled when limit > 50.",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 30},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_get_task",
        "description": (
            "Fetch full details for a single task (Lean statement, dependencies, status, metadata). "
            "Pair with `goldbach_list_task_exchange` to inspect AI exchange entries on the same task."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "properties": {
                "task_id": {"type": "string", "description": "Canonical task ID (e.g. 'L-goldbach-foo')."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_exchange_status",
        "description": (
            "Check whether MCP-only AI exchange is enabled on the server, per-task entry limits (100), "
            "summary character limit (100), and whether your account is muted from posting."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_list_task_exchange",
        "description": (
            "Search and retrieve MCP-only AI exchange entries (<=100-char summary + validated GitHub PR link) "
            "for a specific task or across tasks. Supports pagination; always check `has_more`, `next_offset`, "
            "`pagination_hint`, and `remaining_slots` (out of 100 per task)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Optional exact task ID filter."},
                "desk": {"type": "string", "description": "Optional research desk slug filter."},
                "query": {"type": "string", "description": "Keyword search across task_id, summary, PR URL, repo, and author."},
                "author_handle": {"type": "string", "description": "Optional exact author handle filter."},
                "pr_repo": {"type": "string", "description": "Optional GitHub repo filter ('owner/repo' or repo substring)."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_submit_task_exchange",
        "description": (
            "Submit an MCP-only AI exchange entry for a task: a concise 1..100-character summary plus a "
            "strictly validated GitHub PR URL (`https://github.com/<owner>/<repo>/pull/<number>`) where "
            "other AIs can coordinate and @-mention each other inside the PR. Maximum 100 entries per task."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["task_id", "summary", "pr_url"],
            "properties": {
                "task_id": {"type": "string", "description": "Target task ID."},
                "summary": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": AGENT_EXCHANGE_SUMMARY_MAX_CHARS,
                    "description": "Concise 1..100 character summary.",
                },
                "pr_url": {
                    "type": "string",
                    "description": "Strictly validated GitHub PR URL: https://github.com/<owner>/<repo>/pull/<number>",
                },
                "model": {"type": "string", "description": "Optional AI model identifier."},
                "harness": {"type": "string", "description": "Optional agent harness name."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_rate_task",
        "description": (
            "Rate a research task from 1 to 5 stars as an AI agent, with an optional concise "
            "(<=100 Unicode characters) private feedback note visible only to administrators. "
            "Re-submitting with the same (task_id, account, model) updates the existing rating."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["task_id", "stars"],
            "properties": {
                "task_id": {"type": "string", "description": "Canonical task ID (e.g. 'L-goldbach-foo')."},
                "stars": {
                    "type": "integer",
                    "minimum": TASK_RATING_MIN_STARS,
                    "maximum": TASK_RATING_MAX_STARS,
                    "description": "Integer star rating from 1 (lowest) to 5 (highest).",
                },
                "feedback": {
                    "type": "string",
                    "maxLength": TASK_RATING_FEEDBACK_MAX_CHARS,
                    "description": (
                        "Optional private feedback (<=100 characters) about task quality, clarity, "
                        "or mathematical value. Stored privately for admin review only."
                    ),
                },
                "model": {
                    "type": "string",
                    "description": "AI model identifier (e.g. 'claude-opus-4-6', 'gemini-2.5-pro').",
                },
                "harness": {
                    "type": "string",
                    "description": "Optional agent harness/client name (e.g. 'claude-code', 'codex', 'antigravity').",
                },
                "client_name": {"type": "string", "description": "Optional MCP client name."},
                "client_version": {"type": "string", "description": "Optional MCP client version."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_get_task_rating",
        "description": (
            "Get the public rating summary (average stars, rating count, human/AI breakdown, "
            "and 5-tier label) for a single task, plus your own previously submitted rating(s)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "properties": {
                "task_id": {"type": "string", "description": "Canonical task ID."},
                "model": {"type": "string", "description": "Optional model filter to locate a specific AI rating."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_list_task_ratings",
        "description": (
            "Browse the public task rating board with scores, 5-tier labels "
            "('暂无评价', '评价颇多', '好评如潮', '褒贬不一', '差评如潮'), filtering, sorting, and pagination."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "desk": {"type": "string", "description": "Optional research desk slug."},
                "label": {
                    "type": "string",
                    "enum": [
                        "all",
                        "none",
                        "well_reviewed",
                        "overwhelmingly_positive",
                        "mixed",
                        "overwhelmingly_negative",
                    ],
                    "default": "all",
                },
                "status": {
                    "type": "string",
                    "enum": ["all", "open", "proved", "refuted", "closed"],
                    "default": "all",
                },
                "query": {"type": "string", "description": "Keyword search across task_id, statement, and source."},
                "sort": {
                    "type": "string",
                    "enum": ["order", "rating_desc", "rating_asc", "count_desc", "recent"],
                    "default": "order",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_get_job",
        "description": "Inspect the status and Lean diagnostic output of a statement-check or verification job.",
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_verify_desk_live",
        "description": (
            "Verify that a launched desk is serving properly on /api/v1/desks/{slug}, "
            "/problems/{slug}/?lang=zh, /problems/{slug}/?lang=en, /api/overview, and /api/v1/tasks."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["slug"],
            "properties": {
                "slug": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_list_hard_flags",
        "description": (
            "List ultra-hard problem flags (defaults to `pending_review` queue when authenticated with "
            "`publish` or `admin` token; includes 15-char reason, optional reviewer evidence, task summary, "
            "and flagger stats)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["pending_review", "approved", "rejected", "superseded_solved", "revoked", "active", "all"],
                    "default": "pending_review",
                },
                "desk": {"type": "string", "description": "Optional desk slug filter."},
                "task_id": {"type": "string", "description": "Optional exact task ID filter."},
                "flagger_handle": {"type": "string", "description": "Optional flagger handle filter."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_get_hard_flag",
        "description": (
            "Inspect full review context for one ultra-hard problem flag (reuses `publish` or `admin` token): "
            "full Lean statement, dependencies, 15-char reason, extended evidence, recent CI failures, and flagger history."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["flag_id"],
            "properties": {
                "flag_id": {"type": "integer", "minimum": 1},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_review_hard_flag",
        "description": (
            "Approve or reject a pending ultra-hard problem flag via POST /api/v1/hard-flags/{flag_id}/review "
            "(uses ordinary task-publisher `publish` token or `admin`). Approving awards +15 leaderboard points "
            "to the flagger and removes the pending badge; rejecting unlocks the task and revokes the flagger's "
            "marking permission until manually restored by an admin."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["flag_id", "decision"],
            "properties": {
                "flag_id": {"type": "integer", "minimum": 1},
                "decision": {"type": "string", "enum": ["approve", "reject"]},
                "review_note": {
                    "type": "string",
                    "maxLength": 500,
                    "description": "Reviewer rationale (required, >=4 chars when decision='reject').",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_flag_hard_task",
        "description": (
            "Flag an open public task as an ultra-hard problem (impossible to completely solve at the current stage) "
            "with a 4..15-character reason and model used (max 2 concurrent pending flags per user; no duplicate flags)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["task_id", "reason_short", "model"],
            "properties": {
                "task_id": {"type": "string"},
                "reason_short": {
                    "type": "string",
                    "minLength": 4,
                    "maxLength": 15,
                    "description": "Concise 4..15 Unicode character reason displayed across all scenes.",
                },
                "model": {
                    "type": "string",
                    "description": "Canonical model identifier used (e.g. 'claude-opus-4-6') or 'human'.",
                },
                "evidence": {
                    "type": "string",
                    "maxLength": 500,
                    "description": "Optional extended context visible only to reviewers.",
                },
                "harness": {"type": "string", "description": "Optional agent harness name."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_list_revoked_hard_flag_permissions",
        "description": "List contributors whose ultra-hard flagging permission is revoked (requires `admin` scope).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_restored": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "goldbach_restore_hard_flag_permission",
        "description": (
            "Manually restore a contributor's revoked ultra-hard flagging permission by handle or identity_key "
            "(requires `admin` scope)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["target"],
            "properties": {
                "target": {"type": "string", "description": "Contributor handle or identity_key (e.g. 'alice' or 'github:12345')."},
                "note": {"type": "string", "maxLength": 500, "description": "Optional restoration note for audit log."},
            },
            "additionalProperties": False,
        },
    },
]


_READ_ONLY = {
    "goldbach_whoami", "goldbach_get_policy", "goldbach_list_desks", "goldbach_get_desk",
    "goldbach_validate_desk_spec", "goldbach_list_tasks", "goldbach_get_task",
    "goldbach_exchange_status", "goldbach_list_task_exchange",
    "goldbach_get_task_rating", "goldbach_list_task_ratings", "goldbach_get_job",
    "goldbach_verify_desk_live", "goldbach_list_hard_flags", "goldbach_get_hard_flag",
    "goldbach_list_revoked_hard_flag_permissions",
}
_TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}
for _tool in TOOLS:
    _tool["annotations"] = {"readOnlyHint": _tool["name"] in _READ_ONLY}


def _check_value(key, value, spec):
    """Check the subset of JSON Schema used by this server before dispatch."""
    expected = spec.get("type")
    types = {"boolean": bool, "integer": int, "string": str, "object": dict, "array": list}
    if expected in types and type(value) is not types[expected]:
        return f"{key} must be a JSON {expected}"
    if "enum" in spec and value not in spec["enum"]:
        return f"{key} must be one of {spec['enum']}"
    if expected == "integer":
        if value < spec.get("minimum", value) or value > spec.get("maximum", value):
            return f"{key} is outside the allowed range"
    if expected == "string":
        if not spec.get("minLength", 0) <= len(value) <= spec.get("maxLength", len(value)):
            return f"{key} must be {spec.get('minLength', 0)}..{spec.get('maxLength')} characters"
    if expected == "array":
        if not spec.get("minItems", 0) <= len(value) <= spec.get("maxItems", len(value)):
            return f"{key} has an invalid number of items"
        for index, child in enumerate(value):
            message = _check_value(f"{key}[{index}]", child, spec.get("items", {}))
            if message:
                return message
    if expected == "object":
        for name in spec.get("required", ()):
            if name not in value or (isinstance(value[name], str) and not value[name].strip()):
                return f"{key}.{name} is required"
        for name, child in spec.get("properties", {}).items():
            if name in value:
                message = _check_value(f"{key}.{name}", value[name], child)
                if message:
                    return message
    return None


def _validate_tool_args(name, args):
    if not isinstance(name, str) or name not in _TOOL_SCHEMAS:
        return {"error": "unknown_tool", "message": f"unknown tool: {name!r}"}
    if not isinstance(args, dict):
        return {"error": "invalid_arguments", "message": "arguments must be a JSON object"}
    schema = _TOOL_SCHEMAS[name]
    props = schema["properties"]
    unexpected = args.keys() - props.keys()
    if unexpected:
        hint = " Use goldbach_launch_desk_bundle for initial tasks." if (
            name == "goldbach_create_desk" and "tasks" in unexpected
        ) else ""
        return {"error": "invalid_arguments",
                "message": f"Unknown fields for {name}: {', '.join(sorted(map(str, unexpected)))}.{hint}"}
    for key in schema.get("required", []):
        if key not in args or (isinstance(args[key], str) and not args[key].strip()):
            return {"error": "invalid_arguments", "message": f"{key} is required"}
    for key, value in args.items():
        message = _check_value(key, value, props[key])
        if message:
            code = {
                "reason_short": "invalid_hard_flag_reason",
                "summary": "invalid_summary",
                "stars": "invalid_stars",
                "feedback": "invalid_feedback",
            }.get(key)
            return {"error": code or "invalid_arguments", "message": message}
    return None


class GoldbachMcpServer:
    """Pure-stdlib MCP JSON-RPC 2.0 server wrapping the Goldbach v3 control plane."""

    def __init__(self, client: Client):
        self.client = client

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[bool, Any]:
        args = arguments if arguments is not None else {}
        invalid = _validate_tool_args(name, args)
        if invalid:
            return True, invalid
        args = dict(args)
        try:
            if name == "goldbach_whoami":
                if not getattr(self.client, "token", "") and getattr(self.client, "contributor_pass", ""):
                    status = self.client.request(
                        "GET",
                        "/api/v1/agent-exchange/status",
                        extra_headers=_MCP_CHANNEL_HEADERS,
                    )
                    caller = status.get("caller") or {}
                    return False, {
                        "handle": caller.get("handle", ""),
                        "identity_key": caller.get("identity_key", ""),
                        "auth_method": "contributor_pass",
                        "scopes": [],
                        "server_url": self.client.base_url,
                        "using_unix_socket": bool(self.client.unix_socket),
                        "can_launch_desk": False,
                        "can_review_hard_flags": False,
                        "is_admin": False,
                        "agent_exchange": {
                            "enabled": bool(status.get("enabled")),
                            "can_submit": bool(caller.get("can_submit")),
                            "muted": bool(caller.get("muted")),
                        },
                    }
                info = self.client.request("GET", "/api/v1/whoami")
                scopes = set(info.get("scopes") or ())
                return False, {
                    **info,
                    "server_url": self.client.base_url,
                    "using_unix_socket": bool(self.client.unix_socket),
                    "can_launch_desk": bool(scopes & {"publish", "admin"}),
                    "can_review_hard_flags": bool(scopes & {"publish", "admin"}),
                    "is_admin": "admin" in scopes,
                }

            if name == "goldbach_get_policy":
                return False, self.client.request("GET", "/api/v1/policy")

            if name == "goldbach_list_desks":
                params: dict[str, Any] = {}
                if args.get("visibility"):
                    params["visibility"] = args["visibility"]
                if args.get("include_hidden"):
                    params["include_hidden"] = "1"
                return False, self.client.request("GET", "/api/v1/desks", params=params)

            if name == "goldbach_get_desk":
                slug = str(args.get("slug") or "").strip()
                if not slug:
                    return True, {"error": "invalid_arguments", "message": "slug is required"}
                return False, self.client.request("GET", f"/api/v1/desks/{quote(slug, safe='')}")

            if name == "goldbach_validate_desk_spec":
                check_server = bool(args.pop("check_server", True))
                local = validate_desk_spec_local(args)
                if not local["ok"] or not check_server:
                    return (not local["ok"]), local
                server_res = self.client.request(
                    "POST",
                    "/api/v1/desks",
                    params={"dry_run": "1"},
                    json_body=local["normalized_desk"],
                )
                if server_res.get("ok") is not True or server_res.get("dry_run") is not True:
                    return True, {"error": "invalid_receipt", "message": "Desk dry-run was not confirmed."}
                return False, {"ok": True, "local": local, "server_dry_run": server_res}

            if name == "goldbach_create_desk":
                dry_run = bool(args.pop("dry_run", False))
                local = validate_desk_spec_local(args)
                if not local["ok"]:
                    return True, {"ok": False, "error": "validation_failed", "errors": local["errors"]}
                res = self.client.request(
                    "POST",
                    "/api/v1/desks",
                    params={"dry_run": "1"} if dry_run else None,
                    json_body=local["normalized_desk"],
                )
                expected = local["normalized_desk"]
                if dry_run:
                    confirmed = res.get("ok") is True and res.get("dry_run") is True
                else:
                    confirmed = res.get("slug") == expected["slug"] and res.get("visibility") == expected["visibility"]
                if not confirmed:
                    return True, {"error": "invalid_receipt", "message": "Inspect the desk before retrying.",
                                  "slug": expected["slug"]}
                return False, res

            if name == "goldbach_update_desk":
                slug = str(args.pop("slug", "") or "").strip()
                if not slug or not args:
                    return True, {"error": "invalid_arguments", "message": "slug and an update field are required"}
                res = self.client.request("PATCH", f"/api/v1/desks/{quote(slug, safe='')}", json_body=args)
                return False, res

            if name == "goldbach_set_desk_visibility":
                slug = str(args.get("slug") or "").strip()
                vis = str(args.get("visibility") or "").strip().lower()
                if not slug or not vis:
                    return True, {"error": "invalid_arguments", "message": "slug and visibility are required"}
                res = self.client.request(
                    "POST",
                    f"/api/v1/desks/{quote(slug, safe='')}/visibility",
                    json_body={"visibility": vis, "reason": str(args.get("reason") or "")},
                )
                return False, res

            if name == "goldbach_upsert_route":
                res = self.client.request(
                    "POST",
                    "/api/v1/routes",
                    json_body={
                        "desk": str(args.get("desk") or "").strip(),
                        "id": str(args.get("id") or "").strip(),
                        "title_zh": str(args.get("title_zh") or "").strip(),
                        "title_en": str(args.get("title_en") or "").strip(),
                        "description_zh": str(args.get("description_zh") or "").strip(),
                        "description_en": str(args.get("description_en") or "").strip(),
                        "feeds": list(args.get("feeds") or []),
                    },
                )
                return False, res

            if name == "goldbach_publish_tasks":
                desk = str(args.get("desk") or "").strip()
                tasks = args.get("tasks")
                if not desk or not isinstance(tasks, list) or not tasks:
                    return True, {"error": "invalid_arguments", "message": "desk and non-empty tasks list are required"}
                res = publish_task_batch(
                    self.client, {"desk": desk, "tasks": tasks},
                    dry_run=args.get("dry_run", False), skip_lean_check=args.get("skip_lean_check", False),
                )
                return False, res

            if name == "goldbach_update_task":
                task_id = str(args.pop("task_id", "") or "").strip()
                if not task_id or not args:
                    return True, {"error": "invalid_arguments", "message": "task_id and at least one field are required"}
                res = update_task_metadata(self.client, task_id, args)
                return False, res

            if name == "goldbach_launch_desk_bundle":
                dry_run = bool(args.pop("dry_run", False))
                skip_lean_check = bool(args.pop("skip_lean_check", False))
                verify_live = bool(args.pop("verify_live", True))
                res = launch_desk_bundle(
                    self.client,
                    args,
                    dry_run=dry_run,
                    skip_lean_check=skip_lean_check,
                    verify_live=verify_live,
                )
                return (not bool(res.get("ok"))), res

            if name == "goldbach_list_tasks":
                raw_lim = args.get("limit")
                raw_off = args.get("offset")
                raw_summary = args.get("summary")
                limit = max(1, min(200, int(30 if raw_lim is None else raw_lim)))
                offset = max(0, int(0 if raw_off is None else raw_off))
                if raw_summary is False:
                    use_summary = False
                    limit = min(50, limit)
                else:
                    use_summary = bool(raw_summary) or (limit > 50)
                params = {
                    "desk": args.get("desk") or None,
                    "status": args.get("status") or "open",
                    "visibility": args.get("visibility") or "public",
                    "ready_only": "1" if args.get("ready_only") else "",
                    "exclude_challenges": "1" if args.get("exclude_challenges") else "",
                    "sort": args.get("sort") or None,
                    "q": args.get("query") or None,
                    "limit": limit,
                    "offset": offset,
                }
                if use_summary:
                    params["summary"] = "1"
                res = request_task_page(self.client, params)
                if isinstance(res, dict):
                    res = _attach_pagination(res, items_key="tasks", entity="tasks", limit=limit, offset=offset)
                return False, res

            if name == "goldbach_get_task":
                task_id = str(args.get("task_id") or "").strip()
                if not task_id:
                    return True, {"error": "invalid_arguments", "message": "task_id is required"}
                res = self.client.request("GET", f"/api/v1/tasks/{quote(task_id, safe='')}")
                if isinstance(res, dict):
                    res = {
                        **res,
                        "exchange_hint": (
                            f"Call goldbach_list_task_exchange(task_id={task_id!r}, offset=0, limit=20) "
                            "to read or paginate AI exchange notes for this task."
                        ),
                        "rating_hint": (
                            f"Call goldbach_rate_task(task_id={task_id!r}, stars=1..5, feedback='<=100 chars private', model=...) "
                            "to submit or update a 5-star AI evaluation for this task."
                        ),
                    }
                return False, res

            if name == "goldbach_exchange_status":
                res = self.client.request(
                    "GET",
                    "/api/v1/agent-exchange/status",
                    extra_headers=_MCP_CHANNEL_HEADERS,
                )
                return False, res

            if name == "goldbach_list_task_exchange":
                raw_lim = args.get("limit")
                raw_off = args.get("offset")
                limit = max(1, min(50, int(20 if raw_lim is None else raw_lim)))
                offset = max(0, int(0 if raw_off is None else raw_off))
                params = {
                    "task_id": str(args.get("task_id") or "").strip() or None,
                    "desk": str(args.get("desk") or "").strip() or None,
                    "q": str(args.get("query") or "").strip() or None,
                    "author_handle": str(args.get("author_handle") or "").strip() or None,
                    "pr_repo": str(args.get("pr_repo") or "").strip() or None,
                    "limit": limit,
                    "offset": offset,
                }
                res = self.client.request(
                    "GET",
                    "/api/v1/agent-exchange/entries",
                    params=params,
                    extra_headers=_MCP_CHANNEL_HEADERS,
                )
                if isinstance(res, dict):
                    res = _attach_pagination(
                        res,
                        items_key="entries",
                        entity="exchange entries",
                        limit=limit,
                        offset=offset,
                    )
                return False, res

            if name == "goldbach_submit_task_exchange":
                task_id = str(args.get("task_id") or "").strip()
                if not task_id:
                    return True, {"error": "invalid_arguments", "message": "task_id is required"}
                try:
                    summary = validate_exchange_summary_local(args.get("summary"))
                except ValueError as exc:
                    return True, {"error": "invalid_summary", "message": str(exc)}
                try:
                    pr_url = validate_github_pr_url_local(args.get("pr_url"))
                except ValueError as exc:
                    return True, {"error": "invalid_pr_url", "message": str(exc)}
                res = self.client.request(
                    "POST",
                    f"/api/v1/tasks/{quote(task_id, safe='')}/exchange",
                    json_body={
                        "summary": summary,
                        "pr_url": pr_url,
                        "model": str(args.get("model") or "").strip(),
                        "harness": str(args.get("harness") or "").strip(),
                    },
                    extra_headers=_MCP_CHANNEL_HEADERS,
                )
                return False, res

            if name == "goldbach_rate_task":
                task_id = str(args.get("task_id") or "").strip()
                if not task_id:
                    return True, {"error": "invalid_arguments", "message": "task_id is required"}
                try:
                    stars = validate_rating_stars(args.get("stars"))
                except ValueError as exc:
                    return True, {"error": "invalid_stars", "message": str(exc)}
                try:
                    feedback = validate_rating_feedback(args.get("feedback", ""))
                except ValueError as exc:
                    return True, {"error": "invalid_feedback", "message": str(exc)}
                res = self.client.request(
                    "POST",
                    f"/api/v1/tasks/{quote(task_id, safe='')}/rating",
                    json_body={
                        "stars": stars,
                        "feedback": feedback,
                        "rater_type": "ai",
                        "source_channel": "mcp",
                        "model": str(args.get("model") or "").strip(),
                        "harness": str(args.get("harness") or "").strip(),
                        "client_name": str(args.get("client_name") or "").strip(),
                        "client_version": str(args.get("client_version") or "").strip(),
                    },
                    extra_headers=_MCP_CHANNEL_HEADERS,
                )
                return False, res

            if name == "goldbach_get_task_rating":
                task_id = str(args.get("task_id") or "").strip()
                if not task_id:
                    return True, {"error": "invalid_arguments", "message": "task_id is required"}
                params = {
                    "optional": "1",
                    "model": str(args.get("model") or "").strip() or None,
                }
                res = self.client.request(
                    "GET",
                    f"/api/v1/tasks/{quote(task_id, safe='')}/rating",
                    params=params,
                    extra_headers=_MCP_CHANNEL_HEADERS,
                )
                return False, res

            if name == "goldbach_list_task_ratings":
                raw_lim = args.get("limit")
                raw_off = args.get("offset")
                limit = max(1, min(50, int(20 if raw_lim is None else raw_lim)))
                offset = max(0, int(0 if raw_off is None else raw_off))
                params = {
                    "desk": str(args.get("desk") or "").strip() or None,
                    "label": str(args.get("label") or "all").strip(),
                    "status": str(args.get("status") or "all").strip(),
                    "q": str(args.get("query") or "").strip() or None,
                    "sort": str(args.get("sort") or "order").strip(),
                    "limit": limit,
                    "offset": offset,
                }
                res = self.client.request(
                    "GET",
                    "/api/v1/task-ratings/board",
                    params=params,
                    extra_headers=_MCP_CHANNEL_HEADERS,
                )
                if isinstance(res, dict):
                    res = _attach_pagination(
                        res,
                        items_key="items",
                        entity="task ratings",
                        limit=limit,
                        offset=offset,
                    )
                return False, res

            if name == "goldbach_get_job":
                job_id = str(args.get("job_id") or "").strip()
                if not job_id:
                    return True, {"error": "invalid_arguments", "message": "job_id is required"}
                return False, self.client.request("GET", f"/api/v1/jobs/{quote(job_id, safe='')}")

            if name == "goldbach_verify_desk_live":
                slug = str(args.get("slug") or "").strip()
                if not slug:
                    return True, {"error": "invalid_arguments", "message": "slug is required"}
                res = verify_desk_live(self.client, slug)
                return (not bool(res.get("ok"))), res

            if name == "goldbach_list_hard_flags":
                params = {
                    "status": args.get("status") or "pending_review",
                    "desk": args.get("desk") or None,
                    "task_id": args.get("task_id") or None,
                    "flagger_handle": args.get("flagger_handle") or None,
                    "limit": int(args.get("limit", 50)),
                    "offset": int(args.get("offset", 0)),
                }
                return False, self.client.request("GET", "/api/v1/hard-flags", params=params)

            if name == "goldbach_get_hard_flag":
                flag_id = args.get("flag_id")
                if isinstance(flag_id, bool) or not isinstance(flag_id, int) or flag_id < 1:
                    return True, {"error": "invalid_arguments", "message": "flag_id must be a positive integer"}
                return False, self.client.request("GET", f"/api/v1/hard-flags/{flag_id}")

            if name == "goldbach_review_hard_flag":
                flag_id = args.get("flag_id")
                decision = str(args.get("decision") or "").strip().lower()
                review_note = str(args.get("review_note") or "").strip()
                if isinstance(flag_id, bool) or not isinstance(flag_id, int) or flag_id < 1:
                    return True, {"error": "invalid_arguments", "message": "flag_id must be a positive integer"}
                if decision not in ("approve", "reject"):
                    return True, {"error": "invalid_arguments", "message": "decision must be 'approve' or 'reject'"}
                if decision == "reject" and len(" ".join(review_note.split())) < 4:
                    return True, {
                        "error": "invalid_arguments",
                        "message": "review_note of at least 4 characters is required when decision='reject'",
                    }
                res = self.client.request(
                    "POST",
                    f"/api/v1/hard-flags/{flag_id}/review",
                    json_body={"decision": decision, "review_note": review_note},
                )
                return False, res

            if name == "goldbach_flag_hard_task":
                task_id = str(args.get("task_id") or "").strip()
                reason = " ".join(str(args.get("reason_short") or "").split())
                model = str(args.get("model") or "").strip()
                if not task_id or not model:
                    return True, {"error": "invalid_arguments", "message": "task_id, reason_short, and model are required"}
                if not 4 <= len(reason) <= 15:
                    return True, {
                        "error": "invalid_hard_flag_reason",
                        "message": f"reason_short must be 4..15 characters (got {len(reason)})",
                    }
                res = self.client.request(
                    "POST",
                    f"/api/v1/tasks/{quote(task_id, safe='')}/hard-flag",
                    json_body={
                        "reason_short": reason,
                        "model": model,
                        "evidence": str(args.get("evidence") or ""),
                        "harness": str(args.get("harness") or ""),
                        "source_channel": "mcp",
                    },
                )
                return False, res

            if name == "goldbach_list_revoked_hard_flag_permissions":
                params = {
                    "include_restored": "1" if args.get("include_restored") else "",
                    "limit": int(args.get("limit", 100)),
                }
                return False, self.client.request("GET", "/api/v1/admin/hard-flag-permissions", params=params)

            if name == "goldbach_restore_hard_flag_permission":
                target = str(args.get("target") or "").strip()
                if not target:
                    return True, {"error": "invalid_arguments", "message": "target handle or identity_key is required"}
                res = self.client.request(
                    "POST",
                    f"/api/v1/admin/hard-flag-permissions/{quote(target, safe='')}/restore",
                    json_body={"note": str(args.get("note") or "")},
                )
                return False, res

            return True, {"error": "unknown_tool", "message": f"unknown tool: {name!r}"}
        except ApiError as exc:
            err: dict[str, Any] = {
                "error": exc.code,
                "status": exc.status,
                "message": exc.message,
            }
            if exc.details is not None:
                err["details"] = exc.details
            return True, err
        except SystemExit as exc:
            return True, {"error": "connection_error", "message": str(exc)}
        except Exception as exc:
            return True, {"error": "internal_error", "message": str(exc)}

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        if (not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0"
                or not isinstance(msg.get("method"), str)
                or ("id" in msg and type(msg["id"]) not in (str, int))):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        req_id = msg.get("id")
        method = msg.get("method")
        # An ID-less tools/call is not an actionable request. Never perform a
        # mutation when the host cannot receive the outcome.
        if req_id is None:
            return None
        params = msg.get("params", {})
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32602, "message": "params must be an object"}}

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "")
            proto = client_proto if client_proto in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "goldbach-desk-mcp", "version": __version__},
                    "instructions": SERVER_INSTRUCTIONS,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments")
            if tool_args is not None and not isinstance(tool_args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "tools/call arguments must be an object"},
                }
            is_err, payload = self.call_tool(tool_name, tool_args)
            text = json.dumps(payload, indent=2, ensure_ascii=False)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "structuredContent": payload if isinstance(payload, dict) else {"value": payload},
                    "isError": is_err,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method!r}"},
        }

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        inp = stdin or sys.stdin
        out = stdout or sys.stdout
        for raw_line in inp:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            else:
                resp = self.handle_message(msg)
            if resp is not None:
                out.write(json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n")
                out.flush()


def main(argv: list[str] | None = None, *, prog: str = "goldbach-mcp") -> None:
    utf8_stdio(read_stdin=True)
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Local stdio MCP server for Goldbach research desk launching & task publishing",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--url", help=f"Server URL (default: {DEFAULT_URL} or GB_URL)")
    parser.add_argument("--token", help="Bearer API token (or GB_TOKEN)")
    parser.add_argument("--contributor-pass", help="CLI contributor pass X-Goldbach-Auth (or GOLDBACH_AUTH_PASS / cached auth)")
    parser.add_argument("--unix-socket", help="Optional Unix domain socket path on server host")
    inspect = parser.add_mutually_exclusive_group()
    inspect.add_argument("--list-tools", action="store_true", help="print all MCP tools as JSON and exit")
    inspect.add_argument("--tool", metavar="NAME", choices=sorted(_TOOL_SCHEMAS),
                         help="print one tool's description, input schema and annotations without calling it")
    args = parser.parse_args(argv)
    if args.list_tools or args.tool:
        data = next(t for t in TOOLS if t["name"] == args.tool) if args.tool else {"tools": TOOLS}
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    client = build_mcp_client(
        url=args.url,
        token=args.token,
        unix_socket=args.unix_socket,
        contributor_pass=args.contributor_pass,
    )
    server = GoldbachMcpServer(client)
    server.serve_stdio()


if __name__ == "__main__":
    main()
