"""Goldbach v3 Control-Plane CLI (/api/v1/*) — zero external dependencies.

Supports zero-PR task publishing & lifecycle management (task add/update/close/reopen/move/visibility/delete),
route management (route add/delete), token auth (login/whoami), and one-step v3 proof/refute submissions.
Invoked either via `python goldbach_cli.py v3 ...` or standalone `python gb_cli.py ...` / `gb ...`.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import math
import os
import re
import socket
import struct
import sys
import time
import zlib
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from ._version import __version__
from .config import (
    COMPILE_PROFILES, DEFAULT_SITE, GAP_ID, SITE, add_telemetry_arguments, site_name, submission_telemetry, utf8_stdio,
)
from .http_auth import LEGACY_SITES, load_latest_cached_contributor_pass
from .lean_guard import (
    BASE_IMPORTS, FORBIDDEN_DECIDE_RE, check_source_guards, import_allowed, parse_import_header, space_modulo,
    DEFAULT_FORBIDDEN, theorem_target_error,
)
from .proof_files import policy_limit, read_proof_source, write_prepared_template

DEFAULT_URL = DEFAULT_SITE
MAX_FULL_TASK_LIST_LIMIT = 50
CLI_USER_AGENT = f"goldbach-proofs-cli-v3/{__version__}"

ALLOWED_ATTR_RE = re.compile(r"@\[(?:local\s+)?simp\]")
ALLOWED_SET_OPTION_RE = re.compile(
    r"set_option\s+(?:maxRecDepth|maxHeartbeats|synthInstance\.maxSize|synthInstance\.maxHeartbeats)\s+\d+\s+in\b"
)
INVISIBLE_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def config_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "goldbach-v3"


def state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    d = base / "goldbach-v3"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_config() -> dict[str, Any]:
    p = config_dir() / "config.json"
    if not p.is_file():
        return {}
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(obj, dict) or any(not isinstance(obj.get(k, ""), str) for k in ("url", "token", "unix_socket")):
            return {}
        return obj
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict[str, Any]) -> Path:
    p = config_dir() / "config.json"
    p.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    from .config import save
    save(p, cfg)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return p


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, unix_socket: str, timeout: float = 60.0):
        super().__init__("localhost", timeout=timeout)
        self._unix_socket = unix_socket

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._unix_socket)
        self.sock = sock


class ApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, details: Any = None):
        super().__init__(f"HTTP {status} ({code}): {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def api_request(url, headers, *, method="GET", body=None):
    # Authentication is for the original API endpoint only.
    req = Request(url, data=body, method=method)
    for name, value in headers.items():
        if name.lower() in ("authorization", "x-goldbach-auth", "x-goldbach-staging-auth"):
            req.add_unredirected_header(name, value)
        else:
            req.add_header(name, value)
    return req


def _json_object(raw: bytes, status: int, encoding: str) -> dict:
    """Do not turn an HTML login page, truncated gzip or JSON error into a successful response."""
    if status in (202, 204) and not raw.strip():
        return {}
    try:
        if encoding.strip().lower() == "gzip":
            raw = gzip.decompress(raw)
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Expected an object")
    except (ValueError, OSError, EOFError, zlib.error) as exc:
        kind = "HTML page" if raw.lstrip().startswith(b"<") else "invalid or incomplete JSON"
        raise ApiError(status, "invalid_response", f"Received {kind}. Check the server URL and proxy.") from exc
    if not 200 <= status < 300:
        hint = str(value.get("hint") or "")
        code = str(value.get("error") or "http_error")
        message = str(value.get("message") or value.get("reason") or hint or code)
        if hint and hint not in message:
            message += f" ({hint})"
        raise ApiError(status, code, message, value.get("details"))
    return value


def _valid_index(value):
    return isinstance(value, dict) and all(
        isinstance(name, str) and name and isinstance(digest, str) and re.fullmatch("[0-9a-fA-F]{64}", digest)
        for name, digest in value.items()
    )


class Client:
    def __init__(self, base_url: str, token: str = "", unix_socket: str = "", contributor_pass: str = ""):
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.unix_socket = unix_socket.strip()
        self.contributor_pass = contributor_pass.strip()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 60.0,
    ) -> Any:
        if params:
            clean_params = {k: v for k, v in params.items() if v is not None and v != ""}
            if clean_params:
                path = f"{path}?{urlencode(clean_params)}"
        headers: dict[str, str] = {
            "User-Agent": CLI_USER_AGENT,
            "Accept-Encoding": "gzip",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        elif self.contributor_pass:
            headers["X-Goldbach-Auth"] = self.contributor_pass
        if extra_headers:
            for hk, hv in extra_headers.items():
                if hv is not None and hv != "":
                    headers[hk] = str(hv)
        body: bytes | None = raw_body
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif content_type:
            headers["Content-Type"] = content_type

        cenc = ""
        retry_attempts = 3 if method.upper() == "GET" and not self.unix_socket else 1
        for attempt in range(retry_attempts):
            retry_after_hdr = None
            if self.unix_socket:
                conn = UnixHTTPConnection(self.unix_socket, timeout=timeout)
                try:
                    conn.request(method, path, body=body, headers=headers)
                    resp = conn.getresponse()
                    status = resp.status
                    raw = resp.read()
                    cenc = resp.getheader("Content-Encoding") or ""
                finally:
                    conn.close()
            else:
                url = self.base_url + path
                req = api_request(url, headers, method=method, body=body)
                host = urlparse(url).hostname or ""
                opener = build_opener(ProxyHandler({})) if host in ("127.0.0.1", "localhost", "::1") else None
                try:
                    ctx = opener.open(req, timeout=timeout) if opener else urlopen(req, timeout=timeout)
                    with ctx as resp:
                        status = resp.status
                        raw = resp.read()
                        cenc = resp.headers.get("Content-Encoding") or ""
                except HTTPError as err:
                    status = err.code
                    retry_after_hdr = err.headers.get("Retry-After") if err.headers else None
                    with err:
                        raw = err.read()
                    cenc = (err.headers.get("Content-Encoding") or "") if err.headers else ""
                except URLError as err:
                    raise ApiError(0, "connection_error", f"Cannot reach {site_name(url)}: {err.reason}") from None
            if attempt + 1 < retry_attempts and status in (429, 502, 503, 504):
                delay = float(min(4, attempt + 1))
                if status == 429 and retry_after_hdr:
                    try:
                        parsed_ra = float(str(retry_after_hdr).strip())
                        if parsed_ra > 0:
                            delay = min(60.0, max(1.0, parsed_ra))
                    except ValueError:
                        pass
                if status == 429 or delay >= 2.0:
                    print(
                        f"Server returned HTTP {status}; waiting {delay:g}s before retry "
                        f"({attempt + 1}/{retry_attempts - 1})...",
                        file=sys.stderr,
                    )
                time.sleep(delay)
                continue
            break

        return _json_object(raw, status, cenc)

    def fetch_verified_imports(self, *, cache_dir: Path | None = None, timeout: float = 60.0) -> dict[str, str]:
        """Fetch /verified-imports.json with gzip + ETag/If-None-Match disk cache (304 & 302 CDN aware)."""
        cdir = cache_dir or (
            Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "goldbach" / "verified-imports-v1"
        )
        key = hashlib.sha256((self.unix_socket or self.base_url).encode("utf-8")).hexdigest()[:16]
        data_file = cdir / f"{key}.json"
        meta_file = cdir / f"{key}.etag"

        cached_data: dict[str, str] | None = None
        cached_etag = ""
        try:
            if data_file.is_file() and meta_file.is_file():
                raw_etag = meta_file.read_text(encoding="utf-8").strip()
                if raw_etag:
                    loaded = json.loads(data_file.read_text(encoding="utf-8"))
                    if _valid_index(loaded):
                        cached_data = loaded
                        cached_etag = raw_etag
        except (OSError, ValueError):
            cached_data = None
            cached_etag = ""

        headers: dict[str, str] = {
            "User-Agent": CLI_USER_AGENT,
            "Accept-Encoding": "gzip",
        }
        if cached_etag:
            headers["If-None-Match"] = cached_etag

        path = "/verified-imports.json"
        status = 0
        raw = b""
        cenc = ""
        resp_etag = ""
        if self.unix_socket:
            conn = UnixHTTPConnection(self.unix_socket, timeout=timeout)
            try:
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                status = resp.status
                raw = resp.read()
                cenc = resp.getheader("Content-Encoding") or ""
                resp_etag = (resp.getheader("ETag") or "").strip()
            finally:
                conn.close()
        else:
            url = self.base_url + path
            req = Request(url, headers=headers, method="GET")
            host = urlparse(url).hostname or ""
            opener = build_opener(ProxyHandler({})) if host in ("127.0.0.1", "localhost", "::1") else None
            try:
                ctx = opener.open(req, timeout=timeout) if opener else urlopen(req, timeout=timeout)
                with ctx as resp:
                    status = resp.status
                    raw = resp.read()
                    cenc = resp.headers.get("Content-Encoding") or ""
                    resp_etag = (resp.headers.get("ETag") or "").strip()
            except HTTPError as err:
                status = err.code
                with err:
                    raw = err.read()
                cenc = (err.headers.get("Content-Encoding") or "") if err.headers else ""
                resp_etag = (err.headers.get("ETag") or "").strip() if err.headers else ""
            except URLError as err:
                raise ApiError(0, "connection_error", f"Cannot reach {site_name(url)}: {err.reason}") from None

        if status == 304 and cached_data is not None:
            if resp_etag and resp_etag != cached_etag:
                try:
                    cdir.mkdir(parents=True, exist_ok=True)
                    meta_file.write_text(resp_etag, encoding="utf-8")
                except OSError:
                    pass
            return cached_data

        parsed = _json_object(raw, status, cenc)
        if not _valid_index(parsed):
            raise ApiError(status, "invalid_index", "Expected a module-to-SHA256 map in verified-imports.json.")
        if resp_etag:
            try:
                cdir.mkdir(parents=True, exist_ok=True)
                data_file.write_text(json.dumps(parsed, separators=(",", ":")), encoding="utf-8")
                meta_file.write_text(resp_etag, encoding="utf-8")
            except OSError:
                pass
        return parsed


def _configured_url(cfg):
    return (os.environ.get("GB_URL", "").strip() or cfg.get("url")
            or os.environ.get("GOLDBACH_SITE", "").strip() or DEFAULT_URL).rstrip("/")


def build_client(args: argparse.Namespace, *, warn: bool = True) -> Client:
    """Resolve account and server once for CLI, Desk task reads and MCP."""
    cfg = load_config()
    saved_url = (cfg.get("url") or DEFAULT_URL).rstrip("/")
    configured = _configured_url(cfg)
    url = (getattr(args, "url", None) or configured).strip().rstrip("/")
    sock = getattr(args, "unix_socket", None) or ""
    if not sock and url == configured:
        sock = os.environ.get("GB_UNIX_SOCKET", "")
    saved_sock = cfg.get("unix_socket") or ""
    if not sock and saved_url == url and url == configured:
        sock = saved_sock
    token = (getattr(args, "token", None) or "").strip()
    cpass = (getattr(args, "contributor_pass", None) or "").strip()
    if token and cpass:
        raise SystemExit("Choose --token or --contributor-pass for this command.")
    if not token and not cpass:
        if url == configured:
            token = os.environ.get("GB_TOKEN", "").strip()
        if not token and url == SITE:
            cpass = os.environ.get("GOLDBACH_AUTH_PASS", "").strip()
        if not token and not cpass and cfg.get("token"):
            if url == saved_url and sock == saved_sock:
                token = cfg["token"]
            elif warn:
                print(f"Saved token is for {site_name(saved_url)} and its configured transport. "
                      f"Run login for {site_name(url)} or pass --token.", file=sys.stderr)
    if not token and not cpass and not sock and (url in LEGACY_SITES or url in (SITE, saved_url)):
        cpass = load_latest_cached_contributor_pass(site=url)
    return Client(url, token=token, unix_socket=sock, contributor_pass=cpass)


def collect_submission_files(
    source_path: Path, entry_file: str, *, policy: dict | None = None,
) -> dict[str, bytes]:
    """Read a standalone source, flat proof directory, checkout or structured archive."""
    return read_proof_source(source_path, explicit_entry=entry_file, policy=policy, target_layout=True)


def pack_gbdl_v2(files: dict[str, bytes]) -> bytes:
    buf = bytearray(b"GBDL\x02")
    buf.extend(struct.pack("<I", len(files)))
    for relpath in sorted(files.keys()):
        raw = files[relpath]
        pb = relpath.encode("utf-8")
        digest = hashlib.sha256(raw).digest()
        buf.extend(struct.pack("<I", len(pb)))
        buf.extend(pb)
        buf.extend(digest)
        buf.extend(struct.pack("<I", len(raw)))
        buf.extend(raw)
    return gzip.compress(bytes(buf), compresslevel=6)


class VerifiedModules:
    """Avoid a site-wide index fetch for Mathlib, task imports and local helpers."""

    def __init__(self, client: Client):
        self.client = client
        self.index = None

    def __contains__(self, name):
        if not name.startswith("Conjectures."):
            return False
        if self.index is None:
            try:
                self.index = self.client.fetch_verified_imports()
            except ApiError as exc:
                raise SystemExit(f"Cannot check community import {name}: {exc}") from None
        return name in self.index


def local_preflight(
    files: dict[str, bytes],
    *,
    entry_file: str,
    kind: str,
    task_imports: list[str],
    policy_doc: dict[str, Any],
    verified_modules: set[str] | VerifiedModules,
    expected_statement: str | None = None,
) -> list[str]:
    """Client-side preflight driven dynamically by GET /api/v1/policy."""
    errors: list[str] = []
    max_file = policy_limit(policy_doc, "max_file_bytes", 128 * 1024)
    max_bundle = policy_limit(policy_doc, "max_bundle_bytes", 16 * 1024 * 1024)
    max_files = policy_limit(policy_doc, "max_bundle_files", 128)
    max_subdir_depth = policy_limit(policy_doc, "max_subdir_depth", 3, minimum=0)
    max_closure = policy_limit(policy_doc, "max_outside_closure", 1024, minimum=0)
    prefixes = policy_doc.get("always_allowed_import_prefixes") or BASE_IMPORTS
    # The server policy may only name native_decide. Include its Lean synonym.
    forbidden = policy_doc.get("forbidden_patterns") or []
    if not isinstance(forbidden, list) or not all(isinstance(p, str) and p for p in forbidden):
        raise SystemExit("Invalid forbidden_patterns in server policy. Check the selected site.")
    forb_re = (re.compile("|".join([*forbidden, FORBIDDEN_DECIDE_RE.pattern]), re.MULTILINE)
               if forbidden else DEFAULT_FORBIDDEN)
    attr_re = re.compile(policy_doc["allowed_attr_pattern"]) if policy_doc.get("allowed_attr_pattern") else ALLOWED_ATTR_RE
    opt_re = re.compile(policy_doc["allowed_set_option_pattern"]) if policy_doc.get("allowed_set_option_pattern") else ALLOWED_SET_OPTION_RE
    invis_re = re.compile(policy_doc["invisible_char_pattern"]) if policy_doc.get("invisible_char_pattern") else INVISIBLE_CHAR_RE

    if entry_file not in files:
        errors.append(f"missing entry file {entry_file!r}")
    if len(files) > max_files:
        errors.append(f"too many files ({len(files)} > {max_files})")
    if kind not in ("prove", "refute") and len(files) > 1:
        errors.append(f"kind={kind} only accepts a single file")
    total = sum(len(v) for v in files.values())
    if total > max_bundle:
        errors.append(f"total size {total} exceeds {max_bundle}")
    seen_folded: dict[str, str] = {}
    seen_dirs: dict[str, str] = {}
    for relpath in sorted(files):
        folded = relpath.casefold()
        existing_rel = seen_folded.get(folded)
        if existing_rel is not None and existing_rel != relpath:
            errors.append(f"{relpath}: case-insensitive path collision with {existing_rel!r}")
        else:
            seen_folded[folded] = relpath
        parts = relpath.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            pfolded = parent.casefold()
            existing_dir = seen_dirs.get(pfolded)
            if existing_dir is not None and existing_dir != parent:
                errors.append(
                    f"{relpath}: case-insensitive directory collision between {existing_dir!r} and {parent!r}"
                )
            else:
                seen_dirs[pfolded] = parent
    max_decompressed = policy_doc.get("max_bundle_decompressed_bytes")
    if max_decompressed is not None and (len(files) > 1 or total > 256 * 1024):
        gbdl_size = 9 + total + sum(40 + len(path.encode("utf-8")) for path in files)
        if gbdl_size > int(max_decompressed):
            errors.append(f"decompressed GBDL size {gbdl_size} exceeds {max_decompressed} bytes")

    entry_prefix = entry_file[:-len(".lean")] + "/" if entry_file.endswith(".lean") else ""
    bundle_mods = {
        ".".join(Path(p).with_suffix("").parts[1:])
        for p in files
        if Path(p).parts[:1] == ("lean",) and p.endswith(".lean")
    }
    task_imp_set = set(task_imports)
    ext_community: set[str] = set()
    local_imports: dict[str, list[str]] = {}

    for relpath, raw in sorted(files.items()):
        if not raw:
            errors.append(f"{relpath}: empty file")
            continue
        if len(raw) > max_file:
            errors.append(
                f"{relpath}: exceeds {max_file} bytes ({max_file // 1024} KiB); "
                f"split into helper modules under {entry_prefix or '<entry>/'}"
            )
        if relpath != entry_file:
            sub = relpath[len(entry_prefix):]
            if (not entry_prefix or not relpath.startswith(entry_prefix)
                    or not re.fullmatch(r"[A-Z][A-Za-z0-9_]*(?:/[A-Z][A-Za-z0-9_]*)*\.lean", sub)):
                errors.append(f"{relpath}: helper module must live under {entry_prefix}*.lean")
            elif sub.count("/") > max_subdir_depth:
                errors.append(f"{relpath}: helper subdirectory depth exceeds {max_subdir_depth}")
        cur_mod = ".".join(Path(relpath).with_suffix("").parts[1:]) if Path(relpath).parts[:1] == ("lean",) and relpath.endswith(".lean") else ""
        if cur_mod:
            local_imports[cur_mod] = []
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            errors.append(f"{relpath}: invalid UTF-8 ({exc})")
            continue
        if "\r" in text:
            errors.append(f"{relpath}: use LF line endings only (found CRLF or bare CR)")
        if invis_re.search(text):
            errors.append(f"{relpath}: contains forbidden control/invisible chars")

        imports, header_errors = parse_import_header(text)
        errors.extend(f"{relpath}:{number}: {message}" for number, message in header_errors)
        for number, mod in imports:
            if not import_allowed(mod, task_imports=task_imp_set, bundle_modules=bundle_mods,
                                  verified_modules=verified_modules, prefixes=prefixes):
                errors.append(f"{relpath}:{number}: import {mod!r} is not allowed")
            if cur_mod and mod in bundle_mods:
                local_imports[cur_mod].append(mod)
            if mod.startswith("Conjectures.") and mod not in bundle_mods:
                ext_community.add(mod)

        cleaned = opt_re.sub("", attr_re.sub("", text))
        hit = forb_re.search(cleaned)
        if hit:
            errors.append(f"{relpath}: forbidden token {hit.group(0)!r}")
        errors.extend(
            check_source_guards(
                text,
                len(raw),
                label=relpath,
                max_file_bytes=max_file,
                forbidden_re=None,
            )
        )
        if relpath == entry_file:
            message = theorem_target_error(text, cur_mod, expected_statement, kind)
            if message:
                errors.append(f"{relpath}: {message}")

    if bundle_mods and entry_file in files and Path(entry_file).parts[:1] == ("lean",):
        entry_mod = ".".join(Path(entry_file).with_suffix("").parts[1:])
        reachable: dict[str, list[str]] = {}
        pending = [entry_mod]
        while pending:
            node = pending.pop()
            if node not in reachable:
                reachable[node] = local_imports.get(node, [])
                pending.extend(reachable[node])
        try:
            TopologicalSorter(reachable).prepare()
        except CycleError as exc:
            errors.append(f"import cycle involving {exc.args[1][0]}")
        unreachable = sorted(bundle_mods - reachable.keys())
        if unreachable:
            errors.append(f"unreachable helper modules not imported from {entry_mod}: {unreachable}")

    if len(ext_community) > max_closure:
        errors.append(f"community imports ({len(ext_community)}) exceed cap {max_closure}")
    return errors


def record_local_submission(entry: dict[str, Any]) -> None:
    p = state_dir() / "submissions.jsonl"
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ------------------------------------------------------------------
# Subcommand handlers
# ------------------------------------------------------------------

def cmd_login(args: argparse.Namespace) -> None:
    cfg = load_config()
    url = (args.url or _configured_url(cfg)).strip().rstrip("/")
    sock = args.unix_socket or os.environ.get("GB_UNIX_SOCKET") or ""
    token = (args.token or os.environ.get("GB_TOKEN") or "").strip()
    if not token or args.contributor_pass:
        raise SystemExit("v3 login needs a bearer token. Set GB_TOKEN or supply --token. "
                         "For contributor access use goldbach-cli auth.")
    client = Client(url, token=token, unix_socket=sock)
    who = client.request("GET", "/api/v1/whoami")
    if not isinstance(who.get("handle"), str) or not who["handle"] or not isinstance(who.get("scopes"), list):
        raise SystemExit("Server returned no valid handle/scopes. Login was not saved.")
    cfg.update({"url": url, "token": token, "unix_socket": sock, "handle": who["handle"]})
    path = save_config(cfg)
    print(f"Logged in as {who['handle']} (scopes={','.join(who['scopes'])}) -> saved to {path}")


def cmd_whoami(args: argparse.Namespace) -> None:
    client = build_client(args)
    if not client.token and client.contributor_pass:
        # /whoami itself requires a bearer. This read-only endpoint verifies
        # the contributor pass and returns the authenticated GitHub handle.
        result = client.request("GET", "/api/v1/hard-flags/my-permission")
        if not result.get("authenticated") or not result.get("handle"):
            raise SystemExit("Could not verify the contributor. Run goldbach-cli auth --refresh.")
        who = {"handle": result["handle"], "auth_method": "contributor_pass", "scopes": []}
    else:
        who = client.request("GET", "/api/v1/whoami")
    print(json.dumps(who, indent=2, ensure_ascii=False))


def request_task_page(client: Client, params: dict[str, Any]) -> dict[str, Any]:
    """Keep CLI and MCP offsets relative to ordinary tasks on legacy servers."""
    def fetch(query):
        return client.request("GET", "/api/v1/tasks", params=query)

    page = fetch(params)
    if not params.get("exclude_challenges"):
        return page

    def checked_rows(response):
        if (not isinstance(response, dict) or not isinstance(response.get("tasks"), list)
                or type(response.get("total")) is not int or response["total"] < 0
                or not all(isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]
                           and (not params.get("desk") or row.get("desk") == params["desk"])
                           for row in response["tasks"])):
            raise SystemExit("Unexpected v3 task list. Check the --desk filter and selected server.")
        return response["tasks"]

    rows = checked_rows(page)
    offset, limit = params["offset"], params["limit"]
    summary = params.get("summary")
    if all(row.get("challenge_only") is False for row in rows):
        if page["total"] == len(rows):
            return page

        # A server can include the flag yet ignore the filter. Compare the
        # same selection without exclusion, requesting just one summary.
        # Never include the probe row in the caller's result.
        query = {**params, "summary": "1", "offset": 0, "limit": 1}
        del query["exclude_challenges"]
        unfiltered = fetch(query)
        if checked_rows(unfiltered) and unfiltered["total"] > page["total"]:
            return page

        # Equal counts are ambiguous: either there are no challenges or
        # the server ignored exclusion. Verify the unseen ranges.
        cursor = 0
        while cursor < page["total"]:
            if cursor == offset and rows:
                cursor += len(rows)
                continue
            end = offset if cursor < offset else page["total"]
            size = min(200, end - cursor, page["total"] - cursor)
            probe = checked_rows(fetch({**params, "summary": "1", "offset": cursor, "limit": size}))
            if not probe or any(row.get("challenge_only") is not False for row in probe):
                break
            cursor += len(probe)
        else:
            return page

    # A filtered total requires inspecting the complete legacy result. Only
    # retain the requested slice, and bound the scan by the initial total.
    query = dict(params)
    query.pop("summary", None)
    selected = []
    count = scanned = 0
    total = page["total"]
    while scanned < total:
        if not summary and not offset and not scanned and page["tasks"]:
            batch = page["tasks"]
        else:
            size = min(MAX_FULL_TASK_LIST_LIMIT, total - scanned)
            batch = checked_rows(fetch({**query, "offset": scanned, "limit": size}))
        if not batch:
            raise SystemExit("Incomplete legacy task list. Refresh the task selection.")
        for row in batch:
            if type(row.get("challenge_only")) is not bool:
                raise SystemExit("Cannot exclude challenges: full task rows lack a boolean challenge_only flag.")
            if row["challenge_only"]:
                continue
            if offset <= count < offset + limit:
                if summary:
                    fields = ("id", "desk", "status", "statement_sha256", "updated_at",
                              "points", "readiness", "challenge_only", "hard_flag")
                    row = {key: row[key] for key in fields if key in row}
                selected.append(row)
            count += 1
        scanned += len(batch)
    return {"tasks": selected, "total": count, "offset": offset, "limit": limit}


def cmd_tasks(args: argparse.Namespace) -> None:
    if not 1 <= args.limit <= 200 or args.offset < 0:
        raise SystemExit("Use --limit 1..200 and --offset >= 0. For a specific task run v3 show ID.")
    client = build_client(args)
    use_summary = bool(getattr(args, "summary", False))
    if args.limit > MAX_FULL_TASK_LIST_LIMIT and not use_summary:
        use_summary = True
        print(
            f"Note: --limit {args.limit} > {MAX_FULL_TASK_LIST_LIMIT} automatically enables --summary "
            "(~9x smaller). Use `gb show <task_id>` for full task details.",
            file=sys.stderr,
        )
    params: dict[str, Any] = {
        "desk": args.desk,
        "status": args.status,
        "ready_only": "1" if args.ready else "",
        "exclude_challenges": "1" if getattr(args, "exclude_challenges", False) else "",
        "sort": getattr(args, "sort", "") if getattr(args, "sort", "points_desc") != "points_desc" else "",
        "q": args.query,
        "limit": args.limit,
        "offset": args.offset,
    }
    if use_summary:
        params["summary"] = "1"
    res = request_task_page(client, params)
    if (not isinstance(res.get("tasks"), list) or type(res.get("total")) is not int or res["total"] < 0
            or not all(isinstance(t, dict) and isinstance(t.get("id"), str) and t["id"]
                       and isinstance(t.get("desk"), str) and (not args.desk or t["desk"] == args.desk)
                       for t in res["tasks"])):
        raise SystemExit("Unexpected v3 task list. Check the --desk filter and selected server.")
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return
    print(f"Tasks: {len(res['tasks'])} / {res['total']} (desk={args.desk or 'all'}, status={args.status})")
    for t in res["tasks"]:
        plain = t.get("plain_statement")
        zh = (plain.get("zh") or plain.get("en") or "") if isinstance(plain, dict) else ""
        snippet = str(zh).replace("\n", " ")[:72]
        hf = t.get("hard_flag")
        hf_tag = ""
        if isinstance(hf, dict):
            state_lbl = "超难题|待审核" if hf.get("pending_review") else "超难题"
            hf_tag = f"  [{state_lbl}: {hf.get('reason_short', '')} (@{hf.get('flagged_by', '')} · {hf.get('model', '')})]"
        points = str(t.get("points", "?"))
        readiness = str(t.get("readiness", "unknown"))
        challenge = " [challenge_only]" if t.get("challenge_only") else ""
        print(f"  {t['id']:42s} [{t['desk']:10s}] {points:>4s}pt  {readiness:15s}  {snippet}{hf_tag}{challenge}")


def cmd_show(args: argparse.Namespace) -> None:
    client = build_client(args)
    t = client.request("GET", f"/api/v1/tasks/{args.task_id}")
    print(json.dumps(t, indent=2, ensure_ascii=False))


def validate_prepared_target(prep, task_id, kind, *, require_template=False):
    """Bind the proof to the task and kind that were requested before using any returned paths."""
    task = prep.get("task")
    module = prep.get("target_module")
    if (not isinstance(task, dict) or task.get("id") != task_id or prep.get("kind", kind) != kind
            or task.get("status", "open") != "open" or task.get("claims_closed")
            or not isinstance(module, str) or not re.fullmatch(r"Conjectures(?:\.[A-Z][A-Za-z0-9_]*){2,6}", module)
            or prep.get("target_file") != "lean/" + module.replace(".", "/") + ".lean"):
        raise SystemExit("Invalid or mismatched v3 prepare target. Check the task ID, kind and selected site.")
    statement = prep.get("statement", task.get("statement"))
    if (not isinstance(statement, str) or not statement.strip() or task.get("statement", statement) != statement
            or not isinstance(task.get("imports", []), list)
            or not all(isinstance(name, str) and name for name in task.get("imports", []))):
        raise SystemExit("Invalid v3 prepare response: check the frozen statement and task imports.")
    if require_template and (not isinstance(prep.get("template"), str) or not prep["template"].strip()):
        raise SystemExit("Invalid v3 prepare response: missing Lean template.")
    return {**task, "module": module, "file": prep["target_file"], "statement": statement}


def validate_submission_receipt(result):
    sub_id = result.get("submission_id")
    if (not isinstance(sub_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", sub_id)
            or result.get("error") or result.get("submitted", True) is not True):
        raise SystemExit("Invalid v3 receipt. The submission may have been received. "
                         "Check its status before submitting again.")
    return sub_id


def cmd_prepare(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request("POST", "/api/v1/prepare", json_body={"task_id": args.task_id, "kind": args.kind})
    validate_prepared_target(res, args.task_id, args.kind, require_template=True)
    res = {**res, "template": space_modulo(res["template"])}
    if args.out:
        out_path = write_prepared_template(args.out, res["target_file"], res["template"])
        print(f"Wrote template to {out_path} (module={res['target_module']})")
    else:
        print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_check(args: argparse.Namespace) -> None:
    client = build_client(args)
    prep = client.request("POST", "/api/v1/prepare", json_body={"task_id": args.task_id, "kind": args.kind})
    target = validate_prepared_target(prep, args.task_id, args.kind)
    pol = client.request("GET", "/api/v1/policy")
    verified = VerifiedModules(client)
    files = collect_submission_files(Path(args.path), prep["target_file"], policy=pol)
    errs = local_preflight(
        files,
        entry_file=prep["target_file"],
        kind=args.kind,
        task_imports=target.get("imports") or [],
        expected_statement=target["statement"],
        policy_doc=pol,
        verified_modules=verified,
    )
    if errs:
        print("PREFLIGHT FAILED:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        raise SystemExit(1)
    print(f"PREFLIGHT OK ({len(files)} file(s), {sum(len(v) for v in files.values())} bytes, target={prep['target_module']})")


def _submission_status(client, sub_id):
    sub = client.request("GET", f"/api/v1/submissions/{sub_id}")
    if (sub.get("id", sub_id) != sub_id or sub.get("submission_id", sub_id) != sub_id
            or sub.get("state") not in ("queued", "running", "accepted", "rejected", "error", "cancelled", "superseded")
            or (sub.get("job") is not None and not isinstance(sub["job"], dict))
            or (sub.get("ci_log") is not None and not isinstance(sub["ci_log"], str))):
        raise ApiError(200, "invalid_status", f"Incomplete or unrelated status. Resume with v3 status {sub_id}.")
    return sub


def _poll_interval(raw):
    seconds = float(raw)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("poll interval must be a finite positive number")
    return seconds


def _wait_submission(client: Client, sub_id: str, *, poll_interval: float = 2.0, as_json: bool = False) -> dict[str, Any]:
    last_state = None
    seen_log = ""
    while True:
        sub = _submission_status(client, sub_id)
        stage = (sub.get("job") or {}).get("stage", sub["state"])
        if not as_json:
            if (sub["state"], stage) != last_state:
                print(f"  [{time.strftime('%H:%M:%S')}] {sub_id} state={sub['state']} stage={stage}", flush=True)
                last_state = (sub["state"], stage)
            cur_log = sub.get("ci_log") or ""
            if cur_log and cur_log != seen_log:
                delta = cur_log[len(seen_log):] if cur_log.startswith(seen_log) else cur_log
                if delta.strip():
                    print(delta.rstrip("\n"), flush=True)
                seen_log = cur_log
        if sub["state"] in ("accepted", "rejected", "error", "cancelled", "superseded"):
            return sub
        time.sleep(poll_interval)


def cmd_submit(args: argparse.Namespace) -> None:
    client = build_client(args)
    prep = client.request("POST", "/api/v1/prepare", json_body={"task_id": args.task_id, "kind": args.kind})
    target = validate_prepared_target(prep, args.task_id, args.kind)
    pol = {} if args.skip_preflight else client.request("GET", "/api/v1/policy")
    files = collect_submission_files(Path(args.path), prep["target_file"], policy=pol)

    if not args.skip_preflight:
        verified = VerifiedModules(client)
        errs = local_preflight(
            files,
            entry_file=prep["target_file"],
            kind=args.kind,
            task_imports=target.get("imports") or [],
            expected_statement=target["statement"],
            policy_doc=pol,
            verified_modules=verified,
        )
        if errs:
            print("LOCAL PREFLIGHT FAILED:", file=sys.stderr)
            for e in errs:
                print(f"  - {e}", file=sys.stderr)
            raise SystemExit(1)

    compile_profile = getattr(args, "compile_profile", "auto") or "auto"
    telemetry = submission_telemetry(args)
    if len(files) > 1 or sum(len(v) for v in files.values()) > 256 * 1024:
        if telemetry:
            raise SystemExit("v3 submit telemetry requires JSON (one file up to 256 KiB); omit telemetry flags to submit as gzip.")
        gz_payload = pack_gbdl_v2(files)
        params = {
            "task_id": args.task_id,
            "kind": args.kind,
            "model": args.model,
            "harness": args.harness,
            "harness_version": args.harness_version,
        }
        if compile_profile != "auto":
            params["compile_profile"] = compile_profile
        res = client.request(
            "POST",
            "/api/v1/submissions",
            params=params,
            raw_body=gz_payload,
            content_type="application/gzip",
        )
    else:
        json_body = {
            "task_id": args.task_id,
            "kind": args.kind,
            "model": args.model,
            "harness": args.harness,
            "harness_version": args.harness_version,
            **telemetry,
            "files": [
                {"path": rel, "content": raw.decode("utf-8")}
                for rel, raw in sorted(files.items())
            ],
        }
        if compile_profile != "auto":
            json_body["compile_profile"] = compile_profile
        res = client.request(
            "POST",
            "/api/v1/submissions",
            json_body=json_body,
        )

    sub_id = validate_submission_receipt(res)
    try:
        record_local_submission({"submitted_at": int(time.time()), **res})
    except OSError:
        print(f"Submission {sub_id} was received, but the local history could not be saved. "
              f"Keep this ID for v3 status {sub_id}.", file=sys.stderr)
    if not args.wait:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return

    if not args.json:
        print(f"Submitted {sub_id} ({len(files)} file(s), {sum(map(len, files.values()))} bytes) -> waiting...")
    final = _wait_submission(client, sub_id, poll_interval=args.poll_interval, as_json=args.json)
    if args.json:
        print(json.dumps(final, indent=2, ensure_ascii=False))
    else:
        print(f"RESULT: {final['state'].upper()} (points={final.get('points_awarded', 'unknown')}, "
              f"elapsed_ms={final.get('elapsed_ms', 'unknown')})")
        if final.get("diagnostic"):
            print(f"DIAGNOSTIC:\n{final['diagnostic']}")
    if final["state"] != "accepted":
        raise SystemExit(2)


def cmd_status(args: argparse.Namespace) -> None:
    client = build_client(args)
    if args.wait:
        sub = _wait_submission(client, args.submission_id, poll_interval=args.poll_interval, as_json=args.json)
    else:
        sub = _submission_status(client, args.submission_id)
    print(json.dumps(sub, indent=2, ensure_ascii=False))
    if args.wait and sub["state"] != "accepted":
        raise SystemExit(2)


def cmd_cancel(args: argparse.Namespace) -> None:
    client = build_client(args)
    print(json.dumps(client.request("POST", f"/api/v1/submissions/{args.submission_id}/cancel"), indent=2))


JOB_TERMINAL_STATES = ("completed", "failed", "cancelled")


def read_job(client, job_id, *, wait=False, poll_interval=2.0):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(job_id)):
        raise SystemExit("Invalid job ID.")
    while True:
        job = client.request("GET", f"/api/v1/jobs/{job_id}")
        if job.get("state") not in ("queued", "running", *JOB_TERMINAL_STATES):
            raise ApiError(200, "invalid_job", f"Unknown job state. Resume with gb job {job_id}.")
        if not wait or job["state"] in JOB_TERMINAL_STATES:
            return job
        time.sleep(poll_interval)


def job_accepted(job):
    result = job.get("result")
    return job.get("state") == "completed" and isinstance(result, dict) and result.get("verdict") == "accepted"


def cmd_job(args):
    job = read_job(build_client(args), args.job_id, wait=args.wait)
    print(json.dumps(job, indent=2, ensure_ascii=False))
    if args.wait and not job_accepted(job):
        raise SystemExit(2)


def read_json_file(filename):
    try:
        return json.loads(Path(filename).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Cannot read JSON from {filename}: {exc}") from None


def publish_task_batch(client, payload, *, dry_run=False, skip_lean_check=False):
    """Reject invalid batches before any write, and require a matching server receipt."""
    from .desks import validate_task_batch

    desk = payload.get("desk") or payload.get("problem") or "goldbach"
    if not isinstance(desk, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", desk):
        raise ApiError(0, "invalid_arguments", "Provide a desk slug from the task listing.")
    tasks, errors = validate_task_batch(desk, payload.get("tasks", [payload]))
    if errors or not tasks:
        raise ApiError(0, "invalid_arguments", " / ".join(errors[:5]) or "Provide at least one task.")
    res = client.request(
        "POST", "/api/v1/tasks", json_body=payload,
        params={"skip_lean_check": "1" if skip_lean_check else "", "dry_run": "1" if dry_run else ""},
    )
    if dry_run:
        confirmed = (res.get("ok") is True and res.get("dry_run") is True
                     and type(res.get("validated")) is int and res["validated"] == len(tasks))
    elif res.get("status") == "checking":
        confirmed = (isinstance(res.get("job_id"), str) and re.fullmatch(r"[A-Za-z0-9_-]+", res["job_id"])
                     and res.get("count", len(tasks)) == len(tasks))
    else:
        rows = res.get("tasks")
        confirmed = (res.get("status") == "published" and isinstance(rows, list) and len(rows) == len(tasks)
                     and all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in rows)
                     and {row["id"] for row in rows} == {task["id"] for task in tasks})
    if not confirmed:
        verb = "preview" if dry_run else "publication"
        raise ApiError(200, "invalid_receipt", f"Unconfirmed task {verb}. Inspect {desk} before retrying.")
    return res


def cmd_task_add(args: argparse.Namespace) -> None:
    client = build_client(args)
    if args.file:
        if any((args.id, args.route, args.statement, args.zh, args.en, args.brief_zh, args.brief_en, args.source,
                args.program, args.depends_on, args.imports, args.role)):
            raise SystemExit("Do not combine --file with individual task fields. Edit the file or omit --file.")
        payload = read_json_file(args.file)
        if isinstance(payload, list):
            payload = {"tasks": payload}
        if not isinstance(payload, dict):
            raise SystemExit("--file must contain a task object or a list of tasks.")
        desk = payload.get("desk") or payload.get("problem")
        if args.desk and desk and desk != args.desk:
            raise SystemExit("The task file names a different desk than --desk.")
        if not desk:
            payload["desk"] = args.desk or "goldbach"
        if "tasks" in payload and (not isinstance(payload["tasks"], list) or not payload["tasks"]
                                   or not all(isinstance(t, dict) for t in payload["tasks"])):
            raise SystemExit("Expected a non-empty tasks array of objects.")
        if payload.get("desk") and payload.get("problem") and payload["desk"] != payload["problem"]:
            raise SystemExit("Conflicting desk and problem in the task file.")
        if any(key in payload for key in ("dry_run", "dryRun", "skip_lean_check", "skipLeanCheck")):
            raise SystemExit("Remove dry_run and skip_lean_check from the JSON. Use explicit CLI flags.")
        if args.points_base is not None:
            if isinstance(payload.get("tasks"), list):
                for item in payload["tasks"]:
                    if isinstance(item, dict) and "points_base" not in item:
                        item["points_base"] = args.points_base
            elif "points_base" not in payload:
                payload["points_base"] = args.points_base
    else:
        if not (args.desk and args.id and args.statement):
            raise SystemExit("Either --file or (--desk, --id, --statement) is required")
        payload = {
            "desk": args.desk,
            "id": args.id,
            "route_id": args.route or "default",
            "statement": args.statement,
            "plain_statement": {"zh": args.zh or "", "en": args.en or ""},
            "brief": {"zh": args.brief_zh or "", "en": args.brief_en or ""},
            "source": args.source or "",
            "program": args.program or "",
            "depends_on": [x.strip() for x in (args.depends_on or "").split(",") if x.strip()],
            "imports": [x.strip() for x in (args.imports or "").split(",") if x.strip()],
            **({"role": args.role} if getattr(args, "role", None) else {}),
            **({"points_base": args.points_base} if args.points_base is not None else {}),
        }

    res = publish_task_batch(client, payload, dry_run=args.dry_run, skip_lean_check=args.skip_lean_check)
    if args.wait and not args.dry_run and res.get("status") == "checking":
        jid = res["job_id"]
        print(f"Task check queued. Resume with gb job {jid} --wait", file=sys.stderr)
        job = read_job(client, jid, wait=True)
        print(json.dumps(job, indent=2, ensure_ascii=False))
        if not job_accepted(job):
            raise SystemExit(2)
        return
    print(json.dumps(res, indent=2, ensure_ascii=False))


def update_task_metadata(client, task_id, patch):
    """The server replaces each localized object. Preserve any omitted translation."""
    path = f"/api/v1/tasks/{task_id}"
    if not patch or not isinstance(task_id, str) or not GAP_ID.fullmatch(task_id):
        raise ApiError(0, "invalid_arguments", "Provide a valid task ID and at least one field to update.")
    patch = dict(patch)
    partial = []
    for field in ("brief", "plain_statement"):
        if field not in patch:
            continue
        value = patch[field]
        if (not isinstance(value, dict) or not value or value.keys() - {"zh", "en"}
                or not all(isinstance(s, str) for s in value.values())):
            raise ApiError(0, "invalid_arguments", f"Provide {field}.zh, {field}.en or both.")
        if len(value) == 1:
            partial.append(field)
    if partial:
        task = client.request("GET", path)
        if task.get("id") != task_id:
            raise ApiError(200, "invalid_response", "Task identity mismatch. No changes were sent.")
        for field in partial:
            current = task.get(field)
            if not isinstance(current, dict) or not all(isinstance(s, str) for s in current.values()):
                raise ApiError(200, "invalid_response", f"Could not verify the other translation of {field}. "
                               "Supply both languages explicitly. No changes were sent.")
            patch[field] = {**current, **patch[field]}
    return client.request("PATCH", path, json_body=patch)


def cmd_task_update(args: argparse.Namespace) -> None:
    client = build_client(args)
    patch: dict[str, Any] = {}
    if args.route is not None:
        patch["route_id"] = args.route
    if args.brief_zh is not None or args.brief_en is not None:
        patch["brief"] = {lang: value for lang, value in (("zh", args.brief_zh), ("en", args.brief_en))
                          if value is not None}
    if args.imports is not None:
        patch["imports"] = [x.strip() for x in args.imports.split(",") if x.strip()]
    if args.depends_on is not None:
        patch["depends_on"] = [x.strip() for x in args.depends_on.split(",") if x.strip()]
    if args.role is not None:
        patch["role"] = args.role
    if args.source is not None:
        patch["source"] = args.source
    if args.points_base is not None:
        patch["points_base"] = args.points_base
    print(json.dumps(update_task_metadata(client, args.task_id, patch), indent=2, ensure_ascii=False))


def cmd_task_close(args: argparse.Namespace) -> None:
    client = build_client(args)
    action = "close" if args.action == "close" else "reopen"
    res = client.request("POST", f"/api/v1/tasks/{args.task_id}/{action}", json_body={"reason": getattr(args, "reason", "")})
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_task_move(args: argparse.Namespace) -> None:
    client = build_client(args)
    body: dict[str, Any] = {"reason": args.reason or ""}
    if args.desk:
        body["desk"] = args.desk
    if args.route is not None:
        body["route_id"] = args.route
    if args.program is not None:
        body["program"] = args.program
    if args.visibility is not None:
        body["visibility"] = args.visibility
    if args.depends_on is not None:
        body["depends_on"] = [x.strip() for x in args.depends_on.split(",") if x.strip()]
    if args.points_base is not None:
        body["points_base"] = args.points_base
    res = client.request("POST", f"/api/v1/tasks/{args.task_id}/move", json_body=body)
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_task_visibility(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request(
        "POST",
        f"/api/v1/tasks/{args.task_id}/visibility",
        json_body={"visibility": args.visibility, "reason": args.reason or ""},
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_task_delete(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request(
        "POST",
        f"/api/v1/tasks/{args.task_id}/delete",
        json_body={"reason": args.reason or ""},
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def _parse_pipe_material(raw: str) -> dict[str, str]:
    parts = [p.strip() for p in raw.split("|", 2)]
    if len(parts) != 3 or not all(parts):
        raise SystemExit(f"Invalid --material {raw!r}; expected 'ZH|EN|URL'")
    return {"zh": parts[0], "en": parts[1], "url": parts[2]}


def _parse_pipe_route(raw: str) -> dict[str, Any]:
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3 or not all(parts[:3]):
        raise SystemExit(f"Invalid --route {raw!r}; expected 'ID|TITLE_ZH|TITLE_EN[|DESC_ZH|DESC_EN]'")
    return {
        "id": parts[0],
        "title_zh": parts[1],
        "title_en": parts[2],
        "description_zh": parts[3] if len(parts) > 3 else "",
        "description_en": parts[4] if len(parts) > 4 else "",
        "feeds": [x.strip() for x in parts[5].split(",") if x.strip()] if len(parts) > 5 else [],
    }


def cmd_desk_list(args: argparse.Namespace) -> None:
    client = build_client(args)
    params: dict[str, Any] = {}
    if args.visibility:
        params["visibility"] = args.visibility
    if args.include_hidden:
        params["include_hidden"] = "1"
    res = client.request("GET", "/api/v1/desks", params=params)
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return
    desks = res.get("desks") or []
    print(f"Total: {len(desks)} desks")
    for d in desks:
        vis = d.get("visibility", "public")
        origin = d.get("origin", "seed")
        print(
            f"  {d['slug']:24s}  [{vis:7s}][{origin:7s}]  "
            f"open={d.get('open_tasks') or 0} proved={d.get('proved_tasks') or 0}  "
            f"{d.get('title_zh') or d.get('title_en') or ''}"
        )


def cmd_desk_show(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request("GET", f"/api/v1/desks/{args.slug}")
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_desk_create(args: argparse.Namespace) -> None:
    from .desks import launch_desk_bundle, validate_desk_spec_local

    spec: dict[str, Any] = {}
    if args.file:
        spec = read_json_file(args.file)
        if not isinstance(spec, dict):
            raise SystemExit("--file must contain a JSON object")
    for arg_name, key in (
        ("slug", "slug"),
        ("title_zh", "title_zh"),
        ("title_en", "title_en"),
        ("question_zh", "question_zh"),
        ("question_en", "question_en"),
        ("summary_zh", "summary_zh"),
        ("summary_en", "summary_en"),
        ("formula", "formula"),
        ("background_zh", "background_zh"),
        ("background_en", "background_en"),
        ("visibility", "visibility"),
    ):
        val = getattr(args, arg_name, None)
        if val is not None and val != "":
            spec[key] = val
    if args.material:
        spec["materials"] = [*list(spec.get("materials") or []), *(_parse_pipe_material(m) for m in args.material)]
    if args.route:
        spec["routes"] = [*list(spec.get("routes") or []), *(_parse_pipe_route(r) for r in args.route)]
    if args.tasks_file:
        raw_tasks = read_json_file(args.tasks_file)
        if isinstance(raw_tasks, dict):
            if any(key in raw_tasks for key in ("dry_run", "dryRun", "skip_lean_check", "skipLeanCheck")):
                raise SystemExit("Remove operation flags from --tasks-file. Pass --dry-run on the command.")
            task_desk = raw_tasks.get("desk") or raw_tasks.get("problem")
            if task_desk and task_desk != spec.get("slug"):
                raise SystemExit("--tasks-file names a different desk than the launch slug.")
        task_items = raw_tasks.get("tasks") if isinstance(raw_tasks, dict) else raw_tasks
        if not isinstance(task_items, list):
            raise SystemExit("--tasks-file must contain a JSON list or {tasks: [...]}")
        spec["tasks"] = [*list(spec.get("tasks") or []), *task_items]

    if args.local_only:
        local = validate_desk_spec_local(spec)
        print(json.dumps({**local, "local_only": True}, indent=2, ensure_ascii=False))
        if not local["ok"]:
            raise SystemExit(1)
        return

    res = launch_desk_bundle(
        build_client(args),
        spec,
        dry_run=bool(args.dry_run),
        skip_lean_check=bool(args.skip_lean_check),
        wait_tasks=bool(args.wait),
        verify_live=bool(args.verify),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ok"):
        raise SystemExit(1)


def cmd_desk_update(args: argparse.Namespace) -> None:
    client = build_client(args)
    patch: dict[str, Any] = {}
    for arg_name, key in (
        ("title_zh", "title_zh"),
        ("title_en", "title_en"),
        ("question_zh", "question_zh"),
        ("question_en", "question_en"),
        ("summary_zh", "summary_zh"),
        ("summary_en", "summary_en"),
        ("formula", "formula"),
        ("background_zh", "background_zh"),
        ("background_en", "background_en"),
        ("visibility", "visibility"),
        ("reason", "reason"),
    ):
        val = getattr(args, arg_name, None)
        if val is not None:
            patch[key] = val
    if args.materials_file:
        patch["materials"] = read_json_file(args.materials_file)
    elif args.material:
        patch["materials"] = [_parse_pipe_material(m) for m in args.material]
    if not patch:
        raise SystemExit("Provide at least one field to update")
    res = client.request("PATCH", f"/api/v1/desks/{args.slug}", json_body=patch)
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_desk_visibility(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request(
        "POST",
        f"/api/v1/desks/{args.slug}/visibility",
        json_body={"visibility": args.visibility, "reason": args.reason or ""},
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_desk_verify(args: argparse.Namespace) -> None:
    from .desks import verify_desk_live

    client = build_client(args)
    res = verify_desk_live(client, args.slug)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res.get("ok"):
        raise SystemExit(1)


def cmd_mcp(args: argparse.Namespace) -> None:
    from .mcp_server import GoldbachMcpServer

    client = build_client(args)
    utf8_stdio(read_stdin=True)
    GoldbachMcpServer(client).serve_stdio()


def cmd_route_add(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request(
        "POST",
        "/api/v1/routes",
        json_body={
            "desk": args.desk,
            "id": args.id,
            "title_zh": args.title_zh,
            "title_en": args.title_en,
            "description_zh": args.desc_zh or "",
            "description_en": args.desc_en or "",
            "feeds": [x.strip() for x in (args.feeds or "").split(",") if x.strip()],
        },
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_route_delete(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request(
        "POST",
        f"/api/v1/routes/{args.desk}/{args.id}/delete",
        json_body={"reason": args.reason or ""},
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_workers(args: argparse.Namespace) -> None:
    client = build_client(args)
    print(json.dumps(client.request("GET", "/api/v1/workers"), indent=2, ensure_ascii=False))


def cmd_rankings(args: argparse.Namespace) -> None:
    client = build_client(args)
    print(json.dumps(client.request("GET", "/api/v1/rankings", params={"limit": args.limit}), indent=2, ensure_ascii=False))


def cmd_hard_flag_add(args: argparse.Namespace) -> None:
    reason = " ".join(str(args.reason or "").split())
    if not 4 <= len(reason) <= 15:
        raise SystemExit(f"Invalid --reason: must be 4..15 Unicode characters (got {len(reason)})")
    client = build_client(args)
    res = client.request(
        "POST",
        f"/api/v1/tasks/{args.task_id}/hard-flag",
        json_body={
            "reason_short": reason,
            "model": args.model,
            "evidence": args.evidence or "",
            "harness": args.harness or "",
            "source_channel": "cli",
        },
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_hard_flag_list(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request(
        "GET",
        "/api/v1/hard-flags",
        params={
            "status": args.status,
            "desk": args.desk or None,
            "task_id": args.task_id or None,
            "flagger_handle": args.handle or None,
            "limit": args.limit,
            "offset": args.offset,
        },
    )
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return
    flags = res.get("flags") or []
    print(f"Hard flags: {len(flags)} / {res.get('total', len(flags))} (status={args.status})")
    for f in flags:
        print(
            f"  #{f['flag_id']:<4d} [{f['status']:17s}] {f['task_id']:36s} "
            f"@{f['flagged_by']} ({f['model']})  {f['reason_short']}"
        )


def cmd_hard_flag_show(args: argparse.Namespace) -> None:
    client = build_client(args)
    print(json.dumps(client.request("GET", f"/api/v1/hard-flags/{args.flag_id}"), indent=2, ensure_ascii=False))


def cmd_hard_flag_review(args: argparse.Namespace) -> None:
    client = build_client(args)
    note = str(args.note or "").strip()
    if args.decision == "reject" and len(" ".join(note.split())) < 4:
        raise SystemExit("--note of at least 4 characters is required when --decision reject")
    res = client.request(
        "POST",
        f"/api/v1/hard-flags/{args.flag_id}/review",
        json_body={"decision": args.decision, "review_note": note},
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_hard_flag_my_permission(args: argparse.Namespace) -> None:
    client = build_client(args)
    print(json.dumps(client.request("GET", "/api/v1/hard-flags/my-permission"), indent=2, ensure_ascii=False))


def cmd_hard_flag_permissions(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request(
        "GET",
        "/api/v1/admin/hard-flag-permissions",
        params={"include_restored": "1" if args.include_restored else "", "limit": args.limit},
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_hard_flag_restore(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request(
        "POST",
        f"/api/v1/admin/hard-flag-permissions/{args.target}/restore",
        json_body={"note": args.note or ""},
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def build_parser(*, prog: str = "gb") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog, description="Goldbach v3 Control-Plane (/api/v1/*) publishing & admin CLI")
    p.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--url", help=f"Server URL (default: {DEFAULT_URL} or GB_URL)")
    p.add_argument("--token", help="Bearer API token (or GB_TOKEN)")
    p.add_argument(
        "--contributor-pass",
        help="Contributor pass for X-Goldbach-Auth (or GOLDBACH_AUTH_PASS / cached `goldbach_cli.py auth` pass)",
    )
    p.add_argument("--unix-socket", help="Direct Unix domain socket path on server host")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="Save server URL and bearer token locally")
    p_login.add_argument("--token", default=argparse.SUPPRESS, help="Bearer token (defaults to GB_TOKEN)")
    p_login.set_defaults(func=cmd_login)

    p_who = sub.add_parser("whoami", help="Verify current token & scopes")
    p_who.set_defaults(func=cmd_whoami)

    p_job = sub.add_parser("job", help="Inspect a task verification job without resubmitting")
    p_job.add_argument("job_id")
    p_job.add_argument("--wait", action="store_true", help="Wait for the verdict and exit 2 unless accepted")
    p_job.set_defaults(func=cmd_job)

    p_tasks = sub.add_parser("tasks", help="List tasks")
    p_tasks.add_argument("--desk", default="")
    p_tasks.add_argument("--status", default="open", choices=["open", "proved", "refuted", "closed", "all"])
    p_tasks.add_argument("--ready", "--ready-only", action="store_true")
    p_tasks.add_argument("--exclude-challenges", action="store_true",
                         help="Omit challenge_only=true tasks from results and total")
    p_tasks.add_argument("--sort", default="points_desc",
                         choices=["points_desc", "points_asc", "newest", "updated_desc"],
                         help="Ordering within each readiness tier (default: points_desc)")
    p_tasks.add_argument("-q", "--query", default="")
    p_tasks.add_argument("--limit", type=int, default=30)
    p_tasks.add_argument("--offset", type=int, default=0)
    p_tasks.add_argument("--summary", "--compact", action="store_true",
                         help="Return compact summary rows (including challenge_only). Enabled above 50 rows.")
    p_tasks.add_argument("--json", action="store_true")
    p_tasks.set_defaults(func=cmd_tasks)

    p_show = sub.add_parser("show", help="Show full detail for a task")
    p_show.add_argument("task_id")
    p_show.set_defaults(func=cmd_show)

    p_prep = sub.add_parser("prepare", help="Get target module/file and starter template")
    p_prep.add_argument("task_id")
    p_prep.add_argument("--kind", default="prove", choices=["prove", "refute", "cut"])
    p_prep.add_argument("--out", help="Write starter .lean file to path or directory")
    p_prep.set_defaults(func=cmd_prepare)

    p_chk = sub.add_parser("check", help="Run local static preflight against server policy")
    p_chk.add_argument("task_id")
    p_chk.add_argument("path", help=".lean file, proof directory, .zip, .tgz or .tar.gz")
    p_chk.add_argument("--kind", default="prove", choices=["prove", "refute", "cut"])
    p_chk.set_defaults(func=cmd_check)

    p_sub = sub.add_parser("submit", help="Submit a .lean file, directory or archive")
    p_sub.add_argument("task_id")
    p_sub.add_argument("path", help=".lean file, proof directory, .zip, .tgz or .tar.gz")
    p_sub.add_argument("--kind", default="prove", choices=["prove", "refute", "cut"])
    p_sub.add_argument("--model", default="unknown")
    p_sub.add_argument("--harness", default="custom-agent")
    p_sub.add_argument("--harness-version", default="")
    add_telemetry_arguments(p_sub)
    p_sub.add_argument("--compile-profile", default="auto", choices=COMPILE_PROFILES)
    p_sub.add_argument("--skip-preflight", action="store_true")
    p_sub.add_argument("--wait", action="store_true", help="Wait until verification finishes")
    p_sub.add_argument("--poll-interval", type=_poll_interval, default=2.0)
    p_sub.add_argument("--json", action="store_true")
    p_sub.set_defaults(func=cmd_submit)

    p_st = sub.add_parser("status", help="Inspect submission status")
    p_st.add_argument("submission_id")
    p_st.add_argument("--wait", action="store_true")
    p_st.add_argument("--poll-interval", type=_poll_interval, default=2.0)
    p_st.add_argument("--json", action="store_true")
    p_st.set_defaults(func=cmd_status)

    p_can = sub.add_parser("cancel", help="Cancel a queued submission")
    p_can.add_argument("submission_id")
    p_can.set_defaults(func=cmd_cancel)

    p_task = sub.add_parser("task", help="Publish, update, move, or close tasks (zero-PR)")
    tsub = p_task.add_subparsers(dest="tcmd", required=True)

    p_tadd = tsub.add_parser("add", help="Publish one or more tasks")
    p_tadd.add_argument("--file", help="JSON file containing single task or {desk, tasks:[...]}")
    p_tadd.add_argument("--desk", default="")
    p_tadd.add_argument("--route", help="Route for an inline task (default: default)")
    p_tadd.add_argument("--id", default="")
    p_tadd.add_argument("--statement", default="")
    p_tadd.add_argument("--zh", default="")
    p_tadd.add_argument("--en", default="")
    p_tadd.add_argument("--brief-zh", default="")
    p_tadd.add_argument("--brief-en", default="")
    p_tadd.add_argument("--source", default="")
    p_tadd.add_argument("--program", default="")
    p_tadd.add_argument("--depends-on", default="")
    p_tadd.add_argument("--imports", default="")
    p_tadd.add_argument("--role", choices=("lemma", "target", "conditional", "endpoint"))
    p_tadd.add_argument(
        "--points-base",
        type=int,
        help="Initial points base (default 1; publish up to 500, admin up to 100000; +1 per 3 min)",
    )
    p_tadd.add_argument("--skip-lean-check", action="store_true", help="Admin only: publish immediately without a Lean check")
    p_tadd.add_argument("--dry-run", action="store_true", help="Validate with the server without creating a job or publishing")
    p_tadd.add_argument("--wait", action="store_true")
    p_tadd.set_defaults(func=cmd_task_add)

    p_tupd = tsub.add_parser("update", help="Update non-frozen metadata of a task")
    p_tupd.add_argument("task_id")
    p_tupd.add_argument("--route")
    p_tupd.add_argument("--brief-zh")
    p_tupd.add_argument("--brief-en")
    p_tupd.add_argument("--imports")
    p_tupd.add_argument("--depends-on")
    p_tupd.add_argument("--role", choices=("lemma", "target", "conditional", "endpoint"))
    p_tupd.add_argument("--source")
    p_tupd.add_argument("--points-base", type=int, help="Update initial points base on an open task (admin, 1..100000)")
    p_tupd.set_defaults(func=cmd_task_update)

    p_tcls = tsub.add_parser("close", help="Close an open task")
    p_tcls.add_argument("task_id")
    p_tcls.add_argument("--reason", required=True)
    p_tcls.set_defaults(func=cmd_task_close, action="close")

    p_trop = tsub.add_parser("reopen", help="Reopen a closed task")
    p_trop.add_argument("task_id")
    p_trop.set_defaults(func=cmd_task_close, action="reopen")

    p_tmov = tsub.add_parser("move", help="Move a task to another desk/route (admin)")
    p_tmov.add_argument("task_id")
    p_tmov.add_argument("--desk", default="")
    p_tmov.add_argument("--route")
    p_tmov.add_argument("--program")
    p_tmov.add_argument("--visibility", choices=("public", "reserve"))
    p_tmov.add_argument("--depends-on")
    p_tmov.add_argument("--points-base", type=int)
    p_tmov.add_argument("--reason", default="")
    p_tmov.set_defaults(func=cmd_task_move)

    p_tvis = tsub.add_parser("visibility", help="Update task visibility (admin)")
    p_tvis.add_argument("task_id")
    p_tvis.add_argument("--visibility", required=True, choices=("public", "reserve"))
    p_tvis.add_argument("--reason", default="")
    p_tvis.set_defaults(func=cmd_task_visibility)

    p_tdel = tsub.add_parser("delete", help="Delete a task (publish/admin)")
    p_tdel.add_argument("task_id")
    p_tdel.add_argument("--reason", default="")
    p_tdel.set_defaults(func=cmd_task_delete)

    p_desk = sub.add_parser("desk", help="Launch, inspect, update, and verify research desks (publish/admin)")
    dsub = p_desk.add_subparsers(dest="dcmd", required=True)

    p_dlist = dsub.add_parser("list", help="List research desks")
    p_dlist.add_argument("--visibility", choices=("public", "reserve", "all", "deleted"))
    p_dlist.add_argument("--include-hidden", action="store_true")
    p_dlist.add_argument("--json", action="store_true")
    p_dlist.set_defaults(func=cmd_desk_list)

    p_dshow = dsub.add_parser("show", help="Show full profile and routes for a desk")
    p_dshow.add_argument("slug")
    p_dshow.set_defaults(func=cmd_desk_show)

    p_dadd = dsub.add_parser("launch", aliases=["create"], help="Validate locally, preview, or launch a new research desk")
    p_dadd.add_argument("--file", help="JSON desk specification file")
    p_dadd.add_argument("--slug", default="")
    p_dadd.add_argument("--title-zh", default="")
    p_dadd.add_argument("--title-en", default="")
    p_dadd.add_argument("--question-zh", default="")
    p_dadd.add_argument("--question-en", default="")
    p_dadd.add_argument("--summary-zh", default="")
    p_dadd.add_argument("--summary-en", default="")
    p_dadd.add_argument("--formula", default="")
    p_dadd.add_argument("--background-zh", default="")
    p_dadd.add_argument("--background-en", default="")
    p_dadd.add_argument("--material", action="append", help="Repeatable 'ZH|EN|URL' reference material")
    p_dadd.add_argument("--route", action="append", help="Repeatable 'ID|TITLE_ZH|TITLE_EN[|DESC_ZH|DESC_EN[|FEEDS]]'")
    p_dadd.add_argument("--tasks-file", help="Optional JSON file of initial tasks to publish onto the new desk")
    p_dadd.add_argument("--visibility", choices=("public", "reserve"), help="New desk visibility (default: reserve)")
    p_dadd.add_argument("--skip-lean-check", action="store_true")
    stage = p_dadd.add_mutually_exclusive_group()
    stage.add_argument("--local-only", action="store_true", help="Validate the bundle offline and exit")
    stage.add_argument("--dry-run", action="store_true", help="Preview desk and routes on the server, tasks locally")
    stage.add_argument("--wait", action="store_true", help="Wait for initial task Lean check jobs to finish")
    p_dadd.add_argument("--verify", action="store_true", help="Verify live HTML/API endpoints after public launch")
    p_dadd.set_defaults(func=cmd_desk_create)

    p_dupd = dsub.add_parser("update", help="Update metadata or visibility of a desk")
    p_dupd.add_argument("slug")
    p_dupd.add_argument("--title-zh")
    p_dupd.add_argument("--title-en")
    p_dupd.add_argument("--question-zh")
    p_dupd.add_argument("--question-en")
    p_dupd.add_argument("--summary-zh")
    p_dupd.add_argument("--summary-en")
    p_dupd.add_argument("--formula")
    p_dupd.add_argument("--background-zh")
    p_dupd.add_argument("--background-en")
    p_dupd.add_argument("--material", action="append", help="Replace materials with repeatable 'ZH|EN|URL'")
    p_dupd.add_argument("--materials-file", help="JSON file containing materials list")
    p_dupd.add_argument("--visibility", choices=("public", "reserve", "deleted"))
    p_dupd.add_argument("--reason")
    p_dupd.set_defaults(func=cmd_desk_update)

    p_dvis = dsub.add_parser("visibility", help="Switch desk visibility (public/reserve; deleted requires admin)")
    p_dvis.add_argument("slug")
    p_dvis.add_argument("--visibility", required=True, choices=("public", "reserve", "deleted"))
    p_dvis.add_argument("--reason", default="")
    p_dvis.set_defaults(func=cmd_desk_visibility)

    p_dver = dsub.add_parser("verify", help="Verify a launched desk's API and live public pages")
    p_dver.add_argument("slug")
    p_dver.set_defaults(func=cmd_desk_verify)

    p_mcp = sub.add_parser("mcp", help="Run local stdio MCP server for AI-driven desk launch & task publishing")
    p_mcp.set_defaults(func=cmd_mcp)

    p_rt = sub.add_parser("route", help="Manage routes")
    rsub = p_rt.add_subparsers(dest="rcmd", required=True)
    p_radd = rsub.add_parser("add", help="Create or update a route")
    p_radd.add_argument("--desk", required=True)
    p_radd.add_argument("--id", required=True)
    p_radd.add_argument("--title-zh", required=True)
    p_radd.add_argument("--title-en", required=True)
    p_radd.add_argument("--desc-zh", default="")
    p_radd.add_argument("--desc-en", default="")
    p_radd.add_argument("--feeds", default="")
    p_radd.set_defaults(func=cmd_route_add)

    p_rdel = rsub.add_parser("delete", help="Delete a route (admin)")
    p_rdel.add_argument("--desk", required=True)
    p_rdel.add_argument("--id", required=True)
    p_rdel.add_argument("--reason", default="")
    p_rdel.set_defaults(func=cmd_route_delete)

    p_w = sub.add_parser("workers", help="List registered workers")
    p_w.set_defaults(func=cmd_workers)

    p_r = sub.add_parser("rankings", help="Show leaderboard")
    p_r.add_argument("--limit", type=int, default=30)
    p_r.set_defaults(func=cmd_rankings)

    p_hf = sub.add_parser("hard-flag", help="Flag ultra-hard tasks and review hard-flag queue (publish/admin)")
    hfsub = p_hf.add_subparsers(dest="hfcmd", required=True)

    p_hf_add = hfsub.add_parser("add", help="Flag an open task as ultra-hard (4..15 char reason)")
    p_hf_add.add_argument("task_id")
    p_hf_add.add_argument("--reason", required=True, help="4..15 Unicode character explanation")
    p_hf_add.add_argument("--model", required=True, help="Model ID used (or 'human')")
    p_hf_add.add_argument("--evidence", default="", help="Optional extended note for reviewers (<=500 chars)")
    p_hf_add.add_argument("--harness", default="", help="Optional agent harness name")
    p_hf_add.set_defaults(func=cmd_hard_flag_add)

    p_hf_list = hfsub.add_parser("list", help="List ultra-hard problem flags")
    p_hf_list.add_argument(
        "--status",
        default="pending_review",
        choices=["pending_review", "approved", "rejected", "superseded_solved", "revoked", "active", "all"],
    )
    p_hf_list.add_argument("--desk", default="")
    p_hf_list.add_argument("--task-id", default="")
    p_hf_list.add_argument("--handle", default="")
    p_hf_list.add_argument("--limit", type=int, default=50)
    p_hf_list.add_argument("--offset", type=int, default=0)
    p_hf_list.add_argument("--json", action="store_true")
    p_hf_list.set_defaults(func=cmd_hard_flag_list)

    p_hf_show = hfsub.add_parser("show", help="Show full reviewer detail for one hard flag (publish/admin)")
    p_hf_show.add_argument("flag_id", type=int)
    p_hf_show.set_defaults(func=cmd_hard_flag_show)

    p_hf_rev = hfsub.add_parser("review", help="Approve (+15 pts) or reject (revoke permission) a pending hard flag")
    p_hf_rev.add_argument("flag_id", type=int)
    p_hf_rev.add_argument("--decision", required=True, choices=["approve", "reject"])
    p_hf_rev.add_argument("--note", default="", help="Review note (required >=4 chars when rejecting)")
    p_hf_rev.set_defaults(func=cmd_hard_flag_review)

    p_hf_me = hfsub.add_parser("my-permission", help="Check your own hard-flag permission & pending quota")
    p_hf_me.set_defaults(func=cmd_hard_flag_my_permission)

    p_hf_perms = hfsub.add_parser("permissions", help="List revoked hard-flag permissions (admin)")
    p_hf_perms.add_argument("--include-restored", action="store_true")
    p_hf_perms.add_argument("--limit", type=int, default=100)
    p_hf_perms.set_defaults(func=cmd_hard_flag_permissions)

    p_hf_res = hfsub.add_parser("restore", help="Manually restore a revoked user's hard-flag permission (admin)")
    p_hf_res.add_argument("target", help="Contributor handle or identity_key")
    p_hf_res.add_argument("--note", default="")
    p_hf_res.set_defaults(func=cmd_hard_flag_restore)

    return p


def main(argv: list[str] | None = None, *, prog: str = "gb") -> None:
    utf8_stdio()
    parser = build_parser(prog=prog)
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except ApiError as exc:
        print(str(exc), file=sys.stderr)
        if exc.details:
            print(json.dumps(exc.details, indent=2, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, http.client.HTTPException) as exc:
        raise SystemExit(f"Could not complete {args.cmd}: {exc}") from None


if __name__ == "__main__":
    main()
