"""Offline smoke test of an installed distribution, run outside the source tree."""

import json
import os
import runpy
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path


def main():
    scripts = Path(sysconfig.get_path("scripts"))
    suffix = ".exe" if os.name == "nt" else ""
    cli = scripts / ("goldbach-cli" + suffix)
    source = Path(__file__).resolve().parents[1] / ".agents" / "skills"
    with tempfile.TemporaryDirectory(prefix="Goldbach 技能 ") as tmp:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GB_", "GOLDBACH_", "PYTHON", "XDG_"))}
        env.update(PYTHONUTF8="1", XDG_CONFIG_HOME=tmp, XDG_STATE_HOME=tmp, XDG_CACHE_HOME=tmp)

        def run(*args, expect=0):
            result = subprocess.run(args, cwd=tmp, env=env, capture_output=True,
                                    encoding="utf-8", timeout=60)
            if result.returncode != expect:
                raise AssertionError(f"{args}: exit {result.returncode}, expected {expect}. "
                                     f"{result.stderr[:600]} {result.stdout[:600]}")
            return result.stdout

        assert run(sys.executable, "-m", "goldbach_cli", "--version") == run(cli, "--version")
        for name, mode in (("gb", "v3"), ("goldbach-mcp", "mcp")):
            version = run(scripts / (name + suffix), "--version").split()[-1]
            assert version == run(cli, "--version").split()[-1] == run(cli, mode, "--version").split()[-1]
        run(scripts / ("gb" + suffix), "--help")
        schemas = json.loads(run(scripts / ("goldbach-mcp" + suffix), "--list-tools"))
        assert schemas["tools"] and schemas == json.loads(run(cli, "mcp", "--list-tools"))
        exchange = json.loads(run(cli, "mcp", "--tool", "goldbach_list_task_exchange"))
        assert exchange in schemas["tools"] and exchange["annotations"]["readOnlyHint"]
        assert json.loads(run(cli, "models", "--offline", "--json"))["models_total"] > 0
        assert all(json.loads(run(cli, "doctor", "--json"))["bundled_skills"].values())
        target = Path(tmp) / ".agents" / "skills"
        for row in json.loads(run(cli, "skills", "list", "--json")):
            assert row["available"]
            run(cli, "skills", "install", row["name"], "--dest", target)
        files = [p for p in source.rglob("*") if p.is_file() and p.suffix in {".md", ".json", ".py"}]
        for resource in files:
            assert (target / resource.relative_to(source)).read_bytes() == resource.read_bytes(), resource
        spec = target / "goldbach-desk-launch" / "examples" / "desk.json"
        assert json.loads(run(cli, "v3", "desk", "launch", "--file", spec, "--local-only"))["local_only"]
        research = target / "goldbach-research-loop"
        scripts = research / "scripts"
        sample = research / "examples" / "sample-batch.json"
        run(sys.executable, scripts / "desk_api.py", "--help")
        run(sys.executable, scripts / "check_texts.py", "--tasks", sample)
        run(sys.executable, scripts / "score_tasks.py", "--tasks", sample, "--format", "batch", "--out", "batch.json")
        run(sys.executable, scripts / "publish_tasks.py", "validate", "batch.json")
        # Both exports must refuse a target that would enter the ordinary pool.
        draft = json.loads(sample.read_text(encoding="utf-8"))
        target_row = next(t for t in draft["tasks"] if t["role"] == "target")
        del target_row["challenge_only"]
        Path(tmp, "missing-flag.json").write_text(json.dumps(draft), encoding="utf-8")
        for mode in ("payload", "batch"):
            run(sys.executable, scripts / "score_tasks.py", "--tasks", "missing-flag.json",
                "--format", mode, expect=2)
        gate = scripts / "mols_release_gate.py"
        offline = ["batch.json", "--base", "https://offline.invalid"]
        run(sys.executable, gate, "template", *offline, "--out", "review.json")
        review = json.loads(Path(tmp, "review.json").read_text(encoding="utf-8"))
        for item in review["tasks"].values():
            assert item["gates"]["independent_review"]["granularity"]["decision"] == "UNKNOWN"
        hold = json.loads(run(sys.executable, gate, "preview", *offline, "--review", "review.json", expect=1))
        assert hold["status"] == "HOLD" and len(hold["blocked"]) == 2
        assert all(len(errors) > 1 and "missing authors" in errors for errors in hold["blocked"].values())
        print(f"All entry points, {len(files)} installed resources and the offline review exercise passed.")
        # Use the installed launcher in each isolated Desk journey, with an empty
        # PATH in the child so no older global command can mask breakage.
        tests = Path(__file__).resolve().parents[1] / "tests" / "test_user_journeys.py"
        journeys = runpy.run_path(str(tests))["UserJourneys"]
        journeys.launcher = [str(cli)]
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(journeys)
        if not unittest.TextTestRunner().run(suite).wasSuccessful():
            raise SystemExit("Installed-package journeys failed.")


if __name__ == "__main__":
    main()
