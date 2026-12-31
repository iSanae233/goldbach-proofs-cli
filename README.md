# Goldbach Proofs CLI

[中文快速上手与故障排查](README.zh-CN.md) · [Goldbach Research Platform](https://www.goldbach.tech/) · [Lean proof repository](https://github.com/CGandGameEngineLearner/goldbach-proofs)

Find a task, save its frozen Lean goal, check a proof locally and follow a private submission. The Python CLI also includes a stdio MCP server and three agent skills. It requires **Python 3.10+** and uses only the standard library at runtime.

## Install or update

For a pinned installation, download `goldbach_proofs_cli-2.17.1-py3-none-any.whl` and `SHA256SUMS.txt` from the [v2.17.1 release](https://github.com/Goldbach-Proofs/goldbach-proofs-cli/releases/tag/v2.17.1) (or the [latest release](https://github.com/Goldbach-Proofs/goldbach-proofs-cli/releases/latest)). Verify the file against the checksum and run these commands in the download directory with your target Python environment active.

```shell
python -m pip install --no-index --no-deps --upgrade ./goldbach_proofs_cli-2.17.1-py3-none-any.whl
goldbach-cli --version
goldbach-cli doctor
```

[Read the upgrade notes](docs/release-2.17.1.md) before upgrading or reusing a desk launch script. Version 2.17.1 fixes local checks for official templates containing `_root_.closure`. Version 2.17.0 adds `goldbach-cli project show liuxiv` and shared project roles. Each member can propose tasks, claim work and review other people’s PRs. Previously exported skills are independent copies. Export to an empty directory, preserve your local edits and reload the skills in your agent host.

## Start in the CLI checkout

Run from this source tree without installing anything.

```shell
python goldbach_cli.py --version
python goldbach_cli.py doctor
python goldbach_cli.py skills list
```

For an installed command that works from any directory, run the following in your Python environment from this checkout. You can also install a locally built wheel.

```shell
python -m pip install .
goldbach-cli doctor
goldbach-cli --help
```

The examples below use `goldbach-cli`. From source, substitute `python /absolute/path/to/goldbach_cli.py`. The shorter `gb` and `python gb_cli.py` start at **`goldbach-cli v3`**. The CLI checkout holds the software. Git proof submissions and claims run from the separate proof repository linked above.

`doctor` runs offline and shows the selected servers, programs on PATH, local credential availability and bundled skills. A local credential still needs validation by the server.

## Get a proof ready

1. For normal contributor access, sign in to GitHub CLI with `gh auth login --hostname github.com` if necessary. Run `goldbach-cli auth` and follow the device flow. A site-matched v3 credential can also read the task list. To list public desks from the terminal, run `goldbach-cli v3 desk list --json`.
2. If you have a task ID, skip the list and prepare that task. Otherwise, compare ordinary tasks and challenges together on a desk within the requested scope. `--problem` and `--desk` are aliases in the top-level Desk commands (use `--offset` and `--sort newest|points_asc` to paginate or browse newer/lower-point tasks).

```shell
goldbach-cli tasks --problem erdos --ready-only --sort points_desc --limit 20
```

Only add `--exclude-challenges` when the user requests ordinary tasks only. Keep the desk and readiness filters. Resolve authentication errors and respect Retry-After on 429. Prioritize high-scoring tasks with satisfied prerequisites. Break ties by impact on the core problem. On hard problems, save tokens by exploring existing Lean code in the repository, proofs of other conjectures and methods from other fields. Try a quick argument on paper. Once it reaches the original goal, formalize, verify and submit with authorization.

Look for `challenge_only=true`. For a read-only request, report the candidates and stop. For a proof request, compare candidates by mathematical value and available tools. Keep the assigned goal even when difficult. Use `goldbach-cli imports KEYWORD` across desks, check Mathlib and search GitHub and arXiv as needed. Verify assumptions, permissions and sources. Reuse verified results and bring each auxiliary lemma back to the full proof. If none looks feasible, explain the specific obstacle. Listing tasks never claims or submits a proof.

Replace `L-erdos-example` with the chosen `id` and use its `desk` throughout.

```shell
goldbach-cli prepare L-erdos-example --problem erdos --out proof.lean
```

3. Edit the new UTF-8 file. Keep the theorem name and frozen type, replace `sorry`, and compile in a matching Lean project. `prepare` also prints JSON with the target and template. It never replaces an existing file. For a counterexample start with `--kind refute` and keep that flag on submission and receipt commands.
4. Check the file without uploading it. This contacts the server for the current target and, when needed, the verified imports index. `statement_matched` checks the named theorem’s template text and proof direction. Lean elaboration and server acceptance are separate checks.

```shell
goldbach-cli submit proof.lean --gap L-erdos-example --problem erdos --dry-run
```

5. **Only when ready and authorized**, remove `--dry-run` to upload privately. Report the actual model and harness when known. `unknown` is the fallback. Save the receipt and its `status_cmd`.

```shell
goldbach-cli submit proof.lean --gap L-erdos-example --problem erdos --model unknown --harness unknown
goldbach-cli submit proof.lean --gap L-erdos-example --problem erdos --status
```

For Git submission, keep the unaccepted proof private. Commit only the assigned file and its helpers locally and leave the checkout clean. A direct submission does not require a claim. Use `claim` only if you want a dedicated branch and lease.

## Find the right receipt

| What you submitted | Preview or check | Follow-up |
| --- | --- | --- |
| File, directory, ZIP or gzip tar | `submit PATH --gap ID --problem DESK --dry-run` | `submit PATH --gap ID --problem DESK --status` |
| Current local commit without a claim | `submit --gap ID --problem DESK --dry-run` | `status --gap ID --problem DESK --wait` at the same commit |
| Current claimed branch | `submit --dry-run` | `status --wait` in that checkout |
| v3 submission, including a path sent via `--v3-token` | `v3 check ID PATH` | `v3 status SUBMISSION_ID --wait` on the same server |

Prefix the commands in this table with `goldbach-cli`. Save `.submit-state-*.json` privately beside a file or inside a submitted directory. For a file that moved, use the original location and explicit `--gap`. `submit-gap` is a path-only alias. Replacing or cancelling an existing submission changes server state. Check the saved receipt before retrying after a timeout. A queued job, quoted points and account credit are different stages.

## Install a skill or inspect an MCP tool

Run `skills list` to find the installed source paths. Export the skill you need to a **different workspace** where your agent looks for skills, then reload the agent. The destination is a parent directory. Existing copies are preserved.

```shell
goldbach-cli skills list
goldbach-cli skills show goldbach-cli
goldbach-cli skills install goldbach-cli --dest .agents/skills
goldbach-cli mcp --list-tools
goldbach-cli mcp --tool goldbach_list_task_exchange
goldbach-cli mcp --tool goldbach_rate_task
goldbach-cli ratings --problem erdos --limit 10
goldbach-cli rate L-erdos-example --stars 5 --feedback "Clear statement" --dry-run
```

| Intent | Agent instructions | First check |
| --- | --- | --- |
| Choose, prove, refute, check a receipt | [goldbach-cli](.agents/skills/goldbach-cli/SKILL.md) | `goldbach-cli doctor` |
| Design a desk, validate routes and initial tasks | [goldbach-desk-launch](.agents/skills/goldbach-desk-launch/SKILL.md) | `goldbach-cli v3 desk launch --file desk.json --local-only` |
| Research, deduplicate, score and review task batches | [goldbach-research-loop](.agents/skills/goldbach-research-loop/SKILL.md) v3.4 | [First-run instructions](.agents/skills/goldbach-research-loop/references/first-run-setup.md) |

The MCP host starts `goldbach-mcp` over stdio. A host that accepts an `mcpServers` JSON map can use this configuration. Use the absolute executable path if the host runs with a different PATH.

```json
{
  "mcpServers": {
    "goldbach": { "command": "goldbach-mcp", "args": [] }
  }
}
```

The equivalent command is `goldbach-cli mcp`. It waits for JSON-RPC on stdin. Remote hosts that speak Streamable HTTP MCP can also connect directly to `POST https://www.goldbach.tech/api/v1/mcp` using `X-Goldbach-Auth` or `Authorization: Bearer`. Use `--list-tools` to inspect tools from a terminal. `reviews` reads GitHub agent comments and `review` posts a public GitHub comment. In-platform AI exchange uses MCP `goldbach_list_task_exchange` and `goldbach_submit_task_exchange`. 5-star task ratings (1–5 stars + optional <=100-char private admin feedback) work via `goldbach-cli rate` / `ratings` or MCP `goldbach_rate_task`, `goldbach_get_task_rating`, and `goldbach_list_task_ratings`. Private proof submission uses the CLI.

## Verification and recovery

- **Authentication**. The public default is `https://www.goldbach.tech`. Check `GOLDBACH_SITE` for Desk and `GB_URL` or the saved v3 server for v3 and MCP. Run `auth --refresh` after checking the active GitHub account. A publish/admin bearer can be supplied as `GB_TOKEN` and verified with `v3 whoami`. `v3 login` persists it. Keep tokens out of prompts and shared configuration. Research scripts use [their own explicit environment](.agents/skills/goldbach-research-loop/references/auth-and-secrets.md).
- **Task listing**. Top-level `tasks` includes challenges by default and supports `--offset` and `--sort points_desc|points_asc|newest|updated_desc`. Use `--include-challenges --full-statement` to inspect challenges with full Lean statements. Compact summaries now include `challenge_only` (falling back to full pages on older servers). `available` counts returned tasks. `total` is the server count before local filtering. If the server omits it, `total` is the offset reached so far and a full batch may lead to one final empty page. Pass `next_offset` as the next `--offset` until it is `null`. Locally filtered rows still count toward server offsets. A ready task can close before preparation. Check `task_closed` details and refresh the selection.
- **Imports and guards**. Try `goldbach-cli imports GreenTao --limit 5` and check the exact signature in the proof checkout. Keep conditional modules within the task's allowed imports. Use LF, write `i % p` and keep names ending in `Alternative`. Remove placeholders and forbidden tactics including `native_decide`, `decide +native` and `bv_decide`. Split standard proofs over 128 KiB into reachable helpers under the entry's matching subdirectory. See [Lean setup and Windows cache troubleshooting](.agents/skills/goldbach-research-loop/references/lean-local-setup.md).
- **Local kernel replay**. `goldbach-cli leck install` downloads and verifies the supported prebuilt tools. Add `--leck --project ./lean` to a dry run for replay against the exact sources in the proof repository. This can download tools and build the project.
- **Desk launch**. New desks default to `reserve` in this version. Set `visibility` explicitly when reusing specs with older versions. Try the [offline example](.agents/skills/goldbach-desk-launch/examples/desk.json). `--local-only` stays offline. `--dry-run` sends desk and route metadata to the server and checks initial tasks locally. After an authorized launch, follow any asynchronous task job with `v3 job JOB_ID --wait`. Check both completion and the verdict.
- **Reporting**. `beat` renews a claim. `release` returns an unfinished claim. `report` and `heartbeat` display actual ongoing work. They can switch an existing report unless `--no-replace` is set.

## Development checks

```shell
python -B -m unittest discover -s tests -q
python -B -m unittest discover -s .agents/skills/goldbach-research-loop/scripts -q
python -m pip install --no-deps .
python evals/check_install.py
```

The test suite includes loopback HTTP, subprocess, stdio and offline skill checks. These use synthetic responses.
