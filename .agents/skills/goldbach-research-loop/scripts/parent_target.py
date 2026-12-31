"""Read-only observation of a reviewed, unrestricted public parent."""
from datetime import datetime, timezone
from urllib.parse import quote

from mols_release_gate import compare_task, digest, raw_hash


def inspect_parent(expected, rows):
    """Caller supplies a complete all-status desk and the independently reviewed row."""
    if (expected.get("role") != "target" or expected.get("challenge_only") is not True
            or expected.get("visibility") != "public" or expected.get("depends_on") != []
            or not all(isinstance(expected.get(k), str) and expected[k].strip()
                       for k in ("id", "desk", "route_id", "statement"))):
        raise ValueError("expected a direct public opt-in target without branch prerequisites")
    tid = expected["id"]
    digest = raw_hash(expected["statement"].encode("utf-8"))
    tasks = {r["id"]: r for r in rows}
    if len(tasks) != len(rows) or any(r.get("desk") != expected["desk"] for r in rows):
        raise ValueError("duplicate ID or mixed desks")
    matches = [r["id"] for r in rows if r["id"] != tid and
               (r.get("statement_sha256") == digest or r.get("statement") == expected["statement"])]
    result = dict(id=tid, route_id=expected["route_id"], statement_sha256=digest,
                  state="PARENT_MISSING", platform_status=None)
    if tid in tasks:
        row = tasks[tid]
        compare_task(expected, row)
        status = row.get("status")
        if status not in ("open", "closed", "proved", "refuted") or "statement" not in row:
            raise ValueError("incomplete parent readback")
        state = {"open": "PARENT_OPEN", "closed": "PARENT_CLOSED"}.get(status, "REVIEW_PARENT_RESULT")
        result.update(state=state, platform_status=status)
    if matches:
        result.update(state="REVIEW_EQUIVALENT", other_ids=sorted(matches))
    return result


def routing_observation(desk, rows, report):
    """Report only what /api/v1/tasks can show, never a claim or release verdict."""
    challenges = sorted(key for key, t in rows.items() if t.get("challenge_only") is True)
    unknown = sum(type(t.get("challenge_only")) is not bool for t in rows.values())
    if not report.get("complete") or report.get("summary") or unknown:
        observation = "INCOMPLETE"
    elif not rows:
        observation = "EMPTY_DESK"
    elif not challenges:
        observation = "NO_VISIBLE_CHALLENGE"
    else:
        observation = "VISIBLE_CHALLENGES"
    return {
        "desk": desk, "observed_utc": datetime.now(timezone.utc).isoformat(),
        "observation": observation, "coverage": report, "visible_task_sha256": digest(rows),
        "visible_challenge_ids": challenges, "missing_flag_count": unknown,
        "open_dynamic_targets": sorted(key for key in challenges if rows[key].get("role") == "target"
                                       and rows[key].get("status") == "open"
                                       and rows[key].get("origin") == "dynamic"),
        "public_challenge_metadata_ok": observation == "VISIBLE_CHALLENGES" and unknown == 0,
        "claim_checked": False, "track_b_routing": "UNKNOWN",
        "note": "Metadata alone cannot confirm automatic claim or recommendation behavior. "
                "Request same-desk deployment evidence. Do not claim a task as a test.",
    }


def verify_entry(expected, base, read, rows):
    """Observe public detail, target board and the complete v1 row without claiming."""
    tid, desk = expected["id"], expected["desk"]
    prefix = "/" if desk == "goldbach" else "/problems/" + quote(desk, safe="") + "/"
    key = quote(tid, safe="")
    evidence = {}

    def fetch(path):
        result = read(prefix + "api/" + path)
        evidence[path] = digest(result)
        return result

    def is_target(row):
        return (row.get("id") == tid and row.get("challenge_only") is True
                and row.get("role") == "target")

    detail = fetch("task?lemma=" + key)
    if (not is_target(detail) or detail.get("claims_closed") is not False
            or detail.get("proved") is not False or detail.get("resolved") is not False
            or detail.get("refutation") or detail.get("readiness") != "ready"
            or any(detail.get(k) != expected[k] for k in ("statement", "route_id", "depends_on"))):
        raise ValueError("direct parent detail is missing, changed or unavailable")
    page = fetch("task-page?state=target&lang=zh&limit=20&focus=" + key)
    if not any(is_target(row) for row in page.get("gaps", [])):
        raise ValueError("direct parent absent from public target board")

    matches = [row for row in rows if row.get("id") == tid]
    if (len(matches) != 1 or matches[0].get("desk") != desk or not is_target(matches[0])
            or matches[0].get("status") != "open"):
        raise ValueError("missing, ambiguous or changed parent in the complete v1 desk read")
    evidence["v1_parent"] = digest(matches[0])
    return dict(url=base.rstrip("/") + prefix + "?lang=zh&lemma=" + key + "#roadmap",
                checked_utc=datetime.now(timezone.utc).isoformat(), response_hashes=evidence,
                discovery="public_target_board_and_v1_metadata", claim_checked=False,
                ordinary_claim_excluded="UNKNOWN", ordinary_recommendation_excluded="UNKNOWN")

