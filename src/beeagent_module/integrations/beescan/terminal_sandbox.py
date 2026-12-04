import os
import signal
import stat
import subprocess
import tempfile
from pathlib import Path

from beeagent_module.integrations.beescan.review_source import open_directory
from beeagent_module.integrations.beescan.terminal_commands import parse_command

_MAX_FILES = 256
_MAX_BYTES = 4 * 1024 * 1024
_MAX_OUTPUT = 64 * 1024
_TIMEOUT = 5
_CGROUP_GUARD = (
    "import os,sys; from pathlib import Path; "
    "p=Path('/sys/fs/cgroup')/Path(open('/proc/self/cgroup').read().strip().split(':')[-1]).relative_to('/'); "
    "ok=(p/'memory.max').read_text().strip()=='268435456' and "
    "(p/'memory.swap.max').read_text().strip()=='0' and "
    "(p/'pids.max').read_text().strip()=='16' and "
    "(p/'cpu.max').read_text().strip()=='100000 100000'; "
    "sys.exit(125) if not ok else os.execv(sys.argv[1],sys.argv[1:])"
)


def _stage_workspace(source, destination):
    descriptor = os.dup(source) if type(source) is int else open_directory(source)
    count = 0
    size = 0

    def copy_directory(parent_fd, target, depth):
        nonlocal count, size
        if depth > 16:
            raise ValueError("terminal_workspace_limit")
        before_dir = os.fstat(parent_fd)
        for name in sorted(os.listdir(parent_fd)):
            count += 1
            if count > _MAX_FILES:
                raise ValueError("terminal_workspace_limit")
            before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if before.st_uid != os.getuid() or not (
                stat.S_ISREG(before.st_mode) or stat.S_ISDIR(before.st_mode)
            ):
                raise ValueError("unsafe_terminal_workspace")
            child = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd
            )
            try:
                opened = os.fstat(child)
                if not os.path.samestat(before, opened):
                    raise ValueError("unsafe_terminal_workspace")
                path = target / name
                if stat.S_ISDIR(opened.st_mode):
                    path.mkdir(mode=0o700)
                    copy_directory(child, path, depth + 1)
                else:
                    if opened.st_nlink != 1:
                        raise ValueError("unsafe_terminal_workspace")
                    size += opened.st_size
                    if size > _MAX_BYTES:
                        raise ValueError("terminal_workspace_limit")
                    copied = 0
                    with path.open("xb") as output:
                        os.chmod(path, 0o600)
                        while data := os.read(
                            child, min(65536, _MAX_BYTES + 1 - copied)
                        ):
                            copied += len(data)
                            if copied > opened.st_size or copied > _MAX_BYTES:
                                raise ValueError("unsafe_terminal_workspace")
                            output.write(data)
                    after = os.fstat(child)
                    if (
                        copied != opened.st_size
                        or after.st_size != opened.st_size
                        or after.st_mtime_ns != opened.st_mtime_ns
                        or after.st_ctime_ns != opened.st_ctime_ns
                    ):
                        raise ValueError("unsafe_terminal_workspace")
                final = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if not os.path.samestat(before, final):
                    raise ValueError("unsafe_terminal_workspace")
            finally:
                os.close(child)
        after_dir = os.fstat(parent_fd)
        if (
            before_dir.st_mtime_ns != after_dir.st_mtime_ns
            or before_dir.st_ctime_ns != after_dir.st_ctime_ns
        ):
            raise ValueError("unsafe_terminal_workspace")

    try:
        root_stat = os.fstat(descriptor)
        if root_stat.st_uid != os.getuid() or stat.S_IMODE(root_stat.st_mode) & 0o077:
            raise ValueError("invalid_terminal_workspace")
        copy_directory(descriptor, destination, 0)
    finally:
        os.close(descriptor)


def _safe_output(data):
    text = data.decode("utf-8", "replace")
    safe = "".join(
        char
        if char in "\n\t" or 32 <= ord(char) < 127 or ord(char) >= 160
        else "\ufffd"
        for char in text
    )
    return safe.encode("utf-8")[:_MAX_OUTPUT].decode("utf-8", "ignore")


def run_isolated_readonly(workspace, value):
    command, arguments = parse_command(value)
    with tempfile.TemporaryDirectory(prefix="beeagent-terminal-") as staged:
        _stage_workspace(workspace, Path(staged))
        return _run_snapshot(staged, command, arguments)


def _run_snapshot(root, command, arguments):
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        sandbox = [
            "/usr/bin/systemd-run",
            "--user",
            "--scope",
            "--quiet",
            "--collect",
            "--property=MemoryMax=268435456",
            "--property=MemorySwapMax=0",
            "--property=TasksMax=16",
            "--property=CPUQuota=100%",
            "--",
            "/usr/bin/python3",
            "-c",
            _CGROUP_GUARD,
            "/usr/bin/prlimit",
            "--cpu=5",
            "--as=268435456",
            "--fsize=65536",
            "--nofile=64",
            "--",
            "/usr/bin/bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--cap-drop",
            "ALL",
            "--clearenv",
            "--setenv",
            "PATH",
            "/usr/bin:/bin",
            "--setenv",
            "HOME",
            "/tmp",
            "--ro-bind",
            "/usr",
            "/usr",
            "--ro-bind",
            "/lib",
            "/lib",
            "--ro-bind",
            "/lib64",
            "/lib64",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--ro-bind",
            f"/proc/self/fd/{descriptor}",
            "/case",
            "--chdir",
            "/case",
            "--",
            f"/usr/bin/{command}",
            *arguments,
        ]
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            process = subprocess.Popen(
                sandbox,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                env={
                    "PATH": "/usr/bin:/bin",
                    "LANG": "C",
                    "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
                    "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{os.getuid()}/bus",
                },
                start_new_session=True,
                pass_fds=(descriptor,),
            )
            timed_out = False
            try:
                try:
                    code = process.wait(timeout=_TIMEOUT)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=5)
                    code = None
            finally:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=5)
            stdout.seek(0)
            stderr.seek(0)
            return {
                "exit_code": code,
                "timed_out": timed_out,
                "stdout": _safe_output(stdout.read(_MAX_OUTPUT)),
                "stderr": _safe_output(stderr.read(_MAX_OUTPUT)),
            }
    finally:
        os.close(descriptor)
