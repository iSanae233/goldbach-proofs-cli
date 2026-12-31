"""Lean 证明本地静态守卫、保密包上传与防泄露钩子。

【设计意图】
在证明上传到核验服务器前先于本地拦截 `sorry`、禁用公理、双引号、非法导入与控制字符，避免贡献者误触封号红线，并将打包上传和 Git 防误推逻辑独立隔离。

【核心实现】
- `local_check_proof()`：执行与服务端一致的静态规则预检，提前暴露违规语法与超限体积。
- `write_bundle_gzip()`、`upload_private_bundle()`、`install_pre_push_hook()`：打包上传保密证明，并安装 pre-push 钩子防止未过审分支被意外推到公开仓。
"""

import gzip
import re
import struct
import subprocess
import urllib.error
import urllib.request

from .config import SITE
from .http_auth import NoRedirect, _desk_response, _error_json, staging_auth_header


_GUARD_BOUND_L = r"(?<![A-Za-z0-9_])"
_GUARD_BOUND_R = r"(?![A-Za-z0-9_])"

# Lean accepts both "native_decide" and "decide +native". Match whole words
# so that identifiers such as Hpi18mEmptyAlternative remain usable.
FORBIDDEN_DECIDE_RE = re.compile(r"\b(?:native_decide|native|bv_decide)\b")

DEFAULT_FORBIDDEN = re.compile("".join([
    r'"|[«»]|simproc|builtin_|ofReduce|reduceNat|reduceBool|', FORBIDDEN_DECIDE_RE.pattern,
    r"|" + _GUARD_BOUND_L + r"(?:Lean|System|IO|Elab|Meta|Lake|FS|Process|EIO)" + _GUARD_BOUND_R,
    r"|_root_" + _GUARD_BOUND_R + r"|RealWorld|BaseIO|include_str|notation|polyrith|initialize|run_cmd|run_tac|run_elab|run_meta|by_elab",
    r"|" + _GUARD_BOUND_L + r"elab|" + _GUARD_BOUND_L + r"macro|" + _GUARD_BOUND_L + r"syntax" + _GUARD_BOUND_R + r"|" + _GUARD_BOUND_L + r"attribute" + _GUARD_BOUND_R,
    r"|" + _GUARD_BOUND_L + r"axiom" + _GUARD_BOUND_R + r"|" + _GUARD_BOUND_R[:0] + _GUARD_BOUND_L + r"opaque" + _GUARD_BOUND_R + r"|unsafe|" + _GUARD_BOUND_L + r"partial" + _GUARD_BOUND_R + r"|sorry|" + _GUARD_BOUND_L + r"admit" + _GUARD_BOUND_R,
    r"|#[a-z_][a-z_]{2,}|implemented_by|extern",
    r"|`\([a-z]+\||\$\(|%\[|@\[|register_|declare_|lcProof|lcUnreachable|" + _GUARD_BOUND_L + r"infix|" + _GUARD_BOUND_L + r"prefix" + _GUARD_BOUND_R + r"|" + _GUARD_BOUND_L + r"postfix" + _GUARD_BOUND_R,
    r"|set_option|binder_predicate|unif_hint|^\s*add_\w+|unseal|compile_inductive|irreducible_def",
]), re.MULTILINE)


# Match the gaps checked by CI's TIGHT_PERCENT_RE without consuming either
# operand. The same rule can insert both missing spaces in chains like i%p%q.
_MISSING_MODULO_SPACE = re.compile(r"(?<=[A-Za-z0-9_])(?=%)|(?<=%)(?=[A-Za-z0-9_])")


def space_modulo(text: str) -> str:
    """Space template operands, including parenthesized ones. Never rewrite uploads."""
    return _MISSING_MODULO_SPACE.sub(" ", text).replace(")%", ") %").replace("%(", "% (")


_GUARD_SIMP_ATTR = re.compile(r"@\[(?:local )?simp\]")
_GUARD_LIMIT_OPTION = re.compile(
    r"set_option (maxRecDepth|maxHeartbeats|synthInstance\.maxSize|synthInstance\.maxHeartbeats) ([0-9]+) in(?![A-Za-z0-9_])"
)

# Empirically calibrated across all 29,106 accepted .lean files in main (0.00% false positives).
SET_OPTION_BOUNDS: dict[str, tuple[int, int]] = {
    "maxHeartbeats": (0, 1_000_000_000),
    "maxRecDepth": (1, 2_000_000),
    "synthInstance.maxHeartbeats": (1, 500_000),
    "synthInstance.maxSize": (1, 2_048),
}
MAX_HEARTBEATS_OPTION_OCCURRENCES_PER_FILE = 1_000
TACTIC_BOMB_RE = re.compile(
    r"\b(?:interval_cases|fin_cases)\b[^\n;]*(?:\n[^\n;]*){0,3}?<;>\s*try\s*\(?\s*decide(?!\s*\+\s*kernel)\b"
)

_LEAN_COMMENT_OUTSIDE_RE = re.compile(r"--|/-")
_LEAN_COMMENT_INSIDE_RE = re.compile(r"/-|-/")


def strip_lean_comments(text: str) -> str:
    """Strip Lean `--` line comments and nested `/- ... -/` block comments while preserving newlines."""
    if "--" not in text and "/-" not in text:
        return text
    out: list[str] = []
    pos = 0
    depth = 0
    n = len(text)
    while pos < n:
        if depth == 0:
            m = _LEAN_COMMENT_OUTSIDE_RE.search(text, pos)
            if not m:
                out.append(text[pos:])
                break
            out.append(text[pos : m.start()])
            if m.group(0) == "--":
                nl = text.find("\n", m.end())
                if nl == -1:
                    break
                pos = nl
            else:
                depth = 1
                pos = m.end()
        else:
            m = _LEAN_COMMENT_INSIDE_RE.search(text, pos)
            if not m:
                out.append("\n" * text.count("\n", pos))
                break
            out.append("\n" * text.count("\n", pos, m.start()))
            if m.group(0) == "/-":
                depth += 1
            else:
                depth -= 1
                if depth == 0:
                    out.append(" ")
            pos = m.end()
    return "".join(out)


_FROZEN_CLOSURE = re.compile(r"(?<![\w'.])_root_(?=\.closure(?:[\s()]|$))")


def mask_frozen_closure(text, module, statement, kind):
    """Return a token-scan copy only. Never normalize the submitted declaration."""
    if (kind not in ("prove", "refute") or not module or not statement
            or "_root_.closure" not in text or "_root_.closure" not in statement):
        return text
    neg = "¬ " if kind == "refute" else ""
    prefix = f"theorem {module} : {neg}("
    signature = prefix + statement + ") := by"
    start = text.find(signature)
    if start < 0 or (start and text[start - 1] != "\n"):
        return text
    end = start + len(signature)
    if end < len(text) and not text[end].isspace():
        return text
    # A copy inside a comment or a second target is not an official declaration.
    source = strip_lean_comments(text)
    targets = [m for m in _THEOREM_DECL.finditer(source) if m[1] == module]
    if (len(targets) != 1 or not source.startswith(signature, targets[0].start())
            or source.count("\n", 0, targets[0].start()) != text.count("\n", 0, start)):
        return text
    pos = start + len(prefix)
    return text[:pos] + _FROZEN_CLOSURE.sub("      ", statement) + text[pos + len(statement):]


def check_source_guards(
    text: str,
    raw_len: int,
    *,
    label: str = "",
    max_file_bytes: int = 128 * 1024,
    forbidden_re: re.Pattern[str] | None = DEFAULT_FORBIDDEN,
    target_module=None,
    expected_statement=None,
    kind=None,
) -> list[str]:
    """Scan raw lines including comments. V3 supplies its own policy-driven token scan."""
    errors: list[str] = []
    prefix = f"{label}:" if label else "line "
    lines = [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]
    scan = mask_frozen_closure(text, target_module, expected_statement, kind)
    token_lines = lines if scan is text else scan.split("\n")
    max_hb_count = 0
    for line_no, ln in enumerate(lines, 1):
        if forbidden_re is not None:
            cleaned = _GUARD_SIMP_ATTR.sub("", _GUARD_LIMIT_OPTION.sub("", token_lines[line_no - 1]))
            bad = forbidden_re.search(cleaned)
            if bad:
                token = bad.group(0).strip()
                if label:
                    errors.append(f"{prefix}{line_no}: forbidden token {token!r}")
                else:
                    errors.append(f'line {line_no}: "{token}" is not allowed in a proof file (code or comment).')
        if "%" in ln and _MISSING_MODULO_SPACE.search(ln):
            errors.append(f"{prefix}{line_no}: operator '%' must be surrounded by spaces (use x % y or Nat.mod x y)")
        for opt_m in _GUARD_LIMIT_OPTION.finditer(ln):
            opt_name = opt_m.group(1)
            digits = opt_m.group(2).lstrip("0") or "0"
            lo, hi = SET_OPTION_BOUNDS[opt_name]
            opt_val = digits if len(digits) <= 20 else digits[:20] + "…"
            if len(digits) > len(str(hi)) or not lo <= int(digits) <= hi:
                errors.append(
                    f"{prefix}{line_no}: set_option {opt_name} {opt_val} in is out of allowed range [{lo}, {hi}]"
                )
            if opt_name == "maxHeartbeats":
                max_hb_count += 1
    if raw_len <= max_file_bytes and max_hb_count > MAX_HEARTBEATS_OPTION_OCCURRENCES_PER_FILE:
        file_prefix = f"{label}: " if label else ""
        errors.append(
            f"{file_prefix}contains {max_hb_count} set_option maxHeartbeats lines "
            f"(max {MAX_HEARTBEATS_OPTION_OCCURRENCES_PER_FILE})"
        )
    if ("interval_cases" in text or "fin_cases" in text) and "decide" in text:
        stripped = strip_lean_comments(text)
        bomb = TACTIC_BOMB_RE.search(stripped)
        if bomb:
            line_no = stripped[: bomb.start()].count("\n") + 1
            errors.append(
                f"{prefix}{line_no}: disallowed proof-bomb pattern 'interval_cases/fin_cases <;> try decide' "
                "(without +kernel): filter invalid cases first (e.g. omega/norm_num) or use 'decide +kernel' "
                "(split large ranges into chunks to avoid kernel peak-memory spikes)"
            )
    return errors


_GUARD_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


_GUARD_INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


_GUARD_IMPORT_LINE = re.compile(r"^\s*(?:public\s+)?import\s+([A-Za-z0-9_.]+)\s*$")
_GUARD_IMPORT_WORD = re.compile(r"^\s*(?:public\s+)?import\b")
BASE_IMPORTS = ("Mathlib", "Main", "Statements", "Lib.", "New.", "ResearchSupport.Defs")


def parse_import_header(text: str):
    """Match the server's optional module header and skip nested comments, preserving line numbers."""
    imports = []
    errors = []
    first_line = True
    header = True
    for number, line in enumerate(strip_lean_comments(text).splitlines(), 1):
        if not line.strip():
            continue
        if first_line and line.strip() == "module":
            first_line = False
            continue
        first_line = False
        match = _GUARD_IMPORT_LINE.fullmatch(line)
        if header and match:
            imports.append((number, match.group(1)))
        else:
            header = False
            if _GUARD_IMPORT_WORD.match(line):
                errors.append((number, "malformed import or import outside the file header"))
    return imports, errors


def import_allowed(mod, *, task_imports, bundle_modules, verified_modules=(), prefixes=BASE_IMPORTS):
    return (
        mod in bundle_modules or mod in task_imports
        or mod == "Mathlib" or mod.startswith("Mathlib.")
        or any((mod.startswith(p) if p.endswith(".") else mod == p) for p in prefixes)
        or ("ResearchSupport.GRH" in task_imports and mod.startswith("ResearchSupport.GRHSource."))
        or mod in verified_modules
    )


_THEOREM_DECL = re.compile(
    r"(?m)^[ \t]*(?:@\[(?:local )?simp\]\s+)?(?:(?:private|protected)\s+)?theorem\s+([\w'.]+)"
)


def theorem_target_error(text, module, statement=None, kind="prove", *, strict=False):
    """Check the frozen template text, leaving elaboration and equality to Lean.

    Path uploads require the named template. Git and v3 also support custom
    declarations, so compare only an identifiable template there. Cut targets
    intentionally have extra hypotheses and a different declaration name.
    """
    source = strip_lean_comments(text)
    declarations = list(_THEOREM_DECL.finditer(source))
    if not declarations:
        return "missing theorem declaration"
    if not module or kind == "cut":
        return None
    target = next((decl for decl in declarations if module == decl[1]), None)
    if target is None:
        target = next((decl for decl in declarations if module.endswith("." + decl[1])), None)
    if target is None:
        return f"missing theorem {module}" if strict else None
    if not statement:
        return None

    rest = source[target.end():].lstrip()
    if not strict and not rest.startswith(":"):
        return None
    mismatch = (f"theorem {module} does not match the frozen statement for {kind}. "
                f"Keep the declaration from prepare --kind {kind} and edit its proof.")
    if not rest.startswith(":"):
        return mismatch
    rest = space_modulo(rest[1:]).lstrip()
    expected = space_modulo(strip_lean_comments(statement)).strip()
    if not strict:
        # Git and v3 accept reindented declarations.
        expected, rest = " ".join(expected.split()), " ".join(rest.split())
    wrappers = 0
    if kind == "refute":
        negation = re.match(r"(?:\(\s*)*(?:¬|Not\b)\s*", rest)
        if not negation:
            return mismatch
        wrappers = negation[0].count("(")
        rest = rest[negation.end():]
    # Match the entire annotation up to the proof delimiter. Searching for the
    # first ':=' alone breaks frozen statements containing a let binding.
    before, found, after = rest.partition(expected) if expected else ("", "", "")
    if not found or before.replace("(", "").strip():
        return mismatch
    ending = re.match(r"(?:\s*\))*\s*:=", after)
    if not ending or ending[0].count(")") != wrappers + before.count("("):
        return mismatch
    return None


_COMMUNITY_MODULE = re.compile(r"Conjectures(?:\.[A-Z][A-Za-z0-9_]*){2,}")


BUNDLE_MAGIC = b"GBDL\x01"


MAX_PROOF_BYTES = 128 * 1024
MAX_SUBDIR_DEPTH = 3


def _check_proof_size(size):
    if not size:
        raise SystemExit("REFUSED: the proof file is empty.")
    if size > MAX_PROOF_BYTES:
        raise SystemExit(
            f"REFUSED: the proof file exceeds {MAX_PROOF_BYTES} bytes (128 KiB). "
            "Split larger proofs into helper modules under <entry>/ and submit as a structured directory or archive via `submit`."
        )


def local_check_proof(lean_bytes, gap, repo_root, *, bundle_modules=(), require_theorem=True, kind=None):
    _check_proof_size(len(lean_bytes))
    try:
        text = lean_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise SystemExit("REFUSED: the proof file is not valid UTF-8 text.") from None
    if "\0" in text:
        raise SystemExit("REFUSED: the proof file holds a NUL byte.")
    if "\r" in text:
        raise SystemExit("REFUSED: the proof file must use LF line endings. Convert CRLF to LF and recommit.")
    if _GUARD_CONTROL.search(text.replace("\n", "")):
        raise SystemExit("REFUSED: the proof file holds control characters.")
    if _GUARD_INVISIBLE.search(text):
        raise SystemExit("REFUSED: the proof file holds invisible or direction-changing characters.")

    allowed = set(gap.get("imports") or ())
    imports, header_errors = parse_import_header(text)
    if header_errors:
        number, message = header_errors[0]
        raise SystemExit(f"REFUSED: line {number}: {message}")
    for number, mod in imports:
        if not import_allowed(mod, task_imports=allowed, bundle_modules=bundle_modules) and not (
            _COMMUNITY_MODULE.fullmatch(mod)
            and mod != gap.get("module")
            and not (bundle_modules and mod.startswith(gap["module"] + "."))
            and _has_community_source(repo_root, mod)
        ):
            raise SystemExit(
                f"REFUSED: line {number}: import {mod} is not allowed "
                "(use Mathlib, the pinned GRH modules, modules permitted by gap.imports, "
                "or verified community modules on main)."
            )

    guard_errors = check_source_guards(
        text,
        len(lean_bytes),
        label="",
        max_file_bytes=MAX_PROOF_BYTES,
        target_module=gap.get("module") if require_theorem else None,
        expected_statement=gap.get("statement"),
        kind=kind,
    )
    if guard_errors:
        raise SystemExit("REFUSED: " + guard_errors[0])
    if require_theorem:
        message = theorem_target_error(text, gap.get("module"), gap.get("statement") if kind else None, kind)
        if message:
            raise SystemExit("REFUSED: " + message)
    return [mod for _, mod in imports]


def _has_community_source(repo_root, mod):
    path = "lean/" + mod.replace(".", "/") + ".lean"
    if (repo_root / path).is_file():
        return True

    # submit_private requires a clean checkout. An existing community module
    # outside the sparse cone can be tracked but absent on disk. Only accept
    # an exact, stage-zero regular file with the skip-worktree tag (S).
    try:
        entry = subprocess.check_output(
            ["git", "ls-files", "-t", "--stage", "-z", "--", path],
            cwd=repo_root, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return False
    meta, _, name = entry.partition(b"\t")
    return (
        name == path.encode("ascii") + b"\0"
        and re.fullmatch(rb"S 100(?:644|755) [0-9a-f]+ 0", meta) is not None
    )


def read_submission_sources(repo_root, base, head, gap, kind):
    raw = subprocess.check_output([
        "git", "diff", "--raw", "--no-renames", "--no-abbrev", "--ignore-submodules=none",
        "-z", base, head, "--",
    ], cwd=repo_root)
    fields = raw.decode("utf-8", "surrogateescape").split("\0")[:-1]
    changes = {path: meta.split() for meta, path in zip(fields[::2], fields[1::2])}
    entry = gap["file"]
    if len(changes) == 1 and entry in changes and changes[entry][-1] == "A":
        # A clean checkout may still differ from the commit (e.g. text eol=crlf).
        # Hash, validate and upload the same blob as the multi-file path.
        _, mode, _, blob, _ = changes[entry]
        if mode not in ("100644", "100755"):
            raise SystemExit(f"Unexpected file mode for proof: {entry!r}")
        _check_proof_size(int(subprocess.check_output(["git", "cat-file", "-s", blob], cwd=repo_root)))
        source = subprocess.check_output(["git", "cat-file", "blob", blob], cwd=repo_root)
        local_check_proof(source, gap, repo_root, kind=kind)
        return {entry: source}
    if kind not in ("prove", "refute") or entry not in changes or not 2 <= len(changes) <= 128:
        raise SystemExit("The task branch must add the assigned Lean file and up to 127 helper files.")
    prefix = entry.removesuffix(".lean") + "/"
    seen_folded: dict[str, str] = {}
    seen_dirs: dict[str, str] = {}
    for path, (_, mode, _, _, status) in changes.items():
        if (mode != "100644" or status != "A" or (path != entry and not path.startswith(prefix))
                or not re.fullmatch(r"lean/(?:[A-Z][A-Za-z0-9_]*/)*[A-Z][A-Za-z0-9_]*\.lean", path)):
            raise SystemExit(f"Unexpected change in proof folder submission: {path!r}")
        if path != entry and path[len(prefix):].count("/") > MAX_SUBDIR_DEPTH:
            raise SystemExit(f"Helper subdirectory depth exceeds {MAX_SUBDIR_DEPTH}: {path!r}")
        folded = path.casefold()
        existing_rel = seen_folded.get(folded)
        if existing_rel is not None and existing_rel != path:
            raise SystemExit(f"REFUSED: case-insensitive path collision between {existing_rel!r} and {path!r}.")
        seen_folded[folded] = path
        parts = path.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            pfolded = parent.casefold()
            existing_dir = seen_dirs.get(pfolded)
            if existing_dir is not None and existing_dir != parent:
                raise SystemExit(
                    f"REFUSED: case-insensitive directory collision between {existing_dir!r} and {parent!r}."
                )
            seen_dirs[pfolded] = parent

    modules = {path.removeprefix("lean/").removesuffix(".lean").replace("/", ".") for path in changes}
    sources = {}
    imports_map = {}
    total = 0
    for path in sorted(changes):
        blob = changes[path][3]
        size = int(subprocess.check_output(["git", "cat-file", "-s", blob], cwd=repo_root))
        total += size
        if not 1 <= size <= MAX_PROOF_BYTES or total > 16 * 1024 * 1024:
            raise SystemExit(
                f"Proof folder exceeds source size limits (128 KiB/file, 16 MiB total) or contains an empty file: {path}"
            )
        source = subprocess.check_output(["git", "cat-file", "blob", blob], cwd=repo_root)
        imports = local_check_proof(
            source, gap, repo_root, bundle_modules=modules, require_theorem=path == entry, kind=kind,
        )
        mod = path.removeprefix("lean/").removesuffix(".lean").replace("/", ".")
        imports_map[mod] = [other for other in imports if other in modules]
        sources[path] = source

    entry_mod = entry.removeprefix("lean/").removesuffix(".lean").replace("/", ".")
    visiting = set()
    done = set()

    def _visit(mod):
        if mod in visiting:
            raise SystemExit(f"REFUSED: import cycle involving {mod} in structured proof bundle.")
        if mod in done:
            return
        visiting.add(mod)
        for dep in imports_map.get(mod, ()):
            _visit(dep)
        visiting.remove(mod)
        done.add(mod)

    _visit(entry_mod)
    unreachable = sorted(modules - done)
    if unreachable:
        raise SystemExit(f"REFUSED: unreachable helper modules not imported from {entry_mod}: {unreachable}")
    return sources


def write_bundle_gzip(dest_gz, lean_bytes, *, files=(), sources=None):
    with dest_gz.open("wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, compresslevel=6, mtime=0) as gz:
            if files:
                gz.write(b"GBDL\x02" + struct.pack("<I", len(files)))
                for item in files:
                    path = item["path"].encode("utf-8")
                    gz.write(struct.pack("<I", len(path)) + path)
                    gz.write(bytes.fromhex(item["sha256"]) + struct.pack("<I", item["bytes"]))
                    gz.write(sources[item["path"]])
                return
            gz.write(BUNDLE_MAGIC)
            gz.write(struct.pack("<I", len(lean_bytes)))
            gz.write(lean_bytes)
            gz.write(struct.pack("<I", 0))


def upload_private_bundle(upload_url, upload_ticket, bundle_gz_path):
    with bundle_gz_path.open("rb") as body:
        return upload_private_bytes(upload_url, upload_ticket, body, size=bundle_gz_path.stat().st_size)


def upload_private_bytes(upload_url, upload_ticket, body, *, size=None):
    """Use identical transport, redaction and error handling for Git and path uploads."""
    total_size = len(body) if size is None else size
    if total_size > 128 * 1024 * 1024:
        raise SystemExit(
            f"Compressed submission bundle ({total_size / (1024 * 1024):.1f} MiB) exceeds the 128 MiB upload limit."
        )
    headers = {
        "Content-Type": "application/gzip",
        "Content-Length": str(total_size),
        "X-Goldbach-Upload-Ticket": upload_ticket,
    }
    staging_auth = staging_auth_header()
    if staging_auth and isinstance(upload_url, str) and upload_url.startswith(SITE + "/"):
        headers["X-Goldbach-Staging-Auth"] = staging_auth
    request = urllib.request.Request(
        upload_url,
        data=body,
        method="PUT",
        headers=headers,
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=300) as response:
            return _desk_response("upload", response)
    except urllib.error.HTTPError as error:
        body = _error_json(error, 64 * 1024)
        detail = body.get("error", "upload_failed") if body is not None else None
        if not isinstance(detail, str):
            detail = f"HTTP {error.code}"
        if detail == "static_guard_failed":
            message = body.get("message")
            if not isinstance(message, str) or not message.strip():
                reasons = body.get("details")
                message = "; ".join(
                    s.strip() for s in reasons if isinstance(s, str) and s.strip()
                ) if isinstance(reasons, list) else ""
            if message and message.strip() != detail:
                detail += ": " + message.strip()
        for secret in (upload_ticket, staging_auth):
            if secret:
                detail = detail.replace(secret, "[redacted]")
        detail = "".join(c if c.isprintable() else " " for c in detail)[:2080]
        raise SystemExit(f"Private bundle upload failed ({error.code}): {detail}") from None
    except (urllib.error.URLError, TimeoutError) as error:
        reason = getattr(error, "reason", error)
        raise SystemExit(f"Could not upload proof bundle to verification server: {reason}") from None


def install_pre_push_hook(git_dir):
    hooks_dir = git_dir / "hooks"
    hook_path = hooks_dir / "pre-push"
    if hook_path.exists():
        return
    try:
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook_path.write_text(
            "#!/bin/sh\n"
            "# Installed by Goldbach CLI claim to keep unaccepted proofs confidential.\n"
            "if [ \"${GOLDBACH_ALLOW_PUBLIC_PUSH:-0}\" = \"1\" ]; then exit 0; fi\n"
            "remote_url=\"$2\"\n"
            "case \"$remote_url\" in\n"
            "  *github.com*)\n"
            "    while read local_ref local_sha remote_ref remote_sha; do\n"
            "      case \"$local_ref\" in\n"
            "        refs/heads/goldbach/*)\n"
            "          echo \"Blocked push of unverified proof branch '$local_ref' to GitHub.\" >&2\n"
            "          echo \"Use the same Goldbach CLI as for claim to submit confidentially: submit --model <MODEL> --harness <HARNESS>\" >&2\n"
            "          echo \"(Set GOLDBACH_ALLOW_PUBLIC_PUSH=1 only if intentionally opening a public PR.)\" >&2\n"
            "          exit 1\n"
            "          ;;\n"
            "      esac\n"
            "    done\n"
            "    ;;\n"
            "esac\n"
            "exit 0\n",
            encoding="utf-8",
        )
        hook_path.chmod(0o755)
    except OSError:
        pass
