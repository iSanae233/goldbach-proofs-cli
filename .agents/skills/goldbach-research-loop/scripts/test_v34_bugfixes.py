"""Regression tests for the v3.4 field bugfix batch (offline, standard library only)."""
import contextlib
import gzip
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_texts
import collision_check
import desk_api
import desk_response
import lean_elab
import mols_release_gate as gate
import parent_target
import preflight
import publish_tasks as publisher
import score_tasks
import task_contract
import watch_desks as watch


class Response(io.BytesIO):
    def __init__(self, data, status=200, headers=None):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")
        super().__init__(raw)
        self.status = status
        self.headers = headers if headers is not None else {}


class V34BugfixTests(unittest.TestCase):
    def test_desk_response_guards_none_headers_and_empty_gzip(self):
        r_none = Response(b'{"ok":true}', headers=None)
        r_none.headers = None
        self.assertEqual(desk_response.read_text(r_none), '{"ok":true}')
        r_empty = Response(b"", headers={"Content-Encoding": "gzip"})
        self.assertEqual(desk_response.read_text(r_empty), "")

    def test_desk_api_sends_gzip_on_post_as_well_as_get(self):
        seen = []

        def fake_open(req, **kwargs):
            seen.append((req.method, (req.get_header("Accept-encoding") or "").lower()))
            return Response(gzip.compress(b'{"ok":true}'), headers={"Content-Encoding": "gzip"})

        with patch.dict(os.environ, {"GOLDBACH_BASE": "https://offline.invalid"}), \
                patch("urllib.request.urlopen", side_effect=fake_open):
            code, raw = desk_api.call("POST", "/api/v1/routes", {"id": "r"}, tok="tok")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw), {"ok": True})
        self.assertEqual(seen, [("POST", "gzip")])

    def test_watch_p2_milestone_stable_across_active_wave_bump_and_legacy_migration(self):
        desk = {
            "slug": "caccetta-haggkvist",
            "active_wave": "wave6",
            "watched_routes": [{"route_id": "r1", "track_a_ids": ["L-a1", "L-a2"]}],
        }
        rows = [
            {"id": "L-a1", "role": "lemma", "status": "proved", "statement_sha256": "a" * 64},
            {"id": "L-a2", "role": "lemma", "status": "proved", "statement_sha256": "b" * 64},
        ]
        old_5tuple = json.dumps(["caccetta-haggkvist", "cleared", "r1", "wave5", ["L-a1", "L-a2"]],
                                separators=(",", ":"))
        prior = {
            "last_checked_utc": "2026-12-23T00:00:00Z",
            "tasks": watch.compact_task_map(rows),
            "triggered_milestones": [old_5tuple],
            "reintegrations": {},
        }
        docs = [Response({"total_tasks": 2}), Response({"total": 2, "tasks": rows})]
        with patch.object(watch.OPENER, "open", side_effect=docs), patch("time.sleep"):
            _, next_state, events = watch.evaluate_desk("https://offline.invalid", desk, prior)
        self.assertEqual([e for e in events if e["priority"] == "P2"], [])
        self.assertIn(json.dumps(["caccetta-haggkvist", "cleared", "r1", ["L-a1", "L-a2"]],
                                 separators=(",", ":")), next_state["triggered_milestones"])
        # Now bump active_wave again to wave7 — still must NOT re-fire P2!
        desk["active_wave"] = "wave7"
        docs2 = [Response({"total_tasks": 2}), Response({"total": 2, "tasks": rows})]
        with patch.object(watch.OPENER, "open", side_effect=docs2), patch("time.sleep"):
            _, _, events2 = watch.evaluate_desk("https://offline.invalid", desk, next_state)
        self.assertEqual([e for e in events2 if e["priority"] == "P2"], [])

    def test_watch_pending_excludes_retired_by_default_and_supports_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "watch-config.json"
            state_path = root / "watch-state.json"
            cfg.write_text(json.dumps({"desks": [{"slug": "active-desk"}]}), encoding="utf-8")
            state = {
                "schema_version": 1,
                "desks": {
                    "active-desk": {"reintegrations": {"k1": {"task_id": "L-1", "status": "pending"}}},
                    "retired-desk": {"reintegrations": {"k2": {"task_id": "L-2", "status": "pending"}}},
                },
            }
            state_path.write_text(json.dumps(state), encoding="utf-8")

            def run(*extra):
                out = io.StringIO()
                with patch.object(sys, "argv", ["watch_desks.py", "--config", str(cfg), "--pending", *extra]), \
                        contextlib.redirect_stdout(out):
                    self.assertEqual(watch.main(), 0)
                return json.loads(out.getvalue())

            self.assertEqual(list(run().keys()), ["active-desk"])
            self.assertEqual(sorted(run("--include-retired").keys()), ["active-desk", "retired-desk"])
            self.assertEqual(run("--summary"), {"active-desk": 1})
            self.assertEqual(run("--include-retired", "--desk", "retired-desk", "--summary"), {"retired-desk": 1})

    def test_watch_markdown_and_stdout_report_reintegration_and_legacy_actions_and_lock_safety(self):
        report = {
            "checked_utc": "2026-12-24T00:00:00Z",
            "overall_action": "NONE",
            "reintegration_action": "REVIEW_PENDING_RESULTS",
            "counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
            "triggers": [],
            "desks": [{
                "slug": "five-flow", "active_wave": "w1", "total_tasks": 1, "proved_tasks": 1,
                "open_tasks": 0, "newly_proved": [], "newly_refuted": [], "newly_added": [],
                "watched_routes": [], "pending_reintegration": [
                    {"task_id": "L-1", "kind": "proof", "status": "pending", "key": "k1"}
                ],
            }],
        }
        md = watch.render_markdown(report)
        self.assertIn("Reintegration Action", md)
        self.assertIn("REVIEW_PENDING_RESULTS", md)
        self.assertIn("Overall Action (legacy compat)", md)

        # Verify state-lock conflict does NOT overwrite existing LATEST-WATCH-REPORT.md
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "watch-config.json"
            state_path = root / "watch-state.json"
            md_path = root / "LATEST-WATCH-REPORT.md"
            js_path = root / "latest-watch-result.json"
            cfg.write_text(json.dumps({"desks": [{"slug": "five-flow"}]}), encoding="utf-8")
            state_path.write_text(json.dumps({"schema_version": 1, "desks": {}}), encoding="utf-8")
            md_path.write_text("PREVIOUS_MD", encoding="utf-8")
            js_path.write_text('{"prev": true}', encoding="utf-8")

            def mutate_state(*args, **kwargs):
                state_path.write_text(json.dumps({"schema_version": 1, "desks": {"changed": {}}}), encoding="utf-8")
                return (report["desks"][0], {"tasks": {}, "triggered_milestones": [], "reintegrations": {}}, [])

            with patch.object(sys, "argv", ["watch_desks.py", "--config", str(cfg)]), \
                    patch.object(watch, "evaluate_desk", side_effect=mutate_state), \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, "watch-state changed"):
                    watch.main()
            self.assertEqual(md_path.read_text(encoding="utf-8"), "PREVIOUS_MD")
            self.assertEqual(js_path.read_text(encoding="utf-8"), '{"prev": true}')

    def test_score_tasks_accepts_batch_wrapper_external_g_and_conditional_brief(self):
        ext_snap = {"L-ext-1": {"id": "L-ext-1", "status": "proved", "statement_sha256": "a" * 64},
                    "L-ext-2": {"id": "L-ext-2", "status": "proved", "statement_sha256": "b" * 64}}
        cond = {
            "id": "L-demo-cond", "desk": "demo", "route_id": "r1", "role": "conditional",
            "tier": "hard", "status_kind": "mathlib_provable",
            "module": "Conjectures.Demo.Cond", "file": "lean/Conjectures/Demo/Cond.lean",
            "program": "demo", "source": "https://offline.invalid/p",
            "statement": "by\n  exact True", "depends_on": ["L-ext-1", "L-ext-2"], "imports": [],
            "plain_statement": {"zh": "条件总装", "en": "Conditional assembly"},
            "brief": {"zh": "无损衔接开放猜想目标。", "en": "Feeds the open conjecture target."},
        }
        # External deps award G2 (+2)
        scored = score_tasks.score_batch([cond], dependencies=ext_snap)
        self.assertEqual(scored[0]["scoring_breakdown"]["G"][0], "G2")
        self.assertEqual(scored[0]["scoring_breakdown"]["G"][2]["external_in_degree"], 2)

        # Project to {"desk": ..., "tasks": [...]} and feed BACK into score_tasks.load_records!
        wire = score_tasks.batch_envelope(score_tasks.strip_for_payload(scored, ext_snap))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "batch.json"
            p.write_text(json.dumps(wire, ensure_ascii=False), encoding="utf-8")
            rows = score_tasks.load_records(str(p))
            self.assertEqual(len(rows), 1)
            # Track A conditional with "open conjecture" in brief MUST NOT be misclassified as open_conjecture
            self.assertEqual(score_tasks.infer_status_kind(rows[0], "hard"), "mathlib_provable")

    def test_collision_check_gz_field_attribution_oplus_and_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            corpus_gz = Path(tmp) / "desk.tasks.json.gz"
            draft = Path(tmp) / "draft.json"
            out_file = Path(tmp) / "report.log"
            preamble = "by\n  let P : Type := Fin 3 ⊕ Fin 4\n  let Q : Nat := 42\n"
            corpus_data = [{"id": "L-old", "route_id": "r0",
                            "plain_statement": {"zh": "完全不同的旧命题", "en": "Unrelated old theorem"},
                            "statement": preamble + "  exact True"}]
            with gzip.open(corpus_gz, "wt", encoding="utf-8") as fh:
                json.dump(corpus_data, fh, ensure_ascii=False)
            draft_data = [{"id": "L-new", "route_id": "r1",
                           "plain_statement": {"zh": "全新的图论新定理", "en": "Fresh graph theory result"},
                           "statement": preamble + "  exact 1 = 1"}]
            draft.write_text(json.dumps(draft_data, ensure_ascii=False), encoding="utf-8")
            with patch.object(sys, "argv", ["collision_check.py", "--new", str(draft),
                                            "--corpus", str(corpus_gz), "--out", str(out_file)]):
                rc = collision_check.main()
            self.assertEqual(rc, 1)
            txt = out_file.read_text(encoding="utf-8")
            self.assertIn("[field=stmt", txt)
            self.assertIn("text=0.", txt)
            # Bare ⊕ in Fin 3 ⊕ Fin 4 must NOT trigger "restricted sumset"
            self.assertIn("restricted sumset        0 corpus task(s)", txt)

    def test_desk_api_page_throttle_routing_stderr_and_job_timeout(self):
        pages = [
            (200, json.dumps({"total": 2, "offset": 0, "tasks": [{"id": "L-1", "desk": "d"}]})),
            (200, json.dumps({"total": 2, "offset": 1, "tasks": [{"id": "L-2", "desk": "d"}]})),
        ]
        with patch.object(desk_api, "call", side_effect=pages), patch("time.sleep") as sleep:
            rows, rep = desk_api.fetch_all_tasks("all", limit=1, desk="d", page_delay=0.25)
        self.assertTrue(rep["complete"])
        self.assertEqual(len(rows), 2)
        sleep.assert_called_once_with(0.25)

        # Routing --out emits summary to stderr; 401 prints actionable stderr and skips --out
        with tempfile.TemporaryDirectory() as tmp:
            out_ok = Path(tmp) / "ok.json"
            out_bad = Path(tmp) / "bad.json"
            err = io.StringIO()
            t = {"id": "L-d-t", "desk": "d", "challenge_only": True, "role": "target", "status": "open", "origin": "dynamic"}
            with patch.object(desk_api, "call", return_value=(200, json.dumps({"total": 1, "offset": 0, "tasks": [t]}))), \
                    contextlib.redirect_stderr(err):
                self.assertEqual(desk_api.main(["routing", "--desk", "d", "--out", str(out_ok)]), 0)
            self.assertTrue(out_ok.exists())
            self.assertTrue(json.loads(out_ok.read_text(encoding="utf-8"))["public_challenge_metadata_ok"])
            self.assertIn('"written":', err.getvalue())

            err2 = io.StringIO()
            with patch.object(desk_api, "call", return_value=(401, "{}")), contextlib.redirect_stderr(err2), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(desk_api.main(["routing", "--desk", "d", "--out", str(out_bad)]), 1)
            self.assertFalse(out_bad.exists())
            self.assertIn("INCOMPLETE routing read", err2.getvalue())

        # job --wait respects --timeout
        err3 = io.StringIO()
        with patch.object(desk_api, "call", return_value=(200, '{"id":"job_1","state":"running"}')), \
                patch("time.sleep"), patch("time.monotonic", side_effect=[0.0, 0.5, 5.0]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err3):
            self.assertEqual(desk_api.main(["job", "job_1", "--wait", "--timeout", "1", "--interval", "0.1"]), 1)
        self.assertIn("Timed out waiting for job job_1", err3.getvalue())

    def test_publish_tasks_timeout_300_and_strict_validate(self):
        self.assertEqual(publisher.Client(publisher.PRODUCTION).timeout, 300)
        sample = Path(__file__).resolve().parents[1] / "examples" / "sample-batch.json"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(publisher.main(["validate", str(sample)]), 0)
        # Projected batch with bad points_base fails validate automatically
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad-wire.json"
            bad.write_text(json.dumps({
                "desk": "demo",
                "tasks": [{
                    "id": "L-demo-a", "desk": "demo", "route_id": "r", "module": "M", "file": "lean/M.lean",
                    "statement": "by\n  exact True", "imports": [], "program": "p",
                    "source": "https://offline.invalid/p", "depends_on": [], "role": "lemma",
                    "points_base": 999,
                    "plain_statement": {"zh": "【难度：困难】测试", "en": "[Difficulty: hard] test"},
                    "brief": {"zh": "简介", "en": "Brief"},
                }],
            }), encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(publisher.main(["validate", str(bad)]), 1)
            self.assertIn("score outside", err.getvalue())

    def test_check_texts_math_list_and_lean_or_scoring_leaks_and_out(self):
        clean = {
            "plain_zh": "设简单图满足边染色条件，则对任意给定颜色表均存在合法表边染色。",
            "plain_en": "For every simple graph under the list edge-coloring conjecture, the list chromatic index matches the chromatic index.",
            "brief_zh": "采用组合零点定理与欧拉放电完成主定理形式化，无需外部假设。",
            "brief_en": "Applies the Combinatorial Nullstellensatz and Euler discharging to formalize the list coloring bound.",
        }
        probs, _ = check_texts.inspect_texts(clean)
        self.assertEqual(probs, [])

        for field, bad_text in [
            ("plain_en", "Every entry in the list satisfies the condition."),
            ("plain_en", "The count TverbergCount d q P is at least 4."),
            ("brief_en", "Proved inside TightCoreW4 with zero-sorry verification."),
            ("brief_zh", "本条件题的评分仅针对显式蕴含证明本身。"),
            ("brief_en", "This assembly is scored strictly on explicit implications."),
        ]:
            v = dict(clean)
            v[field] = bad_text
            p, _ = check_texts.inspect_texts(v)
            self.assertTrue(p, f"Expected hard problem for {field}: {bad_text}")

        with tempfile.TemporaryDirectory() as tmp:
            out_log = Path(tmp) / "texts.log"
            sample = Path(__file__).resolve().parents[1] / "examples" / "sample-batch.json"
            with patch.object(sys, "argv", ["check_texts.py", "--tasks", str(sample), "--out", str(out_log)]):
                self.assertEqual(check_texts.main(), 0)
            self.assertIn("hard problems 0", out_log.read_text(encoding="utf-8"))

    def test_track_a_challenge_only_false_projection_and_compare_task(self):
        row = {
            "id": "L-demo-a", "desk": "demo", "route_id": "r", "role": "lemma",
            "tier": "hard", "status_kind": "mathlib_provable", "challenge_only": False,
            "module": "Conjectures.Demo.A", "file": "lean/Conjectures/Demo/A.lean",
            "statement": "by\n  exact True", "imports": [], "program": "p",
            "source": "https://offline.invalid/p", "depends_on": [], "points_base": 10,
            "plain_statement": {"zh": "测试", "en": "Test"},
            "brief": {"zh": "简介", "en": "Brief"},
        }
        projected = task_contract.project(row, "hard")
        self.assertNotIn("challenge_only", projected)
        # Even if a legacy Track A task explicitly carries challenge_only: False, compare_task accepts omitted server field
        sent = dict(projected, challenge_only=False)
        server_row = dict(projected, statement_sha256=sha256(projected["statement"].encode()).hexdigest())
        gate.compare_task(sent, server_row)

    def test_precedence_trap_nested_comments_and_depth0_let_vs_exact(self):
        nested = "by\n  /- outer /- inner -/ (P -> Q <-> R) -/\n  exact True"
        self.assertFalse(task_contract.scan_precedence_trap(nested, strict=True))
        let_stmt = "by\n  let f : Nat → Nat := fun n => n\n  exact True ↔ True"
        self.assertFalse(task_contract.scan_precedence_trap(let_stmt, strict=True))
        real_trap = "by\n  exact True → True ↔ True"
        self.assertTrue(task_contract.scan_precedence_trap(real_trap, strict=True))

    def test_check_stub_log_ignores_fenced_markdown_and_allows_dual_valid_logs(self):
        digest = "a" * 64
        valid = (f"stub.lean rc=0 error-lines=0 warnings=1\n"
                 f"LEAN_STUB_OK sha256={digest} errors=0 sorry_warnings=1\n").encode()
        md_quote = (f"# Review\n\n```text\nLEAN_STUB_OK sha256={'0'*64} errors=0 sorry_warnings=1\n```\n").encode()
        task_contract.check_stub_log([md_quote, valid], digest, 1)
        task_contract.check_stub_log([valid, valid], digest, 1)

    def test_release_gate_skeleton_scaffolds_inner_subschemas(self):
        body = {
            "desk": "demo",
            "tasks": [{
                "id": "L-demo-a", "desk": "demo", "route_id": "r", "role": "lemma",
                "module": "M", "file": "lean/M.lean", "statement": "by\n  exact True",
                "imports": [], "program": "p", "source": "https://offline.invalid/p",
                "depends_on": ["L-ext-proved"], "points_base": 12,
                "plain_statement": {"zh": "【难度：困难】测试", "en": "[Difficulty: hard] test"},
                "brief": {"zh": "简介", "en": "Brief"},
            }],
        }
        skel = gate.skeleton(body, "https://www.goldbach.tech")
        g = skel["tasks"]["L-demo-a"]["gates"]
        self.assertIn("scope", g["scope"])
        self.assertEqual(len(g["dedupe"]["dedupe"]["sources"]), 5)
        self.assertIn("dependency_snapshot_sha256", g["dedupe"]["dedupe"])
        self.assertIn("stub_sha256", g["lean"]["lean"])
        self.assertEqual(g["texts_score"]["text_score"]["points_base"], 12)
        self.assertIn("actions", g["authorization"]["authorization"])

    def test_lean_elab_elan_fallback_file_axioms_and_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            elan_bin = fake_home / ".elan" / "bin"
            elan_bin.mkdir(parents=True)
            fake_lean = elan_bin / ("lean.exe" if os.name == "nt" else "lean")
            fake_lean.write_text("stub", encoding="utf-8")
            with patch.dict(os.environ, {"GOLDBACH_LEAN": ""}), \
                    patch("shutil.which", return_value=None), \
                    patch("pathlib.Path.home", return_value=fake_home):
                self.assertEqual(lean_elab.resolve_lean(), str(fake_lean))
                self.assertEqual(preflight._resolve_lean(), str(fake_lean))

            src = fake_home / "verify.lean"
            src.write_bytes(b"theorem t : True := trivial\n#print axioms t\n")
            out_log = fake_home / "verify.log"
            axiom_line = "'t' depends on axioms: [propext, Classical.choice, Quot.sound]\n"
            with patch.dict(os.environ, {"GOLDBACH_LEAN_REPO": tmp}), \
                    patch.object(sys, "argv", ["lean_elab.py", "--file", str(src), "--out", str(out_log)]), \
                    patch("subprocess.run") as run:
                run.return_value.returncode = 0
                run.return_value.stdout, run.return_value.stderr = axiom_line, ""
                self.assertEqual(lean_elab.main(), 0)
            written = out_log.read_text(encoding="utf-8")
            self.assertIn("depends on axioms", written)
            self.assertIn("rc=0", written)


if __name__ == "__main__":
    unittest.main()
