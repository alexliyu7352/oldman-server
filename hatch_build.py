"""Wheel build hook for the native extensions.

The native host (oldman_server.native._native), the io_uring build of its
runtime (liboldman_native_uring.so, which the host loads when asked for) and
oldman_server.segment are built with CMake outside the Python build:
scripts/build.sh during development, scripts/build_wheels.sh for a release. A
wheel carries the building interpreter's extensions and that library from the
tree and is tagged for that interpreter and platform (the release then makes it
a manylinux wheel with auditwheel). Without the host (a wheel built from
the source distribution, for example) the build fails: such a wheel would
install a package without its native host. OLDMAN_SERVER_PURE_WHEEL=1 builds
that pure Python wheel instead, for the asyncio server only and without
segment. An editable install for development is not affected.
"""
import os
import sysconfig
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class NativeExtension(BuildHookInterface):
    def initialize(self, version, build_data):
        if self.target_name != "wheel" or version != "standard":
            return
        suffix = sysconfig.get_config_var("EXT_SUFFIX")
        package = Path(self.root, "src", "oldman_server")
        extension = package / "native" / f"_native{suffix}"
        if not extension.is_file():
            if os.environ.get("OLDMAN_SERVER_PURE_WHEEL") == "1":
                return
            raise RuntimeError(
                f"the native extension {extension} has not been built (scripts/build.sh); "
                "OLDMAN_SERVER_PURE_WHEEL=1 builds a pure Python wheel without it")
        # *.so is git-ignored, so only this interpreter's extensions go in.
        for built in (extension, extension.with_name("liboldman_native_uring.so"), package / f"segment{suffix}"):
            if not built.is_file():
                raise RuntimeError(f"{built} has not been built (scripts/build.sh)")
            build_data["force_include"][str(built)] = f"oldman_server/{built.relative_to(package).as_posix()}"
        build_data["pure_python"] = False
        build_data["infer_tag"] = True
