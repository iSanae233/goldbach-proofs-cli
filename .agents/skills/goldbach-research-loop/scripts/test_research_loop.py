"""Offline regressions for the shared research workflow. No live account or Lean run."""
import contextlib
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import desk_auth as auth
import mols_workflow as flow


class Response(io.BytesIO):
    def __init__(self, data, status=200):
        super().__init__(json.dumps(data).encode())
        self.status = status
        self.headers = {}


class Probe(unittest.TestCase):
    def test_scope_does_not_override_denied_patch(self):
        def site(req, **kwargs):
            if req.method == "PATCH":
                raise urllib.error.HTTPError(req.full_url, 403, "denied", {}, io.BytesIO())
            return Response({"program": "unchanged", "scopes": ["publish"]})

        with patch.dict(os.environ, {"GOLDBACH_BASE": "https://offline.invalid", "GOLDBACH_PROBE_TASK": ""}), \
                patch("urllib.request.urlopen", side_effect=site):
            self.assertTrue(auth.can_write("synthetic"))
            self.assertFalse(auth.can_write("synthetic", "owned"))


class Reintegration(unittest.TestCase):
    def test_only_substitution_is_new_after_verification(self):
        ledger = {}
        event = dict(task_id="t", kind="proof", statement_sha256="a"*64, source="first")
        key = flow.register(ledger, event, "1")
        review = dict(status="verified", contributor="Alice", reviewer="reviewer",
                      record="first", record_sha256="c"*64, checked_at="2",
                      verification_stage="replay", evidence_sha256="b"*64,
                      scope=dict(object="sample", version="v1", mapping="direct",
                                 evidence_scope="fixed_sample", claim_scope="fixed_sample"))
        flow.transition(ledger, key, review, "2")
        consume = dict(deepcopy(review), status="reintegrated", parent_version="v1",
                       record="second", record_sha256="d"*64, reviewer="consumer",
                       obligation="o", substitution="sample", remaining="others",
                       already_covered=[], covered=["a"])
        before = deepcopy(ledger)
        for change in (dict(contributor="Bob"), dict(verification_stage="guess"),
                       dict(history=[]), dict(statement_sha256="e"*64),
                       dict(scope=dict(review["scope"], version="v2", object="full",
                                       claim_scope="mother_problem", evidence_scope="mother_problem"))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                flow.transition(deepcopy(ledger), key, dict(consume, **change), "3")
        review["scope"]["object"] = "changed"
        self.assertEqual(ledger, before)
        self.assertEqual(flow.transition(ledger, key, consume, "3"), 1)
        self.assertEqual(flow.transition(ledger, key, consume, "4"), 0)
        self.assertEqual([x["record_sha256"] for x in ledger[key]["history"]], ["c"*64, "d"*64])
        self.assertEqual(ledger[key]["reviewer"], "reviewer")
        self.assertEqual(ledger[key]["record_sha256"], "c"*64)
        self.assertEqual(ledger[key]["reintegration_review"]["reviewer"], "consumer")
        with self.assertRaises(ValueError):
            flow.transition(before, key, dict(review, scope=consume["scope"], reviewer="changed"), "4")
        self.assertEqual(flow.register(ledger, dict(event, evidence_sha256="b"*64), "5"), key)

class Monitor(unittest.TestCase):
    def test_missing_seed_and_reused_route(self):
        import watch_desks as watch
        desk = {"slug": "desk", "watched_routes": [{"route_id": "r", "track_a_ids": ["a"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                watch.load_initial_desk_state(dict(desk, baseline_snapshot=str(Path(tmp)/"absent")))
        def poll(state, rows):
            base = "https://offline.invalid"
            docs = [Response({"total_tasks": len(rows)}), Response({"total": len(rows), "tasks": rows})]
            with patch.object(watch.OPENER, "open", side_effect=docs), patch("time.sleep"):
                summary, state, events = watch.evaluate_desk(base, desk, state)
            return state, [e["priority"] for e in events], summary["pending_reintegration"]

        state, _, _ = poll(watch.load_initial_desk_state(desk), [])
        rows = [dict(id=i, role=role, status=status, statement_sha256="f"*64)
                for i, role, status in [("a", "lemma", "proved"), ("b", "target", "refuted"),
                                        ("c", "target", "proved")]]
        state, priorities, pending = poll(state, rows)
        self.assertEqual(priorities, ["P0", "P1", "P2"])
        self.assertEqual(len(pending), 3)
        desk["watched_routes"][0]["track_a_ids"] = ["z"]
        rows.append(dict(rows[0], id="z"))
        state, priorities, pending = poll(state, rows)
        self.assertEqual(priorities, ["P2"])
        self.assertEqual(poll(state, rows)[1], [])
        self.assertEqual(len(pending), 4)
        # First contact without a snapshot only queues watched unknown results.
        desk["watched_routes"][0]["track_b_ids"] = ["b", "c"]
        initial = watch.load_initial_desk_state(desk)
        state, priorities, pending = poll(initial, rows)
        self.assertEqual(priorities, ["P0", "P1", "P2"])
        self.assertEqual({e["task_id"] for e in pending}, {"z", "b", "c"})
        self.assertEqual(poll(state, rows)[1], [])
        known = watch.load_initial_desk_state(desk)
        known["reintegrations"] = state["reintegrations"]
        for e in known["reintegrations"].values():
            e["status"] = "no_new_information"
        _, priorities, pending = poll(known, rows)
        self.assertNotIn("P0", priorities)
        self.assertNotIn("P1", priorities)
        self.assertFalse(pending)

class Http(unittest.TestCase):
    def test_write_receipt_and_read_coverage(self):
        import desk_api as api
        calls = []
        def site(req, **kwargs):
            calls.append(req.method)
            raise urllib.error.HTTPError(req.full_url, 429, "busy", {"Retry-After": "300"}, io.BytesIO(b"busy"))
        with patch.dict(os.environ, {"GOLDBACH_BASE": "https://offline.invalid"}), \
                patch("urllib.request.urlopen", side_effect=site), patch("time.sleep") as wait:
            with contextlib.redirect_stderr(io.StringIO()):
                code, body = api.call("POST", "/api/v1/routes", {}, tok="test")
            self.assertEqual((code, body, calls), (429, "busy", ["POST"]))
            wait.assert_not_called()
            api.call("GET", "/api/v1/tasks", tok="", retries=2)
            wait.assert_called_once_with(300)
        for doc, complete in [([{"id": "a"}], False), ({"tasks": [{"id": "a"}], "total": 1}, True),
                              ({"tasks": [{"id": "a"}], "offset": 1, "total": 1}, False)]:
            with patch.dict(os.environ, {"GOLDBACH_BASE": "https://offline.invalid"}), \
                    patch("urllib.request.urlopen", return_value=Response(doc)):
                rows, info = api.fetch_all_tasks("all")
                self.assertEqual(info["complete"], complete)

class BatchLog(unittest.TestCase):
    def test_checker_stdout_binds_the_checked_file_to_both_release_modes(self):
        import lean_elab
        from test_mols_execution import BASE, Release, gate

        case = Release()
        case.setUp()
        self.addCleanup(case.doCleanups)
        doc, body, checks = case.fixture(desk="goldbach")
        source, log = case.root / "synthetic.lean", case.root / "batch.log"
        original = source.read_bytes()
        for option, raw, line in (("--batch", original, 2), ("--file", original.split(b"\n", 1)[1], 1)):
            with self.subTest(option=option):
                case.attach_stub(checks, raw.decode())
                diagnostic = f"{source}:{line}:0: warning: declaration uses `sorry`\n"
                with patch.dict(os.environ, {"GOLDBACH_LEAN_REPO": str(case.root)}), \
                        patch.object(sys, "argv", ["lean_elab", option, str(source)]), \
                        patch("subprocess.run") as run, contextlib.redirect_stdout(io.StringIO()) as stdout:
                    run.return_value.returncode = 0
                    run.return_value.stdout, run.return_value.stderr = diagnostic, ""
                    self.assertEqual(lean_elab.main(), 0)
                for encoding in ("utf-8", "utf-16"):
                    log.write_bytes(stdout.getvalue().encode(encoding))
                    checks["lean"]["evidence"][1] = case.ref(log)
                    case.save(doc, body)
                    gate.enforce(body, BASE, False, case.file)
                    gate.enforce(body, BASE, True, case.file)

    def test_no_success_receipt_when_source_changes_during_the_check(self):
        import lean_elab
        from subprocess import CompletedProcess

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "changing.lean"
            source.write_bytes(b"-- @@ a\nexample : (by exact True) := by sorry\n")

            def change(cmd, **kwargs):
                source.write_bytes(source.read_bytes().replace(b"True", b"False"))
                return CompletedProcess(cmd, 0, f"{source}:2:0: warning: declaration uses `sorry`\n", "")

            with patch.dict(os.environ, {"GOLDBACH_LEAN_REPO": tmp}), \
                    patch.object(sys, "argv", ["lean_elab", "--batch", str(source)]), \
                    patch("subprocess.run", side_effect=change), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(lean_elab.main(), 1)
                self.assertNotIn("LEAN_STUB_OK", out.getvalue())

    def test_nested_lean_comments_preserve_the_exact_goal_and_ignore_commented_markers(self):
        from task_contract import statement_in_stub
        goal = "by\n  /- outer /- inner -/ outer -/\n  exact True"
        raw = ("/-\n-- @@ ghost\n-/\n-- @@ L-one\n"
               f"theorem One : ({goal}) := by sorry\n").encode()
        self.assertTrue(statement_in_stub({"id": "L-one", "statement": goal}, raw))
        self.assertFalse(statement_in_stub({"id": "ghost", "statement": goal}, raw))
        self.assertFalse(statement_in_stub({"id": "L-one", "statement": goal.replace("inner", "other")}, raw))

    def test_one_placeholder_warning_per_id_and_file(self):
        import lean_elab
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            path = Path(tmp)/"Test.lean"
            path.write_text("-- @@ a\nexample : True := by sorry\n-- @@ b\nexample : True := by sorry\n")
            a = f"{path}:2:0: warning: declaration uses `sorry`\n"
            b = a.replace(":2:0:", ":4:0:")
            self.assertEqual(lean_elab.report(path, 0, a+b, batch=True), 0)
            for text in ("", a, a+a, a+b+a, a+b+"warning: unrelated", a+b.replace("Test.lean", "Other.lean")):
                self.assertEqual(lean_elab.report(path, 0, text, batch=True), 1, text)
            self.assertEqual(lean_elab.report(path, 0, "warning: general diagnostic"), 0)

def prepared(**values):
    row = dict(id="L-offline-demo", role="lemma", tier="hard", status_kind="mathlib_provable",
               desk="goldbach", route_id="demo", program="demo", module="Conjectures.Demo",
               file="lean/Conjectures/Demo.lean", source="https://offline.invalid/paper",
               statement="by\n  exact True", depends_on=[], imports=[],
               plain_statement={"zh": "样例", "en": "Example"}, brief={"zh": "简介", "en": "Brief"})
    return {**row, **values}


class PublicFields(unittest.TestCase):
    def test_targets_require_explicit_challenge_opt_in_on_both_export_paths(self):
        import publish_tasks
        import score_tasks as scores
        import task_contract
        row = prepared(role="target", tier="research", status_kind="open_conjecture",
                       challenge_only=True)
        valid, = scores.strip_for_payload(scores.score_batch([row]))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tasks.json"
            for flag in (None, False):
                draft, public = dict(row), dict(valid)
                for t in (draft, public):
                    if flag is None:
                        del t["challenge_only"]
                    else:
                        t["challenge_only"] = flag
                with self.subTest(flag=flag, path="payload"), self.assertRaisesRegex(ValueError, "challenge_only"):
                    scores.strip_for_payload(scores.score_batch([draft]))
                with self.subTest(flag=flag, path="batch"), self.assertRaisesRegex(ValueError, "challenge_only"):
                    scores.batch_envelope([public])
                with self.subTest(flag=flag, path="review"), self.assertRaisesRegex(ValueError, "challenge_only"):
                    task_contract.validate_row(public)
                path.write_text(json.dumps([public]), encoding="utf-8")
                with self.subTest(flag=flag, path="validate"), self.assertRaisesRegex(ValueError, "challenge_only"):
                    publish_tasks.load_batch(path)

    def test_one_frozen_goal_cannot_be_exported_under_two_ids(self):
        import score_tasks as scores
        first = prepared(id="L-first")
        copy = prepared(id="L-copy", brief={"en": "Reworded", "zh": "换了说明"})
        with self.assertRaisesRegex(ValueError, "L-first.*L-copy"):
            scores.strip_for_payload(scores.score_batch([first, copy]))
        # The same syntax can resolve differently with other imports.
        distinct = dict(copy, imports=["Other.Module"])
        self.assertEqual(len(scores.strip_for_payload(scores.score_batch([first, distinct]))), 2)

    def test_graph_scoring_and_safe_payload(self):
        import score_tasks as scores
        row = prepared(track="A", proof_basis="private", target_card="private", review_path="private",
                       rubric_codes={"G": "G2"})
        row["brief"]["note"] = "private"
        scored = scores.score_batch([row])
        self.assertEqual(scored[0]["scoring_breakdown"]["G"][0], "G0")
        public, = scores.strip_for_payload(scored)
        self.assertNotIn("private", json.dumps(public))
        self.assertNotIn("track", public)
        self.assertEqual(public["plain_statement"]["en"], "[Difficulty: hard] Example")
        row["track"] = "linnik-all-range"
        self.assertEqual(scores.strip_for_payload(scores.score_batch([row]))[0]["track"], "linnik-all-range")
        for change in (dict(role="target"), dict(tier="research", status_kind="open_conjecture"),
                       dict(statement="x"*8001), dict(brief={"zh": "单语"}), dict(role="bogus")):
            with self.subTest(change=list(change)), self.assertRaises(ValueError):
                scores.strip_for_payload(scores.score_batch([prepared(**change)]))
        target = prepared(id="L-open", role="target", tier="research", status_kind="open_conjecture",
                          challenge_only=True, statement="by exact 1 = 1")
        with self.assertRaises(ValueError):
            scores.strip_for_payload(scores.score_batch([target, prepared(depends_on=["L-open"])]))

    def test_payload_needs_explicit_classification_and_resolved_external_inputs(self):
        import score_tasks as scores
        for key in ("tier", "status_kind"):
            row = prepared()
            del row[key]
            with self.assertRaises(ValueError):
                scores.strip_for_payload(scores.score_batch([row]))
        scored = scores.score_batch([prepared(depends_on=["L-old"])])
        with self.assertRaises(ValueError):
            scores.strip_for_payload(scored)
        old = dict(id="L-old", statement_sha256="f"*64, status="proved")
        self.assertEqual(scores.strip_for_payload(scored, {"L-old": old})[0]["depends_on"], ["L-old"])
        for item in (dict(old, status="open"), dict(old, statement_sha256=""), dict(old, id="L-other"),
                     dict(old, statement="drift")):
            with self.assertRaises(ValueError):
                scores.strip_for_payload(scored, {"L-old": item})

    def test_stubs_and_unbalanced_goal_strings_do_not_ship_as_statements(self):
        import score_tasks as scores
        for text in ("by sorry", "by exact True)", "by exact (True", 'by exact "x"', "by trivial"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                scores.strip_for_payload(scores.score_batch([prepared(statement=text)]))

    def test_mirror_matches_actual_body_and_byte_budget(self):
        import check_texts
        import publish_tasks
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            tasks, mirror = Path(tmp)/"tasks.json", Path(tmp)/"mirror.json"
            mirror.write_text(json.dumps({"L-offline-demo": {"plain_en": "Example", "plain_zh": "样例",
                                                             "brief_en": "Brief", "brief_zh": "简介"}}))
            row = prepared(statement="界"*2666+"xx")
            with patch.object(sys, "argv", ["check_texts", "--tasks", str(tasks), "--texts-json", str(mirror)]):
                tasks.write_text(json.dumps([row]))
                self.assertEqual(check_texts.main(), 0)
                publish_tasks.load_tasks(tasks)
                row["brief"]["zh"] = "本轮"
                tasks.write_text(json.dumps([row]))
                self.assertEqual(check_texts.main(), 1)
                row["brief"]["zh"] = "简介"
                row["statement"] += "x"
                tasks.write_text(json.dumps([row]))
                self.assertEqual(check_texts.main(), 1)
                with self.assertRaises(ValueError):
                    publish_tasks.load_tasks(tasks)

class Example(unittest.TestCase):
    def test_bundled_example_is_one_coherent_pair(self):
        import score_tasks as scores
        path = Path(__file__).resolve().parents[1]/"examples"/"sample-batch.json"
        tasks = scores.load_records(path, payload=True)
        scored = scores.score_batch(tasks)
        self.assertEqual([t["scoring_breakdown"]["subtier"] for t in scored], ["medium", "research_open"])
        self.assertTrue(all(t["scoring_breakdown"]["Q"][0] != "Q0" for t in scored))
        self.assertEqual([t["role"] for t in scores.strip_for_payload(scored)], ["lemma", "target"])

    def test_generated_batch_matches_both_publishers_and_is_not_implicitly_approved(self):
        import check_texts
        import score_tasks as scores
        import mols_release_gate as gate
        import publish_tasks as publisher
        import sys
        import tempfile
        root = Path(__file__).resolve().parents[1]
        draft = str(root / "examples" / "sample-batch.json")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "五流 batch.json"
            command = ["score_tasks", "--tasks", draft, "--format", "batch", "--out", str(output)]
            with patch.object(sys, "argv", ["check_texts", "--tasks", draft]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(check_texts.main(), 0)
            with patch.object(sys, "argv", command):
                self.assertEqual(scores.main(), 0)
                with self.assertRaisesRegex(SystemExit, "already exists"):
                    scores.main()
            body = gate.load(output)
            desk, tasks = publisher.load_batch(output)
            self.assertEqual(body, publisher.envelope(tasks, desk))
            self.assertEqual(desk, "five-flow")
            self.assertTrue(tasks[1]["challenge_only"])
            self.assertNotIn("rubric_codes", tasks[0])
            review = gate.skeleton(body, publisher.PRODUCTION)
            gates = review["tasks"][tasks[1]["id"]]["gates"]
            self.assertEqual(gates["independent_review"]["granularity"],
                             {"decision": "UNKNOWN", "parent_effect": "", "why_separate": "", "wave_sha256": ""})
            self.assertEqual(gates["track_b_routing"]["routing"]["ordinary_claim_excluded"], "UNKNOWN")
            self.assertEqual(gates["preview"]["request_sha256"], gate.digest(body))
            empty = Path(tmp) / "review.json"
            empty.write_text(json.dumps(review), encoding="utf-8")
            pending = gate.issues(body, publisher.PRODUCTION, False, empty, all_desks=True)
            for task in tasks:
                errors = pending[task["id"]]
                self.assertIn("missing authors", errors)
                self.assertEqual({e.split(":", 1)[0] for e in errors[1:]}, set(gate.gate_names(task, False)))
            self.assertIn("desk_api.py routing --desk five-flow", " ".join(pending[tasks[1]["id"]]))
            with patch.dict(os.environ, {"GOLDBACH_RELEASE_REVIEW": ""}):
                with self.assertRaisesRegex(ValueError, "Release blocked"):
                    gate.enforce(body, publisher.PRODUCTION, False)

    def test_publisher_respects_staging_and_rejects_unrecognized_sites(self):
        import publish_tasks as publisher
        with (
            patch.dict(os.environ, {"GOLDBACH_BASE": publisher.STAGING}),
            patch.object(publisher, "Client") as client,
            patch.object(publisher, "credential", return_value="test"),
        ):
            self.assertEqual(publisher.main(["whoami"]), 0)
            client.assert_called_once_with(publisher.STAGING, "test")
        with patch.dict(os.environ, {"GOLDBACH_BASE": "https://other.invalid"}), (
            patch.object(publisher, "credential", side_effect=AssertionError)
        ), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(publisher.main(["whoami"]), 1)


if __name__ == "__main__":
    unittest.main()
