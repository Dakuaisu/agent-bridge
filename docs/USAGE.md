# Using agent-bridge

The full command reference. Installing, the engines and the safety model are in the
[README](../README.md).

## Run it: one command

```
agent-bridge
```

In a terminal, that opens the terminal UI on the current folder's project:

- **No project here yet.** A start screen offers **New project**: the planner interviews
  you, drafts the plan, and the agents build it. For a repo that already has
  `docs/PRD.md` and `CLAUDE.md`, it offers **Set up this repo** (init, check, adopt).
- **A project.** The dashboard shows:
  - the three agents: engine, model, how read-only is enforced, what each is doing right
    now, and how full its context is;
  - the live stream of the run;
  - what waits for you, the phases, and the alerts.

  The line above the stream always says what to do next.
- **ctrl-a** lists every project agent-bridge has opened on this machine, with its state.
  Enter opens one.

| Key | Action |
|---|---|
| `r` | run, or resume, the loop |
| `s` | stop, after the current step or now |
| `m` | message the agents, verbatim, as `[owner]` |
| `i` | answer the planner's questions |
| `a` | approve the plan, a plan change, or the contract |
| `v` | read the plan files; `e` edits them in `$EDITOR` |
| `d` | apply an owner decisions doc |
| `o` | owner to-do |
| `p` | report |
| `l` | logs |
| `e` | change engines, models and effort per role |
| `t` | schedule: a stop time, and model switches per role; read-only while a run is going |
| `u` | usage: turns and API-price cost per role and session |
| `:` | every command |
| `?` | help |
| `q` | quit |

When a drafted plan is ready, `a` opens its approval dialog. The default **Approve + 1**
approves the plan and starts at most one exchange (`approve --loop 1`); a pause or completion
can stop it sooner. **Approve only** records the approval without starting the loop. **More...**
offers the plan and an unlimited run; the unlimited choice requires a separate confirmation,
with **Cancel** selected first. Escape closes the current dialog without taking its action.

Quitting the UI never stops the bridge. Each action runs an `agent-bridge` command in
the background, and its output is kept under `~/.local/state/agent-bridge/ui/`. Run
`agent-bridge` again to come back. `agent-bridge ui --all` opens on the project list.

The UI needs a terminal of at least 60×16 and looks best with 256 colours. Set
`AGENT_BRIDGE_NO_SPLASH=1` to skip the start animation.

## Without the UI

Every UI action is also a subcommand, for scripts and for terminals without the UI.

### A new project

```
mkdir ~/src/myproject && cd ~/src/myproject && git init
git config user.name "Your Name" && git config user.email "you@example.com"
agent-bridge new "A Python CLI that ..."     # the planner asks a few questions
agent-bridge say @answers.md                 # only if you ran `new` without a terminal
agent-bridge approve                         # read docs/PRD.md and CLAUDE.md first
```

In a terminal, `new` asks the questions inline and asks for approval. `approve` then
runs until PROJECT COMPLETE or a pause. `new --auto-approve --background` plans and builds
on the planner's recommendations without you; every choice it makes is logged as an
AUTONOMOUS DECISION for review.

The CLI's `approve` default remains unlimited, unlike the UI's one-exchange default. Use
`agent-bridge approve --no-run` to approve without starting, or
`agent-bridge approve --loop 1 --background` to approve and run at most one exchange detached.
You can use any positive count with `--loop N`; `--background` preserves that limit. The same
applies to `agent-bridge decide docs/OWNER_REVIEW.md --loop N --background`. Without `--loop`,
either detached command retains its unlimited default. `--no-run` and `--background` cannot be
combined.

### An existing repo with a PRD and a CLAUDE.md

```
cd ~/src/existing
agent-bridge init            # writes bridge.toml; never overwrites it
agent-bridge check           # no model calls
agent-bridge approve --no-run
agent-bridge run --forever --kickoff "Start with ..."
```

### Choosing engines

To change the engines of an existing project, press `e` in the UI, or run
`agent-bridge engines --builder opencode:anthropic/claude-opus-5-5`. With no flags,
`agent-bridge engines` shows the current setup. The command:
- rewrites only those roles' lines in `bridge.toml`;
- adds an opencode port when a role needs one;
- re-approves the contract, with a ledger entry;
- starts fresh sessions for the roles whose engine changed.

It refuses while a bridge is running.

In the `e` dialog, use Tab or Up/Down to reach each role's effort, then Left/Right (or
`h`/`l`) to choose `default`, `low`, `medium`, `high`, `xhigh`, or `max`. A current
custom value remains available in its selector. `default` clears the role's effort;
the choices depend on the engine and model. Effort can be changed on its own or along
with an engine/model change. Unchanged effort is left to the command's normal behavior
when changing a model. Press Ctrl-S to apply, or Esc to cancel.

The corresponding command flags are `--planner-effort VALUE`, `--supervisor-effort VALUE`,
and `--builder-effort VALUE`; for example, `agent-bridge engines --builder-effort max`.

The engine combinations, the default models and what each combination enforces are in
the README, under [Engines](../README.md#engines).

### Day to day

| Command | What it does |
|---|---|
| `status` | state, sessions, read-only per role, warnings |
| `logs -f` | follow the live event stream |
| `say "..."` | an owner message, given verbatim to both agents at the next exchange |
| `stop` / `stop --now` | stop at the next step boundary / abort the running turn too |
| `review` | your to-do: autonomous decisions, OWNER-BLOCKED items, waiting plan changes |
| `approve --reapprove` | explicitly accept changes to an approved contract; `approve` alone lists drift |
| `decide docs/OWNER_REVIEW.md` | apply your decisions through the planner, then continue |
| `usage` | turns and API-price cost: project, last run, each role, each session (retired ones too) |
| `schedule` | show or change the stop time and each role's model switch |
| `report` | the owner-review report (also written at PROJECT COMPLETE) |
| `pin --builder ID` / `pin --new-builder` | adopt or reset a session |

Logs, plans, and reports stay in the repo's `.bridge/`: `loop.log` holds every
message as delivered, and `review.log` holds the warnings. The `state.json` that
resumes a stopped run and the `lock` that prevents concurrent runs live outside the
repo, in its directory under `${XDG_STATE_HOME:-$HOME/.local/state}/agent-bridge/repos/`.
If you still have `.bridge/state.json`, follow the
[protected state upgrade](MIGRATION.md#protected-state-upgrade) before resuming.

## Evidence, alerts and limits for unattended runs

Optional settings in `bridge.toml`; each is in the template that `init` writes:

- `[project] verify = "make test"`: the bridge runs it after every builder turn, with the
  `env_file`'s variables, and shows the supervisor the exit code and the last lines. Its "tests pass" then rests on a run
  the agents did not report themselves. Owner-only: a plan change cannot set it.
- `[notify]`: a macOS notification (on by default) and/or your own `command`, when a run
  pauses, completes, or needs you. The command gets `AGENT_BRIDGE_EVENT`, `_TITLE`,
  `_MESSAGE`, `_PROJECT` and `_REPO`. For example, curl to ntfy.sh for your phone.
  `quiet_after` (default `30m`) also tells you when a running turn has printed nothing for that
  long; on opencode, a turn whose subagents are still calling tools does not count as quiet.
- `[safety] model_mismatch = "pause"`: pause after a turn that another model than the configured
  one served. The default, `warn`, only logs it.
- `[budget] max_cost_usd`: a finite, positive amount at the engines' API prices. The bridge
  counts usage already reported by failed turns too. `status` and the report show the total.
- `[budget] stop_at = "2026-12-02 04:00"`: pause the run at that local time (or give an
  offset, `"2026-12-02T04:00:00+05:30"`). The turn in progress finishes first; sleeps and waits
  wake up for it. Move or remove it to continue past that time.
- `[builder.after]`, `[supervisor.after]`, `[planner.after]`: from `at` on, that role runs on
  another engine or model, for example Claude Code until your subscription limit resets and then
  another model. `agent-bridge schedule` (UI: `t`) sets them for you:

  ```toml
  [builder.after]
  at = "2026-12-02 04:00"
  engine = "opencode"        # default: the [builder] engine
  model = "openai/astra"
  # variant = "high"
  ```

  The switch happens at that role's next turn (a turn in progress finishes first) in a fresh
  session with a handoff note; a change of effort alone keeps the session. `check` and `run`
  check the engine a role will switch to as well. A usage-limit sleep of that role ends at `at` rather than at the
  limit's reset. An opencode target needs `[opencode] port`.
- `[opencode] accept`: `"*"` (the default) runs with any installed opencode version; set
  `"1.19"` to pin one.
- `[safety] sandbox`: `auto` (the default) sandboxes a Claude Code builder on macOS;
  `sandbox_writable` adds folders it may write to. `check` and `run` warn if a linked
  worktree or separate Git directory needs additional owner-configured access.

Logs over 64 MB rotate when a run starts (`events.jsonl.1`, …). Ctrl-C, closing the
terminal, or SIGTERM ends the running agent with the bridge, and `agent-bridge run`
resends the interrupted turn.
