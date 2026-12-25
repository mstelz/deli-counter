"""CPU and memory reservations, estimates, and letting small jobs past a large one. Isolated queues only."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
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


class DashboardTests(unittest.TestCase):
    def test_the_demo_shows_what_each_job_waits_for(self):
        snap = inspect.dc.DemoSampler().sample()
        snap.waiting += [inspect.dc.Entry(1, 'next', '', time.time(), reason='position 5 in slot queue'),
                         inspect.dc.Entry(2, 'last', '', time.time(), reason='waiting so that a larger job can start')]
        text = '\n'.join(''.join(part for part, _ in row) for row in inspect.dc.top_rows(snap))
        for shown in ('LIGHT RUNS', '  on available memory', '  on CPU: ', '  on its checkout', '  on resume (paused)',
                      's  position 5 in slot queue', 'so that a larger job can start'):
            self.assertIn(shown, text)
        self.assertNotIn('on waiting', text)
        self.assertNotIn('waiting so', text)


class RoomTests(unittest.TestCase):
    """The passing rules on made-up jobs, without waiting for real clocks."""

    def room(self, active, available=16 * GIB, limit=300):
        dc = types.SimpleNamespace(NCPU=20, read_procs=dict, owners=lambda procs, jobs: {},
                                   machine=lambda: dict(mem_total=16 * GIB, mem_avail=available))
        s = types.SimpleNamespace(dc=dc, usual=job(1, 2, wall=60), check_memory=True, check_cpu=True, fraction=.9,
                                  aging=1800, pass_limit=limit, pid_namespace='here', last_cpu={}, pid=1, job_id='me',
                                  settle_seconds=120)
        return scheduler.Room(s, [dict(j, active=True, id=f'job{n}') for n, j in enumerate(active)])

    def one(self, cpu, gib=1, lane='slot', wall=60, waited=None, **more):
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

    def test_a_small_job_passes_every_large_one(self):
        room, small, large = self.room([self.one(12)]), self.one(2), self.one(12)
        first = self.one(12, waited=299)
        self.assertEqual(room.held_by(small, [first, large, large]), '')
        # One that fits is not passed, wherever it stands.
        self.assertIn('position 3', room.held_by(small, [first, self.one(3)]))
        self.assertIn('position 4', room.held_by(small, [first, large, self.one(3)]))
        # The limit of the first holds everything behind it, and so does one that ran out earlier.
        self.assertIn('position 3', room.held_by(small, [self.one(12, waited=301), large]))
        self.assertIn('position 3', room.held_by(small, [first, self.one(12, waited=301)]))
        # The first has to have started its limit.
        self.assertIn('position 3', room.held_by(small, [large, first]))
        # Queued by a deli that does not record its CPU.
        old = {k: v for k, v in large.items() if k not in ('cpu', 'peak', 'wall')}
        self.assertIn('position 3', room.held_by(small, [first, old]))
        # Large jobs behind the first do not make light ones wait.
        self.assertEqual(self.room([self.one(12, 9)]).held_by(self.one(1, lane='light'), [self.one(1, 8)]), '')

    def running_for(self, seconds, job, least=None):
        return dict(job, started=time.time() - seconds, **({'least': least} if least else {}))

    def test_after_the_limit_a_job_passes_if_it_ends_before_there_is_room(self):
        large = self.one(12, waited=900)
        small = self.one(2, wall=60, least=50)
        busy = self.running_for(100, self.one(12), 170)  # 70 s to go, at its fastest
        self.assertEqual(self.room([busy]).held_by(small, [large]), '')
        self.assertIn('position 2', self.room([busy]).held_by(dict(small, wall=80), [large]))
        self.assertIn('position 2', self.room([busy]).held_by(self.one(2, wall=60), [large]))  # never measured
        # Running past its fastest, not measured, or queued by an older deli: it may end any moment.
        for other in (self.running_for(100, self.one(12), 90), self.running_for(100, self.one(12)), self.one(12, least=999)):
            self.assertIn('position 2', self.room([other]).held_by(small, [large]))
        # What counts is the job that makes the room, not a longer one beside it, or a shorter one.
        long, short = self.running_for(100, self.one(1), 5000), self.running_for(10, self.one(1), 11)
        self.assertIn('position 2', self.room([busy, long]).held_by(dict(small, wall=80), [large]))
        self.assertEqual(self.room([busy, short]).held_by(small, [large]), '')
        # Every large job that is past its limit has a say.
        self.assertIn('position 3', self.room([busy]).held_by(dict(small, wall=80), [self.one(12, waited=1), large]))

    def test_the_same_for_memory_and_light_jobs(self):
        large, small = self.one(1, 8, waited=900), self.one(1, wall=60, least=50)
        busy = self.running_for(100, self.one(1, 9), 170)
        for lane in ('slot', 'light'):
            self.assertEqual(self.room([busy]).held_by(dict(small, lane=lane), [large]), '')
            self.assertTrue(self.room([busy]).held_by(dict(small, lane=lane, wall=80), [large]))

    def test_free_cores_overrule_the_cpu_measurements(self):
        def room(load, started, *active):
            r = self.room([dict(j, started=time.time() - started) if started else j for j in active or [self.one(5, peak=16)]])
            machine = r.s.dc.machine()
            r.s.dc.machine = lambda: dict(machine, load=[load, 0, 0])
            return r
        heavy = self.one(5, peak=16)
        self.assertEqual(room(15, 121).shortage(heavy), '')
        self.assertIn('CPU', room(15.1, 121).shortage(heavy))
        # The load does not show yet what a job that just started uses.
        self.assertEqual(room(10, 5).shortage(heavy), '')
        self.assertIn('CPU', room(10.1, 5).shortage(heavy))
        self.assertIn('CPU', room(0, None).shortage(heavy))  # started by an older deli
        # Larger than the machine still means alone, and memory still counts.
        self.assertIn('CPU', room(0, 500).shortage(self.one(40)))
        self.assertIn('CPU', room(0, 500, self.one(40)).shortage(heavy))
        self.assertIn('memory', room(0, 500, self.one(5, 9, peak=16)).shortage(self.one(5, 9, peak=16)))

    def test_a_short_job_past_its_limit_does_not_hold_the_queue_while_cores_are_free(self):
        # As seen on 20 cores: a lint waited behind a check that once peaked at 17 cores, load 6.
        def room(load):
            r = self.room([self.one(4.6, peak=17.4, started=time.time() - 3000)])
            machine = r.s.dc.machine()
            r.s.dc.machine = lambda: dict(machine, load=[load, 0, 0])
            return r
        lint = self.one(4.1, peak=5, waited=1200)
        self.assertEqual(room(6).shortage(lint), '')
        self.assertIn('CPU', room(17).shortage(lint))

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


    def test_programs_of_finished_jobs_hold_back_a_second_job_but_never_the_first(self):
        def leave(room, memory=0, cpu=0.0):
            room.usage = types.SimpleNamespace(rss={}, swap={}, freed={}, left_memory=memory * GIB, left_cpu=cpu)
            return room
        job = self.one(2, 4)
        self.assertEqual(leave(self.room([self.one(2, 4)]), 4).shortage(job), '')
        self.assertIn('finished jobs hold 9.0G', leave(self.room([self.one(2, 4)]), 9).shortage(job))
        self.assertIn('finished jobs', leave(self.room([self.one(2)]), cpu=17).shortage(job))
        # An idle daemon must not stop the queue, or make a large job wait for it.
        self.assertEqual(leave(self.room([]), 14, 20).shortage(self.one(12, 12)), '')

    def test_swapped_out_memory_counts_as_used(self):
        active = [dict(pid=1, memory=100)]
        machine = dict(mem_total=1000, mem_avail=1000)
        key = (None, 1)
        self.assertEqual(scheduler.memory_reason(300, active, machine, {key: 100}), '')
        self.assertIn('reservations', scheduler.memory_reason(300, active, machine, {key: 100}, swap={key: 600}))


class CheckoutTests(unittest.TestCase):
    def test_only_real_repositories_are_checkouts(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(os.path.realpath(d))
            work = root / 'repo' / 'src'
            work.mkdir(parents=True)
            (root / '.git').mkdir()  # empty, so git passes over it
            self.assertEqual(inspect.dc.toplevel(str(work)), str(work))
            subprocess.run(['git', 'init', '-q', str(root / 'repo')], check=True)
            self.assertEqual(inspect.dc.toplevel(str(work)), str(root / 'repo'))
            (work / '.git').write_text('gitdir: elsewhere')  # a worktree or submodule
            self.assertEqual(inspect.dc.toplevel(str(work)), str(work))


class OwnerTests(unittest.TestCase):
    """Which job a process belongs to, on a made-up process table."""

    def owners(self, parents, tags, jobs):
        dc = inspect.dc
        procs = {pid: dc.Proc(pid, ppid, 0, 0, 0) for pid, ppid in parents.items()}
        read = []

        def tag(p):
            read.append(p.pid)
            return tags.get(p.pid)
        with patch.object(dc, 'tag_of', tag):
            return dc.owners(procs, jobs), read

    def test_a_daemon_belongs_to_the_checkout_it_works_in(self):
        dc = inspect.dc
        # 10 and its child 11 were left by `old`; 12 too, but idles elsewhere. 20 is of `new` itself.
        procs = {pid: dc.Proc(pid, ppid, 0, 0, 0) for pid, ppid in {10: 1, 11: 10, 12: 1, 13: 12, 20: 5}.items()}
        owner = {10: ('old', True), 11: ('old', True), 12: ('old', True), 13: ('old', True), 20: ('new', False)}
        cwd = {10: '/a', 11: '/tools', 12: '/tools', 13: '/tools', 20: '/a'}
        with patch.object(dc, 'cwd_of', cwd.get), patch.object(dc, 'toplevel', lambda d: d):
            self.assertEqual(dc.adopted(procs, owner, {'/a': 'new', '/b': 'x'}), {10: 'new', 11: 'new'})
            self.assertEqual(dc.adopted(procs, owner, {'/b': 'x'}), {})
            cwd[10] = '/b'  # its next build
            self.assertEqual(dc.adopted(procs, owner, {'/a': 'new', '/b': 'x'}), {10: 'x', 11: 'x'})
            self.assertEqual(dc.adopted(procs, owner, {}), {})

    def test_parents_first_then_the_job_it_was_started_in(self):
        # 10 is a deli, 11-12 below it. 20 detached from it, 21 below that without a tag (a sandbox).
        # 30 is a deli started by a program that an ended job left behind.
        found, read = self.owners({10: 1, 11: 10, 12: 11, 20: 1, 21: 20, 30: 20, 31: 30, 40: 1, 50: 999},
                                  {11: 'a', 12: 'x', 20: 'old', 30: 'old', 31: 'b', 40: None}, {10: 'a', 30: 'b'})
        self.assertEqual(found, {10: ('a', False), 11: ('a', False), 12: ('a', False), 20: ('old', True),
                                 21: ('old', True), 30: ('b', False), 31: ('b', False)})
        self.assertFalse({10, 11, 12, 30, 31} & set(read), 'only detached processes need reading')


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

    # A program that detaches the way daemons and emulators do, and holds 150 MB. `keep` keeps the job going.
    DETACH = """
import os, subprocess, sys, time
from pathlib import Path
code = "import time; x = bytearray(150 << 20); open('ready', 'w').close(); time.sleep(60)"
if os.fork() == 0:
    os.setsid()
    child = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    Path('left').write_text(str(child.pid))
    os._exit(0)
os.wait()
while not Path('ready').exists() or sys.argv[1] == 'keep' and not Path('release').exists(): time.sleep(.05)
time.sleep(1.2)
"""

    def detach(self, name, keep=''):
        (self.root / name).mkdir()
        child = self.spawn([sys.executable, ROOT / 'deli-scheduler', 'measure', '', 'off', '--', sys.executable, '-c',
                            self.DETACH, keep], name, dict(self.env, DELI_MEMORY_CHECK='off'))
        self.wait_for(lambda: (self.root / name / 'ready').exists() or child.poll() is not None)
        pid = int((self.root / name / 'left').read_text())
        self.addCleanup(self.stop, pid)
        return child, pid

    def stop(self, pid):
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass

    def usage(self):
        """What a job polling this queue would find, on the real process table."""
        with patch.dict(os.environ, self.env), patch.object(inspect.dc, 'QUEUE_DIR', self.env['DELI_QUEUE_DIR']):
            inspect.dc._tags.clear()
            self.addCleanup(inspect.dc._tags.clear)
            root = Path(self.env['DELI_QUEUE_DIR'])
            with scheduler.locked(root / 'admission.lock'):
                jobs = scheduler.read_jobs(root)
            s = types.SimpleNamespace(dc=inspect.dc, usual=job(1, 2, wall=60), pid_namespace=inspect.dc.pid_namespace(),
                                      last_cpu={}, pid=os.getpid(), job_id='me',
                                      settle_seconds=120)
            return scheduler.Room(s, jobs).usage

    def waiting(self, **env):
        return subprocess.run([sys.executable, ROOT / 'deli-scheduler', 'ctl', 'waiting'], env=dict(self.env, **env),
                              capture_output=True, text=True, check=True).stdout

    @unittest.skipUnless(sys.platform.startswith('linux'), 'reads /proc')
    def test_a_detached_program_counts_for_its_job_and_then_as_left_behind(self):
        child, pid = self.detach('daemon', 'keep')
        during = self.usage()
        self.assertGreater(sum(during.rss.values()) + sum(during.swap.values()), 150 << 20)
        self.assertLess(sum(during.freed.values()), 150 << 20)
        self.assertEqual(during.left_memory, 0)
        self.end('daemon', child)
        after = self.usage()
        self.assertEqual(after.rss, {})
        self.assertGreater(after.left_memory, 150 << 20)
        os.kill(pid, 0)  # Still there: deli counts it and leaves it alone.
        self.assertIn(f'(pid {pid})', self.waiting())
        (self.root / 'other').mkdir()
        # Another queue has nothing to do with it.
        self.assertNotIn('left running', self.waiting(DELI_QUEUE_DIR=str(self.root / 'other')))
        os.kill(pid, 9)
        self.wait_for(lambda: not Path(f'/proc/{pid}').exists())
        self.assertEqual(self.waiting(), '')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'reads /proc')
    def test_measuring_includes_detached_programs(self):
        child, _ = self.detach('measured')
        self.finish(child)
        with patch.object(inspect, 'STATE_DIR', str(self.state)), inspect.Store() as st:
            runs = [r for p in st.profiles.values() if p['cwd'].endswith('measured') for r in p['runs']]
        self.assertGreater(runs[0]['peak_mem'], 150 << 20)

    # What a build daemon does: it outlives the job that started it, and works for whoever asks, in
    # their folder. `client` asks, waits for the answer and uses nothing itself.
    DAEMON = """
import os, sys, time
from pathlib import Path
home, x = os.getcwd(), bytearray(150 << 20)
Path('ready').touch()
while True:
    if Path('ask').exists():
        os.chdir(Path('ask').read_text())
        end = time.process_time() + 1.6
        while time.process_time() < end or Path(home, 'hold').exists():
            for n in range(0, len(x), 4096): x[n] = 1  # keeps it from being swapped out
            time.sleep(.01)
        os.chdir(home)
        os.unlink('ask')
    time.sleep(.02)
"""
    START = """
import subprocess, sys
from pathlib import Path
p = subprocess.Popen([sys.executable, '-c', sys.argv[1]], cwd='../home', start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
Path('../home/pid').write_text(str(p.pid))
"""
    CLIENT = """
import os, time
from pathlib import Path
Path('../home/new').write_text(os.getcwd())
os.rename('../home/new', '../home/ask')
while Path('../home/ask').exists(): time.sleep(.02)
"""

    @unittest.skipUnless(sys.platform.startswith('linux'), 'reads /proc')
    def test_a_shared_daemon_counts_for_the_job_it_works_for(self):
        def start(name, *argv):
            (self.root / name).mkdir()
            return self.spawn([sys.executable, ROOT / 'deli-scheduler', 'measure', '', 'off', '--', sys.executable, '-c',
                               *argv], name, dict(self.env, DELI_MEMORY_CHECK='off', DELI_QUEUE_SLOTS='3'))
        home = self.root / 'home'
        home.mkdir()
        self.finish(start('starter', self.START, self.DAEMON))
        pid = int((home / 'pid').read_text())
        self.addCleanup(self.stop, pid)
        self.wait_for(lambda: (home / 'ready').exists())
        self.assertGreater(self.usage().left_memory, 150 << 20)
        (home / 'hold').touch()
        build = start('build', self.CLIENT)
        self.wait_for(lambda: os.readlink(f'/proc/{pid}/cwd') == os.path.realpath(self.root / 'build'))
        bystander = self.go('bystander')
        self.wait_running(bystander)
        use, jobs = self.usage(), {j['pid']: j for j in self.jobs()}
        self.assertEqual(use.left_memory, 0)
        held = {child: sum(part.get((inspect.dc.pid_namespace(), child.pid), 0) for part in (use.rss, use.swap))
                for child in (build, bystander)}
        self.assertGreater(held[build], 150 << 20)
        self.assertLess(held[bystander], 100 << 20)
        self.assertEqual(len(jobs), 2)
        self.assertNotIn('left running', self.waiting())
        time.sleep(2.5)
        (home / 'hold').unlink()
        self.finish(build)
        # Idle again, so nobody's.
        self.assertGreater(self.usage().left_memory, 150 << 20)
        self.end('bystander', bystander)
        with patch.object(inspect, 'STATE_DIR', str(self.state)), inspect.Store() as st:
            run = next(r for p in st.profiles.values() if p['cwd'].endswith('build') for r in p['runs'])
        self.assertGreater(run['peak_mem'], 150 << 20)
        self.assertGreater(run['cpu'], 1.4)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'reads /proc')
    def test_an_idle_program_in_the_checkout_is_not_measured(self):
        child, _ = self.detach('same')
        self.finish(child)
        child = self.spawn([sys.executable, ROOT / 'deli-scheduler', 'measure', '', 'off', '--', sys.executable, '-c',
                            'import time; time.sleep(1.3)'], 'same', dict(self.env, DELI_MEMORY_CHECK='off'))
        self.finish(child)
        with patch.object(inspect, 'STATE_DIR', str(self.state)), inspect.Store() as st:
            runs = {p['argv'][-1]: r for p in st.profiles.values() if p['cwd'].endswith('same') for r in p['runs']}
        self.assertLess(runs['import time; time.sleep(1.3)']['peak_mem'], 100 << 20)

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

    def test_a_small_job_passes_two_large_ones_which_then_start_in_order(self):
        for name in ('h1', 'h2', 'h3'):
            self.measured(name, 5, 16)
        first = self.go('h1')
        self.wait_running(first)
        second = self.go('h2')
        self.wait_for(lambda: 'waiting for CPU' in self.reason_of(second))
        third = self.go('h3')
        self.wait_for(lambda: 'waiting for CPU' in self.reason_of(third))
        self.finish(self.go('small', 2, released=True))
        self.assertTrue(self.running(first))
        self.assertFalse(self.running(second) or self.running(third))
        self.end('h1', first)
        self.wait_running(second)
        self.wait_for(lambda: 'waiting for CPU' in self.reason_of(third))
        self.end('h2', second)
        self.wait_running(third)
        self.end('h3', third)

    def test_two_large_jobs_start_in_time_under_a_steady_stream(self):
        self.env.update(DELI_AGING_SECONDS='1.5', DELI_QUEUE_SLOTS='4')
        first = self.go('s0', 6)
        self.wait_running(first)
        large = [('l1', self.go('l1', 20))]
        self.wait_for(lambda: 'CPU' in self.reason_of(large[0][1]))
        large.append(('l2', self.go('l2', 20)))
        small, passed, started = [('s0', first)], 0, []
        for n in range(1, 80):
            small.append((f's{n}', self.go(f's{n}', 6)))
            time.sleep(.1)
            self.wait_for(lambda: self.running(small[0][1]) or self.running(large[0][1]))
            if self.running(large[0][1]):
                self.assertFalse(any(self.running(child) for _, child in small))
                started.append(large[0][0])
                self.end(*large.pop(0))
                if not large:
                    break
                self.wait_for(lambda: self.running(small[0][1]) or self.running(large[0][1]))
                if self.running(large[0][1]):
                    continue
            self.end(*small.pop(0))
            passed += 1
        self.assertEqual(started, ['l1', 'l2'])
        self.assertGreater(passed, 0)
        for waiting in small:
            self.end(*waiting)

    def test_free_cores_start_a_second_heavy_job(self):
        machine = dict(mem_total=16 * GIB, mem_avail=16 * GIB)
        self.env['DELI_SETTLE_SECONDS'] = '1'
        for name in ('h1', 'h2'):
            self.measured(name, 5, 16)
        pretend = Path(self.env['PRETEND'])
        pretend.write_text(json.dumps(dict(machine, load=[16, 1, 1])))
        first = self.go('h1')
        self.wait_running(first)
        second = self.go('h2')
        self.wait_for(lambda: 'waiting for CPU' in self.reason_of(second))
        time.sleep(1.5)
        self.assertFalse(self.running(second))
        (self.root / 'new').write_text(json.dumps(dict(machine, load=[2, 9, 9])))
        os.replace(self.root / 'new', pretend)
        self.wait_running(second)
        self.assertTrue(self.running(first))
        self.end('h1', first)
        self.end('h2', second)

    def test_measured_small_jobs_use_the_time_after_the_limit(self):
        self.env['DELI_AGING_SECONDS'] = '.5'
        self.measured('h1', 5, 16, wall=100)
        self.measured('h2', 5, 16)
        self.measured('small', 1, 1, wall=.3)
        first = self.go('h1')
        self.wait_running(first)
        second = self.go('h2')
        self.wait_for(lambda: 'waiting for CPU' in self.reason_of(second))
        time.sleep(.8)
        unknown = self.go('unknown', released=True)
        self.wait_for(lambda: 'position 2' in self.reason_of(unknown))
        self.finish(self.go('small', released=True))
        self.assertFalse(self.running(second) or self.running(unknown))
        self.end('h1', first)
        self.wait_running(second)
        self.end('h2', second)
        self.finish(unknown)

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
        self.assertGreater(passed, 0)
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
