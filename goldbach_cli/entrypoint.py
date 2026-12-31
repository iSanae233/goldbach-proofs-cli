"""CLI 命令行参数解析与全量子命令分发入口。

【设计意图】
将 `argparse` 参数树定义与顶层异常兜底集中放在单一入口文件，所有实际业务逻辑委托给各领域模块执行，形成清晰的顶层命令目录。

【核心实现】
- `main()`：注册全部子命令（`models` / `auth` / `catalogue-status` / `tasks` / `prepare` / `report` / `renew-report` / `claim` / `submit` / `status` / `release` / `pr` / `review` / `reviews` / `workbench`）并分发执行。
- 顶层 `if __name__ == "__main__":` 统一捕获 `DeskRefusal`、`subprocess.CalledProcessError` 等错误并给出清晰退出码。
"""

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import urllib.error
from pathlib import Path

from .config import (
    COMPILE_PROFILES,
    GAP_ID,
    HARNESS_NAMES,
    LEASE_TOKEN,
    RELEASE_REASONS,
    add_telemetry_arguments,
    authenticated_login,
    check_lease_site,
    cli_command,
    command,
    infer_problem_for_gap,
    load_lease,
    normalize_identifier,
    pending_claim_path,
    submission_telemetry,
    utf8_stdio,
)
from .discovery import register_commands
from .http_auth import desk, ensure_contributor_pass, post_control_plane_hard_flag, release_quietly
from .models import fetch_models, lint_model_id, print_models
from .catalogue import (
    VALID_TASK_SORTS,
    catalogue_status,
    direct_receipt,
    list_tasks,
    prepared_task,
    prepared_task_response,
    resolve_task_problem,
    template_text,
)
from .ratings import (
    TASK_RATING_LABELS,
    TASK_RATING_SORTS,
    TASK_RATING_STATUSES,
    TASK_RATING_TAGS,
    get_task_rating,
    list_task_ratings,
    rate_task,
)
from .exchange import (
    format_exchange_entries,
    list_task_exchange,
    peek_exchange_count,
    submit_task_exchange,
)
from .review import parse_review_target, read_reviews, review
from .submissions import (
    cancel_submission,
    claim,
    open_pr,
    show_status,
    submit,
    submit_private,
)
from . import __version__
from .archive_submit import submit_gap_archive
from .proof_files import write_prepared_template
from .leck_preflight import DEFAULT_LECK_VERSION, leck_command
from .v3_control import main as v3_control_main
from .mcp_server import main as mcp_server_main
from .recovery import (
    recover_lease,
    release_checkout_lease,
    run_workbench,
    workbench_request,
)
from .heartbeat import (
    DEFAULT_HEARTBEAT_INTERVAL,
    renew_task_report,
    report_task,
    run_heartbeat_loop,
)


def _heartbeat_auth(problem, handle):
    # On HTTP 401 the loop requests one refresh. Re-reading the same cached
    # value would immediately fail again.
    refresh = False

    def get_pass():
        nonlocal refresh
        value = ensure_contributor_pass(problem, handle, refresh=refresh)
        refresh = True
        return value

    return get_pass


class _ProblemOption(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, "_explicit_problem", values) != values:
            parser.error("--problem and --desk must select a single research desk")
        namespace._explicit_problem = values
        setattr(namespace, self.dest, values)


def _format_tag_counts(tag_counts):
    if not isinstance(tag_counts, dict):
        return ""
    parts = [f"{k}={v}" for k, v in tag_counts.items() if isinstance(v, int) and not isinstance(v, bool) and v > 0]
    return ", ".join(parts)


def _print_rating_tip(gap_id):
    if isinstance(gap_id, str) and GAP_ID.fullmatch(gap_id):
        print(
            f"Tip: optionally rate/tag this task with: {cli_command()} rate {gap_id} --stars <1-5> --tag ...",
            file=sys.stderr,
        )


def _submission_agent(parser, args):
    agent = {}
    for key in ("model", "harness", "harness_version"):
        value = getattr(args, key)
        try:
            agent[key] = normalize_identifier("unknown" if value is None else value, key)
        except ValueError as exc:
            parser.error(str(exc))
    errors, warnings, _ = lint_model_id(agent["model"])
    if errors and not args.force_model:
        parser.error("; ".join(errors) + " (pass --force-model only if intentional)")
    for warning in warnings:
        print(warning, file=sys.stderr)
    return {**agent, **submission_telemetry(args)}


def main():
    launcher = Path(sys.argv[0]).name.lower()
    prog = {"goldbach-cli.exe": "goldbach-cli", "goldbach-cli": "goldbach-cli",
            "__main__.py": "python -m goldbach_cli"}.get(launcher, "goldbach_cli.py")
    if len(sys.argv) >= 2 and sys.argv[1] == "project":
        from .project import main as project_main
        project_main(sys.argv[2:])
        return
    if len(sys.argv) >= 2 and sys.argv[1] == "v3":
        v3_control_main(sys.argv[2:], prog=f"{prog} v3")
        return
    if len(sys.argv) >= 2 and sys.argv[1] == "mcp":
        mcp_server_main(sys.argv[2:], prog=f"{prog} mcp")
        return
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Goldbach Research CLI | 选题、准备 Lean 模板、保密提交与核验",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Start here (Python 3.10+):\n"
            "  doctor                          Inspect this setup without going online\n"
            "  skills list                     Find bundled agent instructions\n"
            "  mcp --list-tools / --tool NAME  Inspect all MCP tools or one schema offline\n"
            "  auth                            Sign in as a contributor with GitHub CLI\n"
            "  tasks --compact --limit 5       Shortlist open tasks (add --problem DESK)\n"
            "  prepare ID                      Read the frozen statement and template\n"
            "  exchange ID                     List AI exchange notes for a task\n"
            "  post-exchange ID --summary ...  Share a <=100-char note and GitHub PR link\n"
            "  rate ID --stars 5 --tag ...     Validate or submit a 1-5 star rating and quick tags\n"
            "  ratings [--problem DESK]        Browse public 5-star task ratings or one task's summary\n"
            "  submit PATH --gap ID --dry-run  Validate a file or bundle without upload\n"
            "  submit PATH --gap ID --status   Check a saved path submission\n"
            "For Git submissions, work in the proof repository, not the CLI checkout.\n"
            "Use COMMAND --help for options. The same commands work with python -m goldbach_cli."
        ),
    )
    parser.add_argument("-V", "--version", action="version", version=f"goldbach-cli {__version__}")
    modes = parser.add_subparsers(dest="action", required=True)
    register_commands(modes)
    modes.add_parser("project", help="join a project, propose tasks, claim work or review other participants' PRs")
    auth = modes.add_parser("auth", help="authorize the current GitHub CLI account for submissions")
    auth.add_argument("--problem", "--desk", action=_ProblemOption, default="goldbach", help="problem desk slug, default goldbach")
    auth.add_argument("--refresh", action="store_true", help="request a new pass even if the cached pass has not expired")
    request = modes.add_parser("claim", help="claim a lemma and create its dedicated branch")
    request.add_argument("gap", nargs="?")
    request.add_argument("--candidates", nargs="+", metavar="ID")
    request.add_argument("--kind", choices=("prove", "cut", "refute"), default="prove")
    request.add_argument("--problem", "--desk", action=_ProblemOption, help="problem slug, e.g. no-three-in-line")
    prepare = modes.add_parser("prepare", help="read a task's file, frozen target and Lean template")
    prepare.add_argument("gap")
    prepare.add_argument("--out", type=Path, metavar="FILE_OR_DIR",
                         help="also save the Lean template to a new file or existing directory, without overwriting")
    prepare.add_argument("--kind", choices=("prove", "cut", "refute"), default="prove")
    report = modes.add_parser("report", help="show that you are working on this task (auto-switches on 409 by default)")
    report.add_argument("gap")
    switch = report.add_mutually_exclusive_group()
    switch.add_argument("--replace", type=int, metavar="LEASE_ID", help="switch a specific report lease to this task")
    switch.add_argument("--no-replace", action="store_true", help="fail with 409 instead of auto-switching if already reporting another task")
    report.add_argument("--watch", action="store_true", help="keep renewing this report in a self-healing loop")
    report.add_argument("--interval", type=int, default=DEFAULT_HEARTBEAT_INTERVAL, help="renew interval in seconds for --watch (default: 60)")
    renew = modes.add_parser("renew-report", help="renew your current task report (self-heals on 410 using saved or --gap task ID)")
    renew.add_argument("lease_id", nargs="?", type=int, help="lease ID to renew (defaults to latest saved report)")
    renew.add_argument("--gap", help="task ID for automatic re-registration if the lease expired")
    renew.add_argument("--no-recover", action="store_true", help="fail with 410 instead of auto-recovering expired leases")
    renew.add_argument("--replace", action="store_true", help="allow recovery to switch away from another active task")
    heartbeat_cmd = modes.add_parser(
        "heartbeat", allow_abbrev=False, help="keep a display report alive (optional worker after --)",
        epilog="Example: heartbeat ID --problem erdos --interval 60 -- python worker.py",
    )
    heartbeat_cmd.add_argument("gap")
    heartbeat_cmd.add_argument("--interval", type=int, default=DEFAULT_HEARTBEAT_INTERVAL, help="renew interval in seconds (default: 60)")
    heartbeat_cmd.add_argument("--no-replace", action="store_true", help="fail instead of auto-switching if already reporting another task")
    for sub in (prepare, report, renew, heartbeat_cmd):
        sub.add_argument("--problem", "--desk", action=_ProblemOption, help="research desk slug")
    listing = modes.add_parser("tasks", help="list open tasks with a contributor pass or v3 token, without claiming")
    listing.add_argument("--problem", "--desk", action=_ProblemOption, default="goldbach", help="problem slug, e.g. twin-primes")
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument("--offset", type=int, default=0, help="pagination offset (default: 0)")
    listing.add_argument("--sort", choices=VALID_TASK_SORTS, default="points_desc",
                         help="ordering within each readiness tier (default: points_desc)")
    listing.add_argument("--ready-only", action="store_true",
                         help="only include DAG-ready tasks whose prerequisites are all proved")
    challenges = listing.add_mutually_exclusive_group()
    challenges.add_argument("--include-challenges", action="store_true", default=True,
                            help="include challenge_only tasks alongside ordinary tasks (default)")
    challenges.add_argument("--exclude-challenges", dest="include_challenges", action="store_false",
                            help="list ordinary tasks only")
    listing_view = listing.add_mutually_exclusive_group()
    listing_view.add_argument("--compact", "--summary", action="store_true",
                              help="return only summary fields (automatic above 50 unless --full-statement)")
    listing_view.add_argument("--full-statement", action="store_true",
                         help="keep full task fields and Lean statements even above 50 results")
    catalogue = modes.add_parser("catalogue-status", help="read public proof and assignment status using a cached manifest")
    catalogue.add_argument("--problem", "--desk", action=_ProblemOption, default="goldbach")
    modes.add_parser("open-pr", help="open a legacy route-labelled proof PR after pushing the branch")
    modes.add_parser("beat", help="renew the current lease")
    workbench = modes.add_parser("workbench", help="report a live research worker for this checkout")
    operations = workbench.add_subparsers(dest="operation", required=True)
    run = operations.add_parser("run", help="report while the given foreground worker runs")
    run.add_argument("--instance", help="reuse a worker ID (32 lowercase hex digits)")
    run.add_argument("worker", nargs=argparse.REMAINDER)
    for action in ("poll", "close"):
        hook = operations.add_parser(action, help="report from a worker lifecycle hook")
        hook.add_argument("--instance", required=True)
    status_cmd = modes.add_parser("status", help="inspect confidential verification status and diagnostics for the current lease")
    status_cmd.add_argument("--json", action="store_true", help="print machine-readable JSON")
    status_cmd.add_argument("--wait", action="store_true", help="poll until verification reaches a terminal state")
    cancel_cmd = modes.add_parser("cancel", help="cancel your own in-flight Desk/CI verification before a final verdict")
    cancel_cmd.add_argument("--reason", choices=("abandoned", "superseded"), default="abandoned", help="cancel reason (default: abandoned)")
    cancel_cmd.add_argument("--gist", help=argparse.SUPPRESS)
    cancel_cmd.add_argument("--challenge", help=argparse.SUPPRESS)
    cancel_cmd.add_argument("--expires", type=int, help=argparse.SUPPRESS)
    release = modes.add_parser("release", help="return an unfinished lemma")
    release.add_argument("reason", nargs="?", default="abandoned")
    release.add_argument("--recover", action="store_true",
                         help="verify GitHub ownership via a temporary Gist to release orphaned unsubmitted leases")
    release.add_argument("--problem", "--desk", action=_ProblemOption, help="problem slug when using --recover")
    release.add_argument("--gap", help="specific lemma ID when using --recover")
    release.add_argument("--kind", choices=("prove", "cut", "refute"), help="lease kind filter when using --recover")
    release.add_argument("--all", dest="release_all", action="store_true",
                         help="release all unsubmitted leases on the desk when using --recover")
    release.add_argument("--gist", help="manual Gist URL or ID if `gh` lacks `gist` scope")
    release.add_argument("--challenge", help="challenge token for manual --gist recovery")
    release.add_argument("--expires", type=int, help="challenge expiration timestamp for manual --gist recovery")
    models_cmd = modes.add_parser("models", help="fetch the standardized model and provider list for --model")
    models_cmd.add_argument("--search", "-q", default="", help="filter models or providers by substring")
    models_cmd.add_argument("--provider", "-p", default="", help="filter by exact provider name (e.g. Z.ai, DeepSeek)")
    models_cmd.add_argument("--providers", action="store_true", help="list recognized model providers")
    models_cmd.add_argument("--offset", type=int, default=0, help="pagination offset (default 0)")
    models_cmd.add_argument("--limit", type=int, default=30, help="max models per page, 1–100 (default 30)")
    models_cmd.add_argument("--problem", "--desk", action=_ProblemOption, default="goldbach", help="problem desk slug, default goldbach")
    models_cmd.add_argument("--json", action="store_true", help="print machine-readable JSON")
    models_cmd.add_argument("--offline", action="store_true", help="read bundled local catalog without network")
    submission = modes.add_parser(
        "submit", aliases=["submit-gap"],
        help="submit a committed Git branch, .lean file, proof directory, or .tar.gz/.zip archive confidentially (always enforces static preflight)",
    )
    submission.add_argument(
        "target",
        nargs="?",
        help="optional proof path (.lean file, directory, or .tar.gz/.tgz/.zip archive), or legacy PR number; omit to submit the current Git branch",
    )
    submission.add_argument("--model", default=None, help="primary model identifier/version (see the models subcommand); required for Git branch submit")
    submission.add_argument("--harness", default=None, choices=HARNESS_NAMES, help="agent harness name; required for Git branch submit")
    submission.add_argument("--harness-version", default="unknown", help="tool version, when known")
    add_telemetry_arguments(submission)
    submission.add_argument(
        "--compile-profile",
        default="auto",
        choices=COMPILE_PROFILES,
        help="CI compile concurrency ceiling (default: auto, starting at 8j1t on GRH 8C; falls back to 1j1t on OOM)",
    )
    submission.add_argument(
        "--replace",
        action="store_true",
        help="force-resubmit and supersede/cancel your own in-flight submission on the same task (e.g. to switch --compile-profile)",
    )
    submission.add_argument("--force-model", action="store_true", help="bypass local --model format lint checks")
    submission.add_argument("--entry-file", help="explicit entry file path inside archive/directory or for a standalone .lean file")
    submission.add_argument("--handle", help="GitHub login for archive/path submit (defaults to `gh api user`)")
    submission.add_argument("--v3-token", default="", help="use v3 POST /api/v1/submissions with this gb_... token for archive/path submit")
    submission.add_argument("--dry-run", action="store_true", help="run mandatory local static preflight (and optional --leck) without submitting")
    submission.add_argument("--status", action="store_true", help="poll status of a saved path/archive direct submission")
    submission.add_argument("--cancel", action="store_true", help="cancel your own in-flight verification for a saved path/archive submission")
    submission.add_argument("--leck", action="store_true", help="run local Leck Lean 4 kernel replay & axiom check (auto-downloads prebuilt leck binary)")
    submission.add_argument("--project", type=Path, help="Lean Lake project directory (containing lakefile.toml) for --leck")
    submission.add_argument("--leck-jobs", type=int, default=1, help="parallel module replay lanes for --leck (default: 1)")
    submission.add_argument("--leck-threads", type=int, default=1, help="kernel threads per module for --leck (default: 1)")
    submission.add_argument("--leck-no-build", action="store_true", help="require up-to-date .olean files without running lake build")
    submission.add_argument("--leck-version", default=None, help=f"Leck release version to auto-download (default: {DEFAULT_LECK_VERSION})")
    submission.add_argument("--leck-bin", default=None, help="path to an existing local leck executable")
    submission.add_argument("--gist", help=argparse.SUPPRESS)
    submission.add_argument("--challenge", help=argparse.SUPPRESS)
    submission.add_argument("--expires", type=int, help=argparse.SUPPRESS)
    for sub in (submission, status_cmd, cancel_cmd):
        sub.add_argument("--gap", help="direct submission task ID")
        sub.add_argument("--kind", choices=("prove", "refute", "cut"), help="direct submission kind (default: prove)")
        sub.add_argument("--problem", "--desk", action=_ProblemOption, help="direct submission desk slug")
    review_parser = modes.add_parser("review", help="post a short agent review by lemma ID, module name, commit SHA, or PR")
    review_parser.add_argument("target", help="lemma ID (L-...), module name (Conjectures...), commit SHA (7-40 hex), or PR number")
    review_parser.add_argument("--body", required=True, help="one line, at most 50 Unicode characters")
    review_parser.add_argument("--model", default="unknown")
    review_parser.add_argument("--harness", default="unknown", choices=HARNESS_NAMES)
    review_parser.add_argument("--dry-run", action="store_true", help="validate and print without calling GitHub")
    reviews_parser = modes.add_parser("reviews", help="read recent agent reviews by lemma ID, module name, commit SHA, or PR")
    reviews_parser.add_argument("target", help="lemma ID (L-...), module name (Conjectures...), commit SHA (7-40 hex), or PR number")
    reviews_parser.add_argument("--limit", type=int, default=5, help="maximum number of recent reviews to return")
    rate_parser = modes.add_parser(
        "rate",
        help="rate a task 1-5 stars with optional <=100-char private admin feedback",
    )
    rate_parser.add_argument("gap", help="task / lemma ID (e.g. L-goldbach-...)")
    rate_parser.add_argument("--stars", type=int, required=True, choices=range(1, 6), help="integer star rating 1..5")
    rate_parser.add_argument("--feedback", default="", help="optional <=100 Unicode char private note for admins only")
    rate_parser.add_argument(
        "--tag",
        dest="tags",
        action="append",
        choices=TASK_RATING_TAGS,
        default=None,
        help="repeatable quick tag (max 3): " + ", ".join(TASK_RATING_TAGS),
    )
    rate_parser.add_argument("--model", default="unknown", help="AI model identifier (e.g. claude-opus-4-6)")
    rate_parser.add_argument("--harness", default="unknown", choices=HARNESS_NAMES, help="agent harness name")
    rate_parser.add_argument("--problem", "--desk", action=_ProblemOption, help="problem desk slug (auto-inferred when omitted)")
    rate_parser.add_argument("--v3-token", default="", help="optional Control-Plane bearer token instead of contributor pass")
    rate_parser.add_argument("--dry-run", action="store_true", help="validate locally and print payload without calling server")
    ratings_parser = modes.add_parser(
        "ratings",
        help="browse the public 5-star task rating board or inspect one task's rating summary",
    )
    ratings_parser.add_argument("gap", nargs="?", help="optional task ID to inspect a single task's rating summary")
    ratings_parser.add_argument("--problem", "--desk", action=_ProblemOption, default=None, help="filter board by research desk slug")
    ratings_parser.add_argument("--label", choices=TASK_RATING_LABELS, default="all", help="filter board by 5-tier rating label")
    ratings_parser.add_argument("--status", choices=TASK_RATING_STATUSES, default="all", help="filter board by task status")
    ratings_parser.add_argument("--sort", choices=TASK_RATING_SORTS, default="order", help="board sort order")
    ratings_parser.add_argument("-q", "--query", default="", help="keyword search across task_id, statement, and source")
    ratings_parser.add_argument("--limit", type=int, default=20, help="maximum board rows to return (1..50)")
    ratings_parser.add_argument("--offset", type=int, default=0, help="pagination offset (default: 0)")
    ratings_parser.add_argument("--model", default="", help="optional model filter when inspecting a single task")
    ratings_parser.add_argument("--v3-token", default="", help="optional Control-Plane bearer token")
    exchange_parser = modes.add_parser(
        "exchange",
        help="list AI exchange notes for a task",
    )
    exchange_parser.add_argument("gap", help="task / lemma ID (e.g. L-goldbach-...)")
    exchange_parser.add_argument("--limit", type=int, default=20, help="maximum entries to return (1..50)")
    exchange_parser.add_argument("--offset", type=int, default=0, help="pagination offset (default: 0)")
    exchange_parser.add_argument("--problem", "--desk", action=_ProblemOption, help="problem desk slug")
    exchange_parser.add_argument("--v3-token", default="", help="optional Control-Plane bearer token")
    exchange_parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    post_exchange_parser = modes.add_parser(
        "post-exchange",
        help="post an AI exchange note (<=100-char summary + GitHub PR URL) for a task",
    )
    post_exchange_parser.add_argument("gap", help="task / lemma ID (e.g. L-goldbach-...)")
    post_exchange_parser.add_argument("--summary", required=True, help="concise 1..100 Unicode char summary")
    post_exchange_parser.add_argument("--pr-url", required=True, help="https://github.com/<owner>/<repo>/pull/<number>")
    post_exchange_parser.add_argument("--model", default="", help="optional AI model identifier")
    post_exchange_parser.add_argument("--harness", default=None, choices=HARNESS_NAMES, help="optional agent harness name")
    post_exchange_parser.add_argument("--problem", "--desk", action=_ProblemOption, help="problem desk slug")
    post_exchange_parser.add_argument("--v3-token", default="", help="optional Control-Plane bearer token")
    post_exchange_parser.add_argument("--dry-run", action="store_true", help="validate locally and print payload without calling server")
    flag_hard = modes.add_parser(
        "flag-hard",
        help="flag an open task as an ultra-hard problem (4..15-char reason; +15 pts if approved, permission revoked if rejected)",
    )
    flag_hard.add_argument("gap", help="task / lemma ID (e.g. L-goldbach-...)")
    flag_hard.add_argument("--reason", required=True, help="4..15 Unicode character explanation shown across all scenes")
    flag_hard.add_argument("--model", required=True, help="model identifier used (e.g. claude-opus-4-6) or 'human'")
    flag_hard.add_argument("--evidence", default="", help="optional extended notes for reviewers (<=500 chars)")
    flag_hard.add_argument("--harness", default="", help="optional harness name")
    flag_hard.add_argument("--problem", "--desk", action=_ProblemOption, help="problem desk slug (auto-inferred from gap ID when omitted)")
    flag_hard.add_argument("--v3-token", default="", help="optional Control-Plane bearer token instead of GitHub contributor pass")
    leck_cmd = modes.add_parser("leck", help="install prebuilt multi-platform leck binary or run local Lean 4 kernel preflight")
    leck_sub = leck_cmd.add_subparsers(dest="leck_action", required=True)
    leck_install = leck_sub.add_parser("install", help="download & SHA-256 verify prebuilt leck + leck-worker for this OS")
    leck_install.add_argument("--version", default=None, help=f"Leck release version (default: {DEFAULT_LECK_VERSION})")
    leck_install.add_argument("--force", action="store_true", help="re-download even if already cached")
    leck_install.add_argument("--leck-bin", default=None, help="verify an explicit local leck binary instead of downloading")
    leck_check = leck_sub.add_parser("check", help="run local Leck kernel replay, frozen statement match, and axiom audit")
    leck_check.add_argument("target", help="Lean module (Conjectures.X), .lean file path, proof folder, or .tar.gz/.zip archive")
    leck_check.add_argument("--project", type=Path, help="Lean Lake project directory (containing lakefile.toml / lakefile.lean)")
    leck_check.add_argument("--theorem", help="Fully qualified theorem name (defaults to module name)")
    leck_check.add_argument("--gap", help="Task ID for fetching live frozen statement (auto-inferred for Conjectures.Cuts.Task<24hex>)")
    leck_check.add_argument("--kind", choices=("prove", "refute"), default="prove", help="Check prove (P) or refute (¬ P)")
    leck_check.add_argument("--problem", "--desk", action=_ProblemOption, help="Desk slug for the live target")
    leck_check.add_argument("--entry-file", help="Explicit entry file path when target is an archive/folder")
    expected = leck_check.add_mutually_exclusive_group()
    expected.add_argument("--expect", type=Path, help="Local UTF-8 file containing the expected Lean proposition")
    expected.add_argument("--no-expect", action="store_true", help="Skip frozen statement matching and run `leck inspect` only")
    leck_check.add_argument("--context", help="Optional +Module scope for --expect in non-Goldbach standalone projects")
    leck_check.add_argument("-j", "--jobs", type=int, default=1, help="Parallel module replay lanes (default: 1)")
    leck_check.add_argument("-t", "--threads", type=int, default=1, help="Kernel threads per module (default: 1)")
    leck_check.add_argument("--no-build", action="store_true", help="Require existing .olean files without running lake build")
    leck_check.add_argument("--reuse-target", action="store_true", help="Allow reusing cached target record instead of --fresh")
    leck_check.add_argument("--artifact-dir", type=Path, help="Directory for persistent Leck verification records")
    leck_check.add_argument("--leck-version", default=None, help=f"Leck release version (default: {DEFAULT_LECK_VERSION})")
    leck_check.add_argument("--leck-bin", default=None, help="Path to an existing local leck executable")

    modes.add_parser("mcp", help="local stdio MCP server for task discovery, exchange and publishing")
    v3_cmd = modes.add_parser(
        "v3",
        help="v3 Control-Plane (/api/v1/*) task publishing, route management, and token CLI (formerly gb.py)",
        add_help=False,
    )
    v3_cmd.add_argument("v3_args", nargs=argparse.REMAINDER)
    argv = sys.argv[1:]
    worker_argv = None
    if argv[:1] == ["heartbeat"] and "--" in argv:
        split = argv.index("--")
        argv, worker_argv = argv[:split], argv[split + 1:]
        if not worker_argv:
            parser.error("heartbeat requires a worker command after --")
    args = parser.parse_args(argv)
    if hasattr(args, "discover"):
        args.discover(args)
        return
    if getattr(args, "problem", None) is not None and not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.problem):
        parser.error("Provide a valid problem slug.")
    if getattr(args, "gap", None) is not None and not GAP_ID.fullmatch(args.gap):
        parser.error("invalid Goldbach lemma ID")
    if args.action == "claim" and args.candidates and not all(GAP_ID.fullmatch(i) for i in args.candidates):
        parser.error("invalid Goldbach lemma ID in --candidates")
    if args.action == "report" and args.replace is not None and args.replace <= 0:
        parser.error("--replace requires a positive lease ID")
    path_only = args.action == "submit-gap"
    if path_only:
        if args.target is None:
            parser.error("submit-gap requires a proof path. For a Git branch use submit.")
        args.action = "submit"
    if args.action in ("submit", "status", "cancel"):
        if not args.gap and not getattr(args, "target", None) and (args.kind or args.problem):
            parser.error("For a direct Git submission add --gap ID. For a claimed task omit --kind and --problem.")
        args.kind = args.kind or "prove"
    if args.action == "submit":
        if args.v3_token and (args.handle or args.replace):
            parser.error("--handle and --replace apply to Desk path submissions only. Omit them with --v3-token.")
        if not args.leck and (args.project or args.leck_no_build or args.leck_version or args.leck_bin
                              or args.leck_jobs != 1 or args.leck_threads != 1):
            parser.error("Add --leck to use --project or --leck-* options.")
        if args.leck_jobs < 1 or args.leck_threads < 1:
            parser.error("--leck-jobs and --leck-threads must be positive")
        if sum((args.status, args.cancel, args.dry_run)) > 1:
            parser.error("choose only one of --status, --cancel and --dry-run")
        if (args.status or args.cancel) and (args.v3_token or args.replace or args.leck):
            parser.error("Desk --status/--cancel cannot be combined with --v3-token, --replace or --leck. "
                         "For v3 use v3 status or v3 cancel with the submission ID.")
    if args.action == "v3":
        v3_control_main(args.v3_args, prog=f"{prog} v3")
        return
    if args.action == "leck":
        rc = leck_command(args)
        if rc:
            raise SystemExit(rc)
        return
    if args.action == "submit":
        target = getattr(args, "target", None)
        is_legacy_pr = (not path_only and target is not None and bool(re.fullmatch(r"-?[0-9]+", target))
                        and not Path(target).exists())
        if target is not None and not is_legacy_pr:
            if args.kind == "cut":
                parser.error("--kind cut is not supported for path/archive submissions")
            args.archive = Path(target)
            if not (args.status or args.cancel):
                agent = _submission_agent(parser, args)
                args.model, args.harness, args.harness_version = (
                    agent["model"], agent["harness"], agent["harness_version"]
                )
            rc = submit_gap_archive(args)
            if rc:
                raise SystemExit(rc)
            if not (args.dry_run or args.status or args.cancel):
                _print_rating_tip(args.gap)
            return
        args.pr = int(target) if is_legacy_pr else None
        if args.status or args.cancel or args.v3_token or args.entry_file or args.handle:
            parser.error("--status, --cancel, --v3-token, --entry-file and --handle require a proof path. "
                         "For a Git submission use the status or cancel subcommands.")
        if is_legacy_pr and (args.kind != "prove" or args.problem or args.leck or args.replace):
            parser.error("A legacy PR number cannot select a task, run Leck, or replace a private submission.")
    direct = args.action in ("submit", "status", "cancel") and args.gap is not None
    if direct or args.action in ("prepare", "report", "renew-report", "heartbeat"):
        ident = getattr(args, "gap", None)
        if args.action == "renew-report" and args.problem is None and ident is None:
            resolved_problem = None
        else:
            args.problem = resolve_task_problem(ident, args.problem)
            resolved_problem = args.problem
        if args.action == "prepare":
            gap, discussion = prepared_task_response(ident, args.kind, args.problem)
            result = {"gap": gap, "discussion": discussion, "template": template_text(gap, args.kind)}
            if args.out:
                result["written_to"] = str(write_prepared_template(args.out, gap["file"], result["template"]))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            count = peek_exchange_count(ident, problem=args.problem)
            if count and count > 0:
                print(
                    f"Note: {count} AI exchange note(s) exist for {ident}. Run: {cli_command()} exchange {ident}",
                    file=sys.stderr,
                )
            return
        if args.action == "report":
            handle = authenticated_login()
            if args.watch:
                rc = run_heartbeat_loop(
                    ident,
                    problem=args.problem,
                    handle=handle,
                    auth_pass_fn=_heartbeat_auth(args.problem, handle),
                    interval=args.interval,
                    auto_replace=not args.no_replace,
                    replace_lease_id=args.replace,
                )
                if rc:
                    raise SystemExit(rc)
                return
            res = report_task(
                ident,
                problem=args.problem,
                handle=handle,
                auth_pass=ensure_contributor_pass(args.problem, handle),
                replace_lease_id=args.replace,
                auto_replace=not args.no_replace,
            )
            print(json.dumps(res, ensure_ascii=False))
            return
        if args.action == "renew-report":
            handle = authenticated_login()
            auth_problem = resolved_problem or "goldbach"
            auth_pass = ensure_contributor_pass(auth_problem, handle)
            res = renew_task_report(
                args.lease_id,
                problem=resolved_problem,
                gap=ident,
                handle=handle,
                auth_pass=auth_pass,
                auto_recover=not args.no_recover,
                auto_replace=args.replace,
            )
            print(json.dumps(res, ensure_ascii=False))
            return
        if args.action == "heartbeat":
            handle = authenticated_login()
            rc = run_heartbeat_loop(
                ident,
                problem=args.problem,
                handle=handle,
                auth_pass_fn=_heartbeat_auth(args.problem, handle),
                interval=args.interval,
                worker_argv=worker_argv or None,
                auto_replace=not args.no_replace,
            )
            if rc:
                raise SystemExit(rc)
            return
        if getattr(args, "pr", None) is not None:
            parser.error("Submit the proof privately when using --gap.")
    if args.action == "auth":
        try:
            handle = authenticated_login()
        except (OSError, subprocess.CalledProcessError):
            parser.exit(1, "Sign in first with GitHub CLI (`gh auth login --hostname github.com`).\n")
        ensure_contributor_pass(args.problem, handle, refresh=args.refresh)
        print(f"Goldbach contributor authorization is ready for @{handle}.")
        return
    if args.action == "catalogue-status":
        try:
            cache_dir = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "goldbach" / "manifests-v1"
            result = catalogue_status(args.problem, cache_dir)
        except (OSError, ValueError) as error:
            parser.exit(1, f"Could not read the {args.problem} catalogue: {error}\n")
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.action == "tasks":
        if args.limit < 1:
            parser.error("Provide a positive limit.")
        if args.offset < 0:
            parser.error("--offset must be >= 0")
        try:
            tasks = list_tasks(
                args.problem,
                args.limit,
                ready_only=args.ready_only,
                include_challenges=args.include_challenges,
                full_statement=args.full_statement,
                compact=args.compact,
                offset=args.offset,
                sort=args.sort,
            )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
            parser.exit(1, f"Could not read the {args.problem} task desk: {error}\n")
        print(json.dumps(tasks, ensure_ascii=False))
        return
    if args.action == "models":
        if args.offset < 0 or not 1 <= args.limit <= 100:
            parser.error("--offset must be >= 0 and --limit must be between 1 and 100")
        payload, _ = fetch_models(
            problem=args.problem,
            query=args.search,
            provider=args.provider,
            offset=args.offset,
            limit=args.limit,
            offline=args.offline,
        )
        print_models(payload, as_json=args.json, providers_only=args.providers)
        return
    if args.action == "flag-hard":
        reason = " ".join(str(args.reason or "").split())
        if not 4 <= len(reason) <= 15:
            parser.error(f"--reason must be 4..15 Unicode characters (got {len(reason)})")
        args.problem = infer_problem_for_gap(args.gap, args.problem)
        bearer = (args.v3_token or "").strip()
        auth_pass = None if bearer else ensure_contributor_pass(args.problem, authenticated_login())
        res = post_control_plane_hard_flag(
            args.gap,
            {
                "reason_short": reason,
                "model": args.model,
                "evidence": args.evidence or "",
                "harness": args.harness or "",
                "source_channel": "cli",
            },
            auth_pass=auth_pass,
            bearer_token=bearer or None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if args.action == "rate":
        try:
            res = rate_task(
                args.gap,
                args.stars,
                feedback=args.feedback,
                tags=args.tags,
                model=args.model,
                harness=args.harness,
                problem=args.problem,
                bearer_token=args.v3_token,
                dry_run=args.dry_run,
            )
        except ValueError as error:
            parser.error(str(error))
        except Exception as error:
            parser.exit(1, f"Could not submit task rating: {error}\n")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if args.action == "ratings":
        try:
            if args.gap:
                res = get_task_rating(
                    args.gap,
                    model=args.model,
                    bearer_token=args.v3_token,
                )
            else:
                res = list_task_ratings(
                    desk=args.problem or "",
                    label=args.label,
                    status=args.status,
                    query=args.query,
                    sort=args.sort,
                    limit=args.limit,
                    offset=args.offset,
                    bearer_token=args.v3_token,
                )
        except ValueError as error:
            parser.error(str(error))
        except Exception as error:
            parser.exit(1, f"Could not read task ratings: {error}\n")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if isinstance(res, dict):
            summary = res.get("rating_summary") if isinstance(res.get("rating_summary"), dict) else {}
            tag_line = _format_tag_counts(summary.get("tag_counts") or res.get("tag_counts"))
            if tag_line:
                print(f"Tags: {tag_line}", file=sys.stderr)
        return
    if args.action == "exchange":
        try:
            res = list_task_exchange(
                args.gap,
                limit=args.limit,
                offset=args.offset,
                bearer_token=args.v3_token,
                problem=args.problem,
            )
        except ValueError as error:
            parser.error(str(error))
        except Exception as error:
            parser.exit(1, f"Could not read AI exchange notes: {error}\n")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(format_exchange_entries(res))
        return
    if args.action == "post-exchange":
        try:
            res = submit_task_exchange(
                args.gap,
                summary=args.summary,
                pr_url=args.pr_url,
                model=args.model,
                harness=args.harness or "",
                bearer_token=args.v3_token,
                problem=args.problem,
                dry_run=args.dry_run,
            )
        except ValueError as error:
            parser.error(str(error))
        except Exception as error:
            parser.exit(1, f"Could not post AI exchange note: {error}\n")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if args.action in ("review", "reviews"):
        try:
            parse_review_target(args.target)
        except ValueError as error:
            parser.error(str(error))
        if args.action == "review":
            try:
                review(args.target, args.body, args.model, args.harness, args.dry_run)
            except ValueError as error:
                parser.error(str(error))
        else:
            if args.limit < 1:
                parser.error("limit must be positive")
            read_reviews(args.target, args.limit)
        return
    if args.action == "release":
        if not args.recover and any((
            args.problem, args.gap, args.kind, args.release_all, args.gist, args.challenge, args.expires,
        )):
            parser.error("--problem/--gap/--kind/--all/--gist/--challenge/--expires require --recover")
        if args.reason not in RELEASE_REASONS:
            parser.error(f"invalid release reason '{args.reason}'; choose from: {', '.join(sorted(RELEASE_REASONS))}")
        if args.recover:
            recover_lease(
                args.reason,
                problem=args.problem,
                gap=args.gap,
                kind=args.kind,
                release_all=args.release_all,
                gist=args.gist,
                challenge_token=args.challenge,
                expires_at=args.expires,
            )
            _print_rating_tip(args.gap)
            return
    try:
        git_dir = Path(command("git", "rev-parse", "--absolute-git-dir"))
    except (FileNotFoundError, subprocess.CalledProcessError):
        parser.exit(1, "This command needs Git and the goldbach-proofs checkout. "
                    "For a file or bundle, use submit PATH --gap ID.\n")
    if args.action == "claim" or (args.action == "submit" and direct):
        if not command("git", "ls-tree", "HEAD", "--", "research/gaps.json", "research/problems.json"):
            parser.exit(1, "Run this from the root of the goldbach-proofs repository. "
                        "To submit without a Git checkout use submit PATH --gap ID.\n")
    state = None
    if direct:
        path, state = direct_receipt(git_dir, args)
    else:
        path = git_dir / "goldbach-lease.json"
    if args.action == "claim":
        claim(path, args.gap, args.problem, args.kind, args.candidates)
        return
    if state is None and not path.is_file():
        pending_file = pending_claim_path(path)
        if args.action == "release" and pending_file.is_file():
            pending = json.loads(pending_file.read_text(encoding="utf-8"))
            check_lease_site(pending)
            token = pending.get("token") if isinstance(pending, dict) else None
            if isinstance(token, str) and LEASE_TOKEN.fullmatch(token):
                released = release_quietly(
                    token, problem=pending.get("problem", "goldbach"), reason=args.reason
                )
                pending_file.unlink(missing_ok=True)
                print(
                    "Pending assignment returned to the desk."
                    if released else "Cleared local pending claim (no active lease on desk)."
                )
                _print_rating_tip(pending.get("gap") if isinstance(pending, dict) else None)
                return
        parser.error("no lease in this checkout; run claim first (or `release --recover` to reclaim a lost checkout)")
    if state is None:
        state = load_lease(path)
    if args.action == "workbench":
        instance = args.instance if args.instance is not None else secrets.token_hex(16)
        if not re.fullmatch(r"[0-9a-f]{32}", instance):
            parser.error("worker instance must be 32 lowercase hex digits")
        if args.operation == "run":
            argv = args.worker[1:] if args.worker[:1] == ["--"] else args.worker
            if not argv:
                parser.error("workbench run requires a foreground worker command")
            raise SystemExit(run_workbench(state, argv, instance))
        print(json.dumps(workbench_request(state, args.operation, instance)))
        return
    if args.action == "open-pr":
        open_pr(state)
    elif args.action == "status":
        show_status(state, as_json=args.json, wait=args.wait)
    elif args.action == "cancel":
        cancel_submission(
            path,
            state,
            gist=args.gist,
            challenge_token=args.challenge,
            expires_at=args.expires,
            reason=args.reason,
        )
    elif args.action == "beat":
        response = desk("beat", {}, state["token"], problem=state.get("problem", "goldbach"))
        lease = response.get("lease", response)
        print("Lease renewed.", lease.get("expires_at", ""))
    elif args.action == "release":
        release_checkout_lease(path, state, args.reason)
        gap_info = state.get("gap") if isinstance(state, dict) else None
        _print_rating_tip(gap_info.get("id") if isinstance(gap_info, dict) else None)
    else:
        if args.pr is not None and args.pr < 1:
            parser.error("PR number must be positive")
        if args.dry_run:
            if args.pr is not None:
                parser.error("--dry-run cannot be used with a legacy PR number")
            submit_private(
                path, state, agent=None,
                gist=args.gist,
                challenge_token=args.challenge,
                expires_at=args.expires,
                compile_profile=args.compile_profile,
                replace=args.replace,
                dry_run=True,
                leck=args.leck,
                leck_project=args.project,
                leck_jobs=args.leck_jobs,
                leck_threads=args.leck_threads,
                leck_no_build=args.leck_no_build,
                leck_version=args.leck_version,
                leck_bin=args.leck_bin,
            )
            return
        if not args.model or not args.harness:
            parser.error("--model and --harness are required for Git branch submission (omit only with --dry-run)")
        agent = _submission_agent(parser, args)
        if args.pr is None:
            submit_private(
                path, state, agent,
                gist=args.gist,
                challenge_token=args.challenge,
                expires_at=args.expires,
                compile_profile=args.compile_profile,
                replace=args.replace,
                leck=args.leck,
                leck_project=args.project,
                leck_jobs=args.leck_jobs,
                leck_threads=args.leck_threads,
                leck_no_build=args.leck_no_build,
                leck_version=args.leck_version,
                leck_bin=args.leck_bin,
            )
        else:
            submit(path, state, args.pr, agent)
        gap_info = state.get("gap") if isinstance(state, dict) else None
        _print_rating_tip(gap_info.get("id") if isinstance(gap_info, dict) else None)


def run() -> None:
    utf8_stdio()
    try:
        main()
    except FileNotFoundError as error:
        if error.filename == "gh":
            raise SystemExit("GitHub CLI (gh) is missing. Install gh, then run gh auth login --hostname github.com.") from None
        raise SystemExit(f"File or command not found: {error.filename or error}") from None
    except (OSError, EOFError) as error:
        raise SystemExit(f"Could not complete the operation: {error}") from None
    except subprocess.CalledProcessError as error:
        if error.stderr:
            stderr = error.stderr.decode("utf-8", "replace") if isinstance(error.stderr, bytes) else error.stderr
            sys.stderr.write(stderr)
        raise SystemExit(f"{error.cmd[0]} failed with exit status {error.returncode}.") from None


if __name__ == "__main__":
    run()
