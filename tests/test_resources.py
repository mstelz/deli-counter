"""CPU and memory reservations, estimates, and letting small jobs past a large one. Isolated queues only."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import types
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('priorities_base', Path(__file__).with_name('test_priorities.py'))
priorities = importlib.util.module_from_spec(spec)
spec.loader.exec_module(priorities)
base = priorities.base
ROOT, scheduler, inspect = base.ROOT, base.scheduler, base.inspect
GIB = 1 << 30

# Runs a scheduler from its file on a pretend machine, so results do not depend on the real one.
MACHINE = """
import importlib.machinery, importlib.util, json, os, sys
from pathlib import Path
loader = importlib.machinery.SourceFileLoader('scheduler', sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
original = m.load_inspect
def pretend():
    inspector = original()
    inspector.dc.NCPU = 20
    inspector.dc.machine = lambda: json.loads(Path(os.environ['PRETEND']).read_text())
    inspector.dc.read_procs = lambda: {}
    return inspector
m.load_inspect = pretend
sys.exit(m.Scheduler('run', '', os.environ['DELI_SKIP_LIGHT'], sys.argv[2:]).run())
"""


def job(cpu, peak=None, **more):
    return dict(cpu=cpu, peak=peak or cpu, **more)


class CpuTests(unittest.TestCase):
    def test_averages_and_one_burst_must_fit(self):
        # Averages and peaks as recorded: two of the heaviest, a heavy and a typical, three typical.
        heavy, typical = job(5, 16), job(2, 7.5)
        self.assertIn('CPU', scheduler.cpu_reason(heavy, [heavy], 20))
        self.assertEqual(scheduler.cpu_reason(typical, [heavy], 20), '')
        self.assertEqual(scheduler.cpu_reason(typical, [typical, typical], 20), '')
        self.assertEqual(scheduler.cpu_reason(job(64), [], 20), '')
        self.assertIn('CPU', scheduler.cpu_reason(job(64), [job(.1)], 20))

    def test_a_job_that_outgrew_its_estimate_counts_for_what_it_uses(self):
        active = [dict(pid=1, memory=100)]
        machine = dict(mem_total=1000, mem_avail=1000)
        self.assertEqual(scheduler.memory_reason(300, active, machine, {(None, 1): 100}), '')
        self.assertIn('reservations', scheduler.memory_reason(300, active, machine, {(None, 1): 700}))


class RoomTests(unittest.TestCase):
    """The passing rules on made-up jobs, without waiting for real clocks."""

    def room(self, active, available=16 * GIB, limit=300):
        dc = types.SimpleNamespace(NCPU=20, read_procs=dict, children_map=lambda procs: {}, tree=lambda pid, kids: [],
                                   machine=lambda: dict(mem_total=16 * GIB, mem_avail=available))
        s = types.SimpleNamespace(dc=dc, usual=job(1, 2, wall=60), check_memory=True, check_cpu=True, fraction=.9,
                                  aging=1800, pass_limit=limit, pid_namespace='here')
        return scheduler.Room(s, [dict(j, active=True) for j in active])

    def one(self, cpu, gib=1, lane='slot', wall=60, waited=None, room=None, **more):
        extra = {} if waited is None else dict(short=time.time() - waited)
        return job(cpu, memory=gib * GIB, lane=lane, wall=wall, pid=7, **extra, **more)

    def test_a_small_job_passes_a_large_one_until_the_limit(self):
        room = self.room([self.one(12)])
        small = self.one(2)
        self.assertEqual(room.held_by(small, [self.one(12, waited=299)]), '')
        self.assertIn('position 2', room.held_by(small, [self.one(12, waited=301)]))
        # Not yet seen to be blocked, or queued by an older deli: no passing.
        self.assertIn('position 2', room.held_by(small, [self.one(12)]))
        # Known to run longer than the large job may be held up for.
        self.assertIn('position 2', room.held_by(self.one(2, wall=301), [self.one(12, waited=1)]))
        # A job ahead that fits is never passed.
        self.assertIn('position 2', room.held_by(small, [self.one(3, waited=1)]))

    def test_light_jobs_only_wait_for_a_large_job_short_of_memory(self):
        room = self.room([self.one(12, 9)])
        light = self.one(1, lane='light')
        self.assertEqual(room.held_by(light, [self.one(12, waited=5000)]), '')
        self.assertEqual(room.held_by(light, [self.one(1, 8, waited=299)]), '')
        self.assertIn('larger job', room.held_by(light, [self.one(1, 8, waited=301)]))
        self.assertEqual(room.shortage(self.one(20, lane='light')), '')

    def test_memory_held_by_other_programs_does_not_stop_the_queue(self):
        large = self.one(1, 8)
        busy, idle = self.room([self.one(1)], available=4 * GIB), self.room([], available=4 * GIB)
        # Holding work back would not free that memory, so others go first for longer.
        self.assertEqual(busy.held_by(self.one(1), [dict(large, short=time.time() - 1700)]), '')
        self.assertIn('available', idle.shortage(dict(large, short=time.time() - 1700)))
        # In the end it goes on its own rather than never.
        overdue = dict(large, short=time.time() - 1801)
        self.assertIn('position 2', busy.held_by(self.one(1), [overdue]))
        self.assertIn('available', busy.shortage(overdue))
        self.assertEqual(idle.shortage(overdue), '')

    def test_larger_than_the_machine_runs_alone(self):
        for huge in (self.one(64), self.one(1, 64)):
            self.assertEqual(self.room([]).shortage(huge), '')
            self.assertTrue(self.room([self.one(1)]).shortage(huge))
            self.assertTrue(self.room([huge]).shortage(self.one(1)))


class EstimateTests(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual([inspect.read_size(t) for t in ('2048', '2G', '2GiB', '2gb', '512M', '', None)],
                         [2 * GIB] * 4 + [GIB // 2, None, None])
        for bad in ('0', '-1', '2T', '1.5G', 'lots'):
            with self.assertRaises(ValueError):
                inspect.read_size(bad)
        for bad in ('0', '1.5', '-2', 'x'):
            with self.assertRaises(ValueError):
                inspect.read_cores(bad)


class ResourceTests(priorities.PriorityTests):
    # Reuse the helpers without repeating the inherited tests.
    for _name in dir(priorities.PriorityTests):
        if _name.startswith('test_'):
            locals()[_name] = None

    def setUp(self):
        super().setUp()
        self.runner = self.root / 'runner.py'
        self.runner.write_text(MACHINE)
        machine = self.root / 'machine.json'
        machine.write_text(json.dumps(dict(mem_total=16 * GIB, mem_avail=16 * GIB)))
        for name in ('DELI_CPU', 'DELI_MEM', 'DELI_CPU_CHECK', 'DELI_UNKNOWN_MEMORY_MIB'):
            self.env.pop(name, None)
        self.env.update(PRETEND=str(machine), DELI_MEMORY_CHECK='on', DELI_QUEUE_SLOTS='3')
        previous = self.root / 'previous'
        previous.mkdir()
        shutil.copy(ROOT / 'tests' / 'previous-scheduler', previous / 'deli-scheduler')
        for name in ('deli-inspect', 'deli-counter'):
            (previous / name).symlink_to(ROOT / name)
        self.previous = previous / 'deli-scheduler'

    def code(self, name):
        return [sys.executable, '-c', "import sys, time; from pathlib import Path\n"
                "open('../order', 'a').write(sys.argv[1] + '\\n')\n"
                "while not Path('release').exists(): time.sleep(.02)", name]

    def go(self, name, cpu=None, mem=None, released=False, version=None, **env):
        """Queue a job on the pretend machine. It runs until released."""
        (self.root / name).mkdir(exist_ok=True)
        if released:
            self.release(name)
        env = dict(self.env, **env, **({'DELI_CPU': str(cpu)} if cpu else {}), **({'DELI_MEM': mem} if mem else {}))
        child = self.spawn([sys.executable, self.runner, version or ROOT / 'deli-scheduler', *self.code(name)], name, env)
        self.wait_for(lambda: self.job_path(child.pid) or child.poll() is not None)
        return child

    def measured(self, name, cpu, peak, gib=1, wall=100):
        """Save a profile for the job `go` would start under this name."""
        cwd = str(self.root / name)
        with patch.object(inspect, 'STATE_DIR', str(self.state)), inspect.Store(write=True) as st:
            st.profiles[inspect.key_of(cwd, self.code(name))] = dict(
                cwd=cwd, argv=self.code(name),
                runs=[dict(at=int(time.time()), wall=wall, cpu=cpu * wall, peak_cores=peak, peak_mem=gib * GIB, exit=0)])

    def running(self, child):
        return any(j['pid'] == child.pid for j in self.active())

    def wait_running(self, *children):
        self.wait_for(lambda: all(map(self.running, children)))

    def end(self, name, child):
        self.release(name)
        self.finish(child)

    def test_two_heavy_jobs_do_not_start_together_and_a_small_one_passes(self):
        self.measured('h1', 5, 16)
        self.measured('h2', 5, 16)
        first = self.go('h1')
        self.wait_running(first)
        second = self.go('h2')
        self.wait_for(lambda: 'waiting for CPU' in self.reason_of(second))
        self.finish(self.go('small', 2, released=True))
        self.assertTrue(self.running(first))
        self.assertFalse(self.running(second))
        self.end('h1', first)
        self.wait_running(second)
        self.end('h2', second)

    def test_a_large_job_starts_in_time_under_a_steady_stream(self):
        self.env.update(DELI_AGING_SECONDS='1.5', DELI_QUEUE_SLOTS='4')
        first = self.go('s0', 6)
        self.wait_running(first)
        large = self.go('large', 20)
        self.wait_for(lambda: 'CPU' in self.reason_of(large))
        blocked, passed, small = time.time(), 0, [('s0', first)]
        # Always two small jobs around, one of them running.
        for n in range(1, 40):
            small.append((f's{n}', self.go(f's{n}', 6)))
            time.sleep(.1)
            self.wait_for(lambda: self.running(small[0][1]) or self.running(large))
            if self.running(large):
                break
            self.end(*small.pop(0))
            passed += 1
        self.wait_running(large)
        self.assertGreater(passed, 2)
        self.assertLess(time.time() - blocked, 6)
        self.assertFalse(any(self.running(child) for _, child in small))
        self.end('large', large)
        for waiting in small:
            self.end(*waiting)

    def test_an_oversized_estimate_runs_alone(self):
        small = self.go('small', 1)
        self.wait_running(small)
        for name, options in (('cores', dict(cpu=500)), ('memory', dict(mem='900G'))):
            huge = self.go(name, **options)
            self.wait_for(lambda: self.reason_of(huge))
            self.assertFalse(self.running(huge))
            self.end('small', small)
            self.wait_running(huge)
            (self.root / 'small' / 'release').unlink()
            small = self.go('small', 1)
            self.wait_for(lambda: self.reason_of(small))
            self.assertFalse(self.running(small))
            self.release(name)
            _, err = self.finish(huge)
            self.assertIn('run on its own', err)
            self.wait_running(small)
        self.end('small', small)

    def test_measurement_replaces_a_wrong_estimate(self):
        def record():
            job, = self.jobs()
            return job
        first = self.go('a', 18, '12G')
        self.assertEqual((record()['cpu'], record()['memory']), (18, 12 * GIB))
        self.wait_running(first)
        time.sleep(.2)
        self.release('a')
        _, err = self.finish(first)
        self.assertIn('from the given estimate', err)
        (self.root / 'a' / 'release').unlink()
        again = self.go('a', 18, '12G')  # measured without being asked, because it was only a guess
        self.assertLess(record()['cpu'], 2)
        self.assertLess(record()['memory'], GIB)
        self.release('a')
        self.assertIn('measured, worst of 1', self.finish(again)[1])

    def test_estimates_reach_only_the_job_they_are_for(self):
        show = [sys.executable, '-c', "import os; print(os.environ.get('DELI_CPU'), os.environ.get('DELI_MEM'))"]
        child = self.spawn([ROOT / 'deli', '--mem', '64M', '--cpu', '1', '--', *show], 'a')
        out, err = self.finish(child)
        self.assertEqual(out, 'None None\n')
        self.assertIn('reserving 1.0 cores', err)
        for bad in (['--cpu', 'many'], ['--mem', '1.5G']):
            _, err = self.finish(self.spawn([ROOT / 'deli', *bad, '--', 'true'], 'a'), 2)
            self.assertIn('estimate must', err)

    def test_other_worktrees_of_a_repository_share_measurements(self):
        repo, tree = self.root / 'repo', self.root / 'tree'
        git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', '-C', repo]
        subprocess.run(['git', 'init', '-q', repo], check=True)
        (repo / 'sub').mkdir()
        (repo / 'sub' / 'file').touch()
        for args in (['add', '.'], ['commit', '-qm', 'x'], ['worktree', 'add', '-q', tree]):
            subprocess.run([*git, *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def need(folder, *argv):
            return json.loads(subprocess.check_output([ROOT / 'deli-inspect', 'needs', '--', *argv], cwd=folder,
                                                      env=dict(self.env, DELI_CPU='9'), text=True))
        subprocess.run([ROOT / 'deli-inspect', 'run', '--quiet', '--', 'sleep', '.1'], cwd=repo / 'sub', env=self.env, check=True)
        self.assertEqual(need(repo / 'sub', 'sleep', '.1')['source'], 'measured')
        other = need(tree / 'sub', 'sleep', '.1')
        self.assertEqual(other['source'], 'measured in another worktree')
        self.assertLess(other['cpu'], 9)
        self.assertEqual(other['class'], 'unknown')  # only its own runs let it skip the slot
        self.assertEqual(need(tree, 'sleep', '.1')['source'], 'estimated')  # another folder is another command
        self.assertEqual(need(tree / 'sub', 'sleep', '.2')['cpu'], 9)

    def test_priority_moves_and_pausing_still_hold(self):
        first = self.go('first', 12)
        self.wait_running(first)
        large = self.go('large', 12)
        self.wait_for(lambda: 'CPU' in self.reason_of(large))
        rival = self.go('rival', 12, DELI_PRIORITY='high')
        self.wait_for(lambda: 'CPU' in self.reason_of(rival))
        self.deli('--pause')
        paused = self.go('paused', 1, released=True)
        self.deli('--pause', paused.pid)
        self.deli('--resume')
        self.finish(self.go('small', 1, released=True))
        self.assertIsNone(paused.poll())
        self.deli('--resume', paused.pid)
        self.finish(paused)
        self.deli('--pause')
        held = self.go('held', 1, released=True)
        self.wait_for(lambda: 'whole queue is paused' in self.reason_of(held))
        self.deli('--resume')
        self.finish(held)
        self.end('first', first)
        self.wait_running(rival)  # high priority goes before the large job that waited longer
        self.assertFalse(self.running(large))
        self.end('rival', rival)
        self.wait_running(large)
        self.end('large', large)
        order = self.order()
        self.assertLess(order.index('small'), order.index('paused'))

    def test_jobs_of_the_previous_version_share_the_queue(self):
        old = self.go('old', version=self.previous)
        self.wait_running(old)
        self.assertNotIn('cpu', self.jobs()[0])
        a = self.go('a', 15)
        self.wait_running(a)  # the old job counts as a typical one, so there is room
        big = self.go('big', 15)
        self.wait_for(lambda: 'CPU' in self.reason_of(big))
        old2 = self.go('old2', version=self.previous)
        self.wait_for(lambda: 'position 2' in self.reason_of(old2))  # the old rules: strictly in order
        small = self.go('small', 1, released=True)
        self.wait_for(lambda: 'position' in self.reason_of(small))  # never past an old one
        self.end('old', old)
        self.assertFalse(self.running(big))
        self.end('a', a)
        self.wait_running(big, old2)
        self.finish(small)
        self.end('big', big)
        self.end('old2', old2)
        self.assertEqual(self.jobs(), [])

    def test_random_mix_of_three_versions_drains(self):
        import random
        rng = random.Random(3)
        self.env['DELI_AGING_SECONDS'] = '.5'
        jobs = [self.go('gate', 20)]
        self.wait_running(jobs[0])
        for n in range(14):
            version = rng.choice([None, None, self.previous, self.legacy])
            jobs.append(self.go(f'j{n}', rng.choice([1, 6, 15, 40]), rng.choice(['100M', '9G', '40G']), released=True,
                                version=version, DELI_PRIORITY=rng.choice(['low', 'normal', 'high'])))
        self.release('gate')
        for child in jobs:
            self.finish(child)
        self.assertEqual(self.jobs(), [])
        self.assertEqual(len(self.order()), 15)


if __name__ == '__main__':
    unittest.main()
