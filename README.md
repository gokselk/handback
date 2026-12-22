# handback

Handback is an [omp](https://github.com/can1357/oh-my-pi) plugin that splits a task between two models in one conversation. A planner model investigates and writes a plan. An executor model carries out the plan. Control goes back to the planner when the executor gets stuck, when a review comes due, or when you send a message.

Both models read the same conversation, so a hand-off loses no context. The planner can take control back at any point in a task, not only at the start.

## How it works

### Plan phase

Each message that you send starts in the plan phase, on the planner model. A message that you send while the executor works is the exception. See [Reviews](#reviews).

In the plan phase, handback refuses `edit`, `write`, and `ast_edit`. The planner's instructions limit shell commands to commands that only read state.

The planner answers questions directly. For a change, it calls `handback_execute` with a plan and an optional `replanIf` list. The list names the signs that the plan is wrong.

### Execution phase

`handback_execute` switches the conversation to the executor model. The executor carries out the plan in order. Its instructions tell it to call `handback_replan` with a status report when one of these events occurs:

- A verification step fails twice.
- The plan assumed something that is not true.
- The executor must choose between approaches that the plan did not settle.
- The executor needs to do work that the plan did not name.
- A sign from the `replanIf` list appears.
- Handback asks for a review.

`handback_replan` switches the conversation back to the planner. The planner compares the report with the plan. Then it hands off the remaining steps, hands off a corrected plan, or tells you that the task is done.

### Reviews

Handback asks the executor for a review in these cases:

- Tool calls fail a number of times in a row. The default is 2.
- The executor makes a number of tool calls after the last hand-off. The default is 12.
- You send a message while the executor works.

When a review is due, handback refuses every executor tool call except `handback_replan`. The executor does not act on your message. It sends its report first, and the planner reads the report and your message together.

### Single-agent mode

If the planner and the executor are the same model, and no effort setting differs, handback does not split the work. That model runs the task as a normal omp session, and handback refuses no tools.

### Prompt caching

Providers cache the prompt separately for each model. Handback keeps each model's prompt stable, so a model reuses its own cache each time it takes control again.

A hand-off still costs input tokens that the cache does not cover:

- The model that takes control reads every message added since its own last request at the full input price. At the first hand-off to the executor, that is the whole conversation.
- If the executor works longer than the provider keeps a cache, the planner reads the whole conversation at the full price at the next hand-off.

Turning handback on or off changes the instructions at the start of the prompt. The next request then reads the whole prompt without the cache. A change of planner or executor that enters or leaves single-agent mode has the same effect.

In single-agent mode, handback adds no cache cost.

### Tools and state

When handback is off or in single-agent mode, omp removes `handback_execute` and `handback_replan` from the tool list. If the model's prompt cache is warm, omp waits until the cache goes cold or the conversation is compacted, so that the cache stays valid. A call to either tool in that time returns an error and changes nothing.

Handback saves its state in the omp session. It does not affect subagents.

## Install

This repository is an omp marketplace named `handback`.

To install from GitHub, run:

```bash
omp plugin marketplace add gokselk/handback
omp plugin install handback@handback
```

To install from a local clone, run:

```bash
git clone https://github.com/gokselk/handback.git
omp plugin marketplace add ./handback
omp plugin install handback@handback
```

To try handback once without installing it, run:

```bash
omp -e ./handback/plugins/handback/index.ts --handback
```

To update handback, run:

```bash
omp plugin marketplace update handback
omp plugin upgrade handback@handback
```

To remove handback, run:

```bash
omp plugin uninstall handback@handback
```

## Turn handback on

Handback is off when omp starts. To turn it on for one session, run `/handback on`. To turn it on at startup, start omp with the `--handback` flag.

## Commands

| Command | Effect |
| --- | --- |
| `/handback` | Runs `on` when handback is off. Runs `status` when handback is on. |
| `/handback on` | Turns handback on and switches to the planner. If no executor is set, the current model becomes the executor. |
| `/handback off` | Turns handback off and switches back to the executor model. |
| `/handback status` | Shows the phase, both models, and the review counters. |
| `/handback planner <spec>` | Sets the planner model. The default is `@slow`. A spec is a model role, such as `@slow`, or `<provider>/<model>:<effort>`. |
| `/handback executor <spec>` | Sets the executor model. The default, `auto`, uses the model that was active when you turned handback on. |
| `/handback every <N>` | Sets the number of executor tool calls between reviews. The default is 12. `0` turns off scheduled reviews. |
| `/handback failures <N>` | Sets the number of tool calls that must fail in a row before a review. The default is 2. The minimum is 1. |

## Contribute

To work on handback, see [CONTRIBUTING.md](CONTRIBUTING.md).
