# -*- coding: utf-8 -*-
"""Check public overview, authenticated task listing and optional Lean setup.

The default run only performs GET requests. Use --probe solely to request
an actual PATCH on an approved GOLDBACH_PROBE_TASK. Exit 0 requires a
readable list, exit 1 means a failed check and exit 2 a configuration error.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

sys.dont_write_bytecode = True          # keep the skill directory clean
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import desk_auth  # noqa: E402
from desk_api import call  # noqa: E402

OK, WARN, BAD = "[ ok ]", "[warn]", "[FAIL]"


def _get(path):
    return call("GET", path, retries=1)


def check_python():
    v = "%d.%d.%d" % sys.version_info[:3]
    print("%s python %s" % (OK if sys.version_info[:2] >= (3, 10) else WARN, v))


def check_base():
    b = desk_auth.base_or_none()
    if not b:
        print("%s GOLDBACH_BASE is not set" % BAD)
        print("       " + desk_auth.CONFIG_HINT.replace("\n", "\n       "))
        return False
    print("%s GOLDBACH_BASE = %s" % (OK, b))

    code, txt = _get("/api/v1/overview")
    if code != 200:
        print("%s desk not reachable: GET /api/v1/overview -> HTTP %s" % (BAD, code))
        return False
    try:
        d = json.loads(txt)
        if not isinstance(d, dict) or d.get("error"):
            raise ValueError("invalid overview")
        tasks_summary = d.get("tasks")
        total = tasks_summary.get("open") if isinstance(tasks_summary, dict) else None
    except (ValueError, TypeError):
        print("%s invalid /api/v1/overview JSON. Check GOLDBACH_BASE." % BAD)
        return False
    print("%s desk reachable; /api/v1/overview reports open_tasks=%s" % (OK, total))

    code2, _ = _get("/api/catalogue-status?view=compact")
    print("%s /api/catalogue-status -> HTTP %s" % (OK if code2 == 200 else WARN,
                                                  code2))
    if code2 != 200:
        print("       assignments will be unavailable; a survey can still run")
    return True


def check_task_access():
    code, raw = _get("/api/v1/tasks?status=open&limit=1&summary=1")
    if code == 200:
        try:
            result = json.loads(raw)
            if (isinstance(result, dict) and isinstance(result.get("tasks"), list)
                    and type(result.get("total")) is int and result["total"] >= 0):
                print("%s authenticated /api/v1/tasks listing" % OK)
                return True
        except (TypeError, ValueError):
            pass
    print("%s /api/v1/tasks list unavailable (HTTP %s). Check GOLDBACH_BASE and "
          "GOLDBACH_TOKEN or GOLDBACH_AUTH_PASS." % (BAD, code))
    return False


def check_token(probe):
    cands = desk_auth.candidates()
    if not cands:
        print("%s no token candidate: set GOLDBACH_TOKEN"
              % WARN)
        print("       a contributor pass can read tasks but cannot publish")
        return False
    print("%s %d token candidate(s)" % (OK, len(cands)))
    for tok, origin in cands:
        print("       %-12s len=%-4d %s" % (desk_auth.digest(tok)[:12],
                                            len(tok), origin))
    if not probe:
        print("       (not probed; --probe requires authorization for an actual PATCH)")
        return True
    task = desk_auth.pick_probe_task()
    if not task:
        print("%s --probe requires GOLDBACH_PROBE_TASK" % BAD)
        return False
    tok = desk_auth.get_token(verbose=True, probe_task=task)
    if tok is None:
        print("%s PATCH probe not confirmed" % BAD)
        return False
    print("%s patch_probe=PASS sha256[:12]=%s len=%d"
          % (OK, desk_auth.digest(tok)[:12], len(tok)))
    return True


def _resolve_lean():
    explicit = os.environ.get("GOLDBACH_LEAN", "").strip()
    if explicit:
        return os.path.abspath(explicit) if os.path.dirname(explicit) else explicit
    found = shutil.which("lean")
    if found:
        return found
    elan = Path.home() / ".elan" / "bin" / ("lean.exe" if os.name == "nt" else "lean")
    if elan.is_file():
        return str(elan)
    return "lean"


def check_lean():
    lean = _resolve_lean()
    repo = os.environ.get("GOLDBACH_LEAN_REPO", "").strip()
    if not repo or not os.path.isdir(repo):
        print("%s set GOLDBACH_LEAN_REPO to an existing Lean project" % WARN)
        return False
    print("%s GOLDBACH_LEAN_REPO = %s" % (OK, repo))
    try:
        v = subprocess.run([lean, "--version"], cwd=repo, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
    except OSError:
        print("%s cannot run Lean in the selected project" % WARN)
        return False
    out = (v.stdout or v.stderr).strip().splitlines()
    print("%s %s -> %s" % (OK if v.returncode == 0 else BAD, lean, out[0] if out else "(no output)"))
    if v.returncode:
        return False

    parts = [os.path.join(repo, ".lake", "build", "lib", "lean")]
    pkgs = os.path.join(repo, ".lake", "packages")
    if os.path.isdir(pkgs):
        for d in sorted(os.listdir(pkgs)):
            p = os.path.join(pkgs, d, ".lake", "build", "lib", "lean")
            if os.path.isdir(p):
                parts.append(p)
    missing = [p for p in parts if not os.path.isdir(p)]
    print("%s LEAN_PATH entries: %d (%d missing)" % (OK if not missing else WARN,
                                                    len(parts), len(missing)))
    for p in missing:
        print("       MISSING %s" % p)
    if missing:
        print("       build the project first (lake build / lake exe cache get)")
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true", help="PATCH an approved task of your own")
    probe = parser.parse_args().probe
    if not desk_auth.base_or_none():
        print(desk_auth.CONFIG_HINT)
        return 2
    if probe and not desk_auth.pick_probe_task():
        parser.error("--probe requires GOLDBACH_PROBE_TASK")
    print("=" * 72)
    print("goldbach-research-loop preflight%s" % ("  [write probe]" if probe else ""))
    print("=" * 72)

    check_python()
    base_ok = check_base()
    if not base_ok:
        print("\nnot ready: the desk must be reachable before anything else.")
        return 1
    can_read = check_task_access()
    token_ok = check_token(probe) if can_read else False
    lean_ok = check_lean()

    print("-" * 72)
    if not can_read:
        print("Read-only task survey is not ready. Public overview access is insufficient.")
        return 1
    if probe and not token_ok:
        print("PATCH not verified. Check the selected task, site and credential.")
        return 1
    if not lean_ok:
        print("ready for a read-only round; step 6 (elaboration) needs Lean.")
    else:
        print("ready.")
    return 0


if __name__ == "__main__":
    from desk_response import utf8_output

    utf8_output()
    sys.exit(main())
