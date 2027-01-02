"""Requests per second and CPU per request of several frameworks with one application (app.py), under wrk, on CPUs that are named by hand.

  python run.py OUT.jsonl --place DIR --services ours=oldman_server,orig=sanic --workers 18 --server 1,3,5 --client 2,4,6 [--sibling 40]
         [--cases json,me] [--rounds 2] [--seconds 4] [--connections 32] [--waiting 128] [--env NAME=VALUE ...] [--label TEXT] [--wrk PATH] [--port N]
  python run.py --check --place DIR --services ... --workers 2 --server ... --client ...      the same answers from every service?
  python run.py --report OUT.jsonl... [--old orig]

DIR/NAME holds a service's packages (pip install --target DIR/NAME). A service is started for every round and alone on the server's CPUs. In each round
all services run from a new virtual environment with a copy of their packages, whose path is longer than that of the round before: where the files
lie changes the speed by up to 5 %. --server and --client are physical cores, --sibling the distance to a core's second thread (0: none).
--connections and --waiting are for each worker, the second for the 1 ms timer. Rounds that OUT already holds are not run again. The report gives the
median of the rounds: the kernel now and then puts two workers on the two threads of one core, which slows a single window down. The CPUs in use
are approximate. In OUT they are averages over the whole run of wrk, its start included, and so too low; for the server the report multiplies the
requests per second by the CPU time of a request, which includes opening and closing the connections, and so is up to 2% too high."""
import argparse
import collections
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CASES = {  # name: (SITE, path, script of wrk, whether it needs many connections to fill a worker)
    "json": ("", "/json", None, False),
    "echo": ("", "/echo", "echo.lua", False),
    "user": ("", "/user/1", "user.lua", False),
    "timer": ("", "/timer", None, True),
    "news": ("", "/news", "browser.lua", False),
    "static": ("", "/static/4k", None, False),
    "me": ("1", "/me", "browser.lua", False),
    "orders": ("1", "/orders", "browser.lua", False),
}
TICKS = os.sysconf("SC_CLK_TCK")


def busy():
    """Ticks that each CPU has worked."""
    out = {}
    for line in open("/proc/stat"):
        if re.match(r"cpu\d", line):
            name, *ticks = line.split()[:9]
            ticks = list(map(int, ticks))
            out[int(name[3:])] = sum(ticks) - ticks[3] - ticks[4]
    return out


def family(pid):
    """The process and all that it has started."""
    children = collections.defaultdict(list)
    for entry in filter(str.isdigit, os.listdir("/proc")):
        try:
            children[int(open(f"/proc/{entry}/stat").read().rsplit(")", 1)[1].split()[1])].append(int(entry))
        except OSError:
            pass
    out = [pid]
    for each in out:
        out += children[each]
    return out


def spent(pids):
    """Seconds of CPU that the processes have used."""
    ticks = 0
    for pid in pids:
        try:
            fields = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
        except OSError:
            continue
        ticks += int(fields[11]) + int(fields[12])
    return ticks / TICKS


def install(packages, place):
    """A virtual environment with a copy of the packages; its site-packages."""
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(place)], check=True)
    return Path(shutil.copytree(packages, next(place.glob("lib/python*/site-packages")), dirs_exist_ok=True))


class Service:
    """A framework with the application, up on the server's CPUs."""

    def __init__(self, args, name, site, packages, port, log):
        framework = args.services[name]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OLDMAN_", "SANIC_", "LD_LIBRARY", "PYTHON"))}
        env |= {"FRAMEWORK": framework, "SITE": site, "STATIC": str(args.place / "static"), "PYTHONDONTWRITEBYTECODE": "1"}
        env |= dict(each.split("=", 1) for each in args.env)
        self.url = f"http://127.0.0.1:{port}"
        self.process = subprocess.Popen(
            ["taskset", "-c", names(args, args.server), str(packages.parents[2] / "bin/python"), str(HERE / "app.py"), str(port), str(args.workers)],
            env=env, cwd="/", stdout=log, stderr=log, start_new_session=True,
        )
        for _ in range(300):
            try:
                self.about = json.load(urllib.request.urlopen(self.url + "/about", timeout=2))
                break
            except OSError:
                if self.process.poll() is not None:
                    raise SystemExit(f"{name} did not start: see {log.name}") from None
                time.sleep(0.1)
        else:
            raise SystemExit(f"{name} does not answer: see {log.name}")
        assert self.about["file"].startswith(f"{packages}/") and self.about["loop"].startswith("uvloop"), self.about
        self.pids = family(self.process.pid)
        for _ in range(60):  # until every worker has started
            before = spent(self.pids)
            time.sleep(0.5)
            self.pids = family(self.process.pid)
            if len(self.pids) > args.workers and spent(self.pids) - before < 0.03:
                break
        else:
            raise SystemExit(f"{name}: {len(self.pids)} processes, and they do not become idle")

    def stop(self):
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()


def cpus(args, cores):
    return sorted({core + distance for core in cores for distance in (0, args.sibling)})


def names(args, cores):
    return ",".join(map(str, cpus(args, cores)))


def load(args, service, case, seconds):
    _, path, script, waits = CASES[case]
    connections = args.workers * (args.waiting if waits else args.connections)
    client = cpus(args, args.client)
    threads = min(len(client), connections)
    script = ["-s", str(HERE / script)] if script else []
    command = ["taskset", "-c", names(args, args.client), args.wrk, f"-t{threads}", f"-c{connections}", f"-d{seconds}s", "--latency", *script, service.url + path]
    used, before, began = spent(service.pids), busy(), time.time()
    text = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    used, now, took = spent(service.pids) - used, busy(), time.time() - began

    def on(cores):
        return sum(now[cpu] - before[cpu] for cpu in cpus(args, cores)) / TICKS / took

    requests = int(re.search(r"(\d+) requests in", text)[1])
    return {
        "connections": connections,
        "rps": float(re.search(r"Requests/sec:\s+([\d.]+)", text)[1]),
        "cpu_us": round(used / requests * 1e6, 2),
        "p50": milliseconds(re.search(r"^\s+50%\s+(\S+)", text, re.M)[1]),
        "p99": milliseconds(re.search(r"^\s+99%\s+(\S+)", text, re.M)[1]),
        "server_used": round(used / took, 2),
        "client_used": round(on(args.client), 2),
        "others": round(on(args.server) - used / took, 2),
        "bad": "Non-2xx" in text or "Socket errors" in text,
    }


def milliseconds(text):
    value, unit = re.fullmatch(r"([\d.]+)(us|ms|s|m)", text).groups()
    return round(float(value) * {"us": 0.001, "ms": 1, "s": 1000, "m": 60000}[unit], 3)


def fetch(url, case):
    """The answer to the request that wrk sends."""
    script = CASES[case][2]
    headers, body = {}, None
    if script == "echo.lua":
        body = b"x" * 1024
    elif script == "browser.lua":
        source = (HERE / script).read_text().replace('string.rep("0f", 32)', '"' + "0f" * 32 + '"').replace('" .. "', "")
        headers = dict(re.findall(r'\["([^"]+)"\] = ["\'](.*?)["\'],', source))
        del headers["Connection"]
    try:
        with urllib.request.urlopen(urllib.request.Request(url + CASES[case][1], data=body, headers=headers), timeout=5) as reply:
            kept = {name: reply.headers[name] for name in ("content-type", "content-length", "cache-control")}
            return reply.status, kept, reply.read()
    except urllib.error.HTTPError as error:
        return error.code, {}, error.read()


def measure(args):
    args.place = Path(args.place).resolve()
    args.services = dict(each.split("=") for each in args.services.split(","))
    args.server, args.client = (list(map(int, each.split(","))) for each in (args.server, args.client))
    assert not set(args.server) & set(args.client)
    static = args.place / "static"
    static.mkdir(exist_ok=True)
    (static / "4k").write_bytes(b"x" * 4096)
    logs = args.place / "logs"
    logs.mkdir(exist_ok=True)
    chosen = args.cases.split(",")
    sites = list(dict.fromkeys(CASES[case][0] for case in chosen))
    path, port = Path(args.files[0]) if args.files else None, args.port
    done = collections.Counter()
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
    if path and path.exists():
        for line in open(path):
            row = json.loads(line)
            done[row["label"], row["service"], row["workers"], row["case"], row["round"]] += 1
    answers = collections.defaultdict(dict)
    with tempfile.TemporaryDirectory(prefix="copies-", dir=args.place) as copies:
        for number in range(1 if args.check else args.rounds):
            services = list(args.services)
            for name in services[:: -1 if number % 2 else 1]:
                packages = None
                for site in sites:
                    cases = [case for case in chosen if CASES[case][0] == site and not done[args.label, name, args.workers, case, number]]
                    if not cases:
                        continue
                    packages = packages or install(args.place / name, Path(copies).resolve() / ("x" * (1 + 7 * number)) / name)
                    port += 1
                    with open(logs / f"{name}-{args.workers}-{port}.log", "w") as log:
                        service = Service(args, name, site, packages, port, log)
                        try:
                            for case in cases:
                                if args.check:
                                    answers[case][name] = fetch(service.url, case)
                                    continue
                                load(args, service, case, 1)  # warm up
                                row = {"label": args.label, "service": name, "workers": args.workers, "case": case, "round": number, "at": round(time.time())}
                                row |= {"server_cores": len(args.server), "client_cores": len(args.client)} | load(args, service, case, args.seconds)
                                with open(path, "a") as out:
                                    out.write(json.dumps(row | {"about": service.about}) + "\n")
                        finally:
                            service.stop()
                if packages:
                    shutil.rmtree(packages.parents[2])
    for case, by in answers.items():
        first = next(iter(by.values()))
        same = all(answer == first for answer in by.values())
        print(f"{case:7} {'same' if same else 'DIFFERENT'} {first[0]} {first[1]} {len(first[2])} bytes")
        if not same:
            for name, answer in by.items():
                print(f"        {name}: {answer[0]} {answer[1]} {answer[2][:80]}")


def report(args):
    cells = collections.defaultdict(lambda: collections.defaultdict(list))
    rows = [json.loads(line) for name in args.files for line in open(name)]
    for row in rows:
        cells[row["label"], row["workers"], row["server_cores"], row["case"]][row["service"]].append(row)
    print("| label | workers / cores | case | service | RPS | lowest–highest | ratio | CPU µs | p50 ms | p99 ms | server CPUs | client CPUs | others |\n|---|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|")
    for (label, workers, cores, case), services in cells.items():
        for name, turns in services.items():
            middle = lambda field, of=turns: statistics.median(row[field] for row in of)
            ratio = f"{middle('rps') / middle('rps', services[args.old]):.2f}" if args.old in services else ""
            rates = [row["rps"] for row in turns]
            print(
                f"| {label} | {workers} / {cores} | {case} | {name} | {middle('rps'):,.0f} | {min(rates):,.0f}–{max(rates):,.0f} | {ratio} | {middle('cpu_us'):.1f} | {middle('p50'):.2f} | {middle('p99'):.2f} "
                f"| {statistics.median(row['rps'] * row['cpu_us'] for row in turns) / 1e6:.1f} | {middle('client_used'):.1f} of {2 * turns[0]['client_cores']} | {max(row['others'] for row in turns):.2f} |{' BAD' if any(row['bad'] for row in turns) else ''}"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", help="OUT.jsonl; with --report the files to read")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--old", default="orig")
    parser.add_argument("--place")
    parser.add_argument("--services")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--server")
    parser.add_argument("--client")
    parser.add_argument("--sibling", type=int, default=0)
    parser.add_argument("--cases", default=",".join(CASES))
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--seconds", type=int, default=4)
    parser.add_argument("--connections", type=int, default=32)
    parser.add_argument("--waiting", type=int, default=128)
    parser.add_argument("--env", action="append", default=[])
    parser.add_argument("--label", default="")
    parser.add_argument("--wrk", default="wrk")
    parser.add_argument("--port", type=int, default=9100)
    args = parser.parse_args()
    (report if args.report else measure)(args)
