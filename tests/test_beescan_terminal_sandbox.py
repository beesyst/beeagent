import os

import pytest

from beeagent_module.integrations.beescan.terminal_sandbox import run_isolated_readonly


def test_isolated_commands_read_only_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    (workspace / "example.txt").write_text("example\n")
    pwd = run_isolated_readonly(workspace, "pwd")
    assert pwd["exit_code"] == 0 and pwd["stdout"] == "/case\n"
    listing = run_isolated_readonly(workspace, "ls")
    assert listing["exit_code"] == 0 and "example.txt" in listing["stdout"]
    content = run_isolated_readonly(workspace, "cat example.txt")
    assert content["exit_code"] == 0 and content["stdout"] == "example\n"
    assert not content["timed_out"]


def test_workspace_rejects_symlink_hardlink_and_foreign_paths(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    foreign = tmp_path / "foreign"
    foreign.write_text("private")
    (workspace / "link").symlink_to(foreign)
    with pytest.raises(ValueError, match="unsafe_terminal_workspace"):
        run_isolated_readonly(workspace, "cat link")
    (workspace / "link").unlink()
    os.link(foreign, workspace / "hardlink")
    with pytest.raises(ValueError, match="unsafe_terminal_workspace"):
        run_isolated_readonly(workspace, "cat hardlink")
    with pytest.raises(ValueError, match="invalid_terminal_path"):
        run_isolated_readonly(workspace, "cat ../foreign")


def test_separate_workspaces_do_not_expose_each_other(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir(mode=0o700)
    second.mkdir(mode=0o700)
    (first / "secret.txt").write_text("case-a\n")
    (second / "input.txt").write_text("case-b\n")
    digest = run_isolated_readonly(second, "sha256sum input.txt")
    assert digest["exit_code"] == 0
    assert digest["stdout"].startswith(
        "5275248ada2f7e65ae1d3b46a658f26c65277b391b934a0551a76be8478b75d7"
    )
    missing = run_isolated_readonly(second, "cat secret.txt")
    assert missing["exit_code"] != 0
    assert "case-a" not in missing["stdout"]


def test_output_is_bounded_and_timeout_stops_process(tmp_path, monkeypatch):
    from beeagent_module.integrations.beescan import terminal_sandbox

    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    (workspace / "large.txt").write_text("x" * (128 * 1024))
    output = run_isolated_readonly(workspace, "cat large.txt")
    assert len(output["stdout"].encode()) <= 64 * 1024
    assert output["exit_code"] != 0
    monkeypatch.setattr(terminal_sandbox, "_TIMEOUT", 0.000001)
    timed_out = run_isolated_readonly(workspace, "cat large.txt")
    assert timed_out["timed_out"] is True
    assert timed_out["exit_code"] is None


def test_terminal_output_strips_control_sequences(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    (workspace / "escape.txt").write_bytes(b"ok\x1b]52;c;Zm9v\x07\n")
    result = run_isolated_readonly(workspace, "cat escape.txt")
    assert result["exit_code"] == 0
    assert "\x1b" not in result["stdout"]
    assert "\x07" not in result["stdout"]


def test_workspace_counts_directories_and_files(tmp_path, monkeypatch):
    from beeagent_module.integrations.beescan import terminal_sandbox

    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    (workspace / "one").mkdir()
    (workspace / "two").mkdir()
    monkeypatch.setattr(terminal_sandbox, "_MAX_FILES", 1)
    with pytest.raises(ValueError, match="terminal_workspace_limit"):
        run_isolated_readonly(workspace, "ls")


def test_changed_source_during_staging_is_refused(tmp_path, monkeypatch):
    from beeagent_module.integrations.beescan import terminal_sandbox

    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    source = workspace / "file.txt"
    source.write_text("first")
    original_read = os.read
    changed = False

    def mutate_after_read(fd, size):
        nonlocal changed
        data = original_read(fd, size)
        if data and not changed:
            changed = True
            source.write_text("other")
        return data

    monkeypatch.setattr(terminal_sandbox.os, "read", mutate_after_read)
    with pytest.raises(ValueError, match="unsafe_terminal_workspace"):
        run_isolated_readonly(workspace, "cat file.txt")


def test_timeout_cleans_up_real_child_process(tmp_path, monkeypatch):
    import subprocess

    from beeagent_module.integrations.beescan import terminal_sandbox

    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    duration = f"23.{os.getpid()}"
    monkeypatch.setattr(
        terminal_sandbox, "parse_command", lambda value: ("sleep", (duration,))
    )
    monkeypatch.setattr(terminal_sandbox, "_TIMEOUT", 1)
    result = run_isolated_readonly(workspace, "test")
    assert result["timed_out"] is True
    found = subprocess.run(
        ["/usr/bin/pgrep", "-f", f"^/usr/bin/sleep 23[.]{os.getpid()}$"],
        capture_output=True,
        check=False,
    )
    assert found.returncode == 1
