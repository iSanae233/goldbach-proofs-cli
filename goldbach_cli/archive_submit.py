"""Minimal local submitter for Goldbach multi-file proof archives (.tar.gz / .zip) and folders.

Supports:
  1. Legacy Desk folder submission (default): prepare-task -> submit-direct -> GBDL v2 PUT
     (credits the main website leaderboard + merges into main).
  2. v3 Control-Plane one-step submission (--v3-token): POST /api/v1/submissions with tar.gz/GBDL.
  3. Local preflight + live task check (--dry-run) and status polling (--status).
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import io
import json
import re
import secrets
import struct
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

from .catalogue import resolve_task_problem
from .config import SITE, authenticated_login, cli_command, infer_problem_for_gap, save, submission_telemetry
from .direct_submission import register_direct
from .http_auth import NoRedirect, desk, ensure_contributor_pass
from .lean_guard import (
    BASE_IMPORTS, check_source_guards, import_allowed, parse_import_header,
    theorem_target_error, upload_private_bytes,
)
from .proof_files import (
    MAX_BUNDLE_BYTES, MAX_BUNDLE_FILES, MAX_FILE_BYTES, MAX_SUBDIR_DEPTH,
    case_collision_path, policy_limit, read_proof_source,
)

ENTRY_PATH_RE = re.compile(r"^lean/Conjectures(?:/[A-Z][A-Za-z0-9_]*){2,6}\.lean$")
BUNDLE_PATH_RE = re.compile(r"^lean/Conjectures/[A-Z][A-Za-z0-9_]*/[A-Z][A-Za-z0-9_]*(?:/[A-Z][A-Za-z0-9_]*)*\.lean$")
INVISIBLE_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _open_v3_json(req, timeout, *, submitting=False):
    from .v3_control import ApiError, _json_object

    try:
        try:
            response = urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout)
        except urllib.error.HTTPError as err:
            response = err
        with response:
            status = getattr(response, "status", 200)
            headers = getattr(response, "headers", {}) or {}
            return status, _json_object(response.read(), status, headers.get("Content-Encoding", ""))
    except (ApiError, OSError, http.client.HTTPException) as exc:
        detail = str(exc) if isinstance(exc, ApiError) else f"Connection failed ({type(exc).__name__})"
        token = (req.get_header("Authorization") or "").removeprefix("Bearer ")
        if token:
            detail = detail.replace(token, "[hidden]")
        if submitting and (not isinstance(exc, ApiError) or exc.code == "invalid_response" or exc.status >= 500):
            detail += " Check submission status before trying again."
        raise SystemExit(f"v3 request failed: {detail}") from None


def _http_json(
    method: str,
    url: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
) -> tuple[int, Any]:
    hdrs = {"Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    return _open_v3_json(req, timeout)


def detect_entry(files: dict[str, bytes], explicit_entry: str | None = None) -> str:
    """Detect or validate the entry .lean file inside the proof bundle."""
    if explicit_entry:
        if explicit_entry not in files:
            raise SystemExit(f"Explicit entry file not found in archive: {explicit_entry}")
        return explicit_entry
    candidates = [p for p in files if ENTRY_PATH_RE.fullmatch(p)]
    # Every helper must be under the entry stem. A nested helper may itself
    # match the server's two-to-six-component proof module pattern.
    if candidates:
        entry = min(candidates, key=lambda p: p.count("/"))
        if all(p == entry or p.startswith(entry[:-5] + "/") for p in candidates):
            return entry
    raise SystemExit(f"Could not uniquely infer entry file (candidates={candidates[:5]}); pass --entry-file")


def infer_gap_id(module: str, problem: str) -> str | None:
    """Infer content-addressed cut gap ID from Conjectures.Cuts.Task<24hex>."""
    m = re.fullmatch(r"Conjectures\.Cuts\.Task([0-9a-f]{24})", module)
    if m:
        return f"L-{problem}-cut-{m.group(1)}"
    return None


def validate_bundle(
    files: dict[str, bytes],
    entry: str,
    expected_statement: str | None = None,
    *,
    kind: str = "prove",
    max_file_bytes: int = MAX_FILE_BYTES,
    max_bundle_files: int = MAX_BUNDLE_FILES,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES,
    max_subdir_depth: int = MAX_SUBDIR_DEPTH,
    task_imports=None,
    verified_modules=(),
    import_prefixes=BASE_IMPORTS,
) -> tuple[list[dict[str, Any]], str]:
    """Validate bundle structure, static Lean guards, statement match, and import DAG."""
    errors: list[str] = []
    if entry not in files or not ENTRY_PATH_RE.fullmatch(entry):
        errors.append(f"missing or invalid entry file: {entry}")
    if not 1 <= len(files) <= max_bundle_files:
        errors.append(f"file count {len(files)} outside 1..{max_bundle_files}")
    collision = case_collision_path(files)
    if collision is not None:
        errors.append(f"case-insensitive path collision between {collision[0]!r} and {collision[1]!r}")
    prefix = entry[:-5] + "/"
    total = 0
    manifest: list[dict[str, Any]] = []
    mod_of = lambda p: p.removeprefix("lean/").removesuffix(".lean").replace("/", ".")
    entry_mod = mod_of(entry)
    sub_mods = {mod_of(p): p for p in files}
    imports_map: dict[str, list[str]] = {}
    allowed = set(task_imports or ())

    for rel in sorted(files):
        raw = files[rel]
        if not BUNDLE_PATH_RE.fullmatch(rel) or (rel != entry and not rel.startswith(prefix)):
            errors.append(f"disallowed path: {rel}")
        elif rel != entry and rel[len(prefix):].count("/") > max_subdir_depth:
            errors.append(f"{rel}: helper subdirectory depth exceeds {max_subdir_depth}")
        if not 1 <= len(raw) <= max_file_bytes:
            errors.append(
                f"invalid size for {rel}: {len(raw)} bytes (limit {max_file_bytes // 1024} KiB; "
                f"split larger proofs into helper modules under {prefix})"
            )
        total += len(raw)
        sha = hashlib.sha256(raw).hexdigest()
        manifest.append({"bytes": len(raw), "path": rel, "sha256": sha})

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            errors.append(f"{rel}: invalid UTF-8 ({exc})")
            continue
        if "\x00" in text:
            errors.append(f"{rel}: contains NUL byte")
        if "\r" in text:
            errors.append(f"{rel}: use LF line endings only (found CRLF or bare CR)")
        elif CONTROL_RE.search(text.replace("\n", "")):
            errors.append(f"{rel}: contains control char")
        if INVISIBLE_RE.search(text):
            errors.append(f"{rel}: contains invisible/bidi char")

        imports, header_errors = parse_import_header(text)
        errors.extend(f"{rel}:{number}: {message}" for number, message in header_errors)
        imports_map[mod_of(rel)] = [mod for _, mod in imports]
        if task_imports is not None:
            for number, mod in imports:
                if not import_allowed(mod, task_imports=allowed, bundle_modules=sub_mods,
                                      verified_modules=verified_modules, prefixes=import_prefixes):
                    errors.append(f"{rel}:{number}: import {mod!r} is not allowed")

        errors.extend(check_source_guards(
            text, len(raw), label=rel, max_file_bytes=max_file_bytes,
            target_module=entry_mod if rel == entry else None,
            expected_statement=expected_statement, kind=kind,
        ))
        if rel == entry:
            message = theorem_target_error(text, entry_mod, expected_statement, kind, strict=True)
            if message:
                errors.append(f"{rel}: {message}")

    if len(manifest) > 1 and manifest[0]["path"] != entry:
        errors.append(f"entry file {entry} must sort first (got {manifest[0]['path']})")
    if total > max_bundle_bytes:
        errors.append(f"total uncompressed size {total} exceeds {max_bundle_bytes}")

    reachable: dict[str, list[str]] = {}
    pending = [entry_mod]
    while pending:
        node = pending.pop()
        if node not in reachable:
            reachable[node] = [dep for dep in imports_map.get(node, ()) if dep in sub_mods]
            pending.extend(reachable[node])
    try:
        TopologicalSorter(reachable).prepare()
    except CycleError as exc:
        errors.append(f"import cycle involving {exc.args[1][0]}")
    unreachable = sorted(sub_mods.keys() - reachable.keys())
    if unreachable:
        errors.append(f"unreachable helper modules: {unreachable}")

    if errors:
        raise SystemExit("PREFLIGHT FAILED:\n  - " + "\n  - ".join(errors[:25]))

    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    source_sha256 = hashlib.sha256(canonical).hexdigest() if len(manifest) > 1 else manifest[0]["sha256"]
    return manifest, source_sha256


def pack_gbdl_v2(manifest: list[dict[str, Any]], files: dict[str, bytes]) -> bytes:
    """Pack single-file (GBDL v1) or multi-file (GBDL v2) proof bundle as gzip bytes."""
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=6, mtime=0) as gz:
        if len(manifest) > 1:
            gz.write(b"GBDL\x02" + struct.pack("<I", len(manifest)))
            for item in manifest:
                p = item["path"].encode("ascii")
                gz.write(struct.pack("<I", len(p)) + p)
                gz.write(bytes.fromhex(item["sha256"]) + struct.pack("<I", item["bytes"]))
                gz.write(files[item["path"]])
        else:
            raw = files[manifest[0]["path"]]
            gz.write(b"GBDL\x01" + struct.pack("<I", len(raw)) + raw + struct.pack("<I", 0))
    return buf.getvalue()


def _resolve_handle(explicit: str | None) -> str:
    if explicit:
        return explicit.strip()
    try:
        return authenticated_login()
    except (FileNotFoundError, subprocess.CalledProcessError):
        raise SystemExit("Pass --handle LOGIN or sign in with GitHub CLI (gh auth login).") from None


def _state_file_for(source_path: Path, gap_id: str, kind: str = "prove") -> Path:
    base_dir = source_path if source_path.is_dir() else source_path.parent
    suffix = "" if kind == "prove" else f"-{kind}"
    return base_dir / f".submit-state-{gap_id}{suffix}.json"


def _load_state(path: Path, gap_id: str, kind: str, problem: str | None, handle: str | None = None) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"No saved Desk receipt at {path}. Check the source location, --gap and --kind. "
                         "For a v3 submission use v3 status SUBMISSION_ID.") from None
    except (OSError, ValueError):
        raise SystemExit(f"Cannot read the submission receipt at {path}. Keep it for recovery.") from None
    if not isinstance(state, dict) or not isinstance(state.get("token"), str) or not state["token"]:
        raise SystemExit(f"Invalid submission receipt at {path}. Keep it for recovery.")
    saved_problem = state.get("problem")
    if saved_problem is not None and (not isinstance(saved_problem, str)
                                      or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", saved_problem)):
        raise SystemExit(f"Invalid problem in receipt at {path}. Keep it for recovery.")
    problem = problem or saved_problem
    for key, value in (("site", SITE), ("problem", problem), ("gap", gap_id), ("kind", kind)):
        if key in state and state[key] != value:
            raise SystemExit(f"Receipt {key} does not match this request. Check GOLDBACH_SITE, --problem, --gap and --kind.")
    if handle and state.get("handle") and str(state["handle"]).casefold() != handle.strip().casefold():
        raise SystemExit(f"Receipt at {path} belongs to another account. Use the original handle "
                         "or a separate source folder for a new submission.")
    return state


def _archive_target(gap_id, kind, problem, v3_token):
    """Check the same target that will receive the files, including v3 refutations."""
    if v3_token:
        headers = {"Authorization": f"Bearer {v3_token.strip()}"}
        _, prep = _http_json("POST", f"{SITE}/api/v1/prepare", body={"task_id": gap_id, "kind": kind},
                             headers=headers)
        from .v3_control import validate_prepared_target

        gap = validate_prepared_target(prep, gap_id, kind)
        problem = problem or gap.get("desk")
        if (not isinstance(problem, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", problem)
                or gap.get("desk", problem) != problem):
            raise SystemExit(f"Task belongs to another desk. Check --problem {gap.get('desk')}.")
    else:
        prep = desk("prepare-task", {"gap": gap_id, "kind": kind}, problem=problem)
        gap = prep.get("gap")
    if (not isinstance(gap, dict) or gap.get("id") != gap_id or prep.get("kind", kind) != kind
            or not isinstance(gap.get("statement"), str) or not gap["statement"].strip()
            or not isinstance(gap.get("file"), str) or not isinstance(gap.get("module"), str)
            or not isinstance(gap.get("imports", []), list)
            or not all(isinstance(name, str) and name for name in gap.get("imports", []))
            or gap.get("desk", problem) != problem):
        raise SystemExit("Invalid or mismatched frozen task. Check --gap, --kind and --problem before retrying.")
    if gap.get("claims_closed") or gap.get("status", "open") != "open":
        raise SystemExit("task_closed: this task no longer accepts submissions. Refresh the task list.")
    return gap


def _status_command(source, gap_id, kind, problem):
    return cli_command("submit", str(source.absolute()), "--gap", gap_id, "--problem", problem, "--kind", kind, "--status")


def submit_gap_archive(args: Any) -> int:
    """Handle a path submission. A receipt lookup never needs proof contents when --gap is given."""
    source: Path = args.archive
    kind = args.kind
    lookup = args.status or args.cancel
    gap_id = args.gap
    files = None
    if not gap_id:
        if kind == "refute":
            raise SystemExit("--gap ID is required for --kind refute")
        # v3 size limits are account-specific and arrive after target discovery.
        names = read_proof_source(source, explicit_entry=args.entry_file, names_only=bool(args.v3_token or lookup))
        entry = detect_entry(names, args.entry_file)
        if not args.v3_token:
            files = names
        module = entry.removeprefix("lean/").removesuffix(".lean").replace("/", ".")
        gap_id = infer_gap_id(module, args.problem or "goldbach")
        if not gap_id:
            raise SystemExit(f"Could not infer gap ID from {module}. Pass --gap ID and --problem DESK.")

    state_file = _state_file_for(source, gap_id, kind)
    if lookup:
        st = _load_state(state_file, gap_id, kind, args.problem, args.handle)
        problem = infer_problem_for_gap(gap_id, args.problem or st.get("problem"))
        if args.status:
            info = desk("status", {}, token=st["token"], problem=problem)
        else:
            handle = _resolve_handle(args.handle or st.get("handle"))
            auth_pass = ensure_contributor_pass(problem, handle)
            info = desk("cancel", {"gap": gap_id, "reason": "abandoned"}, token=st["token"],
                        problem=problem, auth_pass=auth_pass)
            st["cancelled"] = True
            st.pop("pending_direct", None)
            save(state_file, st)
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0

    if not source.exists():
        raise SystemExit(f"Source path does not exist: {source}")
    problem = (infer_problem_for_gap(gap_id, args.problem, fallback=None) if args.v3_token
               else resolve_task_problem(gap_id, args.problem))
    live_gap = _archive_target(gap_id, kind, problem, args.v3_token)
    problem = problem or live_gap["desk"]
    policy = {}
    tar_snapshot = None
    if args.v3_token:
        _, policy = _http_json(
            "GET", f"{SITE}/api/v1/policy", headers={"Authorization": f"Bearer {args.v3_token.strip()}"}
        )
        if (not args.dry_run and not submission_telemetry(args) and source.is_file()
                and not source.is_symlink() and source.name.lower().endswith((".tar.gz", ".tgz"))):
            # Use the very same compressed bytes for validation and transmission.
            limit = policy_limit(policy, "max_bundle_archive_bytes", 24 * 1024 * 1024)
            try:
                with source.open("rb") as stream:
                    tar_snapshot = stream.read(min(source.stat().st_size, limit) + 1)
            except OSError as exc:
                raise SystemExit(f"Cannot read proof source {source}: {exc}") from None
            if len(tar_snapshot) > limit:
                raise SystemExit(f"Compressed archive exceeds {limit} bytes.")
    explicit_entry = args.entry_file
    if files is None:
        # A standalone file may have been saved as proof.lean outside the project.
        if source.is_file() and source.suffix.lower() == ".lean" and "lean/Conjectures/" not in source.resolve().as_posix():
            explicit_entry = explicit_entry or live_gap["file"]
        files = read_proof_source(source, explicit_entry=explicit_entry, policy=policy, tar_bytes=tar_snapshot)
    entry = detect_entry(files, explicit_entry)
    module = entry.removeprefix("lean/").removesuffix(".lean").replace("/", ".")
    if live_gap["module"] != module or live_gap["file"] != entry:
        raise SystemExit(f"{'v3' if args.v3_token else 'Desk'} {kind} target mismatch: "
                         f"expected {live_gap['module']} ({live_gap['file']}), got {module} ({entry})")

    from .v3_control import Client, VerifiedModules

    manifest, source_sha256 = validate_bundle(
        files,
        entry,
        expected_statement=live_gap["statement"],
        kind=kind,
        task_imports=live_gap.get("imports") or [],
        verified_modules=VerifiedModules(Client(SITE)),
        import_prefixes=policy.get("always_allowed_import_prefixes") or BASE_IMPORTS,
        max_file_bytes=policy_limit(policy, "max_file_bytes", MAX_FILE_BYTES),
        max_bundle_files=policy_limit(policy, "max_bundle_files", MAX_BUNDLE_FILES),
        max_bundle_bytes=policy_limit(policy, "max_bundle_bytes", MAX_BUNDLE_BYTES),
        max_subdir_depth=policy_limit(policy, "max_subdir_depth", MAX_SUBDIR_DEPTH, minimum=0),
    )
    gbdl_bytes = pack_gbdl_v2(manifest, files)
    summary: dict[str, Any] = {
        "archive": str(source),
        "gap": gap_id,
        "kind": kind,
        "module": module,
        "entry_file": entry,
        "file_count": len(manifest),
        "uncompressed_bytes": sum(x["bytes"] for x in manifest),
        "gbdl_v2_gzip_bytes": len(gbdl_bytes),
        "source_sha256": source_sha256,
        "problem": problem,
        "live_claims_closed": live_gap.get("claims_closed", False),
        "statement_matched": True,
        "statement_check": "template_text",
    }

    if getattr(args, "leck", False):
        from .leck_preflight import find_lean_project, run_leck_preflight

        project_arg = getattr(args, "project", None)
        lean_dir = Path(project_arg) if project_arg else find_lean_project(source)
        if lean_dir is None:
            raise SystemExit(
                "--leck requires a Lean Lake project (lakefile.toml / lakefile.lean). "
                "Run from inside the proof repo or pass --project <path/to/lean>."
            )
        extra_mods = [p.removeprefix("lean/").removesuffix(".lean").replace("/", ".") for p in files]
        leck_res = run_leck_preflight(
            lean_dir=lean_dir,
            module=module,
            theorem=module,
            expected_statement=live_gap["statement"],
            kind=kind,
            jobs=int(getattr(args, "leck_jobs", 1) or 1),
            threads=int(getattr(args, "leck_threads", 1) or 1),
            fresh=True,
            no_build=bool(getattr(args, "leck_no_build", False)),
            leck_version=getattr(args, "leck_version", None),
            leck_bin=getattr(args, "leck_bin", None),
            extra_modules=extra_mods,
            expected_source_files=files,
        )
        summary["leck"] = leck_res
        if not leck_res.get("ok"):
            print(json.dumps({"dry_run": bool(args.dry_run), "preflight": "FAIL", **summary}, indent=2, ensure_ascii=False))
            return 1

    if args.dry_run:
        print(json.dumps({"dry_run": True, "preflight": "PASS", **summary}, indent=2, ensure_ascii=False))
        return 0

    compile_profile = getattr(args, "compile_profile", "auto") or "auto"
    telemetry = submission_telemetry(args)
    if args.v3_token:
        metadata = {
            "task_id": gap_id,
            "kind": kind,
            "model": args.model,
            "harness": args.harness,
            "harness_version": args.harness_version,
        }
        if compile_profile != "auto":
            metadata["compile_profile"] = compile_profile
        url = f"{SITE}/api/v1/submissions"
        if telemetry:
            payload = json.dumps({
                **metadata,
                **telemetry,
                "files": [{"path": path, "content_b64": base64.b64encode(raw).decode("ascii")}
                          for path, raw in files.items()],
            }).encode("utf-8")
            content_type = "application/json"
        else:
            url += "?" + urllib.parse.urlencode(metadata)
            payload = tar_snapshot if tar_snapshot is not None else gbdl_bytes
            content_type = "application/gzip"
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {args.v3_token.strip()}",
                "Content-Type": content_type,
                "Content-Length": str(len(payload)),
            },
        )
        from .v3_control import validate_submission_receipt

        _, receipt = _open_v3_json(req, 180, submitting=True)
        sub_id = validate_submission_receipt(receipt)
        base = urllib.parse.urlsplit(SITE)
        flags = () if (base.username or base.password or base.query or base.fragment) else ("--url", SITE)
        status_cmd = cli_command("v3", *flags, "status", sub_id)
        print(json.dumps({**receipt, "status_cmd": status_cmd}, ensure_ascii=False, indent=2))
        return 0

    handle = _resolve_handle(args.handle)
    prior = _load_state(state_file, gap_id, kind, problem, handle) if state_file.is_file() else None
    auth_pass = ensure_contributor_pass(problem, handle)
    status_cmd = _status_command(source, gap_id, kind, problem)
    metadata = {
        "site": SITE,
        "problem": problem,
        "gap": gap_id,
        "kind": kind,
        "module": module,
        "handle": handle,
        "source_sha256": source_sha256,
        "compile_profile": compile_profile,
    }
    if prior is not None:
        st = prior
        need_fresh_token = (
            bool(getattr(args, "replace", False))
            or bool(st.get("cancelled"))
            or st.get("compile_profile", "auto") != compile_profile
            or (bool(st.get("uploaded")) and st.get("source_sha256") != source_sha256)
        )
    else:
        st = {**metadata, "token": secrets.token_urlsafe(32), "uploaded": False}
        save(state_file, st)
        need_fresh_token = False

    body: dict[str, Any] = {
        "gap": gap_id,
        "kind": kind,
        "module": module,
        "statement_sha256": hashlib.sha256(live_gap["statement"].encode("utf-8")).hexdigest(),
        "source_sha256": source_sha256,
        "kproof_sha256": None,
        "agent": {
            "model": args.model,
            "harness": args.harness,
            "harness_version": args.harness_version,
            **telemetry,
        },
    }
    if len(manifest) > 1:
        body["files"] = manifest
    if compile_profile != "auto":
        body["compile_profile"] = compile_profile

    token, receipt = register_direct(
        state_file, st, body, problem=problem, handle=handle, replace=need_fresh_token,
        register=lambda key: desk("submit-direct", body, token=key, problem=problem, auth_pass=auth_pass),
    )
    replaced_submission_id = st.get("submission_id") if token != st["token"] else None
    st = {
        **metadata, "token": token, "submission_id": receipt["submission_id"],
        "uploaded": bool(receipt.get("already_received")),
    }
    save(state_file, st)

    if st["uploaded"]:
        print(json.dumps({"already_received": True, **receipt, "status_cmd": status_cmd}, indent=2, ensure_ascii=False))
        return 0

    upload_res = upload_private_bytes(receipt["upload_url"], receipt["upload_ticket"], gbdl_bytes)

    st["uploaded"] = True
    save(state_file, st)

    out_payload: dict[str, Any] = {
        "submitted": True,
        "gap": gap_id,
        "kind": kind,
        "submission_id": receipt["submission_id"],
        "points_locked": receipt.get("points"),
        "compile_profile": compile_profile,
        "upload": upload_res,
        "status_cmd": status_cmd,
    }
    if replaced_submission_id:
        out_payload["replaced_submission_id"] = replaced_submission_id
    print(json.dumps(out_payload, indent=2, ensure_ascii=False))
    return 0
