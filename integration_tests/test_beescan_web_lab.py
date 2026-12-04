import hashlib
import html
import json
import logging
import os
import re
import socket
import ssl
import subprocess
import threading
import time
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_beescan_egress_lab import approved as approved
from test_beescan_egress_lab import managed_lab as managed_lab

from beeagent_module.integrations.beescan import dast_runner
from beeagent_module.integrations.beescan.case_state import digest, load_case
from beeagent_module.integrations.beescan.investigation import InvestigationPolicy
from beeagent_module.interfaces.ui.app import build_beeui_app
from tests.test_beescan_conversation import arguments
from tests.test_beescan_web import authenticated, execute, web_settings

_REAL_AI_PROXY_ENVIRONMENT = (
    {
        key: os.environ.get(key)
        for key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "NO_PROXY",
            "no_proxy",
        )
    }
    if os.environ.get("BEEAGENT_VERIFY_REAL_AI") == "1"
    else {}
)


def _conversation_ai(real_ai, real_call, settings, name, args, kwargs, ask_calls):
    if name == "conversation_ask":
        ask_calls.append(deepcopy(args[0]))
    if real_ai:
        return real_call(settings, name, *args, **kwargs)
    if name == "conversation_ask":
        return {"answer": "Synthetic conversation fixture answer."}
    if name == "conversation_intent":
        return {
            "intent": "Ask"
            if args[0]["message"].startswith("What is CSRF?")
            else "Investigate"
        }
    raise RuntimeError("synthetic_ai_operation_unsupported")


@pytest.fixture(autouse=True)
def synthetic_ai_guard(monkeypatch, request):
    if (
        os.environ.get("BEEAGENT_VERIFY_REAL_AI") == "1"
        and request.node.name
        != "test_synthetic_ai_unknown_operation_refuses_without_http"
    ):
        return
    from beeagent_module.integrations.beescan import investigation

    def synthetic_ai(settings, name, *args, **kwargs):
        return _conversation_ai(False, None, settings, name, args, kwargs, [])

    monkeypatch.setattr(investigation, "_ai", synthetic_ai)


def test_synthetic_ai_unknown_operation_refuses_without_http(monkeypatch):
    from urllib import request

    from beeagent_module.integrations.beescan import investigation

    calls = []
    monkeypatch.setattr(
        request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("unexpected external HTTP"),
    )
    monkeypatch.setattr(
        investigation, "call_structured_ai", lambda *args, **kwargs: calls.append(args)
    )
    with pytest.raises(RuntimeError, match="^synthetic_ai_operation_unsupported$"):
        investigation._ai({}, "unknown", {}, {}, None)
    assert calls == []


def test_conversation_ai_dispatch_requires_explicit_opt_in():
    calls = []

    def provider(*args, **kwargs):
        calls.append((args, kwargs))
        return {"result": "synthetic-provider"}

    facts = {"message": "What is CSRF?"}
    assert _conversation_ai(
        False, provider, {}, "conversation_intent", (facts,), {}, []
    ) == {"intent": "Ask"}
    assert _conversation_ai(
        False, provider, {}, "conversation_ask", (facts,), {}, []
    ) == {"answer": "Synthetic conversation fixture answer."}
    assert not calls
    assert _conversation_ai(True, provider, {}, "unknown", (facts,), {}, []) == {
        "result": "synthetic-provider"
    }
    assert len(calls) == 1


@pytest.mark.parametrize(
    "managed_lab,scenario",
    [
        *(
            (False, name)
            for name in (
                "automatic",
                "automatic_new",
                "automatic_denied",
                "automatic_navigation",
                "automatic_navigation_denied",
                "automatic_engagement",
                "automatic_wrong",
                "session_bound",
                "success",
                "login_redirect",
                "query_redirect",
                "wrong_redirect",
                "wrong_password",
                "expired",
                "authority",
                "cross_origin",
                "foreign_case",
                "replay",
                "no_continuation",
                "budget_three",
                "disabled",
            )
        ),
        *(
            (True, name)
            for name in (
                "automatic_https",
                "https_approved",
                "https_absolute_redirect",
                "https_wrong_identity",
                "https_unverified",
                "https_unapproved_redirect",
                "https_external_redirect",
                "https_no_approval",
            )
        ),
    ],
    indirect=["managed_lab"],
)
def test_authentication_bootstrap_real_http_e2e(
    managed_lab, monkeypatch, scenario, caplog
):
    from http.server import BaseHTTPRequestHandler
    from urllib.parse import parse_qs

    if scenario == "query_redirect":
        from beeagent_module.integrations.beescan import detection_runner

        original_bounded_process = detection_runner.bounded_process

        def bounded_process_without_query(argv, **kwargs):
            assert all("synthetic-secret" not in str(argument) for argument in argv)
            return original_bounded_process(argv, **kwargs)

        monkeypatch.setattr(
            detection_runner, "bounded_process", bounded_process_without_query
        )

    _, root, requests, sessions, probe = managed_lab
    settings = web_settings(monkeypatch)
    probe = replace(probe, time_budget_seconds=60)
    approval = asdict(
        InvestigationPolicy(probe, True, True, True, "GET", "numeric_invalid_v1", 3)
    )
    for key in ("valid_from", "expires_at"):
        approval["transport"][key] = approval["transport"][key].isoformat()
    config = settings["beescan"]["investigation"]
    config.update(
        approval=approval,
        local_lab_enabled=True,
        trusted_local_enabled=True,
        timeout_seconds=60,
        login_bootstrap={"enabled": True},
    )
    config["adaptive"].update(enabled=True, max_steps=16, max_requests=16, max_depth=4)
    original_parse = BaseHTTPRequestHandler.parse_request
    authenticated_gets = []

    def serve(handler):
        if not original_parse(handler):
            return False
        requests.append((handler.command, handler.path))
        if handler.command == "POST" and handler.path == "/session":
            length = int(handler.headers.get("Content-Length", "0"))
            fields = parse_qs(handler.rfile.read(length).decode())
            valid = fields == {
                "username": ["lab-user"],
                "password": ["lab-password"],
                "csrf": ["session-csrf" if scenario == "session_bound" else "lab-csrf"],
            }
            if scenario == "session_bound":
                valid = valid and handler.headers.get("Cookie") == "pre=lab-pre"
            handler.send_response(302 if valid else 403)
            if valid:
                handler.send_header("Set-Cookie", "sid=lab-session; Path=/; HttpOnly")
                destination = (
                    "/unapproved"
                    if scenario == "https_unapproved_redirect"
                    else "https://foreign.example/account"
                    if scenario == "https_external_redirect"
                    else probe.origin + "/account"
                    if scenario == "https_absolute_redirect"
                    else "/account?id=synthetic-secret"
                    if scenario == "query_redirect"
                    else "/account"
                )
                handler.send_header("Location", destination)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return False
        if handler.command == "GET":
            if handler.headers.get("Cookie") == "sid=lab-session":
                authenticated_gets.append(handler.path)
            if handler.path == "/":
                body = (
                    b'<a href="/product?id=fixture">Product</a><a href="/my-account">Account</a>'
                    if scenario.startswith("automatic_navigation")
                    else b'<a href="/login">Login</a>'
                )
            elif handler.path == "/my-account" and scenario.startswith(
                "automatic_navigation"
            ):
                handler.send_response(302)
                handler.send_header("Location", "/login")
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return False
            elif handler.path == "/login":
                action_url = (
                    b"https://foreign.example/session"
                    if scenario == "cross_origin"
                    else b"/session"
                )
                body = (
                    b'<form method="post" action="'
                    + action_url
                    + b'"><input name="username" type="text">'
                    b'<input name="password" type="password"><input name="csrf" type="hidden" '
                    b'value="lab-csrf"><input type="submit" value="Sign in"></form>'
                )
                if scenario == "session_bound":
                    body = body.replace(
                        b"lab-csrf",
                        b"stale-csrf"
                        if requests.count(("GET", "/login")) == 1
                        else b"session-csrf",
                    )
                    if requests.count(("GET", "/login")) > 1:
                        handler.send_response(200)
                        handler.send_header(
                            "Set-Cookie", "pre=lab-pre; Path=/; HttpOnly"
                        )
                        handler.send_header("Content-Type", "text/html")
                        handler.send_header("Content-Length", str(len(body)))
                        handler.end_headers()
                        handler.wfile.write(body)
                        return False
            elif (
                handler.path == "/account"
                or scenario == "query_redirect"
                and handler.path == "/account?id=synthetic-secret"
            ):
                if handler.headers.get("Cookie") != "sid=lab-session":
                    if scenario in {"login_redirect", "wrong_redirect"}:
                        handler.send_response(302)
                        handler.send_header(
                            "Location",
                            "/login" if scenario == "login_redirect" else "/other",
                        )
                        handler.send_header("Content-Length", "0")
                        handler.end_headers()
                        return False
                    body = b"Unauthorized"
                elif scenario == "https_unverified":
                    body = b"Authenticated"
                else:
                    identity = {
                        "id": "other-user"
                        if scenario == "https_wrong_identity"
                        else "lab-user",
                        "role": "operator",
                    }
                    if scenario != "no_continuation" and not scenario.startswith(
                        "https_"
                    ):
                        identity["href"] = "/continued"
                    body = json.dumps(identity).encode()
            elif handler.path == "/continued":
                body = (
                    b"Authenticated discovery"
                    if handler.headers.get("Cookie") == "sid=lab-session"
                    else b"Unauthorized"
                )
            else:
                body = b'<a href="/login">Login</a>'
            status = 401 if body == b"Unauthorized" else 200
            handler.send_response(status)
            handler.send_header(
                "Content-Type",
                "application/json"
                if handler.path.startswith("/account")
                and status == 200
                and scenario != "https_unverified"
                else "text/html",
            )
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
            return False
        handler.send_error(405)
        return False

    monkeypatch.setattr(BaseHTTPRequestHandler, "parse_request", serve)
    storage = root / "bootstrap-web-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("bootstrap-lab"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    client, headers = authenticated(app)
    actor = {"user_id": "alice", "role": "operator"}
    case_id = (
        None
        if scenario == "automatic_new"
        else service.conversations.execute(
            "beescan_context",
            {"nonce": service.nonce(actor), "key": "target", "value": probe.origin},
            actor,
        )["case_id"]
    )
    if scenario.startswith("automatic"):
        from beeagent_module.integrations.beescan import investigation

        ai_facts = []
        synthetic = investigation._ai

        def capture_ai(settings, name, *args, **kwargs):
            ai_facts.append(deepcopy(args[0]))
            return synthetic(settings, name, *args, **kwargs)

        monkeypatch.setattr(investigation, "_ai", capture_ai)
        now = datetime.now(UTC)
        config["login_bootstrap"]["target_post_approvals"] = (
            []
            if scenario
            in {
                "automatic_denied",
                "automatic_navigation_denied",
                "automatic_engagement",
            }
            else [
                {
                    "origin": probe.origin,
                    "scope": probe.scope_id,
                    "authority": probe.mission_id,
                    "operator_ids": ["alice"],
                    "method": "POST",
                    "action": "/session",
                    "identity_paths": ["/account"],
                    "valid_from": (now - timedelta(minutes=1)).isoformat(),
                    "expires_at": (now + timedelta(minutes=10)).isoformat(),
                    "request_budget": 4,
                }
            ]
        )
        if scenario == "automatic_engagement":
            config["login_bootstrap"]["engagement_grants"] = [
                {
                    "grant_id": "controlled-program",
                    "hosts": ["192.0.2.1"],
                    "operator_ids": ["alice"],
                    "login_actions": ["/session"],
                    "identity_path_prefixes": ["/account"],
                    "valid_from": (now - timedelta(minutes=1)).isoformat(),
                    "expires_at": (now + timedelta(minutes=10)).isoformat(),
                    "authorization_reference": "controlled-login",
                    "verification_authorization_reference": "controlled-verify",
                    "post_request_budget": 4,
                    "verification_request_budget": 3,
                    "seconds": 60,
                    "local_lab": True,
                }
            ]
        supplied_password = (
            "bad-password" if scenario == "automatic_wrong" else "lab-password"
        )
        if scenario in {"automatic_denied", "automatic_navigation_denied"}:
            response = execute(
                client,
                headers,
                {
                    **arguments(service, actor, case_id),
                    "principal": "lab-user",
                    "profile": "",
                    "kind": "credentials",
                    "secret": "",
                    "username": "lab-user",
                    "password": supplied_password,
                },
                "beescan_access",
            )
            assert response.json()["ok"], response.text
            assert supplied_password not in response.text
            assert not requests
            state = service.conversations.read(case_id, actor)
            assert not state["runs"]
            assert not state["context"].get("cookie")
            page = client.get("/beescan", params={"run_id": case_id})
            assert page.status_code == 200
            assert supplied_password not in page.text
            if scenario == "automatic_navigation_denied":
                response = execute(
                    client,
                    headers,
                    {
                        **arguments(service, actor, case_id),
                        "message": "Assess the lab.",
                        "mode": "standard",
                    },
                    "beescan_send",
                )
                assert response.json()["ok"], response.text
                for _ in range(4):
                    service.executor.submit(lambda: None).result(timeout=120)
                state = service.conversations.read(case_id, actor)
                assert len(state["runs"]) == 1
                assert not state["context"].get("cookie")
                assert requests[0] == ("GET", "/")
                assert all(method == "GET" for method, _ in requests)
                assert (
                    requests.index(("GET", "/"))
                    < requests.index(("GET", "/my-account"))
                    < requests.index(("GET", "/login"))
                )
                assert ("POST", "/session") not in requests
                assert not authenticated_gets
                assert any(
                    "login_post_approval_required" in item["text"]
                    for item in state["messages"]
                )
            service.executor.shutdown(wait=True)
            if scenario == "automatic_denied":
                assert not requests
            assert supplied_password not in json.dumps(ai_facts)
            assert supplied_password not in caplog.text
            assert all(
                supplied_password.encode() not in path.read_bytes()
                for path in storage.rglob("*")
                if path.is_file()
            )
            return
        if scenario == "automatic_new":
            assert case_id is None
            assert not list(storage.rglob("case.json"))
            case_id = service.conversations.execute(
                "beescan_context",
                {"nonce": service.nonce(actor), "key": "target", "value": probe.origin},
                actor,
            )["case_id"]
            assert case_id
        access = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_id),
                "principal": "lab-user",
                "profile": "",
                "kind": "credentials",
                "secret": "",
                "username": "lab-user",
                "password": supplied_password,
            },
            "beescan_access",
        )
        assert access.json()["ok"], access.text
        assert supplied_password not in access.text
        response = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_id),
                "message": "Assess the lab.",
                "mode": "standard",
            },
            "beescan_send",
        )
        assert response.json()["ok"], response.text
        assert "lab-password" not in response.text
        service.executor.submit(lambda: None).result(timeout=120)
        service.executor.submit(lambda: None).result(timeout=120)
        service.executor.submit(lambda: None).result(timeout=120)
        service.executor.submit(lambda: None).result(timeout=120)
        state = service.conversations.read(case_id, actor)
        from beeagent_module.interfaces.ui.conversation import workspace

        assert supplied_password not in json.dumps(ai_facts)
        assert supplied_password not in json.dumps(
            workspace(service, {"run_id": case_id}, actor)
        )
        if scenario not in {
            "automatic",
            "automatic_new",
            "automatic_navigation",
            "automatic_engagement",
            "automatic_https",
        }:
            assert len(state["runs"]) == 1
            assert not state["context"].get("cookie")
            assert requests.count(("POST", "/session")) == (
                0
                if scenario in {"automatic_denied", "automatic_navigation_denied"}
                else 1
            )
            if scenario == "automatic_navigation_denied":
                assert requests[:3] == [
                    ("GET", "/"),
                    ("GET", "/my-account"),
                    ("GET", "/login"),
                ]
            assert all(
                supplied_password.encode() not in path.read_bytes()
                for path in storage.rglob("*")
                if path.is_file()
            )
            assert supplied_password not in caplog.text
            if scenario == "automatic_wrong":
                messages = [
                    item["text"]
                    for item in service.conversations.read(case_id, actor)["messages"]
                    if item.get("sender") == "host"
                ]
                assert any("login_post_not_confirmed" in item for item in messages)
                assert all(
                    "login_execution_unavailable" not in item for item in messages
                )
            service.executor.shutdown(wait=True)
            return
        assert len(state["runs"]) == 2
        assert state["context"].get("principal") == "lab-user"
        assert state["context"].get("cookie")
        if scenario == "automatic_engagement":
            assert state["context"]["profile"].startswith(
                "engagement_controlled-program_"
            )
        assert requests.count(("POST", "/session")) == 1
        if scenario == "automatic_navigation":
            post_index = requests.index(("POST", "/session"))
            before_post = requests[:post_index]

            assert before_post[0] == ("GET", "/")
            assert all(method == "GET" for method, _ in before_post)
            assert (
                before_post.index(("GET", "/"))
                < before_post.index(("GET", "/my-account"))
                < before_post.index(("GET", "/login"))
            )
        assert ("GET", "/continued") not in requests
        assert "/" in authenticated_gets and "/login" in authenticated_gets
        assert service.inspect(state["runs"][-1]["run_id"], actor)["evidence_refs"]
        login_evidence = [
            json.loads(path.read_text()) for path in storage.rglob("login-post-*.json")
        ]
        assert len(login_evidence) == 1
        assert login_evidence[0]["case_id"] == case_id
        assert (
            login_evidence[0]["method"] == "POST"
            and login_evidence[0]["request_count"] == 1
        )
        assert login_evidence[0]["request_count_exact"] is True
        assert all(
            b"lab-password" not in path.read_bytes()
            for path in storage.rglob("*")
            if path.is_file()
        )
        assert "lab-password" not in caplog.text
        restarted = build_beeui_app(
            settings, logging.getLogger("automatic-restart"), storage
        )
        restarted.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(
            settings
        )
        restarted.state.beeagent_adapter.beescan.conversations.view(case_id, actor)
        assert requests.count(("POST", "/session")) == 1
        restarted.state.beeagent_adapter.beescan.executor.shutdown(wait=True)
        print(
            json.dumps(
                {
                    "case_id": case_id,
                    "runs": [run["run_id"] for run in state["runs"]],
                    "evidence": service.inspect(state["runs"][-1]["run_id"], actor)[
                        "evidence_refs"
                    ],
                    "request_count": len(requests),
                }
            )
        )
        service.executor.shutdown(wait=True)
        return
    started = execute(
        client,
        headers,
        {
            **arguments(service, actor, case_id),
            "task": "Discover the approved target",
            "mode": "standard",
            "confirmation": "INVESTIGATE",
        },
        "beescan_investigate",
    )
    assert started.json()["ok"], started.text
    service.executor.submit(lambda: None).result(timeout=90)
    assert ("GET", "/login") in requests
    from beeagent_module.interfaces.ui.conversation import workspace

    if scenario == "cross_origin":
        assert case_id not in service.conversations.login_forms
        menu = workspace(service, {"run_id": case_id}, actor)["layout"][0]["composer"][
            "menu"
        ]["items"]
        assert all(item["id"] != "login" for item in menu)
        refused = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_id),
                "username": "lab-user",
                "password": "lab-password",
                "principal": "lab-user",
                "identity_path": "/account",
                "confirmation": "LOGIN",
            },
            "beescan_login",
        )
        assert not refused.json()["ok"]
        assert not any(method == "POST" for method, _ in requests)
        service.executor.shutdown(wait=True)
        return
    assert case_id in service.conversations.login_forms
    source_binding = service.conversations.login_forms[case_id]
    expected_source = source_binding["source"], source_binding["source_sha256"]
    if scenario == "budget_three":
        config["adaptive"]["max_requests"] = 3
    now = datetime.now(UTC)
    config["login_bootstrap"]["post_approvals"] = (
        [
            {
                "case_id": case_id,
                "origin": probe.origin,
                "scope": probe.scope_id,
                "authority": probe.mission_id,
                "operator_ids": ["alice"],
                "method": "POST",
                "action": "/session",
                "identity_paths": ["/account"],
                "valid_from": (now - timedelta(minutes=1)).isoformat(),
                "expires_at": (now + timedelta(minutes=10)).isoformat(),
                "request_budget": 3
                if scenario.startswith("https_") or scenario == "budget_three"
                else 4,
            }
        ]
        if scenario != "https_no_approval"
        else []
    )
    if scenario.startswith("https_"):
        from types import SimpleNamespace

        from beeagent_module.integrations.beescan import login_bootstrap

        monkeypatch.setattr(
            login_bootstrap, "ip_address", lambda _: SimpleNamespace(is_global=True)
        )
    from beeui_module.blocks.chat_workspace import render_chat_workspace

    block = render_chat_workspace(
        workspace(service, {"run_id": case_id}, actor)["layout"][0], "col-12"
    )
    menu = block["composer"]["menu"]["items"]
    if scenario == "https_no_approval":
        assert all(item["id"] != "login" for item in menu)
        denied = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_id),
                "username": "lab-user",
                "password": "lab-password",
                "principal": "lab-user",
                "identity_path": "",
                "confirmation": "LOGIN",
            },
            "beescan_login",
        )
        assert not denied.json()["ok"] and not any(
            method == "POST" for method, _ in requests
        )
        service.executor.shutdown(wait=True)
        return
    action = next(item["action"] for item in menu if item["id"] == "login")
    assert action["action_id"] == "beescan_login"
    assert {item["name"]: item["type"] for item in action["fields"]} == {
        "username": "text",
        "password": "secret",
        "principal": "text",
        "identity_path": "text",
        "confirmation": "text",
    }
    payload = {
        **action["args"],
        "username": "lab-user",
        "password": "wrong-password"
        if scenario == "wrong_password"
        else "lab-password",
        "principal": "lab-user",
        "identity_path": "" if scenario.startswith("https_") else "/account",
        "confirmation": "LOGIN",
    }
    if scenario in {"expired", "authority", "disabled"}:
        form = service.conversations.login_forms[case_id]
        if scenario == "expired":
            form["expires"] = 0
        elif scenario == "authority":
            form["authority"] = "changed-authority"
        else:
            config["login_bootstrap"]["enabled"] = False
        menu = workspace(service, {"run_id": case_id}, actor)["layout"][0]["composer"][
            "menu"
        ]["items"]
        assert all(item["id"] != "login" for item in menu)
    if scenario == "foreign_case":
        with pytest.raises(PermissionError):
            service.conversations.execute(
                action["action_id"], payload, {"user_id": "bob", "role": "operator"}
            )
        assert not any(method == "POST" for method, _ in requests)
        service.executor.shutdown(wait=True)
        return
    login = execute(client, headers, payload, action["action_id"])
    if scenario in {
        "expired",
        "authority",
        "disabled",
        "wrong_password",
        "wrong_redirect",
        "https_wrong_identity",
        "https_unverified",
        "https_unapproved_redirect",
        "https_external_redirect",
        "https_no_approval",
    }:
        assert not login.json()["ok"]
        posts = [(method, path) for method, path in requests if method == "POST"]
        assert len(posts) == (
            1
            if scenario
            in {
                "wrong_password",
                "wrong_redirect",
                "https_wrong_identity",
                "https_unverified",
                "https_unapproved_redirect",
                "https_external_redirect",
            }
            else 0
        )
        evidence = list(
            (storage / "runs" / case_id / "module-beescan").glob("login-post-*.json")
        )
        if scenario == "wrong_password":
            assert len(evidence) == 1
            result = json.loads(evidence[0].read_text())
            assert (
                result["outcome"],
                result["status_code"],
                result["request_count"],
                result["request_count_exact"],
            ) == ("refused", 403, 1, True)
        if scenario == "wrong_redirect":
            session_evidence = list(
                (storage / "runs" / case_id / "module-beescan").glob(
                    "login-session-*.json"
                )
            )
            assert len(session_evidence) == 1, login.text
            record = json.loads(session_evidence[0].read_text())
            result = deepcopy(record["diagnostic"])
            assert result == {
                "case_id": case_id,
                "source_run_id": expected_source[0],
                "source_sha256": expected_source[1],
                "anonymous_status_code": 302,
                "anonymous_redirect_matches_login": False,
                "authenticated_status_code": 200,
                "authenticated_body_present": True,
                "request_count_verified": True,
                "reason": "anonymous_access_unconfirmed",
            }
            assert re.fullmatch(r"[0-9a-f]{64}", record["signature"])
            from beeagent_module.integrations.beescan.login_bootstrap import (
                _read_login_session_diagnostic,
            )

            assert (
                _read_login_session_diagnostic(
                    session_evidence[0], settings, case_id, *expected_source
                )
                == result
            )
            original = session_evidence[0].read_bytes()
            record["diagnostic"]["reason"] = "authenticated_body_missing"
            session_evidence[0].write_text(json.dumps(record))
            with pytest.raises(PermissionError, match="login_diagnostic_invalid"):
                _read_login_session_diagnostic(
                    session_evidence[0], settings, case_id, *expected_source
                )
            session_evidence[0].write_bytes(original)
            restarted = build_beeui_app(
                settings, logging.getLogger("bootstrap-restart"), storage
            )
            assert (
                _read_login_session_diagnostic(
                    session_evidence[0], settings, case_id, *expected_source
                )
                == result
            )
            restarted.state.beeagent_adapter.beescan.executor.shutdown(wait=True)
        elif scenario in {"expired", "authority", "disabled", "https_no_approval"}:
            assert not evidence
        assert all(
            b"wrong-password" not in path.read_bytes()
            and b"lab-csrf" not in path.read_bytes()
            and b"lab-session" not in path.read_bytes()
            for path in storage.rglob("*")
            if path.is_file()
        )
        assert all(
            value not in caplog.text
            for value in ("wrong-password", "lab-csrf", "lab-session")
        )
        service.executor.shutdown(wait=True)
        return
    assert login.json()["ok"], login.text
    if scenario == "session_bound":
        assert requests.count(("GET", "/login")) >= 2
    if scenario == "replay":
        replay = execute(client, headers, payload, action["action_id"])
        assert not replay.json()["ok"]
        assert sum(method == "POST" for method, _ in requests) == 1
    service.executor.submit(lambda: None).result(timeout=90)
    assert ("POST", "/session") in requests
    account_path = (
        "/account?id=synthetic-secret" if scenario == "query_redirect" else "/account"
    )
    assert ("GET", account_path) in requests
    post_index = requests.index(("POST", "/session"))
    assert requests[post_index : post_index + 3] == [
        ("POST", "/session"),
        ("GET", account_path),
        ("GET", account_path),
    ]
    session_refresh = (
        config["login_bootstrap"]["post_approvals"][0]["request_budget"] == 4
    )
    if (
        scenario in {"budget_three", "no_continuation", "session_bound"}
        or session_refresh
    ):
        assert requests[post_index + 3 : post_index + 4] != [("GET", "/continued")]
    if (
        session_refresh
        or scenario in {"no_continuation", "session_bound"}
        or scenario.startswith("https_")
    ):
        assert ("GET", "/continued") not in requests
    elif scenario != "budget_three":
        assert ("GET", "/continued") in requests
    state = service.conversations.read(case_id, actor)
    assert len(state["runs"]) >= 2
    from beeagent_module.integrations.beescan.executions import records_for_run

    records = [
        item
        for run in state["runs"]
        for item in records_for_run(service, case_id, run, actor)
    ]
    evidence_refs = sorted(
        {ref for item in records for ref in item.get("evidence_refs", [])}
    )
    assert evidence_refs
    assert all(item.get("run_id") for item in records)
    post_files = list(
        (storage / "runs" / case_id / "module-beescan").glob("login-post-*.json")
    )
    assert len(post_files) == 1
    post_evidence = json.loads(post_files[0].read_text())
    assert post_evidence == {
        "case_id": case_id,
        "source_run_id": expected_source[0],
        "source_sha256": expected_source[1],
        "method": "POST",
        "outcome": "accepted",
        "status_code": 302,
        "request_count": 1,
        "request_count_exact": True,
    }
    assert not list(
        (storage / "runs" / case_id / "module-beescan").glob("login-session-*.json")
    )
    print(
        json.dumps(
            {
                "case_id": case_id,
                "run_ids": [run["run_id"] for run in state["runs"]],
                "execution_ids": [item["id"] for item in records],
                "request_count": len(requests),
                "evidence_refs": evidence_refs,
            }
        )
    )
    assert all(
        b"lab-password" not in path.read_bytes()
        and b"lab-csrf" not in path.read_bytes()
        and b"lab-session" not in path.read_bytes()
        and b"session-csrf" not in path.read_bytes()
        and b"stale-csrf" not in path.read_bytes()
        and b"pre=lab-pre" not in path.read_bytes()
        for path in storage.rglob("*")
        if path.is_file()
    )
    assert all(
        value not in caplog.text
        for value in (
            "lab-password",
            "lab-csrf",
            "lab-session",
            "session-csrf",
            "stale-csrf",
            "pre=lab-pre",
        )
    )
    if scenario == "query_redirect":
        assert all(
            b"synthetic-secret" not in path.read_bytes()
            for path in storage.rglob("*")
            if path.is_file()
        )
        assert "synthetic-secret" not in caplog.text
    assert all(
        session.closed and session.evidence["cleanup_verified"] for session in sessions
    )
    service.executor.shutdown(wait=True)


@pytest.fixture
def access_application(monkeypatch):
    class SingleSessionApplication:
        def __init__(self):
            self.token = "controlled-single-session-token"
            self.requests = []
            self.authentication_seen = []
            self.evidence_format = "links"
            self.fixed = False
            self.owner_selector = "owner_id"

        def respond(self, method, path, headers, stream):
            from urllib.parse import parse_qs

            if method == "POST" and path == "/session":
                length = int(headers.get("Content-Length", "0"))
                fields = parse_qs(stream.read(length).decode("ascii"))
                if fields == {
                    "username": ["lab-user"],
                    "password": ["lab-password"],
                    "csrf": ["lab-csrf"],
                }:
                    return (
                        302,
                        "",
                        "text/html",
                        {
                            "Location": "/account",
                            "Set-Cookie": "sid=controlled; Path=/; HttpOnly",
                        },
                    )
                return 403, "Forbidden", "text/html", {}
            cookie = headers.get("Cookie")
            credential = headers.get("Authorization", "").removeprefix("Bearer ")
            self.authentication_seen.append(
                (method, path, bool(cookie), bool(credential))
            )
            authenticated_cookie = isinstance(cookie, str) and cookie.startswith(
                "sid=controlled"
            )
            if (
                not authenticated_cookie
                and credential != self.token
                and method == "GET"
            ):
                if path == "/":
                    return 200, '<a href="/login">Login</a>', "text/html", {}
                if path == "/login":
                    return (
                        200,
                        '<form method="post" action="/session"><input name="username"><input name="password" type="password"><input name="csrf" type="hidden" value="lab-csrf"><input type="submit"></form>',
                        "text/html",
                        {},
                    )
                if path == "/account":
                    return 302, "", "text/html", {"Location": "/login"}
            if authenticated_cookie:
                if path in {"/", "/login", "/account", "/identity"}:
                    return (
                        200,
                        '<input name="account_id" value="lab-user"><input name="visibility" value="private"><input name="display_name" value="Private-profile"><a href="/account?id=lab-user">Account</a>',
                        "text/html",
                        {},
                    )
                if path == "/account?id=lab-user":
                    return (
                        200,
                        '<input name="account_id" value="lab-user"><input name="visibility" value="private"><input name="display_name" value="Private-profile"><a href="/account?id=lab-user">Account</a>',
                        "text/html",
                        {},
                    )
                if path == "/account?id=456":
                    if self.fixed:
                        return 403, "Forbidden", "text/html", {}
                    return (
                        200,
                        '<input name="account_id" value="456"><input name="visibility" value="private"><input name="display_name" value="Foreign-profile"><a href="/account?id=456">Account</a>',
                        "text/html",
                        {},
                    )
                return (
                    200,
                    '<input name="account_id" value="lab-user"><input name="visibility" value="private"><input name="display_name" value="Private-profile"><a href="/account?id=lab-user">Account</a>',
                    "text/html",
                    {},
                )
            status, result = self.get(path, credential)
            return (
                status,
                result,
                "text/html" if type(result) is str else "application/json",
                {},
            )

        def get(self, path, credential):
            self.requests.append((path, credential))
            if credential != self.token:
                return 401, "Unauthorized"
            if path == "/":
                if self.evidence_format == "links":
                    return (
                        200,
                        '<html><body><a href="/account?id=123">Account</a></body></html>',
                    )
                if self.evidence_format == "ordinary_html":
                    return (
                        200,
                        '<html><body><a href="/identity">Identity</a>'
                        '<a href="/account?id=lab-user">Account</a>'
                        '<a href="/evidence">Evidence</a></body></html>',
                    )
                return (
                    200,
                    '<html><body><a href="/identity">Identity</a>'
                    '<a href="/account?id=123">Account</a>'
                    '<a href="/evidence">Evidence</a></body></html>',
                )
            if path == "/identity":
                if self.evidence_format == "html":
                    return 200, (
                        '<main data-beescan-principal-id="controlled-principal" '
                        'data-beescan-role="operator"></main>'
                    )
                if self.evidence_format == "ordinary_html":
                    return 200, ("<dl><dt>Account ID</dt><dd>lab-user</dd></dl>")
                return 200, {"id": "controlled-principal", "role": "operator"}
            if (
                path == "/account?id=lab-user"
                and self.evidence_format == "ordinary_html"
            ):
                return 200, self.ordinary_html_account("lab-user", "Private-profile")
            if path == "/account?id=123":
                result: dict[str, str | dict[str, str]] = {
                    "id": "123",
                    "owner_id": "controlled-principal",
                    "visibility": "private",
                    "href": "/account?id=123",
                    "type": "account",
                    "display_name": "Controlled account",
                }
                if self.owner_selector == "owner.id":
                    owner_id = result.pop("owner_id")
                    assert isinstance(owner_id, str)
                    result["owner"] = {"id": owner_id}
                elif self.owner_selector != "owner_id":
                    result[self.owner_selector] = result.pop("owner_id")
                if self.evidence_format == "html":
                    return 200, self.html_account(result)
                return 200, result
            if path == "/account?id=456":
                if self.fixed:
                    return 403, {"error": "forbidden"}
                if self.evidence_format == "ordinary_html":
                    return 200, self.ordinary_html_account("456", "Foreign-profile")
                result = {
                    "id": "456",
                    "owner_id": "foreign-principal",
                    "visibility": "private",
                    "href": "/account?id=456",
                    "type": "account",
                    "display_name": "Foreign account",
                }
                if self.owner_selector == "owner.id":
                    owner_id = result.pop("owner_id")
                    assert isinstance(owner_id, str)
                    result["owner"] = {"id": owner_id}
                elif self.owner_selector != "owner_id":
                    result[self.owner_selector] = result.pop("owner_id")
                if self.evidence_format == "html":
                    return 200, self.html_account(result)
                return 200, result
            if path == "/evidence":
                if self.evidence_format == "ordinary_html":
                    return 200, self.ordinary_html_account("456", "Foreign-profile")
                result = {
                    "id": "456",
                    "owner_id": "foreign-principal",
                    "visibility": "private",
                    "href": "/account?id=456",
                    "type": "account",
                    "display_name": "Foreign account",
                }
                if self.owner_selector == "owner.id":
                    owner_id = result.pop("owner_id")
                    assert isinstance(owner_id, str)
                    result["owner"] = {"id": owner_id}
                elif self.owner_selector != "owner_id":
                    result[self.owner_selector] = result.pop("owner_id")
                if self.evidence_format == "html":
                    return 200, self.html_account(result)
                return 200, result
            return 404, {"error": "not found"}

        @staticmethod
        def html_account(result):
            return (
                '<article data-beescan-object-id="{id}" '
                'data-beescan-owner-id="{owner_id}" '
                'data-beescan-visibility="{visibility}" '
                'data-beescan-type="{type}" '
                'data-beescan-href="{href}" '
                'data-beescan-private-fields="display_name">'
                '<span data-beescan-field-object-id="{id}" '
                'data-beescan-field="display_name" '
                'data-beescan-value="{display_name}"></span>'
                "</article>"
            ).format(**result)

        @staticmethod
        def ordinary_html_account(account_id, display_name):
            return (
                f"<dl><dt>Account ID</dt><dd>{account_id}</dd>"
                "<dt>Visibility</dt><dd>private</dd>"
                f"<dt>Display name</dt><dd>{display_name}</dd></dl>"
                f'<a href="/account?id={account_id}">Account</a>'
            )

    application = SingleSessionApplication()
    monkeypatch.setenv("BEEAGENT_SINGLE_SESSION", application.token)
    return application


@pytest.mark.parametrize("managed_lab", ["access-multifamily"], indirect=True)
def test_single_session_authenticated_discovery_web_e2e(
    managed_lab, access_application, monkeypatch
):
    _, root, requests, sessions, probe = managed_lab
    settings = web_settings(monkeypatch)
    probe = replace(probe, time_budget_seconds=60)
    approval = asdict(
        InvestigationPolicy(probe, True, True, True, "GET", "numeric_invalid_v1", 3)
    )
    for key in ("valid_from", "expires_at"):
        approval["transport"][key] = approval["transport"][key].isoformat()
    settings["beescan"]["investigation"].update(
        approval=approval,
        local_lab_enabled=True,
        trusted_local_enabled=True,
        timeout_seconds=60,
    )
    settings["beescan"]["investigation"]["adaptive"].update(
        enabled=True, max_steps=16, max_requests=16, max_depth=4
    )
    now = datetime.now(UTC)
    profile = {
        "kind": "single_session",
        "profile_id": "controlled-single-session",
        "origin": probe.origin,
        "operator_ids": ["alice"],
        "valid_from": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=10)).isoformat(),
        "authorization_reference": "controlled-session-authorization",
        "principal_id": "controlled-principal",
        "request_budget": 1,
        "seconds": 60,
        "read_only": True,
        "local_lab": True,
    }
    settings["beescan"]["access_control"] = {"profiles": [profile]}
    storage = root / "single-session-web-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("managed-lab"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    client, headers = authenticated(app)
    actor = {"user_id": "alice", "role": "operator"}

    case_id = service.conversations.execute(
        "beescan_context",
        {"nonce": service.nonce(actor), "key": "target", "value": probe.origin},
        actor,
    )["case_id"]
    for key, value in (
        ("profile", profile["profile_id"]),
        ("principal", profile["principal_id"]),
    ):
        response = execute(
            client,
            headers,
            {**arguments(service, actor, case_id), "key": key, "value": value},
            "beescan_context",
        )
        assert response.json()["ok"], response.text
    response = execute(
        client,
        headers,
        {
            **arguments(service, actor, case_id),
            "principal": profile["principal_id"],
            "profile": profile["profile_id"],
            "kind": "bearer",
            "secret": os.environ["BEEAGENT_SINGLE_SESSION"],
        },
        "beescan_access",
    )
    assert response.json()["ok"], response.text

    started = execute(
        client,
        headers,
        {
            **arguments(service, actor, case_id),
            "task": "Find horizontal privilege escalation",
            "mode": "standard",
            "confirmation": "INVESTIGATE",
        },
        "beescan_investigate",
    )
    assert started.json()["ok"], started.text
    run_id = service.conversations.read(case_id, actor)["runs"][-1]["run_id"]
    service.executor.submit(lambda: None).result(timeout=90)
    _, snapshot = load_case(storage, run_id)
    snapshot.verify()
    status = snapshot.json(run_id, "investigation_status.json")
    assert status["status"] == "PARTIAL", status
    assert ("GET", "/") in requests
    assert ("GET", "/account?id=123") in requests, {
        "reason": status.get("reason"),
        "login_lifecycle": status.get("login_lifecycle"),
        "authentication_seen": access_application.authentication_seen,
    }
    assert all(
        credential == access_application.token
        for _, credential in access_application.requests
    )
    case = snapshot.json(run_id, "case.json")["state"]
    assert case["schema_version"] == 7
    assert case["access"] == []
    evidence_refs = status["evidence_refs"]
    assert (
        run_id and evidence_refs and all(isinstance(ref, str) for ref in evidence_refs)
    )
    print(
        json.dumps(
            {
                "run_id": run_id,
                "evidence_refs": evidence_refs,
                "request_count": len(requests),
            }
        )
    )
    restarted = build_beeui_app(settings, logging.getLogger("managed-restart"), storage)
    restarted.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(
        settings
    )
    restored = restarted.state.beeagent_adapter.beescan.inspect(run_id, actor)
    assert restored["case_id"] == run_id and restored["evidence_refs"] == evidence_refs
    token = os.environ["BEEAGENT_SINGLE_SESSION"]
    assert all(
        token.encode() not in path.read_bytes() and b"id=123" not in path.read_bytes()
        for path in storage.rglob("*")
        if path.is_file()
    )

    without_session = service.conversations.execute(
        "beescan_context",
        {"nonce": service.nonce(actor), "key": "target", "value": probe.origin},
        actor,
    )["case_id"]
    before = list(requests)
    anonymous = execute(
        client,
        headers,
        {
            **arguments(service, actor, without_session),
            "task": "Find horizontal privilege escalation",
            "mode": "standard",
            "confirmation": "INVESTIGATE",
        },
        "beescan_investigate",
    )
    assert anonymous.json()["ok"] is True
    service.executor.submit(lambda: None).result(timeout=90)
    assert requests[len(before) :]
    assert all(method == "GET" for method, _ in requests[len(before) :])
    anonymous_run_id = service.conversations.read(without_session, actor)["runs"][-1][
        "run_id"
    ]
    anonymous_status = service.inspect(anonymous_run_id, actor)
    assert anonymous_status["status"] == "PARTIAL", anonymous_status
    assert anonymous_status["reason"] != "execution_incomplete"
    assert anonymous_status["request_count"] == len(requests) - len(before)
    before = list(requests)
    without_authority = service.conversations.execute(
        "beescan_context",
        {"nonce": service.nonce(actor), "key": "target", "value": probe.origin},
        actor,
    )["case_id"]
    service.conversations.execute(
        "beescan_context",
        {
            **arguments(service, actor, without_authority),
            "key": "authority",
            "value": "",
        },
        actor,
    )
    refused = execute(
        client,
        headers,
        {
            **arguments(service, actor, without_authority),
            "task": "Find horizontal privilege escalation",
            "mode": "standard",
            "confirmation": "INVESTIGATE",
        },
        "beescan_investigate",
    )
    assert refused.json()["ok"] is False and requests == before
    service.executor.shutdown(wait=True)
    assert all(
        session.closed and session.evidence["cleanup_verified"] for session in sessions
    )


@pytest.mark.parametrize(
    "managed_lab,expected,owner_selector,max_requests,requests_expected,evidence_format",
    [
        ("access-multifamily", "CANDIDATE", "owner_id", 16, 9, "json"),
        ("access-multifamily", "NO_MATCH", "owner_id", 16, 9, "json"),
        ("access-multifamily", "CANDIDATE", "owner.id", 16, 9, "json"),
        ("access-multifamily", "CANDIDATE", "ownerId", 16, 9, "json"),
        ("access-multifamily", "CANDIDATE", "user_id", 16, 9, "json"),
        ("access-multifamily", "CANDIDATE", "userId", 16, 9, "json"),
        ("access-multifamily", "PARTIAL", "owner_id", 8, 6, "json"),
        ("access-multifamily", "PARTIAL", "time", 16, 6, "json"),
        ("access-multifamily", "CANDIDATE", "owner_id", 16, 9, "html"),
        ("access-multifamily", "NO_MATCH", "owner_id", 16, 9, "html"),
    ],
    indirect=["managed_lab"],
)
def test_single_session_evidence_selects_action_web_e2e(
    managed_lab,
    expected,
    owner_selector,
    max_requests,
    requests_expected,
    evidence_format,
    access_application,
    monkeypatch,
):
    _, root, requests, sessions, probe = managed_lab
    access_application.evidence_format = evidence_format
    access_application.fixed = expected == "NO_MATCH"
    access_application.owner_selector = (
        "owner_id" if owner_selector == "time" else owner_selector
    )
    if owner_selector == "time":
        from inspect import currentframe
        from types import SimpleNamespace

        from beescan.domain import assessment_selection

        from beeagent_module.integrations.beescan import investigation

        decide = assessment_selection.decide_verification

        def expire_verification(*args, **kwargs):
            decision = decide(*args, **kwargs)
            if decision.reason == "authenticated_single_session_ownership":
                frame = currentframe()
                caller = frame.f_back if frame is not None else None
                assert caller is not None
                deadline = caller.f_locals["current_deadline"]
                monkeypatch.setattr(
                    investigation,
                    "time",
                    SimpleNamespace(monotonic=lambda: deadline - 0.5),
                )
            return decision

        monkeypatch.setattr(
            assessment_selection, "decide_verification", expire_verification
        )
    settings = web_settings(monkeypatch)
    probe = replace(probe, time_budget_seconds=60)
    approval = asdict(
        InvestigationPolicy(probe, True, True, True, "GET", "numeric_invalid_v1", 3)
    )
    for key in ("valid_from", "expires_at"):
        approval["transport"][key] = approval["transport"][key].isoformat()
    settings["beescan"]["investigation"].update(
        approval=approval,
        local_lab_enabled=True,
        trusted_local_enabled=True,
        timeout_seconds=60,
    )
    settings["beescan"]["investigation"]["adaptive"].update(
        enabled=True, max_steps=16, max_requests=max_requests, max_depth=4
    )
    now = datetime.now(UTC)
    profile = {
        "kind": "single_session",
        "profile_id": "controlled-single-session",
        "origin": probe.origin,
        "operator_ids": ["alice"],
        "valid_from": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=10)).isoformat(),
        "authorization_reference": "controlled-session-authorization",
        "principal_id": "controlled-principal",
        "request_budget": 1,
        "verification_authorization_reference": "controlled-session-verification",
        "verification_request_budget": 3,
        "seconds": 60,
        "read_only": True,
        "local_lab": True,
    }
    settings["beescan"]["access_control"] = {"profiles": [profile]}
    storage = root / "single-session-json-web-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("managed-json-lab"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    client, headers = authenticated(app)
    actor = {"user_id": "alice", "role": "operator"}
    case_id = service.conversations.execute(
        "beescan_context",
        {"nonce": service.nonce(actor), "key": "target", "value": probe.origin},
        actor,
    )["case_id"]
    for key, value in (
        ("profile", profile["profile_id"]),
        ("principal", profile["principal_id"]),
    ):
        response = execute(
            client,
            headers,
            {**arguments(service, actor, case_id), "key": key, "value": value},
            "beescan_context",
        )
        assert response.json()["ok"], response.text
    response = execute(
        client,
        headers,
        {
            **arguments(service, actor, case_id),
            "principal": profile["principal_id"],
            "profile": profile["profile_id"],
            "kind": "bearer",
            "secret": os.environ["BEEAGENT_SINGLE_SESSION"],
        },
        "beescan_access",
    )
    assert response.json()["ok"], response.text
    from beeagent_module.interfaces.ui.conversation import workspace

    assert all(
        block["type"] != "state_grid"
        for block in workspace(service, {"run_id": case_id, "lang": "en"}, actor)[
            "layout"
        ]
    )
    started = execute(
        client,
        headers,
        {
            **arguments(service, actor, case_id),
            "task": "Find horizontal privilege escalation",
            "mode": "standard",
            "confirmation": "INVESTIGATE",
        },
        "beescan_investigate",
    )
    assert started.json()["ok"], started.text
    run_id = service.conversations.read(case_id, actor)["runs"][-1]["run_id"]
    service.executor.submit(lambda: None).result(timeout=90)
    _, snapshot = load_case(storage, run_id)
    snapshot.verify()
    status = snapshot.json(run_id, "investigation_status.json")
    assert status["status"] == expected, status
    assert status["request_count"] == len(requests) == requests_expected
    assert (("GET", "/account?id=456") in requests) == (expected != "PARTIAL")
    case = snapshot.json(run_id, "case.json")["state"]
    action = case["access"][0]
    assert len(case["access"]) == 1
    assert action["kind"] == "single_session"
    assert action["action_id"].startswith("ssh-")
    assert action["hypothesis_sha256"]
    assert action["request_count"] == (3 if expected != "PARTIAL" else 0)
    if action["run_id"]:
        child, _ = load_case(storage, action["run_id"])
        assert child["action_id"] == action["action_id"]
    if expected == "PARTIAL":
        assert action["reason"] == (
            "time_budget_exhausted"
            if owner_selector == "time"
            else "request_budget_exhausted"
        )
    assert len(action["evidence_refs"]) == (3 if expected != "PARTIAL" else 3)
    assert all(
        ref.startswith("sse-")
        if expected != "PARTIAL"
        else ref.startswith("web-source-")
        for ref in action["evidence_refs"]
    )
    assert run_id and status["evidence_refs"]
    restarted = build_beeui_app(
        settings, logging.getLogger("managed-json-restart"), storage
    )
    restarted.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(
        settings
    )
    restored = restarted.state.beeagent_adapter.beescan.inspect(run_id, actor)
    assert restored["status"] == status["status"]
    assert restored["reason"] == status["reason"]
    if expected == "CANDIDATE" and evidence_format == "json":
        assert len(restored["observations"]) == 3
        assert all(
            item["run_id"] == action["run_id"] for item in restored["observations"]
        )
    if (
        expected in {"CANDIDATE", "NO_MATCH"}
        and owner_selector == "owner_id"
        and evidence_format == "json"
    ):
        from beeagent_module.interfaces.ui.conversation import presentation

        view = service.conversations.view(case_id, actor)
        cards = presentation(view, "en")["messages"]
        assert {"Discovery", "Verification", "Result"} <= {
            item["name"] for item in cards
        }
        verification = next(item for item in cards if item["name"] == "Verification")
        from urllib.parse import parse_qs, urlsplit

        inspector = urlsplit(verification["execution"]["inspector_href"])
        assert inspector.path == "/api/beescan/execution"
        assert parse_qs(inspector.query) == {
            "case_id": [case_id],
            "run_id": [run_id],
            "execution_id": ["execution-" + action["run_id"]],
            "lang": ["en"],
        }
        assert {"label": "HTTP requests", "value": "3"} in verification["execution"][
            "metrics"
        ]
    if expected == "CANDIDATE" and owner_selector == "owner_id":
        before = list(requests)
        for tab in ("network", "nodes"):
            page = client.get(
                "/beescan", params={"tab": tab, "run_id": case_id, "lang": "en"}
            )
            assert page.status_code == 200, page.text[:1000]
            assert os.environ["BEEAGENT_SINGLE_SESSION"] not in page.text
            assert b"id=123" not in page.content and b"id=456" not in page.content
            assert (
                "data-graph-canvas" if tab == "nodes" else "beescan-network"
            ) in page.text
            if tab == "nodes":
                assert page.text.count('data-node-kind="observation"') == 3
            other, _ = authenticated(app, "bob")
            assert (
                other.get(
                    "/beescan", params={"tab": tab, "run_id": case_id}
                ).status_code
                == 403
            )
        assert requests == before
        from beeagent_module.integrations.beescan.case_state import digest

        case_path = storage / "runs" / run_id / "module-beescan" / "case.json"
        original = case_path.read_bytes()
        for field, value in (
            ("action_id", "ssh-tampered"),
            ("source_digests", ["0" * 64, "1" * 64]),
        ):
            envelope = json.loads(original)
            envelope["state"]["access"][0][field] = value
            envelope["sha256"] = digest(envelope["state"])
            case_path.write_text(json.dumps(envelope))
            with pytest.raises(ValueError):
                load_case(storage, run_id)
        case_path.write_bytes(original)
        load_case(storage, run_id)
        assert requests == before
    token = os.environ["BEEAGENT_SINGLE_SESSION"]
    assert all(
        token.encode() not in path.read_bytes()
        and b"id=123" not in path.read_bytes()
        and b"id=456" not in path.read_bytes()
        for path in storage.rglob("*")
        if path.is_file()
    )
    print(
        json.dumps(
            {
                "run_id": run_id,
                "action_id": action["action_id"],
                "source_refs": action["evidence_refs"],
                "request_count": len(requests),
            }
        )
    )
    service.executor.shutdown(wait=True)
    assert all(
        session.closed and session.evidence["cleanup_verified"] for session in sessions
    )


@pytest.mark.parametrize(
    "managed_lab,fixed,expected",
    [
        ("access-multifamily", False, "CANDIDATE"),
        ("access-multifamily", True, "NO_MATCH"),
    ],
    indirect=["managed_lab"],
)
@pytest.mark.parametrize("evidence_format", ["html", "ordinary_html"])
def test_trusted_credentials_login_html_idor_web_e2e(
    managed_lab, access_application, fixed, expected, evidence_format, monkeypatch
):
    _, root, requests, sessions, probe = managed_lab
    access_application.evidence_format = evidence_format
    access_application.fixed = fixed
    settings = web_settings(monkeypatch)
    probe = replace(probe, time_budget_seconds=60)
    approval = asdict(
        InvestigationPolicy(probe, True, True, True, "GET", "numeric_invalid_v1", 3)
    )
    for key in ("valid_from", "expires_at"):
        approval["transport"][key] = approval["transport"][key].isoformat()
    config = settings["beescan"]["investigation"]
    config.update(
        approval=approval,
        local_lab_enabled=True,
        trusted_local_enabled=True,
        timeout_seconds=60,
        login_bootstrap={"enabled": True},
    )
    config["adaptive"].update(enabled=True, max_steps=16, max_requests=16, max_depth=4)
    config["login_bootstrap"]["id_trusted"] = "alice"
    storage = root / ("automatic-html-fixed" if fixed else "automatic-html-vulnerable")
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("automatic-html"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    from beeagent_module.integrations.beescan import login_bootstrap

    login_failures = []
    automatic_login = login_bootstrap.execute_automatic_login

    def capture_automatic_login(*args):
        try:
            return automatic_login(*args)
        except Exception as failure:
            login_failures.append(type(failure).__name__ + ":" + str(failure))
            raise

    monkeypatch.setattr(
        login_bootstrap, "execute_automatic_login", capture_automatic_login
    )
    client, headers = authenticated(app)
    actor = {"user_id": "alice", "role": "operator"}
    case_id = service.conversations.execute(
        "beescan_context",
        {"nonce": service.nonce(actor), "key": "target", "value": probe.origin},
        actor,
    )["case_id"]
    access = execute(
        client,
        headers,
        {
            **arguments(service, actor, case_id),
            "principal": "",
            "profile": "",
            "kind": "credentials",
            "secret": "",
            "username": "lab-user",
            "password": "lab-password",
        },
        "beescan_access",
    )
    assert access.json()["ok"], access.text
    assert "lab-password" not in access.text
    response = execute(
        client,
        headers,
        {
            **arguments(service, actor, case_id),
            "message": (
                "This lab has a horizontal privilege escalation vulnerability "
                "on the user account page. To solve the lab, obtain the API key "
                "for the user 456 and submit it as the solution. You can log in "
                "to your own account using the following credentials: "
                "lab-user:lab-password"
            ),
            "mode": "standard",
        },
        "beescan_send",
    )
    assert response.json()["ok"], response.text
    for _ in range(8):
        service.executor.submit(lambda: None).result(timeout=90)
    state = service.conversations.read(case_id, actor)
    assert state["context"].get("principal") == "lab-user", login_failures
    assert state["context"]["profile"].startswith("trusted_")
    assert requests.count(("POST", "/session")) == 1
    run_id = state["runs"][-1]["run_id"]
    status = service.inspect(run_id, actor)
    controls = client.get(
        "/api/beescan/status", params={"run_id": case_id, "canvas": "controls"}
    )
    assert controls.status_code == 200, controls.text
    assert "trusted_login" not in json.dumps(
        controls.json()["data"]["presentation"]["canvas_composer"]
    )
    _, failure_snapshot = load_case(storage, run_id)
    try:
        failure_log = failure_snapshot.read(run_id, "web_failure.log").decode("utf-8")
    except FileNotFoundError:
        failure_log = ""
    assert all(
        cookie
        for method, path, cookie, bearer in access_application.authentication_seen
        if method == "GET" and path not in {"/", "/login", "/account"}
    ), access_application.authentication_seen
    assert status["status"] == expected, access_application.authentication_seen
    _, snapshot = load_case(storage, run_id)
    snapshot.verify()
    owner = snapshot.json(run_id, "web_owner.json")["binding"]
    assert owner["operator_declared"] == {
        "case_id": case_id,
        "operator_id": "alice",
        "origin": probe.origin,
        "form_action": "/session",
        "form_source_sha256": owner["operator_declared"]["form_source_sha256"],
    }
    assert re.fullmatch(
        r"[0-9a-f]{64}", owner["operator_declared"]["form_source_sha256"]
    )
    case = snapshot.json(run_id, "case.json")["state"]
    assert len(case["access"]) == 1
    action = case["access"][0]
    assert action["request_count"] == 3
    before = list(requests)
    restarted = build_beeui_app(
        settings, logging.getLogger("automatic-html-restart"), storage
    )
    restarted.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(
        settings
    )
    assert (
        restarted.state.beeagent_adapter.beescan.inspect(run_id, actor)["status"]
        == expected
    )
    assert requests == before
    assert all(
        b"lab-password" not in path.read_bytes()
        for path in storage.rglob("*")
        if path.is_file()
    )
    print(
        json.dumps(
            {
                "case_id": case_id,
                "run_id": run_id,
                "action_id": action["action_id"],
                "evidence_refs": action["evidence_refs"],
                "request_count": len(requests),
            }
        )
    )
    service.executor.shutdown(wait=True)
    restarted.state.beeagent_adapter.beescan.executor.shutdown(wait=True)
    assert all(
        session.closed and session.evidence["cleanup_verified"] for session in sessions
    )


@pytest.mark.parametrize(
    "managed_lab,mode,objective,expected_status,expected_requests",
    [
        (
            "dast-start-prefix-vulnerable",
            "standard",
            "Assess Path Traversal",
            "CANDIDATE",
            6,
        ),
        ("dast-start-prefix-fixed", "standard", "Assess Path Traversal", "NO_MATCH", 6),
        (False, "quick", "Inspect supported exposures", None, None),
        (False, "standard", "Inspect supported exposures", None, None),
        (
            "dast-nonrecursive-vulnerable",
            "standard",
            "Assess Path Traversal",
            "CANDIDATE",
            6,
        ),
        (
            "dast-nonrecursive-fixed",
            "standard",
            "Assess Path Traversal",
            "NO_MATCH",
            6,
        ),
        (
            "dast-nonrecursive-doubledecode-vulnerable",
            "standard",
            "Assess Path Traversal",
            "CANDIDATE",
            10,
        ),
        (
            "dast-nonrecursive-doubledecode-fixed",
            "standard",
            "Assess Path Traversal",
            "NO_MATCH",
            10,
        ),
        (
            "dast-nonrecursive-vulnerable",
            "quick",
            "Assess supported exposures",
            None,
            None,
        ),
        (
            "dast-nonrecursive-vulnerable",
            "standard",
            "Assess supported exposures",
            "PARTIAL",
            3,
        ),
        (
            "dast-nonrecursive-vulnerable",
            "deep",
            "Assess supported exposures",
            "PARTIAL",
            3,
        ),
    ],
    indirect=["managed_lab"],
)
@pytest.mark.parametrize("server_policy", [False, True])
def test_real_web_investigation_case_and_resume(
    managed_lab,
    monkeypatch,
    mode,
    objective,
    expected_status,
    expected_requests,
    capsys,
    server_policy,
    request,
):
    from beescan.capabilities.catalog import EffortMode
    from beescan.domain import assessment_selection

    decisions = []
    decide_assessment = assessment_selection.decide_assessment

    def decide(*args, **kwargs):
        result = decide_assessment(*args, **kwargs)
        decisions.append((kwargs["mode"], args[1], result))
        return result

    monkeypatch.setattr(assessment_selection, "decide_assessment", decide)
    _, root, requests, sessions, probe = managed_lab
    start_prefix = str(request.node.callspec.params["managed_lab"]).startswith(
        "dast-start-prefix"
    )
    settings = web_settings(monkeypatch)
    config = settings["beescan"]["investigation"]
    probe = replace(probe, time_budget_seconds=60)
    approval = asdict(
        InvestigationPolicy(probe, True, True, True, "GET", "numeric_invalid_v1", 3)
    )
    for key in ("valid_from", "expires_at"):
        approval["transport"][key] = approval["transport"][key].isoformat()
    config.update(approval=approval, local_lab_enabled=True, timeout_seconds=60)
    dast = probe.origin.startswith("https:")
    dast_calls = []
    if dast:
        config["trusted_local_enabled"] = True
        settings["beescan"]["dast"] = {
            "enabled": True,
            "approval": {
                "transport": approval["transport"],
                "approved": True,
                "method": "active_dast",
                "entries": [],
                "entry_selection": "authenticated_discovery",
                "max_candidates": 1,
                "profile": "traversal-nonrecursive-v1",
                "request_budget": 10,
                "seconds": 55,
            },
        }
        if start_prefix:
            settings["beescan"]["dast"]["approval"]["allowed_profiles"] = [
                "traversal-nonrecursive-v1",
                "traversal-start-prefix-v1",
            ]
            settings["beescan"]["dast"]["allowed_profiles"] = [
                "traversal-nonrecursive-v1",
                "traversal-start-prefix-v1",
            ]
        context = ssl.create_default_context(cafile=str(root / "cert.pem"))
        original = dast_runner.run_zap

        def run(transport, **kwargs):
            dast_calls.append(kwargs["profile"])
            return original(transport, **kwargs, upstream_tls=context)

        monkeypatch.setattr(dast_runner, "run_zap", run)
    if server_policy:
        from beeagent_module.integrations.beescan import policy as target_policy

        original_public = target_policy.public_destination
        monkeypatch.setattr(
            target_policy,
            "public_destination",
            lambda value: value == probe.connected_ip or original_public(value),
        )
        settings["beescan"]["target_policy"] = {"excluded_targets": []}
        config["approval"] = None
        if dast:
            settings["beescan"]["dast"]["approval"] = None
    storage = root / "web-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("managed-lab"), storage)
    service = app.state.beeagent_adapter.beescan
    service.logger = logging.getLogger("managed-lab")
    service.reload_settings = lambda: deepcopy(settings)
    client, headers = authenticated(app)
    actor = {"user_id": "alice", "role": "operator"}
    payload = {
        "target": probe.origin,
        "task": objective,
        "mode": mode,
        "nonce": service.nonce(actor),
    }
    if dast and mode == "quick":
        refused = execute(
            client,
            headers,
            {
                **payload,
                "task": "Assess Path Traversal",
            },
        )
        if server_policy:
            assert (
                refused.json()["ok"] and refused.json()["data"]["status"] == "REFUSED"
            ), refused.text
            refused_view = client.get(
                "/api/beescan/status",
                params={"run_id": refused.json()["data"]["run_id"]},
            ).json()["data"]
            assert refused_view["reason"] == "web_dast_profile_unsupported"
            assert refused_view["request_count"] == 0
            payload["nonce"] = service.nonce(actor)
        else:
            assert not refused.json()["ok"], refused.text
        assert requests == decisions == dast_calls == []
        if not server_policy:
            assert list(storage.iterdir()) == []
    delete_case = None
    case_context = {"target": probe.origin}
    if os.environ.get("BEEAGENT_TEST_REVIEW_DELETE") == "1":
        delete_case = service.conversations.create(
            {"nonce": service.nonce(actor)}, actor
        )["case_id"]
        with service.conversations.lock(delete_case, actor):
            case_state = service.conversations.read(delete_case, actor)
            service.conversations.append(
                case_state, "context", case_context, "fixture-context", actor
            )
            service.conversations.append(
                case_state,
                "message",
                {
                    "id": "fixture",
                    "sender": "operator",
                    "text": objective,
                    "timestamp": "2025-01-01T00:00:00+00:00",
                    "type": "text",
                    "source": None,
                },
                "fixture-message",
                actor,
            )
        planned = service._run_id(actor, payload["nonce"])
        service.conversations.pending[planned] = (delete_case, case_context, actor, [])
    response = execute(client, headers, payload)
    assert response.json()["ok"], response.text
    identity = response.json()["data"]
    service.executor.submit(lambda: None).result(timeout=90)
    url = "/api/beescan/status?run_id=" + identity["run_id"]
    status = client.get(url).json()["data"]
    if delete_case:
        with service.conversations.lock(delete_case, actor):
            case_state = service.conversations.read(delete_case, actor)
            service.conversations.append(
                case_state,
                "run",
                {
                    "run_id": identity["run_id"],
                    "context_revision": 1,
                    "context": case_context,
                    "attachments": [],
                    "authority_sha256": digest(settings["beescan"]),
                },
                "fixture-run",
                actor,
            )
    assert status["case_status"] != "unavailable", status
    assert status["status"] not in {"ERROR", "REFUSED", "QUEUED"}, status
    assert status["request_count"] == len(requests) > 0
    assert status["evidence_authenticated"]
    projection = status["presentation"]
    assert projection["complete"]
    assert projection["messages"][0]["text"] == objective
    assert len({message["id"] for message in projection["messages"]}) == len(
        projection["messages"]
    )
    assert all(not message["timestamp"] for message in projection["messages"])
    from beeagent_module.interfaces.ui.beescan import workspace

    layout = workspace(service, {"run_id": identity["case_id"]}, actor)["layout"]
    chat = next(block for block in layout if block["type"] == "chat_workspace")
    assert chat["composer"]["args"]["task"] == objective
    assert chat["composer"]["args"]["target"] == probe.origin
    assert chat["composer"]["args"]["mode"] == mode
    assert chat["refresh"] is None
    expected_history = 2 if server_policy and dast and mode == "quick" else 1
    assert len(chat["history"]) == expected_history
    assert status["intake"] == {
        "case_id": identity["case_id"],
        "target": payload["target"],
        "task": payload["task"],
        "mode": mode,
    }
    assert len(service.history(actor)) == expected_history
    parent = storage / "runs" / identity["case_id"] / "module-beescan"
    assert (parent / "case.json").is_file()
    assert (parent / "web_receipt.json").is_file()
    assert (parent / "report.md").is_file()
    if dast:
        assert decisions and all(
            decision[0] is EffortMode(mode) for decision in decisions
        )
        assert any(entries for _, entries, _ in decisions)
        if mode == "quick":
            assert all(result.action is None for _, _, result in decisions)
            assert status["status"] == "PARTIAL"
            assert not status["findings"]
            assert not dast_calls
            assert not list(storage.rglob("dast_execution_status.json"))
            assert 1 <= len(requests) <= 2
        elif objective == "Assess supported exposures":
            assert status["status"] == "PARTIAL"
            assert not status["findings"]
            assert not dast_calls
            assert len(requests) == expected_requests
        else:
            assert status["status"] in {"CANDIDATE", "NO_MATCH"}
            expected_profile = (
                "traversal-start-prefix-v1"
                if start_prefix
                else "traversal-nonrecursive-v1"
            )
            assert dast_calls == [expected_profile]
            assert len(requests) == expected_requests
            if start_prefix:
                state = json.loads((parent / "case.json").read_text())["state"]
                assessment = state["assessment"]
                assert assessment["action"]["profile"] == expected_profile
                assert assessment["request_count"] == 5
                evidence = json.loads(
                    (
                        storage
                        / "runs"
                        / assessment["run_id"]
                        / "module-beescan/dast_evidence.json"
                    ).read_text()
                )
                assert len(evidence["verification"]) == 5
                assert [
                    item["request_sha256"] for item in evidence["verification"]
                ] == [item["request_sha256"] for item in evidence["requests"]]
    if expected_status is not None:
        assert status["status"] == expected_status, status
    if expected_status == "CANDIDATE":
        delete_fixture = None
        if delete_case:
            case_state = service.conversations.read(delete_case, actor)
            service.conversations.upload(
                {
                    "case_id": delete_case,
                    "revision": str(case_state["revision"]),
                    "nonce": service.conversations.nonce(
                        actor, delete_case, case_state["revision"]
                    ),
                },
                [
                    {
                        "filename": "observation.txt",
                        "content_type": "text/plain",
                        "content": b"controlled observation",
                    }
                ],
                actor,
            )
            upload_run = service.conversations.read(delete_case, actor)["attachments"][
                0
            ]["storage_run"]
            with service.conversations.lock(delete_case, actor):
                case_state = service.conversations.read(delete_case, actor)
                session = "terminal-" + "1" * 32
                execution = "terminal-exec-" + "2" * 32
                service.conversations.append(
                    case_state,
                    "terminal_session",
                    {"session_id": session, "created_at": "2025-01-01T00:00:00+00:00"},
                    "terminal",
                    actor,
                )
                service.conversations.append(
                    case_state,
                    "terminal_started",
                    {
                        "session_id": session,
                        "execution_id": execution,
                        "command": "pwd",
                        "started_at": "2025-01-01T00:00:00+00:00",
                    },
                    "terminal-start",
                    actor,
                )
                service.conversations.append(
                    case_state,
                    "terminal_finished",
                    {
                        "session_id": session,
                        "execution_id": execution,
                        "ended_at": "2025-01-01T00:00:01+00:00",
                        "duration_ms": 1,
                        "status": "completed",
                        "exit_code": 0,
                        "stdout": "/case\n",
                        "stderr": "",
                        "artifact_ref": f"conversation-{case_state['revision'] + 1:08d}.json",
                    },
                    "terminal-end",
                    actor,
                )
            neighbor = service.conversations.create(
                {"nonce": service.nonce(actor)}, actor
            )["case_id"]
            neighbor_nonce = service.nonce(actor)
            neighbor_run = service._run_id(actor, neighbor_nonce)
            service.conversations.pending[neighbor_run] = (
                neighbor,
                case_context,
                actor,
                [],
            )
            neighbor_result = execute(
                client, headers, {**payload, "nonce": neighbor_nonce}
            ).json()
            assert neighbor_result["ok"], neighbor_result
            service.executor.submit(lambda: None).result(timeout=90)
            with service.conversations.lock(neighbor, actor):
                neighbor_state = service.conversations.read(neighbor, actor)
                service.conversations.append(
                    neighbor_state, "context", case_context, "neighbor-context", actor
                )
                service.conversations.append(
                    neighbor_state,
                    "run",
                    {
                        "run_id": neighbor_run,
                        "context_revision": 1,
                        "context": case_context,
                        "attachments": [],
                        "authority_sha256": digest(settings["beescan"]),
                    },
                    "neighbor-run",
                    actor,
                )
            neighbor_ids = {neighbor, neighbor_run}
            for owner_file in (storage / "runs").glob(
                "*/module-beescan/web_owner.json"
            ):
                binding = json.loads(owner_file.read_text())["binding"]
                if binding.get("parent_case_id") == neighbor:
                    neighbor_ids.add(binding["run_id"])
            neighbor_before = {
                str(path.relative_to(storage)): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for item in neighbor_ids
                for path in (storage / "runs" / item).rglob("*")
                if path.is_file()
            }
            delete_fixture = (upload_run, neighbor, neighbor_ids, neighbor_before)
        with capsys.disabled():
            _review_report_acceptance(
                client,
                headers,
                app,
                settings,
                storage,
                identity,
                status,
                requests,
                root,
            )
        if delete_case:
            assert delete_fixture is not None, "Expected prepared Review/Delete fixture"
            upload_run, neighbor, neighbor_ids, neighbor_before = delete_fixture
            from beeagent_module.integrations.beescan.review import (
                _web_report_id,
                _web_review_id,
            )
            from beeagent_module.integrations.beescan.review_source import (
                AssessmentSnapshot,
            )

            finding = status["findings"][0]["finding_id"]
            review_id = _web_review_id(identity["run_id"], finding)
            report_id = _web_report_id(review_id, 0)
            receipt = AssessmentSnapshot(storage).json(review_id, "receipt.json")
            evidence_sha = receipt["binding"]["files"]["human_evidence.txt"]
            claim = "he-" + evidence_sha[:48]
            intent_name = ".he-intent-" + evidence_sha + ".json"
            before = {
                str(path.relative_to(storage)): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for path in storage.rglob("*")
                if path.is_file()
            }
            if os.environ.get("BEEAGENT_TEST_REVIEW_DELETE_BROWSER") == "1":
                import uvicorn

                module = os.environ["BEEAGENT_PLAYWRIGHT_MODULE"]
                owned = {delete_case, identity["run_id"], review_id, report_id, claim}
                for owner_file in (storage / "runs").glob(
                    "*/module-beescan/web_owner.json"
                ):
                    binding = json.loads(owner_file.read_text())["binding"]
                    if binding.get("parent_case_id") == delete_case:
                        owned.add(binding["run_id"])
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                port = listener.getsockname()[1]
                server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
                thread = threading.Thread(
                    target=server.run, kwargs={"sockets": [listener]}, daemon=True
                )
                thread.start()
                try:
                    deadline = time.monotonic() + 10
                    while not server.started and time.monotonic() < deadline:
                        time.sleep(0.05)
                    assert server.started
                    output = root / "full-case-browser"
                    result = subprocess.run(
                        [
                            "node",
                            str(
                                Path(__file__).with_name(
                                    "case_header_browser_acceptance.js"
                                )
                            ),
                            module,
                            delete_case,
                            neighbor,
                            str(output),
                            str(storage),
                            f"http://127.0.0.1:{port}",
                        ],
                        env={**os.environ, "BEEAGENT_FULL_CASE_DELETE": "1"},
                        text=True,
                        capture_output=True,
                        timeout=240,
                    )
                    assert result.returncode == 0, result.stdout + "\n" + result.stderr
                    assert (
                        json.loads(output.with_suffix(".json").read_text())[
                            "delete_posts"
                        ]
                        == 1
                    )
                finally:
                    server.should_exit = True
                    thread.join(timeout=10)
                    listener.close()
                from beeagent_module.integrations.beescan.web import _sign

                manifest_record = json.loads(
                    (
                        storage / "runs" / service._delete_manifest_name(delete_case)
                    ).read_text()
                )
                manifest = manifest_record["value"]
                assert manifest_record["signature"] == _sign(settings, manifest)
                assert manifest["state"] == "complete"
                assert identity["run_id"] in manifest["children"]
                assert {review_id, report_id, claim} <= set(manifest["reviews"])
                assert upload_run in manifest["attachments"]
                assert intent_name in manifest["human_intents"]
                assert all(
                    not (storage / "runs" / item).exists()
                    for item in manifest["children"]
                )
                assert all(
                    not (storage / "runs" / item).exists()
                    for item in manifest["reviews"]
                )
                assert all(not (storage / "runs" / item).exists() for item in owned)
                assert not (storage / "runs" / intent_name).exists()
                assert not (storage / "attachments" / upload_run).exists()
                assert {
                    str(path.relative_to(storage)): hashlib.sha256(
                        path.read_bytes()
                    ).hexdigest()
                    for item in neighbor_ids
                    for path in (storage / "runs" / item).rglob("*")
                    if path.is_file()
                } == neighbor_before
                print(
                    json.dumps(
                        {
                            "delete_manifest": "complete",
                            "child_runs": len(manifest["children"]),
                            "review_packages_and_claims": len(manifest["reviews"]),
                            "attachments": len(manifest["attachments"]),
                            "neighbor_files": len(neighbor_before),
                        }
                    )
                )
                service.executor.shutdown(wait=True)
                return
            value = {
                "case_id": delete_case,
                "nonce": service.management_nonce(delete_case, actor),
                "confirmation": "DELETE",
            }
            unlink = os.unlink
            stopped = []

            def fail_review(path, *args, **kwargs):
                result = unlink(path, *args, **kwargs)
                if path == "receipt.json" and not stopped:
                    stopped.append(True)
                    raise OSError("injected review deletion failure")
                return result

            with monkeypatch.context() as patch:
                patch.setattr(os, "unlink", fail_review)
                first = execute(client, headers, value, "beescan_delete").json()
                assert not first["ok"] and stopped, first
            result = execute(client, headers, value, "beescan_delete").json()
            assert result["ok"], result
            assert all(
                not (storage / "runs" / item).exists()
                for item in (
                    delete_case,
                    identity["run_id"],
                    review_id,
                    report_id,
                    claim,
                )
            )
            assert not (storage / "runs" / intent_name).exists()
            assert not (storage / "attachments" / upload_run).exists()
            assert {
                str(path.relative_to(storage)): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for item in neighbor_ids
                for path in (storage / "runs" / item).rglob("*")
                if path.is_file()
            } == neighbor_before
            assert (
                client.get("/beescan", params={"run_id": delete_case}).status_code
                != 200
            )
            assert before
            service.executor.shutdown(wait=True)
            return
    if expected_status == "NO_MATCH":
        from tests.test_beescan_web import web_report_payload

        assert not status["findings"]
        saved = {p: p.read_bytes() for p in storage.rglob("*") if p.is_file()}
        assert not execute(
            client,
            headers,
            web_report_payload(
                identity["case_id"], "missing-finding", "", complete=True
            ),
            "beescan_report_prepare",
        ).json()["ok"]
        assert saved == {p: p.read_bytes() for p in storage.rglob("*") if p.is_file()}
        assert len(requests) == expected_requests
    before_requests = list(requests)
    before = {str(p): p.read_bytes() for p in storage.rglob("*") if p.is_file()}
    for _ in range(3):
        assert client.get(url).status_code == 200
        assert client.get("/beescan?run_id=" + identity["run_id"]).status_code == 200
    results = client.get(
        "/beescan", params={"tab": "results", "run_id": identity["run_id"]}
    )
    assert results.status_code == 200
    assert "data-chat-composer" not in results.text
    assert status["status"] in results.text
    assert identity["case_id"] in results.text
    search = client.get(
        "/beescan",
        params={
            "tab": "investigation",
            "run_id": identity["run_id"],
            "q": "no-such-case-362",
        },
    )
    assert search.status_code == 200
    assert "No matching Cases." in search.text
    assert 'aria-current="page"' in search.text
    assert identity["case_id"] in search.text
    assert requests == before_requests
    assert before == {str(p): p.read_bytes() for p in storage.rglob("*") if p.is_file()}
    if dast and mode == "quick":
        for session in sessions:
            assert session.closed and session.evidence["cleanup_verified"]
        service.executor.shutdown(wait=True)
        return
    resume_payload = {
        **payload,
        "nonce": service.nonce(actor),
        "case_id": identity["case_id"],
    }
    resumed = execute(client, headers, resume_payload, "beescan_resume")
    assert resumed.json()["ok"], resumed.text
    assert resumed.json()["data"]["case_id"] == identity["case_id"]
    if mode == "quick":
        service.executor.submit(lambda: None).result(timeout=90)
        assert len(requests) > len(before_requests)
        assert all(requests.count(item) == 1 for item in before_requests)
    elif expected_status == "PARTIAL":
        service.executor.submit(lambda: None).result(timeout=90)
        assert requests[: len(before_requests)] == before_requests
    else:
        assert requests == before_requests
        assert resumed.json()["data"]["reused"]
    assert not execute(client, headers, resume_payload, "beescan_resume").json()["ok"]
    bob, bob_headers = authenticated(app, "bob")
    assert bob.get(url).status_code == 403
    assert not execute(
        bob,
        bob_headers,
        {
            **resume_payload,
            "nonce": service.nonce({"user_id": "bob", "role": "operator"}),
        },
        "beescan_resume",
    ).json()["ok"]
    for path in storage.rglob("web_owner.json"):
        record = json.loads(path.read_text())
        assert record["binding"]["principal_id"] == "alice"
        run_id = record["binding"]["run_id"]
        for prefix in ("/runs/", "/api/runs/"):
            for suffix in ("", "/artifacts", "/artifacts/run_json"):
                assert bob.get(prefix + run_id + suffix).status_code == 403
    for session in sessions:
        assert session.closed and session.evidence["cleanup_verified"]
    app2 = build_beeui_app(settings, logging.getLogger("managed-lab"), storage)
    app2.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(settings)
    restored, _ = authenticated(app2)
    assert restored.get(url).json()["data"]["status"] == status["status"]
    request_total = len(requests)
    altered_task = {
        **resume_payload,
        "nonce": service.nonce(actor),
        "task": "Different objective",
    }
    assert not execute(client, headers, altered_task, "beescan_resume").json()["ok"]
    receipt = parent / "web_receipt.json"
    original_receipt = receipt.read_bytes()
    damaged = json.loads(receipt.read_text())
    damaged["signature"] = "0" * 64
    receipt.write_text(json.dumps(damaged))
    assert not execute(
        client,
        headers,
        {
            **resume_payload,
            "nonce": service.nonce(actor),
        },
        "beescan_resume",
    ).json()["ok"]
    assert len(requests) == request_total
    receipt.write_bytes(original_receipt)
    history = service.history(actor)
    assert len(history) == 1
    assert history[0]["case_id"] == identity["case_id"]
    current_view = client.get(url).json()["data"]
    assert len({item["id"] for item in current_view["events"]}) == len(
        current_view["events"]
    )
    assert current_view["intake"]["task"] == objective
    intake_file = parent / "web_intake.json"
    original_intake = intake_file.read_bytes()
    changed_intake = json.loads(original_intake)
    changed_intake["intake"]["task"] = "Foreign objective"
    intake_file.write_text(json.dumps(changed_intake))
    assert client.get(url).status_code == 403
    intake_file.write_bytes(original_intake)
    if dast:
        if objective == "Assess Path Traversal":
            from beeagent_module.integrations.beescan.local_cli import (
                _SEAL,
                _identity,
                _LocalOperator,
            )
            from beeagent_module.integrations.beescan.probe import handle_beescan_cli

            decisions.clear()
            if server_policy:
                config["approval"] = approval
                settings["beescan"]["dast"]["approval"] = {
                    "transport": approval["transport"],
                    "approved": True,
                    "method": "active_dast",
                    "entries": [],
                    "entry_selection": "authenticated_discovery",
                    "max_candidates": 1,
                    "profile": "traversal-nonrecursive-v1",
                    "request_budget": 10,
                    "seconds": 55,
                }
            cli_storage = root / "cli-storage"
            cli_storage.mkdir(mode=0o700)
            code = handle_beescan_cli(
                ["investigate", "--target", probe.origin, "--task", objective],
                settings=settings,
                reload_settings=lambda: deepcopy(settings),
                storage_dir=cli_storage,
                logger=logging.getLogger("managed-lab"),
                local_operator=_LocalOperator(_identity(), _SEAL),
            )
            output = capsys.readouterr()
            assert code == 0, output
            assert decisions and all(
                mode is EffortMode.STANDARD for mode, _, _ in decisions
            )
            assert len(requests) == request_total + expected_requests
            assert json.loads(output.out)["request_count"] == expected_requests
        if start_prefix:
            request_total = len(requests)
            calls_before = len(dast_calls)
            settings["beescan"]["dast"]["allowed_profiles"] = [
                "traversal-nonrecursive-v1"
            ]
            if settings["beescan"]["dast"]["approval"] is not None:
                settings["beescan"]["dast"]["approval"]["allowed_profiles"] = [
                    "traversal-nonrecursive-v1"
                ]
            single_profile = execute(
                client,
                headers,
                {
                    **payload,
                    "nonce": service.nonce(actor),
                },
            )
            assert single_profile.json()["ok"], single_profile.text
            service.executor.submit(lambda: None).result(timeout=90)
            assert dast_calls[calls_before:] == ["traversal-nonrecursive-v1"]
            assert len(requests) == request_total + expected_requests
        request_total = len(requests)
        if server_policy:
            settings["beescan"]["dast"]["enabled"] = False
        else:
            settings["beescan"]["dast"]["approval"]["approved"] = False
        refused = execute(
            client,
            headers,
            {
                **payload,
                "task": "Assess Path Traversal",
                "nonce": service.nonce(actor),
            },
        )
        if server_policy:
            assert (
                refused.json()["ok"] and refused.json()["data"]["status"] == "REFUSED"
            ), refused.text
        else:
            assert not refused.json()["ok"], refused.text
        assert len(requests) == request_total
    service.executor.shutdown(wait=True)


def _review_report_acceptance(
    client, headers, app, settings, storage, identity, status, requests, root
):
    import hashlib

    from beeagent_module.integrations.beescan.review import inspect_web_reports
    from tests.test_beescan_web import web_report_payload, web_review_payload

    case_id = identity["case_id"]
    finding_id = status["findings"][0]["finding_id"]
    fixture = root / "filesystem/etc/passwd"
    independently_inspected = fixture.read_bytes()
    assert independently_inspected.startswith(b"root:x:0:0:")
    evidence = (
        "Controlled fixture owner inspection: the laboratory account file exists outside "
        "the configured image root; its independent SHA-256 is "
        + hashlib.sha256(independently_inspected).hexdigest()
        + ". This is a laboratory test-principal attestation."
    )
    original = {p: p.read_bytes() for p in storage.rglob("*") if p.is_file()}
    counted = list(requests)
    reviewed = execute(
        client,
        headers,
        {
            **web_review_payload(case_id, finding_id),
            "evidence_text": evidence,
            "decision_basis": "Controlled laboratory owner inspection and independent fixture integrity",
        },
        "beescan_review",
    )
    assert reviewed.json()["ok"], reviewed.text
    review_id = reviewed.json()["data"]["review_id"]
    prepared = execute(
        client,
        headers,
        web_report_payload(case_id, finding_id, review_id, complete=True),
        "beescan_report_prepare",
    )
    assert prepared.json()["ok"], prepared.text
    assert prepared.json()["data"]["submission_eligible"]
    run_id = prepared.json()["data"]["report_run_id"]
    query = {
        "case_id": case_id,
        "finding_id": finding_id,
        "report_run_id": run_id,
        "format": "json",
        "download": "true",
    }
    json_export = client.get("/api/beescan/report", params=query)
    markdown = client.get("/api/beescan/report", params={**query, "format": "markdown"})
    assert json_export.status_code == markdown.status_code == 200
    report = json_export.json()
    assert report["finding_id"] == finding_id and report["provenance"]["action_id"]
    assert report["endpoint_path"] == (
        "/image" if any(path.startswith("/image?") for _, path in requests) else "/"
    )
    assert report["parameter_names"] == ["file"]
    assert report["review"]["reviewer_id"] == "alice"
    assert evidence not in json_export.text + markdown.text
    page = client.get("/beescan", params={"run_id": case_id, "tab": "results"})
    assert page.status_code == 200
    if os.environ.get("BEEAGENT_TEST_REVIEW_DELETE") != "1":
        assert f"/beescan/cases/{case_id}" in page.text
    detail = client.get(f"/beescan/cases/{case_id}")
    if os.environ.get("BEEAGENT_TEST_REVIEW_DELETE") != "1":
        assert detail.status_code == 200 and "beescan_report_prepare" in detail.text
    fresh = build_beeui_app(settings, logging.getLogger("lab-report-restart"), storage)
    fresh.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(settings)
    restored, _ = authenticated(fresh)
    assert (
        restored.get("/api/beescan/report", params=query).content == json_export.content
    )
    assert inspect_web_reports(
        fresh.state.beeagent_adapter.beescan,
        case_id,
        finding_id,
        {"user_id": "alice", "role": "operator"},
    )["reports"]
    assert requests == counted
    assert all(p.read_bytes() == raw for p, raw in original.items())
    print(
        json.dumps(
            {
                "case_id": case_id,
                "finding_id": finding_id,
                "dast_run_id": report["provenance"]["run_id"],
                "review_id": review_id,
                "report_run_id": run_id,
                "original_requests": len(counted),
                "review_export_requests": 0,
                "report_sha256": hashlib.sha256(json_export.content).hexdigest(),
            }
        )
    )


@pytest.mark.parametrize("managed_lab", ["dast-nonrecursive-vulnerable"], indirect=True)
@pytest.mark.parametrize("credential_refusal", ["unauthorized", "disclosure"])
@pytest.mark.parametrize("session_kind", ["cookie", "bearer"])
def test_real_network_conversation_partial_context_and_second_run(
    managed_lab, monkeypatch, credential_refusal, session_kind
):
    from beeagent_module.integrations.beescan import investigation
    from tests.test_beescan_web import web_report_payload, web_review_payload

    _, root, requests, sessions, probe = managed_lab
    settings = web_settings(monkeypatch)
    config = settings["beescan"]["investigation"]
    probe = replace(probe, time_budget_seconds=60)
    approval = asdict(
        InvestigationPolicy(probe, True, True, True, "GET", "numeric_invalid_v1", 3)
    )
    for name in ("valid_from", "expires_at"):
        approval["transport"][name] = approval["transport"][name].isoformat()
    config.update(
        approval=approval,
        local_lab_enabled=True,
        trusted_local_enabled=True,
        timeout_seconds=60,
    )
    settings["beescan"]["dast"] = {
        "enabled": True,
        "approval": {
            "transport": approval["transport"],
            "approved": True,
            "method": "active_dast",
            "entries": [],
            "entry_selection": "authenticated_discovery",
            "max_candidates": 1,
            "profile": "traversal-nonrecursive-v1",
            "request_budget": 10,
            "seconds": 55,
        },
    }
    context = ssl.create_default_context(cafile=str(root / "cert.pem"))
    original = dast_runner.run_zap
    monkeypatch.setattr(
        dast_runner,
        "run_zap",
        lambda transport, **kwargs: original(transport, **kwargs, upstream_tls=context),
    )
    from pathlib import Path
    from threading import Event

    real_ai = os.environ.get("BEEAGENT_VERIFY_REAL_AI") == "1"
    actual_settings = None
    credential_environment = {}
    if real_ai:
        from dotenv import dotenv_values, load_dotenv

        from beeagent_module.core.settings import load_settings

        checkout = Path(__file__).resolve().parents[1]
        load_dotenv(checkout / ".env")
        actual_settings = load_settings(checkout / "config/settings.yml")
        profile = investigation.named_ai_profile(actual_settings)
        private_environment = dotenv_values(checkout / ".env")
        name = profile["api_key_env"]
        if private_environment.get(name):
            credential_environment[name] = private_environment[name]
    ai = investigation._ai
    ask_calls = []

    def real_conversation_ai(settings, name, *args, **kwargs):
        if name in {"conversation_ask", "conversation_intent"}:
            with monkeypatch.context() as actual_environment:
                for variable, value in credential_environment.items():
                    actual_environment.setenv(variable, value)
                for variable, value in _REAL_AI_PROXY_ENVIRONMENT.items():
                    if value is None:
                        actual_environment.delenv(variable, raising=False)
                    else:
                        actual_environment.setenv(variable, value)
                from urllib import request as provider_request

                actual_environment.setattr(
                    provider_request,
                    "urlopen",
                    provider_request.build_opener().open,
                )
                return ai(actual_settings, name, *args, **kwargs)
        return ai(settings, name, *args, **kwargs)

    def conversation_ai(settings, name, *args, **kwargs):
        return _conversation_ai(
            real_ai, real_conversation_ai, settings, name, args, kwargs, ask_calls
        )

    monkeypatch.setattr(investigation, "_ai", conversation_ai)
    entered, release = Event(), Event()
    storage = root / "conversation-web-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("conversation-lab"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    client, headers = authenticated(app)
    actor = {"user_id": "alice", "role": "operator"}
    created = execute(
        client,
        headers,
        {
            "nonce": service.nonce(actor),
            "message": "What is CSRF? Answer in one short sentence.",
        },
        "beescan_send",
    )
    assert created.json()["ok"], created.text
    case_id = created.json()["data"]["case_id"]
    assert requests == []
    assert (
        service.conversations.read(case_id, actor)["messages"][-1]["sender"]
        == "assistant"
    )

    def submit(action, fields):
        payload = {
            "case_id": case_id,
            "revision": str(service.conversations.read(case_id, actor)["revision"]),
            "nonce": service.conversations.nonce(
                actor, case_id, service.conversations.read(case_id, actor)["revision"]
            ),
            **fields,
        }
        result = execute(client, headers, payload, action)
        assert result.json()["ok"], result.text
        return result

    for key, value in (
        ("target", probe.origin),
        ("scope", probe.scope_id),
        ("authority", probe.mission_id),
    ):
        submit("beescan_context", {"key": key, "value": value})
    from http.server import BaseHTTPRequestHandler

    cookies = []
    parse_request = BaseHTTPRequestHandler.parse_request
    session_value = (
        "sid=synthetic-cookie-371"
        if session_kind == "cookie"
        else "synthetic-bearer-371"
    )

    def parse_with_cookie(handler):
        accepted = parse_request(handler)
        if accepted:
            received = handler.headers.get(
                "Cookie" if session_kind == "cookie" else "Authorization"
            )
            if session_kind == "bearer" and received is not None:
                received = received.removeprefix("Bearer ")
            cookies.append(received == session_value)
            if received == session_value and not entered.is_set():
                entered.set()
                if not release.wait(15):
                    return False
            if received and received != session_value:
                requests.append((handler.command, handler.path))
                if credential_refusal == "unauthorized":
                    handler.send_error(401)
                else:
                    body = ("Session reflected: " + received).encode()
                    handler.send_response(200)
                    handler.send_header("Content-Type", "text/plain")
                    handler.send_header("Content-Length", str(len(body)))
                    handler.end_headers()
                    handler.wfile.write(body)
                return False
        return accepted

    monkeypatch.setattr(BaseHTTPRequestHandler, "parse_request", parse_with_cookie)
    submit("beescan_context", {"key": "principal", "value": "approved-lab-operator"})
    submit("beescan_session", {"kind": session_kind, "secret": session_value})
    submit(
        "beescan_send",
        {
            "message": "Assess supported exposures.\nInvestigate the approved target.",
            "mode": "quick",
        },
    )
    try:
        assert entered.wait(15)
        original_context = deepcopy(
            service.conversations.read(case_id, actor)["runs"][0]
        )
        submit(
            "beescan_context",
            {"key": "observation", "value": "Added during active run"},
        )
        assert service.conversations.read(case_id, actor)["runs"][0] == original_context
    finally:
        release.set()
    service.executor.submit(lambda: None).result(timeout=90)
    credential_run = service.conversations.read(case_id, actor)["runs"][0]
    assert service.inspect(credential_run["run_id"], actor)["status"] not in {
        "ERROR",
        "REFUSED",
    }
    from beeagent_module.integrations.beescan.executions import records_for_run

    executions = records_for_run(service, case_id, credential_run, actor)
    assert any(record["kind"] == "discovery" for record in executions)
    assert cookies and all(cookies)
    for path in (storage / "runs").rglob("*.json"):
        assert session_value not in path.read_text()
    submit("beescan_context", {"key": session_kind, "value": ""})
    submit(
        "beescan_session",
        {
            "kind": session_kind,
            "secret": "sid=wrong" if session_kind == "cookie" else "wrong",
        },
    )
    submit(
        "beescan_send",
        {
            "message": "Assess supported exposures",
            "mode": "quick",
        },
    )
    service.executor.submit(lambda: None).result(timeout=90)
    refused = service.conversations.read(case_id, actor)["runs"][1]
    assert service.inspect(refused["run_id"], actor)["status"] == "REFUSED"
    submit("beescan_context", {"key": session_kind, "value": ""})
    submit(
        "beescan_send",
        {
            "message": "Assess supported exposures",
            "mode": "quick",
        },
    )
    service.executor.submit(lambda: None).result(timeout=90)
    first = service.conversations.read(case_id, actor)["runs"][2]
    assert service.inspect(first["run_id"], actor)["status"] == "PARTIAL"
    previous = {
        p: p.read_bytes()
        for p in (storage / "runs" / first["run_id"]).rglob("*")
        if p.is_file()
    }
    submit(
        "beescan_context",
        {
            "key": "observation",
            "value": "Operator requests the approved traversal verification.",
        },
    )
    submit(
        "beescan_send",
        {
            "message": "Assess Path Traversal",
            "mode": "standard",
        },
    )
    service.executor.submit(lambda: None).result(timeout=90)
    state = service.conversations.read(case_id, actor)
    assert len(state["runs"]) == 4
    second = state["runs"][3]
    assert first["run_id"] != second["run_id"]
    assert first["context_revision"] < second["context_revision"]
    view = service.inspect(second["run_id"], actor)
    assert view["status"] == "CANDIDATE", view
    assert all(path.read_bytes() == raw for path, raw in previous.items())
    assert [row["case_id"] for row in service.history(actor)] == [case_id]
    counted = list(requests)
    finding = view["findings"][0]["finding_id"]
    reviewed = execute(
        client, headers, web_review_payload(second["run_id"], finding), "beescan_review"
    )
    assert reviewed.json()["ok"], reviewed.text
    prepared = execute(
        client,
        headers,
        web_report_payload(
            second["run_id"],
            finding,
            reviewed.json()["data"]["review_id"],
            complete=True,
        ),
        "beescan_report_prepare",
    )
    assert prepared.json()["ok"], prepared.text
    submit(
        "beescan_ask", {"message": "What is its main mitigation? One short sentence."}
    )
    followup = service.conversations.read(case_id, actor)["messages"][-1]
    assert followup["sender"] == "assistant" or followup["type"] == "unavailable"
    assert len(ask_calls) == 2
    assert (
        ask_calls[-1]["conversation"][0]["text"]
        == "What is CSRF? Answer in one short sentence."
    )
    assert sum(len(item["text"]) for item in ask_calls[-1]["conversation"]) <= 6000
    assert session_value not in json.dumps(ask_calls)
    assert requests == counted
    for tab in ("nodes", "terminal", "network"):
        workspace = client.get(
            "/beescan", params={"tab": tab, "run_id": case_id, "lang": "en"}
        )
        assert workspace.status_code == 200
        if tab == "nodes":
            assert "data-graph-canvas" in workspace.text
            assert "data-node-inspect=" in workspace.text
        elif tab == "terminal":
            assert "data-managed-terminal" in workspace.text
            assert "data-log-entry" not in workspace.text
        else:
            assert 'data-beeui-table-id="beescan-network"' in workspace.text
            assert "HTTP Status" in workspace.text
            assert "exchange=" in workspace.text
            detail_href = re.search(
                r'href="([^" ]*execution_id=[^" ]+)"', workspace.text
            )
            assert detail_href is not None
            detail = client.get(html.unescape(detail_href.group(1)))
            assert detail.status_code == 200
            assert "HTTP observation" in detail.text
            assert "Request / response" in detail.text
            assert "Unavailable" in detail.text
            assert "tab=nodes" in detail.text
            assert "Discovery" in workspace.text
            assert ">GET<" in workspace.text
            assert workspace.text.count('type="search"') == 1
            assert 'name="http_status"' in workspace.text
            filtered = client.get(
                "/beescan",
                params={
                    "tab": "network",
                    "run_id": case_id,
                    "lang": "ru",
                    "tool": "Discovery",
                    "method": "GET",
                },
            )
            assert filtered.status_code == 200
            assert ">GET<" in filtered.text
            assert session_value not in filtered.text
            searched = client.get(
                "/beescan",
                params={
                    "tab": "network",
                    "run_id": case_id,
                    "lang": "en",
                    "q": "Discovery",
                },
            )
            assert searched.status_code == 200
            assert ">GET<" in searched.text
        assert requests == counted
    restored = build_beeui_app(
        settings, logging.getLogger("conversation-restart"), storage
    )
    restored.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(settings)
    restored_client, _ = authenticated(restored)
    response = restored_client.get("/api/beescan/status", params={"run_id": case_id})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["message_count"] >= 6
    assert len(response.json()["data"]["runs"]) == 4
    assert requests == counted
    assert all(
        session.closed and session.evidence["cleanup_verified"] for session in sessions
    )
    service.executor.shutdown(wait=True)


@pytest.mark.parametrize("managed_lab", [False], indirect=True)
def test_russian_task_preserves_pending_access_and_starts_run(managed_lab, monkeypatch):
    from beeagent_module.integrations.beescan import policy

    _, root, requests, _, probe = managed_lab
    settings = web_settings(monkeypatch)
    original = policy.public_destination
    monkeypatch.setattr(
        policy,
        "public_destination",
        lambda value: value == probe.connected_ip or original(value),
    )
    settings["beescan"]["target_policy"] = {"excluded_targets": []}
    settings["beescan"]["investigation"].update(
        approval=None,
        local_lab_enabled=True,
    )
    storage = root / "russian-task-run"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("russian-task-run"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    actor = {"user_id": "alice", "role": "operator"}
    case_id = service.conversations.create(
        {"nonce": service.nonce(actor), "message": "What is CSRF?"}, actor
    )["case_id"]
    service.conversations.execute(
        "beescan_context",
        {**arguments(service, actor, case_id), "key": "target", "value": probe.origin},
        actor,
    )
    service.conversations.execute(
        "beescan_access",
        {
            **arguments(service, actor, case_id),
            "principal": "Credentials",
            "profile": "",
            "kind": "credentials",
            "secret": "",
            "username": "wiener",
            "password": "synthetic",
        },
        actor,
    )
    try:
        service.conversations.execute(
            "beescan_send",
            {
                **arguments(service, actor, case_id),
                "message": "реши лабу!",
                "mode": "standard",
            },
            actor,
        )
        service.executor.submit(lambda: None).result(timeout=30)
        state = service.conversations.read(case_id, actor)
        assert "policy_draft" not in state["context"]
        assert "case_policy" not in state["context"]
        assert case_id in service.conversations.pending_logins
        assert state["runs"], state
        run_id = state["runs"][-1]["run_id"]
        service.executor.submit(lambda: None).result(timeout=30)
        result = service.inspect(run_id, actor)
        assert result["status"] not in {"QUEUED", "RUNNING"}, result
        assert requests, result
    finally:
        service.executor.shutdown(wait=True)


@pytest.mark.parametrize("managed_lab", ["access-multifamily"], indirect=True)
def test_login_case_isolation_browser_e2e(
    managed_lab, access_application, monkeypatch, request
):
    import subprocess
    import threading
    import time
    from pathlib import Path

    import uvicorn

    module = os.environ.get("BEEAGENT_PLAYWRIGHT_MODULE")
    if not module:
        pytest.skip("BEEAGENT_PLAYWRIGHT_MODULE is required for browser acceptance")
    _, root, requests, sessions, probe = managed_lab
    access_application.evidence_format = "ordinary_html"
    access_application.fixed = False
    settings = web_settings(monkeypatch)
    probe = replace(probe, time_budget_seconds=60)
    approval = asdict(
        InvestigationPolicy(probe, True, True, True, "GET", "numeric_invalid_v1", 3)
    )
    for key in ("valid_from", "expires_at"):
        approval["transport"][key] = approval["transport"][key].isoformat()
    config = settings["beescan"]["investigation"]
    config.update(
        approval=approval,
        local_lab_enabled=True,
        trusted_local_enabled=True,
        timeout_seconds=60,
        login_bootstrap={"enabled": True, "id_trusted": "alice"},
    )
    config["adaptive"].update(enabled=True, max_steps=16, max_requests=16, max_depth=4)
    storage = root / "browser-login-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("browser-login"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    request.addfinalizer(lambda: service.executor.shutdown(wait=True))
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)

    def new_case():
        return service.conversations.execute(
            "beescan_context",
            {"nonce": service.nonce(actor), "key": "target", "value": probe.origin},
            actor,
        )["case_id"]

    case_b = new_case()
    access = execute(
        client,
        headers,
        {
            **arguments(service, actor, case_b),
            "principal": "",
            "profile": "",
            "kind": "credentials",
            "secret": "",
            "username": "lab-user",
            "password": "lab-password",
        },
        "beescan_access",
    )
    assert access.json()["ok"], access.text
    objective = (
        "This lab has a horizontal privilege escalation vulnerability on the user "
        "account page. To solve the lab, obtain the API key for the user 456."
    )
    sent = execute(
        client,
        headers,
        {**arguments(service, actor, case_b), "message": objective, "mode": "standard"},
        "beescan_send",
    )
    assert sent.json()["ok"], sent.text
    for _ in range(8):
        service.executor.submit(lambda: None).result(timeout=90)
    state_b = service.conversations.read(case_b, actor)
    assert len(state_b["runs"]) == 2
    run_b = state_b["runs"][-1]["run_id"]
    assert service.inspect(run_b, actor)["status"] == "CANDIDATE"
    case_a = new_case()
    if os.environ.get("BEEAGENT_TEST_DELETE_TREE") == "1":
        access = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_a),
                "principal": "",
                "profile": "",
                "kind": "credentials",
                "secret": "",
                "username": "lab-user",
                "password": "lab-password",
            },
            "beescan_access",
        )
        assert access.json()["ok"], access.text
        sent = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_a),
                "message": objective,
                "mode": "standard",
            },
            "beescan_send",
        )
        assert sent.json()["ok"], sent.text
        for _ in range(8):
            service.executor.submit(lambda: None).result(timeout=90)
        state_a = service.conversations.read(case_a, actor)
        from beeagent_module.integrations.beescan.review_source import (
            AssessmentSnapshot,
        )

        root_runs = [entry["run_id"] for entry in state_a["runs"]]
        tree = set(root_runs)
        for child in root_runs:
            try:
                receipt = AssessmentSnapshot(storage).json(child, "web_receipt.json")
            except FileNotFoundError:
                continue
            tree.update(ref.split("/", 1)[0] for ref in receipt["files"])
        for path in (storage / "runs").glob("*/module-beescan/web_owner.json"):
            binding = json.loads(path.read_text())["binding"]
            if binding.get("parent_case_id") == case_a:
                tree.add(binding["run_id"])
        descendants = tree - set(root_runs)
        assert len(descendants) >= 2, tree
        neighbor = {
            str(path.relative_to(storage)): path.read_bytes()
            for path in storage.rglob("*")
            if path.is_file()
            and not any(item in path.parts for item in tree | {case_a})
        }
        payload = {
            "case_id": case_a,
            "nonce": service.management_nonce(case_a, actor),
            "confirmation": "DELETE",
        }
        rmdir = os.rmdir
        interrupted = []

        def stop_after_segment(path, *args, **kwargs):
            result = rmdir(path, *args, **kwargs)
            if path in descendants and not interrupted:
                interrupted.append(path)
                raise OSError("injected segment interruption")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(os, "rmdir", stop_after_segment)
            refusal = execute(client, headers, payload, "beescan_delete").json()
            assert not refusal["ok"] and interrupted, refusal
        result = execute(client, headers, payload, "beescan_delete").json()
        assert result["ok"], result
        assert all(not (storage / "runs" / item).exists() for item in tree | {case_a})
        assert all(
            (storage / name).read_bytes() == raw for name, raw in neighbor.items()
        )
        assert client.get("/beescan", params={"run_id": case_a}).status_code != 200
        return

    @app.get("/api/beescan/test-state")
    async def test_state():
        state = service.conversations.read(case_a, actor)
        view = service.conversations.view(case_a, actor)
        return {
            "requests": len(requests),
            "posts": requests.count(("POST", "/session")),
            "login_form": case_a in service.conversations.login_forms,
            "runs": [item["run_id"] for item in state["runs"]],
            "cookie": view["session_states"]["cookie"],
            "processing": view["processing"],
            "status": view["status"],
        }

    app.router.routes.insert(0, app.router.routes.pop())
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=18767, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    result_path = root / "browser-acceptance.json"
    try:
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        driver = Path(__file__).with_name("beescan_browser_acceptance.js")
        result = subprocess.run(
            ["node", str(driver), module, case_a, case_b, run_b, str(result_path)],
            text=True,
            capture_output=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr[-8000:]
        evidence = json.loads(result_path.read_text())
        assert evidence["case_a"] == case_a and evidence["case_b"] == case_b
        assert evidence["exceptions"] == []
        assert evidence["child_live"]["run_id"] == evidence["run_a"]
        assert "run:" + evidence["run_a"] in evidence["child_live"]["node_ids"]
        assert (root / "browser-acceptance.child-running.png").is_file()
        assert (root / "browser-acceptance.live.png").is_file()
        assert (root / "browser-acceptance.restored.png").is_file()
        state_a = service.conversations.read(case_a, actor)
        assert len(state_a["runs"]) == 2
        assert (
            service.inspect(state_a["runs"][-1]["run_id"], actor)["status"]
            == "CANDIDATE"
        )
        assert requests.count(("POST", "/session")) == 2
        assert sessions and all(
            session.closed
            and session.evidence["cleanup_verified"]
            and session.evidence["enforcement_verified"]
            for session in sessions
        )
        evidence["egress"] = [
            {
                "run_id": session.evidence["assessment_run_id"],
                "state": session.evidence["state"],
                "cleanup_verified": session.evidence["cleanup_verified"],
                "enforcement_verified": session.evidence["enforcement_verified"],
            }
            for session in sessions
        ]
        result_path.write_text(json.dumps(evidence))
        assert all(
            secret not in result_path.read_text()
            for secret in (
                "lab-password",
                "sid=controlled",
                "controlled-single-session-token",
            )
        )
        assert all(
            b"lab-password" not in path.read_bytes()
            for path in storage.rglob("*")
            if path.is_file()
        )
        print(json.dumps({"browser_evidence": str(result_path)}))
    finally:
        service.executor.shutdown(wait=True)
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()


def test_case_header_browser_acceptance(tmp_path, monkeypatch):
    import hashlib
    import hmac

    import uvicorn
    from fastapi import Request

    from beeagent_module.integrations.beescan.web import _sign

    module = os.environ.get("BEEAGENT_PLAYWRIGHT_MODULE")
    if not module:
        pytest.skip("BEEAGENT_PLAYWRIGHT_MODULE is required for browser acceptance")
    settings = web_settings(monkeypatch)
    storage = tmp_path / "case-header-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("case-header"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    actor = {"user_id": "alice", "role": "operator"}

    @app.post("/api/beescan/__case_header_diagnostic")
    async def case_header_diagnostic(request: Request):
        payload = await request.json()
        case_id = payload["case_id"]
        metadata = service.case_metadata(case_id, actor)
        valid = False
        try:
            token, signature = payload["nonce"].rsplit(".", 1)
            service._run_id(actor, token)
            valid = hmac.compare_digest(
                signature, _sign(settings, [case_id, actor["user_id"], metadata, token])
            )
        except ValueError, TypeError, PermissionError:
            pass
        return {
            "valid": valid,
            "title": metadata.get("title") or "Noname",
            "version": hashlib.sha256(
                json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
        }

    case_a = service.conversations.create(
        {"nonce": service.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]
    case_b = service.conversations.create(
        {"nonce": service.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]

    def add_terminal_history(case, index, command="pwd"):
        with service.conversations.lock(case, actor):
            state = service.conversations.read(case, actor)
            service.conversations.append(
                state,
                "terminal_session",
                {
                    "session_id": "terminal-" + f"{index:032x}",
                    "created_at": "2025-01-01T00:00:00+00:00",
                },
                "fixture",
                actor,
            )
            session = "terminal-" + f"{index:032x}"
            execution = "terminal-exec-" + f"{index:032x}"
            service.conversations.append(
                state,
                "terminal_started",
                {
                    "session_id": session,
                    "execution_id": execution,
                    "command": command,
                    "started_at": "2025-01-01T00:00:00+00:00",
                },
                "fixture-start",
                actor,
            )
            service.conversations.append(
                state,
                "terminal_finished",
                {
                    "session_id": session,
                    "execution_id": execution,
                    "ended_at": "2025-01-01T00:00:01+00:00",
                    "duration_ms": 1,
                    "status": "completed",
                    "exit_code": 0,
                    "stdout": "/case\n",
                    "stderr": "",
                    "artifact_ref": f"conversation-{state['revision'] + 1:08d}.json",
                },
                "fixture-end",
                actor,
            )

    add_terminal_history(case_b, 9999)
    delete_case = service.conversations.create({"nonce": service.nonce(actor)}, actor)[
        "case_id"
    ]
    with service.conversations.lock(delete_case, actor):
        delete_state = service.conversations.read(delete_case, actor)
        service.conversations.append(
            delete_state,
            "context",
            {"target": "https://example.test"},
            "fixture-context",
            actor,
        )
        service.conversations.append(
            delete_state,
            "message",
            {
                "id": "fixture-message",
                "sender": "user",
                "text": "Fixture message",
                "timestamp": "2025-01-01T00:00:00+00:00",
                "type": "text",
                "source": None,
            },
            "fixture-message",
            actor,
        )
    add_terminal_history(delete_case, 9998, "ls")
    add_terminal_history(delete_case, 9997)
    (storage / "runs" / delete_case / "module-beescan" / "workspace").mkdir(mode=0o700)
    delete_state = service.conversations.read(delete_case, actor)
    service.conversations.upload(
        {
            "case_id": delete_case,
            "revision": str(delete_state["revision"]),
            "nonce": service.conversations.nonce(
                actor, delete_case, delete_state["revision"]
            ),
        },
        [
            {
                "filename": "browser.txt",
                "content_type": "text/plain",
                "content": b"browser fixture",
            }
        ],
        actor,
    )
    delete_upload = service.conversations.read(delete_case, actor)["attachments"][0][
        "storage_run"
    ]
    from types import SimpleNamespace

    from beeagent_module.integrations.beescan.case_state import digest

    child_id = "web-" + "a" * 48
    context = {"target": "https://example.test"}
    service.conversations.pending[child_id] = (case_b, context, actor, [])
    service._refuse(
        settings,
        actor,
        SimpleNamespace(target=context["target"], task="fixture"),
        "quick",
        child_id,
        "authority_refused",
    )
    service.conversations.pending.pop(child_id)
    with service.conversations.lock(case_b, actor):
        state = service.conversations.read(case_b, actor)
        service.conversations.append(
            state,
            "run",
            {
                "run_id": child_id,
                "context_revision": state["context_revision"],
                "context": context,
                "attachments": [],
                "authority_sha256": digest(settings["beescan"]),
            },
            "fixture-run",
            actor,
        )
    for index in range(int(os.environ.get("BEEAGENT_CASE_HEADER_LOAD", "0"))):
        case = service.conversations.create({"nonce": service.nonce(actor)}, actor)[
            "case_id"
        ]
        add_terminal_history(case, index)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, daemon=True
    )
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        output = tmp_path / "case-header"
        result = subprocess.run(
            [
                "node",
                str(Path(__file__).with_name("case_header_browser_acceptance.js")),
                module,
                case_a,
                case_b,
                str(output),
                str(storage),
                f"http://127.0.0.1:{port}",
                delete_case,
                delete_upload,
            ],
            text=True,
            capture_output=True,
            timeout=240,
        )
        assert result.returncode == 0, result.stdout + "\n" + result.stderr
        assert json.loads((tmp_path / "case-header.json").read_text())["errors"] == []
    finally:
        service.executor.shutdown(wait=True)
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()


def test_managed_terminal_browser_acceptance(tmp_path, monkeypatch):
    import uvicorn

    module = os.environ.get("BEEAGENT_PLAYWRIGHT_MODULE")
    if not module:
        pytest.skip("BEEAGENT_PLAYWRIGHT_MODULE is required for browser acceptance")
    settings = web_settings(monkeypatch)
    storage = tmp_path / "terminal-browser-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("terminal-browser"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    actor = {"user_id": "alice", "role": "operator"}
    approval = settings["beescan"]["investigation"]["approval"]["transport"]

    def new_case(with_context=False):
        case_id = service.conversations.create(
            {"nonce": service.nonce(actor)}, actor, initial_action="beescan_attach"
        )["case_id"]
        if with_context:
            for key, value in (
                ("target", approval["origin"]),
                ("scope", approval["scope_id"]),
                ("authority", approval["mission_id"]),
            ):
                state = service.conversations.read(case_id, actor)
                service.conversations.execute(
                    "beescan_context",
                    {
                        "case_id": case_id,
                        "revision": str(state["revision"]),
                        "nonce": service.conversations.nonce(
                            actor, case_id, state["revision"]
                        ),
                        "key": key,
                        "value": value,
                    },
                    actor,
                )
        return case_id

    login_case = new_case()
    for _ in range(64):
        new_case()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, daemon=True
    )
    thread.start()
    output = tmp_path / "terminal-browser"
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        result = subprocess.run(
            [
                "node",
                str(Path(__file__).with_name("terminal_browser_acceptance.js")),
                module,
                login_case,
                str(output),
                f"http://127.0.0.1:{port}",
            ],
            text=True,
            capture_output=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + "\n" + result.stderr
        evidence = json.loads((tmp_path / "terminal-browser.json").read_text())
        ls_executions = [
            execution
            for session in service.conversations.read(evidence["case_a"], actor)[
                "terminal_sessions"
            ].values()
            for execution in session["executions"]
            if execution["command"] == "ls"
        ]
        assert len(ls_executions) == 1
        duration_ms = ls_executions[0].get("duration_ms")
        assert type(duration_ms) is int and duration_ms >= 0
        evidence["latency"]["backend_duration_ms"] = duration_ms
        assert all(
            type(evidence["latency"][key]) is int and evidence["latency"][key] >= 0
            for key in (
                "enter_to_result_ms",
                "action_post_ms",
                "terminal_get_ms",
                "backend_duration_ms",
            )
        )
        (tmp_path / "terminal-browser.json").write_text(json.dumps(evidence, indent=2))
        assert evidence["errors"] == []
        assert (tmp_path / "terminal-browser.shell-1.png").is_file()
        assert (tmp_path / "terminal-browser.pwd-graph.png").is_file()
        print(json.dumps({"terminal_browser_evidence": str(output) + ".json"}))
    finally:
        service.executor.shutdown(wait=True)
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
