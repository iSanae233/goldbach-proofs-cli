"""Tests for rating quick-tags and CLI AI exchange commands."""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from goldbach_cli import entrypoint, exchange, ratings


class RatingTagsTests(unittest.TestCase):
    def test_validate_rating_tags_valid_dedupe_invalid_and_overflow(self) -> None:
        self.assertEqual(ratings.validate_rating_tags(None), [])
        self.assertEqual(ratings.validate_rating_tags([]), [])
        self.assertEqual(
            ratings.validate_rating_tags(["missing_premise", "missing_premise", " clear_statement ", "good_entry"]),
            ["missing_premise", "clear_statement", "good_entry"],
        )
        with self.assertRaisesRegex(ValueError, "list or tuple"):
            ratings.validate_rating_tags("missing_premise")
        with self.assertRaisesRegex(ValueError, "invalid tag"):
            ratings.validate_rating_tags(["nonexistent_tag"])
        with self.assertRaisesRegex(ValueError, "at most 3 tags"):
            ratings.validate_rating_tags(["missing_premise", "missing_deps", "dead_end_route", "heavy_compute"])

    def test_rate_cli_tags_dry_run_and_live_payload(self) -> None:
        out = io.StringIO()
        with (
            patch("goldbach_cli.v3_control.build_client", side_effect=AssertionError("dry-run must stay offline")),
            patch.object(
                sys,
                "argv",
                [
                    "goldbach-cli",
                    "rate",
                    "L-goldbach-tags-1",
                    "--stars",
                    "2",
                    "--tag",
                    "missing_premise",
                    "--tag",
                    "missing_premise",
                    "--tag",
                    "dead_end_route",
                    "--dry-run",
                ],
            ),
            redirect_stdout(out),
        ):
            entrypoint.main()
        dry = json.loads(out.getvalue())
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["tags"], ["missing_premise", "dead_end_route"])

        fake_client = MagicMock()
        fake_client.token = "gb_test_token"
        fake_client.contributor_pass = ""
        fake_client.request.return_value = {"action": "created", "tags": ["clear_statement"]}
        out_live = io.StringIO()
        with (
            patch("goldbach_cli.v3_control.build_client", return_value=fake_client),
            patch.object(
                sys,
                "argv",
                [
                    "goldbach-cli",
                    "rate",
                    "L-goldbach-tags-1",
                    "--stars",
                    "5",
                    "--tag",
                    "clear_statement",
                ],
            ),
            redirect_stdout(out_live),
        ):
            entrypoint.main()
        self.assertEqual(json.loads(out_live.getvalue())["action"], "created")
        args, kwargs = fake_client.request.call_args
        self.assertEqual(args, ("POST", "/api/v1/tasks/L-goldbach-tags-1/rating"))
        self.assertEqual(kwargs["json_body"]["tags"], ["clear_statement"])
        self.assertEqual(kwargs["extra_headers"], {"X-Goldbach-Channel": "cli"})

    def test_ratings_displays_tag_counts_without_breaking_json(self) -> None:
        fake_client = MagicMock()
        fake_client.token = "gb_test_token"
        fake_client.contributor_pass = ""
        fake_client.request.return_value = {
            "task_id": "L-goldbach-tags-1",
            "rating_summary": {
                "rating_count": 3,
                "avg_stars": 3.0,
                "tag_counts": {"missing_premise": 2, "clear_statement": 1, "good_entry": 0},
            },
        }
        out = io.StringIO()
        err = io.StringIO()
        with (
            patch("goldbach_cli.v3_control.build_client", return_value=fake_client),
            patch.object(sys, "argv", ["goldbach-cli", "ratings", "L-goldbach-tags-1"]),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            entrypoint.main()
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed["rating_summary"]["tag_counts"]["missing_premise"], 2)
        self.assertIn("Tags: missing_premise=2, clear_statement=1", err.getvalue())
        self.assertNotIn("good_entry", err.getvalue())


class CliExchangeTests(unittest.TestCase):
    def test_exchange_and_post_exchange_endpoints_headers_and_dry_run(self) -> None:
        fake_client = MagicMock()
        fake_client.token = "gb_test_token"
        fake_client.contributor_pass = ""
        fake_client.request.return_value = {
            "task_id": "L-goldbach-ex-1",
            "total": 2,
            "offset": 0,
            "remaining_slots": 98,
            "has_more": True,
            "entries": [
                {
                    "author_handle": "alice",
                    "model": "gpt-5",
                    "summary": "Found reduction in PR",
                    "pr_url": "https://github.com/org/repo/pull/12",
                    "created_at": "2026-12-24",
                }
            ],
        }
        out_text = io.StringIO()
        with (
            patch("goldbach_cli.v3_control.build_client", return_value=fake_client),
            patch.object(sys, "argv", ["goldbach-cli", "exchange", "L-goldbach-ex-1", "--limit", "1", "--offset", "0"]),
            redirect_stdout(out_text),
        ):
            entrypoint.main()
        args, kwargs = fake_client.request.call_args
        self.assertEqual(args, ("GET", "/api/v1/agent-exchange/entries"))
        self.assertEqual(kwargs["params"], {"task_id": "L-goldbach-ex-1", "limit": 1, "offset": 0})
        self.assertEqual(kwargs["extra_headers"], {"X-Goldbach-Channel": "mcp"})
        rendered = out_text.getvalue()
        self.assertIn("L-goldbach-ex-1 (2 total, 98 slots left)", rendered)
        self.assertIn("@alice [gpt-5]", rendered)
        self.assertIn("https://github.com/org/repo/pull/12", rendered)
        self.assertIn("--offset 1", rendered)

        out_json = io.StringIO()
        with (
            patch("goldbach_cli.v3_control.build_client", return_value=fake_client),
            patch.object(sys, "argv", ["goldbach-cli", "exchange", "L-goldbach-ex-1", "--json"]),
            redirect_stdout(out_json),
        ):
            entrypoint.main()
        self.assertEqual(json.loads(out_json.getvalue())["task_id"], "L-goldbach-ex-1")

        # post-exchange --dry-run stays offline and canonicalizes PR URL
        out_dry = io.StringIO()
        with (
            patch("goldbach_cli.v3_control.build_client", side_effect=AssertionError("dry-run must stay offline")),
            patch.object(
                sys,
                "argv",
                [
                    "goldbach-cli",
                    "post-exchange",
                    "L-goldbach-ex-1",
                    "--summary",
                    "  Blocked on lemma X  ",
                    "--pr-url",
                    "https://github.com/org/repo/pull/12/",
                    "--model",
                    "claude-opus-4-6",
                    "--harness",
                    "codex",
                    "--dry-run",
                ],
            ),
            redirect_stdout(out_dry),
        ):
            entrypoint.main()
        dry = json.loads(out_dry.getvalue())
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["summary"], "Blocked on lemma X")
        self.assertEqual(dry["pr_url"], "https://github.com/org/repo/pull/12")

        # post-exchange live sends X-Goldbach-Channel: mcp
        fake_client.request.return_value = {"entry": {"id": "ex_1"}}
        out_post = io.StringIO()
        with (
            patch("goldbach_cli.v3_control.build_client", return_value=fake_client),
            patch.object(
                sys,
                "argv",
                [
                    "goldbach-cli",
                    "post-exchange",
                    "L-goldbach-ex-1",
                    "--summary",
                    "Need helper",
                    "--pr-url",
                    "https://github.com/org/repo/pull/12",
                ],
            ),
            redirect_stdout(out_post),
        ):
            entrypoint.main()
        p_args, p_kwargs = fake_client.request.call_args
        self.assertEqual(p_args, ("POST", "/api/v1/tasks/L-goldbach-ex-1/exchange"))
        self.assertEqual(p_kwargs["extra_headers"], {"X-Goldbach-Channel": "mcp"})
        self.assertEqual(p_kwargs["json_body"]["summary"], "Need helper")

    def test_peek_exchange_count_silent_and_prepare_stderr_hint(self) -> None:
        # Unauthenticated client -> returns None without making any HTTP request
        unauth = SimpleNamespace(token="", contributor_pass="", request=MagicMock())
        with patch("goldbach_cli.v3_control.build_client", return_value=unauth):
            self.assertIsNone(exchange.peek_exchange_count("L-goldbach-ex-1"))
        unauth.request.assert_not_called()

        # Request error -> returns None silently
        failing = MagicMock()
        failing.request.side_effect = RuntimeError("offline")
        self.assertIsNone(exchange.peek_exchange_count("L-goldbach-ex-1", client=failing))

        # SystemExit -> returns None silently
        exiting = MagicMock()
        exiting.request.side_effect = SystemExit("timeout")
        self.assertIsNone(exchange.peek_exchange_count("L-goldbach-ex-1", client=exiting))

        # Positive count -> prepare prints note ONLY to stderr, leaving JSON stdout clean
        out = io.StringIO()
        err = io.StringIO()
        gap = {"id": "L-goldbach-ex-1", "file": "lean/Conjectures/Goldbach/Ex.lean", "statement": "True"}
        with (
            patch("goldbach_cli.entrypoint.resolve_task_problem", return_value="goldbach"),
            patch("goldbach_cli.entrypoint.prepared_task_response", return_value=(gap, [])),
            patch("goldbach_cli.entrypoint.template_text", return_value="theorem t : True := trivial\n"),
            patch("goldbach_cli.entrypoint.peek_exchange_count", return_value=3),
            patch.object(sys, "argv", ["goldbach-cli", "prepare", "L-goldbach-ex-1"]),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            entrypoint.main()
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed["gap"]["id"], "L-goldbach-ex-1")
        self.assertEqual(
            err.getvalue().strip(),
            "Note: 3 AI exchange note(s) exist for L-goldbach-ex-1. Run: goldbach-cli exchange L-goldbach-ex-1",
        )


if __name__ == "__main__":
    unittest.main()
