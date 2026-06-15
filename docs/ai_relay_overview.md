# AI Relay — Overview

The **AI relay** is a local, fail-closed subsystem that lets **Claude Code**
(the implementer) collaborate with an **OpenAI** model on small, safe, bounded
changes to this repository — *without* ever letting a model touch the trading
runtime, config, risk, order, broker, live, account-mode, or readiness
behaviour.

This page is a high-level map of the subsystem. For the full operator runbook
(every command, recovery steps, and the gitignored runtime files) see
`ai_relay/README.md`. For a feature-by-feature catalogue see
[`docs/features.md`](features.md).

---

## Two directions of model use

The relay uses OpenAI in two complementary, strictly-bounded ways. In both,
**Claude Code stays the only implementer**, **OpenAI only ever produces text**,
and **Anthropic is never called** (no Anthropic API key is read or required).

| Direction | Script | What OpenAI does | Output artifact |
|-----------|--------|------------------|-----------------|
| **Review** (judge a finished change) | `ai_relay/openai_review.py` | Reads a read-only review packet and returns a GREEN / YELLOW / RED verdict | `ai_relay/tasks/chatgpt_review.md` |
| **Auto-plan** (propose the next task) | `ai_relay/openai_plan.py` | Reads the same review packet and proposes the *single next smallest safe task* plus a candidate file list | `ai_relay/tasks/openai_plan.md` |

Both are **cost-safe by default** (a dry run makes no API call and needs no key)
and both **fail closed** on anything ambiguous or risky.

---

## OpenAI auto-plan mode

Auto-plan is the *planning* counterpart to the OpenAI reviewer. Where the
reviewer **judges a change that already exists**, auto-plan **proposes the next
change to make**. It is the OpenAI-powered alternative to the deterministic,
local `ai_relay/claude_next_prompt.py`: instead of deriving the next prompt
mechanically from an action summary, it asks an OpenAI model to read the current
repository state and suggest the smallest useful next step.

### How it works

1. **Input — exactly one file.** Auto-plan reads only the local review packet
   `ai_relay/tasks/review_packet.md` (assembled earlier in the pipeline from
   read-only git status / diff / recent commits + the verifier summary). If that
   packet is missing or empty, auto-plan **fails closed** and writes nothing.
2. **Propose.** OpenAI replies in a fixed `TASK: / RATIONALE: / FILES:` format
   describing one concrete next task and the relative paths it would touch.
   OpenAI **never edits the repo** and **never widens** what Claude may change —
   it only proposes.
3. **Validate locally (the hard gate).** Every proposed path is run through the
   deterministic, local `escalation_policy` classifier. The plan is accepted
   **only if every file classifies GREEN** (verifier / test / docs / `ai_relay`
   tooling). A single YELLOW or RED path, an empty file list, or more than the
   six-file cap **fails the whole plan closed** — so a rendered `Allowed files:`
   section can never authorise a trading / config / risk / live / order /
   broker / readiness / secret path, even if the model proposes one.
4. **Render.** The validated proposal is written as a Claude-Code next-action
   prompt to `ai_relay/tasks/openai_plan.md`, complete with an `## Allowed
   files:` list and the standing "do not modify trading runtime / do not push"
   constraints.
5. **Guard.** The only shell command auto-plan may run is the existing local
   `python ai_relay/safety_guard.py <plan>`; a guard hit fails closed and the
   plan is not accepted.

Promoting an accepted plan into the runner's actual next prompt
(`ai_relay/tasks/claude_next_prompt.md`) is a **separate, explicit step** — the
auto-plan script never writes that file itself.

### Safety properties

- **No network, no keys in dry run.** The OpenAI SDK is imported lazily only
  when a real client is built, so a dry run exercises the full control flow with
  zero network and no API key.
- **Real mode requires `OPENAI_API_KEY`** from the environment (nothing
  hardcoded); a real run **spends OpenAI API credit**, which your Claude Code Pro
  subscription does **not** cover.
- **Anthropic is never imported, called, or required.**
- **Only one input is read** (`review_packet.md`) and **only one file is
  written** (`openai_plan.md`, a gitignored runtime artifact).
- **It never runs `git add` / `commit` / `push`** and never touches trading,
  strategy, risk, live, order, broker, account-mode, or readiness behaviour.
- **A pre-existing `STOP.lock` blocks the whole run** — human approval required.

### Commands

```
python ai_relay/openai_plan.py --dry-run    # free: no API key, no network
python ai_relay/openai_plan.py              # real: needs OPENAI_API_KEY (billed)
python ai_relay/openai_plan.py --no-guard   # skip the post-handoff guard (not recommended)
```

The model used in real mode is `gpt-4o-mini` by default and can be overridden
with the `AI_RELAY_OPENAI_MODEL` environment variable.

---

## Where auto-plan sits in the pipeline

The relay is a chain of small local tools, each writing one output under the
gitignored `ai_relay/tasks/` directory:

```
verifier_summary.py  →  review_packet.py  →  openai_review.py  →  relay_consumer.py  →  claude_next_prompt.py
                                  │
                                  └─►  openai_plan.py   (OpenAI-proposed next task; the planning alternative)
```

`claude_next_prompt.py` is the deterministic local way to produce the next
prompt; `openai_plan.py` is the OpenAI-powered alternative that proposes a fresh
task from the same review packet. Both feed the same downstream contract: a
Claude-Code next-action prompt whose `Allowed files:` list the autonomous runner
strictly enforces.

---

## Escalation: GREEN / YELLOW / RED

Every accepted auto-plan is, by construction, a **GREEN — PROCEED** task
(local commit only). The broader relay reconciles the reviewer's stated verdict
with the local `escalation_policy` and takes the **worse** of the two:

| Verdict | Meaning | Action |
|---------|---------|--------|
| **GREEN** | Reviewer and local policy agree the change is safe | **PROCEED** — local commit is safe |
| **YELLOW** | Production-touching or unconfirmed change | **HOLD** — human review before any commit |
| **RED** | Config / risk / live / order / broker / readiness / secret / push risk | **ESCALATE** — do not commit; human approval required |

Pushing is never automatic without a deliberate, separate opt-in — see
`ai_relay/README.md` for the full push gate.
