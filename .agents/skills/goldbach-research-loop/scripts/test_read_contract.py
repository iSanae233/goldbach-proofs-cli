"""Read-only survey and first-challenge regressions with synthetic server data."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import desk_api as api
import desk_auth as auth
import parent_target
import preflight
import watch_desks as watch

BASE = "https://test.invalid"
TOKEN = "only-for-synthetic-list-reads"


class Response(io.BytesIO):
    def __init__(self, value, status=200):
        super().__init__(json.dumps(value).encode())
        self.status = status
        self.headers = {}


class RedirectedOutputTests(unittest.TestCase):
    def test_bilingual_batch_does_not_depend_on_the_windows_code_page(self):
        scripts = Path(__file__).resolve().parent
        sample = scripts.parent / "examples" / "sample-batch.json"
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, "-B", str(scripts / "score_tasks.py"), "--tasks", str(sample), "--format", "batch"],
                cwd=tmp, env={**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252"},
                capture_output=True, encoding="utf-8", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = json.loads(result.stdout)["tasks"]
            self.assertIn("∀", rows[0]["statement"])
            self.assertTrue(rows[0]["plain_statement"]["zh"])
            self.assertEqual(list(Path(tmp).iterdir()), [])


class SurveyTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"GOLDBACH_BASE": BASE, "GOLDBACH_TOKEN": TOKEN,
                                      "GOLDBACH_PROBE_TASK": "L-do-not-patch"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_watcher_redacts_credentials_in_http_errors(self):
        reader = TOKEN + r"\reader"
        os.environ["GOLDBACH_AUTH_PASS"] = reader
        body = {"error": f"denied: Bearer {TOKEN}", "details": [reader, 403]}
        error = HTTPError(BASE, 403, "Forbidden", {}, Response(body))
        with patch.object(watch.OPENER, "open", side_effect=error):
            result = watch.http_get_json(BASE, "/api/v1/tasks", retries=1)
        self.assertEqual(result, (403, {"error": "denied: Bearer [redacted]", "details": ["[redacted]", 403]}))

    def test_watcher_masks_plain_text_in_desk_failure(self):
        body = io.BytesIO(f"access denied for {TOKEN}".encode())
        error = HTTPError(BASE, 401, "Unauthorized", {}, body)
        with patch.object(watch.OPENER, "open", side_effect=error), self.assertRaises(RuntimeError) as failure:
            watch.evaluate_desk(BASE, {"slug": "example"}, {})
        message = str(failure.exception)
        self.assertIn("HTTP 401", message)
        self.assertIn("access denied for [redacted]", message)
        self.assertNotIn(TOKEN, message)

    def test_watcher_redacts_transport_error_after_retry(self):
        reader = r"synthetic\reader's"
        os.environ["GOLDBACH_AUTH_PASS"] = reader
        failure = OSError(f'offline: "{reader}" {TOKEN}')
        with patch.object(watch.OPENER, "open", side_effect=failure), patch("time.sleep") as sleep:
            result = watch.http_get_json(BASE, "/api/v1/tasks", retries=2)
        sleep.assert_called_once()
        expected = OSError('offline: "[redacted]" [redacted]')
        self.assertEqual(result, (-1, {"error": repr(expected)}))

    def test_watcher_preserves_successful_task_data(self):
        body = {"tasks": [{"statement": TOKEN}]}
        with patch.object(watch.OPENER, "open", return_value=Response(body)):
            self.assertEqual(watch.http_get_json(BASE, "/api/v1/tasks"), (200, body))

    def test_new_candidates_are_compared_with_each_other_once(self):
        import collision_check
        with tempfile.TemporaryDirectory() as tmp:
            new, corpus = Path(tmp)/"draft.json", Path(tmp)/"old.json"
            corpus.write_text(json.dumps([{"id": "L-old", "text": "unrelated"}]))
            rows = [{"id": "L-one", "text": "sum of squares for n = 10"},
                    {"id": "L-two", "text": "sum of squares for n = 11"},
                    {"id": "L-three", "text": "other"}]
            new.write_text(json.dumps(rows))
            out = io.StringIO()
            with patch.object(sys, "argv", ["check", "--new", str(new), "--corpus", str(corpus)]), redirect_stdout(out):
                self.assertEqual(collision_check.main(), 1)
            self.assertEqual(out.getvalue().count("L-one <-> L-two"), 1)
            self.assertEqual(out.getvalue().count("<->"), 1)
            new.write_text(json.dumps([rows[0], rows[2]]))
            with patch.object(sys, "argv", ["check", "--new", str(new), "--corpus", str(corpus)]), redirect_stdout(out):
                self.assertEqual(collision_check.main(), 0)

    def test_compare_supports_real_batches_and_detects_reuse_of_the_same_statement(self):
        import collision_check
        candidate = {"id": "L-new", "statement": "∀ x : Nat, x = x", "plain_statement": {"zh": "新文案"}}
        old = {**candidate, "id": "L-old", "plain_statement": {"zh": "另一种描述"}}
        with tempfile.TemporaryDirectory() as tmp:
            new, corpus = Path(tmp) / "batch.json", Path(tmp) / "corpus.json"
            new.write_text(json.dumps({"desk": "desk", "tasks": [candidate]}), encoding="utf-8-sig")
            corpus.write_text(json.dumps({old["id"]: old}), encoding="utf-8")
            out = io.StringIO()
            with patch.object(sys, "argv", ["check", "--new", str(new), "--corpus", str(corpus)]), redirect_stdout(out):
                self.assertEqual(collision_check.main(), 1)
            self.assertIn("L-old", out.getvalue())
            self.assertIn("1.000", out.getvalue())
            for incomplete in ({"tasks": [old], "total": 2}, {}, [{"id": "L-id"}], [old, old]):
                corpus.write_text(json.dumps(incomplete), encoding="utf-8")
                with self.assertRaises(ValueError):
                    collision_check.corpus_rows(corpus)

    def test_get_scope_check_and_preview_never_do_an_implicit_patch(self):
        calls = []

        def site(req, **kwargs):
            calls.append((req.method, urlsplit(req.full_url).path))
            if req.full_url.endswith("/whoami"):
                return Response({"scopes": ["publish"]})
            self.assertEqual(req.get_header("Authorization"), "Bearer " + TOKEN)
            if req.method == "POST":
                return Response({"dry_run": True, "ok": True})
            return Response({"total": 0, "tasks": []})

        with patch("urllib.request.urlopen", side_effect=site), patch.object(watch.OPENER, "open", side_effect=site):
            rows, report = api.fetch_all_tasks("all")
            self.assertEqual(rows, {})
            self.assertTrue(report["complete"])
            status, _ = watch.fetch_all_desk_tasks(BASE, "example")
            self.assertEqual(status, 200)
            with patch.object(api.release_gate, "enforce"), patch.object(api.release_gate, "exact_preview"):
                code, _ = api.call("POST", "/api/v1/tasks", {"tasks": [{"id": "L-x"}]}, dry_run=True)
                self.assertEqual(code, 200)
        self.assertEqual(calls, [
            ("GET", "/api/v1/tasks"), ("GET", "/api/v1/tasks"),
            ("GET", "/api/v1/whoami"), ("POST", "/api/v1/tasks"),
        ])

    def test_contributor_reads_only_lists_on_selected_site(self):
        with patch.dict(os.environ, {"GOLDBACH_TOKEN": "", "GOLDBACH_AUTH_PASS": "pass"}):
            self.assertEqual(auth.reader_headers(BASE, "/api/v1/tasks?limit=1"), {"X-Goldbach-Auth": "pass"})
            self.assertEqual(auth.reader_headers(BASE, "/api/v1/jobs/job_x"), {})
            self.assertEqual(auth.reader_headers("https://other.invalid", "/api/v1/tasks"), {})
            self.assertEqual(auth.reader_headers(BASE, "/api/v1/routes"), {})
            with patch("urllib.request.urlopen", side_effect=AssertionError):
                self.assertEqual(api.call("PATCH", "/api/v1/tasks/L-x", {})[0], -1)

    def test_401_is_actionable_and_not_retried(self):
        with patch.object(api, "call", return_value=(401, "{}")) as call, patch("time.sleep") as sleep:
            rows, report = api.fetch_all_tasks("open")
        self.assertFalse(rows)
        self.assertFalse(report["complete"])
        self.assertIn("GOLDBACH_AUTH_PASS", report["shortfalls"][0])
        call.assert_called_once()
        sleep.assert_not_called()

    def test_short_server_pages_preserve_desk_and_full_fields(self):
        paths = []

        def call(method, path):
            paths.append(path)
            query = parse_qs(urlsplit(path).query)
            self.assertEqual(query["desk"], ["a-test"])
            self.assertNotIn("summary", query)
            i = int(query["offset"][0])
            return 200, json.dumps({"total": 2, "offset": i, "tasks": [
                {"id": f"L-{i}", "desk": "a-test", "challenge_only": False, "statement": "P"},
            ]})
        output, err = io.StringIO(), io.StringIO()
        with patch.object(api, "call", side_effect=call), redirect_stdout(output), redirect_stderr(err):
            self.assertEqual(api.main(["tasks", "--desk", "a-test", "--status", "all"]), 0)
        self.assertEqual(len(paths), 2)
        self.assertEqual(json.loads(output.getvalue())["L-1"]["statement"], "P")
        self.assertEqual(json.loads(err.getvalue())["api_total"], 2)

    def test_cli_summary_is_explicit_and_mistyped_options_do_not_write(self):
        with patch.object(api, "call", return_value=(200, '{"total":0,"tasks":[]}')) as call, (
            redirect_stdout(io.StringIO())
        ), redirect_stderr(io.StringIO()):
            self.assertEqual(api.main(["search", "match", "--limit", "130", "--summary", "--desk", "a"]), 0)
            self.assertIn("&summary=1", call.call_args.args[1])
            self.assertIn("&desk=a", call.call_args.args[1])
            for args in (["tasks", "--limit", "51"], ["tasks", "--status", "opne"],
                         ["patch", "L-x", "data.json", "--dry-run"], ["post", "data.json", "--comm"]):
                with self.assertRaises(SystemExit):
                    api.main(args)
            call.assert_called_once()

    def test_wrong_desk_duplicate_and_truncated_corpora_fail_closed(self):
        row = {"id": "L-a", "desk": "a"}
        for batches in (([dict(row, desk="b")],), ([row], [row]), ([row], [])):
            pages = [(200, json.dumps({"total": 2, "tasks": batch})) for batch in batches]
            with patch.object(api, "call", side_effect=pages):
                _, report = api.fetch_all_tasks("all", desk="a")
            self.assertFalse(report["complete"])

    def test_incomplete_walk_cannot_write_a_clean_looking_export(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(api, "call", return_value=(401, "{}")), (
            redirect_stderr(io.StringIO())
        ):
            out = Path(tmp) / "tasks.json"
            self.assertEqual(api.main(["tasks", "--out", str(out)]), 1)
            self.assertFalse(out.exists())

    def test_wait_reports_actual_verdict_using_get_only(self):
        for verdict, expected in (("accepted", 0), ("rejected", 1)):
            with patch.object(api, "call", side_effect=[
                (200, '{"state":"running"}'),
                (200, json.dumps({"state": "completed", "result": {"verdict": verdict}})),
            ]) as request, patch("time.sleep"), redirect_stdout(io.StringIO()):
                self.assertEqual(api.main(["job", "job_synthetic", "--wait"]), expected)
                self.assertEqual([c.args for c in request.call_args_list], [("GET", "/api/v1/jobs/job_synthetic")] * 2)

    def test_public_overview_alone_cannot_pass_preflight(self):
        for code, expected in ((200, 0), (401, 1)):
            with patch.object(sys, "argv", ["preflight.py"]), patch.object(preflight, "_get", side_effect=[
                (200, "{}"), (200, "{}"), (code, '{"total":0,"tasks":[]}'),
            ]), patch.object(preflight, "check_lean", return_value=False), (
                patch.object(auth, "get_token", side_effect=AssertionError)
            ), redirect_stdout(io.StringIO()):
                self.assertEqual(preflight.main(), expected)

    def test_first_challenge_never_infers_claim_policy_from_visible_metadata(self):
        target = {"id": "L-d-target", "challenge_only": True, "origin": "dynamic", "role": "target", "status": "open"}
        for rows, observation in (({}, "EMPTY_DESK"), ({"L-d-target": target}, "VISIBLE_CHALLENGES"),
                                  ({"L-d-target": {}}, "INCOMPLETE")):
            result = parent_target.routing_observation("d", rows, {"complete": True, "summary": False})
            self.assertEqual(result["observation"], observation)
            self.assertEqual(result["track_b_routing"], "UNKNOWN")
            self.assertFalse(result["claim_checked"])
        out = io.StringIO()
        with patch.object(api, "call", return_value=(200, '{"total":0,"tasks":[]}')) as call, redirect_stdout(out):
            self.assertEqual(api.main(["routing", "--desk", "d"]), 0)
        self.assertEqual(json.loads(out.getvalue())["observation"], "EMPTY_DESK")
        self.assertEqual(call.call_args.args[0], "GET")
        self.assertIn("/api/v1/tasks?", call.call_args.args[1])

    def test_auth_and_publisher_send_gzip_and_decode_compressed_responses(self):
        import gzip
        import publish_tasks as publisher

        class GzipResponse(io.BytesIO):
            def __init__(self, value, status=200):
                super().__init__(gzip.compress(json.dumps(value).encode("utf-8")))
                self.status = status
                self.headers = {"Content-Encoding": "gzip"}

        def require_gzip(req, **kwargs):
            encoding = (req.get_header("Accept-encoding") or "").lower()
            if "gzip" not in encoding:
                body = io.BytesIO(b'{"error":"compression_required"}')
                raise HTTPError(req.full_url, 406, "Not Acceptable", {}, body)
            path = urlsplit(req.full_url).path
            if path.endswith("/whoami"):
                return GzipResponse({"scopes": ["publish"]})
            if path.endswith("/routes"):
                return GzipResponse({"routes": []})
            if path.endswith("/tasks/L-gz-1"):
                return GzipResponse({"id": "L-gz-1", "status": "open", "desk": "five-flow"})
            if path.endswith("/tasks/L-gz-err"):
                err_body = GzipResponse({"error": "not_found"}, status=404)
                raise HTTPError(req.full_url, 404, "Not Found", err_body.headers, err_body)
            return GzipResponse({"ok": True})

        with patch("urllib.request.urlopen", side_effect=require_gzip):
            self.assertEqual(auth.routes_status(TOKEN), 200)
            self.assertTrue(auth.whoami_can_publish(TOKEN))

        client = publisher.Client(BASE, "gb_synthetic_token_0123456789")
        with patch.object(client.opener, "open", side_effect=require_gzip), redirect_stdout(io.StringIO()):
            client.check_scope()
            row = client.read_task("L-gz-1")
            self.assertEqual(row["id"], "L-gz-1")
            with self.assertRaisesRegex(publisher.PublishError, "HTTP 404.*not_found"):
                client.read_task("L-gz-err")
