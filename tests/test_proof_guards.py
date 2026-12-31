"""Regression tests for theorem names, native tactics and frozen modulo statements."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from goldbach_cli import archive_submit, catalogue, entrypoint, lean_guard, leck_preflight, v3_control


MODULE = "Conjectures.Goldbach.Hpi18mEmptyAlternative"
ENTRY = "lean/Conjectures/Goldbach/Hpi18mEmptyAlternative.lean"
STATEMENT = "∀ i p : Nat, i%p = i%p"
SPACED = "∀ i p : Nat, i % p = i % p"
GAP = {"id": "L-goldbach-hpi18m-empty-alternative", "module": MODULE, "file": ENTRY, "statement": STATEMENT}


def v3_errors(raw: bytes, **policy) -> list[str]:
    return v3_control.local_preflight(
        {ENTRY: raw}, entry_file=ENTRY, kind="prove", task_imports=[], policy_doc=policy, verified_modules=set(),
    )


class ProofGuardTests(unittest.TestCase):
    closure_stmt = ("∀ S : Set ℝ,\n"
                    "  _root_.closure S = _root_.closure S")

    def closure_preflight(self, files, statement, kind="prove"):
        return v3_control.local_preflight(
            files, entry_file=ENTRY, kind=kind, task_imports=[], verified_modules=set(),
            policy_doc={"forbidden_patterns": [r"\b(?:Lean|_root_|sorry)\b"]},
            expected_statement=statement,
        )

    def test_frozen_closure_template_preserves_uploaded_bytes(self):
        gap = {**GAP, "statement": self.closure_stmt}
        for kind in ("prove", "refute"):
            with self.subTest(kind=kind):
                text = catalogue.template_text(gap, kind).replace("  sorry", "  intro h")
                text = text.replace("theorem ", "open Set\nlemma aux : True := trivial\n"
                                    "set_option maxHeartbeats 400000 in\ntheorem ")
                raw = text.encode()
                files = {ENTRY: raw}
                self.assertEqual(self.closure_preflight(files, self.closure_stmt, kind), [])
                lean_guard.local_check_proof(raw, gap, Path("."), kind=kind)
                _, digest = archive_submit.validate_bundle(files, ENTRY, self.closure_stmt, kind=kind)
                self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
                self.assertEqual(files[ENTRY], raw)

    def test_closure_exemption_requires_one_exact_entry_signature(self):
        stmt = self.closure_stmt
        text = f"theorem {MODULE} : ({stmt}) := by\n  intro h\n"
        for source, expected in (
            (text, None), (text, "True"), (text + text, stmt),
            (text.replace(MODULE, "Fake"), stmt), ("fake" + text, stmt),
            (text.replace(":= by", ":= byx"), stmt), (text.replace("\n  ", " "), stmt),
            ("/-\n" + text + "-/\ntheorem other : True := trivial", stmt),
            (text + "  exact _root_.closure h", stmt), (text + "-- _root_.closure", stmt),
            (text + "  exact _root_.other h", stmt),
            *((text.replace(".closure", name), stmt.replace(".closure", name))
              for name in (".other", ".closureX", ".closure.foo", ".closure'", ".closure?")),
        ):
            with self.subTest(source=source, expected=expected):
                raw = source.encode()
                self.assertIn("_root_", str(self.closure_preflight({ENTRY: raw}, expected)))
                with self.assertRaisesRegex(SystemExit, "_root_"):
                    archive_submit.validate_bundle({ENTRY: raw}, ENTRY, expected)
                with self.assertRaisesRegex(SystemExit, "_root_"):
                    lean_guard.local_check_proof(raw, {**GAP, "statement": expected}, Path("."), kind="prove")
        self.assertIn("_root_", str(self.closure_preflight({ENTRY: text.encode()}, stmt, "cut")))
        for token in ("sorry", "_root_.other"):
            mixed = stmt.replace("= _root_.closure", f"= {token}")
            raw = text.replace(stmt, mixed).encode()
            self.assertIn(token.split(".")[0], str(self.closure_preflight({ENTRY: raw}, mixed)))
            with self.assertRaisesRegex(SystemExit, token.split(".")[0]):
                archive_submit.validate_bundle({ENTRY: raw}, ENTRY, mixed)
        files = {ENTRY: (f"import {MODULE}.Part\n" + text).encode(),
                 ENTRY[:-5] + "/Part.lean": text.replace(MODULE, MODULE + ".Part").encode()}
        self.assertIn("_root_", str(self.closure_preflight(files, stmt)))
        with self.assertRaisesRegex(SystemExit, "_root_"):
            archive_submit.validate_bundle(files, ENTRY, stmt)
        with self.assertRaisesRegex(SystemExit, "_root_"):
            lean_guard.local_check_proof(text.encode(), {**GAP, "statement": stmt}, Path("."),
                                         kind="prove", require_theorem=False)

    def test_nested_module_entry_is_resolved_alongside_its_helpers(self):
        module = "Conjectures.Erdos.Examples.Demo"
        entry = "lean/Conjectures/Erdos/Examples/Demo.lean"
        helper = entry[:-5] + "/Part.lean"
        files = {helper: b"def part := 1\n",
                 entry: f"import {module}.Part\ntheorem {module} : True := trivial\n".encode()}
        self.assertEqual(archive_submit.detect_entry(files), entry)
        archive_submit.validate_bundle(files, entry, "True")
        with self.assertRaisesRegex(SystemExit, "uniquely infer"):
            archive_submit.detect_entry({**files, ENTRY: b"other\n"})

    def test_frozen_goal_cannot_be_hidden_in_the_proof_or_a_different_theorem(self):
        for declaration in (
            "False := by exact exampleProof\n\ntheorem other : True := trivial",
            "(True ∧ False) := exampleProof",
            "¬ (True) := exampleProof",
            "(False) := by have h : True := trivial; exact exampleProof",
            "True → False := exampleProof",
            "MyTrue := exampleProof",
            "True",
        ):
            raw = f"theorem {MODULE} : {declaration}\n".encode()
            with self.subTest(declaration=declaration):
                with self.assertRaisesRegex(SystemExit, "frozen statement"):
                    archive_submit.validate_bundle({ENTRY: raw}, ENTRY, "True")
                with self.assertRaisesRegex(SystemExit, "frozen statement"):
                    lean_guard.local_check_proof(raw, {**GAP, "statement": "True"}, Path("."), kind="prove")
                errors = v3_control.local_preflight(
                    {ENTRY: raw}, entry_file=ENTRY, kind="prove", task_imports=[],
                    policy_doc={}, verified_modules=set(), expected_statement="True",
                )
                self.assertTrue(any("frozen statement" in e for e in errors), errors)

    def test_full_template_match_handles_negation_parentheses_comments_and_let(self):
        stmt = "let n := 1; n = 1"
        for kind, expected, annotation in (
            ("prove", stmt, f"(({stmt}))"),
            ("prove", "(True)", "((True))"),
            ("prove", "True", "(\n  True /- nested /- note -/ -/\n)"),
            ("refute", "False", "(¬ (False))"),
            ("refute", "False", "Not False"),
            ("refute", "¬ True", "¬ (¬ True)"),
        ):
            raw = f"theorem {MODULE} : {annotation} := proof\n".encode()
            with self.subTest(annotation=annotation):
                archive_submit.validate_bundle({ENTRY: raw}, ENTRY, expected, kind=kind)
        raw = f"theorem {MODULE} : False := proof\n".encode()
        with self.assertRaisesRegex(SystemExit, "prepare --kind refute"):
            archive_submit.validate_bundle({ENTRY: raw}, ENTRY, "False", kind="refute")

    def test_cut_and_custom_binders_are_left_to_elaboration(self):
        source = f"theorem {MODULE} (n : Nat) : n = n := rfl"
        self.assertIsNone(lean_guard.theorem_target_error(source, MODULE, "∀ n : Nat, n = n"))
        self.assertIsNone(lean_guard.theorem_target_error(source, MODULE, "n = n", "cut"))

    def test_missing_v3_token_policy_still_catches_unfinished_templates(self):
        raw = f"theorem {MODULE} : True := by sorry\n".encode()
        self.assertTrue(any("sorry" in e for e in v3_errors(raw)))

    def test_excessive_decimal_option_is_reported_without_converting_a_huge_integer(self):
        source = "set_option maxHeartbeats " + "9" * 5000 + " in"
        errors = lean_guard.check_source_guards(source, len(source))
        self.assertIn("out of allowed range", errors[0])
        self.assertLess(len(errors[0]), 160)

    def test_prepared_proof_keeps_the_frozen_target_and_source_hash(self) -> None:
        gap = GAP.copy()
        template = catalogue.template_text(gap, "prove")
        self.assertIn(f"theorem {MODULE} : ({SPACED})", template)
        self.assertEqual(gap["statement"], STATEMENT)
        raw = template.replace("sorry", "intro i p\n  rfl").encode()
        lean_guard.local_check_proof(raw, gap, Path("."))
        _, digest = archive_submit.validate_bundle({ENTRY: raw}, ENTRY, STATEMENT)
        self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
        self.assertEqual(v3_errors(raw, forbidden_patterns=[r"\bnative_decide\b"]), [])

        for old, new in [(b"i % p", b"i % q"), (b"i % p", b"i + p"), (b"i p :", b"i  p :")]:
            with self.subTest(new=new), self.assertRaisesRegex(SystemExit, "frozen statement"):
                archive_submit.validate_bundle({ENTRY: raw.replace(old, new, 1)}, ENTRY, STATEMENT)

    def test_dry_run_passes_original_statement_and_exact_source_to_leck(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / ENTRY
            file.parent.mkdir(parents=True)
            raw = f"theorem {MODULE} : ({SPACED}) := by intro i p; rfl\n".encode()
            file.write_bytes(raw)
            for command in ("submit", "submit-gap"):
                output = io.StringIO()
                args = ["goldbach_cli.py", command, tmp, "--gap", GAP["id"], "--dry-run", "--leck", "--project", tmp]
                with (
                    self.subTest(command=command),
                    patch.object(archive_submit, "desk", return_value={"kind": "prove", "gap": GAP}),
                    patch.object(leck_preflight, "run_leck_preflight", return_value={"ok": True}) as replay,
                    patch("sys.argv", args),
                    redirect_stdout(output),
                ):
                    entrypoint.main()
                    self.assertTrue(json.loads(output.getvalue())["statement_matched"])
                    self.assertEqual(replay.call_args.kwargs["expected_statement"], STATEMENT)
                    self.assertEqual(replay.call_args.kwargs["expected_source_files"], {ENTRY: raw})
                    self.assertEqual(file.read_bytes(), raw)

    def test_template_only_adds_missing_spaces(self) -> None:
        for source, expected in (
            ("i%p%q", "i % p % q"), ("i% p", "i % p"), ("i %p", "i % p"),
            ("(i + 1)%p", "(i + 1) % p"), ("i%(p + 1)", "i % (p + 1)"),
            ("i %\n    p", "i %\n    p"), ("Nat.mod i p", "Nat.mod i p"),
        ):
            with self.subTest(source=source):
                text = catalogue.template_text({**GAP, "statement": source}, "refute")
                self.assertIn(f"¬ ({expected})", text)
                raw = f"theorem {MODULE} : {expected} = {expected} := rfl\n".encode()
                archive_submit.validate_bundle({ENTRY: raw}, ENTRY, f"{source} = {source}")

    def test_v3_prepare_preserves_task_metadata_in_json_and_file_modes(self) -> None:
        response = {
            "task": GAP, "target_module": MODULE, "target_file": ENTRY,
            "template": f"theorem {MODULE} : ({STATEMENT}) := by\n  sorry\n",
        }
        with tempfile.TemporaryDirectory() as tmp, patch.object(v3_control, "build_client") as build:
            build.return_value.request.return_value = response
            output = io.StringIO()
            with redirect_stdout(output):
                v3_control.main(["prepare", GAP["id"]])
            prepared = json.loads(output.getvalue())
            self.assertIn(SPACED, prepared["template"])
            self.assertEqual(prepared["task"]["statement"], STATEMENT)
            with redirect_stdout(io.StringIO()):
                v3_control.main(["prepare", GAP["id"], "--out", tmp])
            self.assertEqual((Path(tmp) / Path(ENTRY).name).read_text(encoding="utf-8"), prepared["template"])

    def test_alternative_in_names_comments_and_helper_imports(self) -> None:
        helper = ENTRY[:-5] + "/Part.lean"
        raw = f"import {MODULE}.Part\n-- Alternative proof\ntheorem {MODULE} : True := by decide +kernel\n".encode()
        lean_guard.local_check_proof(raw, GAP, Path("."), bundle_modules={MODULE + ".Part"})
        archive_submit.validate_bundle({ENTRY: raw, helper: b"def helper := 1\n"}, ENTRY)
        with self.assertRaisesRegex(SystemExit, r"Part\.lean:2: .*surrounded by spaces"):
            archive_submit.validate_bundle({ENTRY: raw, helper: b"import Mathlib\ndef helper := 1%2\n"}, ENTRY)

    def test_rejects_native_tactics_and_tight_modulo_across_submission_paths(self) -> None:
        for body, diagnostic in (
            ("native_decide", "native_decide"), ("decide +native", "native"),
            ("bv_decide", "bv_decide"), ("trivial -- native_decide", "native_decide"),
            ("let x := i%p", "surrounded by spaces"), ("let x := i% p", "surrounded by spaces"),
            ("let x := i %p", "surrounded by spaces"), ("let x := (i + 1)%p", "surrounded by spaces"),
        ):
            raw = f"theorem {MODULE} : True := by\n  {body}\n".encode()
            with self.subTest(body=body, path="git"), self.assertRaisesRegex(SystemExit, f"line 2: .*{diagnostic}"):
                lean_guard.local_check_proof(raw, GAP, Path("."))
            with self.subTest(body=body, path="archive"), self.assertRaisesRegex(SystemExit, f"{ENTRY}:2: .*{diagnostic}"):
                archive_submit.validate_bundle({ENTRY: raw}, ENTRY)
            with self.subTest(body=body, path="v3"):
                errors = v3_errors(raw)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(diagnostic, errors[0])

    def test_v3_preserves_policy_without_duplicate_errors(self) -> None:
        for tactic in ("native_decide", "custom_tactic"):
            raw = f"theorem {MODULE} : True := by {tactic}\n".encode()
            errors = v3_errors(raw, forbidden_patterns=[r"\b(?:native_decide|custom_tactic)\b"])
            self.assertEqual(len(errors), 1, errors)
            self.assertIn(tactic, errors[0])

    def test_leck_checks_the_source_before_running_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(leck_preflight, "run_leck_preflight") as replay:
            root = Path(tmp)
            file = root / ENTRY
            file.parent.mkdir(parents=True)
            args = ["goldbach_cli.py", "leck", "check", MODULE, "--project", str(root / "lean"), "--no-expect"]
            for body, diagnostic in (("decide +native", "native"), ("let x := i%p", "surrounded by spaces")):
                file.write_text(f"theorem {MODULE} : True := by\n  {body}\n", encoding="utf-8")
                with patch("sys.argv", args), self.assertRaisesRegex(SystemExit, f"Alternative.lean:2: .*{diagnostic}"):
                    entrypoint.main()
            replay.assert_not_called()
            file.write_text(f"-- Lean example\ntheorem {MODULE} : True := by decide +kernel\n", encoding="utf-8")
            replay.return_value = {"ok": True}
            with patch("sys.argv", args), redirect_stdout(io.StringIO()):
                entrypoint.main()
            replay.assert_called_once()
