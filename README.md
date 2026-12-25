# 🥪 deli-counter

I run a lot of coding agents on one machine. They all start test runs and builds at the same
time, the machine runs out of CPU and memory, and half the runs get killed partway through.

This is a small fix for that:

- `deli` makes heavy commands take a ticket and wait for a free slot at the counter, so only a few run at once.
- `deli-counter` is a terminal dashboard showing what's running, what's waiting, and how loaded
  the machine is.

![The deli-counter dashboard with three running jobs, one light run and four waiting jobs](screenshots/deli-counter.png)

What it does:

- **Slots:** only as many heavy commands run at once as you allow, in a fair order. Two runs in
  one git checkout never overlap, except [linters and type checkers](#beside-other-commands).
- **[Room for each job](#room-for-each-job):** a command starts only when its CPU and memory fit
  beside what is already running.
- **[Measuring](#measuring-a-command-deli-inspect):** deli learns what your commands really use.
  You can give an estimate for a new one.
- **Small jobs go first when a large one doesn't fit yet,** for a limited time, so free slots get
  used and the large job still gets its turn.
- **Light commands skip the slots,** so a two-second test doesn't wait behind a build.
- **[Changing the order](#changing-the-order):** set priorities, move or pause waiting jobs, or
  pause the whole queue.
- **[Programs left running](#programs-left-running)** by finished jobs, such as emulators and
  build daemons, still count. deli lists them and never stops them. (Linux)
- **[Works with agents](#getting-agents-to-use-it):** comes with a Claude Code skill, and with text
  to paste into the instructions of other agents.

Works on Linux and macOS. On macOS the only thing you may need to add is `flock`, and the
installer offers to `brew install flock` for you.

## Requirements

Each part needs a little more than the one before. Apart from `flock` on macOS, and `curses`
on some minimal Linux images, all of it ships with Linux and macOS.

| Part | Needs | Without it |
| --- | --- | --- |
| `deli` (the queue) | bash 3.2 or later, `flock`, and the usual shell tools (`sha1sum` or `shasum`, `seq`, `sed`, `readlink`). `git` is optional. | No `flock`: deli won't start. Install it on macOS with `brew install flock`; on Linux it's in util-linux. No `git`: the checkout lock is keyed on the current folder instead of the repo root. |
| `deli-counter` (the dashboard) | python3 3.8 or later, with the standard `curses` module. On macOS it also calls `ps`, `lsof`, `sysctl` and `vm_stat`. | The dashboard won't run. `deli` still works. |
| `deli inspect`, skip light and auto-measure | python3 3.8 or later; curses is only needed for the interactive dashboard. `deli-inspect` must sit next to `deli-counter`, because it borrows the dashboard's process readings. On macOS it also calls `ioreg` for the machine id. | deli queues every command and never measures anything. `deli inspect` exits with an error naming what's missing. |

Ordered admission, priorities, CPU and memory reservations and the light-run allowance also require Python and
`deli-scheduler` next to `deli`.

No Python packages to install: all Python tools use only the standard library. Some minimal
Linux images ship Python without `curses`. If `python3 -c 'import curses'` fails, install your
distribution's curses package for Python.

On Windows, use it inside [WSL](https://learn.microsoft.com/windows/wsl/install). A native
Windows version would mean rewriting both tools as a single compiled program, which I'll do if
people want it, so [open an issue](https://github.com/mstelz/deli-counter/issues) if that's you.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/mstelz/deli-counter/main/install.sh | bash
```

This clones the repo to `~/.local/share/deli-counter` and symlinks `deli` and `deli-counter`
into `~/.local/bin`. It asks before installing anything else (flock on macOS, and the Claude
Code skill if you use Claude Code).
Add `-s -- -y` after `bash` to say yes to everything. Run the same command again to update.

Or from a clone:

```bash
git clone https://github.com/mstelz/deli-counter.git
cd deli-counter && ./install.sh
```

To remove it: `./install.sh --uninstall` (or `~/.local/share/deli-counter/install.sh --uninstall`).

## deli

Put it in front of anything heavy:

```bash
deli -- npm test
deli --label api-build -- cargo build --release
```

It waits until it's this command's turn at the counter, runs it, and exits with the command's exit code. Other
commands:

```bash
deli --status     # what's running and what's waiting
deli --slots      # how many things can run at once (default 2)
deli --slots 3    # change it for the whole machine
deli              # running with no arguments opens the deli-counter dashboard
```

### Changing the order

```bash
deli --priority high -- npm test    # goes ahead of everything waiting at normal or low
deli --move 12345 top               # or up, down, bottom; 12345 is a pid from deli --status
deli --set-priority 12345 high      # low, normal or high, for a job already waiting
deli --pause 12345                  # hold one waiting job; the others go past it
deli --resume 12345                 # it gets its old place back
deli --pause                        # hold the whole queue; deli --resume starts it again
```

These need Python, except pausing the whole queue. A job is named by its pid, or by its job ID
or the start of one. The same actions are on the arrow keys in [deli-counter](#deli-counter).
Waiting jobs notice a change on their next poll, within a few seconds.

- **Within a priority, first come, first served.** Normal is the default. Agents share the
  queue, so keep high for when you ask for it, or it stops meaning anything.
- **Running commands are never touched.** A high priority job waits for a slot like any other;
  it is just next. Pausing only stops new commands from starting, and a paused job holds no
  slot, memory or checkout lock. An agent's own time limit on a command keeps counting while it
  is paused.
- **Nothing waits forever.** After a job has waited 30 minutes, no new high priority job can go
  ahead of it. Moving a job down restarts that clock. `--move <job> top` overrides it.
- **A move is a one-time change of place.** A high priority job that arrives later still goes
  ahead of a normal job you moved to the top. To keep it there, make it high priority too.
- **Two runs in one checkout still never overlap.** Priority decides which of a checkout's
  waiting jobs goes next, even if a lower one had already claimed the checkout. If one is
  running, a high priority job waits for it, and meanwhile doesn't hold up other checkouts.
- **Light commands have their own line.** Order matters among light runs and among heavy
  runs, not between the two.

### Room for each job

A free slot is not enough to start. The command's CPU and memory must also fit beside what is
already running, so two of your heaviest jobs don't start together. The numbers come from what
this machine measured, in this order:

1. The worst of this command's last 5 good runs in this folder.
2. The same command in the same folder of another git worktree of the repository. A new
   worktree doesn't start from nothing.
3. Your estimate: `deli --cpu 4 --mem 2G -- npm test`. A bare memory number is MiB.
4. What is typical: the middle CPU use of everything measured here, and 512 MiB.

**An estimate only helps deli decide when to start.** It never limits, slows or stops the
command, and a measurement replaces it. A command that starts on an estimate is measured, so its
next run doesn't need one.

- **CPU:** the average cores of everything in the slots, plus the biggest single burst among
  them, must fit in the machine's cores. Jobs peak briefly and rarely at once, so reserving every
  peak would waste most of the machine. On 20 cores, two jobs that average 5 cores and peak at 16
  run one after the other, and either runs beside one that averages 2 and peaks at 8.
- **When cores are really free,** the CPU rule steps aside: a job that waits only for CPU starts
  once the machine's load plus the job's own average fits in the cores. The load is slow to show a
  new job, so for its first 2 minutes a running job's average counts on top.
- **Memory:** 120% of the measured peak, or the estimate as given.
- **More than the whole machine** means the job runs, but on its own.

**Small jobs go past large ones that don't fit yet,** for a limited time. The limit is how
long 95% of this machine's recorded runs take, and at most 30 minutes (30 minutes until there are
20 recorded runs). After that nothing behind the large job starts, running work drains, and the
large job is next. A job known to run longer than the limit never goes past.

- After the limit, a job still goes first if it won't hold the large one up: at its slowest recorded
  run it must end before the running jobs, at their fastest, make room. Without measurements it waits.
- Each large job has its own limit. It starts once deli finds that the job could go now but doesn't
  fit. A job that does fit is never passed, so everything behind it waits with it.
- Higher priority still goes first. Passing only happens where the next job in line can't start.
- A paused job holds nobody up. Pausing a job or moving it down restarts its limit.
- When other programs hold the memory, stopping the queue wouldn't free it. Smaller jobs then
  keep going for up to 30 minutes, after which the large job runs on its own with the memory
  there is.
- Light runs don't wait for CPU. They hold back only for a large job that is past its limit and
  short of memory.

### Programs left running

On Linux, daemons and emulators that detach from a command still count for it, in measurements
too. If they outlive the command, `deli --status` lists them:

```
left running by finished jobs:
  1.5G with swap · job 40204332 · java (pid 42875), java (pid 42912)
```

Their CPU and memory hold back further commands while another one is running. With nothing else
running a command starts anyway, so a forgotten daemon cannot stop the queue. deli never stops
these programs. It recognizes them by the `DELI_JOB` variable they inherit.

A build daemon, such as Gradle's, stays to serve later builds. While it works in the checkout of a
running command, it counts for that command, in measurements too. Otherwise a build that reuses a
daemon would look like the small program that asked for it, and skip the slots.

### With fleetctl

`fleetctl` does its own scheduling and gives local work to deli itself, so don't wrap it.
`deli -- fleetctl ...` prints a note and runs it directly, without a slot or lock. For local
work that should go first, use `DELI_PRIORITY=high fleetctl ...`. Estimates work the same way:
`DELI_CPU=4 DELI_MEM=2G fleetctl ...`. More generally, a `deli`
started from inside a running deli job uses that job's slot instead of queueing behind it. It
still waits for the checkout lock if it runs in a different checkout.

### Details

- With Python available, commands get ordered tickets. Each checkout admits its first
  waiting command first; commands holding their checkout lock enter an ordered lane for heavy
  slots or the light allowance. A blocked checkout does not hold up unrelated checkouts.
- Combined memory reservations must fit within 90% of RAM, and available memory must cover the
  next command, unfinished growth of active commands, and the remaining 10% headroom. Already
  resident memory is not counted twice, and a command using more than it reserved counts for
  what it uses, swapped-out memory included. Reservations reduce the risk of overload; they do
  not limit a running command.
- Light commands share an allowance of two concurrent runs, separate from the heavy slots.
  They also obey memory admission and checkout locks. The terminal, status command and
  dashboard explain whether a command is waiting for its checkout, its turn, memory, CPU, a slot,
  or the light allowance.
- Two runs in the same git checkout never overlap, even if slots are free. Agents in one
  checkout often share a test database or build folder. The one exception is
  [linters and type checkers](#beside-other-commands).
- The locks go away when the process dies, even if it's killed, so a crashed run never jams
  the queue.
- Changing the slot count takes effect within a few seconds. Lowering it doesn't stop anything
  already running; those runs just finish. With Python, new work waits until the total
  number of occupied slots falls below the new limit.

## Measuring a command: deli inspect

Not everything needs a slot. A one-file test on a 32-core machine can finish while it would
still be waiting in line. `deli inspect` measures a command on this machine, so deli can tell:

```bash
deli inspect -- npm test            # runs in the queue as usual, then prints what it used
deli inspect --show -- npm test     # what's saved for it, and its class here
deli inspect --list                 # everything measured on this machine
deli inspect --storage              # prune old data and show bytes, profiles and runs
deli inspect --forget -- npm test
```

![deli inspect showing one measured command and the list of everything measured](screenshots/deli-inspect.png)

It records wall time, CPU time, peak cores and peak memory of the whole process tree, and puts
the command in a class for this machine:

| class | means | limits (share of this machine) |
| --- | --- | --- |
| light | uses the shared light allowance instead of a heavy slot | under 15 s CPU, under 10% of cores on average (at least 1), peaks under 25% of cores (at least 2), under 5% of memory |
| medium | queue it | anything between |
| heavy | queue it | peaks at 50% of cores or more (at least 2), or 25% of memory or more |

### Two toggles

Both are machine-wide. Flip them with the `l` and `m` keys in deli-counter, or from the shell:

```bash
deli --skip-light off      # on (default) or off; no value prints the current setting
deli --auto-measure on     # on or off (default)
```

- **skip light** (on by default). Once a command is light, `deli -- <command>` from the same
  folder can run without a heavy slot, subject to the shared light allowance and memory. It
  still takes the checkout lock, so it never overlaps another run in the same checkout. These
  runs are always measured, so a test suite that grows past light goes back into the queue by itself. Turn it off to queue everything, as before.
- **auto-measure** (off by default). Every run through the queue is measured, not just
  `deli inspect` runs, so commands get a class without anyone asking. A new command still
  queues on its first run; only later runs can skip. With it off, only `deli inspect` adds
  profiles.

Each toggle is a file in `~/.local/state/deli` (`skip-light`, `auto-measure`) holding `on` or
`off`, so it survives a reboot. deli reads it when a run starts; runs already going are not
changed. With no file, `DELI_SKIP_LIGHT` and `DELI_AUTO_MEASURE` (`on`/`off`) set the value.

How profiles are kept:

- **Per machine.** Profiles live in `~/.local/state/deli/profiles-<machine>.json`, where
  `<machine>` is a short hash of the machine id (`/etc/machine-id`, or the hardware UUID on
  macOS). A home folder shared between machines never mixes their numbers.
- **Judged against this machine's size.** The file keeps raw numbers, not a class. The class is
  worked out each time from the current core count and memory. So 6 GB of peak memory is heavy
  on a 16 GB laptop but under the light limit on a 128 GB workstation, and a hardware upgrade
  reclassifies everything with no re-measuring.
- **Keyed by folder and exact arguments.** The key is the full path of the folder the command
  runs in, plus its exact arguments. Only a command's own profile can make it light; reservations
  also use other worktrees of the same repository. So `vitest run` in a project with 8000 tests and in one with
  30 tests are two profiles with their own classes, and so are `vitest run` at a repo root and in
  `packages/core`, or `vitest run` and `vitest run foo.test.ts`. Environment variables are not
  part of the key.
- **Worst of the last 5 good runs.** A warm-cache build can look light next to a cold one, so
  one heavy run is enough to keep a command queued. Failed runs aren't saved: a run that stops
  early looks lighter than it is.
- **Old numbers age out.** Runs older than 30 days are dropped, then any profile left with no
  runs. At most 1000 profiles are kept, most recently used first. Each profile holds at most 5
  small records, so the file stays small even with auto-measure on. Limits are enforced before
  every save. Interrupted temporary writes are removed on the next write or storage inspection.
  Profile-save or sampling errors produce a warning and preserve the command's exit code.

`deli inspect` needs python3 (see [Requirements](#requirements)). Without it, deli queues
everything as it always has.

Scheduling settings, inherited by each invocation:

| Variable | Default | Effect |
| --- | --- | --- |
| `DELI_PRIORITY` | `normal` | Priority when `--priority` is not given. |
| `DELI_AGING_SECONDS` | `1800` | How long a job can wait before new higher-priority jobs stop going ahead of it. Use the same setting across callers. |
| `DELI_SETTLE_SECONDS` | `120` | How long a running job's average CPU counts on top of the load, when deli checks whether cores are free. |
| `DELI_LIGHT_SLOTS` | `2` | Maximum concurrent light runs. Use the same setting across callers. |
| `DELI_MEMORY_FRACTION` | `0.9` | Fraction of RAM available for reservations; the remainder is headroom. Use the same setting across callers. |
| `DELI_UNKNOWN_MEMORY_MIB` | `512` | Initial reservation in MiB for commands without measurements; a positive integer. Measured commands use 120% of their worst recorded peak instead. |
| `DELI_CPU`, `DELI_MEM` | none | Estimates when `--cpu` and `--mem` are not given. |
| `DELI_MEMORY_CHECK` | `on` | Explicitly set `off` to use slot/allowance limits without memory admission. |
| `DELI_CPU_CHECK` | `on` | Set `off` to start commands without looking at CPU. |

CPU and memory waits are rechecked at the normal polling interval. With no memory readings, slot limits still apply.
Without Python, the original shell queue remains available, with polling rather than FIFO
admission and without CPU or memory reservations or light bypasses.

Environment variables, if you need them: `DELI_QUEUE_DIR` (where the queue keeps its files,
default `/tmp/deli-queue`), `DELI_QUEUE_SLOTS` (starting slot count if you never set one),
`DELI_QUEUE_POLL_SECONDS` (how often waiting runs check for a slot, default 5), `DELI_STATE_DIR`
(where profiles and toggles are kept, default `~/.local/state/deli`), `DELI_SKIP_LIGHT` and
`DELI_AUTO_MEASURE` (a toggle's value when its file doesn't exist).

## Getting agents to use it

Agents only use the queue if you tell them to. The Claude Code skill does this for Claude.
For other agents, or to be safe, add something like this to your `CLAUDE.md`, `AGENTS.md` or
`GEMINI.md`:

```markdown
# Heavy commands go through the deli
This machine runs many agents at once and kills overloaded work. Run anything CPU- or
memory-heavy (tests, typecheck, lint, builds, docker, headless browsers) as
`deli -- <command>`. It waits for a free counter slot, so give it a long timeout or run it in the
background. For a heavy command that is new here, add your best guess, such as `--cpu 8 --mem 4G`:
it helps the queue plan and never limits the command. A run that dies with no failed test is load: re-run it through the deli before debugging.
Leave the queue's order alone: no `--priority high`, `--move` or `--pause` unless the user asks for it.
```

## deli-counter

```bash
deli-counter           # full screen, updates every second
deli-counter --once    # print a snapshot and exit
deli-counter --demo    # try it with made-up jobs; your queue is not touched
```

The top line shows slots in use, how many runs are waiting, load, and free memory. The line
under it tells you in plain words whether the machine has room for more slots or is already
overloaded. The third line shows the two toggles. Press `?` in the dashboard for what every
number means.

Below that are the running jobs with their CPU and memory, the light runs, and the waiting jobs in
order. Each waiting job shows what it is waiting for: memory, CPU, a slot, its checkout, its turn
or being resumed.

Keys:

| key | does |
| --- | --- |
| `+` / `-` | more or fewer slots (for the whole machine) |
| `l` | skip light on or off (for the whole machine) |
| `m` | auto-measure on or off (for the whole machine) |
| `p` | pause or resume the whole queue; running commands finish |
| `↑` / `↓` | pick a waiting job (`Esc` to leave), then use the keys below |
| `Shift+↑` / `Shift+↓`, or `K` / `J` | move it up or down |
| `t` / `b` | move it to the top or bottom |
| `→` / `←` | raise or lower its priority |
| `Space` | pause or resume it |
| `Tab` | move into the finished list; arrows to scroll, `Enter` for details, `Esc` to leave |
| `[` / `]` | update the screen faster or slower |
| `r` | update now |
| `?` | help |
| `q` | quit |

The finished list only has runs that ended while the dashboard was open, and it can miss runs
shorter than a second or so.

## How it works

Everything is plain files in `/tmp/deli-queue`. Each slot is a lock file (`slot-1.lock`, ...)
that a run holds with `flock` while its command runs, plus an info file saying who has it.
The Python scheduler uses a random job ID for `job-<id>.json`, `wait-<id>.info`,
`wait-<id>.reason`, and `light-<id>.info`. The metadata stores tickets, CPU and memory reservations,
and a live job holds an exclusive lease on its metadata file. Creation and updates run under
the admission lock. The ticket is the order: moving a job or giving it priority rewrites
tickets, and waiting jobs reread theirs on every poll. A file named `paused` holds the whole
queue. The shell fallback uses a leased `shell-wait-*` file and shares the same
checkout and slot locks. Both types of wait records can be tracked across Linux PID namespaces.
Process measurements depend on the reader's PID namespace. Memory admission counts the full
reservation for jobs whose process trees it cannot identify safely.

You can upgrade to the version with priorities, or roll back from it, while commands are
running and waiting. Jobs already waiting under the older version keep their place: new high
priority jobs go ahead of them, but they can't be moved or paused themselves and they ignore a
paused queue. Before rolling back, resume anything that is paused.

The same goes for the version with CPU reservations. Jobs running under the version before it
count as typical ones until they end. Jobs waiting under it start strictly in order, without
looking at CPU, and small jobs don't go past them.

Drain running and queued commands before upgrading or rolling back between PID-based and
job-ID-based queue versions. Once the queue is idle, clear abandoned job, wait, and light
metadata from the outgoing version. Keep the queue directory and the shared lock files in place.
Command profiles live apart from the queue in `~/.local/state/deli`, because they must outlast a
reboot.

## Beside other commands

Linters and type checkers only read the checkout, so with Python available they don't wait for a
test or build there, and it doesn't wait for them. They still need memory, CPU and a slot. In one
checkout, one lint and one typecheck can run at a time.

- **Lint:** `eslint`, `oxlint` and `prettier --check`.
- **Typecheck:** `tsc`, `tsrs` and `vue-tsc` with `--noEmit`.
- **Package scripts** that run only those, such as `pnpm lint` or `pnpm --filter web run typecheck`.
  deli reads the script in `package.json` each time.

Anything else waits for the checkout as before. That includes options that write, such as `--fix`,
`--cache` or `--build`, scripts with a `pre` or `post` step, and scripts deli can't follow, such as
`turbo run lint`. A check that runs beside a build that rewrites source files can see them half-written.
`deli-inspect needs -- <command>` shows the decision as `beside`.

## Reliability checks

Run `python3 -m unittest discover -s tests -v`. The suite uses isolated temporary queue and
profile directories and covers concurrent scheduling, checkout exclusion, cancellation,
crashed waiters, slot changes, priorities, moving and pausing jobs, mixed old and new waiters,
the dashboard keys, fleetctl pass-through, bounded light runs, CPU and memory admission, estimates, profile retention and
measurement failures.
