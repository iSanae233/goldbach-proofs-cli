"""Publish one or more Goldbach tasks from UTF-8 JSON. Python 3 standard library."""

import argparse
import getpass
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
import warnings
from pathlib import Path

# Historical approved-queue wrappers load this client using runpy.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import desk_response
import mols_release_gate as release_gate
from check_texts import check_statement
from task_contract import check_distinct_goals, check_target, validate_dependencies, validate_row


PRODUCTION = "https://www.goldbach.tech"
STAGING = "https://staging.goldbach.tech"


class PublishError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"L-[A-Za-z0-9_-]+", value)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field: " + key)
        result[key] = value
    return result


def load_tasks(path):
    return load_batch(path)[1]


def load_batch(path):
    desk = None
    doc = json.loads(Path(path).read_text(encoding="utf-8-sig"),
                     object_pairs_hook=unique_fields, parse_constant=reject_constant)
    if isinstance(doc, dict) and "tasks" in doc:
        if set(doc) - {"desk", "tasks"}:
            raise ValueError('the batch wrapper only takes "desk" and "tasks"')
        if "desk" in doc:
            desk = doc["desk"]
            if not isinstance(desk, str) or not desk.strip():
                raise ValueError("invalid batch desk")
        tasks = doc["tasks"]
    elif isinstance(doc, dict):
        tasks = [doc]
    else:
        tasks = doc
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("expected a task, a nonempty task array, or an object containing a tasks array")
    seen = set()
    for i, task in enumerate(tasks, 1):
        if not isinstance(task, dict) or not valid_id(task.get("id")):
            raise ValueError(f"task {i} needs an ID such as L-goldbach-my-task")
        task_id = task["id"]
        if task_id in seen:
            raise ValueError("duplicate task ID: " + task_id)
        seen.add(task_id)
        check_target(task)
        try:
            check_statement(task.get("statement"))
        except ValueError as exc:
            raise ValueError(f"{task_id}: {exc}") from exc
    check_distinct_goals(tasks)
    return desk, tasks


def reject_constant(value):
    raise ValueError("invalid JSON number: " + value)


def credential():
    token = os.environ.get("GOLDBACH_TOKEN", "").strip()
    if not token:
        if not sys.stdin.isatty():
            raise PublishError("Use a terminal for hidden token entry, or supply GOLDBACH_TOKEN.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                token = getpass.getpass("Your Goldbach token (hidden): ").strip()
            except (EOFError, getpass.GetPassWarning) as err:
                raise PublishError("Hidden token entry unavailable; use GOLDBACH_TOKEN.") from err
    if not re.fullmatch(r"gb_[A-Za-z0-9_-]+", token):
        raise PublishError("Invalid Goldbach token format.")
    return token


def result_error(doc):
    if not isinstance(doc, dict) or not doc:
        return "empty or unexpected API response"
    for field in ("error", "errors", "failed"):
        if doc.get(field):
            return str(doc[field])
    if doc.get("ok") is False or doc.get("success") is False or doc.get("valid") is False:
        return str(doc.get("message") or "server rejected the request")
    for key in ("results", "tasks", "items"):
        items = doc.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    reason = result_error(item)
                    if reason:
                        return str(item.get("id", "task")) + ": " + reason
    return ""


class Client:
    def __init__(self, base, token="", timeout=300):
        self.base = base
        self.token = token
        self.timeout = timeout
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, path, body=None):
        is_task, preview = release_gate.request_path(path)
        if body is not None and is_task:
            try:
                release_gate.enforce(body, self.base, not preview)
            except ValueError as err:
                raise PublishError(str(err)) from err
        headers = {"Accept": "application/json", "Accept-Encoding": "gzip", "User-Agent": "goldbach-research-loop/1"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + "/api/v1/" + path, data=data, headers=headers)
        try:
            response = self.opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as err:
            response = err
        with response:
            status = response.status
            try:
                doc = json.loads(desk_response.read_text(response), object_pairs_hook=unique_fields)
            except (UnicodeError, ValueError, OSError, EOFError) as err:
                raise PublishError(f"HTTP {status}: expected JSON from {path}") from err
        detail = result_error(doc)
        if not 200 <= status < 300 or detail:
            detail = detail or str(doc.get("message", "request failed"))
            if self.token:
                detail = detail.replace(self.token, "[redacted]")
            raise PublishError(f"HTTP {status} {path}: {detail[:500]}")
        if body is not None and is_task and preview and not doc.get("job_id"):
            try:
                release_gate.exact_preview(release_gate.split(body)[1], doc)
            except ValueError as exc:
                raise PublishError(f"Preview receipt mismatch: {exc}") from exc
        return doc

    def check_scope(self):
        doc = self.request("whoami")
        scopes = doc.get("scopes")
        if not isinstance(scopes, list) or not ("publish" in scopes or "admin" in scopes):
            raise PublishError("The token does not have publish scope on this site.")
        print("Publisher verified. Site:", self.base)

    def read_task(self, task_id, expected=None):
        doc = self.request("tasks/" + task_id)
        if doc.get("id") != task_id:
            raise PublishError("Read-back returned a different task ID.")
        if expected is not None:
            try:
                release_gate.compare_task(expected, doc)
            except ValueError as exc:
                raise PublishError(str(exc)) from exc
        print(task_id, "status:", ascii(doc.get("status")), "desk:", ascii(doc.get("desk")))
        return doc


def task_ids(batch):
    return ", ".join(task["id"] for task in batch)


def envelope(batch, desk=None):
    return {"tasks": batch} if desk is None else {"desk": desk, "tasks": batch}


def send_batch(client, batch, preview, desk=None):
    path = "tasks?dry_run=1" if preview else "tasks"
    receipt = client.request(path, envelope(batch, desk))
    raw = json.dumps(receipt, ensure_ascii=False)
    if getattr(client, "token", ""):
        raw = raw.replace(client.token, "[redacted]")
    print(raw, flush=True)
    result = receipt.get("result")
    verdict = result.get("verdict") if isinstance(result, dict) else None
    if verdict is not None and verdict != "accepted":
        raise PublishError(f"Task verdict: {verdict!r}. Inspect the receipt before retrying.")
    if receipt.get("job_id") and (verdict != "accepted" or receipt.get("state") != "completed"):
        raise PublishError(f"Pending job {receipt['job_id']}. Poll it with desk_api.py job. Do not resubmit.")
    if "dry_run" in receipt and receipt["dry_run"] is not preview:
        raise PublishError("Server returned a different dry_run mode. Inspect task IDs before retrying.")
    if preview:
        try:
            release_gate.exact_preview(batch, receipt)
        except ValueError as exc:
            raise PublishError(str(exc)) from exc
    elif verdict != "accepted":
        raise PublishError("No accepted verdict. Check the job and task IDs before retrying.")
    for key in ("results", "tasks", "items"):
        rows = receipt.get(key)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("status") in ("error", "rejected", "failed", "invalid"):
                    raise PublishError("Server rejected task: " + str(row.get("id", "unknown")))


def submit(client, tasks, size, write, desk=None):
    batches = [tasks[i:i + size] for i in range(0, len(tasks), size)]
    if not write:
        for i, batch in enumerate(batches, 1):
            print(f"Preview {i}/{len(batches)}:", task_ids(batch), flush=True)
            send_batch(client, batch, True, desk)
        print(f"Preflight passed for {len(tasks)} task(s).", flush=True)
        return
    # Commit consumes the already checked preview. Do not requeue an async preview.
    for i, batch in enumerate(batches, 1):
        print(f"Submitting {i}/{len(batches)}:", task_ids(batch), flush=True)
        try:
            send_batch(client, batch, False, desk)
        except (PublishError, OSError, http.client.HTTPException) as err:
            raise PublishError(f"Stopped in batch {i}. Check these IDs with read before retrying: "
                               + task_ids(batch) + ". " + str(err)) from err
        print("Server acknowledged batch", i, flush=True)
        try:
            for task in batch:
                client.read_task(task["id"], task)
        except (PublishError, OSError, http.client.HTTPException) as err:
            raise PublishError(f"Batch {i} was acknowledged; read-back is incomplete. "
                               "Check these IDs with read before retrying: " + task_ids(batch)
                               + ". " + str(err)) from err


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staging", action="store_true", help="use staging instead of production")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("whoami", help="check that your token has publish scope")
    val = commands.add_parser("validate", help="check a local JSON file offline")
    val.add_argument("file")
    val.add_argument("--strict", action="store_true",
                     help="enforce full public-row validation (validate_row + desk/order checks)")
    read = commands.add_parser("read", help="read public task status without a token")
    read.add_argument("id")
    read.add_argument("--expect", help="compare against this exact public batch")
    pub = commands.add_parser("publish-json", help="preflight or submit a JSON task file")
    pub.add_argument("file")
    mode = pub.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="online preflight only")
    mode.add_argument("--publish", action="store_true", help="verify stored previews, then submit without repeating them")
    pub.add_argument("--batch-size", type=int, choices=range(1, 11), default=10, metavar="1..10")
    args = parser.parse_args(argv)
    base = os.environ.get("GOLDBACH_BASE", "").strip().rstrip("/") or PRODUCTION
    try:
        if args.command != "validate":
            if args.staging and "GOLDBACH_BASE" in os.environ and base != STAGING:
                raise PublishError("--staging conflicts with GOLDBACH_BASE. Select one site.")
            if args.staging:
                base = STAGING
            if base not in (PRODUCTION, STAGING):
                raise PublishError("This publisher supports only production and staging. Check GOLDBACH_BASE.")
        if args.command == "read":
            if not valid_id(args.id):
                raise ValueError("invalid task ID")
            expected = None
            if args.expect:
                expected = next((t for t in load_tasks(args.expect) if t["id"] == args.id), None)
                if not expected:
                    raise ValueError("task absent from expected batch")
                release_gate.validate_row(expected)
            Client(base).read_task(args.id, expected)
            return 0
        if args.command in ("validate", "publish-json"):
            desk, tasks = load_batch(args.file)
            if args.command == "validate":
                validate_dependencies(tasks)
                draft_keys = {"tier", "status_kind", "rubric_codes", "proof_basis", "target_card"}
                is_projected = bool(desk) or all(
                    "points_base" in t and not (draft_keys & set(t)) for t in tasks
                )
                if args.strict or is_projected:
                    for task in tasks:
                        validate_row(task)
                    if desk and any(t.get("desk") != desk for t in tasks):
                        raise ValueError("all rows must match the top-level desk")
                    positions = {t["id"]: i for i, t in enumerate(tasks)}
                    for i, task in enumerate(tasks):
                        if any(positions.get(d, -1) >= i for d in task.get("depends_on", [])):
                            raise ValueError("place dependencies first for " + task["id"])
                    print(f"Local JSON OK [strict public] ({len(tasks)} task(s)):", task_ids(tasks))
                else:
                    print(f"Local JSON OK [draft] ({len(tasks)} task(s)):", task_ids(tasks))
                return 0
        if args.command == "publish-json":
            # Check cross-batch dependencies and every exact envelope before credentials.
            if any(t.get("desk") != (desk or "goldbach") for t in tasks):
                raise ValueError("use a matching top-level desk, e.g. score_tasks.py --format batch")
            validate_dependencies(tasks)
            positions = {t["id"]: i for i, t in enumerate(tasks)}
            for i, task in enumerate(tasks):
                if any(positions.get(d, -1) >= i for d in task.get("depends_on", [])):
                    raise ValueError("place dependencies first for " + task["id"])
            for i in range(0, len(tasks), args.batch_size):
                body = envelope(tasks[i:i + args.batch_size], desk)
                release_gate.enforce(body, base, args.publish)
        client = Client(base, credential())
        client.check_scope()
        if args.command == "publish-json":
            submit(client, tasks, args.batch_size, args.publish, desk)
        return 0
    except (PublishError, OSError, ValueError, http.client.HTTPException) as err:
        print("Error:", err, file=sys.stderr)
        return 1


if __name__ == "__main__":
    from desk_response import utf8_output

    utf8_output()
    sys.exit(main())
