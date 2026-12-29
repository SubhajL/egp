"""Real isolated hosts for C1 launch/start/task/deadline ownership repair.

Fault controls delay native collaborators; they do not replace the OS child,
SIGINT handler, wait status or Linux task census. Finalizers act only after the
behavioral assertions and are never counted as validator cleanup.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest


PRELUDE = r"""
from contextlib import suppress
from dataclasses import replace
import _thread
import importlib
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import threading
import time
m = importlib.import_module('egp_document_classifier.artifact_validation')
launch = subprocess.Popen
native_wait = os.wait4
native_signal = os.killpg
main_id = threading.get_ident()
children = []
close_events = []
wait_events = []
signal_events = []

def until(predicate, seconds=3):
    limit = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < limit, 'native barrier/progress deadline'
        time.sleep(.005)

def spare_slots():
    held = []
    try:
        for _ in range(4):
            t = m._ReaperTicket()
            if m._WORKER_SLOTS.reserve(t):
                held.append(t)
        return len(held)
    finally:
        for t in held:
            m._WORKER_SLOTS.release(t)

class PipeProbe:
    def __init__(self, stream):
        self.stream = stream
    def __getattr__(self, name):
        return getattr(self.stream, name)
    def close(self):
        close_events.append((id(self), threading.get_ident()))
        return self.stream.close()

def capture(*args, **kwargs):
    p = launch(*args, **kwargs)
    children.append(p)
    for name in ('stdin', 'stdout'):
        s = getattr(p, name)
        if s is not None:
            setattr(p, name, PipeProbe(s))
    return p

def record_wait(pid, options):
    wait_events.append((pid, options, threading.get_ident(), time.monotonic()))
    return native_wait(pid, options)

def record_signal(group, sig):
    assert group != os.getpgrp()
    signal_events.append((group, sig, threading.get_ident()))
    return native_signal(group, sig)

def finalize():
    # Independent harness recovery: no test assertion treats this as product work.
    for p in children:
        if p.returncode is None:
            try:
                os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) if sys.platform.startswith('linux') else m._child_exited_unreaped(p.pid)
                with suppress(ProcessLookupError):
                    native_signal(p.pid, signal.SIGKILL)
                pid, status, _ = native_wait(p.pid, 0)
                assert pid == p.pid
                p.returncode = os.waitstatus_to_exitcode(status)
            except ChildProcessError:
                p.returncode = 255
        for s in (p.stdin, p.stdout):
            if s is not None and not s.closed:
                s.close()

signal.signal(signal.SIGINT, signal.default_int_handler)
def alarm(sig, frame):
    raise TimeoutError('independent host watchdog')
signal.signal(signal.SIGALRM, alarm)
signal.alarm(18)
"""


def host(program: str) -> None:
    source = PRELUDE + "\n" + textwrap.dedent(program)
    compile(source, "<ownership-host>", "exec")
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", source],
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_cancel_during_real_launch_retains_child_and_capacity() -> None:
    host(r"""
        spawned = threading.Event()
        release = threading.Event()
        def held_launch(*args, **kwargs):
            p = capture(*args, **kwargs)
            spawned.set()
            assert release.wait(5)
            return p
        def sender():
            assert spawned.wait(3)
            os.kill(os.getpid(), signal.SIGINT)
        sender_thread = threading.Thread(target=sender)
        sender_thread.start()
        subprocess.Popen = held_launch
        os.wait4 = record_wait
        os.killpg = record_signal
        try:
            try:
                m._run_bounded_worker([sys.executable, '-c', 'import time;time.sleep(20)'], b'', m.DEFAULT_POLICY)
                raise AssertionError('caller cancellation was swallowed')
            except KeyboardInterrupt:
                pass
            assert len(children) == 1
            p = children[0]
            assert not release.is_set() and p.returncode is None
            assert spare_slots() == 3, 'unpublished live launch lost admission'
            release.set()
            until(lambda: p.returncode is not None)
            until(lambda: spare_slots() == 4)
            assert p.stdin.closed and p.stdout.closed
            for stream in (p.stdin, p.stdout):
                owners = [actor for identity, actor in close_events if identity == id(stream)]
                assert len(owners) == 1 and owners[0] != main_id
            assert wait_events and all(pid == p.pid and options & os.WNOHANG for pid, options, _, _ in wait_events)
            assert all(actor != main_id for _, _, actor, _ in wait_events)
            assert signal_events and all(group == p.pid and actor != main_id for group, _, actor in signal_events)
            try:
                native_wait(p.pid, os.WNOHANG)
                raise AssertionError('status not actually consumed')
            except ChildProcessError:
                pass
        finally:
            release.set()
            sender_thread.join(2)
            finalize()
    """)


@pytest.mark.parametrize("role", ["reaper", "launcher"])
def test_actor_start_publication_is_recoverable(role: str) -> None:
    host(
        "ROLE = "
        + repr(role)
        + "\n"
        + textwrap.dedent(r"""
        cls = m._DeferredReaper if ROLE == 'reaper' else getattr(m, '_WorkerLauncher', None)
        assert cls is not None, 'durable launcher actor absent'
        accessor = m._get_deferred_reaper if ROLE == 'reaper' else lambda: m._get_worker_launcher(time.monotonic()+3)
        entered = threading.Event()
        release = threading.Event()
        instances = []
        attempts = []
        old_run = cls._run
        old_start = threading.Thread.start
        old_native = _thread.start_new_thread
        def run(self):
            instances.append(self)
            entered.set()
            old_run(self)
        def native_start(fn, args, *rest):
            attempts.append('native')
            value = old_native(fn, args, *rest)
            assert entered.wait(3)
            assert release.wait(5)
            return value
        def thread_start(self):
            attempts.append('Thread.start')
            value = old_start(self)
            assert entered.wait(3)
            assert release.wait(5)
            return value
        def sender():
            assert entered.wait(3)
            os.kill(os.getpid(), signal.SIGINT)
        sender_thread = threading.Thread(target=sender)
        sender_thread.start()
        cls._run = run
        _thread.start_new_thread = native_start
        threading.Thread.start = thread_start
        try:
            try:
                accessor()
                raise AssertionError('real startup cancellation was swallowed')
            except KeyboardInterrupt:
                pass
            published = m._REAPER if ROLE == 'reaper' else m._LAUNCHER
            assert published is not None, 'native actor started before record publication'
            release.set()
            again = accessor()
            until(lambda: len(instances) >= 1)
            assert again is published and instances == [published]
            assert len(attempts) <= 2
        finally:
            release.set()
            _thread.start_new_thread = old_native
            threading.Thread.start = old_start
            sender_thread.join(2)
            finalize()
    """)
    )


def test_late_failure_census_transfers_without_foreground_reap() -> None:
    host(r"""
        subprocess.Popen = capture
        os.killpg = record_signal
        census = m._owned_group_stopped
        late = []
        transfers = []
        permit_observer = threading.Event()
        original_submit = m._DeferredReaper.submit
        def submit(self, ticket):
            transfers.append((ticket, ticket.process))
            return original_submit(self, ticket)
        def slow_census(pid, deadline):
            clear = census(pid, deadline)
            if clear and threading.get_ident() == main_id and not late:
                time.sleep(max(0, deadline-time.monotonic())+.03)
                late.append(time.monotonic())
            return clear
        def wait(pid, options):
            if threading.get_ident() != main_id and not permit_observer.is_set():
                return 0, 0, None
            return record_wait(pid, options)
        m._owned_group_stopped = slow_census
        m._DeferredReaper.submit = submit
        os.wait4 = wait
        try:
            try:
                m._run_bounded_worker([sys.executable, '-c', "import os,time;os.write(1,b'x'*4097);time.sleep(20)"], b'', m.DEFAULT_POLICY)
                raise AssertionError('overflow accepted')
            except m.ArtifactValidationError as error:
                reason = error.reason
            assert late, 'failure census barrier was never reached'
            p, = children
            assert not [e for e in wait_events if e[2] == main_id and e[3] >= late[0]], 'late foreground wait initiated'
            assert reason == 'resource_unavailable'
            assert len(transfers) == 1 and transfers[0][1] is p
            assert p.returncode is None and spare_slots() == 3
            assert p.stdin.closed and p.stdout.closed
            assert all(actor == main_id for _, actor in close_events)
            permit_observer.set()
            until(lambda: p.returncode is not None)
            until(lambda: spare_slots() == 4)
            assert all(actor == main_id for _, _, actor in signal_events), 'observer sent a group signal'
            assert all(pid == p.pid and options & os.WNOHANG for pid, options, _, _ in wait_events)
            try:
                native_wait(p.pid, os.WNOHANG)
                raise AssertionError('status unconsumed')
            except ChildProcessError:
                pass
        finally:
            permit_observer.set()
            finalize()
    """)


def test_stalled_launch_does_not_block_deferred_progress() -> None:
    host(r"""
        reap_first = threading.Event()
        spawned_second = threading.Event()
        release_second = threading.Event()
        outcomes = []
        def controlled_launch(*args, **kwargs):
            p = capture(*args, **kwargs)
            if len(children) == 2:
                spawned_second.set()
                assert release_second.wait(7)
            return p
        def wait(pid, options):
            if children and pid == children[0].pid and not reap_first.is_set():
                return 0, 0, None
            return record_wait(pid, options)
        subprocess.Popen = controlled_launch
        os.wait4 = wait
        os.killpg = record_signal
        def invocation(label, budget):
            try:
                m._run_bounded_worker([sys.executable, '-c', 'import time;time.sleep(20)', label], b'', replace(m.DEFAULT_POLICY, wall_seconds=budget))
                outcomes.append((label, 'success'))
            except m.ArtifactValidationError as error:
                outcomes.append((label, error.reason))
        threads = []
        try:
            invocation('deferred', .1)
            assert outcomes == [('deferred', 'resource_unavailable')]
            first = children[0]
            assert first.returncode is None and spare_slots() == 3
            t = threading.Thread(target=invocation, args=('starting', .8))
            threads.append(t); t.start()
            assert spawned_second.wait(3)
            for label in ('queued-a', 'queued-b'):
                t = threading.Thread(target=invocation, args=(label, .6))
                threads.append(t); t.start()
            until(lambda: spare_slots() == 0)
            invocation('fifth', .1)
            assert ('fifth', 'resource_unavailable') in outcomes
            assert len(children) == 2, 'fifth or queued invocation spawned without capacity'
            # Actual queued requests expire while constructor is still held.
            until(lambda: ('queued-a','timeout') in outcomes and ('queued-b','timeout') in outcomes)
            assert not release_second.is_set() and len(children) == 2, 'queued requests spawned during a held constructor'
            assert spare_slots() == 2
            reap_first.set()
            until(lambda: first.returncode is not None)
            until(lambda: spare_slots() == 3)
            assert not release_second.is_set(), 'observer waited for the launcher'
            until(lambda: ('starting','timeout') in outcomes)
            assert children[1].returncode is None and spare_slots() == 3
            release_second.set()
            until(lambda: children[1].returncode is not None)
            until(lambda: spare_slots() == 4)
            assert len(children) == 2, 'expired queue was launched late'
            assert not [e for e in signal_events if e[2] != main_id and e[0] == first.pid]
        finally:
            reap_first.set(); release_second.set()
            for t in threads:
                t.join(3)
            finalize()
    """)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="native Linux task census"
)
def test_linux_zombie_leader_live_task_is_not_group_absence() -> None:
    host(r"""
        assert os.uname().machine == 'x86_64', 'fixture uses Linux amd64 SYS_exit'
        read_fd, write_fd = os.pipe()
        descendant = (
            "import os,threading,ctypes,sys\n"
            "fd=int(sys.argv[1]);ready=threading.Event()\n"
            "def task():\n"
            "    os.write(1,f'{os.getpid()} {threading.get_native_id()}\\n'.encode())\n"
            "    ready.set();os.read(fd,1)\n"
            "threading.Thread(target=task).start()\n"
            "assert ready.wait(2)\n"
            "ctypes.CDLL(None).syscall(60,0)\n"
        )
        compile(descendant, '<native-task>', 'exec')
        anchor = f"import subprocess,sys;subprocess.Popen([sys.executable,'-c',{descendant!r},sys.argv[1]],pass_fds=[int(sys.argv[1])])"
        p = launch([sys.executable,'-c',anchor,str(read_fd)], stdout=subprocess.PIPE, stderr=sys.stderr, start_new_session=True, pass_fds=[read_fd])
        children.append(p);os.close(read_fd)
        pid = tid = None
        def stat(path):
            raw = Path(path).read_bytes()
            fields = raw.rsplit(b')',1)[1].split()
            return (fields[0], int(fields[2]), int(fields[3]), int(fields[19]), int(fields[17]))
        def snapshot():
            leader = stat(f'/proc/{pid}/stat')
            task = stat(f'/proc/{pid}/task/{tid}/stat')
            assert leader[0] == b'Z' and task[0] not in (b'Z',b'X',b'x')
            assert leader[1:3] == task[1:3] == (p.pid,p.pid)
            assert leader[4] == 2 and len(list(Path(f'/proc/{pid}/task').iterdir())) == 2
            assert f'Tgid:\t{pid}\n' in Path(f'/proc/{pid}/task/{tid}/status').read_text()
            assert m._child_exited_unreaped(p.pid)
            return leader, task
        try:
            assert select.select([p.stdout],[],[],3)[0]
            pid,tid = map(int,p.stdout.readline().split())
            until(lambda: stat(f'/proc/{pid}/stat')[0] == b'Z' and m._child_exited_unreaped(p.pid))
            before = snapshot()
            clear = m._owned_group_stopped(p.pid,time.monotonic()+2)
            after = snapshot()
            print(json.dumps({'before':repr(before),'after':repr(after),'census_clear':clear,'anchor':p.pid,'descendant':pid,'tid':tid}),flush=True)
            assert before == after, 'task identity changed around census'
            assert clear is False, 'terminal TGID hid a held live task'
            os.write(write_fd,b'x')
            until(lambda: not Path(f'/proc/{pid}/task/{tid}').exists())
            assert stat(f'/proc/{pid}/stat')[4] == 1
            assert m._owned_group_stopped(p.pid,time.monotonic()+2) is True
            # Incomplete native task visibility is an unavailable proof, never clear.
            import builtins
            real_open = builtins.open
            def denied(path,*args,**kwargs):
                if f'/proc/{pid}/task/' in str(path):
                    raise PermissionError('controlled task visibility failure')
                return real_open(path,*args,**kwargs)
            builtins.open = denied
            try:
                try:
                    clear = m._owned_group_stopped(p.pid,time.monotonic()+2)
                except OSError:
                    clear = False
                assert clear is False, 'incomplete task census was accepted'
            finally:
                builtins.open = real_open
            waited,status,_ = native_wait(p.pid,os.WNOHANG)
            assert waited == p.pid
            p.returncode = os.waitstatus_to_exitcode(status)
        finally:
            os.close(write_fd)
            if tid is not None:
                until(lambda: not Path(f'/proc/{pid}/task/{tid}').exists())
                print('independent-finalizer-task-absent',pid,tid,flush=True)
            finalize()
            print('independent-finalizer-anchor-status',p.pid,p.returncode,flush=True)
    """)


def test_interrupt_after_claim_commit_recovers_exact_process() -> None:
    host(r"""
        claim = getattr(m, '_claim_or_abandon', None)
        assert claim is not None, 'recoverable claim seam absent'
        committed = threading.Event()
        release = threading.Event()
        def interrupted_claim(request):
            p = claim(request)
            committed.set()
            assert release.wait(5)
            return p
        def sender():
            assert committed.wait(3)
            os.kill(os.getpid(), signal.SIGINT)
        sender_thread = threading.Thread(target=sender)
        sender_thread.start()
        m._claim_or_abandon = interrupted_claim
        subprocess.Popen = capture
        os.wait4 = record_wait
        os.killpg = record_signal
        try:
            try:
                m._run_bounded_worker([sys.executable,'-c','import time;time.sleep(20)'],b'',m.DEFAULT_POLICY)
                raise AssertionError('claim cancellation swallowed')
            except KeyboardInterrupt:
                pass
            p, = children
            until(lambda: p.returncode is not None)
            assert spare_slots() == 4
            for s in (p.stdin,p.stdout):
                assert s.closed
                assert [actor for identity,actor in close_events if identity == id(s)] == [main_id]
            assert wait_events and all(pid == p.pid and actor == main_id for pid,_,actor,_ in wait_events)
        finally:
            release.set();sender_thread.join(2);finalize()
    """)


def test_native_actor_start_failure_is_sanitized_before_spawn() -> None:
    host(r"""
        old_native = _thread.start_new_thread
        old_alias = threading._start_new_thread
        def failed(*args,**kwargs):
            raise RuntimeError('controlled native no-start failure')
        _thread.start_new_thread = failed
        threading._start_new_thread = failed
        subprocess.Popen = capture
        try:
            try:
                m._run_bounded_worker([sys.executable,'-c',"print('ok')"],b'',m.DEFAULT_POLICY)
                raise AssertionError('native startup failure accepted')
            except m.ArtifactValidationError as error:
                assert error.reason == 'resource_unavailable'
                assert 'controlled' not in str(error)
            assert not children and spare_slots() == 4
        finally:
            _thread.start_new_thread = old_native
            threading._start_new_thread = old_alias
            finalize()
    """)


def test_unclaimed_publication_expires_before_next_constructor() -> None:
    host(r"""
        claim = getattr(m,'_claim_or_abandon',None)
        assert claim is not None, 'recoverable publication claim absent'
        first_published = threading.Event()
        resume_caller = threading.Event()
        outcome = []
        def delayed_claim(request):
            if threading.get_ident() == main_id:
                until(lambda: len(children) == 1)
                first_published.set()
                assert resume_caller.wait(5)
            return claim(request)
        def capture_order(*args,**kwargs):
            if children:
                assert children[0].returncode is not None, 'new constructor preceded abandoned publication disposal'
                assert children[0].stdin.closed and children[0].stdout.closed
            return capture(*args,**kwargs)
        def second():
            assert first_published.wait(3)
            try:
                value = m._run_bounded_worker([sys.executable,'-c',"print('second',end='')"],b'',m.DEFAULT_POLICY)
                outcome.append(value)
            except BaseException as error:
                outcome.append(error)
            finally:
                resume_caller.set()
        thread = threading.Thread(target=second)
        thread.start()
        m._claim_or_abandon = delayed_claim
        subprocess.Popen = capture_order
        try:
            try:
                m._run_bounded_worker([sys.executable,'-c','import time;time.sleep(20)'],b'',replace(m.DEFAULT_POLICY,wall_seconds=.2))
                raise AssertionError('unclaimed expired result accepted')
            except m.ArtifactValidationError as error:
                assert error.reason == 'timeout'
            thread.join(3)
            assert outcome == [b'second']
            assert len(children) == 2 and spare_slots() == 4
        finally:
            resume_caller.set();thread.join(3);finalize()
    """)


def test_queued_sigint_retracts_while_constructor_remains_held() -> None:
    host(r"""
        started = threading.Event()
        release = threading.Event()
        outcomes = []
        def held_launch(*args,**kwargs):
            p = capture(*args,**kwargs)
            started.set()
            assert release.wait(5)
            return p
        subprocess.Popen = held_launch
        def starting():
            try:
                m._run_bounded_worker([sys.executable,'-c','import time;time.sleep(20)'],b'',replace(m.DEFAULT_POLICY,wall_seconds=.5))
            except m.ArtifactValidationError as error:
                outcomes.append(error.reason)
        thread = threading.Thread(target=starting)
        thread.start()
        assert started.wait(3)
        def sender():
            until(lambda: spare_slots() == 2)
            os.kill(os.getpid(),signal.SIGINT)
        signaler = threading.Thread(target=sender)
        signaler.start()
        try:
            try:
                m._run_bounded_worker([sys.executable,'-c',"print('canceled-queue')"],b'',m.DEFAULT_POLICY)
                raise AssertionError('queued cancellation swallowed')
            except KeyboardInterrupt:
                pass
            assert spare_slots() == 3 and len(children) == 1
            assert not release.is_set()
            release.set()
            thread.join(3)
            until(lambda: children[0].returncode is not None)
            until(lambda: spare_slots() == 4)
            assert len(children) == 1, 'canceled queued request launched late'
        finally:
            release.set();thread.join(3);signaler.join(3);finalize()
    """)
