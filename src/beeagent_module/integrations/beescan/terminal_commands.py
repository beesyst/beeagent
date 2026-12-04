import re
import shlex
from pathlib import PurePosixPath

_COMMANDS = {
    "pwd": (0, 0),
    "ls": (0, 1),
    "cat": (1, 1),
    "head": (1, 1),
    "tail": (1, 1),
    "grep": (2, 2),
    "sha256sum": (1, 1),
}
_UNSAFE = re.compile(r"[\x00-\x1f\x7f;&|`$<>\\]")
_PATH = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]{0,255}")
_PATTERN = re.compile(r"[A-Za-z0-9_ .,:@/-]{1,128}")


def parse_command(value):
    if (
        type(value) is not str
        or not value
        or len(value) > 1024
        or _UNSAFE.search(value)
    ):
        raise ValueError("invalid_terminal_command")
    try:
        parts = shlex.split(value, posix=True)
    except ValueError:
        raise ValueError("invalid_terminal_command") from None
    if not parts or parts[0] not in _COMMANDS:
        raise ValueError("unsupported_terminal_command")
    command, *arguments = parts
    minimum, maximum = _COMMANDS[command]
    if not minimum <= len(arguments) <= maximum:
        raise ValueError("invalid_terminal_arguments")
    if command == "grep":
        if not _PATTERN.fullmatch(arguments[0]) or arguments[0].startswith("-"):
            raise ValueError("invalid_terminal_arguments")
        paths = arguments[1:]
    else:
        paths = arguments
    for value in paths:
        path = PurePosixPath(value)
        if (
            _PATH.fullmatch(value) is None
            or path.is_absolute()
            or ".." in value.split("/")
            or len(path.parts) > 16
        ):
            raise ValueError("invalid_terminal_path")
    return command, tuple(arguments)
