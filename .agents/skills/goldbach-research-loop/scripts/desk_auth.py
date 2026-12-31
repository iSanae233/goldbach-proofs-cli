# -*- coding: utf-8 -*-
"""Inspect the current process credential or explicitly probe an owned task.

Only GOLDBACH_TOKEN is eligible for publishing. For task reads only, a
GOLDBACH_AUTH_PASS can be used instead. Set GOLDBACH_BASE for HTTP operations.
--list is offline. --list --validate checks public routes, not permissions.
--check performs a real PATCH and requires GOLDBACH_PROBE_TASK or --probe-task
to identify an explicitly approved task of our own. It does not establish
authorization for other operations. Use publish_tasks.py whoami for a read-only
scope check on the configured production or staging site.
"""
import argparse
import email.utils
import time
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import desk_response  # noqa: E402

CONFIG_HINT = (
    "GOLDBACH_BASE must be a site base URL without embedded credentials, query or fragment.\n"
    "This package ships no host name and no credentials.  Ask the desk owner\n"
    "for the base URL and set it, e.g.\n"
    "  PowerShell: $env:GOLDBACH_BASE = 'https://www.goldbach.tech'\n"
    "  bash:       export GOLDBACH_BASE='https://www.goldbach.tech'\n"
    "See references/first-run-setup.md."
)

def base_or_none():
    value = os.environ.get("GOLDBACH_BASE", "").strip().rstrip("/")
    if value:
        try:
            site = urllib.parse.urlsplit(value)
            if (site.scheme not in ("https", "http") or not site.hostname
                    or site.username is not None or site.password is not None or site.query or site.fragment):
                return None
            _ = site.port
        except ValueError:
            return None
    return value or None


def require_base():
    b = base_or_none()
    if b is None:
        print(CONFIG_HINT)
        raise SystemExit(2)
    return b


def candidates():
    """Only use the current process environment, per project policy."""
    token = os.environ.get("GOLDBACH_TOKEN", "").strip()
    return [(token, "env:GOLDBACH_TOKEN")] if len(token) >= 20 else []


def reader_headers(base, path):
    """Select an explicit, site-matched read credential without a write probe."""
    if base.rstrip("/") != base_or_none():
        return {}
    endpoint = urllib.parse.urlsplit(path).path
    if not (endpoint == "/api/v1/tasks" or endpoint.startswith(("/api/v1/jobs/", "/api/v1/tasks/"))):
        return {}
    bearer = os.environ.get("GOLDBACH_TOKEN", "").strip()
    if bearer:
        return {"Authorization": "Bearer " + bearer}
    contributor = os.environ.get("GOLDBACH_AUTH_PASS", "").strip()
    if contributor and endpoint == "/api/v1/tasks":
        return {"X-Goldbach-Auth": contributor}
    return {}


def request(url, method, headers, data=None):
    req = urllib.request.Request(url, method=method, data=data)
    for name, value in headers.items():
        if name.lower() in ("authorization", "x-goldbach-auth"):
            req.add_unredirected_header(name, value)
        else:
            req.add_header(name, value)
    return req


def retry_delay(headers, fallback):
    """Respect both forms of the HTTP Retry-After header."""
    value = (headers or {}).get("Retry-After", "").strip()
    if value.isdecimal():
        return max(fallback, int(value))
    if value:
        try:
            return max(fallback, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return fallback


def _req(method, path, tok, body=None, timeout=90):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    h = {"Accept": "application/json", "Accept-Encoding": "gzip", "User-Agent": "goldbach-research-loop"}
    if tok:
        h["Authorization"] = "Bearer " + tok
    if data is not None:
        h["Content-Type"] = "application/json"
    req = request(require_base() + path, method, h, data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, desk_response.read_text(r)
    except urllib.error.HTTPError as e:
        with e:
            return e.code, desk_response.read_text(e)
    except Exception as e:            # noqa: BLE001
        return -1, repr(e)


def digest(tok):
    return hashlib.sha256(tok.encode("utf-8")).hexdigest()


def routes_status(tok=None):
    """Liveness of the routes endpoint.  This is NOT a token test: the endpoint
    answers 200 without any Authorization header, and it intermittently
    answers 504.  Never use it to decide whether a token is usable."""
    return _req("GET", "/api/v1/routes", tok)[0]


def pick_probe_task():
    """Never pick another user's task from the public catalogue."""
    return os.environ.get("GOLDBACH_PROBE_TASK", "").strip() or None


def whoami_can_publish(tok, verbose=False):
    """Read-only scope check via GET /api/v1/whoami (avoids admin-only PATCH program)."""
    code, txt = _req("GET", "/api/v1/whoami", tok)
    if code != 200:
        if verbose:
            print("  read-only /api/v1/whoami -> HTTP %s" % code)
        return False
    try:
        scopes = json.loads(txt).get("scopes")
    except Exception:                 # noqa: BLE001
        return False
    ok = isinstance(scopes, list) and ("publish" in scopes or "admin" in scopes)
    if verbose:
        print("  read-only /api/v1/whoami scopes=%r -> %s" % (scopes, "OK" if ok else "NO_PUBLISH"))
    return ok


def can_write(tok, probe_task=None, verbose=False):
    """Check publish scope by default. An explicitly requested PATCH must succeed."""
    tid = (probe_task or "").strip()
    if not tid:
        if verbose:
            print("  checking read-only /api/v1/whoami")
        return whoami_can_publish(tok, verbose)
    code, txt = _req("GET", "/api/v1/tasks/" + urllib.parse.quote(tid), tok)
    if code != 200:
        if verbose:
            print("  probe task %s not readable (HTTP %s)" % (tid, code))
        return False
    try:
        cur = json.loads(txt).get("program")
    except Exception:                 # noqa: BLE001
        return False
    if not isinstance(cur, str):
        if verbose:
            print("  probe task has no string `program`; refusing to guess")
        return False
    code2, _ = _req("PATCH", "/api/v1/tasks/" + urllib.parse.quote(tid), tok,
                    {"program": cur})
    if verbose:
        print("  write probe on %s (program written back unchanged) -> HTTP %s"
              % (tid, code2))
    return code2 == 200


def get_token(verbose=False, probe_task=None):
    """Select a credential by the configured check. User authorization is separate."""
    cands = candidates()
    if verbose:
        print("token candidates: %d" % len(cands))
    for tok, origin in cands:
        if verbose:
            print("  %-12s len=%-4d %s" % (digest(tok)[:12], len(tok), origin))
        if can_write(tok, probe_task, verbose):
            return tok
    return None


def _main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--list", action="store_true")
    action.add_argument("--check", action="store_true", help="PATCH an approved task of your own")
    parser.add_argument("--probe-task", metavar="ID")
    parser.add_argument("--validate", action="store_true")
    args = parser.parse_args()
    if (args.validate and not args.list) or (args.probe_task and not args.check):
        parser.error("--validate requires --list, --probe-task requires --check")
    if args.list:
        cands = candidates()
        print("candidates: %d" % len(cands))
        do_val = args.validate
        for tok, origin in cands:
            if do_val:
                print("  %-12s len=%-4d routes=%s  %s"
                      % (digest(tok)[:12], len(tok), routes_status(tok), origin))
            else:
                print("  %-12s len=%-4d %s" % (digest(tok)[:12], len(tok), origin))
        if not do_val:
            print("(no network calls; add --validate for the routes liveness, "
                  "which does not test the token)")
        return 0

    probe = (args.probe_task or pick_probe_task() or "").strip()
    if not probe:
        parser.error("specify an approved task of your own for the PATCH probe")
    tok = get_token(verbose=True, probe_task=probe)
    if tok is None:
        print("PATCH probe not confirmed. Check task, site and process credential.")
        return 1
    print("token ok: sha256[:12]=%s len=%d patch_probe=PASS"
          % (digest(tok)[:12], len(tok)))
    print("base: %s" % require_base())
    print("probe task: %s" % (probe or pick_probe_task() or "(none)"))
    return 0


if __name__ == "__main__":
    from desk_response import utf8_output

    utf8_output()
    sys.exit(_main())
