"""Offline publication checks for all research desks, including MOLS-ten.

Validate version bindings and review evidence. Mathematical truth, authorship,
prior authorization and deployment behavior still require independent checks.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from desk_response import emit
from mols_workflow import scope_check
from task_contract import validate_row, validate_dependencies, verify_external, check_stub_statement, check_stub_log

CORE = ("scope", "dedupe", "independent_review", "lean", "texts_score", "authorization")
SOURCES = {"desk_all", "across_desks", "locked_and_local", "literature", "batch"}
RELATIONS = {"same", "old_implies_new", "new_implies_old", "partial", "reusable_tool",
             "different", "incomparable"}
BOUND_CONTEXT = ("desk", "id", "route_id", "module", "file", "role", "statement",
                 "depends_on", "imports")
LIMIT = timedelta(hours=24)  # current desk and cross-desk release-window checks


def digest(doc):
    return sha256(json.dumps(doc, ensure_ascii=False, allow_nan=False, sort_keys=True,
                             separators=(",", ":")).encode("utf-8")).hexdigest()


def raw_hash(data):
    return sha256(data).hexdigest()


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field: " + key)
        result[key] = value
    return result


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=unique)


def split(body):
    if isinstance(body, dict) and "tasks" in body:
        rows = body["tasks"]
        desk = body.get("desk")
    else:
        rows = body if isinstance(body, list) else [body]
        desk = None
    if not isinstance(rows, list) or not rows or any(not isinstance(t, dict) for t in rows):
        raise ValueError("expected task object(s)")
    return desk, rows


def is_mols(t, desk):
    def lower(k):
        return str(t.get(k) or "").strip().casefold().replace("\\", "/")
    return (lower("desk") == "mols-ten" or str(desk).casefold() == "mols-ten"
            or lower("id").startswith("l-mols-ten-")
            or lower("route_id").startswith("mols-ten-")
            or lower("module").startswith("conjectures.molsten.")
            or lower("file").startswith("lean/conjectures/molsten/"))


def time_at(text):
    if not isinstance(text, str):
        raise ValueError("timestamp must be ISO 8601 UTC")
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be ISO 8601 UTC")
    return parsed


def present(value):
    return isinstance(value, str) and bool(value.strip())


def request_path(path):
    url = urlsplit(path)
    p = unquote(url.path).strip("/")
    return p in ("tasks", "api/v1/tasks"), parse_qs(url.query).get("dry_run") == ["1"]


def gate_names(t, commit):
    track = ("track_b_open", "track_b_routing") if t.get("role") == "target" else ("track_a_proof",)
    return CORE + track + (("preview",) if commit else ())


def bindings(body, base, t):
    desk, rows = split(body)
    context = {k: t.get(k) for k in BOUND_CONTEXT}
    # Merge and reuse judgments depend on the other goals in this request.
    peer_fields = BOUND_CONTEXT + ("source", "plain_statement", "brief")
    peers = {row["id"]: {k: row.get(k) for k in peer_fields}
             for row in rows if row["id"] != t["id"]}
    comparison = {**context, "source": t.get("source")}
    if peers:
        comparison["peer_goals"] = peers
    address = {"base": base.rstrip("/"), "envelope_desk": desk, "task_id": t["id"]}
    payload = digest(body)
    fields = {
        "scope": context,
        "dedupe": comparison,
        "independent_review": {**comparison, "plain_statement": t.get("plain_statement"),
                               "brief": t.get("brief")},
        "lean": context,
        "texts_score": t,
        "authorization": {"task": t, "envelope": payload},
        "track_a_proof": context,
        "track_b_open": context,
        "track_b_routing": t,
        "preview": payload,
    }
    return {name: digest({"address": address, "inputs": value})
            for name, value in fields.items()}


def badge(check, *fields):
    return all(present(check.get(f)) for f in fields)


def checked_file(d, root):
    if not isinstance(d, dict) or not badge(d, "path", "sha256"):
        raise ValueError("evidence needs path and SHA-256")
    p = root / d["path"]
    data = p.read_bytes()
    if not data or raw_hash(data) != d["sha256"].lower():
        raise ValueError("evidence missing, empty or hash mismatch: " + d["path"])
    return data


def verify_dedupe(data, checked, now):
    if not isinstance(data, dict) or not badge(data, "remaining_work", "judgment"):
        raise ValueError("no mathematical comparison and remaining-work judgment")
    rows = data.get("sources")
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise ValueError("no scoped search records")
    kinds = [r.get("source") for r in rows]
    if any(not present(k) for k in kinds) or len(set(kinds)) != len(kinds) or not SOURCES.issubset(kinds):
        raise ValueError("missing or duplicate required search source")
    for row in rows:
        kind = row["source"]
        if not badge(row, "scope", "version"):
            raise ValueError(kind + ": missing scope/version")
        at = time_at(row.get("checked_at"))
        if at > checked:
            raise ValueError(kind + ": collected after review")
        if kind in {"desk_all", "across_desks"}:
            if row.get("phase") != "pre_release" or row.get("status_filter") != "all" or now - at > LIMIT:
                raise ValueError(kind + ": requires current all-status release check, not an old snapshot")
        failed = row.get("failed_requests")
        if not isinstance(failed, list) or any(not isinstance(x, dict) or not badge(x, "request", "error") for x in failed):
            raise ValueError(kind + ": missing failure log")
        if kind in SOURCES:
            expected, actual = row.get("expected"), row.get("actual")
            if (row.get("outcome") != "COMPLETE" or row.get("pagination_complete") is not True
                    or type(expected) is not int or type(actual) is not int or expected < 0 or actual != expected):
                raise ValueError(kind + ": incomplete required coverage")
            if any(x.get("resolution") != "RETRIED_COMPLETE" or not badge(x, "recovery_evidence")
                   for x in failed):
                raise ValueError(kind + ": unresolved failed request")
        elif (row.get("outcome") != "COMPLETE" or failed) and not badge(row, "nonimpact_reason"):
            raise ValueError(kind + ": supplemental failure needs explicit disposition")
    nearby = data.get("nearby")
    if not isinstance(nearby, list) or any(
            not isinstance(r, dict) or not badge(r, "reference", "comparison", "disposition")
            or r.get("relation") not in RELATIONS for r in nearby):
        raise ValueError("missing or undecided near-neighbor comparisons")


def rejected(doc):
    return (not isinstance(doc, dict) or any(doc.get(k) for k in ("error", "errors", "failed"))
            or any(doc.get(k) is False for k in ("ok", "valid", "success"))
            or doc.get("status") in ("error", "failed", "rejected", "invalid", "cancelled")
            or doc.get("verdict", "accepted") != "accepted")


def compare_task(task, row):
    """Match the frozen public fields. Ignore live points and server-generated fields."""
    if rejected(row) or not isinstance(row.get("metadata", {}), dict):
        raise ValueError("rejected or invalid task row")
    fields = dict(task)
    fields.setdefault("depends_on", [])
    fields["statement_sha256"] = raw_hash(fields.pop("statement").encode("utf-8"))
    meta = row.get("metadata", {})
    if "statement" in row or "statement" in meta:
        fields["statement"] = task["statement"]
    differences = []
    for key, expected in fields.items():
        values = [obj[key] for obj in (row, meta) if key in obj]
        if key == "challenge_only" and expected is False and not values and task.get("role") != "target":
            continue
        if not values or any(type(v) is not type(expected) or v != expected for v in values):
            differences.append(key)
    if differences:
        raise ValueError(task["id"] + " mismatched or missing: " + ", ".join(differences))


def exact_preview(sent, doc):
    if (rejected(doc) or doc.get("dry_run") is not True or doc.get("job_id")
            or "result" in doc or "id" in doc
            or doc.get("status") in ("checking", "pending", "queued", "running")
            or doc.get("state", "completed") != "completed"
            or type(doc.get("validated")) is not int or doc["validated"] != len(sent)
            or not isinstance(doc.get("tasks"), list) or len(doc["tasks"]) != len(sent)):
        raise ValueError("incomplete or unconfirmed preview")
    expected = {t["id"]: t for t in sent}
    for row in doc["tasks"]:
        if not isinstance(row, dict) or not present(row.get("id")) or row["id"] not in expected:
            raise ValueError("unexpected or duplicate preview ID")
        compare_task(expected.pop(row["id"]), row)


def verify_preview(check, evidence, body):
    if check.get("request_sha256") != digest(body):
        raise ValueError("preview belongs to a different request")
    _, sent = split(body)
    docs = []
    for data in evidence:
        try:
            doc = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique)
        except (UnicodeError, ValueError):
            continue
        if isinstance(doc, dict):
            docs.append(doc)
    # Terminal jobs may repeat the normalized rows at top level. Only their
    # result, paired with the original intake below, is admissible.
    candidates = [d for d in docs if not {"id", "state", "job_id", "result"}.intersection(d)]
    for intake in docs:
        job_id = intake.get("job_id")
        if (not present(job_id) or intake.get("status") != "checking"
                or rejected(intake)
                or type(intake.get("count")) is not int or intake["count"] != len(sent)):
            continue
        for job in docs:
            resolved = job.get("result")
            if (job.get("id") == job_id and job.get("state") == "completed" and not rejected(job)
                    and isinstance(resolved, dict) and resolved.get("verdict") == "accepted"
                    and all(item.get("dry_run", True) is True for item in (intake, job, resolved))
                    and (intake.get("dry_run") is True or job.get("dry_run") is True
                         or resolved.get("dry_run") is True)):
                candidates.append({**resolved, "dry_run": True})
    reason = "async needs linked final evidence and dry_run"
    for doc in candidates:
        try:
            exact_preview(sent, doc)
            return
        except ValueError as exc:
            reason = str(exc)
    raise ValueError("no accepted exact preview receipt: " + reason)


def check_one(body, base, task, record, root, commit, now):
    desk, _ = split(body)
    mols = is_mols(task, desk)
    if (not badge(task, "desk", "id", "statement", "route_id", "module", "file", "program", "source")
            or desk not in (None, task["desk"]) or (mols and task["desk"] != "mols-ten")):
        raise ValueError("missing or conflicting desk/route/statement fields")
    if not isinstance(record, dict):
        raise ValueError("missing per-task attestation")
    if (record.get("payload_sha256") != digest(task)
            or record.get("statement_sha256") != raw_hash(task["statement"].encode("utf-8"))):
        raise ValueError("review not bound to exact task payload/frozen statement")
    band = validate_row(task)
    checks = record.get("gates")
    if not isinstance(checks, dict):
        raise ValueError("missing gate attestations")
    wanted = bindings(body, base, task)
    errors = []
    norm = lambda name: name.strip().casefold().lstrip("@")
    authors = record.get("authors")
    if not isinstance(authors, list) or not authors or not all(present(a) and norm(a) for a in authors):
        errors.append("missing authors")
        authors = []
    reviewers = set()
    wave_hash = None
    batch_evidence = set()
    for name in gate_names(task, commit):
        check = checks.get(name)
        try:
            if not isinstance(check, dict) or check.get("status") != "PASS":
                if name == "track_b_routing":
                    raise ValueError("same-desk routing UNKNOWN. Use desk_api.py routing --desk "
                                     + task["desk"] + " for a read-only observation. An empty list cannot verify claims.")
                raise ValueError("missing or FAIL/UNKNOWN")
            if check.get("fingerprint") != wanted[name]:
                raise ValueError("stale input binding")
            if not badge(check, "reviewer", "checked_at", "judgment"):
                raise ValueError("missing named review/time/judgment")
            checked = time_at(check["checked_at"])
            if checked > now:
                raise ValueError("review timestamp is in the future")
            if name in {"independent_review", "dedupe"}:
                reviewer = norm(check["reviewer"])
                if not authors:
                    raise ValueError("cannot confirm reviewer independence without authors")
                if not reviewer or reviewer in {norm(a) for a in authors}:
                    raise ValueError("author cannot sign the non-author gate")
                if reviewer in reviewers:
                    raise ValueError("math and reuse/value reviews require distinct non-authors")
                reviewers.add(reviewer)
            files = check.get("evidence")
            if not isinstance(files, list) or not files:
                raise ValueError("missing evidence")
            content = [checked_file(f, root) for f in files]
            if name == "independent_review":
                granularity = check.get("granularity")
                if (not isinstance(granularity, dict) or granularity.get("decision") != "KEEP"
                        or not badge(granularity, "parent_effect", "why_separate")):
                    raise ValueError("granularity needs KEEP, parent_effect and why_separate")
                if not present(granularity.get("wave_sha256")):
                    raise ValueError("granularity needs the reviewed wave_sha256")
                wave_hash = granularity["wave_sha256"].casefold()
            if name == "dedupe":
                detail = check.get("dedupe")
                verify_dedupe(detail, checked, now)
                retained = {f["sha256"].casefold(): data for f, data in zip(files, content)}
                external = set(task.get("depends_on", [])) - {t["id"] for t in split(body)[1]}
                if external:
                    ref = str(detail.get("dependency_snapshot_sha256", "")).casefold()
                    if ref not in retained:
                        raise ValueError("missing dependency snapshot among dedupe evidence")
                    snapshot = json.loads(retained[ref].decode("utf-8-sig"), object_pairs_hook=unique)
                    verify_external(external, snapshot)
                for row in detail["sources"]:
                    evidence_hashes = row.get("evidence_sha256")
                    if (not isinstance(evidence_hashes, list) or not evidence_hashes
                            or any(not present(h) or h.casefold() not in retained for h in evidence_hashes)):
                        raise ValueError(row["source"] + ": coverage not bound to attached evidence")
                    if row["source"] == "batch":
                        batch_evidence.update(h.casefold() for h in evidence_hashes)
                    for failure in row["failed_requests"]:
                        if failure.get("resolution") == "RETRIED_COMPLETE" and failure["recovery_evidence"].casefold() not in retained:
                            raise ValueError("claimed recovered request lacks bound recovery artifact")
            if name == "scope":
                scope = check.get("scope")
                if mols or (isinstance(scope, dict) and {"evidence_scope", "claim_scope"} & set(scope)):
                    scope_check(scope)
                elif not isinstance(scope, dict) or not badge(scope, "object", "version", "mapping"):
                    raise ValueError("missing object, version or mapping")
            if name == "lean":
                detail = check.get("lean")
                if (not isinstance(detail, dict) or not badge(detail, "toolchain", "dependency_revision", "stub_sha256")
                        or type(detail.get("exit_code")) is not int or detail["exit_code"] != 0
                        or detail.get("extracted_statement_sha256") != record["statement_sha256"]):
                    raise ValueError("locked Lean stub or extracted statement not verified")
                stub = next((data for f, data in zip(files, content)
                             if f["sha256"].casefold() == detail["stub_sha256"].casefold()), None)
                if stub is None:
                    raise ValueError("missing locked Lean stub among attached evidence")
                count = check_stub_statement(task, stub)
                for field, expected in (("errors", 0), ("warnings", count)):
                    if field in detail and (type(detail[field]) is not int or detail[field] != expected):
                        raise ValueError(f"expected {field}={expected} for this Lean file")
                check_stub_log(content, detail["stub_sha256"].casefold(), count)
            if name == "texts_score":
                score = task.get("points_base")
                detail = check.get("text_score")
                if (not isinstance(detail, dict) or not badge(detail, "band", "rubric_revision")
                        or type(detail.get("hard_errors")) is not int or detail["hard_errors"] != 0
                        or type(detail.get("points_base")) is not int or detail["points_base"] != score
                        or detail["band"] != band):
                    raise ValueError("bilingual text/rubric binding incomplete")
            if name == "track_b_routing":
                routing = check.get("routing")
                if (not isinstance(routing, dict) or routing.get("desk") != task["desk"]
                        or routing.get("cohort") != "dynamic"
                        or not badge(routing, "contract_revision")
                        or any(routing.get(k) != "PASS" for k in ROUTING_CHECKS)):
                    raise ValueError("same-desk dynamic research pool behavior not proved")
            if name == "authorization":
                authorization = check.get("authorization")
                action = "commit" if commit else "preview"
                if (not isinstance(authorization, dict) or not badge(authorization, "reference")
                        or not isinstance(authorization.get("actions"), list)
                        or action not in authorization["actions"]):
                    raise ValueError("approved action not recorded")
            if name == "preview":
                verify_preview(check, content, body)
        except (OSError, ValueError, TypeError) as e:
            errors.append(name + ": " + str(e))
    if wave_hash and wave_hash not in batch_evidence:
        errors.append("independent_review: wave_sha256 not bound to batch comparison evidence")
    return errors


def issues(body, base, commit, review_path=None, now=None, *, all_desks=False):
    """Legacy MOLS-only diagnostics by default. CLI and both clients check every row."""
    desk, tasks = split(body)
    targets = tasks if all_desks else [t for t in tasks if is_mols(t, desk)]
    if not targets:
        return {}
    if isinstance(body, dict) and "tasks" in body and set(body) - {"desk", "tasks"}:
        return {str(t.get("id")): ["unreviewed task-envelope fields"] for t in targets}
    now = now or datetime.now(timezone.utc)
    location = review_path if review_path is not None else os.environ.get("GOLDBACH_RELEASE_REVIEW")
    if not location:
        return {str(t.get("id")): ["GOLDBACH_RELEASE_REVIEW is required"] for t in targets}
    path = Path(location)
    try:
        doc = load(path)
        schema = "mols-release-v1" if any(is_mols(t, desk) for t in targets) else "research-release-v1"
        if (not isinstance(doc, dict) or doc.get("schema") != schema
                or doc.get("base") != base.rstrip("/") or not isinstance(doc.get("tasks"), dict)):
            raise ValueError("wrong release schema/site; requires exact target host")
    except (OSError, ValueError) as e:
        return {str(t.get("id")): [str(e)] for t in targets}
    result = {}
    ids = [t.get("id") for t in tasks]
    for t in targets:
        key = str(t.get("id"))
        try:
            if ids.count(t.get("id")) != 1:
                raise ValueError("duplicate candidate id")
            errors = check_one(body, base, t, doc["tasks"].get(key), path.parent, commit, now)
        except (ValueError, TypeError, KeyError) as e:
            errors = [str(e)]
        if errors:
            result[key] = errors
    if all_desks and not result:
        try:
            validate_dependencies(tasks)
        except ValueError as exc:
            result["batch"] = [str(exc)]
    return result


def enforce(body, base, commit, review_path=None):
    bad = issues(body, base, commit, review_path, all_desks=True)
    if bad:
        raise ValueError("Release blocked (no task request sent): " + json.dumps(bad, ensure_ascii=False))


ROUTING_CHECKS = ("research_opt_in", "ordinary_recommendation_excluded",
                  "ordinary_claim_excluded", "dynamic_creation_supported")


def _gate_scaffold(gate_name, task, desk, body, batch_ids):
    if gate_name == "scope":
        if is_mols(task, desk):
            return {"scope": {"object": "", "version": "", "mapping": "",
                              "evidence_scope": "UNKNOWN", "claim_scope": "UNKNOWN", "outcome": "UNKNOWN"}}
        return {"scope": {"object": "", "version": "", "mapping": ""}}
    if gate_name == "dedupe":
        external = set(task.get("depends_on", [])) - batch_ids
        dedupe_body = {
            "remaining_work": "",
            "judgment": "",
            "nearby": [],
            "sources": [
                {
                    "source": src,
                    "scope": "",
                    "version": "",
                    "checked_at": "",
                    "expected": 0,
                    "actual": 0,
                    "pagination_complete": False,
                    "outcome": "UNKNOWN",
                    "evidence_sha256": [],
                    "failed_requests": [],
                    **({"phase": "pre_release", "status_filter": "all"}
                       if src in ("desk_all", "across_desks") else {}),
                }
                for src in sorted(SOURCES)
            ],
        }
        if external:
            dedupe_body["dependency_snapshot_sha256"] = ""
        return {"dedupe": dedupe_body}
    if gate_name == "independent_review":
        return {"granularity": {"decision": "UNKNOWN", "parent_effect": "",
                                "why_separate": "", "wave_sha256": ""}}
    if gate_name == "lean":
        return {"lean": {
            "toolchain": "",
            "dependency_revision": "",
            "stub_sha256": "",
            "exit_code": None,
            "extracted_statement_sha256": raw_hash(task["statement"].encode("utf-8")),
        }}
    if gate_name == "texts_score":
        return {"text_score": {
            "band": "",
            "rubric_revision": "",
            "hard_errors": None,
            "points_base": task.get("points_base"),
        }}
    if gate_name == "authorization":
        return {"authorization": {"reference": "", "actions": []}}
    if gate_name == "preview":
        return {"request_sha256": digest(body)}
    if gate_name == "track_b_routing":
        return {"routing": {"desk": task.get("desk", desk), "cohort": "dynamic",
                            "contract_revision": "", **dict.fromkeys(ROUTING_CHECKS, "UNKNOWN")}}
    return {}


def skeleton(body, base):
    desk, rows = split(body)
    validate_dependencies(rows)
    batch_ids = {t["id"] for t in rows}
    schema = "mols-release-v1" if any(is_mols(t, desk) for t in rows) else "research-release-v1"
    return {"schema": schema, "base": base.rstrip("/"), "tasks": {
        t["id"]: {"authors": [], "payload_sha256": digest(t),
                  "statement_sha256": raw_hash(t["statement"].encode("utf-8")),
                  "gates": {k: {"status": "UNKNOWN", "fingerprint": v, "reviewer": "", "checked_at": "",
                                "judgment": "", "evidence": [],
                                **_gate_scaffold(k, t, desk, body, batch_ids)}
                            for k, v in bindings(body, base, t).items() if k in gate_names(t, True)}}
        for t in rows}}


if __name__ == "__main__":
    from desk_response import utf8_output

    utf8_output()
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("template", "preview", "commit"))
    parser.add_argument("payload")
    parser.add_argument("--base", default=os.environ.get("GOLDBACH_BASE") or "https://www.goldbach.tech")
    parser.add_argument("--out", help="save a new UTF-8 JSON file")
    parser.add_argument("--review")
    args = parser.parse_args()
    raw = load(args.payload)
    if args.action == "template":
        emit(json.dumps(skeleton(raw, args.base), ensure_ascii=False, indent=2), args.out)
    else:
        blocked = issues(raw, args.base, args.action == "commit", args.review, all_desks=True)
        emit(json.dumps({"status": "HOLD" if blocked else "PASS", "blocked": blocked},
                        ensure_ascii=False, indent=2), args.out)
        raise SystemExit(1 if blocked else 0)
