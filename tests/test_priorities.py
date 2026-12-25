"""Priority, reordering, pausing and fleetctl pass-through. Isolated queues only."""
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import pty
import random
import re
import signal
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest

# Loaded by path so that discovery does not run the reliability tests a second time.
spec = importlib.util.spec_from_file_location('reliability_base', Path(__file__).with_name('test_reliability.py'))
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
ROOT, scheduler = base.ROOT, base.scheduler

# Waits for `release` in its folder, notes when it started, and fails if a run overlaps it.
RECORD = """
import os, sys, time
from pathlib import Path
name, wait = sys.argv[1], sys.argv[2] == 'wait'
busy = Path('../busy')
os.close(os.open(busy, os.O_CREAT | os.O_EXCL))
with open('../order', 'a') as f: f.write(name + '\\n')
while wait and not Path('release').exists(): time.sleep(.02)
time.sleep(.03)
busy.unlink()
"""


def waiting_job(name, seq, priority='normal', since=0, legacy=False):
    job = dict(id=name, ticket=seq, active=False, since=since)
    return job if legacy else dict(job, seq=seq, priority=priority)


class OrderTests(unittest.TestCase):
    def names(self, jobs):
        return ''.join(j['id'] for j in jobs)

    def test_place(self):
        queue = [waiting_job('h', 3, 'high'), waiting_job('a', 1), waiting_job('b', 2, legacy=True), waiting_job('z', 0, 'low')]
        for priority, expected in (('high', 'hNabz'), ('normal', 'habNz'), ('low', 'habzN')):
            self.assertEqual(self.names(scheduler.place(waiting_job('N', 9, priority), queue, 10, 100)), expected)

    def test_nobody_passes_a_job_that_has_waited_long_enough(self):
        queue = [waiting_job('a', 1, since=0), waiting_job('b', 2, since=50)]
        self.assertEqual(self.names(scheduler.place(waiting_job('H', 3, 'high'), queue, 99, 100)), 'Hab')
        self.assertEqual(self.names(scheduler.place(waiting_job('H', 3, 'high'), queue, 100, 100)), 'aHb')

    def test_numbers_follow_any_order_and_never_touch_legacy_tickets(self):
        rng = random.Random(1)
        for _ in range(500):
            order = [waiting_job(str(n), n, legacy=rng.random() < .4) for n in range(8)]
            for _ in range(5):
                movable = [j for j in order if not scheduler.is_legacy(j)]
                if movable:
                    job = rng.choice(movable)
                    order.remove(job)
                    order.insert(rng.randrange(len(order) + 1), job)
                scheduler.number(order)
                self.assertTrue(all(j['ticket'] == int(j['id']) for j in order if 'seq' not in j))
                self.assertEqual(scheduler.in_order(order), order)
                self.assertEqual(len({j['ticket'] for j in order}), len(order))


class BesideTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        subprocess.run(['git', 'init', '-q', self.root], check=True)
        self.package('.', lint='oxlint src', all='pnpm -r typecheck', typecheck='pnpm -r run typecheck',
                     both='oxlint && tsc --noEmit', fix='oxlint --fix', turbo='turbo run lint', piped='oxlint | tee log',
                     build='tsc -p .', loop='pnpm loop')
        self.package('web', '@x/web', typecheck='tsc -p tsconfig.json --noEmit')
        self.package('api', '@x/api', typecheck='tsrs --noEmit', lint='eslint .', prelint='node build.mjs')

    def package(self, folder, name='root', **scripts):
        (self.root / folder).mkdir(exist_ok=True)
        (self.root / folder / 'package.json').write_text(json.dumps(dict(name=name, scripts=scripts)))

    def lane(self, command, folder='.'):
        return base.inspect.beside(command.split(), str(self.root / folder))

    def test_commands_that_only_read(self):
        for command, lane in (
                ('eslint .', 'lint'), ('pnpm exec oxlint a.ts b.ts', 'lint'), ('npx prettier --check .', 'lint'),
                ('tsc --noEmit -p .', 'types'), ('pnpm lint', 'lint'), ('npm run lint', 'lint'),
                ('pnpm run both', 'types'), ('pnpm all', 'types'), ('pnpm typecheck', 'types'),
                ('corepack pnpm --fail-if-no-match --filter web --filter @x/api run typecheck', 'types'),
                ('npm run typecheck -w @x/web', 'types'), ('pnpm run lint src/a.ts', 'lint'),
                ('/usr/bin/python3 -I -B /fleet/mcp/admitted.py pnpm lint', 'lint')):
            self.assertEqual(self.lane(command), lane, command)
        self.assertEqual(self.lane('pnpm typecheck', 'web'), 'types')

    def test_anything_that_may_write_or_is_unclear_waits(self):
        for command in ('eslint --fix .', 'eslint . --cache', 'eslint -o out.txt .', 'prettier .', 'prettier --write .',
                        'tsc', 'tsc -b --noEmit', 'tsc --noEmit false', 'tsc --noEmit --watch', 'pnpm fix', 'pnpm turbo',
                        'pnpm piped', 'pnpm build', 'pnpm loop', 'pnpm lint --fix', 'npm run lint -- --fix', 'npm lint',
                        'pnpm -r lint', 'pnpm --filter ./web typecheck', 'pnpm --filter web... typecheck',
                        'pnpm --filter nobody typecheck', 'pnpm missing', 'pnpm -C web typecheck', 'pnpm test', 'pnpm', 'cargo clippy',
                        './gradlew lint', 'bash -c oxlint', 'python3 -I -B', 'python3 -I -B admitted.py'):
            self.assertIsNone(self.lane(command), command)


class PriorityTests(base.QueueTests):
    # Reuse the helpers without repeating the inherited tests.
    for _name in dir(base.QueueTests):
        if _name.startswith('test_'):
            locals()[_name] = None

    def setUp(self):
        super().setUp()
        for name in ('DELI_JOB', 'DELI_PRIORITY', 'DELI_AGING_SECONDS'):
            self.env.pop(name, None)
        legacy = self.root / 'legacy'
        legacy.mkdir()
        shutil.copy(ROOT / 'tests' / 'legacy-scheduler', legacy / 'deli-scheduler')
        for name in ('deli-inspect', 'deli-counter'):
            (legacy / name).symlink_to(ROOT / name)
        self.legacy = legacy / 'deli-scheduler'

    def spawn(self, argv, cwd, env=None):
        (self.root / cwd).mkdir(exist_ok=True)
        child = subprocess.Popen([str(a) for a in argv], cwd=self.root / cwd, env=env or self.env, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.children.append(child)
        return child

    def queue_up(self, name, *options, cwd=None, wait=False, legacy=False, env=None):
        """Queue a recording job and return once it is in the queue (or already done)."""
        command = [sys.executable, '-c', RECORD, name, 'wait' if wait else 'go']
        front = [sys.executable, self.legacy, 'run', '', 'off', '--'] if legacy else [ROOT / 'deli', *options, '--']
        child = self.spawn([*front, *command], cwd or name, env)
        self.wait_for(lambda: self.job_path(child.pid) or child.poll() is not None)
        return child

    def busy_queue(self):
        first = self.queue_up('first', wait=True)
        self.wait_for(lambda: len(self.active()) == 1)
        return first

    def deli(self, *args, rc=0):
        done = subprocess.run([str(ROOT / 'deli'), *map(str, args)], env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, rc, done.stderr)
        return done.stdout + done.stderr

    def order(self):
        path = self.root / 'order'
        return path.read_text().split() if path.exists() else []

    def drain(self, *children):
        self.release('first')
        for child in children:
            self.finish(child)
        self.assertEqual(self.jobs(), [])
        return self.order()

    def reason_of(self, child):
        path = self.wait_path(child.pid, 'reason')
        return path.read_text() if path and path.exists() else ''

    def test_high_priority_goes_first_and_equals_keep_their_order(self):
        jobs = [self.busy_queue()]
        for name, *options in (('low', '--priority', 'low'), ('n1',), ('n2',), ('h1', '--priority', 'high'),
                               ('h2', '--label', 'urgent', '--priority', 'high'), ('n3',)):
            jobs.append(self.queue_up(name, *options))
        self.assertIsNone(jobs[0].poll())  # the running job is never disturbed
        lines = re.findall(r'#(\d) \[(\w+)\]', self.deli('--status'))
        self.assertEqual(lines, [('1', 'high'), ('2', 'high'), ('3', 'normal'), ('4', 'normal'), ('5', 'normal'), ('6', 'low')])
        self.assertEqual(self.drain(*jobs), ['first', 'h1', 'h2', 'n1', 'n2', 'n3', 'low'])

    def test_moving_and_reprioritizing_waiting_jobs(self):
        first = self.busy_queue()
        a, b, c, d = (self.queue_up(name) for name in 'abcd')
        self.wait_for(lambda: 'position 4' in self.reason_of(d))  # already in its wait loop
        self.assertIn('number 1 of 4', self.deli('--move', d.pid, 'top'))
        self.deli('--move', self.job_path(a.pid).stem[4:14], 'bottom')
        self.deli('--move', c.pid, 'up')
        self.deli('--set-priority', a.pid, 'high')
        self.deli('--move', a.pid, 'down')
        self.assertEqual(self.drain(first, a, b, c, d), ['first', 'd', 'a', 'c', 'b'])

    def test_requests_that_cannot_work_say_why(self):
        first = self.busy_queue()
        old = self.queue_up('old', legacy=True)
        self.assertIn('already running', self.deli('--move', first.pid, 'top', rc=2))
        self.assertIn('older deli', self.deli('--pause', old.pid, rc=2))
        self.assertIn('no job', self.deli('--move', '999999999', 'top', rc=2))
        self.assertIn('one of', self.deli('--move', old.pid, 'sideways', rc=2))
        self.assertIn('priority must be', self.deli('--priority', 'urgent', '--', 'true', rc=2))
        self.drain(first, old)

    def test_aging_stops_a_stream_of_high_priority_jobs(self):
        jobs = [self.busy_queue(), self.queue_up('n')]
        # Each job applies its own limit when it queues, so a slow machine cannot age `n` before h1.
        jobs.append(self.queue_up('h1', '--priority', 'high'))
        self.env['DELI_AGING_SECONDS'] = '.5'
        time.sleep(.6)
        jobs += [self.queue_up(name, '--priority', 'high') for name in ('h2', 'h3')]
        self.assertEqual(self.drain(*jobs), ['first', 'h1', 'n', 'h2', 'h3'])

    def test_linters_run_beside_a_test_but_take_turns_with_each_other(self):
        self.env['DELI_QUEUE_SLOTS'] = '4'
        tools = self.root / 'tools'
        tools.mkdir()
        for tool in ('oxlint', 'tsc'):
            (tools / tool).write_text('#!/bin/sh\nwhile [ ! -e "$1.go" ]; do sleep .02; done\n')
            (tools / tool).chmod(0o755)
        test = self.queue_up('test', cwd='shared', wait=True)
        self.wait_for(lambda: len(self.active()) == 1)
        lint = self.spawn([ROOT / 'deli', '--', tools / 'oxlint', 'one'], 'shared')
        types = self.spawn([ROOT / 'deli', '--', tools / 'tsc', 'one', '--noEmit'], 'shared')
        self.wait_for(lambda: len(self.active()) == 3)
        again = self.spawn([ROOT / 'deli', '--', tools / 'oxlint', 'two'], 'shared')
        other = self.queue_up('other', cwd='shared')
        for child in (again, other):
            self.wait_for(lambda: 'waiting for its checkout' in self.reason_of(child))
        (self.root / 'shared' / 'two.go').touch()
        (self.root / 'shared' / 'one.go').touch()
        for child in (lint, types, again):
            self.finish(child)
        self.assertIn('waiting for its checkout', self.reason_of(other))
        self.release('shared')
        self.finish(test)
        self.finish(other)

    def test_high_priority_takes_the_checkout_from_a_waiting_job(self):
        first = self.busy_queue()
        a = self.queue_up('a', cwd='shared')
        self.wait_for(lambda: 'waiting for a slot' in self.reason_of(a))  # it holds the checkout lock
        h = self.queue_up('h', '--priority', 'high', cwd='shared')
        self.wait_for(lambda: 'checkout' in self.reason_of(a) and 'slot' in self.reason_of(h))
        self.assertEqual(self.drain(first, a, h), ['first', 'h', 'a'])

    def test_high_priority_waits_for_a_running_checkout_without_blocking_others(self):
        self.env['DELI_QUEUE_SLOTS'] = '2'
        a = self.blocked('shared')
        self.wait_for(lambda: len(self.active()) == 1)
        h = self.queue_up('h', '--priority', 'high', cwd='shared')
        self.wait_for(lambda: 'checkout' in self.reason_of(h))
        self.finish(self.queue_up('other'))
        self.assertIsNone(h.poll())
        self.assertEqual(len(self.active()), 1)
        self.release('shared')
        self.finish(a)
        self.finish(h)

    def test_cancelling_a_moved_job(self):
        first = self.busy_queue()
        a, b = self.queue_up('a'), self.queue_up('b')
        self.deli('--move', b.pid, 'top')
        b.terminate()
        self.finish(b, 143)
        self.assertEqual(self.drain(first, a), ['first', 'a'])
        self.assertEqual(list(self.queue.glob('wait-*')), [])

    def test_old_and_new_waiters_share_one_order(self):
        first = self.busy_queue()
        jobs = {name: self.queue_up(name, legacy=name.startswith('old')) for name in ('n1', 'old1', 'n2', 'old2', 'n3')}
        jobs['h'] = self.queue_up('h', '--priority', 'high')
        self.deli('--move', jobs['n3'].pid, 'top')
        self.deli('--move', jobs['n1'].pid, 'bottom')
        jobs['old3'] = self.queue_up('old3', legacy=True)
        self.assertEqual(self.drain(first, *jobs.values()), ['first', 'n3', 'h', 'old1', 'n2', 'old2', 'n1', 'old3'])

    def test_random_mixed_queue_drains_without_overlap_or_deadlock(self):
        rng = random.Random(7)
        jobs = [self.busy_queue()]
        for n in range(12):
            legacy = rng.random() < .4
            # Two shared checkouts, so checkout order and slot order interact.
            job = self.queue_up(f'j{n}', *([] if legacy else ['--priority', rng.choice(['low', 'normal', 'high'])]),
                                cwd=rng.choice(['x', 'y', f'j{n}']), legacy=legacy)
            jobs.append(job)
            if not legacy:
                self.deli('--move', job.pid, rng.choice(['top', 'up', 'down', 'bottom']))
        self.assertEqual(len(self.drain(*jobs)), 13)

    def test_pausing_one_job_lets_others_past_even_in_its_checkout(self):
        first = self.busy_queue()
        a, b, old = self.queue_up('a', cwd='shared'), self.queue_up('b', cwd='shared'), self.queue_up('old', cwd='shared', legacy=True)
        self.deli('--pause', a.pid)
        self.wait_for(lambda: 'paused' in self.reason_of(a))
        self.assertIn('paused; to resume', self.deli('--status'))
        self.release('first')
        for child in (first, b, old):
            self.finish(child)
        self.assertIsNone(a.poll())
        self.deli('--resume', a.pid)
        self.finish(a)
        self.assertEqual(self.order()[-1], 'a')

    def test_pausing_the_queue_holds_everything_but_running_jobs(self):
        first = self.busy_queue()
        self.deli('--pause')
        shell = self.root / 'shell' / 'deli'
        shell.parent.mkdir()
        shutil.copy2(ROOT / 'deli', shell)
        h = self.queue_up('h', '--priority', 'high')
        fallback = self.spawn([shell, '--', 'true'], 'shell')
        self.assertIn('PAUSED', self.deli('--status'))
        self.release('first')
        self.finish(first)
        self.wait_for(lambda: 'whole queue is paused' in self.reason_of(h))
        time.sleep(.2)
        self.assertIsNone(h.poll())
        self.assertIsNone(fallback.poll())
        self.deli('--resume')
        self.finish(h)
        self.finish(fallback)

    def fleetctl(self, body):
        path = self.root / 'bin' / 'fleetctl'
        path.parent.mkdir(exist_ok=True)
        path.write_text('#!/usr/bin/env bash\n' + body)
        path.chmod(0o755)
        self.env['PATH'] = f'{path.parent}:{os.environ["PATH"]}'
        return path

    def test_fleetctl_runs_directly_with_arguments_output_and_exit_code(self):
        path = self.fleetctl('printf "<%s>" "$@"; echo err >&2; cat; echo "$DELI_PRIORITY"; exit 37\n')
        first = self.busy_queue()
        for command in ('fleetctl', path):
            for front in ([], ['inspect']):
                done = subprocess.run([str(ROOT / 'deli'), *front, '--priority', 'high', '--', str(command), '--remote', '--', 'a b', '', '*'],
                                      cwd=self.root / 'first', env=self.env, input='typed', capture_output=True, text=True, timeout=10)
                self.assertEqual(done.returncode, 37)
                self.assertEqual(done.stdout, '<--remote><--><a b><><*>typedhigh\n')
                self.assertIn('leave out', done.stderr)
                self.assertTrue(done.stderr.endswith('err\n'))
        self.assertEqual(len(self.jobs()), 1)
        self.drain(first)

    def test_fleetctl_receives_signals(self):
        self.fleetctl('trap "echo stopped; exit 9" TERM; echo ready; while :; do sleep .05; done\n')
        child = self.spawn([ROOT / 'deli', '--', 'fleetctl'], 'a')
        self.assertEqual(child.stdout.readline(), 'ready\n')
        child.send_signal(signal.SIGTERM)
        out, _ = self.finish(child, 9)
        self.assertEqual(out, 'stopped\n')

    def test_fleetctl_queues_its_local_work_once(self):
        self.fleetctl(f'exec {ROOT}/deli -- "$@"\n')
        inside = f"import json, pathlib; print(len(list(pathlib.Path({str(self.queue)!r}).glob('job-*.json'))))"
        # Wrapped directly, and hidden in a shell that already holds the only slot and the checkout.
        for command in (['fleetctl', sys.executable, '-c', inside],
                        ['bash', '-c', 'fleetctl "$@"', '-', sys.executable, '-c', inside]):
            out, _ = self.finish(self.spawn([ROOT / 'deli', '--', *command], 'a'))
            self.assertEqual(out, '1\n')

    def test_job_inside_a_job_still_respects_another_checkout(self):
        self.env['DELI_QUEUE_SLOTS'] = '2'
        a = self.blocked('a')
        self.wait_for(lambda: len(self.active()) == 1)
        (self.root / 'b').mkdir()
        b = self.spawn([ROOT / 'deli', '--', 'bash', '-c', f'cd ../a && {ROOT}/deli -- echo ran'], 'b')
        self.wait_for(lambda: len(self.active()) == 2)
        time.sleep(.3)
        self.assertIsNone(b.poll())
        self.release('a')
        self.finish(a)
        self.assertEqual(self.finish(b)[0], 'ran\n')

    @unittest.skipIf(base.inspect.dc.curses is None, 'needs curses')
    def test_dashboard_keys(self):
        first = self.busy_queue()
        a, b, c = (self.queue_up(name) for name in 'abc')
        pid, terminal = pty.fork()
        if pid == 0:
            os.execve(sys.executable, [sys.executable, str(ROOT / 'deli-counter'), '-n', '.25'], dict(self.env, TERM='xterm'))
        fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 120, 0, 0))
        screen = []

        def read():
            try:
                while chunk := os.read(terminal, 65536):
                    screen.append(chunk)
            except OSError:
                pass
        reader = threading.Thread(target=read)
        reader.start()

        def shown(text):
            self.wait_for(lambda: text.encode() in b''.join(screen))

        def record(child):
            return next((j for j in self.jobs() if j['pid'] == child.pid), {})

        def order():
            return [j['pid'] for j in scheduler.in_order(self.jobs())]
        try:
            shown('WAITING')
            for keys, check in ((b'\x1bOA\x1b[1;2A', lambda: order() == [a.pid, c.pid, b.pid]),    # up picks the last; Shift+up
                                (b't', lambda: order() == [c.pid, a.pid, b.pid]),
                                (b'\x1bOB\x1bOC', lambda: record(a).get('priority') == 'high' and order()[0] == a.pid),  # down, right
                                (b'J', lambda: order() == [c.pid, a.pid, b.pid]),
                                (b' ', lambda: record(a).get('paused')),
                                (b' ', lambda: record(a).get('paused') is False),
                                (b'p', lambda: (self.queue / 'paused').exists()),
                                (b'p', lambda: not (self.queue / 'paused').exists())):
                os.write(terminal, keys)
                self.wait_for(check)
            os.write(terminal, b'\x1b')  # leaves the list
            time.sleep(.4)
            os.write(terminal, b'q')
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 0)
            pid = 0
        finally:
            if pid:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            reader.join(5)
            os.close(terminal)
        self.assertEqual(self.drain(first, a, b, c), ['first', 'c', 'a', 'b'])


if __name__ == '__main__':
    unittest.main()
