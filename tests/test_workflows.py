"""Exercise the same commands a contributor sees, without a live account."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from goldbach_cli import archive_submit, catalogue, entrypoint, heartbeat, http_auth, leck_preflight, v3_control


@contextlib.contextmanager
def working_directory(root):
    before = Path.cwd()
    os.chdir(root)
    try:
        yield
    finally:
        os.chdir(before)


def invoke(*args):
    output = io.StringIO()
    with patch.object(sys, "argv", ["goldbach-cli", *args]), contextlib.redirect_stdout(output):
        entrypoint.main()
    return output.getvalue()


GAP = {
    "id": "L-erdos-demo",
    "statement": "True",
    "module": "Conjectures.Erdos.Demo",
    "file": "lean/Conjectures/Erdos/Demo.lean",
    "imports": [],
}


class HeartbeatCommands(unittest.TestCase):
    def test_only_arguments_after_separator_reach_worker(self):
        with (
            patch.object(entrypoint, "authenticated_login", return_value="alice"),
            patch.object(entrypoint, "run_heartbeat_loop", return_value=0) as run,
        ):
            invoke("heartbeat", GAP["id"], "--problem", "erdos", "--interval", "45", "--no-replace",
                   "--", "python", "-m", "worker", "--problem", "worker-option")
            args = run.call_args.kwargs
            self.assertEqual((args["problem"], args["interval"], args["auto_replace"]), ("erdos", 45, False))
            self.assertEqual(args["worker_argv"], ["python", "-m", "worker", "--problem", "worker-option"])
            invoke("heartbeat", GAP["id"], "--problem", "erdos")
            self.assertIsNone(run.call_args.kwargs["worker_argv"])

    def test_auth_failure_never_starts_worker(self):
        with patch.object(heartbeat.subprocess, "Popen") as start, self.assertRaisesRegex(SystemExit, "login"):
            heartbeat.run_heartbeat_loop(GAP["id"], problem="erdos", handle="alice",
                                         auth_pass_fn=unittest.mock.Mock(side_effect=SystemExit("login")),
                                         worker_argv=["worker"])
        start.assert_not_called()

    def test_watch_honors_explicit_lease_and_does_not_duplicate_auth(self):
        with (
            patch.object(entrypoint, "authenticated_login", return_value="alice"),
            patch.object(entrypoint, "ensure_contributor_pass", return_value="test") as auth,
            patch.object(entrypoint, "run_heartbeat_loop", return_value=0) as run,
        ):
            invoke("report", GAP["id"], "--watch", "--replace", "87", "--problem", "erdos")
            self.assertEqual(run.call_args.kwargs["replace_lease_id"], 87)
            run.call_args.kwargs["auth_pass_fn"]()
            auth.assert_called_once()

    def test_invalid_options_do_not_reach_a_worker_or_mutate_state(self):
        with (
            patch.object(entrypoint, "authenticated_login") as login,
            patch.object(entrypoint, "submit_gap_archive") as submit,
            patch.object(entrypoint, "run_heartbeat_loop") as run,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            for args in [
                ("heartbeat", GAP["id"], "--no-replac"),
                ("heartbeat", GAP["id"], "--"),
                ("report", GAP["id"], "--replace", "1", "--no-replace"),
                ("report", GAP["id"], "--replace", "-1"),
                ("submit", "proof.zip", "--dry-run", "--cancel"),
                ("submit-gap", "proof.zip", "--status", "--cancel"),
                ("submit", "proof.zip", "--status", "--replace"),
                ("submit", "proof.zip", "--status", "--v3-token", "test"),
                ("submit", "proof.zip", "--gap", "../demo"),
                ("submit-gap", "proof.zip", "--problem", "../demo"),
                ("submit", "proof.zip", "--problem", "erdos", "--desk", "goldbach"),
                ("submit-gap",),
                ("submit", "proof.zip", "--v3-token", "test", "--handle", "alice"),
                ("submit", "proof.zip", "--v3-token", "test", "--replace"),
                ("submit", "--handle", "alice"),
                ("submit", "proof.zip", "--project", "."),
                ("submit", "proof.zip", "--leck", "--leck-jobs", "0"),
                ("submit-gap", "proof.zip", "--model", "codex"),
                ("submit", "proof.zip", "--model", "codex"),
                ("cancel", "--problem", "erdos"),
                ("status", "--kind", "refute"),
            ]:
                with self.subTest(args=args), self.assertRaises(SystemExit) as err:
                    invoke(*args)
                self.assertEqual(err.exception.code, 2)
            login.assert_not_called()
            run.assert_not_called()
            submit.assert_not_called()


class TaskCommands(unittest.TestCase):
    def test_next_offset_resumes_after_filtered_rows_without_losing_prefetch(self):
        def page(method, path, *, params):
            start = params["offset"]
            return {"total": len(rows), "tasks": rows[start:start + params["limit"]]}

        with patch.object(v3_control, "build_client") as client:
            client.return_value.request.side_effect = page
            for ids, flags, pages in (
                ("ABCDEFG", [], [("AC", 3), ("DE", 5), ("FG", None)]),
                ("ABCDEFG", ["--exclude-challenges"], [("AC", 4), ("EF", 6), ("G", None)]),
                ("ABCDDE", [], [("AC", 3), ("DE", None)]),
                ("ABCX", [], [("AC", None)]),
            ):
                with self.subTest(ids=ids, flags=flags):
                    rows = [{"id": key, "challenge_only": key == "D", "claims_closed": key in "BX"}
                            for key in ids]
                    offset = 0
                    for expected, next_offset in pages:
                        result = json.loads(invoke("tasks", "--desk", "erdos", "--limit", "2",
                                                   "--offset", str(offset), *flags))
                        self.assertEqual([row["id"] for row in result["tasks"]], list(expected))
                        offset = result["next_offset"]
                        self.assertEqual(offset, next_offset)
                        self.assertEqual(result["has_more"], next_offset is not None)
                        self.assertEqual(result["total"], len(rows))

    def test_next_offset_without_total_only_continues_after_a_full_batch(self):
        with patch.object(v3_control, "build_client") as client:
            for ids, expected in (("AB", 5), ("A", None), ("", None)):
                with self.subTest(ids=ids):
                    client.return_value.request.return_value = {"tasks": [{"id": key} for key in ids]}
                    result = catalogue.list_tasks("erdos", 2, offset=3)
                    self.assertEqual(result["next_offset"], expected)
                    self.assertEqual(result["has_more"], expected is not None)
                    self.assertEqual(result["total"], 3 + len(ids))

    def test_mixed_default_and_legacy_flag(self):
        with patch.object(v3_control, "build_client") as client:
            req = client.return_value.request
            rows = [dict(GAP, challenge_only=True, points=500),
                    dict(GAP, id="L-erdos-second", challenge_only=False, points=10)]
            req.return_value = {"total": 2, "tasks": rows}
            for flags in ([], ["--include-challenges"]):
                result = json.loads(invoke("tasks", "--problem", "erdos", *flags))
                self.assertEqual(result["tasks"], rows)
                self.assertNotIn("exclude_challenges", req.call_args.kwargs["params"])
            self.assertEqual(catalogue.list_tasks("erdos", 2)["tasks"], rows)
            self.assertEqual(json.loads(invoke("tasks", "--problem", "erdos", "--exclude-challenges"))["tasks"], rows[1:])

    def test_compact_skips_challenge_deduplicates_live_pages_and_advances_raw_offset(self):
        def row(i, **kwargs):
            return {"id": f"L-erdos-{i}", "desk": "erdos", "challenge_only": False, "points": i,
                    "statement": "s" * 500, **kwargs}

        pages = [
            [row(1), row(2, challenge_only=True), row(3)],
            [row(1, points=9)],
            [row(4)],
        ]
        with patch.object(v3_control, "build_client") as client:
            req = client.return_value.request
            req.side_effect = [{"total": 5, "tasks": page} for page in pages]
            res = json.loads(invoke("tasks", "--exclude-challenges", "--problem", "erdos", "--compact", "--limit", "3"))
            self.assertEqual([r["id"] for r in res["tasks"]], ["L-erdos-1", "L-erdos-3", "L-erdos-4"])
            self.assertEqual(res["tasks"][0]["points"], 9)
            self.assertNotIn("statement", res["tasks"][0])
            self.assertEqual([c.kwargs["params"]["offset"] for c in req.call_args_list], [0, 3, 4])
            self.assertTrue(
                all(
                    c.kwargs["params"].get("summary") == "1"
                    and c.kwargs["params"].get("exclude_challenges") == "1"
                    for c in req.call_args_list
                )
            )
            self.assertFalse(res["has_more"])

    def test_compact_falls_back_to_full_pages_on_legacy_server_without_challenge_only(self):
        legacy_summary = {"id": "L-erdos-legacy-1", "desk": "erdos", "status": "open", "points": 5}
        full_rows = [
            {**GAP, "id": "L-erdos-legacy-1", "challenge_only": True},
            {**GAP, "id": "L-erdos-legacy-2", "challenge_only": False},
        ]
        with patch.object(v3_control, "build_client") as client:
            req = client.return_value.request
            req.side_effect = [
                {"total": 2, "tasks": [legacy_summary]},
                {"total": 2, "tasks": full_rows},
            ]
            res = json.loads(invoke("tasks", "--exclude-challenges", "--problem", "erdos", "--compact", "--limit", "2"))
            self.assertEqual([r["id"] for r in res["tasks"]], ["L-erdos-legacy-2"])
            self.assertEqual(req.call_count, 2)
            self.assertEqual(req.call_args_list[0].kwargs["params"]["summary"], "1")
            self.assertNotIn("summary", req.call_args_list[1].kwargs["params"])

    def test_tasks_supports_offset_and_sort_on_top_level_and_v3(self):
        with patch.object(v3_control, "build_client") as client:
            req = client.return_value.request
            req.return_value = {"total": 21, "tasks": [{**GAP, "desk": "erdos", "challenge_only": False}]}
            res = json.loads(invoke("tasks", "--exclude-challenges", "--problem", "erdos", "--limit", "5", "--offset", "20", "--sort", "newest"))
            self.assertEqual(res["offset"], 20)
            self.assertEqual(res["sort"], "newest")
            params = req.call_args.kwargs["params"]
            self.assertEqual(params["offset"], 20)
            self.assertEqual(params["sort"], "newest")
            self.assertEqual(params["exclude_challenges"], "1")

            req.reset_mock()
            invoke("v3", "tasks", "--desk", "erdos", "--exclude-challenges", "--sort", "points_asc", "--json")
            v3_params = req.call_args.kwargs["params"]
            self.assertEqual(v3_params["exclude_challenges"], "1")
            self.assertEqual(v3_params["sort"], "points_asc")

    def test_filtered_shortlist_does_not_page_one_challenge_at_a_time(self):
        with patch.object(v3_control, "build_client") as client:
            req = client.return_value.request
            req.side_effect = [
                {"total": 51, "tasks": [{**GAP, "challenge_only": True}]},
                {"total": 51, "tasks": [{**GAP, "id": f"L-erdos-{i}", "challenge_only": i < 48}
                                        for i in range(50)]},
            ]
            output = json.loads(invoke("tasks", "--exclude-challenges", "--desk", "erdos", "--limit", "1"))
            self.assertEqual([t["id"] for t in output["tasks"]], ["L-erdos-48"])
            self.assertTrue(output["has_more"])
            self.assertEqual([c.kwargs["params"]["limit"] for c in req.call_args_list], [1, 50])

    def test_full_statement_uses_small_pages_and_allows_explicit_challenges(self):
        with patch.object(v3_control, "build_client") as client:
            req = client.return_value.request
            req.return_value = {"total": 1, "tasks": [{**GAP, "challenge_only": True}]}
            res = catalogue.list_tasks("erdos", 80, full_statement=True, include_challenges=True)
            self.assertEqual(res["tasks"][0]["statement"], "True")
            self.assertEqual(req.call_args.kwargs["params"]["limit"], 50)
            self.assertNotIn("summary", req.call_args.kwargs["params"])
            res = catalogue.list_tasks("erdos", 1, include_challenges=False)
            self.assertEqual(res["tasks"], [])
            self.assertEqual(res["available"], 0)
            self.assertEqual(res["total"], 1)

    def test_non_open_rows_are_excluded_and_desk_mismatches_are_visible(self):
        with patch.object(v3_control, "build_client") as client:
            req = client.return_value.request
            req.return_value = {"total": 1, "tasks": [{**GAP, "status": "proved"}]}
            self.assertEqual(catalogue.list_tasks("erdos", 1)["available"], 0)
            req.return_value = {"total": 1, "tasks": [{**GAP, "desk": "elsewhere"}]}
            with self.assertRaisesRegex(ValueError, "desk"):
                catalogue.list_tasks("erdos", 1)
            with self.assertRaisesRegex(SystemExit, "task list"):
                invoke("v3", "tasks", "--desk", "erdos", "--json")
            req.return_value = {"total": 1, "tasks": [{**GAP, "desk": "erdos", "challenge_only": True}]}
            self.assertIn("[challenge_only]", invoke("v3", "tasks", "--desk", "erdos", "--ready-only"))
            self.assertEqual(req.call_args.kwargs["params"]["ready_only"], "1")
            req.reset_mock()
            for raw in ("0", "201"):
                with self.assertRaisesRegex(SystemExit, "limit"):
                    invoke("v3", "tasks", "--limit", raw)
            req.assert_not_called()

    def test_shrinking_queue_does_not_request_nonexistent_pages(self):
        with patch.object(v3_control, "build_client") as client:
            req = client.return_value.request
            req.side_effect = [{"total": 3, "tasks": [GAP]}, {"total": 1, "tasks": []}]
            self.assertEqual(catalogue.list_tasks("erdos", 3)["tasks"], [GAP])
            self.assertEqual(req.call_count, 2)

    def test_malformed_rows_are_actionable(self):
        for row in (None, {}, {"id": []}, "oops"):
            with self.subTest(row=row), patch.object(v3_control, "build_client") as client:
                client.return_value.request.return_value = {"tasks": [row]}
                with self.assertRaisesRegex(ValueError, "task"):
                    catalogue.list_tasks("erdos", 2)

    def test_unauthorized_recovery_uses_current_launcher(self):
        with patch.object(v3_control, "build_client") as client:
            client.return_value.request.side_effect = v3_control.ApiError(401, "expired", "Denied")
            with contextlib.redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit) as err:
                invoke("tasks")
            self.assertEqual(err.exception.code, 1)
            self.assertIn("goldbach-cli auth", errors.getvalue())


class PrepareCommands(unittest.TestCase):
    def test_unknown_desk_uses_one_task_detail_read_then_the_correct_desk(self):
        ident = "L-example-123-some-long-name"
        with tempfile.TemporaryDirectory() as tmp, working_directory(tmp), (
            patch.object(v3_control, "build_client")
        ) as build, patch.object(catalogue, "desk", return_value={"gap": {**GAP, "id": ident}, "kind": "prove"}) as rpc, (
            patch.object(entrypoint, "peek_exchange_count", return_value=None)
        ):
            client = build.return_value
            client.request.return_value = {"id": ident, "desk": "example-123"}
            invoke("prepare", ident)
            client.request.assert_called_once_with("GET", "/api/v1/tasks/" + ident)
            self.assertEqual(rpc.call_args.kwargs["problem"], "example-123")
            invoke("prepare", ident, "--desk", "example-123")
            client.request.assert_called_once()
            client.request.return_value = {"id": ident, "desk": "../wrong"}
            with self.assertRaisesRegex(SystemExit, "--problem DESK"):
                invoke("prepare", ident)
            self.assertEqual(rpc.call_count, 2)

    def test_prepare_from_empty_directory_without_git_or_gh(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            working_directory(tmp),
            patch.dict(os.environ, {"PATH": ""}),
            patch.object(catalogue, "desk", return_value={"gap": GAP, "kind": "prove"}) as desk,
        ):
            result = json.loads(invoke("prepare", GAP["id"], "--problem", "erdos"))
            self.assertEqual(result["gap"], GAP)
            self.assertIn(GAP["id"], result["discussion"]["search_url"])
            self.assertIn(GAP["id"], result["discussion"]["new_url"])
            self.assertIn("theorem Conjectures.Erdos.Demo", result["template"])
            self.assertFalse(list(Path(tmp).iterdir()))
            desk.assert_called_once_with("prepare-task", {"gap": GAP["id"], "kind": "prove"}, problem="erdos")

    def test_prepare_out_writes_only_the_lean_string_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp, working_directory(tmp), (
            patch.object(catalogue, "desk", return_value={"gap": GAP, "kind": "prove"})
        ):
            dest = Path("新工作区") / "file.lean"
            args = ["prepare", GAP["id"], "--problem", "erdos", "--out"]
            output = json.loads(invoke(*args, str(dest)))
            self.assertEqual(Path(output["written_to"]), dest)
            self.assertEqual(dest.read_bytes(), output["template"].encode("utf-8"))
            self.assertNotIn(b"\r", dest.read_bytes())
            dest.write_bytes(b"my work")
            with self.assertRaisesRegex(SystemExit, "already exists"):
                invoke(*args, str(dest))
            self.assertEqual(dest.read_bytes(), b"my work")
            output = json.loads(invoke(*args, str(dest.parent)))
            self.assertEqual(Path(output["written_to"]), dest.parent / "Demo.lean")

    def test_bad_or_mismatched_targets_are_rejected_without_a_checkout(self):
        with tempfile.TemporaryDirectory() as tmp, working_directory(tmp):
            for delta in ({"id": "L-other"}, {"module": None}, {"file": "../Wrong.lean"},
                          {"imports": ["NotAnImport\nimport Bad"]}, {"statement": ""}):
                with self.subTest(delta=delta), patch.object(
                    catalogue, "desk", return_value={"gap": {**GAP, **delta}, "kind": "prove"}
                ), self.assertRaises(SystemExit):
                    invoke("prepare", GAP["id"], "--problem", "erdos")

    def test_mismatched_frozen_statement_in_checkout_is_still_rejected(self):
        with tempfile.TemporaryDirectory() as tmp, working_directory(tmp):
            subprocess.run(["git", "init", "-q"], check=True)
            path = Path("research/problems.json")
            path.parent.mkdir()
            path.write_text(json.dumps({"erdos": {"gaps": [GAP]}}), encoding="utf-8")
            subprocess.run(["git", "add", "."], check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", "fixture"], check=True)
            with patch.object(catalogue, "desk",
                              return_value={"gap": {**GAP, "statement": "False"}, "kind": "prove"}):
                with self.assertRaisesRegex(SystemExit, "local catalogue"):
                    invoke("prepare", GAP["id"], "--problem", "erdos")

    def test_direct_dry_run_needs_no_gh_and_creates_no_receipt(self):
        with tempfile.TemporaryDirectory() as tmp, working_directory(tmp):
            def git(*args):
                subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                "-c", "core.autocrlf=false", *args], check=True)

            git("init", "-q")
            path = Path("research/problems.json")
            path.parent.mkdir()
            path.write_text(json.dumps({"erdos": {"gaps": [GAP]}}), encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "base")
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            git("switch", "-qc", "work")
            proof = Path(GAP["file"])
            proof.parent.mkdir(parents=True)
            proof.write_bytes(b"import Mathlib\ntheorem Conjectures.Erdos.Demo : True := trivial\n")
            git("add", ".")
            git("commit", "-qm", "proof")
            with (
                patch.object(catalogue, "desk", return_value={"gap": GAP, "kind": "prove"}),
                patch.object(catalogue, "authenticated_login", side_effect=AssertionError("unexpected gh")),
            ):
                result = json.loads(invoke("submit", "--gap", GAP["id"], "--dry-run"))
            self.assertEqual(result["preflight"], "PASS")
            self.assertFalse(list(Path(".git").glob("goldbach-direct-*")))


class PathSubmissionCommands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proof = Path(tmp.name) / "my proof.lean"
        self.proof.write_bytes(b"import Mathlib\ntheorem Conjectures.Erdos.Demo : True := trivial\n")
        self.args = ["submit", str(self.proof), "--gap", GAP["id"], "--problem", "erdos"]

    def test_legacy_path_alias_cannot_turn_digits_into_a_pr_number(self):
        with patch.object(entrypoint, "submit_gap_archive", return_value=0) as submit:
            invoke("submit-gap", "1234", "--model", "DEMO", "--harness", "codex", "--harness-version", "V2")
            args = submit.call_args.args[0]
            self.assertEqual(args.archive, Path("1234"))
            self.assertEqual((args.model, args.harness, args.harness_version), ("demo", "codex", "v2"))

    def test_existing_receipt_rejects_another_user_before_auth_or_upload(self):
        path = archive_submit._state_file_for(self.proof, GAP["id"])
        path.write_text(json.dumps({"token": "original", "handle": "alice"}), encoding="utf-8")
        with patch.object(archive_submit, "desk", return_value={"gap": GAP, "kind": "prove"}) as api, (
            patch.object(archive_submit, "ensure_contributor_pass", side_effect=AssertionError)
        ):
            for extra in ([], ["--cancel"], ["--replace"]):
                with self.subTest(extra=extra), self.assertRaisesRegex(SystemExit, "another account"):
                    invoke(*self.args, "--handle", "Bob", *extra)
            self.assertEqual([c.args[0] for c in api.call_args_list], ["prepare-task", "prepare-task"])
        self.assertEqual(json.loads(path.read_bytes())["token"], "original")

    def test_closed_or_unavailable_target_never_passes_or_uploads(self):
        for error in [http_auth.DeskRefusal("prepare-task", 409, "task_closed"), SystemExit("network")]:
            for kind in ("prove", "refute"):
                with (
                    self.subTest(kind=kind, error=error),
                    patch.object(archive_submit, "desk", side_effect=error) as req,
                    patch.object(archive_submit, "ensure_contributor_pass") as auth,
                    self.assertRaises(SystemExit) as failure,
                ):
                    invoke(*self.args, "--dry-run", "--kind", kind)
                self.assertIs(failure.exception, error)
                req.assert_called_once_with("prepare-task", {"gap": GAP["id"], "kind": kind}, problem="erdos")
                auth.assert_not_called()

    def test_only_one_frozen_target_for_path_and_no_receipt_for_preview(self):
        with patch.object(archive_submit, "desk", return_value={"gap": GAP, "kind": "prove"}) as req:
            out = json.loads(invoke(*self.args, "--dry-run"))
        self.assertTrue(out["statement_matched"])
        self.assertEqual(out["entry_file"], GAP["file"])
        self.assertEqual(req.call_count, 1)
        self.assertFalse(list(self.proof.parent.glob(".submit-state-*")))

    def test_wrong_frozen_statement_id_or_module_does_not_pass(self):
        for delta in ({"statement": "False"}, {"id": "L-erdos-other"}, {"module": "Conjectures.Erdos.Other"},
                      {"statement": ""}, {"claims_closed": True}):
            with (
                self.subTest(delta=delta),
                patch.object(archive_submit, "desk", return_value={"gap": {**GAP, **delta}}),
                self.assertRaises(SystemExit),
            ):
                invoke(*self.args, "--dry-run")

    def test_v3_refutation_uses_its_own_target_and_policy(self):
        module = "Conjectures.Cuts.Refute" + "a" * 24
        entry = "lean/" + module.replace(".", "/") + ".lean"
        self.proof.write_bytes(f"theorem {module} : ¬ (False) := by simp\n".encode())
        response = {"task": {**GAP, "desk": "erdos", "statement": "False"}, "target_file": entry, "target_module": module,
                    "statement": "False", "kind": "refute"}
        with (
            patch.object(archive_submit, "_http_json", side_effect=[(200, response), (200, {})]) as http,
            patch.object(archive_submit, "desk", side_effect=AssertionError("wrong API")),
        ):
            out = json.loads(invoke(*self.args, "--dry-run", "--v3-token", "test", "--kind", "refute"))
        self.assertEqual(out["module"], module)
        self.assertEqual(http.call_args_list[0].args, ("POST", f"{archive_submit.SITE}/api/v1/prepare"))
        self.assertEqual(http.call_args_list[0].kwargs["body"], {"task_id": GAP["id"], "kind": "refute"})

    def test_receipt_can_be_used_after_proof_removed_and_checks_desk(self):
        with (
            patch.object(archive_submit, "desk", side_effect=[
                {"gap": GAP, "kind": "prove"}, {"submission_id": "demo", "already_received": True},
            ]),
            patch.object(archive_submit, "_resolve_handle", return_value="alice"),
            patch.object(archive_submit, "ensure_contributor_pass", return_value="pass"),
        ):
            receipt = json.loads(invoke(*self.args))
        command = receipt["status_cmd"]
        self.assertIn("--problem erdos", command)
        self.assertIn("--kind prove", command)
        self.assertIn("'"+str(self.proof)+"'", command)
        self.proof.unlink()
        with patch.object(archive_submit, "desk", return_value={"state": "received"}) as req:
            with patch.object(v3_control, "build_client", side_effect=AssertionError("no catalogue lookup")):
                self.assertEqual(json.loads(invoke(*self.args[:-2], "--status"))["state"], "received")
            self.assertEqual(req.call_args.kwargs["problem"], "erdos")
            with self.assertRaisesRegex(SystemExit, "problem"):
                invoke(*self.args[:-1], "goldbach", "--cancel")
            req.assert_called_once()

    def test_leck_checks_gap_by_id_for_both_kinds(self):
        for kind in ("prove", "refute"):
            with self.subTest(kind=kind), patch.object(
                leck_preflight, "desk", return_value={"kind": kind, "gap": GAP}
            ) as api:
                self.assertEqual(leck_preflight._fetch_live_statement(GAP["id"], kind=kind, problem="erdos"), "True")
                api.assert_called_once_with("prepare-task", {"gap": GAP["id"], "kind": kind}, problem="erdos")
                api.return_value = {"kind": kind, "gap": {"id": GAP["id"]}}
                with self.assertRaisesRegex(SystemExit, "frozen"):
                    leck_preflight._fetch_live_statement(GAP["id"], kind=kind, problem="erdos")
