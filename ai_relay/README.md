# AI Relay — Operator Runbook

A local, fail-closed bridge that lets **Claude Code** (the implementer) hand a
change off to an **OpenAI** reviewer and get back a structured GREEN / YELLOW /
RED verdict — without ever touching the trading runtime.

This runbook explains how to run the relay safely. It is operator documentation
only; it changes no trading, config, risk, order, broker, live, account-mode, or
readiness behaviour.

---

## What the relay is (and is not)

- **Claude Code stays the implementer.** It writes the local changes. The relay
  never lets a model edit the repo.
- **OpenAI is only a reviewer.** It receives a read-only packet and replies with
  a verdict and concise next action. It is reached **only** through
  `ai_relay/openai_review.py`, and **only** in real (non-dry-run) mode.
- **Anthropic is never called by the relay.** No Anthropic API key is read or
  required by any relay component.

### Claude Code Pro vs. Anthropic API vs. OpenAI API — three separate things

The Claude Code CLI you are using runs under your **Claude Code Pro
subscription**. That is **separate** from **Anthropic API** billing: the relay
does **not** use the Anthropic API at all — it makes no Anthropic calls and reads
no Anthropic key.

Your **Claude Code Pro subscription is also separate from OpenAI API billing.**
The only paid external call the relay can make is to **OpenAI**, and only when you
run the pipeline with the explicit `--real` flag (see below). Your Pro plan does
**not** cover that OpenAI usage; `--real` spends your OpenAI API credit.

---

## Components and intended workflow

The relay is a chain of small local tools. Each writes exactly one output under
`ai_relay/tasks/` (a gitignored runtime directory).

1. **Claude Code implements** the local changes in the working tree.
2. **`verifier_summary.py`** runs the local checks (`verify_*.py` +
   `run_analysis.py`) and writes a PASS/FAIL summary
   → `ai_relay/tasks/verifier_summary.md`.
3. **`review_packet.py`** assembles a read-only packet (git status / diff /
   recent commits + the verifier summary)
   → `ai_relay/tasks/review_packet.md`.
4. **`openai_review.py`** optionally sends that packet to OpenAI and writes the
   reviewer's structured reply
   → `ai_relay/tasks/chatgpt_review.md`.
5. **`relay_consumer.py`** classifies the review locally with the escalation
   policy and writes the action summary
   → `ai_relay/tasks/relay_action_summary.md`.
6. **`claude_next_prompt.py`** turns the action summary into a
   verdict-appropriate next-action prompt for Claude Code
   → `ai_relay/tasks/claude_next_prompt.md`. GREEN → continue the next smallest
   GREEN task only; YELLOW → stop and ask the user; RED or an unreadable summary
   → hard stop. It reads only local files (no network, no API keys).
7. **`relay_pipeline.py`** runs the whole sequence (steps 2→6) in order — ending
   with the Claude next-prompt — and writes a final status
   → `ai_relay/tasks/relay_pipeline_status.md`. If any step fails (including the
   next-prompt step) the pipeline stops fail-closed. You can also run
   `claude_next_prompt.py` standalone to regenerate the prompt from an existing
   action summary.

You normally just run the pipeline; the individual scripts exist for debugging a
single step.

---

## Commands

> **Cost-safe by default.** A bare `python ai_relay/relay_pipeline.py` is a
> **free DRY-RUN** — it makes no OpenAI call. A real, billed OpenAI review
> happens **only** when you pass the explicit `--real` flag **and** confirm it by
> typing exactly `REAL` at the prompt. Passing both `--real` and `--dry-run` is
> rejected (fail-closed) so intent is never ambiguous.

### Default / dry run (no API key, no network, free)

```
python ai_relay/relay_pipeline.py
python ai_relay/relay_pipeline.py --dry-run   # same thing, explicit
```

This is the default. No OpenAI call is made; the review step returns a canned,
benign reply. Use it to confirm the chain works before spending any API credit.
The terminal banner and `relay_pipeline_status.md` both say **DRY-RUN**.

### Real OpenAI review (uses OpenAI API credit)

```
python ai_relay/relay_pipeline.py --real
```

The `--real` flag **calls the OpenAI API and consumes OpenAI API credit**. It
requires `OPENAI_API_KEY` to be present in the environment and fails closed if it
is missing. It still never calls Anthropic. The terminal banner and
`relay_pipeline_status.md` both say **REAL**.

**Explicit confirmation is required.** Before any OpenAI call, `--real` prompts:

```
About to make a BILLED OpenAI API call. Type REAL (all caps) to confirm:
```

You must type exactly `REAL`. Any other answer, an empty answer, or a
non-interactive stdin **fails closed before any OpenAI call is made** — so a
stray `--real` in a script or pipe can never silently spend credit.

For deliberate non-interactive billed runs (e.g. automation), use the explicit
override:

```
python ai_relay/relay_pipeline.py --yes-real     # BILLED: skips the prompt, implies --real
```

`--yes-real` is itself the confirmation; it is **billed** and must be passed
intentionally. The free dry-run default and `--dry-run` never prompt.

You can run a single step directly, e.g.:

```
python ai_relay/verifier_summary.py
python ai_relay/review_packet.py
python ai_relay/openai_review.py --dry-run      # or without --dry-run for real
python ai_relay/relay_consumer.py
```

### Inspecting outputs (read-only)

`relay_operator.py` is a strictly **read-only** inspector — it makes no model
calls, uses no network, reads no API keys, and never writes, creates, or deletes
any file (it never touches `STOP.lock`).

```
python ai_relay/relay_operator.py status         # STOP.lock + task file presence + latest pipeline status
python ai_relay/relay_operator.py show-next       # print claude_next_prompt.md
python ai_relay/relay_operator.py show-review     # print chatgpt_review.md
python ai_relay/relay_operator.py show-packet     # print review_packet.md
python ai_relay/relay_operator.py show-action     # print relay_action_summary.md
python ai_relay/relay_operator.py show-pipeline   # print relay_pipeline_status.md
python ai_relay/relay_operator.py show-release    # print release_report.md
```

Each `show-*` command fails closed (non-zero exit) if its file is missing.

### Release report (read-only)

`release_report.py` writes a one-page snapshot of the subsystem state before a
push or handoff → `ai_relay/tasks/release_report.md`. It reads local read-only
git (status / log / ls-files) plus the relay task files and reports STOP.lock
state, the verifier summary verdict, the latest pipeline status, recent commits,
the tracked relay components, and a **push-ready: yes / no / unknown** field.

```
python ai_relay/release_report.py
```

The push-ready field is **informational only** — it never triggers a push, and
missing optional inputs are shown explicitly rather than hidden. No model calls,
no network, no API keys.

### Bounded loop (surface the next prompt)

`relay_loop.py` is a thin, **hard-capped** driver: it runs the pipeline (via a
direct function call — no shell) and, after each successful run, prints the
generated Claude next-action prompt copy-ready.

```
python ai_relay/relay_loop.py                      # default DRY-RUN, 1 iteration
python ai_relay/relay_loop.py --max-iterations 3   # DRY-RUN, up to the hard cap (3)
python ai_relay/relay_loop.py --real               # billed; prompts to type REAL per iteration
```

It defaults to DRY-RUN and delegates the `--real` / `--yes-real` confirmation to
the pipeline unchanged. Iterations are capped at **3** (a larger value is clamped,
`< 1` fails closed), so it can never run indefinitely. It **stops fail-closed**
(non-zero) if the pipeline fails, if the next prompt is missing/empty, or if the
prompt is anything other than an explicit GREEN/PROCEED continue-prompt
(HOLD/ESCALATE/hard-stop). It only prints — it never runs Claude Code commands,
edits files, or pushes.

### Autonomous runner (actually drives Claude Code)

`autonomous_runner.py` is the real automation step: it feeds the generated next
prompt **back into the Claude Code CLI non-interactively**, then re-evaluates the
repo, so you no longer copy/paste Claude ↔ ChatGPT by hand.

```
python ai_relay/autonomous_runner.py                     # DRY-RUN review, 1 iteration
python ai_relay/autonomous_runner.py --max-iterations 3  # up to the hard cap (3)
python ai_relay/autonomous_runner.py --real-review       # billed relay review (maps to --yes-real)
python ai_relay/autonomous_runner.py --claude-cmd claude.cmd   # pin the Claude CLI explicitly
python ai_relay/autonomous_runner.py --claude-permission-mode plan   # let Claude plan, make no edits
python ai_relay/autonomous_runner.py --allow-claude-api-env           # keep ANTHROPIC_* API auth (opt-in)
```

**Windows-safe Claude CLI resolution.** The runner launches Claude with
`shell=False`, so it needs a directly-executable command — not the bare `claude`
shim or a `claude.ps1`. The command is resolved with this precedence:

1. `--claude-cmd <path-or-command>`
2. the `AI_RELAY_CLAUDE_CMD` environment variable
3. on Windows, the first existing of `claude.cmd` → `claude.exe` → `claude.bat`
   → `claude` (a `.ps1` shim is **never** auto-selected)
4. the default `claude`

A configured-but-missing command (via `--claude-cmd` or `AI_RELAY_CLAUDE_CMD`)
**fails closed with the exact attempted command/path**. A resolved command whose
`--help` exposes no non-interactive mode also fails closed (capability detection
is never bypassed). If you must use a `.ps1`, pass it explicitly via
`--claude-cmd`.

Per iteration it: checks the tree is clean and `STOP.lock` is absent → reads
`claude_next_prompt.md` → feeds it to Claude Code
(`claude --print/--prompt/-p --permission-mode <mode>`) → **confirms Claude
actually changed the repo** → runs all `verify_*.py`, `run_analysis.py`, the relay
pipeline, and `relay_operator show-next` → then acts on the verdict.

**Edit-capable permission mode.** Claude is invoked with a safe, edit-capable
permission mode so it can modify the repo non-interactively. The default is
`acceptEdits`; `--claude-permission-mode` accepts only `acceptEdits`, `default`,
or `plan` (any other value fails closed), and a permission-skipping mode is never
used. `plan` lets Claude plan without editing — which then trips the no-op guard
below.

**Subscription auth, not API credit.** The Claude Code CLI runs under your Claude
subscription/session — *not* the Anthropic API. If an Anthropic API key leaks into
the child process, Claude routes to API-credit billing and fails with `Credit
balance is too low`. To prevent that, the runner builds a sanitized child
environment that **strips the Anthropic API-auth variables (`ANTHROPIC_*` — the
API key, the auth token, and the base URL)** from the Claude subprocess by default
(only the *names* of any stripped vars are logged — never a value). Pass
`--allow-claude-api-env` to keep them if you deliberately want Claude to use API
auth. Only the Claude child env is sanitized; the relay pipeline still sees the
full environment (so a real review can use `OPENAI_API_KEY`).

**No-op guard (no false GREEN).** A clean Claude exit is not enough. The runner
snapshots git state before and after the Claude run; if Claude exits 0 but made
**no working-tree change and no new local commit**, the run is a false success and
**fails closed** with `Claude run completed but made no changes` — the relay
pipeline's GREEN verdict is never accepted on a no-op. The verifiers, analysis,
and pipeline run **only after** a real change. Claude's full stdout/stderr are
always written to the gitignored `ai_relay/tasks/claude_last_run_stdout.txt` and
`ai_relay/tasks/claude_last_run_stderr.txt`, and a safe tail is printed on failure.

**Changed-file policy (Claude may only touch what the prompt allows).** Before any
verifier, analysis, or pipeline runs, the runner inspects exactly which files
Claude changed (`git status --short` + `git diff --name-only`, including any new
commit) and enforces the policy declared in `claude_next_prompt.md`:

- an **`Allowed files:`** bullet list — *every* changed file must match an entry
  (exact path, a directory prefix, or a glob), otherwise it **fails closed**;
- an optional **`Forbidden:`** bullet list — any changed file matching it fails
  closed, and **Forbidden always wins** over Allowed;
- with **no `Allowed files:` section**, the runner is conservative: it tolerates
  only relay runtime artifacts under `ai_relay/tasks/` and otherwise fails closed,
  requiring you to add an explicit allow-list.

On a violation it prints the changed files and the reason, **does not run the
verifiers/pipeline**, and **never auto-restores files** — recovery is yours to
decide. This is what stops an over-broad edit (e.g. Claude touching
`PROJECT_STATUS.md`, `README.md`, … when only `BOT_WORK_QUEUE.md` was allowed)
from ever reaching a GREEN/PROCEED verdict.

Safety:

- **Capability-gated:** it inspects `claude --help` and **fails closed if no
  non-interactive mode exists** — it never fakes automation.
- **Bounded:** `--max-iterations` default 1, hard cap 3; never runs indefinitely.
- **Cost-safe:** the review is DRY-RUN by default; `--real-review` is the only
  billed path and maps to the pipeline's explicit `--yes-real` confirmation.
- **Strict subprocess allowlist:** only the Claude non-interactive command, the
  `verify_*.py` scripts, `run_analysis.py`, the `ai_relay` pipeline/operator, and
  read-only `git status`/`diff`/`log`. It runs no arbitrary shell and **never
  runs `git add`/`commit`/`push`** itself (any commit is made by Claude inside
  its own run, per the prompt).
- **Fail-closed** on a dirty/unexpected tree, a present `STOP.lock`, a failed
  verifier/analysis, a missing/empty prompt, a missing Claude CLI, or an
  unsupported non-interactive mode. **YELLOW** stops and asks you; **RED** or a
  `STOP.lock` is a hard stop. It never pushes and never touches trading behaviour.

### Fully automatic daemon (supervises the runner, unattended)

`relay_daemon.py` is the **fully automatic** front end: a thin, bounded
supervisor that runs the **autonomous runner** (above) cycle after cycle without
you re-launching it, sleeping a configurable interval between cycles. It adds the
"daemon" convenience **without removing any guardrail** — each cycle is just a
call to the unchanged `autonomous_runner`, so cost-safety, the changed-file
policy, the no-op guard, and the fail-closed verdict handling all still apply.

```
python ai_relay/relay_daemon.py                       # DRY-RUN, default bounds, no push
python ai_relay/relay_daemon.py --max-cycles 10 --interval 120
python ai_relay/relay_daemon.py --max-runtime 1800    # stop after 30 minutes
python ai_relay/relay_daemon.py --real-review         # billed; per-cycle OpenAI review
python ai_relay/relay_daemon.py --auto-commit             # unattended GREEN local commit (opt-in)
python ai_relay/relay_daemon.py --auto-commit --auto-push --yes-push  # commit + unattended GREEN push
python ai_relay/relay_daemon.py --claude-cmd claude.cmd
```

What the daemon layer adds, and the bounds that keep it supervised (never a
runaway):

- **Cross-cycle loop.** It re-runs the autonomous runner up to `--max-cycles`
  times (default **5**, hard cap **50**; `< 1` fails closed, above the cap is
  clamped). Each cycle's *inner* loop is still the runner's own hard cap of 3
  iterations.
- **Interval.** `--interval` seconds between cycles (default **60**; `< 0` fails
  closed). It sleeps only *between* cycles, never after the last.
- **Wall-clock budget.** `--max-runtime` seconds (default **3600**); a new cycle
  is not started — and an interval is not slept — once the budget is reached.
  `0` disables the budget (the `--max-cycles` cap still bounds the run); `< 0`
  fails closed.
- **Cost-safe.** The review is **DRY-RUN by default**. `--real-review` is the
  only billed path and is passed straight through to the runner (and thence to
  the pipeline's explicit `--yes-real` confirmation). The daemon adds no new
  billed path. `--iterations-per-cycle`, `--claude-cmd`,
  `--claude-permission-mode`, and `--allow-claude-api-env` are likewise passed
  through unchanged.
- **Fail-closed everywhere.** The runner returns `0` only on a GREEN/PROCEED
  cycle; YELLOW/HOLD, RED/ESCALATE, a tripped `STOP.lock`, a failed
  verifier/analysis, a no-op Claude run, or a changed-file-policy violation all
  return non-zero — and the daemon **stops immediately and propagates that
  code**. It also re-checks `STOP.lock` before every cycle and refuses to start
  one while it exists.
- **Stops when there is nothing to do.** Because the runner's no-op guard fails
  closed when Claude makes no change, an exhausted work queue produces a no-op
  cycle → non-zero → the daemon stops. A "finished" daemon stops and asks for a
  human rather than spinning.
- **Opt-in auto-commit.** With `--auto-commit`, after a GREEN/PROCEED cycle the
  daemon re-runs all `verify_*.py`, runs `python run_analysis.py`, runs
  `git diff --check`, refuses protected runtime/config/risk/live/order/broker/
  readiness/secret paths, then creates a local commit with the safe GREEN
  changes. Without `--auto-commit`, it still never commits.
- **Does nothing dangerous itself.** Apart from the opt-in auto-commit and
  opt-in push below, the daemon only reads whether `STOP.lock` exists and sleeps;
  Claude/model work still happens only inside the unchanged runner. It uses no
  model/network/API keys of its own and changes no trading / config / risk /
  order / broker / live / account / readiness behaviour.

#### Unattended GREEN commit/push (opt-in, OFF by default)

By default the daemon **still never commits or pushes**. For a fully unattended
GREEN loop, opt into local commit first, then opt into push:

```
python ai_relay/relay_daemon.py --auto-commit
python ai_relay/relay_daemon.py --auto-commit --auto-push --yes-push
python ai_relay/relay_daemon.py --auto-commit --auto-push --yes-push --push-remote origin --push-branch main
python ai_relay/relay_daemon.py --auto-commit --auto-push --yes-push --allow-sensitive-push   # bypass the GREEN push gate
```

The commit/push path is gated hard:

- **Auto-commit is explicit.** `--auto-commit` is OFF by default. When enabled,
  it runs only after a GREEN/PROCEED cycle, re-runs all verifiers and analysis,
  refuses protected paths, stages only current safe changed files, and creates a
  local commit.
- **Push requires commit + confirmation.** `--auto-push` runs only with both
  `--auto-commit` and the typed `--yes-push`. `--auto-push` without either flag
  **fails closed**, so a stray flag can never start pushing.
- **Committed work only.** The push module pushes only committed work; a dirty
  working tree still fails closed after the daemon's commit gate.
- **GREEN paths only.** Every file in the unpushed commits is re-classified by the
  deterministic `escalation_policy`. If the set is anything worse than **GREEN**
  (production / config / risk / live / order / broker / readiness / secret /
  runtime-artifact paths) it **fails closed**. `--allow-sensitive-push` is the
  only override and must be passed deliberately.
- **Fast-forward only, never force.** It refuses unless the remote ref is an
  ancestor of HEAD, and **never** passes `--force` / `-f` / `--force-with-lease`
  or a `+` refspec (the push module's allowlist rejects those outright). A
  diverged remote fails closed.
- **Existing remote branch only.** It will not *create* a new remote branch
  unattended; an unknown `<remote>/<branch>` fails closed.
- **STOP.lock honoured.** It re-checks `STOP.lock` immediately before each push.
- A refused or failed push **stops the daemon fail-closed** and propagates the
  non-zero code — no further cycles run.

You can also run the pusher standalone for a one-shot manual push of the current
GREEN state (`python ai_relay/auto_push.py --yes-push`); it applies exactly the
same gates.

Typical unattended operator command:

```
python ai_relay/relay_daemon.py --real-review --auto-commit --auto-push --yes-push --max-cycles 3 --interval 30
```

---

## Escalation behaviour: GREEN / YELLOW / RED

The consumer reconciles **two** signals: the reviewer's own stated verdict and
the local deterministic `escalation_policy` run over any paths/markers the review
references. The **effective verdict is the worst of the two**, and it is
**fail-closed**: an unparseable reviewer verdict is treated as YELLOW (never
silently GREEN), and a risky path or suspicious marker can only raise severity,
never lower it. A GREEN-vs-RED disagreement is surfaced as a `MISMATCH` note.

| Verdict | Meaning | Recommended action |
|---------|---------|--------------------|
| **GREEN** | Reviewer and local policy agree the change is safe | **PROCEED** — local commit is safe |
| **YELLOW** | Production-touching or unconfirmed change | **HOLD** — human review before any commit |
| **RED** | Config / risk / live / order / broker / readiness / secret / push risk | **ESCALATE** — do **not** commit; human approval required |

The effective verdict and recommended action appear both in the terminal summary
and in `ai_relay/tasks/relay_pipeline_status.md`.

### Pushing requires explicit, deliberate opt-in

By default the relay **never pushes** — every component (pipeline, loop, runner,
and the bare daemon) leaves a GREEN verdict as at most a *local* commit, and
pushing remains a separate human decision. There is exactly **one** way to push
automatically: launching the daemon with the deliberate two-token
`--auto-push --yes-push` opt-in (see *Unattended GREEN push* above). Even then the
push is constrained to a clean, GREEN-classified, fast-forward, never-forced push
to an existing remote branch, and fails closed otherwise. If you have not passed
that opt-in, nothing in the relay will ever run `git push`. Treat enabling it as
the standing approval to push GREEN commits unattended, and review the
`--allow-sensitive-push` override especially carefully — it bypasses the
GREEN-only gate.

---

## Runtime files (all gitignored)

Everything the relay produces at runtime stays out of version control. The
following paths are gitignored:

- `ai_relay/tasks/` — all step outputs:
  - `verifier_summary.md`
  - `review_packet.md`
  - `chatgpt_review.md`
  - `relay_action_summary.md`
  - `relay_pipeline_status.md`
  - `claude_next_prompt.md`
  - `claude_last_run_stdout.txt` — the autonomous runner's last Claude stdout
  - `claude_last_run_stderr.txt` — the autonomous runner's last Claude stderr
- `ai_relay/logs/` — e.g. `audit_log.md`
- `ai_relay/STOP.lock` — the safety stop sentinel

Never commit these; they are regenerated on each run.

---

## Recovery

### A `STOP.lock` exists

`ai_relay/safety_guard.py` writes `ai_relay/STOP.lock` (and an entry in
`ai_relay/logs/audit_log.md`) when it detects a blocked pattern in handed-off
content — for example a live-mode flag, an order-submit call, a config/risk edit,
or secret handling. While the lock exists, the relay refuses to run (human
approval required).

To recover:

1. Read `ai_relay/logs/audit_log.md` and the named hits to understand **why** it
   stopped.
2. Confirm the underlying change is actually safe (or fix it).
3. Only then delete the lock:
   ```
   python -c "import pathlib; pathlib.Path('ai_relay/STOP.lock').unlink(missing_ok=True)"
   ```
   Delete `STOP.lock` **only after** a human review — never as a reflex to make
   the pipeline run.

### A pipeline run failed

The pipeline is fail-closed and stops at the **first** failing step; later steps
do not run. To recover:

1. Read `ai_relay/tasks/relay_pipeline_status.md` (or the terminal summary) to
   see which step failed.
2. Fix the root cause:
   - **verifier_summary FAIL** → open `ai_relay/tasks/verifier_summary.md`, find
     the named failing `verify_*.py`, and fix it. Re-run the full
     `verify_*.py` suite to confirm green.
   - **review_packet missing** → ensure you are inside the git repo and that git
     queries succeed.
   - **openai_review fail-closed** → usually a missing `review_packet.md` (run
     the earlier steps first) or, in real mode, a missing `OPENAI_API_KEY`.
   - **relay_consumer fail-closed** → usually a missing/empty
     `chatgpt_review.md`.
3. Re-run `python ai_relay/relay_pipeline.py --dry-run` to confirm the chain is
   healthy before spending API credit.

Never bypass a failed step by editing trading config, risk, live, order, broker,
or readiness behaviour. If a RED verdict or a `STOP.lock` blocks you, escalate to
a human instead of relaxing a gate.
