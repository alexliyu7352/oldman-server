"""CPUs for the native host's threads.

Requests pass between a serving process's Python thread and its native shard
threads, which is fastest while they stay on cores of their own that share a
last-level cache. So each server process gets a group of physical cores within
one such cache: one for Python, the others for its shards, which may use any of
them. A Python thread keeps up to three shards busy (with small responses), so
a group is up to four cores.

Where the cores do not suffice for at least one shard core per process, the
processes run same-thread: one shard, on the Python thread, on any CPU. Nothing
is restricted either where the system does not tell its caches, under a CPU
quota (the threads share its time wherever they run), for NATIVE_SHARDS that no
group has room for, while other servers hold the cores (reserve), or with
NATIVE_CPU_AFFINITY off.

A worker process runs its Python thread, the one that serves, on its core from
when it does (confine); the threads and child processes it starts are not
restricted.

NATIVE_WORKER_CPUS and NATIVE_SHARD_CPUS name the CPUs instead, one for each
thread. The main process plans the groups for its worker processes and passes
them on.

Plain Python: the worker manager plans CPUs without loading the extension.
"""
from collections.abc import Iterable
from contextlib import suppress
import errno
import functools
import math
import os
from pathlib import Path
import socket
import sys
import threading
from typing import NamedTuple

from oldman_server.log import logger

# What one Python thread keeps busy with small responses (a larger share of
# Python per request needs fewer).
MAX_SHARDS = 3
_WORKER_PREFIX = "Oldman-Server-"


class Group(NamedTuple):
    """A server process's CPUs; an empty tuple of CPUs restricts nothing."""
    python: tuple = ()  # its Python thread's
    shards: tuple = ((),)  # per shard: its thread's CPU, or the CPUs it may use
    same_thread: bool = False  # the one shard runs on the Python thread


def _available():
    try:
        return sorted(os.sched_getaffinity(0))
    except AttributeError:  # no affinity on this system (macOS, Windows)
        return list(range(os.cpu_count() or 1))


def _cpu_list(text):
    """The CPUs of a sysfs list such as "0-3,8"."""
    cpus = set()
    for part in text.strip().split(","):
        first, _, last = part.partition("-")
        cpus.update(range(int(first), int(last or first) + 1))
    return cpus


def _caches(available, root=Path("/sys/devices/system/cpu")):
    """The physical cores of the available CPUs (each a tuple of its CPUs), in
    a list per last-level cache; None where the system does not tell them, or
    shows no cache that two of the cores share (some virtual machines)."""
    caches, seen = {}, set()
    try:
        for cpu in available:
            if cpu in seen:
                continue
            core = _cpu_list((root / f"cpu{cpu}/topology/thread_siblings_list").read_text())
            shared = next((cache for cache in caches if cpu in cache), None)
            if shared is None:
                last = max((root / f"cpu{cpu}/cache").glob("index*"),
                           key=lambda index: int((index / "level").read_text()))
                shared = frozenset(_cpu_list((last / "shared_cpu_list").read_text()))
            caches.setdefault(shared, []).append(tuple(sorted(core.intersection(available))))
            seen |= core
    except (OSError, ValueError):
        return None
    cores = list(caches.values())
    return cores if len(cores) == 1 or any(len(cache) > 1 for cache in cores) else None


def _quota(proc=Path("/proc/self/cgroup"), root=Path("/sys/fs/cgroup")):
    """The CPUs' worth of time that control groups allow this process (a
    container's limit, of either cgroup version); infinity without a limit."""
    least = math.inf
    try:
        lines = proc.read_text().splitlines()
    except OSError:
        return least
    for line in lines:
        _, controllers, path = line.split(":", 2)
        if controllers and "cpu" not in controllers.split(","):
            continue
        base = root / "cpu" if controllers else root
        group = base / path.strip("/")
        # Its ancestors limit it too. In a container the path may be the
        # host's, while `base` itself is the container's group.
        for directory in (group, *group.parents):
            try:
                if controllers:
                    quota = (directory / "cpu.cfs_quota_us").read_text()
                    period = (directory / "cpu.cfs_period_us").read_text()
                else:
                    quota, period = (directory / "cpu.max").read_text().split()
                if quota.strip() not in ("max", "-1"):
                    least = min(least, int(quota) / int(period))
            except (OSError, ValueError):
                pass
            if directory == base:
                break
    return least


def parse_cpus(value, setting="NATIVE_SHARD_CPUS"):
    """A CPU list setting: a sequence of CPUs, "1,2", or one CPU (the
    environment loader turns "3" into the int 3). None when unset: nothing,
    or False (its "false"). 0 is a CPU."""
    if type(value) is int:
        return (value,)
    if not value:
        return None
    cpus = [part for part in value.split(",") if part.strip()] if isinstance(value, str) else value
    try:
        return tuple(int(cpu) for cpu in cpus)
    except (TypeError, ValueError):
        raise ValueError(f'{setting} needs CPU numbers, such as "2,3", not {value!r}') from None


def _same_thread_setting(config):
    """NATIVE_SAME_THREAD as set: True, False, or None (unset)."""
    value = config.get("NATIVE_SAME_THREAD")
    return None if value is None else bool(value)


def _restricts(config):
    """NATIVE_CPU_AFFINITY: whether plan() may restrict threads to CPUs."""
    value = config.get("NATIVE_CPU_AFFINITY")
    return value is None or bool(value)


def _shards(config):
    """NATIVE_SHARDS as set, or 0."""
    value = config.get("NATIVE_SHARDS") or 0
    with suppress(OverflowError, TypeError, ValueError):
        if (shards := int(value)) >= 0:
            return shards
    raise ValueError(f"NATIVE_SHARDS needs a number of threads, such as 2, not {value!r}")


def _worker_groups(config):
    """NATIVE_WORKER_CPUS as Groups, or None when unset."""
    return _parse_groups(config.get("NATIVE_WORKER_CPUS"), _same_thread_setting(config))


def _parse_groups(value, same=None):
    """Groups from a list of CPU lists, "0,1,2;3,4,5", or one CPU; None from
    what parse_cpus takes for unset. One CPU each is the same-thread mode;
    `same`: the mode they must be in."""
    if type(value) is int:
        value = [(value,)]
    elif not value:
        return None
    given = value
    if isinstance(value, str):
        given = [group for group in value.split(";") if group.strip()]
    elif not isinstance(value, Iterable):
        given = [value]  # which parse_cpus refuses
    # (A CPU where a group belongs, [0, 1]: one worker's two, or two workers'?)
    groups = [() if type(group) is int else parse_cpus(group, "NATIVE_WORKER_CPUS") or () for group in given]
    single = bool(groups) and all(len(group) == 1 for group in groups)
    if not groups or not single and any(len(group) < 2 for group in groups):
        raise ValueError("NATIVE_WORKER_CPUS needs groups of a Python CPU and at least one shard CPU, "
                         'such as "0,1,2;3,4,5", or one CPU per worker (the same-thread mode), '
                         f'such as "0;1", not {value!r}')
    if same is not None and same != single:
        raise ValueError("NATIVE_WORKER_CPUS needs one CPU per worker with NATIVE_SAME_THREAD"
                         if same else "NATIVE_WORKER_CPUS of one CPU each requires NATIVE_SAME_THREAD")
    # The file threads of a same-thread process run on its CPU too.
    return [Group(group[:1], group[:1] if single else group[1:], single) for group in groups]


def fast_workers(config):
    """Workers for fast=True: one same-thread process per CPU, or, with
    NATIVE_SHARDS or NATIVE_SAME_THREAD = False, as many processes as the CPUs
    hold threads for."""
    cpus = len(_available())
    shards = _shards(config)
    same = _same_thread_setting(config)
    if same or same is None and not shards:
        return cpus
    return max(1, cpus // (1 + (shards or min(MAX_SHARDS, max(1, cpus - 1)))))


def _rows(caches, size):
    """The groups of `size` cores that fit in the caches, the first of each
    cache, then the second of each, ...: neighbours share no cache."""
    split = [[cache[at:at + size] for at in range(0, len(cache) - size + 1, size)] for cache in caches]
    return [groups[row] for row in range(max(map(len, split))) for groups in split if row < len(groups)]


def plan(config, workers):
    """(a Group for a process that no cores are held for, the Groups of cores)
    for `workers` server processes: at least as many groups as workers, or none
    where nothing is to be restricted (see the module)."""
    asked = _shards(config)
    same = _same_thread_setting(config)
    anywhere = Group(same_thread=True)
    if same:
        return anywhere, []
    available = _available()
    caches, quota = _caches(available), _quota()
    cores = sum(map(len, caches)) if caches else len(available)
    if quota < len(available):
        caches, cores = None, min(cores, int(quota))
    each = cores // workers
    size = min(each, 1 + (asked or MAX_SHARDS))
    if caches:
        while size > 1 and len(_rows(caches, size)) < workers:
            size -= 1
    if size < 2 and same is None and not asked:
        return anywhere, []
    shards = asked or max(1, size - 1)
    groups = []
    if caches and size > shards and _restricts(config):  # a core of its own for each thread
        for python, *others in _rows(caches, size):
            zone = tuple(sorted(cpu for core in others for cpu in core))
            groups.append(Group(python, (zone,) * shards))
    return Group(shards=((),) * shards), groups


_held = []  # the sockets with which this process holds cores (reserve)


def reserve(groups, count):
    """`count` of the groups whose cores no other server on this system holds,
    held until this process ends or reserves again; [] without that many.

    A name in the abstract socket namespace stands for each CPU: binding it is
    atomic, so servers that start together do not choose the same cores, and
    the kernel releases it with the process. A network namespace has names of
    its own: servers in different containers do not see each other's."""
    for sock in _held:
        sock.close()
    _held.clear()
    free = []
    for group in groups:
        if len(free) == count:
            break
        names = []
        try:
            for cpu in sorted({*group.python, *group.shards[0]}):
                name = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                names.append(name)
                name.bind(f"\0oldman-server/cpu/{cpu}")
        except OSError as error:
            for name in names:
                name.close()
            if error.errno != errno.EADDRINUSE:
                return groups[:count]  # no such names here: nothing to tell by
            continue
        _held.extend(names)
        free.append(group)
    if len(free) < count:
        for sock in _held:
            sock.close()
        _held.clear()
        return []
    return free


def worker_settings(config, workers):
    """The settings with which `workers` worker processes take their CPUs:
    NATIVE_WORKER_CPUS as set (worker n uses group n % len), or the planned
    Groups as NATIVE_WORKER_PLAN: of worker 0, 1, ..., and last that of any
    other worker (a server scaled up)."""
    if parse_cpus(config.get("NATIVE_SHARD_CPUS")) is not None:
        raise ValueError("NATIVE_SHARD_CPUS names one process's shard CPUs; "
                         "with worker processes use NATIVE_SHARDS or NATIVE_WORKER_CPUS")
    if (groups := _worker_groups(config)) is not None:
        if workers > len(groups):
            logger.warning(f"NATIVE_WORKER_CPUS: {workers} workers share {len(groups)} CPU groups")
        return {"NATIVE_WORKER_CPUS": config.NATIVE_WORKER_CPUS}
    anywhere, groups = plan(config, workers)
    return {"NATIVE_WORKER_PLAN": [*reserve(groups, workers), anywhere]}


def worker_number():
    """This server worker process's number, or None outside one: the lowest
    number free among the server workers when the manager created it
    (OLDMAN_SERVER_WORKER_SLOT), so 0..n-1 for n workers through scaling; the
    n of its name Oldman-Server-n-m when started without one."""
    name = os.environ.get("OLDMAN_SERVER_WORKER_NAME", "")
    if not name.startswith(_WORKER_PREFIX):
        return None
    slot = os.environ.get("OLDMAN_SERVER_WORKER_SLOT")
    if slot is not None:
        return int(slot)
    return int(name[len(_WORKER_PREFIX):].split("-")[0])


def worker_group(config):
    """This server worker process's Group, or None outside one (or when the
    main process planned none)."""
    number = worker_number()
    if number is None:
        return None
    if (groups := _worker_groups(config)) is not None:
        return groups[number % len(groups)]
    planned = config.get("NATIVE_WORKER_PLAN")
    return planned[min(number, len(planned) - 1)] if planned else None


def named(config):
    """Whether the settings name this process's CPUs, rather than plan()
    choosing them."""
    if worker_group(config):
        return _worker_groups(config) is not None
    return parse_cpus(config.get("NATIVE_SHARD_CPUS")) is not None


def usable(*threads):
    """Whether threads can be restricted to these CPUs (as Group.shards):
    planned when the server started, they may be gone (a container's CPU set
    changed), or the system does not let a process choose (a service's filter
    of system calls)."""
    cpus = {cpu for thread in threads for cpu in ((thread,) if type(thread) is int else thread)}
    if not cpus:
        return True
    if not cpus <= os.sched_getaffinity(0):
        return False
    allowed = []

    def attempt():  # in a thread of its own: this one keeps its CPUs
        with suppress(OSError):
            os.sched_setaffinity(0, cpus)
            allowed.append(True)

    thread = threading.Thread(target=attempt)
    thread.start()
    thread.join()
    return bool(allowed)


_single = {}  # process_group's choice: serving again needs the same CPUs


def process_group(config):
    """The Group of this process: a worker's, or, serving without worker
    processes, NATIVE_SHARD_CPUS or a planned one. That one is for the shards
    only: the Python thread is the program's own, and is not restricted."""
    if group := worker_group(config):
        return group
    same = _same_thread_setting(config)
    explicit = parse_cpus(config.get("NATIVE_SHARD_CPUS"))
    if explicit is not None:
        return Group(shards=explicit, same_thread=bool(same))
    key = same, config.get("NATIVE_SHARDS"), _restricts(config), tuple(_available())
    if key not in _single:
        anywhere, groups = plan(config, 1)
        group, *_ = *reserve(groups, 1), anywhere
        _single[key] = group._replace(python=())
    return _single[key]


_zone = _everywhere = None  # confine's CPUs, and those the thread had before


def confine(cpus):
    """Runs the calling thread on `cpus`. The threads and processes it starts
    may use every CPU it could: Linux passes a thread's CPUs on to what it
    starts, with no way to exclude them from that, so the thread gets them all
    back while it starts one. (Threads and processes that a C library starts
    by itself do inherit `cpus`.)"""
    global _zone, _everywhere
    installed = _zone is not None
    if not installed:
        _everywhere = os.sched_getaffinity(0)
    _zone = set(cpus)
    os.sched_setaffinity(0, _zone)
    if not installed:
        _release_started()


def _release():
    """Before a thread or a child starts: whether the calling thread was confined (one
    that the application gave CPUs of its own passes those on)."""
    confined = os.sched_getaffinity(0) == _zone
    if confined:
        _move(_everywhere)
    return confined


def _move(cpus):
    with suppress(OSError):  # the system may have taken those CPUs away since
        os.sched_setaffinity(0, cpus)


def _releasing(start):
    @functools.wraps(start)
    def starting(*args, **kwargs):
        confined = _release()
        try:
            return start(*args, **kwargs)
        finally:
            if confined:
                _move(_zone)
    return starting


def _releasing_loop(start):
    # uvloop starts the program in libuv, before this first waits. Another
    # one started meanwhile finds the thread released already, and leaves it
    # to the first to confine it again.
    @functools.wraps(start)
    async def starting(*args, **kwargs):
        confined = _release()
        try:
            return await start(*args, **kwargs)
        finally:
            if confined:
                _move(_zone)
    return starting


def _release_started():
    """Every way Python starts a thread, and a process: subprocess,
    multiprocessing and what builds on them (_posixsubprocess), os.fork,
    os.forkpty, os.posix_spawn, os.system, and uvloop's own."""
    import _posixsubprocess
    import _thread
    import subprocess
    for name in ("start_new_thread", "start_joinable_thread"):  # the latter from Python 3.13 on
        if start := getattr(_thread, name, None):
            setattr(_thread, name, _releasing(start))
            if hasattr(threading, f"_{name}"):
                setattr(threading, f"_{name}", getattr(_thread, name))
    _posixsubprocess.fork_exec = _releasing(_posixsubprocess.fork_exec)
    subprocess._fork_exec = _posixsubprocess.fork_exec
    for name in ("posix_spawn", "posix_spawnp", "system"):
        setattr(os, name, _releasing(getattr(os, name)))
    # From Python 3.13 on, pools take their default size from the CPUs of the
    # thread that creates them; theirs are those that they may use.
    if hasattr(os, "process_cpu_count"):
        os.process_cpu_count = _releasing(os.process_cpu_count)
    forking = threading.local()

    def before():
        forking.confined = _release()

    def after():
        if forking.confined:
            _move(_zone)

    os.register_at_fork(before=before, after_in_parent=after)
    if uvloop := sys.modules.get("uvloop"):
        for name in ("subprocess_exec", "subprocess_shell"):
            setattr(uvloop.Loop, name, _releasing_loop(getattr(uvloop.Loop, name)))
