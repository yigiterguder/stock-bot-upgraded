# AI Relay — Best Practices in Production

This page collects operating guidance for running the **AI relay**
(`ai_relay/`) safely in a real, day-to-day workflow. It is operator
documentation only: it changes no trading, config, risk, order, broker, live,
account-mode, or readiness behaviour. For the subsystem map see
[`docs/ai_relay_overview.md`](ai_relay_overview.md); for the full command
runbook and recovery steps see [`ai_relay/README.md`](../ai_relay/README.md).

The relay is already fail-closed by construction. These practices are about
**keeping it that way under real use** — not about loosening any gate.

---

## 1. Stay in DRY-RUN until you have a reason not to

A bare `python ai_relay/relay_pipeline.py` is a **free dry run**: it makes no
OpenAI call and needs no API key. Use it to confirm the chain is healthy before
ever spending credit.

- Reach for `--real` / `--yes-real` only when you genuinely need an OpenAI
  verdict on a specific change, not as a default.
- Remember the three separate billing surfaces: your **Claude Code Pro**
  subscription, the **Anthropic API**, and the **OpenAI API**. The relay never
  calls Anthropic; the only paid external call it can make is to OpenAI, and
  only in real mode. Pro does **not** cover that OpenAI usage.

## 2. Treat `STOP.lock` as a real stop, not a nuisance

`safety_guard.py` writes `ai_relay/STOP.lock` when it detects a blocked pattern
(a live-mode flag, an order-submit call, a config/risk edit, secret handling,
…). While the lock exists, the relay refuses to run.

- Before deleting the lock, read `ai_relay/logs/audit_log.md` and the named
  hits to understand **why** it tripped.
- Confirm (or fix) the underlying change, **then** remove the lock. Never delete
  `STOP.lock` reflexively just to make the pipeline run again.

## 3. Keep the allowed-file scope tight

The autonomous runner enforces the `Allowed files:` (and optional `Forbidden:`)
list declared in the next-action prompt, and `Forbidden` always wins. This is
the gate that stops an over-broad edit from reaching a GREEN verdict.

- Prefer the smallest, most specific allow-list that lets the task succeed; a
  narrow list is a feature, not a limitation.
- Never widen the list to "unblock" a run. If a change needs a protected path,
  that is a signal to stop and review, not to relax the gate.
- Auto-plan only ever proposes GREEN-classified paths (verifier / test / docs /
  `ai_relay` tooling); a single YELLOW or RED path fails the whole plan closed.
  Do not hand-edit a rendered plan to add paths the classifier would reject.

## 4. Respect the verdict — worst-of-two wins

The consumer reconciles the reviewer's stated verdict with the local
deterministic `escalation_policy` and takes the **worse** of the two.

- **GREEN → PROCEED:** a *local* commit is safe.
- **YELLOW → HOLD:** stop and get a human review before any commit.
- **RED → ESCALATE:** do not commit; human approval required.

A `MISMATCH` note (e.g. reviewer GREEN vs. local RED) is a prompt to investigate,
never to override. Escalate to a human rather than relaxing a gate.

## 5. Make pushing a deliberate, separate decision

By default **nothing in the relay ever runs `git push`** — a GREEN verdict
authorises at most a local commit. The only automatic push path is launching the
daemon with the explicit two-token `--auto-push --yes-push` opt-in, and even then
the push is constrained to a clean, GREEN-classified, fast-forward, never-forced
push to an existing remote branch.

- Treat enabling `--auto-push --yes-push` as standing approval to push GREEN
  commits unattended — turn it on only when you mean it.
- Scrutinise `--allow-sensitive-push` especially hard: it bypasses the
  GREEN-only push gate. Avoid it in routine operation.

## 6. Bound unattended runs

The loop, runner, and daemon are all hard-capped so they cannot run away. In
production, set bounds that match the work in front of you rather than leaning on
the maximums:

- Use `--max-iterations` (runner, hard cap 3) and `--max-cycles` /
  `--max-runtime` (daemon) to fit the actual queue.
- A no-op Claude run fails closed by design, so an exhausted work queue stops the
  daemon and asks for a human. Let it stop — do not coax it to keep spinning.

## 7. Verify before you trust a GREEN

The runner only accepts a GREEN after Claude makes a real change and the local
checks pass. Keep that discipline when operating by hand:

- After any change, run the `verify_*.py` suite and `python run_analysis.py`
  before committing.
- Inspect outputs read-only with `relay_operator.py` (`status`, `show-next`,
  `show-review`, …) rather than editing task files directly.

## 8. Treat every error as fail-closed

Errors are not exceptions to the safety model — they are part of it. The relay is
built so that *any* failure (a dropped network call, an OpenAI timeout or rate
limit, malformed/unparseable JSON from the reviewer, a verifier that exits
non-zero, an interrupted run) resolves to "no GREEN, no commit." Keep that
posture when operating by hand: an absent or unreadable verdict is **not** a
pass.

- **A failed external call is never a GREEN.** If the OpenAI request errors out
  or returns something the consumer cannot parse, treat the run as no-verdict and
  stop — do not retry blindly in real mode, and never hand-write a verdict to
  paper over the failure.
- **A failed check is a RED.** If any `verify_*.py` or `run_analysis.py` exits
  non-zero, do not commit. Fix the underlying cause, re-run the suite clean, and
  only then proceed; a broken or skipped check is treated as the worse verdict.
- **Investigate, don't suppress.** When the relay errors, read
  `ai_relay/logs/audit_log.md` and the run output to find the cause. Never widen
  the allow-list, delete `STOP.lock`, or relax a gate just to get past an error —
  see [§2](#2-treat-stoplock-as-a-real-stop-not-a-nuisance) and
  [§3](#3-keep-the-allowed-file-scope-tight).
- **A partial or interrupted run leaves only discardable state.** Everything
  under `ai_relay/tasks/` and `ai_relay/logs/` is regenerated each run, so a
  half-finished run commits nothing — re-run from a clean tree rather than trying
  to repair task files by hand.

## 9. Keep runtime artifacts out of version control

Everything under `ai_relay/tasks/`, `ai_relay/logs/`, and `ai_relay/STOP.lock`
is gitignored and regenerated each run. Never commit these; if one appears
staged, unstage it rather than letting it into history.

## 10. Worked examples — optimal usage patterns

The principles above are easier to apply against concrete commands. Each example
below is the *recommended* shape of a common task; the sections it draws on are
linked so the reasoning stays one click away.

**A routine safe change — dry run first, real only if you need a verdict
([§1](#1-stay-in-dry-run-until-you-have-a-reason-not-to)).** Confirm the chain is
healthy for free before spending any OpenAI credit:

```
python ai_relay/relay_pipeline.py            # free DRY-RUN — no OpenAI call, no key
python ai_relay/relay_pipeline.py --real     # billed; only when a real verdict is needed
```

**Read the state before you act on it
([§7](#7-verify-before-you-trust-a-green)).** Inspect task files with the
read-only operator instead of opening or editing them by hand:

```
python ai_relay/relay_operator.py status      # STOP.lock + task presence + latest status
python ai_relay/relay_operator.py show-next    # the rendered next-action prompt
```

**Scope every next-action prompt as narrowly as the task allows
([§3](#3-keep-the-allowed-file-scope-tight)).** A precise allow-list is what lets
a docs change reach GREEN while still failing closed on an over-broad edit:

```
## Allowed files:
- docs/best_practices.md
```

Edit the doc, then prove it green before committing
([§7](#7-verify-before-you-trust-a-green)):

```
python verify_ai_relay_docs.py && python run_analysis.py   # then a local commit only
```

**Bound an unattended run to the work in front of you
([§6](#6-bound-unattended-runs)).** Set explicit caps rather than leaning on the
maximums; an exhausted queue is meant to stop and ask for a human:

```
python ai_relay/relay_daemon.py --max-cycles 3 --interval 30   # DRY-RUN, no commit, no push
```

**Recover from a `STOP.lock` deliberately, never reflexively
([§2](#2-treat-stoplock-as-a-real-stop-not-a-nuisance)).** Read the audit log and
confirm the change is safe *before* the lock is removed:

```
python ai_relay/relay_operator.py status      # see that STOP.lock is present
# read ai_relay/logs/audit_log.md and the named hits; fix/confirm the change, then:
python -c "import pathlib; pathlib.Path('ai_relay/STOP.lock').unlink(missing_ok=True)"
```

---

## Quick checklist

- [ ] Dry run first; go `--real` only when a verdict is actually needed.
- [ ] `STOP.lock` investigated (audit log read) before it is ever removed.
- [ ] Allow-list is as narrow as the task permits; no protected paths.
- [ ] Verdict respected — worst-of-two; YELLOW/RED go to a human.
- [ ] Errors treated as fail-closed — no verdict / failed check ⇒ no commit.
- [ ] Push only via the deliberate `--auto-push --yes-push` opt-in.
- [ ] Unattended bounds set to the real workload.
- [ ] `verify_*.py` + `run_analysis.py` green before any commit.
- [ ] No `ai_relay/tasks/`, `ai_relay/logs/`, or `STOP.lock` committed.
