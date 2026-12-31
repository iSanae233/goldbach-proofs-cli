"""Check user-facing examples against the current parsers without invoking command handlers."""

import argparse
import io
import json
import re
import shlex
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from goldbach_cli import entrypoint, v3_control


ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / ".agents" / "skills"
GUIDES = [ROOT / "README.md", ROOT / "README.zh-CN.md", *SKILLS.glob("*/SKILL.md"), *ROOT.glob("docs/*.md")]


class Parsed(Exception):
    pass


class DocumentedCommands(unittest.TestCase):
    def test_discovery_examples_include_challenges_in_one_call(self):
        row = {"id": "L-erdos-example", "desk": "erdos", "statement": "True", "challenge_only": True}
        for guide in (*GUIDES[:2], SKILLS / "goldbach-cli" / "SKILL.md"):
            with self.subTest(guide=guide.name), patch.object(v3_control, "build_client") as build:
                text = guide.read_text(encoding="utf-8")
                commands = [shlex.split(line) for line in re.findall(r"^goldbach-cli tasks .+$", text, re.M)]
                self.assertEqual(len(commands), 1)
                self.assertIn("points_desc", commands[0])
                self.assertIn("challenge_only", text)
                self.assertIn("--exclude-challenges", text)
                self.assertIn("on paper" if guide.name == "README.md" else "纸面推演", text)
                request = build.return_value.request
                ordinary = dict(row, id="L-erdos-ordinary", challenge_only=False)
                request.return_value = {"total": 2, "tasks": [ordinary, row]}
                with patch.object(sys, "argv", commands[0]), redirect_stdout(io.StringIO()) as output:
                    entrypoint.main()
                self.assertEqual(json.loads(output.getvalue())["tasks"], [ordinary, row])
                self.assertEqual(request.call_count, 1)
                self.assertEqual(request.call_args.args, ("GET", "/api/v1/tasks"))
                params = request.call_args.kwargs["params"]
                self.assertEqual(params["desk"], "erdos")
                self.assertEqual(params["ready_only"], "1")
                self.assertNotIn("exclude_challenges", params)
                self.assertEqual(params["limit"], 20)

    def test_shell_examples_are_real_commands(self):
        parse = argparse.ArgumentParser.parse_args

        def stop_after_parse(parser, *args, **kwargs):
            parse(parser, *args, **kwargs)
            raise Parsed

        checked = set()
        for guide in GUIDES:
            for block in re.findall(r"^```(?:shell|bash)\n(.*?)^```", guide.read_text(encoding="utf-8"), re.M | re.S):
                for line in block.splitlines():
                    args = shlex.split(line, comments=True)
                    if args[:2] == ["python", "goldbach_cli.py"]:
                        args = ["goldbach-cli", *args[2:]]
                    if args[:1] != ["goldbach-cli"]:
                        continue
                    checked.add(tuple(args))
                    with self.subTest(guide=guide.name, line=line), patch.object(sys, "argv", args), (
                        patch.object(argparse.ArgumentParser, "parse_args", stop_after_parse)
                    ), redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()):
                        try:
                            entrypoint.main()
                        except Parsed:
                            continue
                        except SystemExit as exc:
                            self.assertEqual(exc.code, 0, errors.getvalue())
                        else:
                            self.fail("Command did not use a registered parser")
        self.assertGreaterEqual(len(checked), 15)

    def test_mcp_examples_launch_stdio_without_embedded_credentials(self):
        for guide in GUIDES[:2]:
            blocks = re.findall(r"^```json\n(.*?)^```", guide.read_text(encoding="utf-8"), re.M | re.S)
            self.assertTrue(blocks)
            auth_free = {"command": "goldbach-mcp", "args": []}
            self.assertIn({"mcpServers": {"goldbach": auth_free}}, [json.loads(b) for b in blocks])
