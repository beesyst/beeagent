import pytest

from beeagent_module.integrations.beescan.terminal_commands import parse_command


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("pwd", ("pwd", ())),
        ("ls .", ("ls", (".",))),
        ("cat notes/report.txt", ("cat", ("notes/report.txt",))),
        ("head output.txt", ("head", ("output.txt",))),
        ("tail output.txt", ("tail", ("output.txt",))),
        ("grep 'hello world' output.txt", ("grep", ("hello world", "output.txt"))),
        ("sha256sum output.txt", ("sha256sum", ("output.txt",))),
    ],
)
def test_approved_terminal_commands(value, expected):
    assert parse_command(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "pwd; id",
        "pwd && id",
        "cat $(id)",
        "cat `id`",
        "cat ../secret",
        "cat /etc/passwd",
        "cat a/../../secret",
        "cat -n",
        "grep -r file",
        "ls | cat",
        "pwd\nls",
        "python file",
        "cat file > output",
        "cat 'x",
        "pwd " + "a" * 1024,
    ],
)
def test_reject_unsafe_terminal_commands(value):
    with pytest.raises(ValueError):
        parse_command(value)


@pytest.mark.parametrize("value", [None, 1, [], {}, b"pwd"])
def test_reject_non_text_terminal_commands(value):
    with pytest.raises(ValueError, match="invalid_terminal_command"):
        parse_command(value)
