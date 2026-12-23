---
name: deli
description: Run CPU- or memory-heavy commands (test suites, typecheck, lint, builds, bundling, docker builds, model evals, headless browsers) through the machine's work queue (`fleetctl` when it is installed, otherwise `deli`) so parallel agents on the machine do not overload it and get killed half-way. Use before any such command, when briefing sub-agents that will run one, or when a run died or timed out with no failed assertion.
---

# deli — the machine-wide shared work queue

This machine runs many AI agents (Claude, Codex, Gemini) across several projects at once. When heavy
commands overlap, the machine is throttled, tests time out, and a task killer ends runs half-way. The
work is lost and the agent sits waiting on a result that never comes.

## If `fleetctl` is installed, use it instead of calling `deli`

A job sent straight to `deli` can only run on this machine, even when another one is idle.

- **Checks** (tests, lint, typecheck): `fleetctl auto -- <command>`. It runs here or on an approved
  worker, whichever is free first.
- **Local-only work** (builds you need to keep, Docker, browsers, emulators, evals):
  `fleetctl --local -- <command>`. It goes through `deli` for you.
- For Vitest files, use `pnpm exec vitest run <files>` or `npm exec -- vitest run <files>`. `npx`
  always stays on this machine.

Call `deli` directly only when `fleetctl` is missing. The rules below apply either way: read
`deli --` as the matching `fleetctl` command.

## Using `deli`

`deli` (on PATH, `~/.local/bin/deli`) makes heavy commands wait their turn:

```bash
deli -- pnpm --filter core test src/foo.test.ts
deli --label my-task -- cargo build --release
deli --status          # who holds each slot, who is waiting, what finished jobs left running
deli --slots           # the current machine-wide slot count
deli inspect -- pnpm test          # run it in the queue and measure it on this machine
deli inspect --show -- pnpm test   # its saved class here: light, medium, heavy or unknown
```

- It takes a lock per checkout (git toplevel), since agents in one checkout often share a test
  database or build output, then one of N machine-wide slots. The user sets N; agents must not
  change it with `deli --slots N`, even when the queue is slow.
- Commands measured light on this machine skip the slot and run at once. Two toggles control
  this, `deli --skip-light` and `deli --auto-measure`. Like the slot count, they belong to
  the user: read them, never set them.
- Jobs run first come, first served. Priority (`deli --priority high -- <command>`),
  `deli --move`, `--set-priority`, `--pause` and `--resume` change that. The queue is shared, so
  use them only when the user asks for that job to go first, move or wait. Never decide yourself
  that your work is urgent, and never resume something you did not pause.
- Never wrap `fleetctl` in `deli`: it does its own queueing. If the user asked for priority on
  its local work, use `DELI_PRIORITY=high fleetctl ...`.
- Locks die with the process, so a killed run never leaves a stale lock.
- The exit code is the command's own.

## Rules

1. **Queue anything heavy:** test runs, typecheck, lint of a whole repo, builds, bundlers, docker
   builds, headless browsers, local model or eval runs. Quick reads (`git`, `grep`, `cat`, one
   small script) do not need it.
2. **Expect to wait.** Give the Bash call a long timeout (600000 ms) or `run_in_background: true`.
   Do not kill a queued command because it is quiet: `deli --status` (or `fleetctl queue`) shows it waiting, its
   place in line, and whether it or the queue is paused.
3. **Say what a new heavy command needs, if you have an idea:** `deli --cpu 8 --mem 4G -- <command>`,
   or `DELI_CPU=8 DELI_MEM=4G fleetctl auto -- <command>`. It helps the queue keep two big jobs
   apart. It is a guess, never a limit, and measurements replace it after the first run. Leave it
   out when you don't know. Never raise or lower it to get ahead.
4. **Put it in every sub-agent brief** that will run tests or builds, with the exact command.
5. **A run that dies or times out with no failed assertion is load, not a defect.** Check
   `deli --status` and `uptime`, then re-run it through the queue before debugging.
6. **Measure commands you will run again and again.** Run the first one as
   `deli inspect -- <command>`. If it is light on this machine, later `deli -- <command>` runs
   from the same folder with the same arguments start at once instead of waiting for a slot.
   Keep using `deli --` for them: deli decides, and it re-queues a command that grows.
7. Keep project test caps as well (for example `--maxWorkers=1`). The queue limits how many runs
   overlap; the caps limit how heavy each run is.
