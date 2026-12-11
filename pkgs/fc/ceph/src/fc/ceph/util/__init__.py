# also copied to pkgs/fc/agent/fc/util/runners.py
import asyncio
import ctypes
import json
import os
import shlex
import subprocess
import time
from subprocess import PIPE, CalledProcessError
from typing import Optional

from rich.console import Console

console = Console(markup=False, highlight=False)


## runner utils

LVM_QUERY_OPTIONS = ("--reportformat", "json", "--units", "b", "--nosuffix")


class JSONRunner(object):
    """Create simplified calls for tools that provide JSON CLIs.

    The idea here is that you can call "run.json.foobar" and
    a) the tool is automatically invoked in a way that it outputs
    JSON and b) that the JSON output is automatically returned
    in a Python structure and c) maybe even massaged a bit for
    usability for the caller.

    """

    def __init__(self, runner):
        self.runner = runner

    def __run__(self, name, *args, **kw):
        result = getattr(self.runner, name)(*args, **kw)
        result = json.loads(result)
        return result

    # Tool-specific overrides to ensure that the invoked tools return JSON and
    # to massage their output for usability.

    def sfdisk(self, *args, **kw):
        return self.__run__("sfdisk", "-J", *args, **kw)

    def ceph(self, *args, **kw):
        return self.__run__("ceph", "-f", "json", *args, **kw)

    def pvs(self, *args, **kw):
        result = self.__run__("pvs", *(LVM_QUERY_OPTIONS + args), **kw)
        return result["report"][0]["pv"]

    def vgs(self, *args, **kw):
        result = self.__run__("vgs", *(LVM_QUERY_OPTIONS + args), **kw)
        return result["report"][0]["vg"]

    def lvs(self, *args, **kw):
        result = self.__run__("lvs", *(LVM_QUERY_OPTIONS + args), **kw)
        return result["report"][0]["lv"]

    def lsblk(self, *args, **kw):
        return self.__run__("lsblk", "-J", *args, **kw)["blockdevices"]

    def radosgw_admin(self, *args, **kw):
        return self.__run__("radosgw-admin", "--format", "json", *args, **kw)

    def lsblk_linear(self, *args, **kw):
        """Return a linearized version of the nested lsblk structure.

        To keep the resulting data structure simple we remove the
        "children" keys from each record - otherwise every node would show
        up twice, once in a tree structure and once as a top level entry.

        """
        result = []
        candidates = self.lsblk(*args, *kw)
        while candidates:
            candidate = candidates.pop()
            candidates.extend(candidate.pop("children", []))
            result.append(candidate)
        return result

    def rbd(self, *args, **kw):
        return self.__run__("rbd", "--format", "json", *args, **kw)

    def rados(self, *args, **kw):
        return self.__run__("rados", "--format", "json", *args, **kw)


class Runner(object):
    def __init__(
        self,
        aliases={},
        default_options=dict(check=True, stdout=PIPE, stderr=PIPE),
    ):
        self.__aliases = aliases
        self.default_options = default_options

        self.json = JSONRunner(self)

    def __getattr__(self, name):
        name = self.__aliases.get(name, name)

        def callable(*args: str, **kw):
            options = self.default_options.copy()

            options.update(kw)

            console.print(
                "$", name, shlex.join([str(a) for a in args]), style="grey50"
            )

            check = options["check"]
            options["check"] = True

            try:
                return subprocess.run((name,) + args, **options).stdout
            except subprocess.CalledProcessError as e:
                stdout = e.stdout
                stderr = e.stderr
                if "encoding" not in options:
                    stdout = stdout.decode("ascii", errors="replace")
                    stderr = stderr.decode("ascii", errors="replace")
                console.print(f"> return code: {e.returncode}", style="red")
                console.print("> stdout:", style="red")
                console.print(stdout, style="red")
                console.print("> stderr:", style="red")
                console.print(stderr, style="red")
                if check:
                    raise

        return callable

    # tool-specific overrides providing special error handling

    def blkdiscard(self, *args, **kw):
        try:
            self.__getattr__("blkdiscard")(*args, **kw)
        except CalledProcessError as e:
            if "ioctl failed: " in e.stderr.decode("ascii"):
                print(
                    "blkdiscard failed with Remote I/O error. Assuming disk (firmware) oddities, continuing."
                )
            else:
                raise


class AsyncRunner(object):
    """`Runner` counterpart for coroutines: same command echo, error reporting
    and `check` semantics, but without blocking the event loop."""

    def __init__(self, aliases={}):
        self.__aliases = aliases

    async def _run(
        self,
        name,
        *args: str,
        input: Optional[bytes] = None,
        check: bool = True,
        encoding: Optional[str] = None,
    ):
        console.print(
            "$", name, shlex.join([str(a) for a in args]), style="grey50"
        )
        proc = await asyncio.create_subprocess_exec(
            name,
            *args,
            stdin=(
                asyncio.subprocess.PIPE
                if input is not None
                else asyncio.subprocess.DEVNULL
            ),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate(input)
        if proc.returncode:
            console.print(f"> return code: {proc.returncode}", style="red")
            console.print("> stdout:", style="red")
            console.print(stdout.decode("ascii", errors="replace"), style="red")
            console.print("> stderr:", style="red")
            console.print(stderr.decode("ascii", errors="replace"), style="red")
            if check:
                raise subprocess.CalledProcessError(
                    proc.returncode, (name, *args), stdout, stderr
                )
        return stdout.decode(encoding) if encoding else stdout

    def __getattr__(self, name):
        name = self.__aliases.get(name, name)

        async def callable(*args: str, **kw):
            return await self._run(name, *args, **kw)

        return callable


RUNNER_ALIASES = {
    "ceph_osd": "ceph-osd",
    "ceph_mgr": "ceph-mgr",
    "ceph_mon": "ceph-mon",
    "ceph_authtool": "ceph-authtool",
    "mkfs_ext4": "mkfs.ext4",
    "mkfs_xfs": "mkfs.xfs",
    "rbd_locktool": "rbd-locktool",
    "radosgw_admin": "radosgw-admin",
}

run = Runner(aliases=RUNNER_ALIASES)
run_async = AsyncRunner(aliases=RUNNER_ALIASES)


def mount_status(mountpoint):
    """Return the absolute path to the kernel device used for a given
    mountpoint.

    Returns a false value if the given path is not currently a mountpoint.

    """
    for device in run.json.lsblk_linear():
        if device.get("mountpoint", None) == mountpoint:
            return device["name"]
        for candidate in device.get("mountpoints", []):
            if candidate == mountpoint:
                return device["name"]
    return False


def kill(pid_file):
    if not os.path.exists(pid_file):
        console.print(
            f"PID file {pid_file} not found. Not killing.", style="red"
        )
        return

    with open(pid_file) as f:
        pid = f.read().strip()
    run.kill(pid)
    counter = 0
    while os.path.exists(f"/proc/{pid}"):
        counter += 1
        time.sleep(1)
        print(".", end="", flush=True)
        if not counter % 30:
            # We already sent a kill signal earlier so even when
            # the proc file existed the process might have
            # exited and we're fine with kill not finding the pid
            # any longer.
            run.kill(pid, check=False)
    print()


# Implement mlock to avoid swapping as we store sensitive data (like encryption)
# keys.
# Constants defined by kernel, not dynamically accessible here:
# https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git/tree/include/uapi/asm-generic/mman.h#n18

MCL_CURRENT = 1
MCL_FUTURE = 2

libc = ctypes.CDLL("libc.so.6", use_errno=True)


def mlockall():
    result = libc.mlockall(MCL_CURRENT | MCL_FUTURE)
    if result != 0:
        raise Exception("cannot lock memory, errno=%s" % ctypes.get_errno())


def prompt_bool(msg: str, default) -> bool:
    choice = default
    prompt = "[y]/n:" if default else "y/[n]:"
    print(msg, prompt, end=" ")
    while True:
        resp = input()
        match resp:
            case "n":
                choice = False
                break
            case "y":
                choice = True
                break
            case "":
                choice = default
                break
            case _:
                print(f"Invalid input '{resp}', retry.")
                continue
    return choice
