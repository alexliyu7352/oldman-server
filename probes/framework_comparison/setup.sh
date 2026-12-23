#!/usr/bin/env bash
# What drive.py runs besides this project: the Python entries of
# web-frameworks-benchmark (the-benchmarker/web-frameworks) at the commit
# measured (weft's from the last one with these three routes), unpacked into
# apps/, and one virtual environment per service in venvs/ with the versions
# measured, on CPython 3.14 (as the site's python/config.yaml). Both are made in
# build/framework-comparison, or in SETUP_DIR (then give drive.py its APPS and
# VENVS). Django-Bolt has no entry on the site: its app is in django-bolt/ here.
# peregrine (manylinux_2_35 wheels) and socketify (no CPython 3.14 wheel) do
# not install on Ubuntu 20.04 and are left out.
#
#   bash probes/framework_comparison/setup.sh [PYTHON]    (default: python3.14)
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
out="${SETUP_DIR:-$root/build/framework-comparison}"
commit=26106b6537a5e64e56221a2b8a62b327e6bfd0fc
weft_commit=eb2f9094cb29b8bc8098316f6978544188c56043
python="${1:-python3.14}"
apps=(asgineer blacksheep emmett fastapi fastpysgi-wsgi lihil litestar oxapy robyn sanic starlette
      veil wred)
uvicorn='uvicorn[standard]==0.58.0 uvloop==0.24.0'
declare -A packages=(
  [fastpysgi-wsgi]='fastpysgi==0.6'
  [weft]='weft-server==0.3.0'
  [wred]='wred==0.15 weft-server==0.3.0'
  [oxapy]='oxapy==0.11.7'
  [robyn]='robyn==0.88.0'
  [veil]='veil-api==0.11.0'
  [django-bolt]='django-bolt==0.14.0 django==6.1.4'
  [emmett]='emmett[uvloop]==2.8.3 granian==2.8.10 uvloop==0.24.0'
  [sanic]='sanic==25.12.1 uvloop==0.22.1'
  [blacksheep]="blacksheep==2.6.4 $uvicorn"
  [starlette]="starlette==1.11.2 $uvicorn"
  [litestar]="litestar==2.25.0 $uvicorn"
  [fastapi]="fastapi==0.168.4 $uvicorn"
  [lihil]="lihil==0.2.41 $uvicorn"
  [asgineer]="asgineer==0.9.5 $uvicorn"
)

mkdir -p "$out/apps" "$out/venvs"
unpack() {  # COMMIT APP...
  local commit="$1" archive="$out/web-frameworks-$1.tar.gz"
  [[ -f "$archive" ]] || curl -sSfL -o "$archive" \
    "https://codeload.github.com/the-benchmarker/web-frameworks/tar.gz/$commit"
  for app in "${@:2}"; do
    rm -rf "${out:?}/apps/$app"
    tar -xzf "$archive" -C "$out/apps" --strip-components=2 "web-frameworks-$commit/python/$app"
  done
}
unpack "$commit" "${apps[@]}"
unpack "$weft_commit" weft-asgi weft-wsgi
for name in "${!packages[@]}"; do
  venv="$out/venvs/$name"
  [[ -x "$venv/bin/python" ]] || uv venv --quiet --python "$python" "$venv"
  # Without this project's own constraints (pyproject.toml).
  # shellcheck disable=SC2086
  uv pip install --quiet --no-config --python "$venv/bin/python" ${packages[$name]}
done
