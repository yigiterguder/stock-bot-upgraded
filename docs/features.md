# Features

A catalogue of the AI relay subsystem's capabilities. Each feature is local and
fail-closed, makes no Anthropic call, and changes no trading / config / risk /
order / broker / live / account / readiness behaviour. For the full operator
runbook see `ai_relay/README.md`; for the high-level map see
[`docs/ai_relay_overview.md`](ai_relay_overview.md).

---

## OpenAI auto-plan mode *(new)*

`ai_relay/openai_plan.py` asks an OpenAI model to propose the **single next
smallest safe task** for Claude Code to implement, then validates the proposal
locally before accepting it. It is the planning counterpart to the OpenAI
reviewer and the OpenAI-powered alternative to the deterministic
`claude_next_prompt.py`.

- **Reads one input:** the local review packet `ai_relay/tasks/review_packet.md`
  (fail-closed if missing or empty).
- **Writes one output:** `ai_relay/tasks/openai_plan.md`, a gitignored
  Claude-Code next-action prompt with an `Allowed files:` list and standing
  constraints.
- **Model proposes, policy disposes.** Every proposed file is classified by the
  deterministic local `escalation_policy`; the plan is accepted **only if every
  file is GREEN** (verifier / test / docs / `ai_relay` tooling). Any non-GREEN
  path, an empty list, or more than six files fails the whole plan closed.
- **Cost-safe.** `--dry-run` makes no API call and needs no key; real mode needs
  `OPENAI_API_KEY` and spends OpenAI API credit. The model defaults to
  `gpt-4o-mini` (override with `AI_RELAY_OPENAI_MODEL`).
- **Guarded.** The only shell command it may run is the local
  `python ai_relay/safety_guard.py <plan>`; a guard hit fails closed.
- **Never** imports/calls Anthropic, runs `git add`/`commit`/`push`, or touches
  trading behaviour. A pre-existing `STOP.lock` blocks the run.

```
python ai_relay/openai_plan.py --dry-run    # free
python ai_relay/openai_plan.py              # real (billed)
```

See [`docs/ai_relay_overview.md`](ai_relay_overview.md#openai-auto-plan-mode)
for the full walkthrough.

---

## OpenAI review mode

`ai_relay/openai_review.py` sends a read-only review packet to OpenAI and returns
a structured GREEN / YELLOW / RED verdict on a finished change
(`ai_relay/tasks/chatgpt_review.md`). Dry-run by default; real mode is billed and
requires `OPENAI_API_KEY`.

## Deterministic next-prompt

`ai_relay/claude_next_prompt.py` turns the local action summary into a
verdict-appropriate next-action prompt with no network and no API keys —
GREEN → continue the next smallest GREEN task; YELLOW → stop and ask the user;
RED or unreadable → hard stop.

## Local escalation policy

`ai_relay/escalation_policy.py` is the deterministic safety backbone: it
classifies any path or marker as GREEN / YELLOW / RED and is the hard gate that
both the consumer and auto-plan use to refuse risky paths.

## Pipeline and loop

- `ai_relay/relay_pipeline.py` runs the full sequence
  (verifier summary → review packet → review → consumer → next prompt) and writes
  a final status. Dry-run by default; `--real` / `--yes-real` is the only billed
  path.
- `ai_relay/relay_loop.py` is a hard-capped driver that runs the pipeline and
  surfaces the next prompt copy-ready.

## Autonomous runner and daemon

- `ai_relay/autonomous_runner.py` feeds the generated next prompt back into the
  Claude Code CLI non-interactively, confirms Claude actually changed the repo
  (no-op guard), enforces the prompt's `Allowed files:` policy, and runs the
  verifiers / analysis / pipeline before acting on the verdict.
- `ai_relay/relay_daemon.py` supervises the runner cycle after cycle within
  bounded `--max-cycles` / `--interval` / `--max-runtime` limits, with opt-in,
  heavily-gated unattended GREEN commit/push.

## Read-only inspection and reporting

- `ai_relay/relay_operator.py` — strictly read-only inspector for STOP.lock state
  and the relay task files (`status`, `show-next`, `show-review`, …).
- `ai_relay/release_report.py` — a one-page, read-only pre-push/pre-handoff
  snapshot with an informational `push-ready` field.

## Safety guard and STOP.lock

`ai_relay/safety_guard.py` scans handed-off content for blocked patterns (live
flags, order submits, config/risk edits, secret handling) and writes
`ai_relay/STOP.lock` plus an audit-log entry on a hit. While the lock exists, the
relay refuses to run until a human reviews and removes it.
