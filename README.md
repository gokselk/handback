# handback

Single-trajectory, bidirectional plan–execute for [omp](https://github.com/can1357/oh-my-pi) — not a static router (guesses once upfront), not subagents (splits context), and not a passive advisor (reviews without taking control).

## How it works

1. **Plan phase** (planner model, default `@slow`): read-only (`edit`, `write`, `ast_edit` blocked). Explores, decides the approach, and calls `handback_execute({ plan, replanIf })`. Answers pure questions directly without handing off.
2. **Execution phase** (executor model, default the session's starting model): executes the plan. Calls `handback_replan({ report })` when stuck, when an assumption breaks, or when `[plan review due]` blocks all other tools.
3. **Automatic review triggers:**
   - **2 consecutive tool failures** (configurable via `/handback failures <N>`).
   - **12 execution steps** (configurable via `/handback every <N>`, `0` disables).
   - **User message sent mid-execution** (interrupts the executor for a planner review).

Both `handback_execute` and `handback_replan` stay inactive (zero prompt overhead) when handback is off. State is persisted per session and ignored in subagents (`ctx.agent.kind === "main"` only).

## Commands & flag

- Start enabled: `omp --handback` (or load directly with `omp -e ~/Projects/handback/plugins/handback/index.ts`)
- `/handback on` — enable (captures current model as executor, switches to planner)
- `/handback off` — disable and restore executor model
- `/handback status` — show phase, models, counters
- `/handback planner <spec>` — e.g. `@slow`, `antigravity/gemini-4-neon:xhigh`
- `/handback executor <spec|auto>` — e.g. `@default`, `antigravity/gemini-helium:high`, or `auto`
- `/handback every <N>` — scheduled review interval in execution tool calls (`0` disables)
- `/handback failures <N>` — consecutive tool failures before forced hand-back (default `2`)

## Install locally

```bash
omp plugin link ~/Projects/handback/plugins/handback
```
