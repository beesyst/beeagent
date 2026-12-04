import re

_SESSION = re.compile(r"terminal-[0-9a-f]{32}")
_EXECUTION = re.compile(r"terminal-exec-[0-9a-f]{32}")


def apply_terminal_event(state, kind, data):
    if type(data) is not dict:
        raise ValueError("invalid_terminal_event")
    sessions = state["terminal_sessions"]
    session_id = data.get("session_id")
    if type(session_id) is not str or _SESSION.fullmatch(session_id) is None:
        raise ValueError("invalid_terminal_session")
    if kind == "terminal_session":
        if (
            set(data) != {"session_id", "created_at"}
            or session_id in sessions
            or len(sessions) >= 8
        ):
            raise ValueError("invalid_terminal_session")
        if type(data["created_at"]) is not str or len(data["created_at"]) > 40:
            raise ValueError("invalid_terminal_session")
        sessions[session_id] = {
            "id": session_id,
            "created_at": data["created_at"],
            "closed": False,
            "executions": [],
        }
        return
    session = sessions.get(session_id)
    if session is None or session["closed"]:
        raise ValueError("invalid_terminal_session")
    if kind == "terminal_close":
        if set(data) != {"session_id"}:
            raise ValueError("invalid_terminal_session")
        session["closed"] = True
        return
    execution_id = data.get("execution_id")
    if type(execution_id) is not str or _EXECUTION.fullmatch(execution_id) is None:
        raise ValueError("invalid_terminal_execution")
    executions = session["executions"]
    if kind == "terminal_started":
        if (
            set(data) != {"session_id", "execution_id", "command", "started_at"}
            or len(executions) >= 64
            or any(
                item["id"] == execution_id
                for existing in sessions.values()
                for item in existing["executions"]
            )
            or type(data["command"]) is not str
            or len(data["command"]) > 1024
            or type(data["started_at"]) is not str
            or len(data["started_at"]) > 40
        ):
            raise ValueError("invalid_terminal_execution")
        executions.append(
            {
                "id": execution_id,
                "command": data["command"],
                "started_at": data["started_at"],
                "status": "interrupted",
            }
        )
        return
    required = {
        "session_id",
        "execution_id",
        "ended_at",
        "duration_ms",
        "status",
        "exit_code",
        "stdout",
        "stderr",
        "artifact_ref",
    }
    if kind != "terminal_finished" or set(data) not in (
        required,
        required | {"cleanup"},
    ):
        raise ValueError("invalid_terminal_execution")
    execution = next((item for item in executions if item["id"] == execution_id), None)
    if (
        execution is None
        or execution["status"] != "interrupted"
        or type(data["ended_at"]) is not str
        or len(data["ended_at"]) > 40
        or type(data["duration_ms"]) is not int
        or not 0 <= data["duration_ms"] <= 60000
        or type(data["artifact_ref"]) is not str
        or re.fullmatch(r"conversation-[0-9]{8}\.json", data["artifact_ref"]) is None
        or data["status"] not in {"completed", "failed", "timeout", "error"}
        or data["exit_code"] is not None
        and (type(data["exit_code"]) is not int or not -255 <= data["exit_code"] <= 255)
        or data["status"] == "completed"
        and data["exit_code"] != 0
        or data["status"] == "failed"
        and (data["exit_code"] is None or data["exit_code"] == 0)
        or data["status"] in {"timeout", "error"}
        and data["exit_code"] is not None
        or data.get("cleanup", "unknown") not in {"process_reaped", "unknown"}
        or any(
            type(data[key]) is not str or len(data[key].encode("utf-8")) > 8192
            for key in ("stdout", "stderr")
        )
    ):
        raise ValueError("invalid_terminal_execution")
    execution.update(
        {
            key: data[key]
            for key in (
                "ended_at",
                "duration_ms",
                "status",
                "exit_code",
                "stdout",
                "stderr",
                "artifact_ref",
            )
        }
    )
    execution["cleanup"] = data.get("cleanup", "unknown")


def terminal_action(conversations, state, payload, actor, action):
    import secrets
    import time
    from datetime import UTC, datetime

    from beeagent_module.integrations.beescan.investigation import InvestigationPolicy
    from beeagent_module.integrations.beescan.policy import web_execution_policy
    from beeagent_module.integrations.beescan.terminal_commands import parse_command
    from beeagent_module.integrations.beescan.terminal_sandbox import (
        run_isolated_readonly,
    )
    from beeagent_module.integrations.beescan.terminal_workspace import case_workspace
    from beeagent_module.integrations.beescan.web import require_web_execution_authority

    settings = conversations.host.reload_settings()
    require_web_execution_authority(settings, actor)
    context = state["context"]
    policy = None
    if all(context.get(key) for key in ("target", "scope", "authority")):
        policy = (
            web_execution_policy(settings, context["target"], state["case_id"])
            if "target_policy" in settings["beescan"]
            else InvestigationPolicy.from_config(
                settings["beescan"]["investigation"]["approval"]
            )
        )
        policy.authorize(context["target"], at=datetime.now(UTC))
        if (
            context["scope"] != policy.transport.scope_id
            or context["authority"] != policy.transport.mission_id
        ):
            raise PermissionError("context_authority_changed")
    base = {"case_id", "revision", "nonce"}
    if action == "beescan_terminal_create":
        if set(payload) != base:
            raise ValueError("invalid_terminal_action")
        data = {
            "session_id": "terminal-" + secrets.token_hex(16),
            "created_at": datetime.now(UTC).isoformat(),
        }
        from copy import deepcopy

        apply_terminal_event(deepcopy(state), "terminal_session", data)
        conversations.append(state, "terminal_session", data, payload["nonce"], actor)
        return {"tab_id": data["session_id"]}
    if action == "beescan_terminal_close":
        if set(payload) != base | {"tab_id"}:
            raise ValueError("invalid_terminal_action")
        data = {"session_id": payload["tab_id"]}
        from copy import deepcopy

        apply_terminal_event(deepcopy(state), "terminal_close", data)
        conversations.append(state, "terminal_close", data, payload["nonce"], actor)
        return {"tab_id": data["session_id"]}
    if action != "beescan_terminal_execute" or set(payload) != base | {
        "tab_id",
        "command",
    }:
        raise ValueError("invalid_terminal_action")
    command = payload["command"]
    parse_command(command)
    execution_id = "terminal-exec-" + secrets.token_hex(16)
    started = {
        "session_id": payload["tab_id"],
        "execution_id": execution_id,
        "command": conversations.redact(command, actor),
        "started_at": datetime.now(UTC).isoformat(),
    }
    from copy import deepcopy

    apply_terminal_event(deepcopy(state), "terminal_started", started)
    conversations.append(state, "terminal_started", started, payload["nonce"], actor)
    timer = time.monotonic()
    conversations.terminal_running.add(execution_id)
    cleanup = "unknown"
    try:
        with case_workspace(
            conversations.host, state["case_id"], actor, create=True
        ) as workspace:
            result = run_isolated_readonly(workspace, command)
        cleanup = "process_reaped"
        if conversations.host.reload_settings() != settings:
            raise PermissionError("approval_changed")
        if policy:
            policy.authorize(context["target"], at=datetime.now(UTC))
        status = (
            "timeout"
            if result["timed_out"]
            else "completed"
            if result["exit_code"] == 0
            else "failed"
        )
        stdout = (
            conversations.redact(result["stdout"], actor)
            .encode()[:8192]
            .decode("utf-8", "ignore")
        )
        stderr = (
            conversations.redact(result["stderr"], actor)
            .encode()[:8192]
            .decode("utf-8", "ignore")
        )
        exit_code = result["exit_code"]
    except OSError, ValueError, RuntimeError, PermissionError:
        status, stdout, stderr, exit_code = (
            "error",
            "",
            "Terminal execution unavailable.",
            None,
        )
    finally:
        conversations.terminal_running.discard(execution_id)
    finished = {
        "session_id": payload["tab_id"],
        "execution_id": execution_id,
        "ended_at": datetime.now(UTC).isoformat(),
        "duration_ms": min(60000, round((time.monotonic() - timer) * 1000)),
        "status": status,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "cleanup": cleanup,
        "artifact_ref": f"conversation-{state['revision'] + 1:08d}.json",
    }
    conversations.append(state, "terminal_finished", finished, payload["nonce"], actor)
    return {"tab_id": payload["tab_id"], "execution_id": execution_id}


def terminal_inspector(conversations, case_id, execution_id, actor, ru):
    from urllib.parse import urlencode

    state = conversations.read(case_id, actor)
    for session in state["terminal_sessions"].values():
        for item in session["executions"]:
            if "execution-" + item["id"] != execution_id:
                continue
            sections = {
                "overview": [
                    {
                        "label": "Инструмент" if ru else "Tool",
                        "value": "Managed Terminal",
                    },
                    {"label": "Состояние" if ru else "Status", "value": item["status"]},
                    {
                        "label": "Код выхода" if ru else "Exit code",
                        "value": str(item.get("exit_code"))
                        if item.get("exit_code") is not None
                        else "Unavailable",
                    },
                ],
                "events": [
                    {
                        "label": "Начало" if ru else "Started",
                        "value": item["started_at"],
                        "format": "timestamp",
                    }
                ],
                "technical": [
                    {"label": "Команда" if ru else "Command", "value": item["command"]}
                ],
                "connections": [
                    {
                        "label": "Граф" if ru else "Nodes",
                        "value": "Nodes",
                        "href": "/beescan?"
                        + urlencode(
                            {
                                "tab": "nodes",
                                "run_id": case_id,
                                "lang": "ru" if ru else "en",
                            }
                        ),
                    },
                    {
                        "label": "Network",
                        "value": "Network",
                        "href": "/beescan?"
                        + urlencode(
                            {
                                "tab": "network",
                                "run_id": case_id,
                                "lang": "ru" if ru else "en",
                            }
                        ),
                    },
                ],
            }
            if item.get("duration_ms") is not None:
                sections["overview"].append(
                    {
                        "label": "Длительность, мс" if ru else "Duration, ms",
                        "value": str(item["duration_ms"]),
                    }
                )
            if item.get("artifact_ref"):
                sections["connections"].append(
                    {"label": "Authenticated artifact", "value": item["artifact_ref"]}
                )
            if item.get("ended_at"):
                sections["events"].append(
                    {
                        "label": "Окончание" if ru else "Ended",
                        "value": item["ended_at"],
                        "format": "timestamp",
                    }
                )
            if item.get("stdout"):
                sections.setdefault("logs", []).append(
                    {"label": "stdout", "value": item["stdout"][:1024]}
                )
            if item.get("stderr"):
                sections.setdefault("logs", []).append(
                    {"label": "stderr", "value": item["stderr"][:1024]}
                )
            return {"id": execution_id, "sections": sections}
    raise PermissionError("terminal_execution_not_found")
