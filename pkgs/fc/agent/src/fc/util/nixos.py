"""Helpers for interaction with the NixOS system"""

import itertools
import os
import os.path as p
import re
import resource
import subprocess
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from subprocess import PIPE, STDOUT
from typing import TYPE_CHECKING, Optional

import requests
import structlog

from fc.util.channel import Channel
from fc.util.lock import locked
from fc.util.subprocess_helper import (
    get_popen_stderr_lines,
    get_popen_stdout_lines,
)

_log = structlog.get_logger()

requests_session = requests.session()

PHRASES = re.compile(r"would (\w+) the following units: (.*)$")
FC_ENV_FILE = "/etc/fcio_environment_name"
RE_FC_CHANNEL = re.compile(
    r"https://hydra.flyingcircus.io/build/(\d+)/download/1/nixexprs.tar.xz"
)
RE_NUMERIC_VERSION = re.compile(r"\D*([\d.]+)[^\d.]?.*")

NIX_EVAL_WARNINGS_FILE = Path("/var/lib/fc-agent/fcio_nix_eval_warnings")


UnitChanges = dict[str, list[str]]


class ChannelException(Exception):
    def __init__(self, msg=None, stdout=None, stderr=None):
        self.stdout = stdout
        self.stderr = stderr
        lines = []
        if msg:
            lines.append(msg)
        if stdout is not None:
            lines.append("Stdout:")
            lines.append(stdout)

        if stderr is not None:
            lines.append("Stderr:")
            lines.append(stderr)

        self.msg = "\n".join(lines)


class ChannelUpdateFailed(ChannelException):
    pass


class BuildFailed(ChannelException):
    pass


class SwitchFailed(ChannelException):
    pass


class RegisterFailed(ChannelException):
    pass


class DryActivateFailed(ChannelException):
    pass


class Specialisation(Enum):
    KEEP_CURRENT = 1
    BASE_CONFIG = 2


@dataclass(eq=True, repr=False)
class KernelIdentifier:
    store_name: str

    def __repr__(self):
        """attempts to print the kernel version, falls back to printing the
        full name.
        Equality is always tested against the full name though.
        """
        try:
            name_parts = self.store_name.split("-")
            package_name = name_parts[-2]
            package_version = name_parts[-1]
            return f"<Kernel: {package_name} v{package_version}>"
        except IndexError:
            return f"<Kernel: {self.store_name}>"


def system_kernel(system_top_level: Path) -> KernelIdentifier:
    """Return the kernel package name of a given system."""
    # a system holds a reference to its kernel as a symlink
    try:
        kernel_package_path = (system_top_level / "kernel").readlink()
    except FileNotFoundError:
        raise RuntimeError(f"{system_top_level} references no kernel.")
    return kernel_package(kernel_package_path)


def kernel_package(kernel_store_path: Path) -> KernelIdentifier:
    """Return an identifier describing a kernel package.
    Essentially, this identifier is the name of the nix store path, plus some
    convenient representation.

    The kernel store path is /nix/store/xyz-linux-6.12.51/bzImage on a live system.
    We want xyz-linux-6.12.51, which is the parent of bzImage.

    The returned kernel name is **not** the kernel version, but the store path
    name of the kernel package. When checking the necessity of a reboot, we only
    care about a *difference* in kernel packages, not exact version number
    differences. E.g. we still want to reboot when recompiling the same kernel
    release with different options, resulting in a different store path.
    """

    return KernelIdentifier(kernel_store_path.parent.name)


def current_fc_environment_name(log=_log) -> Optional[str]:
    env_path = Path(FC_ENV_FILE)
    if env_path.exists():
        environment = env_path.read_text()
        log.debug("fc-environment", env=environment)
        return environment
    else:
        log.debug("fc-environment-env-file-missing", filename=FC_ENV_FILE)
        return None


def channel_version(channel_url, log=_log) -> str:
    try:
        nixpkgs_path = subprocess.run(
            ["nix-instantiate", "-I", channel_url, "--find-file", "."],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as e:
        log.error(
            "channel-version-failed",
            msg="getting version file from channel failed",
            stderr=e.stderr,
        )
        raise

    version = Path(nixpkgs_path, ".version").read_text()
    suffix = Path(nixpkgs_path, ".version-suffix").read_text()

    return version + suffix


def get_fc_channel_build(channel_url: str, log=_log) -> Optional[str]:
    channel_match = RE_FC_CHANNEL.match(channel_url)
    if channel_match:
        return channel_match.group(1)
    else:
        log.warn(
            "no-fc-channel-url",
            _replace_msg=(
                "Cannot get build number. This does not look like a resolved "
                f"FC channel URL: {channel_url}"
            ),
            channel_url=channel_url,
        )
        return None


CURRENT_SYSTEM = Path("/run/current-system")


def os_release(system: Path | None = None):
    if not system:
        # Not used as default arg due to monkeypatch support.
        system = CURRENT_SYSTEM
    result = {}

    # On some machines, this path is a str when this runs in maintenance.
    # So convert it to Path.
    if not isinstance(system, Path):
        system = Path(system)

    for line in (system / "etc/os-release").read_text().splitlines():
        line = line.strip()
        if line.startswith("#"):
            continue
        if not line:
            continue
        k, v = line.split("=", maxsplit=1)
        if v and v[0] in set("'\""):
            assert len(v) >= 2
            assert v[0] == v[-1]
            v = v[1:-1]
        result[k] = v
    return result


def current_nixos_channel_version() -> str:
    is_local = False
    if is_local:
        return "local-checkout"

    label_comp = [
        "/root/.nix-defexpr/channels/nixos/{}".format(c)
        for c in [".version", ".version-suffix"]
    ]

    return "".join(open(f).read() for f in label_comp)


def current_nixos_channel_url(channel_name="nixos", log=_log) -> Optional[str]:
    if not p.exists("/root/.nix-channels"):
        log.warn(
            "nix-channel-file-missing",
            _replace_msg="/root/.nix-channels does not exist, doing nothing",
        )
        return None
    try:
        with open("/root/.nix-channels") as f:
            for line in f.readlines():
                url, name = line.strip().split(" ", 1)
                if name == channel_name:
                    log.debug("nixos-channel-found", channel=url)
                    return url
    except OSError:
        log.error(
            "nix-channel-file-error",
            "Failed to read .nix-channels. See exception for details.",
            exc_info=True,
        )
    return None


def current_system(log=_log) -> Optional[str]:
    if not p.exists(CURRENT_SYSTEM):
        log.warn("current-system-missing")
        return None

    return os.path.realpath(CURRENT_SYSTEM)


def resolve_url_redirects(url):
    if not url.endswith("nixexprs.tar.xz"):
        url = p.join(url, "nixexprs.tar.xz")

    res = requests_session.head(url, allow_redirects=True)
    res.raise_for_status()

    return res.url


def detect_systemd_unit_changes(dry_activate_lines):
    changes: UnitChanges = {
        "start": [],
        "stop": [],
        "restart": [],
        "reload": [],
    }
    for line in dry_activate_lines:
        m = PHRASES.match(line)
        if m is not None:
            action = m.group(1)
            units = [unit.strip() for unit in m.group(2).split(",")]
            changes[action] = units
    return changes


def format_unit_change_lines(unit_changes):
    # Clean up raw unit changes: usually, units are stopped and
    # started shortly after for updates. They get their own category
    # "Start/Stop" to separate them from permanent stops and starts.
    pretty_unit_changes = {}
    start_units = set(unit_changes["start"])
    stop_units = set(unit_changes["stop"])
    reload_units = set(unit_changes["reload"])
    start_stop_units = start_units.intersection(stop_units)
    pretty_unit_changes["Start/Stop"] = start_stop_units
    pretty_unit_changes["Restart"] = set(unit_changes["restart"])
    pretty_unit_changes["Start"] = start_units - start_stop_units
    pretty_unit_changes["Stop"] = stop_units - start_stop_units
    pretty_unit_changes["Reload"] = reload_units - {"dbus.service"}

    unit_change_lines = []

    for cat, units in pretty_unit_changes.items():
        if units:
            unit_str = ", ".join(
                u.replace(".service", "") for u in sorted(units)
            )
            unit_change_lines.append(f"{cat}: {unit_str}")

    return unit_change_lines


def update_system_channel(channel_url, log=_log):
    """Update nixos channel URL if changed and fetch new contents."""
    current_channel_url = current_nixos_channel_url(log=log)

    if current_channel_url == channel_url:
        log.debug("system-channel-url-unchanged")
    else:
        log.info(
            "system-channel-url-changed",
            _replace_msg="System channel URL changed from {current_channel_url} to {new_channel_url}",
            current_channel_url=current_channel_url,
            new_channel_url=channel_url,
        )

        try:
            subprocess.run(
                ["nix-channel", "--add", channel_url, "nixos"],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.SubprocessError as e:
            raise ChannelUpdateFailed(stdout=e.stdout, stderr=e.stderr)

    proc = subprocess.Popen(
        ["nix-channel", "--update", "nixos"],
        stdout=PIPE,
        stderr=PIPE,
        text=True,
    )
    log.info(
        "system-channel-update-started",
        _replace_msg="Channel update command started with PID: {cmd_pid}",
        cmd_pid=proc.pid,
    )

    stdout_lines = get_popen_stdout_lines(
        proc, log, "system-channel-update-out"
    )
    stdout = "".join(stdout_lines)
    proc.wait()

    if proc.returncode == 0:
        log.debug("system-channel-update-succeeded")
    else:
        stderr = proc.stderr.read()
        log.error(
            "system-channel-update-failed",
            _replace_msg="System channel update failed, see command output for details.",
            stdout=stdout,
            stderr=stderr,
        )
        raise ChannelUpdateFailed(stdout=stdout, stderr=stderr)


def find_nix_eval_warnings(stderr: str) -> list[str]:
    """Returns the evaluation warnings raised by either `builtins.warn` or the
    NixOS module warning system `config.warnings`.
    Evaluation warnings raised in e.g. package definitions are not accessible via
    the `config.warnings` module endpoint, hence need to be grabbed from stderr.
    """

    WARNINGS_MARKER = "evaluation warning: "
    # As long as lix lacks a `builtins.warn`, the `lib.warn` NixOS code falls
    # back to traces
    WARNINGS_MARKER_LEGACY = "trace: evaluation warning: "
    lines = filter(
        lambda line: (
            line.startswith(WARNINGS_MARKER)
            or line.startswith(WARNINGS_MARKER_LEGACY)
        ),
        stderr.splitlines(),
    )
    return list(
        map(
            lambda line: line.removeprefix(WARNINGS_MARKER).removeprefix(
                WARNINGS_MARKER_LEGACY
            ),
            lines,
        )
    )


def find_nix_build_error(stderr: str, log=_log) -> str:
    """Returns the (hopefully) interesting part of the error message from Nix
    build output or a generic message if nothing is found.
    """

    # Define variables to make sure they are available for parse error handling.
    lines = None
    num_lines = None

    try:
        lines = stderr.splitlines()
        num_lines = len(lines)
        error_lines: list[str] = []

        lines = list(
            itertools.dropwhile(
                lambda line: not line.startswith("error:"), lines
            )
        )

        for pos, line in enumerate(lines):
            line = line.strip()
            if error_lines:
                if not line:
                    continue
                elif line.startswith(("- In", "at ")):
                    error_lines.append(line)
                else:
                    break
            elif line.startswith("error:"):
                error = line.removeprefix("error:").strip()

                if error.startswith("builder for "):
                    if ";" in line:
                        error_lines.append(error.split(";")[0])
                    else:
                        error_lines.append(error)
                elif (
                    pos + 1 < len(lines)
                    and lines[pos + 1].strip() == "Failed assertions:"
                ):
                    error_lines.append("Failed assertions:")
                    error_lines.extend(
                        line.strip() for line in lines[pos + 2 :]
                    )
                    break
                elif not error:
                    continue
                else:
                    error_lines.append(error)

        if error_lines:
            return "\n".join(error_lines)

    except Exception:
        log.error(
            "find-nix-build-error-failed",
            tail_lines=lines[-25:] if lines else None,
            num_lines=num_lines,
            exc_info=True,
        )

    # We haven't found an error message we know, fall back to generic error message
    return "Building the system failed!"


def get_free_store_disk_space(log):
    """
    Returns free disk space for the device where /nix/store resides, in bytes.
    """
    statvfs = os.statvfs("/nix/store")
    return statvfs.f_frsize * statvfs.f_bavail


def system_closure_size(log, system_path: Path):
    args = ["nix", "path-info", "-S", system_path]
    try:
        result = subprocess.run(
            args,
            check=True,
            capture_output=True,
            text=True,
        )
        size = result.stdout.split()[1]

    except subprocess.CalledProcessError:
        log.error("nix-path-info-failed", args=args, exc_info=True)
        raise

    return int(size)


def _increase_soft_fd_limit():
    """Increases the "soft" file descriptor limit (which is the actual limit)
    if it's currently at the default value.
    If the function finds a non-default value, it's kept as-is.
    The limit can be increased from the outside by setting LimitNOFile in the
    systemd unit, for example.

    To be used with the `preexec_fn` argument of `Popen`. This way,
    the change is scoped to the new process and doesn't affect the calling process.
    """
    rlimit_nofile = resource.getrlimit(resource.RLIMIT_NOFILE)
    if rlimit_nofile[0] != 1024:
        # Non-default setting for the soft fd limit, keep it as-is.
        return

    soft_limit = min(2000, rlimit_nofile[1])
    hard_limit = rlimit_nofile[1]
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft_limit, hard_limit))


def dry_activate_system(system_path, log=_log) -> UnitChanges:
    cmd = [f"{system_path}/bin/switch-to-configuration", "dry-activate"]
    log.info(
        "system-dry-activate-start",
        _replace_msg=f"Dry-activating new system: {system_path}",
        system=system_path,
    )
    log.debug("system-dry-activate-cmd", cmd=" ".join(cmd))

    proc = subprocess.Popen(cmd, stdout=PIPE, stderr=STDOUT, text=True)
    stdout_lines = get_popen_stdout_lines(proc, log, "system-dry-activate-out")
    proc.wait()

    if proc.returncode != 0:
        log.error(
            "system-dry-activate-failed",
            msg="Dry-activating the new system failed!",
            stdout="\n".join(stdout_lines),
        )
        raise DryActivateFailed()

    unit_changes = detect_systemd_unit_changes(stdout_lines)
    log.debug(
        "system-dry-activate-unit-changes",
        start=unit_changes["start"],
        stop=unit_changes["stop"],
        restart=unit_changes["restart"],
        reload=unit_changes["reload"],
    )
    return unit_changes


def register_system_profile(system_path, log=_log):
    cmd = [
        "nix-env",
        "--profile",
        "/nix/var/nix/profiles/system",
        "--set",
        system_path,
    ]
    log.debug("register-system-profile-command", cmd=" ".join(cmd))

    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as e:
        log.error(
            "register-system-profile-failed",
            _replace_msg="Registering the new system in the profile failed!",
            stdout=e.stdout,
            stderr=e.stderr,
        )
        raise RegisterFailed(stdout=e.stdout, stderr=e.stderr)


def get_specialisation_path_for_system(
    system_path: Path, specialisation: str | Specialisation, log
):
    match specialisation:
        case Specialisation.KEEP_CURRENT:
            current_specialisation_file = Path("/etc/specialisation")
            if current_specialisation_file.exists():
                specialisation_name = (
                    current_specialisation_file.read_text().strip()
                )
                log.debug(
                    "specialisation-keep-current",
                    specialisation=specialisation_name,
                )
            else:
                log.debug("specialisation-keep-base-config")
                specialisation_name = None
        case Specialisation.BASE_CONFIG:
            log.debug("base-config-requested")
            specialisation_name = None
        case specialisation_name:
            log.debug(
                "specialisation-requested", specialisation=specialisation_name
            )

    if specialisation_name:
        return Path(system_path) / "specialisation" / specialisation_name
    else:
        return system_path


def build(
    channel: Optional["Channel"] = None,
    build_options: list[str] = [],
    out_link: str | Path | None = None,
    show_trace: bool = False,
    eval_warnings_file=NIX_EVAL_WARNINGS_FILE,
    log=_log,
) -> str:
    """
    Build system with channel or channel_url. Works like nixos-rebuild build.
    Does not modify the running system.
    """
    rlimit_nofile = resource.getrlimit(resource.RLIMIT_NOFILE)

    channel_url = None
    if channel:
        channel_url = channel.resolved_url
        log.debug(
            "channel-build-start",
            url=channel_url,
            name=channel.name,
            environment=channel.environment,
            is_local=channel.is_local,
        )
        if channel.is_local:
            channel.check_local_channel()

    if show_trace:
        build_options.append("--show-trace")

    log.debug(
        "system-build-start",
        channel=channel_url,
        soft_file_descriptor_limit=rlimit_nofile[0],
        hard_file_descriptor_limit=rlimit_nofile[1],
    )

    cmd = [
        "nix-build",
        "--no-build-output",
        "<nixpkgs/nixos>",
        "-A",
        "system",
    ]

    if channel_url:
        cmd.extend(["-I", channel_url])

    if out_link:
        cmd.extend(["--out-link", str(out_link)])
    else:
        cmd.append("--no-out-link")

    if build_options:
        cmd.extend(build_options)

    log.debug("system-build-command", cmd=" ".join(cmd))

    proc = subprocess.Popen(
        cmd,
        stdout=PIPE,
        stderr=PIPE,
        text=True,
        preexec_fn=_increase_soft_fd_limit,
    )
    log.info(
        "system-build-started",
        _replace_msg="Nix build command started with PID: {cmd_pid}",
        cmd_pid=proc.pid,
    )

    stderr_lines = get_popen_stderr_lines(proc, log, "system-build-out")
    stderr = "".join(stderr_lines).strip()
    proc.wait()

    if stderr:
        changed = True
        # Write NixOS and nix eval warnings to a file, separated by two newlines.
        # We use that for `fc-manage check` to display (deprecation) warnings.
        eval_warnings = find_nix_eval_warnings(stderr)
        # TODO: make out path parameterisable
        eval_warnings_file.write_text("\n\n".join(eval_warnings))
    else:
        stderr = None
        changed = False

    if proc.returncode == 0:
        if changed:
            msg = "Successfully built new system (closure size {size})."
        else:
            msg = "No building needed, wanted system was already present."

        system_path = proc.stdout.read().strip()
        try:
            size_bytes = system_closure_size(log, Path(system_path))
            size_humanized = f"{size_bytes / 1024**3:.1f} GiB"
        except Exception:
            size_humanized = None

        log.info(
            "system-build-succeeded",
            _replace_msg=msg,
            changed=changed,
            build_output=stderr,
            size=size_humanized,
        )
    else:
        build_error = find_nix_build_error(stderr, log)
        msg = build_error.replace("}", "}}").replace("{", "{{")
        stdout = proc.stdout.read().strip() or None
        log.error(
            "system-build-failed",
            # we need to escape the curly braces because _replace_msg is
            # interpreted as format string.
            _replace_msg=msg,
            stdout=stdout,
            stderr=stderr,
        )
        raise BuildFailed(msg=msg, stdout=stdout, stderr=stderr)

    log.debug(
        "system-build-finished", system=system_path, size_bytes=size_bytes
    )
    assert system_path.startswith("/nix/store/"), (
        f"Output doesn't look like a Nix store path: {system_path}"
    )

    if channel:
        channel.system_path = system_path

    return system_path


def switch_to_system(
    system_path: str | Path, lazy, switch_type: str, log=_log
) -> bool:
    """
    This is the interal implementation that actually switches to a built system.

    NOTE: Consumers outside of this module should use switch_to_configuration
    or switch if they don't implement the release path and locking logic themself.
    """
    system_path = Path(system_path).resolve()
    if lazy and Path("/run/current-system").resolve() == system_path:
        log.info(
            "system-switch-skip",
            _replace_msg="Lazy: system config did not change, skipping switch.",
            system=system_path,
        )
        return False

    log.info(
        "system-switch-start",
        _replace_msg="Switching to new system configuration: {system}",
        system=system_path,
    )

    cmd = [f"{system_path}/bin/switch-to-configuration", switch_type]

    log.debug("system-switch-command", cmd=" ".join(cmd))

    proc = subprocess.Popen(cmd, stdout=PIPE, stderr=STDOUT, text=True)
    log.info(
        "system-switch-started",
        _replace_msg="Switch command started with PID: {cmd_pid}",
        cmd_pid=proc.pid,
    )

    stdout_lines = get_popen_stdout_lines(proc, log, "system-switch-out")
    stdout = "".join(stdout_lines)
    proc.wait()

    if proc.returncode == 0:
        log.info(
            "system-switch-succeeded",
            _replace_msg="Completed switch to new system configuration.",
            switch_output=stdout,
            system=system_path,
        )
    else:
        log.error(
            "system-switch-failed",
            _replace_msg="Switching to new system failed!",
            stdout=stdout,
            system_path=system_path,
        )
        raise SwitchFailed(stdout=stdout)

    return True


def switch_to_configuration(
    system_path: Path | str,
    specialisation: str | Specialisation,
    lock_dir: Path,
    lazy: bool = True,
    intended_switch_type: str = "switch",
    reboot_delay: int = 10,
    log=_log,
) -> bool:
    """
    Runs switch-to-configuration for the given system path and specialisation.
    The system must already be built.
    The system generation doesn't get registered as system profile.

    The 'intended_switch_type' can be any action that the target's switch-to-configuration supports.
    When it's set to 'boot', the machine will reboot after switch-to-configuration ran.
    """
    switch_path = get_specialisation_path_for_system(
        Path(system_path), specialisation, log
    )

    current_release = os_release()["VERSION_ID"]
    next_release = os_release(Path(switch_path))["VERSION_ID"]

    if current_release != next_release or (intended_switch_type == "boot"):
        if current_release != next_release:
            log.warning(
                "release-change-requires-reboot",
                current_release=current_release,
                next_release=next_release,
            )
        else:
            log.warning(
                "activate-with-reboot",
                _replace_msg="Activating new system with reboot.",
            )
        while reboot_delay:
            log.warning(
                "reboot-scheduled",
                _replace_msg=f"WILL REBOOT IN {reboot_delay} SECONDS. PRESS Ctrl-C TO ABORT.",
            )
            time.sleep(1)
            reboot_delay -= 1
        with locked(log, lock_dir, "switch_to_configuration.lock"):
            if not switch_to_system(switch_path, lazy, "boot", log):
                return False
        log.warning(
            "reboot-scheduled",
            _replace_msg="System switched. Triggering reboot NOW.",
        )
        subprocess.check_call(["reboot"])
        return True
    else:
        with locked(log, lock_dir, "switch_to_configuration.lock"):
            return switch_to_system(
                switch_path, lazy, intended_switch_type, log
            )


def switch(
    specialisation: str | Specialisation,
    lock_dir: Path,
    channel: Optional["Channel"] = None,
    update_channel: bool = True,
    lazy: bool = True,
    show_trace: bool = False,
    intended_switch_type: str = "switch",
    log=_log,
) -> bool:
    """
    Build system with this channel and switch to it.
    Replicates the behaviour of nixos-rebuild switch and adds
    a "lazy mode" which only switches to the built system if it actually
    changed.

    When a channel is given, the system is build and switched with the new channel.
    Unless 'update_channel' is False, the system channel is updated to the given
    channel as well. Local checkouts are not written to the system channel.
    Otherwise, the channel that is currently active on the machine gets used for the build.

    The 'intended_switch_type' can be any action that the target's switch-to-configuration supports.
    When it's set to 'boot', the machine will reboot after switch-to-configuration ran.
    """
    log.debug("system-switch-start", channel=str(channel))

    if channel and update_channel and not channel.is_local:
        channel.update_nixos_system_channel()

    out_link = "/run/fc-agent-built-system"
    system_path = build(
        channel=channel,
        out_link=out_link,
        show_trace=show_trace,
        log=log,
    )
    register_system_profile(system_path, log)
    if os.path.exists(out_link) or os.path.islink(out_link):
        os.unlink(out_link)

    return switch_to_configuration(
        system_path=system_path,
        specialisation=specialisation,
        lock_dir=lock_dir,
        lazy=lazy,
        intended_switch_type=intended_switch_type,
        log=log,
    )


def dry_activate_channel(
    channel: Optional["Channel"] = None,
    system_path: str | Path | None = None,
    show_trace: bool = False,
    log=_log,
) -> UnitChanges:
    if channel and log is _log:
        log = channel.log
    if system_path is None:
        system_path = build(
            channel=channel,
            show_trace=show_trace,
            log=log,
        )
    return dry_activate_system(system_path, log=log)
