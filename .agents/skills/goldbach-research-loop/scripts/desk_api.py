# -*- coding: utf-8 -*-
"""Goldbach research reads, previews and explicit writes.

Set GOLDBACH_BASE to the intended site. The task list needs GOLDBACH_TOKEN
or GOLDBACH_AUTH_PASS. Writes use GOLDBACH_TOKEN after a read-only scope check.
No command in this client runs a PATCH to probe credentials.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.dont_write_bytecode = True          # keep the skill directory clean
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import desk_auth  # noqa: E402
from desk_response import emit, read_text  # noqa: E402
import mols_release_gate as release_gate  # noqa: E402


def token():
    """Verify publish scope with a read-only whoami before a write."""
    return desk_auth.get_token(verbose=False) or ""


def call(method, path, body=None, dry_run=False, retries=4, tok=None):
    """Return (http_status, response_text). Only GET may retry.

    With tok=None a GET reads explicit environment credentials only where
    appropriate. An empty string explicitly requests anonymous access.
    """
    is_task, query_preview = release_gate.request_path(path)
    method = method.upper()
    if method == "POST" and is_task:
        try:
            release_gate.enforce(body, desk_auth.require_base(), not (dry_run or query_preview))
        except ValueError as err:
            return -1, str(err)
    url = desk_auth.require_base() + path
    if dry_run:
        url += ("&" if "?" in url else "?") + "dry_run=1"
    data = None
    headers = {"Accept": "application/json", "Accept-Encoding": "gzip", "User-Agent": "goldbach-research-loop"}
    if tok is None:
        if method == "GET":
            headers.update(desk_auth.reader_headers(desk_auth.require_base(), path))
        else:
            tok = token()
    if method != "GET" and not tok:
        return -1, "Missing publish scope. Check GOLDBACH_BASE and GOLDBACH_TOKEN with whoami."
    if tok:
        headers["Authorization"] = "Bearer " + tok
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    delay = 4.0
    for attempt in range(retries):
        req = desk_auth.request(url, method, headers, data)
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                raw = read_text(r)
                if method == "POST" and is_task and 200 <= r.status < 300:
                    try:
                        doc = json.loads(raw, object_pairs_hook=release_gate.unique)
                        if release_gate.rejected(doc):
                            raise ValueError("invalid task receipt")
                        if doc.get("job_id"):
                            print("Receipt only. Poll the original job:", doc["job_id"], file=sys.stderr)
                        elif dry_run or query_preview:
                            release_gate.exact_preview(release_gate.split(body)[1], doc)
                        elif doc.get("dry_run") is True:
                            raise ValueError("unexpected preview response to commit")
                    except ValueError as exc:
                        print("Check the original receipt before proceeding:", exc, file=sys.stderr)
                        return -1, raw
                return r.status, raw
        except urllib.error.HTTPError as e:
            with e:
                payload = read_text(e)
            if e.code in (429, 502, 503, 504):
                pause = desk_auth.retry_delay(e.headers, delay)
                if method == "GET" and attempt + 1 < retries:
                    time.sleep(pause)
                    delay *= 2
                    continue
                if method != "GET":
                    print("Write not retried. Check job and IDs first. Wait at least %.0fs before resubmission."
                          % max(300, pause), file=sys.stderr)
            return e.code, payload
        except Exception as e:        # noqa: BLE001
            return -1, repr(e)
    return -1, "retries exhausted"


def unwrap(d, keys=("tasks", "items", "data", "results")):
    """The desk sometimes answers with a bare list and sometimes with a wrapper."""
    if isinstance(d, list):
        return d
    if isinstance(d, dict) and not d.get("error") and d.get("ok") is not False:
        for k in keys:
            if isinstance(d.get(k), list):
                return d[k]
    return None


PAGE = 50           # full-payload /api/v1/tasks is capped at 50 rows; use summary=1 for up to 200


def fetch_all_tasks(status=None, limit=PAGE, attempts=5, query=None, summary=False, desk=None, page_delay=0.25):
    """Page through /api/v1/tasks and return (rows_by_id, report).

    `status` must be given explicitly for anything other than open, because the
    default filter is open-only; `all` disables the filter.  An unknown status
    word answers 200 with an empty list, so a typo looks like an empty desk —
    the report therefore always echoes the filter it used.

    The report says whether the corpus is complete. A page that fails is
    retried with backoff; if it keeps failing the walk stops and the report
    records the shortfall, because a silently truncated corpus is the exact
    failure this function exists to prevent — a collision check run against
    100 of 1000 tasks looks clean and is not.
    """
    out, off = {}, 0
    total = None
    shortfalls = []
    if status not in (None, "all", "open", "proved", "closed", "refuted"):
        raise ValueError("unrecognized status filter")
    if not 1 <= limit <= (200 if summary else PAGE):
        raise ValueError("use a page size of 1..50 for full records, or 1..200 with --summary")
    while True:
        q = "/api/v1/tasks?limit=%d&offset=%d" % (limit, off)
        if summary:
            q += "&summary=1"
        if desk:
            q += "&desk=" + urllib.parse.quote(desk, safe="")
        if status:
            q += "&status=" + urllib.parse.quote(status)
        if query:
            q += "&q=" + urllib.parse.quote(query)
        code, txt = None, ""
        for i in range(attempts):
            code, txt = call("GET", q)
            if code != -1:
                break
            if i + 1 < attempts:
                time.sleep(3 + 4 * i)
        if code != 200:
            hint = " Check GOLDBACH_BASE and GOLDBACH_TOKEN or GOLDBACH_AUTH_PASS." if code in (401, 403) else ""
            shortfalls.append("offset %d: HTTP %s after %d attempts%s" % (off, code, i + 1, hint))
            break
        try:
            page = json.loads(txt)
        except Exception as e:         # noqa: BLE001
            shortfalls.append("offset %d: unparsable body (%r)" % (off, e))
            break
        if not isinstance(page, dict) or "total" not in page:
            shortfalls.append("offset %d: missing total, coverage unverified" % off)
        elif page.get("offset", off) != off:
            shortfalls.append("offset %d: unexpected page offset" % off)
            break
        else:
            size = page["total"]
            if type(size) is not int or size < 0 or (total is not None and size != total):
                shortfalls.append("offset %d: invalid or changing total" % off)
                break
            total = size
        lst = unwrap(page)
        if lst is None:
            shortfalls.append("offset %d: missing task array or error response" % off)
            break
        if not lst:
            break
        for t in lst:
            tid = (t.get("id") or t.get("task_id")) if isinstance(t, dict) else None
            if not isinstance(tid, str) or not tid or tid in out:
                shortfalls.append("offset %d: invalid or repeated task id" % off)
                break
            if desk and t.get("desk") != desk:
                shortfalls.append("offset %d: unexpected task desk" % off)
                break
            out[tid] = t
        if shortfalls:
            break
        off += len(lst)
        if total is None or off >= total:
            break
        if page_delay and page_delay > 0:
            time.sleep(page_delay)
    if total is not None and len(out) != total:
        shortfalls.append("unique task count differs from total")
    report = {
        "status_filter": status, "desk": desk, "summary": summary,
        "coverage": "current visible records only, excluding archived or replaced versions",
        "query": query,
        "collected": len(out),
        "api_total": total,
        "shortfalls": shortfalls,
        "complete": not shortfalls and total is not None and len(out) == total,
    }
    return out, report


def _load(path):
    with open(path, encoding="utf-8-sig") as fh:
        return json.load(fh, object_pairs_hook=release_gate.unique)


def _emit(code, txt):
    try:
        obj = json.loads(txt)
        print(json.dumps(obj, ensure_ascii=False, indent=1))
    except (TypeError, ValueError):
        if code == -1:
            print(txt, file=sys.stderr)
        else:
            print("HTTP %s did not return JSON. Check the site and proxy." % code, file=sys.stderr)
        return 1
    return 0 if 200 <= code < 300 else 1


def _snippet(t, width=90):
    ps = t.get("plain_statement")
    s = ""
    if isinstance(ps, dict):
        s = ps.get("zh") or ps.get("en") or ""
    elif isinstance(ps, str):
        s = ps
    if not s:
        s = t.get("statement") or ""
    s = " ".join(s.split())
    return s[:width] + ("..." if len(s) > width else "")


def _print_compact(rows):
    for tid in sorted(rows):
        t = rows[tid]
        print("  %-56s %-8s desk=%-18s route=%s"
              % (tid, t.get("status"), t.get("desk"), t.get("route_id")))
        snip = _snippet(t)
        if snip:
            print("      %s" % snip)


def catalogue_path(desk):
    """The main desk is served at the base path; every other desk sits under
    /problems/<desk>/."""
    if not desk or desk == "goldbach":
        return "/api/catalogue-status?view=compact"
    return ("/problems/%s/api/catalogue-status?view=compact"
            % urllib.parse.quote(desk))


def _catalogue_summary(d, desk, show_proved=False):
    print("desk: %s" % (desk or "(main)"))
    print("catalogue_revision: %s" % d.get("catalogue_revision"))
    sha = d.get("manifest_sha256") or ""
    print("manifest_sha256: %s" % (sha[:16] + "..." if sha else "(none)"))
    man = d.get("manifest")
    prv = d.get("proved")
    print("manifest rows: %s" % (len(man) if isinstance(man, list) else "?"))
    print("proved indices: %s  (indices into manifest; those tasks carry "
          "status=proved)" % (len(prv) if isinstance(prv, list) else "?"))
    if show_proved and isinstance(man, list) and isinstance(prv, list):
        for i in [x for x in prv if isinstance(x, int) and 0 <= x < len(man)][:20]:
            row = man[i]
            print("    %s" % (row[0] if isinstance(row, list) and row else row))
        if len(prv) > 20:
            print("    ... +%d more" % (len(prv) - 20))
    asg = (d.get("desk") or {}).get("assignments")
    if isinstance(asg, dict):
        hist = {}
        for v in asg.values():
            k = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            hist[k] = hist.get(k, 0) + 1
        print("assignments: %d  %s" % (len(asg), json.dumps(hist, ensure_ascii=False)))
        for tid in sorted(asg)[:20]:
            print("    %-56s %s" % (tid, asg[tid]))
        if len(asg) > 20:
            print("    ... +%d more" % (len(asg) - 20))
    else:
        print("assignments: (not present in this response)")
    print("<!-- the second column of a manifest row is a flag of unverified "
          "meaning; do not build logic on it -->")


def _parser():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True)

    def command(name, help_text):
        return sub.add_parser(name, help=help_text, allow_abbrev=False)

    for name in ("routes", "catalogue", "tasks", "search", "routing", "auth"):
        help_text = {
            "routes": "list approved routes", "catalogue": "read the Desk manifest and proved indices",
            "tasks": "page through visible tasks, keyed by ID", "search": "search across all matching pages",
            "routing": "inspect visible challenge metadata without claiming or certifying eligibility",
            "auth": "read public Desk task details by lemma ID",
        }[name]
        p = command(name, help_text)
        if name == "search":
            p.add_argument("keyword")
        if name == "auth":
            p.add_argument("id")
        p.add_argument("--desk", required=name == "routing", help="one desk slug, e.g. erdos")
        if name in ("tasks", "routing"):
            p.add_argument("--out", help="save a new UTF-8 JSON file only for a complete read")
        if name in ("tasks", "search"):
            p.add_argument("--status", choices=("all", "open", "proved", "refuted", "closed"),
                           default="open" if name == "tasks" else "all")
            p.add_argument("--limit", type=int, default=PAGE, help="page size, not a total cap (1..50)")
            p.add_argument("--summary", action="store_true", help="allow pages up to 200, omitting full statements and challenge flags")
        if name == "catalogue":
            p.add_argument("--full", action="store_true")
            p.add_argument("--proved", action="store_true")
    for name, desc in (("task", "read one v3 task"), ("job", "read an original job receipt"),
                       ("patch", "write task metadata"), ("close", "close a task")):
        p = command(name, desc)
        p.add_argument("id")
        if name == "job":
            p.add_argument("--wait", action="store_true", help="wait for the job verdict without resubmission")
            p.add_argument("--timeout", type=float, default=300.0,
                           help="maximum seconds to wait with --wait (default 300; 0 for no limit)")
            p.add_argument("--interval", type=float, default=2.0,
                           help="poll interval in seconds with --wait (default 2.0)")
        if name == "patch":
            p.add_argument("file")
        if name == "close":
            p.add_argument("reason")
    command("route", "create or update a route (writes immediately)").add_argument("file")
    p = command("post", "send a gated task preview, or publish with --commit")
    p.add_argument("file")
    p.add_argument("--commit", action="store_true")
    return parser


def main(argv):
    parser = _parser()
    args = parser.parse_args(argv)
    cmd, desk = args.cmd, getattr(args, "desk", None)
    if desk is not None and not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", desk):
        parser.error("invalid --desk slug")
    if cmd in ("tasks", "search"):
        if not 1 <= args.limit <= (200 if args.summary else PAGE):
            parser.error("expected --limit 1..50, or 1..200 with --summary")
        rows, report = fetch_all_tasks(args.status, args.limit, query=getattr(args, "keyword", None),
                                       summary=args.summary, desk=desk)
        if cmd == "tasks":
            if not args.out or report["complete"]:
                emit(json.dumps(rows, ensure_ascii=False, indent=1), args.out)
        else:
            _print_compact(rows)
        print(json.dumps(report, ensure_ascii=False), file=sys.stderr)
        if not report["complete"]:
            print("INCOMPLETE. Do not use this corpus to clear a collision review.", file=sys.stderr)
            return 1
        return 0

    if cmd == "routing":
        from parent_target import routing_observation
        rows, report = fetch_all_tasks("all", desk=desk)
        result = routing_observation(desk, rows, report)
        emit(json.dumps(result, ensure_ascii=False, indent=2), args.out if report["complete"] else None)
        summary_msg = {
            "desk": desk,
            "observation": result["observation"],
            "complete": report["complete"],
            "collected": report["collected"],
            "api_total": report["api_total"],
            "visible_challenges": len(result["visible_challenge_ids"]),
            "written": args.out if (args.out and report["complete"]) else None,
        }
        print(json.dumps(summary_msg, ensure_ascii=False), file=sys.stderr)
        if not report["complete"]:
            print(
                f"INCOMPLETE routing read for {desk} ({'; '.join(report['shortfalls'])}). "
                f"--out was not written. Set GOLDBACH_TOKEN or GOLDBACH_AUTH_PASS for /api/v1/tasks, "
                f"or inspect public /problems/{desk}/api/task-page?state=target.",
                file=sys.stderr,
            )
        return 0 if report["complete"] else 1
    if cmd == "routes":
        query = "?" + urllib.parse.urlencode({"desk": desk}) if desk else ""
        return _emit(*call("GET", "/api/v1/routes" + query, tok=""))
    if cmd == "catalogue":
        code, txt = call("GET", catalogue_path(desk), tok="")
        if code != 200 or args.full:
            return _emit(code, txt)
        try:
            data = json.loads(txt)
            if not isinstance(data, dict):
                raise ValueError("Invalid catalogue")
            _catalogue_summary(data, desk, show_proved=args.proved)
        except (ValueError, AttributeError):
            print("Invalid catalogue response", file=sys.stderr)
            return 1
        return 0

    key = urllib.parse.quote(getattr(args, "id", ""), safe="")
    if cmd == "task":
        return _emit(*call("GET", "/api/v1/tasks/" + key))
    if cmd == "job":
        if args.timeout < 0 or args.interval <= 0:
            parser.error("--timeout must be >= 0 and --interval must be > 0")
        deadline = (time.monotonic() + args.timeout) if (args.wait and args.timeout > 0) else None
        while True:
            code, text = call("GET", "/api/v1/jobs/" + key)
            if code != 200 or not args.wait:
                return _emit(code, text)
            try:
                job = json.loads(text)
            except ValueError:
                return _emit(code, text)
            state = job.get("state") if isinstance(job, dict) else None
            if not isinstance(job, dict) or state not in ("queued", "running"):
                _emit(code, text)
                result = job.get("result") if isinstance(job, dict) else None
                return 0 if (isinstance(result, dict) and state == "completed"
                             and result.get("verdict") == "accepted") else 1
            if deadline is not None and time.monotonic() >= deadline:
                _emit(code, text)
                print(
                    f"Timed out waiting for job {args.id} after {args.timeout:.0f}s (still {state}). "
                    f"Poll the same job ID again without resubmitting.",
                    file=sys.stderr,
                )
                return 1
            time.sleep(args.interval)
    if cmd == "auth":
        prefix = "" if not desk or desk == "goldbach" else "/problems/" + desk
        return _emit(*call("GET", prefix + "/api/task?lemma=" + key, tok=""))
    if cmd == "close":
        return _emit(*call("POST", "/api/v1/tasks/" + key + "/close", {"reason": args.reason}))
    try:
        body = _load(args.file)
    except (OSError, ValueError) as err:
        print("Invalid JSON file: " + str(err), file=sys.stderr)
        return 1
    if cmd == "post":
        return _emit(*call("POST", "/api/v1/tasks", body, dry_run=not args.commit))
    if cmd == "patch":
        return _emit(*call("PATCH", "/api/v1/tasks/" + key, body))
    return _emit(*call("POST", "/api/v1/routes", body))


if __name__ == "__main__":
    from desk_response import utf8_output

    utf8_output()
    sys.exit(main(sys.argv[1:]))
