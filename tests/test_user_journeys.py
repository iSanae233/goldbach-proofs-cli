"""Run documented commands in child processes against an isolated, synthetic Desk."""

import gzip
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parents[1]
PASS = "fixture-contributor-pass"
TICKET = "fixture-upload-ticket"
ID = "L-erdos-demo"
TASK = {
    "id": ID, "desk": "erdos", "status": "open", "statement": "1 + 1 = 2", "imports": [],
    "module": "Conjectures.Erdos.Demo", "file": "lean/Conjectures/Erdos/Demo.lean",
    "plain_statement": {"zh": "测试题", "en": "Test"}, "challenge_only": False,
    "points": 5, "readiness": "ready",
}
DESK = "/problems/erdos/api/desk/"
REFUTE = "Conjectures.Cuts.Refute" + "a" * 24
SECRET_KEYS = (PASS, TICKET)


def target(kind):
    if kind == "prove":
        return TASK
    return {**TASK, "statement": "False", "module": REFUTE, "file": "lean/" + REFUTE.replace(".", "/") + ".lean"}


class FixtureDesk(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, payload):
        raw = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def route(self):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if body and self.headers.get_content_type() == "application/json":
            body = json.loads(body)
        self.server.calls.append((self.command, url.path, query, self.headers, body))
        if self.command == "GET":
            if url.path == "/api/v1/tasks/" + ID:
                return self.respond(200, TASK)
            if url.path == "/api/v1/tasks":
                if self.headers.get("X-Goldbach-Auth") != PASS:
                    return self.respond(401, {"error": "missing_test_pass"})
                offset = int(query.get("offset", 0))
                limit = int(query.get("limit", 50))
                rows = [{**TASK, "id": ID + "-challenge", "challenge_only": True}, TASK]
                return self.respond(200, {"tasks": rows[offset:offset + limit], "total": len(rows)})
            if url.path == "/api/v1/policy":
                return self.respond(200, {"max_file_bytes": 131072, "forbidden_patterns": ["sorry"]})
            if url.path == "/api/v1/submissions/sub_v3":
                return self.respond(200, {"submission_id": "sub_v3", "state": "accepted",
                                          "points_awarded": 5, "elapsed_ms": 17})
        if self.command == "POST":
            if url.path == DESK + "prepare-task":
                return self.respond(200, {"gap": target(body["kind"]), "kind": body["kind"]})
            if url.path == DESK + "submit-direct":
                if self.headers.get("X-Goldbach-Auth") != PASS:
                    return self.respond(401, {"error": "missing_test_pass"})
                return self.respond(200, {"submission_id": "desk_id", "upload_ticket": TICKET,
                                          "upload_url": self.server.base + "/upload", "points": 5})
            if url.path == DESK + "status":
                return self.respond(200, {"submission_id": "desk_id", "state": "accepted", "points": 5})
            if url.path == "/api/v1/prepare":
                gap = target(body["kind"])
                return self.respond(200, {
                    "task": gap, "kind": body["kind"], "statement": gap["statement"],
                    "target_file": gap["file"], "target_module": gap["module"],
                    "template": f"theorem {gap['module']} : ({gap['statement']}) := by\n  sorry\n",
                })
            if url.path == "/api/v1/submissions":
                return self.respond(201, {"submission_id": "sub_v3", "file_count": 1, "total_bytes": 62})
        if self.command == "PUT" and url.path == "/upload":
            if self.headers.get("X-Goldbach-Upload-Ticket") != TICKET:
                return self.respond(401, {"error": "missing_test_ticket"})
            return self.respond(200, {"received": True, "submission_id": "desk_id"})
        return self.respond(404, {"error": "unexpected_call"})

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = route


class UserJourneys(unittest.TestCase):
    launcher = [sys.executable, "-B", str(ROOT / "goldbach_cli.py")]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="Goldbach 空白 目录 ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.site = ThreadingHTTPServer(("127.0.0.1", 0), FixtureDesk)
        self.site.base = f"http://127.0.0.1:{self.site.server_port}"
        self.site.calls = []
        server = threading.Thread(target=self.site.serve_forever, args=(0.05,), daemon=True)
        server.start()
        self.addCleanup(self.site.server_close)
        self.addCleanup(server.join, 3)
        self.addCleanup(self.site.shutdown)
        self.env = {k: v for k, v in os.environ.items()
                    if k.upper() in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL")}
        self.env.update(
            PATH="", HOME=tmp.name, USERPROFILE=tmp.name, PYTHONUTF8="1", PYTHONNOUSERSITE="1", NO_PROXY="*",
            XDG_STATE_HOME=tmp.name, XDG_CONFIG_HOME=tmp.name, XDG_CACHE_HOME=tmp.name,
            GOLDBACH_SITE=self.site.base, GB_URL=self.site.base, GOLDBACH_BASE=self.site.base,
        )
        cache = self.root / "goldbach" / "auth-v1.json"
        cache.parent.mkdir()
        cache.write_text(json.dumps({"alice@" + self.site.base: {
            "contributor_pass": PASS, "expires_at": 4102444800, "updated_at": 1, "site": self.site.base,
        }}), encoding="utf-8")

    def invoke(self, *args, stdin="", launcher=None):
        result = subprocess.run([*(launcher or self.launcher), *args], input=stdin, cwd=self.root, env=self.env, timeout=30,
                                text=True, encoding="utf-8", capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout[:300])
        for secret in SECRET_KEYS:
            self.assertNotIn(secret, result.stdout + result.stderr)
        return result

    def test_shortlist_prepare_preflight_upload_and_recover_with_a_moved_file(self):
        listing = json.loads(self.invoke("tasks", "--exclude-challenges", "--problem", "erdos", "--ready-only", "--compact",
                                         "--limit", "1").stdout)
        self.assertEqual([t["id"] for t in listing["tasks"]], [ID])
        self.assertEqual([call[2]["offset"] for call in self.site.calls], ["0", "1"])
        self.assertTrue(
            all(
                call[2]["ready_only"] == "1"
                and call[2].get("summary") == "1"
                and call[2].get("exclude_challenges") == "1"
                for call in self.site.calls
            )
        )
        proof = self.root / "我的 proof.lean"
        prepared = json.loads(self.invoke("prepare", ID, "--out", str(proof)).stdout)
        self.assertEqual(prepared["gap"]["id"], ID)
        self.assertIn(ID, prepared["discussion"]["search_url"])
        self.assertEqual(proof.read_bytes(), prepared["template"].encode())
        source = proof.read_bytes().replace(b"sorry", b"rfl")
        proof.write_bytes(source)
        args = ("submit", str(proof), "--gap", ID, "--problem", "erdos")
        preview = json.loads(self.invoke(*args, "--dry-run").stdout)
        self.assertEqual(preview["preflight"], "PASS")
        self.assertFalse(list(self.root.glob(".submit-state*")))
        receipt = json.loads(self.invoke(*args, "--handle", "alice").stdout)
        self.assertIn("--problem erdos", receipt["status_cmd"])
        self.assertEqual(receipt["submission_id"], "desk_id")
        proof.unlink()
        self.assertEqual(json.loads(self.invoke(*args, "--status").stdout)["state"], "accepted")
        self.assertEqual([(method, path) for method, path, *_ in self.site.calls], [
            ("GET", "/api/v1/tasks"), ("GET", "/api/v1/tasks"), ("GET", "/api/v1/tasks/" + ID),
            ("POST", DESK + "prepare-task"), ("GET", "/api/v1/agent-exchange/entries"),
            ("POST", DESK + "prepare-task"), ("POST", DESK + "prepare-task"),
            ("POST", DESK + "submit-direct"), ("PUT", "/upload"), ("POST", DESK + "status"),
        ])
        register, upload, status = self.site.calls[-3:]
        self.assertEqual(register[4]["source_sha256"], hashlib.sha256(source).hexdigest())
        self.assertEqual(register[3]["Authorization"], status[3]["Authorization"])
        self.assertNotIn("Authorization", upload[3])
        self.assertEqual(gzip.decompress(upload[4]), b"GBDL\x01" + struct.pack("<I", len(source)) + source + bytes(4))

    def test_refutation_zip_uses_correct_module_desk_kind_and_receipt(self):
        src = self.root / "反驳.zip"
        with zipfile.ZipFile(src, "w") as fp:
            fp.writestr(target("refute")["file"], f"theorem {REFUTE} : ¬ (False) := by simp\n".encode())
        args = ("submit", str(src), "--gap", ID, "--problem", "erdos", "--kind", "refute")
        receipt = json.loads(self.invoke(*args, "--handle", "alice").stdout)
        self.assertIn("--kind refute", receipt["status_cmd"])
        self.assertEqual(self.site.calls[1][4]["module"], REFUTE)
        self.assertEqual(self.site.calls[1][4]["kind"], "refute")
        src.unlink()
        self.assertEqual(json.loads(self.invoke(*args, "--status").stdout)["submission_id"], "desk_id")
        self.assertEqual(self.site.calls[-1][1], DESK + "status")
        self.assertEqual([c[0] for c in self.site.calls], ["POST", "POST", "PUT", "POST"])

    def test_v3_template_check_submit_wait_do_not_use_desk_registration(self):
        proof = self.root / "文件.lean"
        self.invoke("v3", "prepare", ID, "--out", str(proof))
        proof.write_bytes(proof.read_bytes().replace(b"sorry", b"rfl"))
        self.assertIn("PREFLIGHT OK", self.invoke("v3", "check", ID, str(proof)).stdout)
        result = json.loads(self.invoke("v3", "submit", ID, str(proof), "--wait", "--json").stdout)
        self.assertEqual(result["state"], "accepted")
        self.assertEqual([c[1] for c in self.site.calls], [
            "/api/v1/prepare", "/api/v1/prepare", "/api/v1/policy", "/api/v1/prepare", "/api/v1/policy",
            "/api/v1/submissions", "/api/v1/submissions/sub_v3",
        ])
        self.assertEqual(self.site.calls[-2][4]["files"], [{"path": TASK["file"], "content": proof.read_text()}])
        self.assertFalse(list(self.root.glob(".submit-state*")))

    def test_stdio_and_exported_research_script_read_only(self):
        messages = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call",
             "params": {"name": "goldbach_list_tasks", "arguments": {"desk": "erdos", "limit": 2}}},
            {"id": 4, "method": "tools/call",
             "params": {"name": "goldbach_launch_desk_bundle", "arguments": {"dry_run": "false"}}},
        ]
        stdin = "".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in messages)
        replies = [json.loads(line) for line in self.invoke("mcp", stdin=stdin).stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-11-25")
        self.assertIn("goldbach_list_tasks", [t["name"] for t in replies[1]["result"]["tools"]])
        self.assertEqual(replies[2]["result"]["structuredContent"]["tasks"][1]["plain_statement"]["zh"], "测试题")
        self.assertTrue(replies[3]["result"]["isError"])
        self.invoke("skills", "install", "goldbach-research-loop", "--dest", "skills")
        script = self.root / "skills" / "goldbach-research-loop" / "scripts" / "desk_api.py"
        self.env["GOLDBACH_AUTH_PASS"] = PASS
        self.env["GOLDBACH_PROBE_TASK"] = ID
        read = self.invoke("tasks", "--desk", "erdos", "--limit", "1", launcher=[sys.executable, "-B", str(script)])
        self.assertEqual(set(json.loads(read.stdout)), {ID, ID + "-challenge"})
        report = json.loads(read.stderr)
        self.assertTrue(report["complete"])
        self.assertEqual(report["collected"], 2)
        self.assertEqual([(c[0], c[1]) for c in self.site.calls], [("GET", "/api/v1/tasks")] * 3)
