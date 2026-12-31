#!/usr/bin/env bash
# Tests built wheels the way users get them: each installed into a fresh
# virtual environment of its CPython, first alone (it must import with only its
# declared requirements), then with the test dependencies for the
# framework suites served by the asyncio server and by the native host (with a
# shard thread and in the same-thread mode), and the native host's runs
# (workers, unix sockets, reactor backends). Runs from the source tree, whose
# src/ is not on the path, so the installed package is what is tested.
#
#   scripts/test_wheels.sh WHEEL...               (in the manylinux container)
#   scripts/test_wheels.sh --io-uring WHEEL...    the framework suites on io_uring, in place of those
set -euo pipefail
io_uring=false
if [[ "${1:-}" == --io-uring ]]; then io_uring=true; shift; fi

root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
export PATH="/opt/python/cp312-cp312/bin:$PATH"
python -m pip install --quiet "uv==0.9.18"
failed=()
# Every library a wheel carries comes with its license.
python scripts/check_wheel_licenses.py "$@" || failed+=("licenses")
# Every wheel and every suite runs even after a failure, so that one run shows
# them all; the exit status says whether any failed.
for wheel in "$@"; do
  tag="$(basename "$wheel" | cut -d- -f3)"            # cp312 ...
  python="/opt/python/$tag-$tag/bin/python"
  venv="$(mktemp -d)/venv"
  uv venv --quiet --python "$python" "$venv"
  echo "== $(basename "$wheel")"
  # With only its declared requirements, as pip installs it.
  uv pip install --quiet --python "$venv/bin/python" "$wheel"
  "$venv/bin/python" -I -c "from oldman_server import OldmanServer; OldmanServer('wheel')" \
    || failed+=("$tag: declared requirements")
  uv pip install --quiet --python "$venv/bin/python" "$wheel" --group test
  # Not the tree's package: the installed one.
  "$venv/bin/python" -I -c "import oldman_server.native._native as n; assert '/site-packages/' in n.__file__, n.__file__" \
    || failed+=("$tag: import")
  if $io_uring; then
    # Where the system refuses io_uring the server takes epoll, and the suites
    # would pass without having used it; without the flags (Linux 5.19:
    # COOP_TASKRUN, TASKRUN_FLAG) they would use it as on an older kernel only.
    PYTHONPATH=tests "$venv/bin/python" -c "from test_sanic_native_run import io_uring_available as a; assert a(0x300), 'no io_uring here, or not with its flags'" \
      || failed+=("$tag: io_uring is not available")
    "$venv/bin/python" -m pytest -q -p no:cacheprovider -rf tests/test_sanic_native_run.py -k "reactor_backend_setting and io_uring" \
      || failed+=("$tag: the native host does not take io_uring")
    for layout in OLDMAN_SERVER_NATIVE_SHARDS=1 OLDMAN_SERVER_NATIVE_SAME_THREAD=true; do
      env OLDMAN_SERVER_NATIVE_SERVER=true OLDMAN_SERVER_NATIVE_REACTOR_BACKEND=io_uring "$layout" \
        "$venv/bin/python" -m pytest -q -p no:cacheprovider -rf tests/framework \
        || failed+=("$tag: framework suites (native host on io_uring, $layout)")
    done
    continue
  fi
  OLDMAN_SERVER_NATIVE_SERVER=false \
    "$venv/bin/python" -m pytest -q -p no:cacheprovider -rf tests/framework \
    || failed+=("$tag: framework suites (asyncio server)")
  OLDMAN_SERVER_NATIVE_SERVER=true OLDMAN_SERVER_NATIVE_SHARDS=1 \
    "$venv/bin/python" -m pytest -q -p no:cacheprovider -rf tests/framework \
    || failed+=("$tag: framework suites (native host)")
  OLDMAN_SERVER_NATIVE_SERVER=true OLDMAN_SERVER_NATIVE_SAME_THREAD=true \
    "$venv/bin/python" -m pytest -q -p no:cacheprovider -rf tests/framework \
    || failed+=("$tag: framework suites (native host, same-thread mode)")
  "$venv/bin/python" -m pytest -q -p no:cacheprovider -rf tests/test_sanic_native_run.py tests/test_sanic_native_workers.py \
    || failed+=("$tag: native host runs")
  "$venv/bin/python" -m pytest -q -p no:cacheprovider -rf tests/routing \
    || failed+=("$tag: router suites")
done
if (( ${#failed[@]} )); then
  printf 'failed: %s\n' "${failed[@]}"
  exit 1
fi
