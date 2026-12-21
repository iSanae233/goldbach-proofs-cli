"""Legacy servers may ignore exclude_challenges and omit the summary flag."""
import contextlib
import io
import json
import unittest
from unittest.mock import Mock, patch

from goldbach_cli import mcp_server, v3_control


class ChallengeFilterTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            {"id": str(i), "desk": "erdos", "statement": "full", "challenge_only": i % 2 == 0}
            for i in range(55)
        ]
        self.client = Mock()
        self.client.request.side_effect = self.page

    def page(self, method, path, *, params):
        self.assertEqual((method, path), ("GET", "/api/v1/tasks"))
        start = params["offset"]
        rows = self.rows[start:start + params["limit"]]
        if params.get("summary"):
            rows = [{"id": row["id"], "desk": row["desk"]} for row in rows]
        return {"tasks": rows, "total": len(self.rows)}

    def cli(self, *args):
        output = io.StringIO()
        with patch.object(v3_control, "build_client", return_value=self.client), contextlib.redirect_stdout(output):
            v3_control.main(["tasks", "--desk", "erdos", "--json", *args])
        return json.loads(output.getvalue())

    def mcp(self, **kwargs):
        error, page = mcp_server.GoldbachMcpServer(self.client).call_tool(
            "goldbach_list_tasks", {"desk": "erdos", "exclude_challenges": True, **kwargs})
        self.assertFalse(error, page)
        return page

    def test_cli_legacy_summary_counts_and_slices_ordinary_rows(self):
        result = self.cli("--exclude-challenges", "--summary", "--offset", "25", "--limit", "4",
                          "--sort", "newest", "--ready", "-q", "test")
        self.assertEqual([row["id"] for row in result["tasks"]], ["51", "53"])
        self.assertEqual(result["total"], 27)
        self.assertNotIn("statement", result["tasks"][0])
        for call in self.client.request.call_args_list:
            params = call.kwargs["params"]
            self.assertEqual((params["sort"], params["ready_only"], params["q"]), ("newest", "1", "test"))

    def test_mcp_legacy_summary_respects_page_cap_and_pagination(self):
        first = self.mcp(summary=True, limit=25, visibility="all")
        self.assertEqual((first["total"], first["next_offset"]), (27, 25))
        self.assertEqual([r["id"] for r in first["tasks"]], [str(i) for i in range(1, 50, 2)])
        requests = [c.kwargs["params"] for c in self.client.request.call_args_list]
        self.assertEqual([p["offset"] for p in requests if "summary" not in p], [0, 50])
        self.assertTrue(all(p["visibility"] == "all" for p in requests))
        last = self.mcp(summary=True, offset=25, limit=25, visibility="all")
        self.assertEqual([r["id"] for r in last["tasks"]], ["51", "53"])
        self.assertIsNone(last["next_offset"])

    def test_legacy_full_response_keeps_statements(self):
        result = self.cli("--exclude-challenges", "--limit", "2")
        self.assertEqual([r["id"] for r in result["tasks"]], ["1", "3"])
        self.assertEqual(result["tasks"][0]["statement"], "full")

    def test_modern_and_opt_in_paths_do_not_scan(self):
        self.client.request.side_effect = None
        self.client.request.return_value = {"total": 1, "tasks": [self.rows[1]]}
        self.assertEqual(self.mcp(summary=True)["total"], 1)
        self.client.request.assert_called_once()
        self.client.request.reset_mock()
        self.client.request.return_value = {"total": 1, "tasks": [self.rows[0]]}
        self.assertTrue(self.cli()["tasks"][0]["challenge_only"])
        self.client.request.assert_called_once()

    def test_full_page_without_visible_challenges_still_uses_filtered_offset(self):
        result = self.mcp(summary=False, offset=1, limit=1)
        self.assertEqual(result["tasks"], [self.rows[3]])
        self.assertEqual(result["total"], 27)

    def test_legacy_offset_beyond_end_reports_filtered_total(self):
        result = self.mcp(summary=True, offset=60, limit=10)
        self.assertEqual(result["tasks"], [])
        self.assertEqual(result["total"], 27)
        self.assertIsNone(result["next_offset"])

    def test_unknown_full_row_flags_do_not_silently_include_challenges(self):
        del self.rows[0]["challenge_only"]
        with self.assertRaisesRegex(SystemExit, "challenge_only"):
            self.cli("--exclude-challenges", "--summary")

    def test_automatic_summary_with_only_challenges(self):
        self.rows = [row for row in self.rows if row["challenge_only"]]
        result = self.mcp(limit=100)
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["tasks"], [])
        self.assertFalse(result["has_more"])

    def test_flagged_summaries_do_not_prove_server_side_filtering(self):
        self.rows = [self.rows[i] for i in (1, 2, 3, 5)]
        def ignores_exclusion(method, path, *, params):
            page = self.page(method, path, params={**params, "summary": ""})
            if params.get("summary"):
                page["tasks"] = [{k: v for k, v in row.items() if k != "statement"}
                                 for row in page["tasks"]]
            return page

        self.client.request.side_effect = ignores_exclusion
        for summary in (True, False):
            with self.subTest(summary=summary):
                result = self.mcp(summary=summary, offset=2, limit=1)
                self.assertEqual([row["id"] for row in result["tasks"]], ["5"])
                self.assertEqual(result["total"], 3)
                self.assertIsNone(result["next_offset"])

    def test_modern_multi_page_filter_only_probes_one_extra_row(self):
        rows = [{"id": str(i), "desk": "erdos", "challenge_only": i % 10 == 0}
                for i in range(9350)]
        ordinary = [r for r in rows if not r["challenge_only"]]

        def modern(method, path, *, params):
            items = ordinary if params.get("exclude_challenges") else rows
            offset = params["offset"]
            return {"tasks": items[offset:offset + params["limit"]], "total": len(items)}

        self.client.request.side_effect = modern
        for offset in (0, 30):
            for summary in (False, True):
                with self.subTest(offset=offset, summary=summary):
                    self.client.request.reset_mock()
                    result = self.mcp(summary=summary, offset=offset, limit=30, query="abc",
                                      sort="newest", ready_only=True, visibility="public")
                    self.assertEqual(result["tasks"], ordinary[offset:offset + 30])
                    self.assertEqual((result["total"], result["next_offset"]), (8415, offset + 30))
                    calls = [c.kwargs["params"] for c in self.client.request.call_args_list]
                    self.assertEqual(len(calls), 2)
                    expected = dict(calls[0], offset=0, limit=1, summary="1")
                    del expected["exclude_challenges"]
                    self.assertEqual(calls[1], expected)

        self.client.request.reset_mock()
        result = self.cli("--exclude-challenges", "--limit", "30", "--offset", "30")
        self.assertEqual(result["tasks"], ordinary[30:60])
        self.assertEqual(self.client.request.call_count, 2)

    def test_probe_cannot_override_visible_challenge(self):
        self.rows = self.rows[:4]
        result = self.mcp(summary=False, limit=2)
        self.assertEqual(result["tasks"], [self.rows[1], self.rows[3]])
        self.assertTrue(all(c.kwargs["params"].get("exclude_challenges")
                            for c in self.client.request.call_args_list))

    def test_equal_totals_check_unseen_summaries_without_full_download(self):
        self.rows = [row for row in self.rows if not row["challenge_only"]]

        def summaries(method, path, *, params):
            self.assertEqual(params.get("summary"), "1")
            start = params["offset"]
            return {"tasks": self.rows[start:start + params["limit"]], "total": len(self.rows)}

        self.client.request.side_effect = summaries
        result = self.mcp(summary=True, limit=5, offset=5)
        self.assertEqual(result["tasks"], self.rows[5:10])
        self.assertEqual(result["total"], len(self.rows))
        self.assertEqual(result["next_offset"], 10)
