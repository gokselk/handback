# handback

Single-trajectory, bidirectional plan–execute for [omp](https://github.com/can1357/oh-my-pi) — not a static router (guesses once upfront), not subagents (splits context), and not a passive advisor (reviews without taking control).

## How it works

1. **Plan phase** (planner model): editing tools are blocked and shell use is limited to observational commands. Explores, decides the approach, and calls `handback_execute({ plan, replanIf })`. Answers pure questions directly without handing off. Every new top-level prompt starts in this phase.
2. **Execution phase** (executor model): executes the plan. Calls `handback_replan({ report })` when stuck, when an assumption breaks, or when `[plan review due]` blocks all other tools.
3. **Automatic review triggers:**
   - **Consecutive tool failures** (`/handback failures <N>`).
   - **Execution step count** (`/handback every <N>`).
   - **User message sent mid-execution** (the executor hands back with a status report instead of acting on it; the planner reviews both).

When the planner and executor are the same model at the same effort, handback runs single-agent on that model: no phases, no hand-offs.

Both tools stay inactive (zero prompt overhead) when handback is off or single-agent. State is persisted per session and ignored in subagents.

## Install

This repository is an omp marketplace named `handback`.

### From GitHub

```bash
omp plugin marketplace add gokselk/handback
omp plugin install handback@handback
```

### From a local clone

```bash
git clone https://github.com/gokselk/handback.git
omp plugin marketplace add ./handback
omp plugin install handback@handback
```

For development, link the plugin directory instead:

```bash
omp plugin link ./handback/plugins/handback
```

To try it once without installing:

```bash
omp -e ./handback/plugins/handback/index.ts --handback
```

### Update and uninstall

```bash
omp plugin marketplace update handback
omp plugin upgrade handback@handback
omp plugin uninstall handback@handback
```

## Commands & flag

Handback starts off. Turn it on per session with `/handback on`, or at startup with `omp --handback`.

- `/handback` — `on` when off, `status` when on
- `/handback on` — enable (captures current model as executor, switches to planner)
- `/handback off` — disable and restore executor model
- `/handback status` — show phase, models, counters
- `/handback planner <spec>` — planner model, e.g. `@slow` (default) or `<provider>/<model>:<effort>`
- `/handback executor <spec|auto>` — executor model; `auto` (default) uses the session's starting model
- `/handback every <N>` — scheduled review interval in execution tool calls (default `12`, `0` disables)
- `/handback failures <N>` — consecutive tool failures before forced hand-back (default `2`)

## Tests

Offline end-to-end tests run `omp` against a local mock LLM server (needs `omp` on `PATH` and Python 3):

```bash
python -m unittest discover -s tests -v
```
