import argparse
from contextlib import contextmanager
import os
import tempfile
import json
import pathlib
import sys
import time
import urllib.error
import urllib.request

from desk_auth import reader_headers, retry_delay
from desk_response import read_text
from mols_workflow import register, transition, TERMINAL
from mols_release_gate import checked_file, split, time_at, unique
from parent_target import inspect_parent, verify_entry


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect())


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _redact_error(value):
    """Mask both process credentials after JSON decoding, including escaped text."""
    credentials = {os.environ.get(name, "").strip() for name in ("GOLDBACH_TOKEN", "GOLDBACH_AUTH_PASS")}
    credentials.discard("")
    if isinstance(value, Exception):
        value = repr(value)
        # The surrounding message can force repr() to escape an apostrophe
        # even when repr(secret) alone would use double quotes.
        escaped = {repr(secret)[1:-1] for secret in credentials}
        credentials.update(escaped)
        credentials.update(text.replace("'", "\\'") for text in escaped)
    secrets = sorted(credentials, key=len, reverse=True)

    def scrub(item):
        if isinstance(item, dict):
            return {scrub(key): scrub(val) for key, val in item.items()}
        if isinstance(item, list):
            return [scrub(val) for val in item]
        if isinstance(item, str):
            for secret in secrets:
                item = item.replace(secret, "[redacted]")
        return item

    return scrub(value) if secrets else value


def http_get_json(base_url: str, path: str, retries: int = 5) -> tuple[int, dict]:
    url = base_url.rstrip("/") + path
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": "goldbach-desk-watch/1.0 (read-only)",
    }
    headers.update(reader_headers(base_url, path))
    delay = 5.0
    for attempt in range(retries):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with OPENER.open(req, timeout=45) as resp:
                raw = read_text(resp)
                return resp.status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            with e:
                raw = read_text(e)
            if e.code in (429, 502, 503, 504) and attempt + 1 < retries:
                pause = retry_delay(e.headers, delay)
                print(f"[watch] HTTP {e.code} on {path}; sleeping {pause:.1f}s (retry {attempt + 2}/{retries})",
                      file=sys.stderr, flush=True)
                time.sleep(pause)
                delay *= 2
                continue
            try:
                parsed = json.loads(raw) if raw.strip() else {"raw": raw}
            except Exception:
                parsed = {"raw": raw}
            return e.code, _redact_error(parsed)
        except Exception as e:
            if attempt + 1 < retries:
                print(f"[watch] transport error on {path}; sleeping {delay:.1f}s (retry {attempt + 2}/{retries})",
                      file=sys.stderr, flush=True)
                time.sleep(delay)
                delay *= 2
                continue
            return -1, {"error": _redact_error(e)}
    return -1, {"error": "retries_exhausted"}


def fetch_all_desk_tasks(base_url: str, slug: str) -> tuple[int, list[dict]]:
    all_tasks, seen = [], set()
    limit, offset, expected = 50, 0, None
    while True:
        code, data = http_get_json(
            base_url, f"/api/v1/tasks?desk={slug}&status=all&limit={limit}&offset={offset}"
        )
        if code != 200:
            return code, []
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
            return -2, []
        total, batch = data.get("total"), data["tasks"]
        if type(total) is not int or total < 0 or (expected is not None and total != expected):
            return -2, []
        expected = total
        if data.get("offset", offset) != offset:
            return -2, []
        for item in batch:
            tid = item.get("id") if isinstance(item, dict) else None
            if (not isinstance(tid, str) or not tid or tid in seen
                    or item.get("desk", slug) != slug):
                return -2, []
            seen.add(tid)
            all_tasks.append(item)
        if len(all_tasks) == total:
            return 200, all_tasks
        if not batch or len(all_tasks) > total:
            return -2, []
        offset += len(batch)
        time.sleep(0.8)


def compact_task_map(tasks: list[dict]) -> dict[str, dict]:
    out = {}
    for t in tasks:
        tid = t.get("id")
        if not tid:
            continue
        out[tid] = {
            "status": t.get("status"),
            "role": t.get("role"),
            "route_id": t.get("route_id"),
            "points_base": t.get("points_base"),
            "points": t.get("points"),
            "canonical_submission_id": t.get("canonical_submission_id"),
            "statement_sha256": t.get("statement_sha256"),
            "resolved_sha256": t.get("resolved_sha256"),
            "updated_at": t.get("updated_at"),
            "author": t.get("author") or t.get("prover") or t.get("solver"),
        }
    return out


def load_initial_desk_state(desk_cfg: dict, directory=pathlib.Path(".")) -> dict:
    snap = desk_cfg.get("baseline_snapshot")
    if snap:
        snap_path = directory / snap
        doc = json.loads(snap_path.read_text(encoding="utf-8-sig"))
        tasks = doc.get("tasks", doc) if isinstance(doc, dict) else doc
        if isinstance(tasks, dict):
            tasks = [dict(row, id=tid) if isinstance(row, dict) and row.get("id", tid) == tid
                     else None for tid, row in tasks.items()]
        if not isinstance(tasks, list) or any(not isinstance(t, dict) or not t.get("status") for t in tasks):
            raise ValueError("invalid baseline tasks")
        compact = compact_task_map(tasks)
        if len(compact) != len(tasks):
            raise ValueError("empty or duplicate baseline id")
        return {"seeded_from": str(snap_path), "tasks": compact, "triggered_milestones": []}
    return {
        "seeded_from": None,
        "tasks": {},
        "triggered_milestones": [],
    }


def evaluate_desk(base_url: str, desk_cfg: dict, prev_desk_state: dict,
                  directory=pathlib.Path(".")) -> tuple[dict, dict, list[dict]]:
    slug = desk_cfg["slug"]
    code_desk, desk_doc = http_get_json(base_url, f"/api/v1/desks/{slug}")
    if code_desk != 200:
        raise RuntimeError(f"GET /api/v1/desks/{slug} failed: HTTP {code_desk} {desk_doc}")
    time.sleep(2.5)
    code_tasks, live_tasks = fetch_all_desk_tasks(base_url, slug)
    if code_tasks != 200:
        hint = (" Check GOLDBACH_BASE against base_url, and set GOLDBACH_TOKEN or GOLDBACH_AUTH_PASS."
                if code_tasks in (401, 403) else "")
        raise RuntimeError(f"GET /api/v1/tasks?desk={slug} failed: HTTP {code_tasks}.{hint}")

    curr_map = compact_task_map(live_tasks)
    prev_map = prev_desk_state.get("tasks", {})
    initialized = bool(prev_map or prev_desk_state.get("seeded_from") or prev_desk_state.get("last_checked_utc"))
    prior_milestones = set(prev_desk_state.get("triggered_milestones", []))

    track_b_set, watched = set(), set()
    for r in desk_cfg.get("watched_routes", []):
        track_b_set.update(r.get("track_b_ids", []))
        watched.update(r.get("track_a_ids", []))
    watched.update(track_b_set)
    parent = None
    if "parent_target" in desk_cfg:
        data = checked_file(desk_cfg["parent_target"], directory)
        owner, targets = split(json.loads(data, object_pairs_hook=unique))
        if owner not in (None, slug) or len(targets) != 1 or targets[0].get("desk") != slug:
            raise ValueError("expected exactly one reviewed parent on the watched desk")
        parent = inspect_parent(targets[0], live_tasks)
        if parent["id"] in watched:
            raise ValueError("count the direct parent separately from branch tasks")
        watched.add(parent["id"])
        if parent["state"] == "PARENT_OPEN":
            prior = prev_desk_state.get("parent_target") or {}
            if (prior.get("entry") or {}).get("discovery") and all(prior.get(k) == value for k, value in parent.items()):
                parent["entry"] = prior["entry"]
            else:
                def public_read(path):
                    code, data = http_get_json(base_url, path)
                    if code != 200:
                        raise RuntimeError(f"parent discovery failed: HTTP {code} on {path}")
                    return data
                parent["entry"] = verify_entry(targets[0], base_url, public_read, live_tasks)
    elif prev_desk_state.get("parent_target"):
        raise ValueError("parent binding removed from an already monitored desk")

    newly_proved = []
    newly_refuted = []
    newly_closed = []
    other_changes = []
    newly_added = []
    # Existing acknowledgement and new input state share this desk's state file.
    entries = prev_desk_state.get("reintegrations", {})
    changed_versions = set()
    for tid, curr in curr_map.items():
        prev = prev_map.get(tid, {})
        if curr["status"] not in ("proved", "refuted") or (not initialized and tid not in watched):
            continue
        if not curr.get("statement_sha256"):
            raise ValueError(f"terminal task {tid} lacks a statement hash; keep the prior baseline")
        first_parent_review = (parent is not None and tid == parent["id"]
                               and (prev_desk_state.get("parent_target") or {}).get("id") != tid)
        changed = (first_parent_review or prev.get("status") != curr["status"]
                   or (prev.get("statement_sha256")
                       and prev["statement_sha256"] != curr["statement_sha256"])
                   or any(prev.get(f) and curr.get(f) and prev[f] != curr[f]
                          for f in ("canonical_submission_id", "resolved_sha256")))
        # A newly exposed hash enriches an already-pending event but does not
        # create fresh community work from a compact baseline of known proofs.
        awaiting_identity = any(
            e.get("task_id") == tid and e.get("statement_sha256") == curr["statement_sha256"]
            and e.get("status") == "pending" and not e.get("evidence_sha256")
            and (not e.get("canonical_submission_id")
                 or e["canonical_submission_id"] == curr.get("canonical_submission_id"))
            for e in entries.values()
        )
        if changed or awaiting_identity:
            key = register(entries, {
                "task_id": tid, "kind": "proof" if curr["status"] == "proved" else "refutation",
                "statement_sha256": curr["statement_sha256"],
                "canonical_submission_id": curr.get("canonical_submission_id"),
                "evidence_sha256": curr.get("resolved_sha256") if curr["status"] == "proved" else None,
                "source": base_url.rstrip("/") + "/api/v1/tasks/" + tid,
                "route_id": curr.get("route_id"), "platform_status": curr["status"],
            }, utc_now())
            if first_parent_review or (changed and entries[key]["status"] not in TERMINAL):
                changed_versions.add(tid)

    for tid, curr in curr_map.items():
        prev = prev_map.get(tid)
        if prev is None:
            newly_added.append({"id": tid, **curr})
            if tid not in changed_versions:
                continue
            prev = {}
        if curr["status"] != prev.get("status") or tid in changed_versions:
            rec = {
                "id": tid,
                "is_track_b": tid in track_b_set or curr.get("role") == "target",
                "old_status": prev.get("status"),
                "new_status": curr["status"],
                "route_id": curr.get("route_id"),
                "role": curr.get("role"),
                "points_base": curr.get("points_base"),
                "canonical_submission_id": curr.get("canonical_submission_id"),
                "author": curr.get("author"),
                "updated_at": curr.get("updated_at"),
                "statement_sha256": curr.get("statement_sha256"),
                "resolved_sha256": curr.get("resolved_sha256"),
            }
            if curr["status"] == "proved":
                newly_proved.append(rec)
            elif curr["status"] == "refuted":
                newly_refuted.append(rec)
            elif curr["status"] == "closed":
                newly_closed.append(rec)
            else:
                other_changes.append(rec)

    triggers = []
    new_milestones = set(prior_milestones)
    if parent and parent["state"] in ("PARENT_MISSING", "PARENT_CLOSED", "REVIEW_EQUIVALENT"):
        triggers.append(dict(priority="P1", type=parent["state"], desk=slug,
                             task_id=parent["id"], route_id=parent["route_id"],
                             action="REVIEW_PARENT_ENTRY", playbook=desk_cfg.get("playbook_path", "")))

    def milestone(kind, rec):
        return json.dumps([slug, kind, rec["id"], rec["statement_sha256"],
                           rec["canonical_submission_id"], rec["resolved_sha256"]], separators=(",", ":"))

    # P0: Track B or any watched task refuted
    for rec in newly_refuted:
        mkey = milestone("parent_refuted" if parent and rec["id"] == parent["id"] else "refuted", rec)
        if mkey not in prior_milestones:
            triggers.append({
                "priority": "P0",
                "type": "TRACK_B_REFUTED" if rec["is_track_b"] else "TASK_REFUTED",
                "desk": slug,
                "task_id": rec["id"],
                "route_id": rec["route_id"],
                "canonical_submission_id": rec["canonical_submission_id"],
                "action": "REVIEW_COUNTEREXAMPLE_SCOPE_AND_EVIDENCE",
                "playbook": desk_cfg.get("playbook_path", ""),
            })
            new_milestones.add(mkey)

    # P1: Track B open target proved
    for rec in newly_proved:
        if rec["is_track_b"]:
            mkey = milestone("parent_proved" if parent and rec["id"] == parent["id"] else "track_b_proved", rec)
            if mkey not in prior_milestones:
                triggers.append({
                    "priority": "P1",
                    "type": "TRACK_B_PROVED",
                    "desk": slug,
                    "task_id": rec["id"],
                    "route_id": rec["route_id"],
                    "canonical_submission_id": rec["canonical_submission_id"],
                    "action": "REVIEW_SINGLE_RESULT_THEN_REINTEGRATE_IF_APPLICABLE",
                    "playbook": desk_cfg.get("playbook_path", ""),
                })
                new_milestones.add(mkey)

    # P2: Watched route Track A completely proved
    route_summaries = []
    for r in desk_cfg.get("watched_routes", []):
        rid = r["route_id"]
        a_ids = r.get("track_a_ids", [])
        b_ids = r.get("track_b_ids", [])
        a_proved = [tid for tid in a_ids if (curr_map.get(tid) or {}).get("status") == "proved"]
        a_open = [tid for tid in a_ids if (curr_map.get(tid) or {}).get("status") == "open"]
        b_proved = [tid for tid in b_ids if (curr_map.get(tid) or {}).get("status") == "proved"]
        b_refuted = [tid for tid in b_ids if (curr_map.get(tid) or {}).get("status") == "refuted"]
        b_open = [tid for tid in b_ids if (curr_map.get(tid) or {}).get("status") == "open"]

        route_summaries.append({
            "route_id": rid,
            "track_a_proved": len(a_proved),
            "track_a_total": len(a_ids),
            "track_a_open": len(a_open),
            "track_b_proved": len(b_proved),
            "track_b_refuted": len(b_refuted),
            "track_b_open": len(b_open),
            "track_b_total": len(b_ids),
        })

        if len(a_ids) > 0 and len(a_proved) == len(a_ids):
            sorted_ids = sorted(set(a_ids))
            legacy = f"{slug}:route_track_a_cleared:{rid}"
            # Key per-route Track A clearance by (desk, route_id, task_set) only,
            # never desk-level active_wave, so adding a newer wave does not re-fire
            # already-cleared historical routes.
            mkey = json.dumps([slug, "cleared", rid, sorted_ids], separators=(",", ":"))
            migrated = False
            for old_key in list(new_milestones):
                if old_key == legacy:
                    new_milestones.discard(old_key)
                    migrated = True
                    continue
                if old_key.startswith("["):
                    try:
                        parsed_key = json.loads(old_key)
                    except ValueError:
                        continue
                    if (isinstance(parsed_key, list) and len(parsed_key) == 5
                            and parsed_key[0] == slug and parsed_key[1] == "cleared"
                            and parsed_key[2] == rid and parsed_key[4] == sorted_ids):
                        new_milestones.discard(old_key)
                        migrated = True
            if migrated and all(prev_map.get(t, {}).get("status") == "proved" for t in a_ids):
                new_milestones.add(mkey)
            if mkey not in new_milestones:
                triggers.append({
                    "priority": "P2",
                    "type": "ROUTE_TRACK_A_CLEARED",
                    "desk": slug,
                    "route_id": rid,
                    "proved_count": len(a_proved),
                    "action": "REVIEW_ROUTE_WITHOUT_AUTOMATIC_RELEASE",
                    "playbook": desk_cfg.get("playbook_path", ""),
                })
                new_milestones.add(mkey)

    # P3: Incremental community progress (below full wave threshold)
    if newly_proved or newly_closed or other_changes or newly_added:
        has_higher = any(t["desk"] == slug and t["priority"] in ("P0", "P1", "P2") for t in triggers)
        if not has_higher:
            triggers.append({
                "priority": "P3",
                "type": "INCREMENTAL_PROGRESS",
                "desk": slug,
                "newly_proved_count": len(newly_proved),
                "newly_closed_count": len(newly_closed),
                "other_changes_count": len(other_changes),
                "newly_added_count": len(newly_added),
                "action": "REVIEW_SINGLE_RESULT_WITHOUT_WAITING_FOR_WAVE",
                "playbook": desk_cfg.get("playbook_path", ""),
            })

    summary = {
        "slug": slug,
        "parent_name": desk_cfg.get("parent_name", slug),
        "active_wave": desk_cfg.get("active_wave", "current"),
        "total_tasks": desk_doc.get("total_tasks", len(curr_map)),
        "proved_tasks": desk_doc.get("proved_tasks", sum(1 for v in curr_map.values() if v["status"] == "proved")),
        "open_tasks": desk_doc.get("open_tasks", sum(1 for v in curr_map.values() if v["status"] == "open")),
        "routes_count": len(desk_doc.get("routes") or []),
        "newly_proved": newly_proved,
        "newly_refuted": newly_refuted,
        "newly_closed": newly_closed,
        "other_changes": other_changes,
        "newly_added": newly_added,
        "pending_reintegration": [{"key": k, **v} for k, v in entries.items()
                                  if v["status"] not in TERMINAL],
        "watched_routes": route_summaries,
        "playbook_path": desk_cfg.get("playbook_path", ""),
    }

    next_desk_state = {
        "seeded_from": prev_desk_state.get("seeded_from"),
        "last_checked_utc": utc_now(),
        "tasks": curr_map,
        "triggered_milestones": sorted(new_milestones),
        "reintegrations": entries,
    }
    if parent:
        summary["parent_target"] = next_desk_state["parent_target"] = parent
        for event in triggers:
            if event.get("task_id") == parent["id"] and event["type"] in ("TRACK_B_PROVED", "TRACK_B_REFUTED"):
                event["type"] = event["type"].replace("TRACK_B_", "PARENT_")
                event["action"] = "INDEPENDENTLY_VERIFY_FULL_PARENT"
    return summary, next_desk_state, triggers


def determine_overall_action(triggers: list[dict]) -> str:
    priorities = {t["priority"] for t in triggers}
    if "P0" in priorities:
        return "VERIFY_REFUTATION"
    if any(t.get("action") == "REVIEW_PARENT_ENTRY" for t in triggers):
        return "REVIEW_PARENT_ENTRY"
    if any(t.get("action") == "INDEPENDENTLY_VERIFY_FULL_PARENT" for t in triggers):
        return "INDEPENDENTLY_VERIFY_FULL_PARENT"
    if "P1" in priorities or "P2" in priorities:
        return "REVIEW_RESULTS_AND_REASSESS_OBLIGATIONS"
    if "P3" in priorities:
        return "REVIEW_INCREMENTAL_PROGRESS"
    return "NONE"


def render_markdown(report: dict) -> str:
    reint_action = report.get("reintegration_action", report["overall_action"])
    lines = [
        "# Goldbach Desk Watch — Latest Community Progress Report",
        "",
        f"- **Checked (UTC)**: `{report['checked_utc']}`",
        f"- **Reintegration Action**: **`{reint_action}`**",
        f"- **Overall Action (legacy compat)**: **`{report['overall_action']}`**",
        f"- **Triggers Fired**: `{len(report['triggers'])}` (`P0={report['counts']['P0']}, P1={report['counts']['P1']}, P2={report['counts']['P2']}, P3={report['counts']['P3']}`)",
        "",
        "## Watched Desks Summary",
        "",
        "| Desk | Wave | Total | Proved | Open | New Proved | New Refuted | Watched Route Progress (Track A / Track B) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for d in report["desks"]:
        rparts = []
        if d.get("parent_target"):
            parent = d["parent_target"]
            rparts.append(f"Parent `{parent['id']}` · `{parent['state']}`")
            if parent.get("entry"):
                rparts.append(f"[Open parent]({parent['entry']['url']}) · checked {parent['entry']['checked_utc']}")
        for r in d["watched_routes"]:
            rparts.append(
                f"`{r['route_id']}`: A `{r['track_a_proved']}/{r['track_a_total']}`, "
                f"B `{r['track_b_proved']}/{r['track_b_total']}` (refuted `{r['track_b_refuted']}`)"
            )
        rtext = "<br/>".join(rparts) if rparts else "—"
        lines.append(
            f"| `{d['slug']}` | `{d['active_wave']}` | {d['total_tasks']} | {d['proved_tasks']} | "
            f"{d['open_tasks']} | **{len(d['newly_proved'])}** | **{len(d['newly_refuted'])}** | {rtext} |"
        )

    lines.append("")
    lines.append("## Triggered Events & Next Actions")
    lines.append("")
    if not report["triggers"]:
        if reint_action != "NONE":
            lines.append(
                f"- No new status transitions since previous baseline, but pending reintegration remains (`reintegration_action = {reint_action}`, legacy `overall_action = {report['overall_action']}`)."
            )
        else:
            lines.append("- No status transitions since previous baseline (`reintegration_action = NONE`).")
    else:
        for t in report["triggers"]:
            lines.append(
                f"- **[{t['priority']}] `{t['type']}`** on `{t['desk']}` "
                f"(route=`{t.get('route_id', '-')}`, task=`{t.get('task_id', '-')}`) → `{t['action']}` "
                f"(playbook: `{t['playbook']}`)"
            )

    for d in report["desks"]:
        if d["newly_proved"] or d["newly_refuted"] or d["newly_added"]:
            lines.append("")
            lines.append(f"### Detailed Transitions on `{d['slug']}`")
            for rec in d["newly_refuted"]:
                lines.append(
                    f"- **REFUTED** `{rec['id']}` (`role={rec['role']}`, `sub={rec['canonical_submission_id']}`, `updated={rec['updated_at']}`)"
                )
            for rec in d["newly_proved"]:
                lines.append(
                    f"- **PROVED** `{rec['id']}` (`role={rec['role']}`, `pts_base={rec['points_base']}`, `sub={rec['canonical_submission_id']}`, `updated={rec['updated_at']}`)"
                )
            for rec in d["newly_added"]:
                lines.append(
                    f"- **NEW_TASK_SEEN** `{rec['id']}` (`status={rec['status']}`, `role={rec['role']}`, `pts_base={rec['points_base']}`)"
                )

    pending = [(d["slug"], e) for d in report["desks"] for e in d["pending_reintegration"]]
    if pending:
        lines += ["", "## Pending Reintegration (not mathematical acceptance)"]
        for slug, e in pending:
            lines.append(f"- {slug}/{e['task_id']} {e['kind']} {e['status']}: key {e['key']}")
    lines.append("")
    return "\n".join(lines)


@contextmanager
def state_lock(state_path):
    # A process exit releases the OS lock, even if an update was interrupted.
    with state_path.with_suffix(".lock").open("a+b") as f:
        f.seek(0, 2)
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def atomic_text(path, text):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8", newline="\n") as f:
        try:
            name = pathlib.Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            pathlib.Path(f.name).unlink(missing_ok=True)
            raise
    try:
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


def atomic_json(path, data):
    atomic_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def local_reintegration(state_path, state, request):
    desk = request["desk"]
    entries = state.setdefault("desks", {}).setdefault(desk, {}).setdefault("reintegrations", {})
    action = request.get("action")
    if action == "register":
        return {"key": register(entries, request["evidence"], utc_now()), "net_new": 0}
    if action == "transition":
        update = request["update"]
        checked_file({"path": update.get("record"), "sha256": update.get("record_sha256")}, state_path.parent)
        if update.get("status") == "reintegrated" and entries[request["key"]]["status"] == "verified":
            history = entries[request["key"]].get("history", [])
            if not history or not history[-1].get("record_sha256"):
                raise ValueError("reverify the same evidence to bind the legacy review record")
            prior = history[-1]
            checked_file({"path": prior["record"], "sha256": prior["record_sha256"]}, state_path.parent)
        if time_at(update.get("checked_at")) > time_at(utc_now()):
            raise ValueError("review date is in the future")
        return {"key": request["key"], "net_new": transition(entries, request["key"], update, utc_now())}
    raise ValueError("expected register or transition")


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only Goldbach desk progress watcher for two-track iterative waves")
    ap.add_argument("--config", required=True, help="Path to watch-config.json")
    ap.add_argument("--dry-run", action="store_true", help="Inspect without updating watch-state.json or watch-history.jsonl")
    ops = ap.add_mutually_exclusive_group()
    ops.add_argument("--pending", action="store_true", help="List pending local reintegration; no network")
    ops.add_argument("--reintegrate", help="Apply a local record JSON to existing watch-state; no network")
    ap.add_argument("--desk", help="Filter --pending output to one desk slug")
    ap.add_argument("--include-retired", action="store_true",
                    help="Include desks present in watch-state.json but removed from active cfg['desks'] in --pending")
    ap.add_argument("--summary", action="store_true",
                    help="Compact per-desk pending counts instead of full entries (with --pending)")
    args = ap.parse_args()
    if args.dry_run and args.reintegrate:
        ap.error("--dry-run does not allow updating reintegration")
    if (args.desk or args.include_retired or args.summary) and not args.pending:
        ap.error("--desk, --include-retired, and --summary require --pending")

    cfg_path = pathlib.Path(args.config)
    watch_dir = cfg_path.parent
    state_path = watch_dir / "watch-state.json"
    report_md_path = watch_dir / "LATEST-WATCH-REPORT.md"
    report_json_path = watch_dir / "latest-watch-result.json"
    history_path = watch_dir / "watch-history.jsonl"

    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    base_url = cfg.get("base_url", "https://www.goldbach.tech")

    def state_bytes():
        return state_path.read_bytes() if state_path.exists() else b""

    if args.reintegrate:
        request = json.loads(pathlib.Path(args.reintegrate).read_text(encoding="utf-8-sig"))
        if request.get("desk") not in {d["slug"] for d in cfg.get("desks", [])}:
            raise ValueError("desk is not in watch config")
        with state_lock(state_path):
            raw = state_bytes()
            state = json.loads(raw) if raw else {"schema_version": 1, "desks": {}}
            result = local_reintegration(state_path, state, request)
            atomic_json(state_path, state)
        print(json.dumps(result, ensure_ascii=False))
        return 0

    start_state = state_bytes()
    state = json.loads(start_state) if start_state else {"schema_version": 1, "desks": {}}
    if args.pending:
        configured_slugs = [d["slug"] for d in cfg.get("desks", [])]
        configured_set = set(configured_slugs)
        state_desks = state.get("desks", {})
        if args.include_retired:
            slugs = list(state_desks.keys())
        else:
            slugs = [s for s in state_desks if s in configured_set]
        if args.desk:
            slugs = [s for s in slugs if s == args.desk]
        pending_map = {
            slug: {k: v for k, v in state_desks[slug].get("reintegrations", {}).items()
                   if v["status"] not in TERMINAL}
            for slug in slugs
        }
        if args.summary:
            print(json.dumps({slug: len(items) for slug, items in pending_map.items()},
                             ensure_ascii=False, indent=2))
        else:
            print(json.dumps(pending_map, ensure_ascii=False, indent=2))
        return 0

    next_state = {"schema_version": 1, "last_run_utc": utc_now(), "desks": dict(state.get("desks", {}))}
    desk_summaries = []
    all_triggers = []

    active_desks = cfg.get("desks", [])
    for i, desk_cfg in enumerate(active_desks):
        if i > 0:
            time.sleep(2.5)
        slug = desk_cfg["slug"]
        print(f"[watch] ({i + 1}/{len(active_desks)}) polling {slug}...", file=sys.stderr, flush=True)
        prev_desk_state = state.get("desks", {}).get(slug)
        if prev_desk_state is None or "tasks" not in prev_desk_state:
            prev_desk_state = {**load_initial_desk_state(desk_cfg, watch_dir), **(prev_desk_state or {})}
        summary, updated_desk_state, triggers = evaluate_desk(base_url, desk_cfg, prev_desk_state, watch_dir)
        desk_summaries.append(summary)
        next_state["desks"][slug] = updated_desk_state
        all_triggers.extend(triggers)

    counts = {p: sum(1 for t in all_triggers if t["priority"] == p) for p in ("P0", "P1", "P2", "P3")}
    overall_action = determine_overall_action(all_triggers)
    if overall_action == "NONE" and any(d["pending_reintegration"] for d in desk_summaries):
        overall_action = "REVIEW_PENDING_RESULTS"

    # Preserve the existing overall-action wire labels for legacy non-MOLS monitors.
    legacy = {"REVIEW_RESULTS_AND_REASSESS_OBLIGATIONS": "RUN_FULL_WAVE_LOOP",
              "REVIEW_INCREMENTAL_PROGRESS": "LOG_INCREMENTAL_PROGRESS_ONLY",
              "REVIEW_PENDING_RESULTS": "NONE"}
    any_other_desk = any(d["slug"] != "mols-ten" for d in desk_summaries)
    report = {
        "checked_utc": utc_now(),
        "overall_action": legacy.get(overall_action, overall_action) if any_other_desk else overall_action,
        "reintegration_action": overall_action,
        "counts": counts,
        "triggers": all_triggers,
        "desks": desk_summaries,
        "dry_run": args.dry_run,
    }

    md_text = render_markdown(report)
    if not args.dry_run:
        with state_lock(state_path):
            if state_bytes() != start_state:
                raise RuntimeError("watch-state changed during polling; existing reintegration preserved; retry")
            atomic_json(state_path, next_state)
        atomic_json(report_json_path, report)
        atomic_text(report_md_path, md_text)
        hist_line = {
            "checked_utc": report["checked_utc"],
            "reintegration_action": overall_action,
            "overall_action": report["overall_action"],
            "counts": counts,
            "desks": {
                d["slug"]: {
                    "total": d["total_tasks"],
                    "proved": d["proved_tasks"],
                    "open": d["open_tasks"],
                    "new_proved": len(d["newly_proved"]),
                    "new_refuted": len(d["newly_refuted"]),
                    "new_added": len(d["newly_added"]),
                }
                for d in desk_summaries
            },
        }
        with history_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(hist_line, ensure_ascii=False) + "\n")
    else:
        atomic_json(report_json_path, report)
        atomic_text(report_md_path, md_text)

    print(
        f"WATCH_OK checked_utc={report['checked_utc']} reintegration_action={overall_action} "
        f"overall_action={report['overall_action']} triggers={counts}"
    )
    for d in desk_summaries:
        print(
            f"  {d['slug']}: total={d['total_tasks']} proved={d['proved_tasks']} open={d['open_tasks']} "
            f"new_proved={len(d['newly_proved'])} new_refuted={len(d['newly_refuted'])} new_added={len(d['newly_added'])}"
        )
    return 0


if __name__ == "__main__":
    from desk_response import utf8_output

    utf8_output()
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"WATCH_ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
