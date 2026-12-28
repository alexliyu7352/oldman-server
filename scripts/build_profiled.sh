#!/usr/bin/env bash
# The extensions and the io_uring runtime as released: optimized with the
# profile of a training run (scripts/profile_training.py). Built twice in one
# directory, where GCC finds an object's profile by its path: first with
# counters, then with what the training run counted. Code the training never
# reaches, and segment.cc, for which it makes no difference, is optimized as in
# an ordinary build (-fprofile-partial-training).
#
#   scripts/build_profiled.sh BUILD PYTHON CMAKE_ARGUMENT...
#
# BUILD: the build directory, made anew. PYTHON: runs the training; it needs
# the package's declared requirements. BUILD_JOBS: parallel jobs (default: the
# CPU count). Both builds write the extension into the tree.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
build="$(realpath -m "$1")"
python="$2"
shift 2
profile="$build/profile"

build_with() {
  cmake -S "$root" -B "$build" -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_CXX_FLAGS="$1" "${@:2}"
  cmake --build "$build" --target _native -j "${BUILD_JOBS:-$(nproc)}"
}

rm -rf "$build"
mkdir -p "$profile"
build_with "-fprofile-generate=$profile -fprofile-update=prefer-atomic" "$@"
"$python" "$root/scripts/profile_training.py"
if [[ -z "$(find "$profile" -name '*.gcda' -print -quit)" ]]; then
  echo "the training run left no profile in $profile" >&2
  exit 1
fi
build_with "-fprofile-use=$profile -fprofile-correction -fprofile-partial-training" "$@"
