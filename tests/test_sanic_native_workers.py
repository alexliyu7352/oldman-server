"""CPU groups, listening sockets and accept turns for native worker processes."""
import ctypes
import errno
import json
import math
import multiprocessing
import re
import socket
import subprocess
import sys

import pytest

from oldman_server.config import Config
from oldman_server.native import accept, cpus, listen
from oldman_server.server.socket import configure_socket


def listening(sock):
    return bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """Plans for a machine of these last-level caches (physical cores in each):
    core c of n has CPUs c, c + n, ... None: a system that does not tell."""
    def build(caches, threads=2, allowed=None, quota=math.inf):
        cores = sum(caches or [])
        root = tmp_path / "cpu"
        first = 0
        for count in caches or []:
            shared = [c + t * cores for t in range(threads) for c in range(first, first + count)]
            for core in range(first, first + count):
                siblings = [core + t * cores for t in range(threads)]
                for cpu in siblings:
                    for path, text in {"topology/thread_siblings_list": siblings, "cache/index0/level": [1],
                                       "cache/index0/shared_cpu_list": siblings, "cache/index3/level": [3],
                                       "cache/index3/shared_cpu_list": shared}.items():
                        file = root / f"cpu{cpu}" / path
                        file.parent.mkdir(parents=True, exist_ok=True)
                        file.write_text(",".join(map(str, text)) + "\n")
            first += count
        monkeypatch.setattr(cpus, "_available", lambda: allowed or list(range(cores * threads)))
        monkeypatch.setattr(cpus, "_caches", lambda available: read_caches(available, root))
        monkeypatch.setattr(cpus, "_quota", lambda: quota)
        monkeypatch.setattr(cpus, "_single", {})
    return build


read_caches = cpus._caches
Group = cpus.Group
ANYWHERE = Group(same_thread=True)  # one thread, on any CPU


def config(**settings):
    result = Config(env_prefix=None)  # the planning, whatever the environment sets
    result.update(settings)
    return result


def planned(workers, **settings):
    """(worker n's (Python CPUs, shard count, their CPUs), ...), and the Group without cores."""
    anywhere, groups = cpus.plan(config(**settings), workers)
    for group in groups:
        assert len(set(group.shards)) == 1 and not group.same_thread
    return [(group.python, len(group.shards), group.shards[0]) for group in groups], anywhere


def free(shards):
    return Group(shards=((),) * shards)


def test_a_group_of_cores_in_one_cache_per_worker(machine):
    # 8 cores in two caches: Python on a core, its shards on the rest of the
    # group, neighbouring workers in different caches.
    machine([4, 4])
    whole = [((0, 8), 3, (1, 2, 3, 9, 10, 11)), ((4, 12), 3, (5, 6, 7, 13, 14, 15))]
    assert planned(1) == (whole, free(3))
    assert planned(2) == (whole, free(3))
    halves = [((0, 8), 1, (1, 9)), ((4, 12), 1, (5, 13)), ((2, 10), 1, (3, 11)), ((6, 14), 1, (7, 15))]
    assert planned(3) == (halves, free(1))
    assert planned(4) == (halves, free(1))


def test_same_thread_workers_without_a_shard_core_each(machine):
    machine([4, 4])
    assert planned(5) == ([], ANYWHERE)
    assert planned(16) == ([], ANYWHERE)
    assert cpus.fast_workers(config()) == 16
    # Two CPUs that are one core's hyper-threads.
    machine([1])
    assert planned(1) == ([], ANYWHERE)


def test_a_group_never_spans_two_caches(machine):
    machine([3, 3], threads=1)
    assert planned(1) == ([((0,), 2, (1, 2)), ((3,), 2, (4, 5))], free(2))
    assert planned(3) == ([], ANYWHERE)  # two groups of two cores is all they hold
    machine([8], threads=1)  # one cache for all
    assert planned(1) == ([((0,), 3, (1, 2, 3)), ((4,), 3, (5, 6, 7))], free(3))
    assert planned(4)[0][1] == ((2,), 1, (3,))


def test_only_the_cpus_the_process_may_use(machine):
    machine([4, 4], allowed=[1, 2, 5, 6, 9, 10])
    assert planned(1) == ([((1, 9), 1, (2, 10)), ((5,), 1, (6,))], free(1))
    # One core of each cache: none that share one.
    machine([4, 4], allowed=[0, 4])
    assert planned(1) == ([], free(1))


def test_nothing_is_restricted_where_the_system_does_not_tell(machine):
    machine(None, allowed=list(range(8)))
    assert planned(1) == ([], free(3))
    assert planned(4) == ([], free(1))
    assert planned(5) == ([], ANYWHERE)
    # Virtual machines that show every CPU as a processor of its own.
    machine([1] * 8, threads=1)
    assert planned(2) == ([], free(3))


@pytest.mark.parametrize("off", ["false", "0"])
def test_nothing_is_restricted_with_the_setting_off(machine, monkeypatch, off):
    # As many threads as with it; no cores held that other servers would avoid.
    monkeypatch.setenv("OLDMAN_SERVER_NATIVE_CPU_AFFINITY", off)
    monkeypatch.delenv("OLDMAN_SERVER_NATIVE_SHARDS", raising=False)
    monkeypatch.delenv("OLDMAN_SERVER_NATIVE_SAME_THREAD", raising=False)
    monkeypatch.delenv("OLDMAN_SERVER_WORKER_NAME", raising=False)
    monkeypatch.setattr(cpus, "reserve", lambda groups, count: groups[:count])
    machine([4, 4])
    setting = Config()
    assert cpus.plan(setting, 2) == (free(3), [])
    assert cpus.plan(setting, 4) == (free(1), [])
    assert cpus.plan(setting, 5) == (ANYWHERE, [])
    assert cpus.worker_settings(setting, 2) == {"NATIVE_WORKER_PLAN": [free(3)]}
    assert cpus.process_group(setting) == free(3)
    # CPUs that are named are another matter.
    setting.NATIVE_WORKER_CPUS = "0,1"
    assert cpus.worker_settings(setting, 1) == {"NATIVE_WORKER_CPUS": "0,1"}
    setting.NATIVE_CPU_AFFINITY = True
    assert cpus.process_group(setting).shards == ((1, 2, 3, 9, 10, 11),) * 3


def test_a_cpu_quota_counts_as_the_cores_and_restricts_nothing(machine):
    machine([4, 4], quota=4.0)
    assert planned(1) == ([], free(3))
    assert planned(2) == ([], free(1))
    assert planned(3) == ([], ANYWHERE)
    machine([4, 4], quota=1.5)
    assert planned(1) == ([], ANYWHERE)
    machine([4, 4], quota=16.0)  # no limit on 16 CPUs
    assert len(planned(1)[0]) == 2


def test_the_shard_and_mode_settings_decide(machine):
    machine([4, 4])
    assert planned(2, NATIVE_SHARDS=1)[0][1] == ((4, 12), 1, (5, 13))
    # Shards that no group has a core each for: as asked, unrestricted.
    assert planned(4, NATIVE_SHARDS=2) == ([], free(2))
    assert planned(1, NATIVE_SHARDS=6) == ([], free(6))
    assert planned(16, NATIVE_SHARDS=1) == ([], free(1))
    assert planned(1, NATIVE_SAME_THREAD=True) == ([], ANYWHERE)
    assert planned(8, NATIVE_SAME_THREAD=False) == ([], free(1))
    assert cpus.fast_workers(config(NATIVE_SHARDS=2)) == 5
    assert cpus.fast_workers(config(NATIVE_SAME_THREAD=False)) == 4
    assert cpus.fast_workers(config(NATIVE_SAME_THREAD=True, NATIVE_SHARDS=2)) == 16


def test_the_quota_of_either_cgroup_version(tmp_path):
    root, membership = tmp_path / "cgroup", tmp_path / "self"

    def quota(lines, files):
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        membership.write_text(lines)
        return cpus._quota(membership, root)

    assert cpus._quota(tmp_path / "missing", root) == math.inf
    assert quota("0::/a/b\n", {}) == math.inf
    assert quota("0::/a/b\n", {"a/b/cpu.max": "max 100000\n"}) == math.inf
    assert quota("0::/a/b\n", {"a/cpu.max": "250000 100000\n"}) == 2.5  # an ancestor's
    assert quota("0::/elsewhere\n", {"cpu.max": "150000 100000\n"}) == 1.5  # a container's own
    one = "7:cpuset:/\n4:cpu,cpuacct:/docker/x\n1:name=systemd:/a/b\n"
    assert quota(one, {"cpu/cpu.cfs_quota_us": "-1\n", "cpu/cpu.cfs_period_us": "100000\n"}) == math.inf
    assert quota(one, {"cpu/cpu.cfs_quota_us": "300000\n"}) == 3.0


# CPUs that no machine running these tests has: other servers may run on it.
def fake_groups(*pairs):
    return [Group((9000 + python,), ((9000 + shard,),)) for python, shard in pairs]


def other_server(groups):
    """Another process holding these groups' cores until its stdin closes."""
    code = f"""
import sys
from oldman_server.native.cpus import Group, reserve
print(len(reserve({groups!r}, {len(groups)})), flush=True)
sys.stdin.read()
"""
    process = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline().strip() == str(len(groups))
    return process


def test_servers_do_not_take_the_same_cores():
    first, second, third = groups = fake_groups((0, 1), (2, 3), (4, 5))
    other = other_server([second])
    try:
        assert cpus.reserve(groups, 1) == [first]
        assert cpus.reserve(groups, 2) == [first, third]  # its own are free to it
        assert cpus.reserve(groups, 3) == []
        assert cpus.reserve(fake_groups((1, 2), (5, 6)), 1) == fake_groups((5, 6))  # an overlap counts
        assert cpus.reserve([], 1) == []
    finally:
        other.communicate()
    try:
        assert cpus.reserve(groups, 3) == groups  # released with its process
    finally:
        cpus.reserve([], 1)


def test_a_server_takes_nothing_when_the_cores_are_held(machine, monkeypatch):
    machine([4, 4])
    taken = []
    monkeypatch.setattr(cpus, "reserve", lambda groups, count: taken.append((groups, count)) or [])
    assert cpus.worker_settings(config(), 2) == {"NATIVE_WORKER_PLAN": [free(3)]}
    assert [(len(groups), count) for groups, count in taken] == [(2, 2)]
    monkeypatch.setattr(cpus, "reserve", lambda groups, count: groups[:count])
    plan = cpus.worker_settings(config(), 3)["NATIVE_WORKER_PLAN"]
    assert [group.python for group in plan] == [(0, 8), (4, 12), (2, 10), ()]


def test_explicit_groups_and_shard_cpus(machine):
    machine([4, 4])
    for value, first in (("0,1,2; 4,5", Group((0,), (1, 2))), ([[3, 4]], Group((3,), (4,))),
                         ("0; 2", Group((0,), (0,), True))):
        assert cpus.worker_settings(config(NATIVE_WORKER_CPUS=value), 1) == {"NATIVE_WORKER_CPUS": value}
        assert cpus._parse_groups(value)[0] == first
    with pytest.raises(ValueError, match="at least one shard"):
        cpus.worker_settings(config(NATIVE_WORKER_CPUS="0;1,2"), 2)
    with pytest.raises(ValueError, match="one CPU per worker with NATIVE_SAME_THREAD"):
        cpus.worker_settings(config(NATIVE_WORKER_CPUS="0,1;2,3", NATIVE_SAME_THREAD=True), 2)
    with pytest.raises(ValueError, match="requires NATIVE_SAME_THREAD"):
        cpus.worker_settings(config(NATIVE_WORKER_CPUS="0;1", NATIVE_SAME_THREAD=False), 2)
    with pytest.raises(ValueError, match="NATIVE_SHARD_CPUS"):
        cpus.worker_settings(config(NATIVE_SHARD_CPUS="1,2"), 2)


def test_a_worker_takes_its_group_by_number(monkeypatch):
    explicit = config(NATIVE_WORKER_CPUS=[(0, 1, 2), (3, 4, 5)])
    groups = [Group((0, 8), ((1, 9),)), Group((4, 12), ((5, 13),)), free(1)]
    automatic = config(NATIVE_WORKER_PLAN=groups)
    monkeypatch.delenv("OLDMAN_SERVER_WORKER_NAME", raising=False)
    assert cpus.worker_group(explicit) is cpus.worker_group(automatic) is None  # not a worker process
    for number, named, plan in ((0, (0, 1, 2), groups[0]), (1, (3, 4, 5), groups[1]),
                                (2, (0, 1, 2), groups[2]), (3, (3, 4, 5), groups[2])):  # scaled beyond them
        monkeypatch.setenv("OLDMAN_SERVER_WORKER_NAME", f"Oldman-Server-{number}-0")
        assert cpus.worker_group(explicit) == Group(named[:1], named[1:])
        assert cpus.worker_group(automatic) == cpus.process_group(automatic) == plan
    monkeypatch.setenv("OLDMAN_SERVER_WORKER_NAME", "Oldman-Reloader-0")
    assert cpus.worker_group(explicit) is None
    monkeypatch.setenv("OLDMAN_SERVER_WORKER_NAME", "Oldman-Server-0-0")
    assert cpus.worker_group(config()) is None  # nothing planned
    assert cpus.worker_group(config(NATIVE_WORKER_CPUS="6;7")) == Group((6,), (6,), True)


def test_a_process_without_workers_restricts_its_shards_only(machine, monkeypatch):
    monkeypatch.delenv("OLDMAN_SERVER_WORKER_NAME", raising=False)
    monkeypatch.setattr(cpus, "reserve", lambda groups, count: groups[:count])
    machine([4, 4])
    zone = (1, 2, 3, 9, 10, 11)
    assert cpus.process_group(config()) == Group((), (zone,) * 3)
    # Serving again takes the same CPUs: the native runtime keeps its threads.
    monkeypatch.setattr(cpus, "reserve", lambda groups, count: [])
    assert cpus.process_group(config()) == Group((), (zone,) * 3)
    assert cpus.process_group(config(NATIVE_SAME_THREAD=True)) == ANYWHERE
    assert cpus.process_group(config(NATIVE_SHARD_CPUS="4,5")) == Group((), (4, 5))


CHILDREN = """
import _thread, asyncio, concurrent.futures, json, multiprocessing, os, subprocess, sys, threading, uvloop
from oldman_server.native.cpus import confine

def count():
    return len(os.sched_getaffinity(0))

ASK = [sys.executable, "-c", "import os; print(len(os.sched_getaffinity(0)))"]
EXIT = [sys.executable, "-c", "import os; os._exit(len(os.sched_getaffinity(0)))"]

def code(status):
    return os.waitstatus_to_exitcode(status)

def pools():  # their default sizes
    return [concurrent.futures.ThreadPoolExecutor()._max_workers, concurrent.futures.ProcessPoolExecutor()._max_workers]

def forked(fork):
    pid = fork()
    pid, terminal = pid if type(pid) is tuple else (pid, None)
    if not pid:
        os._exit(count())
    status = os.waitpid(pid, 0)[1]
    if terminal is not None:
        os.close(terminal)
    return code(status)

def asked():
    return int(subprocess.check_output(ASK))

async def by_loop():
    async def one(start, *command):
        process = await start(*command, stdout=subprocess.PIPE)
        return int((await process.communicate())[0])
    shell = f"{sys.executable} -c 'import os; print(len(os.sched_getaffinity(0)))'"
    # Two at once: the first to end must not leave the thread released.
    counts = await asyncio.gather(one(asyncio.create_subprocess_exec, *ASK), one(asyncio.create_subprocess_exec, *ASK),
                                  one(asyncio.create_subprocess_shell, shell))
    counts.append(await asyncio.to_thread(asked))
    return min(counts), max(counts), count(), await asyncio.to_thread(count)

if __name__ == "__main__":
    every = count()
    cpu = min(os.sched_getaffinity(0))
    earlier = concurrent.futures.ThreadPoolExecutor(1)
    earlier.submit(count).result()
    sizes = pools()
    confine((cpu,))
    children = {
        "subprocess": asked(), "os.fork": forked(os.fork), "os.forkpty": forked(os.forkpty),
        "a function before exec": int(subprocess.check_output(ASK, preexec_fn=os.getpid)),
        "os.posix_spawn": code(os.waitpid(os.posix_spawn(EXIT[0], EXIT, os.environ), 0)[1]),
        "os.posix_spawnp": code(os.waitpid(os.posix_spawnp(EXIT[0], EXIT, os.environ), 0)[1]),
        "os.system": code(os.system(f"{sys.executable} -c 'import os; os._exit(len(os.sched_getaffinity(0)))'")),
        "a child's child": int(subprocess.check_output([sys.executable, "-c", f"import subprocess; print(subprocess.check_output({ASK!r}, text=True))"])),
    }
    for method in ("spawn", "fork", "forkserver"):
        with concurrent.futures.ProcessPoolExecutor(1, multiprocessing.get_context(method)) as pool:
            children[f"multiprocessing, {method}"] = pool.submit(count).result()
    # (fewest and most CPUs of the children, this thread's, asyncio.to_thread's)
    loops = {"asyncio": asyncio.run(by_loop()), "uvloop": uvloop.run(by_loop())}
    confine((cpu,))  # serving again
    seen = []
    thread = threading.Thread(target=lambda: seen.append(count()))
    thread.start()
    thread.join()
    done = _thread.allocate_lock()
    done.acquire()
    _thread.start_new_thread(lambda: (seen.append(count()), done.release()), ())
    done.acquire()
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        # A thread's own threads and children, and those of one started before.
        inner = pool.submit(lambda: (count(), asked(), concurrent.futures.ThreadPoolExecutor(1).submit(count).result()))
        threads = {"Thread, _thread": seen, "pool": inner.result(),
                   "earlier": [earlier.submit(count).result(), earlier.submit(asked).result()]}
    print(json.dumps([every, count(), children, loops, threads, [sizes, pools()]]))
"""


@pytest.mark.skipif(len(cpus._available()) < 2, reason="one CPU")
def test_what_a_confined_thread_starts_may_use_every_cpu(tmp_path):
    # Python's core is for the thread that serves: the threads and programs of
    # the application all shared it.
    script = tmp_path / "children.py"  # a file: multiprocessing imports it in the child
    script.write_text(CHILDREN)
    done = subprocess.run([sys.executable, "-W", "ignore", str(script)], capture_output=True, text=True, timeout=50)
    assert done.returncode == 0, done.stderr[-3000:]
    every, here, children, loops, threads, (sizes, sizes_after) = json.loads(done.stdout)
    assert here == 1 and every > 1
    assert children == dict.fromkeys(children, every)
    assert loops == {"asyncio": [every, every, 1, every], "uvloop": [every, every, 1, every]}
    assert threads == {"Thread, _thread": [every] * 2, "pool": [every] * 3, "earlier": [every] * 2}
    assert sizes_after == sizes


@pytest.mark.skipif(len(cpus._available()) < 2, reason="one CPU")
def test_a_thread_with_cpus_of_its_own_passes_those_on():
    code = """
import os, subprocess, sys, threading
from oldman_server.native.cpus import confine
ASK = [sys.executable, "-c", "import os; print(sorted(os.sched_getaffinity(0)))"]
first, *_, last = sorted(os.sched_getaffinity(0))
def own():
    os.sched_setaffinity(0, {last})
    print(subprocess.check_output(ASK, text=True).strip() == str([last]), os.sched_getaffinity(0) == {last})
confine((first,))
thread = threading.Thread(target=own); thread.start(); thread.join()
print(os.sched_getaffinity(0) == {first})
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert done.stdout.split() == ["True"] * 3, done.stderr[-3000:]


def test_a_worker_takes_its_accept_turn_by_number(monkeypatch):
    table = accept.counts(multiprocessing.get_context("spawn"))
    assert ctypes.sizeof(table) == accept.SLOTS * 64  # an AcceptSlot line per worker
    monkeypatch.delenv("OLDMAN_SERVER_WORKER_NAME", raising=False)
    assert accept.turn(table) == {}  # not a worker process
    monkeypatch.setenv("OLDMAN_SERVER_WORKER_NAME", "Oldman-Server-3-0")
    assert accept.turn(None) == {}  # no table: a single process
    assert accept.turn(table) == {"accept_counts": ctypes.addressof(table),
                                  "accept_slots": accept.SLOTS, "accept_slot": 3}
    monkeypatch.setenv("OLDMAN_SERVER_WORKER_NAME", f"Oldman-Server-{accept.SLOTS}-0")
    assert accept.turn(table) == {}  # beyond the table: accepts whenever it can


def test_worker_listen_addresses():
    assert listen.address("/run/app/{n}.sock", 2) == ("unix", "/run/app/2.sock")
    assert listen.address("unix:/run/w-{n}.sock", 0) == ("unix", "/run/w-0.sock")
    assert listen.address("127.0.0.1:81{n:02d}", 3) == ("tcp", "127.0.0.1", 8103)
    assert listen.address("[::1]:900{n}", 1) == ("tcp", "::1", 9001)
    assert listen.address("localhost:900{n}", 1) == ("tcp", "localhost", 9001)
    # Without {n} the workers would collide; a port must fit.
    for template in ("/run/app.sock", "127.0.0.1:8100", "app{n}", "127.0.0.1:9{n}9999", None):
        with pytest.raises(ValueError, match="NATIVE_WORKER_LISTEN"):
            listen.address(template, 1)


def test_a_worker_takes_its_own_address_by_number(monkeypatch):
    monkeypatch.delenv("OLDMAN_SERVER_WORKER_NAME", raising=False)
    assert listen.worker_address(config()) is None
    planned = config(NATIVE_WORKER_LISTEN="/run/w{n}.sock")
    assert listen.worker_address(planned) == ("unix", "/run/w0.sock")  # a single process
    monkeypatch.setenv("OLDMAN_SERVER_WORKER_NAME", "Oldman-Server-2-0")
    assert listen.worker_address(planned) == ("unix", "/run/w2.sock")


def test_the_main_process_listens_on_a_tcp_address():
    # The workers all accept on this socket, as on the asyncio server. Listening from the
    # start, it holds the address while no worker accepts (as they start, or
    # all restart): connections wait in its queue rather than being refused,
    # and another server cannot bind the address then.
    settings = {"sock": None, "unix": None, "backlog": 100, "host": "127.0.0.1", "port": 0}
    with configure_socket(settings, shared=True) as sock:
        assert settings["sock"] is sock and settings["host"] is None
        assert listening(sock)
        assert not sock.get_inheritable()  # as the shared unix socket (below)
        other = socket.socket()
        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with other, pytest.raises(OSError) as error:
            other.bind(sock.getsockname())
        assert error.value.errno == errno.EADDRINUSE
        with socket.create_connection(sock.getsockname()):
            sock.settimeout(1)
            sock.accept()[0].close()


def test_a_shared_unix_socket_is_not_inherited_across_exec():
    # The workers get it from multiprocessing (spawn) or with the process
    # (fork); a program the application starts must not keep it listening,
    # or the path is never removed and clients wait on it.
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        settings = {"sock": None, "unix": f"{directory}/app.sock", "backlog": 100,
                    "host": None, "port": None}
        sock = configure_socket(settings, shared=True)
        with sock:
            assert settings["sock"] is sock
            assert not sock.get_inheritable()


@pytest.mark.parametrize("value, expected", [("3", (3,)), ("0", (0,)), ("1,2", (1, 2)), ("5, 6", (5, 6))])
def test_shard_cpus_from_the_environment(monkeypatch, value, expected):
    # The environment loader turns "3" into the int 3 (and "0" into 0), as for
    # any setting: one CPU must still be a CPU list.
    monkeypatch.setenv("OLDMAN_SERVER_NATIVE_SHARD_CPUS", value)
    monkeypatch.delenv("OLDMAN_SERVER_NATIVE_SAME_THREAD", raising=False)
    monkeypatch.delenv("OLDMAN_SERVER_WORKER_NAME", raising=False)
    assert cpus.process_group(Config()).shards == expected
    with pytest.raises(ValueError, match="NATIVE_SHARD_CPUS"):
        cpus.worker_settings(Config(), 2)


@pytest.mark.parametrize("value, expected", [
    ("0", [Group((0,), (0,), True)]), ("3", [Group((3,), (3,), True)]), ("0;1", [Group((0,), (0,), True), Group((1,), (1,), True)]),
    ("0,1", [Group((0,), (1,))]), ("", None), ("false", None), ("off", None)])
def test_worker_cpus_from_the_environment(monkeypatch, value, expected):
    # One CPU, an int by then, was refused with a TypeError, and 0 ignored.
    monkeypatch.setenv("OLDMAN_SERVER_NATIVE_WORKER_CPUS", value)
    monkeypatch.delenv("OLDMAN_SERVER_NATIVE_SAME_THREAD", raising=False)
    monkeypatch.setattr(cpus, "reserve", lambda groups, count: groups[:count])
    settings = cpus.worker_settings(Config(), 1)
    assert ("NATIVE_WORKER_CPUS" in settings) is (expected is not None)
    for number, group in enumerate(expected or ()):
        monkeypatch.setenv("OLDMAN_SERVER_WORKER_NAME", f"Oldman-Server-{number}-0")
        assert cpus.worker_group(Config()) == group


@pytest.mark.parametrize("setting, value", [
    ("NATIVE_SHARD_CPUS", "0-3"), ("NATIVE_SHARD_CPUS", True), ("NATIVE_SHARD_CPUS", 1.5),
    ("NATIVE_WORKER_CPUS", "0-3"), ("NATIVE_WORKER_CPUS", "a"), ("NATIVE_WORKER_CPUS", True),
    ("NATIVE_WORKER_CPUS", [0, 1]),  # of one worker or of two?
    ("NATIVE_WORKER_CPUS", ";"), ("NATIVE_WORKER_CPUS", 0.1), ("NATIVE_SHARDS", -1), ("NATIVE_SHARDS", "abc"),
    ("NATIVE_SHARDS", float("inf"))])
def test_a_wrong_cpu_setting_is_named(monkeypatch, setting, value):
    monkeypatch.delenv("OLDMAN_SERVER_WORKER_NAME", raising=False)
    choose = cpus.process_group if setting == "NATIVE_SHARD_CPUS" else lambda config: cpus.worker_settings(config, 1)
    with pytest.raises(ValueError, match=f"{setting} .*{re.escape(repr(value))}"):
        choose(config(**{setting: value}))


def test_cpus_named_in_a_program_that_a_worker_started(monkeypatch):
    # It has the worker's name in its environment, and settings of its own.
    monkeypatch.setenv("OLDMAN_SERVER_WORKER_NAME", "Oldman-Server-0-0")
    monkeypatch.delenv("OLDMAN_SERVER_WORKER_SLOT", raising=False)
    own = config(NATIVE_SHARD_CPUS="0")
    assert cpus.process_group(own).shards == (0,) and cpus.named(own)
    planned = config(NATIVE_WORKER_PLAN=[Group((0,), ((1,),))])
    assert cpus.process_group(planned).python == (0,) and not cpus.named(planned)


def test_worker_listen_templates_fail_in_the_main_process():
    # Every worker's address is checked before the workers start: a port
    # that only overflows for worker 6, a unix path too long once bound
    # under its temporary name, an unknown field.
    from oldman_server import OldmanServer
    for template, workers in (("127.0.0.1:6553{n}", 8), ("/" + "x" * 64 + "/{n}.sock", 2),
                              ("/run/{n}/{other}.sock", 2)):
        app = OldmanServer(f"listen_{workers}_{len(template)}", configure_logging=False)
        app.config.NATIVE_SERVER = True
        app.config.NATIVE_WORKER_LISTEN = template
        app.state.workers = workers
        with pytest.raises(ValueError, match="NATIVE_WORKER_LISTEN"):
            OldmanServer._native_worker_config(app)
