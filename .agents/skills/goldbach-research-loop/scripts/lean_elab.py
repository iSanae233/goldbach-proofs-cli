# -*- coding: utf-8 -*-
"""Elaborate Lean 4 stub files against the local Mathlib build and attribute
each error back to the task that owns it.

Standard library only, and write-free: Lean runs with its output captured in
memory and the report goes to stdout.  Redirect stdout into a file under your
own working directory if you want to keep it.

Configuration (see references/first-run-setup.md):
  GOLDBACH_LEAN_REPO   Lean project root whose .lake holds the built Mathlib.
                       Required; there is no default.
  GOLDBACH_LEAN        lean executable, default "lean".

Stub layout expected by --batch:
  one .lean file containing several stubs, each preceded by a marker line
      -- @@ <task-id>
  so an error line can be mapped back to the task that produced it.

Usage:
  python lean_elab.py --probe
  python lean_elab.py --file <abs.lean> [--flags "-DautoImplicit=false"]
  python lean_elab.py --batch <abs.lean> [--flags ...]

Batch mode also requires exactly one placeholder warning per unique marker.
Exit codes: 0 passed, 1 failed, 2 missing configuration.
"""
import argparse
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from desk_response import emit
from task_contract import mask_block_comments, stub_receipt


def resolve_lean():
    """Find lean executable: GOLDBACH_LEAN -> PATH -> ~/.elan/bin/lean[.exe]."""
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


LEAN = os.environ.get("GOLDBACH_LEAN", "lean")

REPO_HINT = (
    "GOLDBACH_LEAN_REPO is not set.\n"
    "Point it at a Lean 4 project whose .lake contains a built Mathlib, e.g.\n"
    "  PowerShell: $env:GOLDBACH_LEAN_REPO = '<path>/<lean-project>'\n"
    "  bash:       export GOLDBACH_LEAN_REPO='<path>/<lean-project>'\n"
    "See references/lean-local-setup.md."
)

MARK = re.compile(r"^-- @@ (\S+)$")
ERR = re.compile(r"^(.*?):(\d+):(\d+): error")


def repo():
    r = os.environ.get("GOLDBACH_LEAN_REPO", "").strip()
    if not r:
        print(REPO_HINT)
        raise SystemExit(2)
    return os.path.abspath(r)


def lean_path():
    """Build LEAN_PATH for this machine.

    The separator is os.pathsep: ';' on Windows, ':' elsewhere.  A ':' on
    Windows makes Lean report `unknown module prefix 'Mathlib'`.  The project
    build directory comes first so a custom module tree wins over a same-named
    directory elsewhere.
    """
    root = repo()
    parts = [os.path.join(root, ".lake", "build", "lib", "lean")]
    pkgs = os.path.join(root, ".lake", "packages")
    if os.path.isdir(pkgs):
        for d in sorted(os.listdir(pkgs)):
            p = os.path.join(pkgs, d, ".lake", "build", "lib", "lean")
            if os.path.isdir(p):
                parts.append(p)
    return os.pathsep.join(parts)


def run_lean(path, flags):
    env = dict(os.environ)
    env["LEAN_PATH"] = lean_path()
    cmd = [resolve_lean()] + flags + [os.path.abspath(path)]
    try:
        p = subprocess.run(cmd, cwd=repo(), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=env)
    except OSError as exc:
        return None, "", "cannot run Lean in the selected project: %s" % exc
    return p.returncode, (p.stdout or "") + (p.stderr or ""), None


def attribute(batch_path, log_text):
    """Map each `file:line:col: error` back to the task whose marker precedes it."""
    with open(batch_path, encoding="utf-8") as fh:
        lines = fh.read().split("\n")
    owner, cur = {}, None
    for i, ln in enumerate(lines, 1):
        m = MARK.match(ln.strip())
        if m:
            cur = m.group(1)
        owner[i] = cur
    out = {}
    for ln in log_text.split("\n"):
        m = ERR.match(ln)
        if not m:
            continue
        tid = owner.get(int(m.group(2)))
        if tid is None:
            continue
        out.setdefault(tid, []).append(ln.strip())
    return out


def batch_problems(path, text, *, raw=None, single=False):
    owners, counts, problems = {}, {}, []
    raw = Path(path).read_bytes() if raw is None else raw
    try:
        source = mask_block_comments(raw.decode("utf-8-sig"))
    except ValueError as exc:
        return [str(exc)]
    current = None
    if single:
        current = "<single>"
        counts[current] = 0
    for i, line in enumerate(source.splitlines(), 1):
        marker = MARK.fullmatch(line.strip())
        if marker:
            if single:
                return ["use --batch for marked stubs"]
            current = marker[1]
            if current in counts:
                problems.append("repeated task marker: " + current)
            counts[current] = 0
        elif line.strip().startswith("-- @@"):
            problems.append("malformed marker at line %d" % i)
        elif current:
            owners[i] = current
    if not counts:
        problems.append("missing -- @@ task markers")
    for line in text.splitlines():
        if not re.search(r"(?:^|:\s*)warning:", line):
            continue
        match = re.fullmatch(r"(.+?):(\d+):\d+: warning: declaration uses [`']sorry[`']", line.strip())
        tid = owners.get(int(match[2])) if match else None
        if not tid or os.path.normcase(os.path.abspath(match[1])) != os.path.normcase(os.path.abspath(path)):
            problems.append("unexpected warning: " + line)
        else:
            counts[tid] += 1
    return problems + [f"{tid}: expected one sorry warning, got {n}" for tid, n in counts.items() if n != 1]


def report(path, rc, text, batch=False, *, checked_bytes=None, out=print):
    nerr = sum(1 for ln in text.splitlines() if ERR.match(ln) or ln.startswith("error:"))
    warn = sum(1 for ln in text.splitlines() if re.search(r"(?:^|:\s*)warning:", ln))
    # Preserve non-warning/non-error info output (e.g. #print axioms, #check)
    # in --file mode before the summary line so lines[-2]/lines[-1] remain valid
    # for check_stub_log() when a single-stub receipt is emitted.
    if not batch and rc == 0 and nerr == 0:
        for ln in text.splitlines():
            if ln.strip() and not re.search(r"(?:^|:\s*)(?:warning|error):", ln):
                out("      %s" % ln)
    out("%-46s rc=%-4s error-lines=%-4d warnings=%d"
        % (os.path.basename(path), rc, nerr, warn))
    if rc != 0 or nerr:
        if batch:
            for tid, errs in sorted(attribute(path, text).items()):
                out("  ### %s" % tid)
                for e in errs[:8]:
                    out("      %s" % e)
        else:
            for ln in text.split("\n"):
                if ln.strip():
                    out("      %s" % ln)
    if checked_bytes is not None and Path(path).read_bytes() != checked_bytes:
        out("  Lean source changed during the check. Rerun on the frozen file.")
        return 1
    problems = batch_problems(path, text, raw=checked_bytes) if batch else []
    for problem in problems:
        out("  " + problem)
    if rc != 0 or nerr or problems:
        return 1
    # Preserve --file diagnostics for ordinary Lean work. Only a checked
    # single placeholder or a complete marked batch gets a release receipt.
    if checked_bytes is not None and (batch or
            (warn == 1 and not batch_problems(path, text, raw=checked_bytes, single=True))):
        out(stub_receipt(sha256(checked_bytes).hexdigest(), warn))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true",
                    help="print toolchain and LEAN_PATH, elaborate nothing")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--file")
    mode.add_argument("--batch")
    ap.add_argument("--flags", default="-DautoImplicit=false -DrelaxedAutoImplicit=false")
    ap.add_argument("--out", help="save a new UTF-8 log file without overwriting")
    a = ap.parse_args()

    lines = []

    def out(msg=""):
        lines.append(msg)

    out("LEAN_PATH entries:")
    for p in lean_path().split(os.pathsep):
        out("  %s%s" % (p, "" if os.path.isdir(p) else "   [MISSING]"))

    if a.probe:
        try:
            executable = resolve_lean()
            v = subprocess.run([executable, "--version"], cwd=repo(), capture_output=True,
                               text=True, encoding="utf-8", errors="replace")
            out("lean --version: %s" % (v.stdout or v.stderr).strip())
            emit("\n".join(lines), a.out)
            return 0 if v.returncode == 0 else 1
        except OSError as exc:
            out("lean --version: %s" % exc)
            emit("\n".join(lines), a.out)
            return 1

    target = a.file or a.batch
    if not target:
        ap.print_help()
        return 1
    if not os.path.isfile(target):
        out("missing file: %s" % target)
        emit("\n".join(lines), a.out)
        return 1

    checked_bytes = Path(target).read_bytes()
    rc, text, err = run_lean(target, a.flags.split())
    if err:
        out(err)
        emit("\n".join(lines), a.out)
        return 1
    code = report(target, rc, text, batch=bool(a.batch), checked_bytes=checked_bytes, out=out)
    emit("\n".join(lines), a.out)
    return code


if __name__ == "__main__":
    from desk_response import utf8_output

    utf8_output()
    sys.exit(main())
