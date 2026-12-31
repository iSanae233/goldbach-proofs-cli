"""Targeted offline MOLS workflow tests. No test runs Lean or sends HTTP."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
import desk_api
import mols_release_gate as gate
import mols_workflow as flow
import publish_tasks as publisher
import watch_desks as watch

BASE = "https://www.goldbach.tech"
NOW = datetime.now(timezone.utc) - timedelta(minutes=2)
AT = NOW.isoformat()
R6_ID = "L-mols-ten-s3-two-footprints"
R6_STMT = "01083c2e93f9a8d14e2c2c221eb1834387029bf3e9aded6070b986626a1e3a11"
R6_PROOF = "24e90db34270f08895379de81bb89cc38327e4a438a8b8a1ce55c571129ea0df"
R6_SUB = "sub_40cabb695fc88d89f3a187e265239267"
REPORTS = (Path(__file__).resolve().parent / ".." / ".." / ".." / ".." /
           "reports" / "mols-ten-skill-run-20261214").resolve()


def write(path, doc):
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def scoped(s="fixed_sample", claim=None, outcome="REJECTED"):
    return {"object": "Historical R2 fixed 56 comparison", "version": "local-frozen",
            "mapping": "fixed extension only", "evidence_scope": s,
            "claim_scope": claim or s, "outcome": outcome,
            "asserts_exclusion": outcome == "REJECTED", "asserts_true_feasible": False}


class Response(io.BytesIO):
    status = 200


class Release(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.note = self.root / "synthetic.txt"
        self.note.write_text("Synthetic offline attestation test; not a real acceptance", encoding="utf-8")
        self.file = self.root / "review.json"
        self.payload = self.root / "payload.json"

    def ref(self, path):
        return {"path": path.name, "sha256": gate.raw_hash(path.read_bytes())}

    def attach_stub(self, checks, content, count=1):
        """Simulate an attached checker log. The checker itself has separate offline tests."""
        stub, log = self.root / "synthetic.lean", self.root / "batch.log"
        stub.write_bytes(content.encode())
        digest = self.ref(stub)["sha256"]
        log.write_bytes((f"synthetic.lean rc=0 error-lines=0 warnings={count}\n"
                         f"LEAN_STUB_OK sha256={digest} errors=0 sorry_warnings={count}\n").encode())
        checks["lean"]["evidence"] = [self.ref(self.note), self.ref(log), self.ref(stub)]
        checks["lean"]["lean"]["stub_sha256"] = digest

    def fixture(self, role="lemma", desk="mols-ten", deps=()):
        module = "Conjectures." + ("MolsTen" if desk == "mols-ten" else "Goldbach") + ".Synthetic"
        t = {"id": f"L-{desk}-synthetic", "desk": desk, "route_id": desk + "-test",
             "module": module, "file": "lean/" + module.replace(".", "/") + ".lean",
             "statement": "by\n  exact True", "role": role, "points_base": 82 if role == "target" else 19,
             "program": "synthetic", "source": "https://offline.invalid/paper", "depends_on": list(deps), "imports": [],
             "plain_statement": ({"en": "[Difficulty: research-level] synthetic", "zh": "【难度：研究级】离线样例"}
                                 if role == "target" else {"en": "[Difficulty: hard] synthetic", "zh": "【难度：困难】离线样例"}),
             "brief": {"en": "synthetic", "zh": "离线样例"}}
        if role == "target":
            t["challenge_only"] = True
        body = {"desk": desk, "tasks": [t]}
        doc = gate.skeleton(body, BASE)
        rec = doc["tasks"][t["id"]]
        rec["authors"] = ["SyntheticAuthor"]
        for check in rec["gates"].values():
            check.update(status="PASS", reviewer="SyntheticReviewer", checked_at=AT,
                         judgment="Synthetic affirmative attestation", evidence=[self.ref(self.note)])
        gs = rec["gates"]
        gs["independent_review"]["granularity"] = {
            "decision": "KEEP", "parent_effect": "excludes the synthetic exceptional case",
            "why_separate": "both synthetic routes consume this result",
            "wave_sha256": self.ref(self.note)["sha256"]}
        gs["dedupe"]["reviewer"] = "SecondReviewer"
        gs["scope"]["scope"] = scoped()
        e = self.ref(self.note)["sha256"]
        gs["dedupe"]["dedupe"] = {"remaining_work": "synthetic difference", "judgment": "test only",
            "nearby": [{"reference": "synthetic old theorem", "comparison": "not the same conclusion",
                        "relation": "different", "disposition": "only offline test"}],
            "sources": [{"source": k, "expected": 5, "actual": 5, "version": "synthetic",
                         "scope": "test", "status_filter": "all", "checked_at": AT,
                         "phase": "pre_release", "outcome": "COMPLETE", "pagination_complete": True,
                         "failed_requests": [], "evidence_sha256": [e]} for k in sorted(gate.SOURCES)]}
        gs["lean"]["lean"] = {"toolchain": "synthetic-v", "dependency_revision": "synthetic-lock",
                              "exit_code": 0,
                              "extracted_statement_sha256": rec["statement_sha256"]}
        self.attach_stub(gs, f"-- @@ {t['id']}\ntheorem Synthetic : ({t['statement']}) := by sorry\n")
        gs["texts_score"]["text_score"] = {"hard_errors": 0, "points_base": t["points_base"],
                "band": "research_open" if role == "target" else "hard", "rubric_revision": "synthetic"}
        gs["authorization"]["authorization"] = {"actions": ["preview", "commit"], "reference": "offline"}
        if role == "target":
            gs["track_b_routing"]["routing"] = dict(desk=desk, cohort="dynamic",
                contract_revision="synthetic-only", ordinary_recommendation_excluded="PASS",
                ordinary_claim_excluded="PASS", dynamic_creation_supported="PASS", research_opt_in="PASS")
        receipt = {"dry_run": True, "validated": 1, "tasks": [
            {**t, "statement_sha256": rec["statement_sha256"]}]}
        receipt_path = self.root / "preview.json"
        write(receipt_path, receipt)
        gs["preview"]["evidence"] = [self.ref(receipt_path)]
        gs["preview"]["request_sha256"] = gate.digest(body)
        self.save(doc, body)
        return doc, body, gs

    def save(self, doc, body):
        write(self.file, doc)
        write(self.payload, body)

    def checks(self, body, commit=True):
        return gate.issues(body, BASE, commit, self.file, NOW)

    def test_granularity_review_blocks_both_clients_before_network(self):
        for desk in ("goldbach", "mols-ten"):
            doc, body, gates = self.fixture(desk=desk)
            review = gates["independent_review"]
            keep = review.pop("granularity")
            for plan in (None, dict(keep, decision="MERGE"), dict(keep, why_separate=" "),
                         dict(keep, parent_effect="")):
                if plan is not None:
                    review["granularity"] = plan
                self.save(doc, body)
                with self.subTest(desk=desk, plan=plan), patch.dict(os.environ, {
                        "GOLDBACH_RELEASE_REVIEW": str(self.file), "GOLDBACH_BASE": BASE}):
                    client = publisher.Client(BASE)
                    with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")), \
                            patch.object(client.opener, "open", side_effect=AssertionError("unexpected network")):
                        code, reason = desk_api.call("POST", "/api/v1/tasks", body, dry_run=True, tok="offline")
                        self.assertEqual(code, -1)
                        self.assertIn("granularity", reason)
                        with self.assertRaisesRegex(publisher.PublishError, "granularity"):
                            client.request("tasks", body)

    def test_wave_plan_is_bound_across_requests(self):
        doc, body, gates = self.fixture(desk="goldbach")
        wave = self.root / "whole-wave.md"
        wave.write_text("first request and remaining candidates")
        ref = self.ref(wave)
        dedupe = gates["dedupe"]
        dedupe["evidence"].append(ref)
        batch = next(row for row in dedupe["dedupe"]["sources"] if row["source"] == "batch")
        batch["evidence_sha256"] = [ref["sha256"]]
        self.save(doc, body)
        with self.assertRaisesRegex(ValueError, "wave_sha256"):
            gate.enforce(body, BASE, False, self.file)
        gates["independent_review"]["granularity"]["wave_sha256"] = ref["sha256"]
        self.save(doc, body)
        gate.enforce(body, BASE, True, self.file)
        wave.write_text("another candidate added in the next request")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            gate.enforce(body, BASE, True, self.file)

    def test_separation_judgment_is_bound_to_peer_goals(self):
        doc, body, _ = self.fixture(desk="goldbach")
        task, = body["tasks"]
        body["tasks"].append(dict(task, id="L-peer", statement="by exact 1 = 1"))
        task_id = task["id"]
        old = doc["tasks"][task_id]["gates"]
        new = gate.skeleton(body, BASE)["tasks"][task_id]["gates"]
        for name in ("independent_review", "dedupe"):
            self.assertNotEqual(old[name]["fingerprint"], new[name]["fingerprint"])
        self.assertEqual(old["lean"]["fingerprint"], new["lean"]["fingerprint"])
        for field, value in (("brief", {"zh": "修改用途", "en": "Different consumer"}),
                             ("source", "https://offline.invalid/revised")):
            changed = deepcopy(body)
            changed["tasks"][1][field] = value
            updated = gate.skeleton(changed, BASE)["tasks"][task_id]["gates"]
            for name in ("independent_review", "dedupe"):
                with self.subTest(field=field, gate=name):
                    self.assertNotEqual(new[name]["fingerprint"], updated[name]["fingerprint"])
        self.assertIn("independent_review: stale", str(
            gate.issues(body, BASE, False, self.file, NOW, all_desks=True)[task_id]))

    def test_double_review_and_general_desk_before_network(self):
        for desk in ("mols-ten", "goldbach"):
            doc, body, gates = self.fixture("target", desk)
            gate.enforce(body, BASE, True, self.file)
            gates["dedupe"]["reviewer"] = " @SYNTHETICREVIEWER "
            self.save(doc, body)
            with self.assertRaisesRegex(ValueError, "distinct"):
                gate.enforce(body, BASE, False, self.file)
            with patch.dict(os.environ, {"GOLDBACH_RELEASE_REVIEW": "", "GOLDBACH_BASE": BASE}), \
                    patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")):
                code, reason = desk_api.call("POST", "/api/v1/tasks", body, dry_run=True, tok="offline")
                self.assertEqual(code, -1)
                self.assertIn("GOLDBACH_RELEASE_REVIEW", reason)
                with self.assertRaises(publisher.PublishError):
                    publisher.Client(BASE).request("tasks", body)

    def test_external_proof_must_be_in_attached_desk_snapshot(self):
        doc, body, gates = self.fixture(desk="goldbach", deps=["L-previous"])
        with self.assertRaisesRegex(ValueError, "dependency"):
            gate.enforce(body, BASE, False, self.file)
        snapshot = self.root/"all.json"
        proof = {"id": "L-previous", "statement_sha256": "f"*64}
        for status in ("open", "proved"):
            write(snapshot, {"L-previous": dict(proof, status=status)})
            ref = self.ref(snapshot)
            gates["dedupe"]["evidence"] = [self.ref(self.note), ref]
            detail = gates["dedupe"]["dedupe"]
            detail["dependency_snapshot_sha256"] = ref["sha256"]
            self.save(doc, body)
            if status == "open":
                with self.assertRaisesRegex(ValueError, "dependency"):
                    gate.enforce(body, BASE, False, self.file)
            else:
                gate.enforce(body, BASE, True, self.file)

    def test_batch_statement_under_another_id_is_not_lean_evidence(self):
        doc, body, checks = self.fixture()
        task = body["tasks"][0]
        self.attach_stub(checks, f"-- @@ wrong\ntheorem Other : ({task['statement']}) := by sorry\n"
                         f"-- @@ {task['id']}\ntheorem Synthetic : (by exact False) := by sorry\n", 2)
        self.save(doc, body)
        self.assertIn("lean:", str(self.checks(body)))

    def test_release_checks_the_complete_goal_in_its_declaration(self):
        for desk in ("goldbach", "mols-ten"):
            doc, body, checks = self.fixture(desk=desk)
            task, = body["tasks"]
            marker = f"-- @@ {task['id']}\n"
            goal = task["statement"]
            declaration = f"theorem Synthetic :\n  ({goal}) := by\n  sorry\n"
            other = declaration.replace(goal, "by exact False")
            def attach(content, checks=checks, doc=doc, body=body):
                self.attach_stub(checks, content, content.count("-- @@ ") or 1)
                self.save(doc, body)

            for source in (declaration, marker + declaration, marker + declaration +
                           "-- @@ another\ntheorem Other : (by exact False) := by sorry\n"):
                attach("import Mathlib\n\n" + source)
                gate.enforce(body, BASE, True, self.file)
            for invalid in (marker + declaration.replace(goal, goal + " ∧ False"),
                            marker + f"/- {goal} -/\n" + other,
                            "/-\n" + marker + declaration + "-/\n" + other,
                            "theorem Extra : True := by sorry\n" + marker + declaration,
                            marker + declaration + other,
                            marker + declaration + marker + other,
                            marker + declaration + "-- @@ missing\n",
                            goal):
                with self.subTest(desk=desk, source=invalid):
                    attach(invalid)
                    with self.assertRaisesRegex(ValueError, "lean:"):
                        gate.enforce(body, BASE, True, self.file)
            attach(marker + declaration.replace("\n", "\r\n"))
            with self.assertRaisesRegex(ValueError, "CRLF"):
                gate.enforce(body, BASE, False, self.file)

    def test_attached_batch_counts_cannot_contradict_lean_success(self):
        doc, body, checks = self.fixture(desk="goldbach")
        stub = self.root / "synthetic.lean"
        self.attach_stub(checks, stub.read_bytes().decode() +
                         "-- @@ another\ntheorem Other : (by exact False) := by sorry\n", 2)
        detail = checks["lean"]["lean"]
        for errors, warnings in ((0, 0), (0, 1), (0, 3), (1, 2), (False, 2)):
            with self.subTest(errors=errors, warnings=warnings):
                detail.update(errors=errors, warnings=warnings)
                self.save(doc, body)
                with self.assertRaisesRegex(ValueError, "lean:"):
                    gate.enforce(body, BASE, False, self.file)
        detail.update(errors=0, warnings=2)
        self.save(doc, body)
        gate.enforce(body, BASE, True, self.file)

    def test_lean_evidence_requires_a_matching_success_log(self):
        for desk in ("goldbach", "mols-ten"):
            doc, body, checks = self.fixture(desk=desk)
            log = self.root / "batch.log"
            valid = log.read_bytes()
            fingerprint = checks["lean"]["lean"]["stub_sha256"].encode()
            for bad in (None, valid.splitlines()[0], valid.replace(fingerprint, b"0"*64),
                        valid.replace(b"sorry_warnings=1", b"sorry_warnings=2"),
                        valid.replace(b"error-lines=0", b"error-lines=1"), valid+valid):
                with self.subTest(desk=desk, log=bad):
                    refs = checks["lean"]["evidence"]
                    if bad is None:
                        refs.pop(1)
                    else:
                        log.write_bytes(bad)
                        refs[1:-1] = [self.ref(log)]
                    self.save(doc, body)
                    with self.assertRaisesRegex(ValueError, "lean:"):
                        gate.enforce(body, BASE, False, self.file)

    def test_positive_A_and_open_B_no_proof(self):
        _, a, _ = self.fixture()
        self.assertEqual(self.checks(a), {})
        _, b, gs = self.fixture("target")
        self.assertNotIn("track_a_proof", gs)
        self.assertEqual(self.checks(b), {})

    def test_unknown_B_routing_blocks_B_not_A(self):
        doc, b, gs = self.fixture("target")
        gs["track_b_routing"]["routing"]["research_opt_in"] = "UNKNOWN"
        self.save(doc, b)
        self.assertIn("track_b_routing", str(self.checks(b)))
        _, a, _ = self.fixture()
        self.assertEqual(self.checks(a), {})

    def test_real_429_partial_scope_fail_stale_and_valid_retry(self):
        for bad in ("429", "partial", "FAIL", "old", "recovered"):
            with self.subTest(bad=bad):
                doc, b, gs = self.fixture()
                cross = next(x for x in gs["dedupe"]["dedupe"]["sources"] if x["source"] == "across_desks")
                if bad == "429":
                    cross["failed_requests"] = [{"request": "page 2", "error": "HTTP 429"}]
                elif bad == "partial":
                    cross.update(actual=4, pagination_complete=False)
                elif bad == "FAIL":
                    gs["dedupe"]["status"] = "FAIL"
                elif bad == "old":
                    cross["checked_at"] = (NOW - timedelta(days=2)).isoformat()
                else:
                    cross["failed_requests"] = [{"request": "page 2", "error": "429",
                        "resolution": "RETRIED_COMPLETE", "recovery_evidence": self.ref(self.note)["sha256"]}]
                self.save(doc, b)
                self.assertEqual(not self.checks(b), bad == "recovered")

    def test_missing_evidence_changed_bytes_and_author_review(self):
        for condition in ("missing", "changed", "author", "unbound_coverage"):
            with self.subTest(condition=condition):
                doc, b, gs = self.fixture()
                if condition == "missing":
                    gs["independent_review"]["evidence"][0]["path"] = "not_present"
                elif condition == "changed":
                    gs["scope"]["evidence"][0]["sha256"] = "0" * 64
                elif condition == "author":
                    gs["independent_review"]["reviewer"] = "@syntheticauthor"
                else:
                    gs["dedupe"]["dedupe"]["sources"][0]["evidence_sha256"] = ["1" * 64]
                self.save(doc, b)
                self.assertTrue(self.checks(b))

    def test_version_change_affected_gates_only(self):
        doc, b, gs = self.fixture()
        b["tasks"][0]["brief"]["zh"] = "改字"
        self.assertIn("not bound", str(self.checks(b)))
        rec = doc["tasks"][b["tasks"][0]["id"]]
        rec["payload_sha256"] = gate.digest(b["tasks"][0])
        self.save(doc, b)
        bad = str(self.checks(b))
        for name in ("texts_score", "authorization", "preview"):
            self.assertIn(name + ": stale", bad)
        for name in ("dedupe", "scope", "lean"):
            self.assertNotIn(name + ": stale", bad)
        b["tasks"][0]["statement"] += " "
        rec["payload_sha256"] = gate.digest(b["tasks"][0])
        rec["statement_sha256"] = gate.raw_hash(b["tasks"][0]["statement"].encode())
        self.save(doc, b)
        self.assertIn("dedupe: stale", str(self.checks(b)))

    def test_metadata_preview_and_readback_must_match_the_reviewed_task(self):
        doc, body, gs = self.fixture(desk="goldbach")
        task, = body["tasks"]
        preview = self.root/"preview.json"
        receipt = gate.load(preview)
        row, = receipt["tasks"]
        row["metadata"] = {k: row.pop(k) for k in ("source", "program", "role", "plain_statement", "brief")}
        row["points"] = 200
        client = publisher.Client(BASE)
        with patch.object(client.opener, "open", side_effect=lambda *a, **k: Response(json.dumps(row).encode())):
            with contextlib.redirect_stdout(io.StringIO()):
                client.read_task(task["id"], task)
            for change in (dict(module="normalized"), dict(statement_sha256="x"*64),
                           dict(points_base=21), dict(metadata=dict(row["metadata"], program="altered")),
                           dict(brief={}), dict(depends_on=["unexpected"])):
                with self.subTest(change=change):
                    before = deepcopy(row)
                    row.update(change)
                    with self.assertRaises(publisher.PublishError):
                        client.read_task(task["id"], task)
                    write(preview, receipt)
                    gs["preview"]["evidence"] = [self.ref(preview)]
                    self.save(doc, body)
                    with self.assertRaisesRegex(ValueError, "preview"):
                        gate.enforce(body, BASE, True, self.file)
                    row.clear()
                    row.update(before)
        write(preview, receipt)
        gs["preview"]["evidence"] = [self.ref(preview)]
        self.save(doc, body)
        gate.enforce(body, BASE, True, self.file)

    def test_commit_needs_exact_accepted_preview(self):
        for fault in ("wrong_request", "job_only", "wrong_statement", "not_preview"):
            doc, b, gs = self.fixture()
            p = self.root / "preview.json"
            if fault == "wrong_request":
                gs["preview"]["request_sha256"] = "0" * 64
            else:
                resp = gate.load(p)
                if fault == "job_only":
                    resp = {"status": "checking", "job_id": "not-accepted"}
                elif fault == "wrong_statement":
                    resp["tasks"][0]["statement_sha256"] = "0" * 64
                else:
                    resp["dry_run"] = False
                write(p, resp)
                gs["preview"]["evidence"] = [self.ref(p)]
            self.save(doc, b)
            self.assertIn("preview:", str(self.checks(b)))
            self.assertEqual(self.checks(b, commit=False), {})

    def test_async_preview_only_when_server_and_exact_final_rows_are_linked(self):
        doc, body, gs = self.fixture()
        p = self.root / "preview.json"
        raw = gate.load(p)
        intake = {"job_id": "test-job", "status": "checking", "count": 1, "dry_run": True}
        job = {"id": "test-job", "state": "completed", "result": {**raw, "verdict": "accepted"}}
        final = self.root / "final.json"
        write(p, intake)
        write(final, job)
        gs["preview"]["evidence"] = [self.ref(p), self.ref(final)]
        self.save(doc, body)
        self.assertEqual(self.checks(body), {})
        # A terminal job with duplicated top-level fields is still not a sync receipt.
        write(final, {**job, **raw})
        gs["preview"]["evidence"] = [self.ref(final)]
        self.save(doc, body)
        self.assertIn("preview:", str(self.checks(body)))
        job["id"] = "different-job"
        write(final, job)
        gs["preview"]["evidence"] = [self.ref(p), self.ref(final)]
        self.save(doc, body)
        self.assertIn("preview:", str(self.checks(body)))

    def test_actual_two_clients_block_before_open_token_and_pass_exact(self):
        _, body, _ = self.fixture()
        client = publisher.Client(BASE)
        with patch.dict(os.environ, {"GOLDBACH_RELEASE_REVIEW": str(self.file)}), \
             patch.object(client.opener, "open", side_effect=lambda *a, **k: Response(b'{"ok":true}')) as opened, \
             patch.object(desk_api.desk_auth, "require_base", return_value=BASE), \
             patch.object(desk_api, "token", return_value="synthetic-only") as token, \
             patch.object(desk_api.urllib.request, "urlopen", side_effect=lambda *a, **k: Response(b'{"ok":true}')) as http:
            bad = deepcopy(body)
            bad["tasks"][0]["statement"] += "oops"
            with self.assertRaises(publisher.PublishError):
                client.request("tasks", bad)
            self.assertEqual(desk_api.call("POST", "/api/v1/tasks", bad)[0], -1)
            opened.assert_not_called()
            token.assert_not_called()
            http.assert_not_called()
            self.assertTrue(client.request("tasks", body)["ok"])
            self.assertEqual(desk_api.call("POST", "/api/v1/tasks", body)[0], 200)
            self.assertEqual(opened.call_args.args[0].get_method(), "POST")
            self.assertEqual(http.call_args.args[0].get_method(), "POST")

    def test_preview_and_commit_are_separate_and_pending_means_stop(self):
        _, body, _ = self.fixture(desk="goldbach")
        preview = gate.load(self.root/"preview.json")
        row = preview["tasks"][0]
        calls = []
        def site(req, **kw):
            calls.append((req.get_method(), req.full_url))
            if req.full_url.endswith("/whoami"):
                data = {"scopes": ["publish"]}
            elif req.get_method() == "POST":
                self.assertEqual(json.loads(req.data), body)
                data = preview if "?dry_run=1" in req.full_url else {"result": {"verdict": "accepted"}}
            else:
                data = row
            return Response(json.dumps(data).encode())

        with patch.dict(os.environ, {"GOLDBACH_BASE": BASE, "GOLDBACH_TOKEN": "gb_synthetic_credential",
                                     "GOLDBACH_RELEASE_REVIEW": str(self.file)}), \
                patch("urllib.request.OpenerDirector.open", side_effect=site), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            cmd = ["publish-json", str(self.payload)]
            self.assertEqual(publisher.main(cmd + ["--dry-run"]), 0)
            self.assertEqual(publisher.main(cmd + ["--publish"]), 0)
            self.assertEqual([url for method, url in calls if method == "POST"],
                             [BASE + "/api/v1/tasks?dry_run=1", BASE + "/api/v1/tasks"])
            self.assertEqual(publisher.main(["read", row["id"], "--expect", str(self.payload)]), 0)
            row["module"] += "Changed"
            with self.assertRaises(publisher.PublishError):
                publisher.Client(BASE).request("tasks?dry_run=1", body)
            self.assertEqual(publisher.main(["read", row["id"], "--expect", str(self.payload)]), 1)
            self.assertEqual(publisher.main(cmd + ["--dry-run"]), 1)
            with patch("urllib.request.urlopen", return_value=Response(json.dumps(preview).encode())):
                status, raw = desk_api.call("POST", "/api/v1/tasks", body, dry_run=True, tok="test")
                self.assertEqual(status, -1)
                self.assertEqual(json.loads(raw), preview)
            pending = {"status": "checking", "job_id": "original", "count": 1}
            with patch("urllib.request.urlopen", return_value=Response(json.dumps(pending).encode())):
                status, raw = desk_api.call("POST", "/api/v1/tasks", body, dry_run=True, tok="test")
                self.assertEqual(json.loads(raw), pending)
                self.assertEqual(status, 200)

    def test_unrelated_cross_desk_is_not_forced_into_mols_review(self):
        legacy = {"tasks": [{"id": "L-goldbach-mols-ten-extra", "desk": "goldbach",
                             "module": "Conjectures.Goldbach.MolsTenExtra"}]}
        self.assertEqual(gate.issues(legacy, BASE, True, self.root / "missing", NOW), {})

    @unittest.skipUnless(REPORTS.exists(), "requires local historical MOLS report fixtures")
    def test_historical_R6_anchor_reordering_changes_frozen_scope(self):
        body = gate.load(REPORTS / "root-s3-footprints-desk-scoped-payload.json")
        task = body["tasks"][0]
        old = task["statement"]
        anchor = "![(0,0), (1,1), (2,2), (2,3), (3,0), (4,4), (5,5), (2,6), (6,0)]"
        reordered = "![(0,0), (1,1), (2,2), (2,3), (2,6), (3,0), (4,4), (5,5), (6,0)]"
        self.assertIn(anchor, old)
        self.assertIn("¬ Foot L 2 old2", old)
        doc = gate.skeleton(body, BASE)
        self.assertEqual(doc["tasks"][R6_ID]["statement_sha256"], R6_STMT)
        # This record remains UNKNOWN; authors listed here only let the version
        # branch run first. It never mints an attestation for the historical release.
        doc["tasks"][R6_ID]["authors"] = ["offline-identity-fixture"]
        task["statement"] = old.replace(anchor, reordered, 1)
        self.save(doc, body)
        self.assertIn("not bound", str(self.checks(body)))

    @unittest.skipUnless(REPORTS.exists(), "requires local historical MOLS report fixtures")
    def test_historical_five_no_retroactive_release_attestation(self):
        for f in ("root-fourhome-desk-scoped-payload.json", "root-s3-footprints-desk-scoped-payload.json",
                  "root-community-s1-payload.json", "root-community-s2-payload.json",
                  "root-community-co-payload.json"):
            b = gate.load(REPORTS / f)
            self.assertTrue(gate.issues(b, BASE, True, self.root / "nonexistent-review.json", NOW))


class Recovery(unittest.TestCase):
    def test_R6_subsumption_and_R2_scope(self):
        d = {"scope": scoped(), "parent_obligation": "S2 closed 3", "strong_baseline": "Normal + iterative support on frozen 200",
             "baseline_version": "R6", "old_tool_reuse": "use original strong propagation",
             "new_mechanism": "row and cross-label cuts", "baseline_relation": "old_implies_new",
             "smallest_test": "frozen comparison", "positive_action": "use only new gain",
             "negative_action": "reuse", "budget": "none", "stop": "subsumed",
             "reviewer": "fixture", "math_delta": 0}
        if REPORTS.exists():
            self.assertIn("0", (REPORTS / "s2-no-c4-pilot" / "ROUND-06.zh.md").read_text(encoding="utf-8-sig"))
        self.assertEqual(flow.dispatch_decision(d), "REUSE_STOP")
        self.assertEqual(flow.dispatch_decision({"mode": "blind_idea", "scope": scoped()}), "BLIND_NOT_FORMAL_DISPATCH")
        d["math_delta"] = 1
        with self.assertRaises(ValueError):
            flow.dispatch_decision(d)
        flow.scope_check(scoped())
        with self.assertRaises(ValueError):
            flow.scope_check(scoped(claim="complete_branch"))
        unknown = scoped(outcome="TIMEOUT")
        unknown["asserts_exclusion"] = True
        with self.assertRaises(ValueError):
            flow.scope_check(unknown)
        relax = scoped(s="relaxation", outcome="FEASIBLE")
        relax["asserts_true_feasible"] = True
        with self.assertRaises(ValueError):
            flow.scope_check(relax)

    @unittest.skipUnless(REPORTS.exists(), "requires local historical MOLS report fixtures")
    def test_R6_actual_identity_simulate_interrupt_and_deduplicated_credit(self):
        historical = (REPORTS / "s2-no-c4-pilot" / "ROUND-06.zh.md").read_text(encoding="utf-8-sig")
        for text in (R6_ID, R6_PROOF, R6_SUB):
            self.assertIn(text, historical)
        entries = {}
        event = {"task_id": R6_ID, "statement_sha256": R6_STMT, "kind": "proof",
                 "canonical_submission_id": R6_SUB, "evidence_sha256": R6_PROOF, "source": "historical snapshot"}
        key = flow.register(entries, event, AT)
        note = REPORTS / "s2-no-c4-pilot" / "ROUND-06.zh.md"
        independent = {"reviewer": "synthetic non-author", "checked_at": AT, "record": str(note),
                       "record_sha256": gate.raw_hash(note.read_bytes()),
                       "contributor": "al-255", "verification_stage": "platform + independent finite replay; no Lean rerun",
                       "evidence_sha256": R6_PROOF, "scope": scoped(s="complete_branch")}
        independent["scope"].update(coverage_complete=True, coverage_evidence="R6 static 72-layout splice")
        flow.transition(entries, key, {**independent, "status": "verifying"}, AT)
        entries = json.loads(json.dumps(entries))
        self.assertEqual(flow.register(entries, {**event, "source": "second channel"}, AT), key)
        self.assertEqual(entries[key]["status"], "verifying")
        replay = gate.load(REPORTS / "s2-no-c4-pilot" / "r6-max-relay-s3-replay.json")
        self.assertEqual(replay["layout_counts"], [24, 48])
        new_atoms = [str((c["axis1"], c["axis2"], a)) for c in replay["cases"]
                     for a in range(c["axis0_options"])]
        self.assertEqual(len(new_atoms), 48)
        self.assertEqual(len(set(new_atoms)), 48)
        payload = {**independent, "status": "reintegrated", "parent_version": replay["mother_sha256"],
                   "obligation": "specified anchors, p0, p1", "substitution": "same axes, split old2/non-old2",
                   "remaining": "other footprints and triple-pair", "already_covered": ["old:" + str(i) for i in range(24)],
                   "covered": ["old:" + str(i) for i in range(24)] + ["non-old2:" + i for i in new_atoms]}
        with self.assertRaises(ValueError):
            flow.transition(entries, key, payload, AT)
        flow.transition(entries, key, {**independent, "status": "verified"}, AT)
        self.assertEqual(flow.transition(entries, key, payload, AT), 48)
        self.assertEqual(flow.transition(entries, key, payload, AT), 0)
        alias = {**event, "task_id": "L-test-other-source", "evidence_sha256": "6" * 64}
        key2 = flow.register(entries, alias, AT)
        flow.transition(entries, key2, {**independent, "status": "verified", "evidence_sha256": alias["evidence_sha256"]}, AT)
        self.assertEqual(flow.transition(entries, key2, {**payload, "evidence_sha256": alias["evidence_sha256"]}, AT), 0)

    def test_single_A_proof_does_not_wait_for_P2_and_pending_survives(self):
        tid = "L-mols-ten-synthetic-A"
        desk = {"slug": "mols-ten", "watched_routes": [{"route_id": "r", "track_a_ids": [tid, "other"]}]}
        prior = {"tasks": {tid: {"status": "open", "statement_sha256": R6_STMT}}}
        live = {"id": tid, "status": "proved", "role": "lemma", "statement_sha256": R6_STMT,
                "canonical_submission_id": R6_SUB, "resolved_sha256": R6_PROOF}
        with patch.object(watch, "http_get_json", return_value=(200, {"total_tasks": 2})), \
             patch.object(watch, "fetch_all_desk_tasks", return_value=(200, [live])), \
             patch.object(watch.time, "sleep"):
            doc, state, events = watch.evaluate_desk(BASE, desk, prior)
            self.assertEqual([e["priority"] for e in events], ["P3"])
            self.assertEqual(doc["pending_reintegration"][0]["status"], "pending")
            with tempfile.TemporaryDirectory() as t:
                state_path = Path(t) / "watch-state.json"
                with watch.state_lock(state_path):
                    watch.atomic_json(state_path, state)
                reopened = gate.load(state_path)
                doc2, state2, events2 = watch.evaluate_desk(BASE, desk, reopened)
            self.assertFalse(events2)
            self.assertEqual(len(doc2["pending_reintegration"]), 1)
            self.assertEqual(len(state2["reintegrations"]), 1)

    def test_compact_baseline_enrichment_is_not_new_community_work(self):
        desk = {"slug": "mols-ten", "watched_routes": []}
        task = {"id": R6_ID, "status": "proved", "role": "target", "statement_sha256": R6_STMT,
                "canonical_submission_id": R6_SUB}
        prior = {"tasks": {R6_ID: task}}
        with patch.object(watch, "http_get_json", return_value=(200, {"total_tasks": 1})),              patch.object(watch, "fetch_all_desk_tasks", return_value=(200, [{**task, "resolved_sha256": R6_PROOF}])),              patch.object(watch.time, "sleep"):
            summary, state, _ = watch.evaluate_desk(BASE, desk, prior)
            self.assertFalse(summary["pending_reintegration"])
            self.assertEqual(state["tasks"][R6_ID]["resolved_sha256"], R6_PROOF)
        with patch.object(watch, "http_get_json", return_value=(200, {"total_tasks": 1})),              patch.object(watch, "fetch_all_desk_tasks", return_value=(200, [{**task, "resolved_sha256": "1"*64}])),              patch.object(watch.time, "sleep"):
            summary, _, _ = watch.evaluate_desk(BASE, desk, state)
            self.assertEqual(len(summary["pending_reintegration"]), 1)

    def test_local_pending_and_reintegrate_entry_never_call_http(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            cfg = root / "watch-config.json"
            req = root / "op.json"
            note = root / "review-note.txt"
            note.write_bytes(b"offline interruption fixture")
            write(cfg, {"desks": [{"slug": "mols-ten"}]})
            evidence = {"task_id": R6_ID, "statement_sha256": R6_STMT, "kind": "proof",
                        "evidence_sha256": R6_PROOF, "canonical_submission_id": R6_SUB}
            def cli(*args):
                with patch.object(sys, "argv", ["watch_desks.py", "--config", str(cfg), *args]),                      patch.object(watch, "http_get_json") as http, contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(watch.main(), 0)
                    http.assert_not_called()
                    return json.loads(out.getvalue())
            write(req, {"desk": "mols-ten", "action": "register", "evidence": evidence})
            key = cli("--reintegrate", str(req))["key"]
            bad = {"reviewer": "independent", "record": note.name, "checked_at": AT,
                   "record_sha256": "0" * 64, "status": "verifying"}
            write(req, {"desk": "mols-ten", "action": "transition", "key": key, "update": bad})
            with self.assertRaises(ValueError):
                cli("--reintegrate", str(req))
            self.assertEqual(cli("--pending")["mols-ten"][key]["status"], "pending")
            bad["record_sha256"] = gate.raw_hash(note.read_bytes())
            write(req, {"desk": "mols-ten", "action": "transition", "key": key, "update": bad})
            cli("--reintegrate", str(req))
            self.assertEqual(cli("--pending")["mols-ten"][key]["status"], "verifying")

    def test_incomplete_watcher_and_missing_fingerprint_promotion(self):
        with patch.object(watch, "http_get_json", return_value=(200, {"total": 2, "offset": 0, "tasks": [{"id": "a"}]})):
            self.assertEqual(watch.fetch_all_desk_tasks(BASE, "mols-ten"), (-2, []))
        e = {"task_id": R6_ID, "statement_sha256": R6_STMT, "kind": "proof", "source": "public"}
        records = {}
        a = flow.register(records, e, AT)
        b = flow.register(records, {**e, "canonical_submission_id": R6_SUB, "evidence_sha256": R6_PROOF}, AT)
        self.assertEqual(a, b)
        self.assertEqual(len(records), 1)

if __name__ == "__main__":
    unittest.main(verbosity=2)
