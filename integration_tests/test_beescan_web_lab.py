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
from urllib.parse import urlsplit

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


def _playwright_core_module():
    configured = os.environ.get("BEEAGENT_PLAYWRIGHT_MODULE")
    module = (
        Path(configured)
        if configured
        else Path(__file__).resolve().parents[1] / "node_modules" / "playwright-core"
    )
    return str(module) if module.is_dir() else None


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
            if args[0]["message"].startswith(
                ("What is CSRF?", "What can BeeScan do?", "Что умеет BeeScan?")
            )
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
                "automatic_hybrid",
                "automatic_navigation_denied",
                "automatic_test_access_available",
                "automatic_test_access_hung",
                "automatic_engagement",
                "automatic_wrong",
                "session_bound",
                "success",
                "login_redirect",
                "http200_login",
                "http200_public",
                "http200_wrong_action",
                "http200_missing_principal",
                "http200_unsupported_form",
                "http200_public_unsupported_form",
                "http200_reflected_username",
                "http200_anonymous_ambiguous_identity",
                "http401_anonymous",
                "http403_anonymous",
                "request_count_unverified",
                "cleanup_unverified",
                "active_context_anonymous_cookie",
                "active_context_anonymous_identity",
                "paragraph_identity",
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

    if scenario == "automatic_hybrid" and not hasattr(os, "memfd_create"):
        pytest.skip("The protected Login POST requires os.memfd_create")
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
    if scenario == "automatic_hybrid":
        profile_now = datetime.now(UTC)
        settings["beescan"]["access_control"] = {
            "profiles": [
                {
                    "kind": "single_session",
                    "profile_id": "fixture-single-session",
                    "origin": probe.origin,
                    "operator_ids": ["alice"],
                    "valid_from": (profile_now - timedelta(minutes=1)).isoformat(),
                    "expires_at": (profile_now + timedelta(minutes=10)).isoformat(),
                    "authorization_reference": "fixture-login-authorization",
                    "verification_authorization_reference": "fixture-verification-authorization",
                    "principal_id": "lab-user",
                    "request_budget": 1,
                    "verification_request_budget": 3,
                    "seconds": 60,
                    "read_only": True,
                    "local_lab": True,
                }
            ]
        }
    config["adaptive"].update(enabled=True, max_steps=16, max_requests=16, max_depth=4)
    from beeagent_module.integrations.beescan import investigation

    monkeypatch.setattr(
        investigation,
        "_ai",
        lambda settings, name, facts, *args, **kwargs: (
            {"intent": "Investigate"} if name == "conversation_intent" else {}
        ),
    )
    original_parse = BaseHTTPRequestHandler.parse_request
    original_send_response = BaseHTTPRequestHandler.send_response
    authenticated_gets = []
    cookie_presence = []
    response_statuses = []

    def record_status(handler, status, message=None):
        response_statuses.append(
            (handler.command, handler.path, status, bool(handler.headers.get("Cookie")))
        )
        return original_send_response(handler, status, message)

    monkeypatch.setattr(BaseHTTPRequestHandler, "send_response", record_status)

    def serve(handler):
        if not original_parse(handler):
            return False
        requests.append((handler.command, handler.path))
        cookie_presence.append(
            (handler.command, handler.path, bool(handler.headers.get("Cookie")))
        )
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
                    else "/account?user=lab-user"
                    if scenario == "http200_reflected_username"
                    else "/my-account?tab=profile&view=account"
                    if scenario == "paragraph_identity"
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
                if scenario == "automatic_hybrid":
                    body = (
                        b'<a href="/my-account">Account</a><a href="/public">Public</a>'
                    )
                elif scenario.startswith("automatic_navigation") or scenario.startswith(
                    "automatic_test_access"
                ):
                    body = (
                        b'<a href="/product?id=fixture">Product</a>'
                        b'<a href="/my-account">Account</a>'
                    )
                else:
                    body = b'<a href="/login">Login</a>'
            elif handler.path == "/my-account" and (
                scenario.startswith("automatic_navigation")
                or scenario.startswith("automatic_test_access")
                or scenario == "automatic_hybrid"
            ):
                if handler.headers.get("Cookie") == "sid=lab-session":
                    body = (
                        b'<main><a href="/logout">Log out</a>'
                        b"<p>Your username is: <strong>lab-user</strong></p>"
                        b"<div>Your API key is: <strong>fixture-key</strong></div>"
                        b'<a href="/account?id=lab-user">Account resource</a></main>'
                    )
                else:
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
                or scenario == "http200_reflected_username"
                and handler.path == "/account?user=lab-user"
                or scenario == "query_redirect"
                and handler.path == "/account?id=synthetic-secret"
                or scenario == "paragraph_identity"
                and handler.path == "/my-account?tab=profile&view=account"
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
                    if scenario == "active_context_anonymous_identity":
                        body = (
                            b"<main><p>Your username is: <strong>lab-user</strong></p>"
                            b"<div>Your API key is: <strong>fixture-key</strong></div>"
                            b'<a href="/logout">Log out</a></main>'
                        )
                    elif scenario in {"http401_anonymous", "http403_anonymous"}:
                        body = (
                            b"Unauthorized"
                            if scenario == "http401_anonymous"
                            else b"Forbidden"
                        )
                    elif scenario in {
                        "http200_login",
                        "http200_missing_principal",
                    }:
                        body = (
                            b'<form method="post" action="/session">'
                            b'<input name="username" type="text">'
                            b'<input name="password" type="password">'
                            + (
                                b'<input name="anonymous_csrf" type="hidden" '
                                b'value="anonymous-csrf">'
                                if scenario == "http200_login"
                                else b'<input name="csrf" type="hidden" '
                                b'value="lab-csrf">'
                            )
                            + b'<input type="submit" value="Sign in"></form>'
                        )
                    elif scenario == "http200_wrong_action":
                        body = (
                            b'<form method="post" action="/other">'
                            b'<input name="username">'
                            b'<input name="password" type="password"></form>'
                        )
                    elif scenario == "http200_public":
                        body = b"Public account overview"
                    elif scenario == "http200_unsupported_form":
                        body = (
                            b'<form method="post" action="/search">'
                            b'<input name="query"></form>'
                        )
                    elif scenario == "http200_public_unsupported_form":
                        body = (
                            b'<form method="post" action="/search">'
                            b'<input name="query"></form>'
                            b'<input name="account_id" value="lab-user">'
                        )
                    elif scenario == "http200_anonymous_ambiguous_identity":
                        body = (
                            b'<form method="post" action="/session">'
                            b'<input name="username" type="text">'
                            b'<input name="password" type="password">'
                            b'<input name="csrf" type="hidden" value="lab-csrf">'
                            b'<input type="submit" value="Sign in"></form>'
                            b'<div data-beescan-principal-id="lab-user" '
                            b'data-beescan-role="operator"></div>'
                            b'<input name="account_id" value="lab-user">'
                        )
                    elif (
                        scenario == "http200_reflected_username"
                        or scenario == "paragraph_identity"
                    ):
                        body = (
                            b'<a href="/logout">Log out</a>'
                            b"<p>Your username is: <strong>lab-user</strong></p>"
                        )
                    else:
                        body = b"Unauthorized"
                elif scenario == "active_context_anonymous_identity":
                    body = (
                        b'<a href="/logout">Log out</a>'
                        b"<p>Your username is: <strong>lab-user</strong></p>"
                        b"<p>Your API key is: <strong>fixture-key</strong></p>"
                    )
                elif scenario == "https_unverified":
                    body = b"Authenticated"
                elif scenario == "http200_public":
                    body = b"Public account overview"
                elif scenario == "http200_public_unsupported_form":
                    body = (
                        b'<div data-beescan-principal-id="lab-user" '
                        b'data-beescan-role="operator"></div>'
                    )
                elif (
                    scenario == "http200_reflected_username"
                    or scenario == "paragraph_identity"
                ):
                    body = (
                        b'<a href="/logout">Log out</a>'
                        b"<p>Your username is: <strong>lab-user</strong></p>"
                    )
                elif scenario == "automatic" or scenario in {
                    "automatic_new",
                    "automatic_navigation",
                    "automatic_hybrid",
                    "automatic_engagement",
                }:
                    body = (
                        b'<a href="/logout">Log out</a>'
                        b'<div data-beescan-principal-id="lab-user" '
                        b'data-beescan-role="operator"></div>'
                    )
                elif scenario.startswith("http200_"):
                    if scenario == "http200_anonymous_ambiguous_identity":
                        body = (
                            b'<a href="/logout">Log out</a>'
                            b'<div data-beescan-principal-id="lab-user" '
                            b'data-beescan-role="operator"></div>'
                        )
                    elif scenario in {
                        "http200_public_unsupported_form",
                        "active_context_anonymous_identity",
                    }:
                        body = (
                            b'<div data-beescan-principal-id="lab-user" '
                            b'data-beescan-role="operator"></div>'
                        )
                    elif scenario == "http200_missing_principal":
                        body = b'<input name="account_id" value="other-user">'
                    else:
                        body = (
                            b'<a href="/logout">Log out</a>'
                            if scenario
                            in {
                                "http200_login",
                                "http200_wrong_action",
                                "http200_unsupported_form",
                            }
                            else b""
                        ) + (
                            b'<div data-beescan-principal-id="lab-user" '
                            b'data-beescan-role="operator"></div>'
                        )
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
            status = (
                403 if body == b"Forbidden" else 401 if body == b"Unauthorized" else 200
            )
            handler.send_response(status)
            handler.send_header(
                "Content-Type",
                "application/json"
                if handler.path.startswith("/account")
                and status == 200
                and scenario != "https_unverified"
                and scenario != "active_context_anonymous_identity"
                and scenario
                not in {
                    "automatic",
                    "automatic_new",
                    "automatic_navigation",
                    "automatic_hybrid",
                    "automatic_engagement",
                }
                and not scenario.startswith("http200_")
                else "text/html",
            )
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
            return False
        handler.send_error(405)
        return False

    monkeypatch.setattr(BaseHTTPRequestHandler, "parse_request", serve)
    capture_dns_checks = {}
    if scenario.startswith("automatic_test_access"):
        import inspect

        from beeagent_module.integrations.beescan import http_runner

        original_resolve_addresses = http_runner.resolve_addresses

        def resolve_capture_addresses(origin):
            current_frame = inspect.currentframe()
            frame = current_frame.f_back if current_frame is not None else None
            while frame is not None and frame.f_code.co_name != "capture":
                frame = frame.f_back
            selected = frame.f_locals.get("selected") if frame is not None else None
            if selected is not None:
                count = capture_dns_checks.get(selected.child_run_id, 0) + 1
                capture_dns_checks[selected.child_run_id] = count
                if (
                    scenario == "automatic_test_access_hung"
                    and selected.stage == "resource"
                    and selected.relative_url == "/login"
                ):
                    raise TimeoutError("dns_resolution_timeout")
            return original_resolve_addresses(origin)

        monkeypatch.setattr(http_runner, "resolve_addresses", resolve_capture_addresses)
    storage = root / "bootstrap-web-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("bootstrap-lab"), storage)
    service = app.state.beeagent_adapter.beescan
    login_failures = []
    from beeagent_module.integrations.beescan import login_bootstrap

    execute_automatic_login = login_bootstrap.execute_automatic_login

    def capture_login_failure(*args, **kwargs):
        try:
            return execute_automatic_login(*args, **kwargs)
        except Exception as failure:
            reason = str(failure)
            import traceback

            failure_frame = traceback.extract_tb(failure.__traceback__)[-1]
            login_failures.append(
                {
                    "type": type(failure).__name__,
                    "location": (
                        Path(failure_frame.filename).name,
                        failure_frame.name,
                        failure_frame.lineno,
                    ),
                    "reason": (
                        reason
                        if re.fullmatch(r"[a-z_]{1,80}", reason)
                        else "unclassified"
                    ),
                }
            )
            raise

    monkeypatch.setattr(
        login_bootstrap, "execute_automatic_login", capture_login_failure
    )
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
        if scenario.startswith("automatic_test_access"):
            response = execute(
                client,
                headers,
                {
                    **arguments(service, actor, case_id),
                    "task": "Assess the lab.",
                    "mode": "standard",
                    "confirmation": "INVESTIGATE",
                },
                "beescan_investigate",
            )
            assert response.json()["ok"], response.text
            service.executor.submit(lambda: None).result(timeout=120)
            state = service.conversations.read(case_id, actor)
            run_id = state["runs"][-1]["run_id"]
            status = service.inspect(run_id, actor)
            if scenario == "automatic_test_access_hung":
                assert status["status"] == "TIMEOUT"
                assert status["request_count"] == 2
                assert status["request_count_exact"] is False
                assert requests == [("GET", "/"), ("GET", "/my-account")]
                assert case_id not in service.conversations.login_forms
            else:
                assert response_statuses[:3] == [
                    ("GET", "/", 200, False),
                    ("GET", "/my-account", 302, False),
                    ("GET", "/login", 200, False),
                ]
                guidance = service.conversations.view(case_id, actor)["access_guidance"]
                assert guidance["status"] == "access_required_login_form_observed"
                assert guidance["login_form_observed"] is True
                assert case_id in service.conversations.login_forms
                from beeagent_module.interfaces.ui.conversation import workspace

                menu = workspace(service, {"run_id": case_id}, actor)["layout"][0][
                    "composer"
                ]["menu"]["items"]
                assert any(item["id"] == "access" for item in menu)
                assert list(capture_dns_checks.values()) == [1, 1, 1]
            service.executor.shutdown(wait=True)
            return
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
        prior_form_binding = None
        if scenario == "automatic_hybrid":
            response = execute(
                client,
                headers,
                {
                    **arguments(service, actor, case_id),
                    "task": "Assess the lab.",
                    "mode": "standard",
                    "confirmation": "INVESTIGATE",
                },
                "beescan_investigate",
            )
            assert response.json()["ok"], response.text
            service.executor.submit(lambda: None).result(timeout=120)
            state = service.conversations.read(case_id, actor)
            discovery_run = state["runs"][-1]["run_id"]
            guidance = service.conversations.view(case_id, actor)["access_guidance"]
            assert guidance["source_run_id"] == discovery_run
            assert guidance["status"] == "access_required_login_form_observed"
            original_form = service.conversations.login_forms[case_id]
            prior_form_binding = (
                original_form["source"],
                original_form["source_sha256"],
            )
            from beeagent_module.interfaces.ui.conversation import workspace

            menu = workspace(service, {"run_id": case_id}, actor)["layout"][0][
                "composer"
            ]["menu"]["items"]
            access_action = next(
                item["action"] for item in menu if item["id"] == "access"
            )
            assert access_action["label"] == "Save and continue"
            assert [field["name"] for field in access_action["fields"]] == [
                "principal",
                "username",
                "password",
            ]
            assert access_action["fields"][0]["required"] is False
            assert all(field["required"] for field in access_action["fields"][1:])
            assert not any(item["id"] == "login" for item in menu)
            access = execute(
                client,
                headers,
                {
                    **access_action["args"],
                    "principal": "lab-user",
                    "username": "lab-user",
                    "password": supplied_password,
                },
                "beescan_access",
            )
            assert access.json()["ok"], access.text
            assert access.json()["data"]["continued"] is False
            assert access.json()["data"]["login_verification_started"] is True
            assert supplied_password not in access.text
        else:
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
        if scenario == "automatic_hybrid":
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                state = service.conversations.read(case_id, actor)
                if len(state["runs"]) >= 2 and state["context"].get("cookie"):
                    break
                if any(
                    item.get("type") == "login_outcome"
                    and item.get("diagnostic", {})
                    .get("login_outcome", {})
                    .get("status")
                    not in {None, "login_verification_running"}
                    for item in state["messages"]
                ):
                    break
                time.sleep(0.05)
            state = service.conversations.read(case_id, actor)
            if len(state["runs"]) < 2 or not state["context"].get("cookie"):
                safe_outcomes = [
                    {
                        "type": item.get("type"),
                        "status": (
                            item.get("diagnostic", {})
                            .get("login_outcome", {})
                            .get("status")
                        ),
                        "reason": (
                            item.get("diagnostic", {})
                            .get("login_outcome", {})
                            .get("reason")
                        ),
                    }
                    for item in state["messages"]
                    if item.get("type") == "login_outcome"
                ]
                pytest.fail(
                    "confirmed Login continuation did not finish: "
                    + repr(
                        {
                            "run_count": len(state["runs"]),
                            "context_keys": sorted(state["context"]),
                            "requests": [
                                (method, path, cookie)
                                for (method, path), (_, _, _, cookie) in zip(
                                    requests, response_statuses
                                )
                            ],
                            "outcomes": safe_outcomes,
                            "login_failures": login_failures,
                        }
                    )
                )
        else:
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
            "automatic_hybrid",
            "automatic_engagement",
            "automatic_https",
        }:
            assert len(state["runs"]) == 1
            assert not state["context"].get("cookie")
            if scenario == "active_context_anonymous_identity":
                outcome = next(
                    item["diagnostic"]["login_outcome"]
                    for item in state["messages"]
                    if item.get("type") == "login_outcome"
                    and "login_outcome" in item.get("diagnostic", {})
                )
                assert outcome["status"] == "login_session_unconfirmed"
                assert outcome["session_reason"] == "anonymous_private_data_exposed"
                assert not state["context"].get("profile")
                assert ("GET", "/account", False) in cookie_presence
                assert ("GET", "/account", True) in cookie_presence
                assert ("POST", "/session", 302, False) in response_statuses
                session_pointer = next(
                    item["diagnostic"]["login_session_artifact"]
                    for item in state["messages"]
                    if item.get("type") == "login_outcome"
                    and "login_session_artifact" in item.get("diagnostic", {})
                )
                session_record = json.loads(
                    (
                        storage
                        / "runs"
                        / case_id
                        / "module-beescan"
                        / session_pointer["artifact"]
                    ).read_text()
                )["diagnostic"]
                assert session_record["request_count"] == 3
                assert session_record["request_count_verified"] is True
                assert session_record["anonymous_request"]["status_code"] == 200
                assert ("GET", "/account", 200, False) in response_statuses
                assert ("GET", "/account", 200, True) in response_statuses
                assert session_record["anonymous_request"]["cookie_sent"] is False
                assert (
                    session_record["anonymous_request"]["authentication_sent"] is False
                )
                assert session_record["anonymous_request"][
                    "discovered_private_fields"
                ] == ["api_key"]
                assert session_record["authenticated_request"]["cookie_sent"] is True
                assert (
                    session_record["authenticated_request"]["authentication_sent"]
                    is True
                )
                assert "fixture-key" not in json.dumps(session_record)
                assert "fixture-key" not in caplog.text
                assert all(
                    b"fixture-key" not in path.read_bytes()
                    for path in storage.rglob("*")
                    if path.is_file()
                )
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
                assert any("login_post_rejected" in item for item in messages)
                assert any("HTTP status: 403" in item for item in messages)
                assert all(
                    "login_execution_unavailable" not in item for item in messages
                )
            service.executor.shutdown(wait=True)
            return
        assert len(state["runs"]) == 2, [
            {
                "type": item.get("type"),
                "status": item.get("diagnostic", {})
                .get("login_outcome", {})
                .get("status"),
                "reason": item.get("diagnostic", {})
                .get("login_outcome", {})
                .get("reason"),
                "session_reason": item.get("diagnostic", {})
                .get("login_outcome", {})
                .get("session_reason"),
            }
            for item in state["messages"]
            if item.get("type") == "login_outcome"
        ]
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
        if scenario == "automatic_hybrid":
            assert "/account" in authenticated_gets
        else:
            assert "/" in authenticated_gets and "/login" in authenticated_gets
        authenticated_run = service.inspect(state["runs"][-1]["run_id"], actor)
        assert authenticated_run["run_id"] == state["runs"][-1]["run_id"]
        assert authenticated_run["status"] not in {"QUEUED", "RUNNING", "ERROR"}
        if scenario == "automatic_hybrid":
            assert authenticated_run["status"] in {
                "PARTIAL",
                "INCONCLUSIVE",
                "COMPLETED",
                "CANDIDATE",
                "NO_MATCH",
            }
            assert "/account" in authenticated_gets
            assert ("GET", "/account", False) in cookie_presence
            assert ("GET", "/account", True) in cookie_presence
            assert state["context"].get("profile") == "fixture-single-session"
            assert not any(
                value in caplog.text for value in ("fixture-key", "lab-password")
            )
            assert all(
                b"fixture-key" not in path.read_bytes()
                and b"lab-password" not in path.read_bytes()
                for path in storage.rglob("*")
                if path.is_file()
            )
            assert "fixture-key" not in json.dumps(
                workspace(service, {"run_id": case_id}, actor)
            )
            service.executor.shutdown(wait=True)
            return
        else:
            assert authenticated_run["evidence_refs"]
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
        prior_run_ids = [run["run_id"] for run in state["runs"]]
        prior_form = service.conversations.login_forms.get(case_id)
        if prior_form is not None:
            prior_form_binding = (prior_form["source"], prior_form["source_sha256"])
        elif scenario != "automatic_hybrid":
            pytest.fail("successful Login did not retain its prior form provenance")
        assert prior_form_binding is not None
        restarted = build_beeui_app(
            settings, logging.getLogger("automatic-restart"), storage
        )
        restarted_service = restarted.state.beeagent_adapter.beescan
        restarted_service.reload_settings = lambda: deepcopy(settings)
        restored_view = restarted_service.conversations.view(case_id, actor)
        assert not restarted_service.conversations.login_forms
        assert not restarted_service.conversations.pending_logins
        assert restored_view["session_states"] == {
            "bearer": False,
            "cookie": False,
            "credentials": "session_unavailable",
            "credentials_principal": "lab-user",
        }
        assert [run["run_id"] for run in restored_view["runs"]] == prior_run_ids
        restarted_client, restarted_headers = authenticated(restarted)
        cleared = execute(
            restarted_client,
            restarted_headers,
            {
                **arguments(restarted_service, actor, case_id),
                "principal": "lab-user",
                "profile": "",
                "kind": "none",
                "secret": "",
                "username": "",
                "password": "",
            },
            "beescan_access",
        )
        assert cleared.json()["ok"], cleared.text
        assert not restarted_service.conversations.read(case_id, actor)["context"].get(
            "cookie"
        )
        rediscovery_payload = {
            **arguments(restarted_service, actor, case_id),
            "task": "Rediscover the approved target after process restart",
            "mode": "standard",
            "confirmation": "INVESTIGATE",
        }
        rediscovered = execute(
            restarted_client,
            restarted_headers,
            rediscovery_payload,
            "beescan_investigate",
        )
        assert rediscovered.json()["ok"], rediscovered.text
        restarted_service.executor.submit(lambda: None).result(timeout=90)
        fresh_state = restarted_service.conversations.read(case_id, actor)
        fresh_form = restarted_service.conversations.login_forms[case_id]
        assert fresh_state["case_id"] == case_id
        assert [
            run["run_id"] for run in fresh_state["runs"][: len(prior_run_ids)]
        ] == prior_run_ids
        assert fresh_form["source"] != prior_form_binding[0]
        assert fresh_form["source_sha256"] != prior_form_binding[1]
        assert fresh_form["expires"] > time.monotonic()
        menu = workspace(restarted_service, {"run_id": case_id}, actor)["layout"][0][
            "composer"
        ]["menu"]["items"]
        access = next(item["action"] for item in menu if item["id"] == "access")
        guidance = restarted_service.conversations.view(case_id, actor).get(
            "access_guidance"
        )
        should_continue = (
            guidance and guidance.get("status") == "access_required_login_form_observed"
        )
        assert access["label"] == (
            "Save and continue" if should_continue else "Save access"
        )
        if should_continue:
            assert access["args"]["source_run_id"] == fresh_state["runs"][-1]["run_id"]
        else:
            assert "source_run_id" not in access["args"]
        kind_field = next(
            (item for item in access["fields"] if item["name"] == "kind"), None
        )
        if should_continue:
            assert kind_field is None, access["fields"]
            assert all(
                item["required"]
                for item in access["fields"]
                if item["name"] in {"username", "password"}
            )
        else:
            assert kind_field is not None, access["fields"]
            assert kind_field["value"] == "none"
        assert all(
            not item.get("value")
            for item in access["fields"]
            if item["name"] in {"username", "password"}
        )
        assert requests.count(("POST", "/session")) == 1
        restarted_service.executor.shutdown(wait=True)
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
                "identity_paths": [
                    "/my-account" if scenario == "paragraph_identity" else "/account"
                ],
                "valid_from": (now - timedelta(minutes=1)).isoformat(),
                "expires_at": (now + timedelta(minutes=10)).isoformat(),
                "request_budget": 3
                if scenario.startswith("https_")
                or scenario in {"budget_three", "active_context_anonymous_identity"}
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
    from beeagent_module.integrations.beescan import access_discovery, login_bootstrap

    if scenario == "http200_anonymous_ambiguous_identity":
        original_observe = access_discovery.observe
        observe_calls = 0

        def observe_ambiguous_anonymous(*args, **kwargs):
            nonlocal observe_calls
            observe_calls += 1
            if observe_calls == 2:
                raise ValueError("synthetic_anonymous_identity_ambiguous")
            return original_observe(*args, **kwargs)

        monkeypatch.setattr(access_discovery, "observe", observe_ambiguous_anonymous)

    if scenario == "request_count_unverified":
        original_provider = login_bootstrap.run_detection_provider
        provider_calls = 0

        def provider_without_verified_count(*args, **kwargs):
            nonlocal provider_calls
            provider_calls += 1
            if provider_calls == 2:
                kwargs["on_attempt"] = lambda value: None
            return original_provider(*args, **kwargs)

        monkeypatch.setattr(
            login_bootstrap,
            "run_detection_provider",
            provider_without_verified_count,
        )
    elif scenario == "cleanup_unverified":
        original_close = login_bootstrap.ManagedEgress.close

        def close_without_verified_cleanup(egress):
            original_close(egress)
            egress.evidence["cleanup_verified"] = False

        monkeypatch.setattr(
            login_bootstrap.ManagedEgress,
            "close",
            close_without_verified_cleanup,
        )

    parsed_anonymous_forms = []
    original_form_result = access_discovery.observed_login_form_result

    def record_form_result(body):
        result = original_form_result(body)
        parsed_anonymous_forms.append(result[1])
        return result

    monkeypatch.setattr(
        access_discovery, "observed_login_form_result", record_form_result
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
        "identity_path": ""
        if scenario.startswith("https_")
        or scenario
        in {"paragraph_identity", "query_redirect", "http200_reflected_username"}
        else "/account",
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
    if scenario.startswith("active_context_anonymous_"):
        from beeagent_module.integrations.beescan.conversation import active_session

        active_session_reads = []
        session_token = active_session.set(
            lambda policy: (
                active_session_reads.append(True) or ("cookie", "sid=lab-session")
            )
        )
        try:
            login = execute(client, headers, payload, action["action_id"])
        finally:
            active_session.reset(session_token)
        assert not active_session_reads, active_session_reads
    else:
        login = execute(client, headers, payload, action["action_id"])
    service.executor.submit(lambda: None).result(timeout=90)
    if scenario in {"http401_anonymous", "http403_anonymous"}:
        expected_control_status = 401 if scenario == "http401_anonymous" else 403
        assert (
            "GET",
            "/account",
            expected_control_status,
            False,
        ) in response_statuses
        assert ("GET", "/account", 200, True) in response_statuses
    if scenario in {
        "expired",
        "authority",
        "disabled",
        "wrong_password",
        "https_wrong_identity",
        "https_unverified",
        "https_unapproved_redirect",
        "https_external_redirect",
        "https_no_approval",
        "http200_public",
        "http200_missing_principal",
        "http200_public_unsupported_form",
        "http200_anonymous_ambiguous_identity",
        "wrong_redirect",
        "paragraph_identity",
        "active_context_anonymous_identity",
        "request_count_unverified",
        "cleanup_unverified",
    }:
        assert not login.json()["ok"], {
            "response": login.json(),
            "requests": requests,
            "cookie_presence": cookie_presence,
        }
        posts = [(method, path) for method, path in requests if method == "POST"]
        assert len(posts) == (
            1
            if scenario
            in {
                "wrong_password",
                "https_wrong_identity",
                "https_unverified",
                "https_unapproved_redirect",
                "https_external_redirect",
                "http200_public",
                "http200_missing_principal",
                "http200_public_unsupported_form",
                "http200_reflected_username",
                "http200_anonymous_ambiguous_identity",
                "wrong_redirect",
                "paragraph_identity",
                "active_context_anonymous_identity",
                "request_count_unverified",
                "cleanup_unverified",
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
        if scenario in {"request_count_unverified", "cleanup_unverified"}:
            assert len(posts) == 1
            assert len(service.conversations.read(case_id, actor)["runs"]) == 1
            if scenario == "request_count_unverified":
                diagnostic = json.loads(
                    next(
                        (storage / "runs" / case_id / "module-beescan").glob(
                            "login-session-*.json"
                        )
                    ).read_text()
                )["diagnostic"]
                assert diagnostic["reason"] == "request_count_unverified"
                assert diagnostic["request_count_verified"] is False
            else:
                assert not list(
                    (storage / "runs" / case_id / "module-beescan").glob(
                        "login-session-*.json"
                    )
                )
        if scenario in {
            "http200_public",
            "http200_wrong_action",
            "http200_missing_principal",
            "http200_unsupported_form",
            "http200_public_unsupported_form",
            "http200_anonymous_ambiguous_identity",
            "wrong_redirect",
            "paragraph_identity",
            "active_context_anonymous_identity",
        }:
            refused_identity_path = (
                "/my-account?tab=profile&view=account"
                if scenario == "paragraph_identity"
                else "/account"
            )
            post_index = requests.index(("POST", "/session"))
            if scenario.startswith("active_context_anonymous_"):
                assert cookie_presence[post_index + 1 : post_index + 3] == [
                    ("GET", "/account", False),
                    ("GET", "/account", True),
                ]
            if scenario.startswith("http200_"):
                assert post_index == 5
                assert len(requests) == 8
            assert requests[post_index:] == [
                ("POST", "/session"),
                ("GET", refused_identity_path),
                ("GET", refused_identity_path),
            ]
            session_evidence = list(
                (storage / "runs" / case_id / "module-beescan").glob(
                    "login-session-*.json"
                )
            )
            assert len(session_evidence) == 1, login.text
            from beeagent_module.integrations.beescan.review_source import (
                AssessmentSnapshot,
            )

            snapshot = AssessmentSnapshot(storage)
            source_record = snapshot.json(expected_source[0], "source.json")
            source_owner = snapshot.json(expected_source[0], "web_owner.json")[
                "binding"
            ]
            assert source_owner["run_id"] == expected_source[0]
            assert source_owner["case_id"] == source_record["parent_run_id"]
            assert source_owner["parent_case_id"] == case_id
            record = json.loads(session_evidence[0].read_text())
            result = deepcopy(record["diagnostic"])
            anonymous_form_diagnostic = result.pop(
                "anonymous_login_form_diagnostic", None
            )
            differential = {
                key: result.pop(key)
                for key in (
                    "anonymous_identity_visible_in_response",
                    "authenticated_session_proven",
                    "anonymous_data_status",
                    "anonymous_request",
                    "authenticated_request",
                    "response_comparison",
                )
            }
            assert result == {
                "case_id": case_id,
                "source_run_id": expected_source[0],
                "source_sha256": expected_source[1],
                "login_source_path": "/login",
                "anonymous_status_code": 302 if scenario == "wrong_redirect" else 200,
                "anonymous_redirect_matches_login": False,
                "anonymous_login_form_detected": scenario
                in {
                    "http200_anonymous_ambiguous_identity",
                    "http200_missing_principal",
                    "http200_wrong_action",
                },
                "anonymous_login_form_structure_matches": (
                    scenario
                    in {
                        "http200_missing_principal",
                        "http200_anonymous_ambiguous_identity",
                        "http200_wrong_action",
                    }
                ),
                "anonymous_login_form_action_matches": scenario
                in {
                    "http200_missing_principal",
                    "http200_anonymous_ambiguous_identity",
                },
                "anonymous_login_form_parse_result": (
                    "not_checked"
                    if scenario == "wrong_redirect"
                    else "form_absent"
                    if scenario == "http200_public"
                    else "registered"
                    if scenario
                    in {
                        "http200_missing_principal",
                        "http200_anonymous_ambiguous_identity",
                        "http200_wrong_action",
                    }
                    else "unsupported_structure"
                    if scenario
                    in {"http200_public_unsupported_form", "http200_unsupported_form"}
                    else "form_absent"
                ),
                "anonymous_identity_confirmed": scenario
                in {"active_context_anonymous_identity", "paragraph_identity"}
                or scenario == "http200_public_unsupported_form",
                "identity_path": "/my-account"
                if scenario == "paragraph_identity"
                else "/account",
                "login_redirect_path": "/my-account"
                if scenario == "paragraph_identity"
                else "/account",
                "anonymous_page_type": (
                    "unrecognized_200"
                    if scenario
                    in {
                        "http200_public",
                        "http200_wrong_action",
                        "http200_unsupported_form",
                        "http200_public_unsupported_form",
                        "active_context_anonymous_identity",
                        "paragraph_identity",
                        "http200_anonymous_ambiguous_identity",
                    }
                    else "login_challenge"
                    if scenario == "http200_missing_principal"
                    else "unconfirmed"
                ),
                "login_post_status_code": 302,
                "request_count": 3,
                "authenticated_status_code": 200,
                "authenticated_body_present": True,
                "authenticated_identity_confirmed": scenario
                in {
                    "active_context_anonymous_identity",
                    "http200_anonymous_ambiguous_identity",
                    "http200_wrong_action",
                    "http200_unsupported_form",
                    "http200_public_unsupported_form",
                    "paragraph_identity",
                    "wrong_redirect",
                },
                "request_count_verified": True,
                "authenticated_session_status": "CONFIRMED"
                if scenario
                in {
                    "http200_wrong_action",
                    "http200_unsupported_form",
                    "wrong_redirect",
                }
                else "UNCONFIRMED",
                "anonymous_access_restriction": (
                    "IDENTITY_OBSERVED"
                    if scenario == "active_context_anonymous_identity"
                    else "AMBIGUOUS"
                    if scenario == "http200_anonymous_ambiguous_identity"
                    else "CONFIRMED"
                    if scenario == "http200_missing_principal"
                    else "UNVERIFIED"
                ),
                "reason": (
                    "authenticated_principal_unconfirmed"
                    if scenario
                    in {
                        "http200_public",
                        "http200_missing_principal",
                    }
                    else "anonymous_identity_ambiguous"
                    if scenario == "http200_anonymous_ambiguous_identity"
                    else "anonymous_private_data_exposed"
                    if scenario == "active_context_anonymous_identity"
                    else "anonymous_identity_observed"
                    if scenario
                    in {"http200_public_unsupported_form", "paragraph_identity"}
                    else "anonymous_response_unconfirmed"
                    if scenario == "wrong_redirect"
                    else "anonymous_access_unconfirmed"
                ),
            }
            assert differential["anonymous_request"]["cookie_sent"] is False
            assert differential["authenticated_request"]["cookie_sent"] is True
            assert differential["anonymous_request"]["authentication_sent"] is False
            assert differential["authenticated_request"]["authentication_sent"] is True
            expected_diag_path = (
                "/my-account" if scenario == "paragraph_identity" else "/account"
            )
            assert (
                differential["anonymous_request"]["request_path"] == expected_diag_path
            )
            assert (
                differential["authenticated_request"]["request_path"]
                == expected_diag_path
            )
            assert (
                differential["anonymous_request"]["status_code"]
                == result["anonymous_status_code"]
            )
            assert (
                differential["authenticated_request"]["status_code"]
                == result["authenticated_status_code"]
            )
            assert differential["authenticated_session_proven"] is (
                result["authenticated_session_status"] == "CONFIRMED"
            )
            assert differential["response_comparison"] in {
                "MATCH",
                "DIFFERENT",
                "INCOMPLETE",
            }
            for observation in (
                differential["anonymous_request"],
                differential["authenticated_request"],
            ):
                fingerprint = observation["response_fingerprint"]
                assert fingerprint is None or re.fullmatch(r"[0-9a-f]{64}", fingerprint)
            assert differential["anonymous_data_status"] == (
                "EXPOSURE_CANDIDATE"
                if scenario == "active_context_anonymous_identity"
                else "IDENTITY_VISIBLE"
                if scenario in {"http200_public_unsupported_form", "paragraph_identity"}
                else "NOT_OBSERVED"
            )
            if scenario == "active_context_anonymous_identity":
                assert differential["anonymous_request"][
                    "discovered_private_fields"
                ] == ["api_key"]
                assert differential["anonymous_request"]["container_types"] == [
                    "div",
                    "main",
                ]
                assert (
                    differential["anonymous_request"]["private_field_owner_matches"]
                    is True
                )
            assert "fixture-key" not in json.dumps(record["diagnostic"])
            assert differential["anonymous_identity_visible_in_response"] is (
                scenario
                in {
                    "active_context_anonymous_identity",
                    "http200_public_unsupported_form",
                    "paragraph_identity",
                }
            )
            assert "lab-password" not in json.dumps(record["diagnostic"])
            assert "sid=lab-session" not in json.dumps(record["diagnostic"])
            if scenario in {
                "http200_unsupported_form",
                "http200_public_unsupported_form",
            }:
                assert anonymous_form_diagnostic == {
                    "form_count": 1,
                    "form_count_truncated": False,
                    "forms": [
                        {
                            "method": "post",
                            "method_matches": True,
                            "action_same_origin": True,
                            "action_path_matches": False,
                            "action_query_present": False,
                            "action_fragment_present": False,
                            "field_structure_matches": False,
                            "input_types": {"text": 1},
                            "unsupported_input_types": [],
                            "invalid_names": 0,
                            "disabled_fields": 0,
                            "malformed_attributes": False,
                            "password_field_count": 0,
                            "username_field_count": 1,
                        }
                    ],
                }
            else:
                assert anonymous_form_diagnostic is None
            assert re.fullmatch(r"[0-9a-f]{64}", record["signature"])
            request_snapshot = list(requests)
            view = service.conversations.view(case_id, actor)
            refused_login = next(
                item for item in view["messages"] if item.get("type") == "login_outcome"
            )
            projected = refused_login["login_session_diagnostic"]
            assert projected["diagnostic_verified"] is True, projected
            assert projected["reason"] == result["reason"]
            assert projected["login_source_path"] == "/login"
            assert projected["identity_path"] == (
                "/my-account" if scenario == "paragraph_identity" else "/account"
            )
            assert "source_sha256" not in json.dumps(view)
            from beeagent_module.interfaces.ui.conversation import (
                presentation as present_conversation,
            )

            login_card = next(
                item
                for item in present_conversation(view, "en")["messages"]
                if item.get("name") == "Login"
            )
            assert login_card["details_label"] == "Verified Login diagnostic"
            assert "Reason: " + result["reason"] in login_card["details"]
            assert "Anonymous Login form parser result:" in login_card["details"]
            assert "lab-password" not in json.dumps(view) + json.dumps(login_card)
            assert "sid=controlled" not in json.dumps(view) + json.dumps(login_card)
            assert requests == request_snapshot
            from beeagent_module.integrations.beescan.login_bootstrap import (
                _read_login_session_diagnostic,
            )

            assert (
                _read_login_session_diagnostic(
                    record, settings, case_id, *expected_source
                )
                == record["diagnostic"]
            )
            original = session_evidence[0].read_bytes()
            record["diagnostic"]["reason"] = "authenticated_body_missing"
            session_evidence[0].write_text(json.dumps(record))
            with pytest.raises(PermissionError, match="login_diagnostic_invalid"):
                _read_login_session_diagnostic(
                    record, settings, case_id, *expected_source
                )
            session_evidence[0].write_bytes(original)
            restarted = build_beeui_app(
                settings, logging.getLogger("bootstrap-restart"), storage
            )
            assert (
                _read_login_session_diagnostic(
                    json.loads(session_evidence[0].read_text()),
                    settings,
                    case_id,
                    *expected_source,
                )
                == json.loads(session_evidence[0].read_text())["diagnostic"]
            )
            restarted.state.beeagent_adapter.beescan.executor.shutdown(wait=True)
        elif scenario in {"expired", "authority", "disabled", "https_no_approval"}:
            assert not evidence
            if scenario == "expired":
                previous_runs = [
                    item["run_id"]
                    for item in service.conversations.read(case_id, actor)["runs"]
                ]
                before_rediscovery = len(requests)
                rediscovered = execute(
                    client,
                    headers,
                    {
                        **arguments(service, actor, case_id),
                        "task": (
                            "Rediscover the approved target after Login form expiry"
                        ),
                        "mode": "standard",
                        "confirmation": "INVESTIGATE",
                    },
                    "beescan_investigate",
                )
                assert rediscovered.json()["ok"], rediscovered.text
                service.executor.submit(lambda: None).result(timeout=90)
                refreshed_state = service.conversations.read(case_id, actor)
                refreshed_form = service.conversations.login_forms[case_id]
                assert refreshed_state["case_id"] == case_id
                assert [
                    item["run_id"]
                    for item in refreshed_state["runs"][: len(previous_runs)]
                ] == previous_runs
                assert refreshed_form["source"] != source_binding["source"]
                assert (
                    refreshed_form["source_sha256"] != source_binding["source_sha256"]
                )
                assert refreshed_form["expires"] > time.monotonic()
                menu = workspace(service, {"run_id": case_id}, actor)["layout"][0][
                    "composer"
                ]["menu"]["items"]
                access = next(item["action"] for item in menu if item["id"] == "access")
                assert access["label"] == "Save access"
                login = next(item["action"] for item in menu if item["id"] == "login")
                assert login["action_id"] == "beescan_login"
                assert all(
                    item["required"]
                    for item in login["fields"]
                    if item["name"] in {"username", "password"}
                )
                assert all(
                    not item.get("value")
                    for item in login["fields"]
                    if item["name"] in {"username", "password"}
                )
                assert requests.count(("POST", "/session")) == 0
                assert len(requests) > before_rediscovery
                print(
                    json.dumps(
                        {
                            "scenario": "expired_form_recovery",
                            "case_id": case_id,
                            "request_count": len(requests),
                            "login_post_count": requests.count(("POST", "/session")),
                        }
                    )
                )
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
        if scenario == "wrong_password":
            assert case_id not in service.conversations.login_forms
            assert case_id not in service.conversations.active_logins
            assert case_id not in service.conversations.pending_logins
            deleted = execute(
                client,
                headers,
                {
                    "case_id": case_id,
                    "nonce": service.management_nonce(case_id, actor),
                    "confirmation": "DELETE",
                },
                "beescan_delete",
            ).json()
            assert deleted["ok"] and deleted["data"]["deleted"] is True, deleted
            assert not (storage / "runs" / case_id).exists()
        service.executor.shutdown(wait=True)
        return
    assert login.json()["ok"], login.text
    if scenario == "http200_unsupported_form":
        assert "unsupported_structure" in parsed_anonymous_forms
    if scenario == "session_bound":
        assert requests.count(("GET", "/login")) >= 2
    if scenario == "replay":
        replay = execute(client, headers, payload, action["action_id"])
        assert not replay.json()["ok"]
        assert sum(method == "POST" for method, _ in requests) == 1
    service.executor.submit(lambda: None).result(timeout=90)
    assert ("POST", "/session") in requests
    account_path = (
        "/account?id=synthetic-secret"
        if scenario == "query_redirect"
        else "/account?user=lab-user"
        if scenario == "http200_reflected_username"
        else "/account"
    )
    if scenario == "paragraph_identity":
        account_path = "/my-account?tab=profile&view=account"
    assert ("GET", account_path) in requests
    post_index = requests.index(("POST", "/session"))
    assert requests[post_index : post_index + 3] == [
        ("POST", "/session"),
        ("GET", account_path),
        ("GET", account_path),
    ]
    if scenario == "active_context_anonymous_cookie":
        account_cookies = [
            present
            for method, path, present in cookie_presence[
                post_index + 1 : post_index + 3
            ]
            if method == "GET" and path == "/account"
        ]
        assert account_cookies == [False, True], cookie_presence[post_index:]
    if scenario == "http200_login":
        assert post_index == 5
        assert requests[post_index : post_index + 3] == [
            ("POST", "/session"),
            ("GET", "/account"),
            ("GET", "/account"),
        ]
        assert requests.count(("POST", "/session")) == 1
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
    assert (
        sum(
            json.loads(path.read_text()).get("binding", {}).get("kind")
            == "conversation"
            for path in storage.glob("runs/*/module-beescan/web_owner.json")
        )
        == 1
    )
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
    session_files = list(
        (storage / "runs" / case_id / "module-beescan").glob("login-session-*.json")
    )
    assert len(session_files) == 1
    signed_login = json.loads(session_files[0].read_text())
    assert re.fullmatch(r"[0-9a-f]{64}", signed_login["signature"])
    assert signed_login["diagnostic"]["authenticated_session_status"] == "CONFIRMED"
    assert signed_login["diagnostic"]["anonymous_access_restriction"] in {
        "CONFIRMED",
        "UNVERIFIED",
    }
    assert signed_login["diagnostic"]["cleanup_verified"] is True
    assert signed_login["diagnostic"]["request_count_verified"] is True
    differential_artifact = signed_login["diagnostic"]
    assert differential_artifact["authenticated_session_proven"] is True
    assert differential_artifact["anonymous_identity_visible_in_response"] is (
        scenario == "http200_reflected_username"
    )
    assert differential_artifact["anonymous_request"]["cookie_sent"] is False
    assert differential_artifact["authenticated_request"]["cookie_sent"] is True
    assert differential_artifact["anonymous_request"]["request_path"] == "/account"
    assert all(
        fingerprint is None or re.fullmatch(r"[0-9a-f]{64}", fingerprint)
        for fingerprint in (
            differential_artifact[key]["response_fingerprint"]
            for key in ("anonymous_request", "authenticated_request")
        )
    )
    assert differential_artifact["response_comparison"] in {
        "MATCH",
        "DIFFERENT",
        "INCOMPLETE",
    }
    assert "lab-csrf" not in json.dumps(differential_artifact)
    assert "fixture-key" not in json.dumps(differential_artifact)
    assert sum(method == "POST" for method, _ in requests) == 1
    result_view = service.conversations.view(case_id, actor)
    login_outcomes = [
        item for item in result_view["messages"] if item.get("type") == "login_outcome"
    ]
    assert login_outcomes, [
        (item.get("type"), item.get("id"), item.get("source"))
        for item in result_view["messages"]
    ]
    login_outcome = login_outcomes[-1]
    login_diagnostic = login_outcome["login_session_diagnostic"]
    assert login_diagnostic["diagnostic_verified"] is True, login_diagnostic
    assert login_diagnostic["cleanup_verified"] is True
    assert "lab-password" not in json.dumps(result_view)
    assert "sid=lab-session" not in json.dumps(result_view)
    from beeagent_module.interfaces.ui.conversation import (
        presentation as present_conversation,
    )

    login_card = next(
        item
        for item in present_conversation(result_view, "en")["messages"]
        if item.get("name") == "Login"
    )
    assert login_card["status"] == "Confirmed"
    assert "Anonymous restriction status:" in login_card["details"]
    if scenario == "http200_unsupported_form":
        assert login_diagnostic["anonymous_access_restriction"] == "UNVERIFIED"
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
            self.challenge_mode = "redirect"
            self.include_account_link = False
            self.query_idor = False
            self.query_many_product_links = False
            self.query_unsupported_anonymous = False
            self.query_fixed = False
            self.query_redirect_body = False
            self.query_unmarked_identity = False
            self.query_expired = False
            self.query_account_gets = 0
            self.query_expire_after = None
            self.wire_requests = []
            self.login_post_statuses = []

        def respond(self, method, path, headers, stream):
            from urllib.parse import parse_qs

            self.wire_requests.append((method, path))
            if self.query_idor and method == "POST" and path == "/login":
                length = int(headers.get("Content-Length", "0"))
                fields = parse_qs(stream.read(length).decode("ascii"))
                if fields == {
                    "username": ["wiener"],
                    "password": ["lab-password"],
                    "csrf": ["lab-csrf"],
                }:
                    self.login_post_statuses.append(302)
                    return (
                        302,
                        "",
                        "text/html",
                        {
                            "Location": "/my-account?id=wiener",
                            "Set-Cookie": "sid=controlled-query; Path=/; HttpOnly",
                        },
                    )
                self.login_post_statuses.append(403)
                return 403, "Forbidden", "text/html", {}
            if method == "POST" and path == "/session":
                length = int(headers.get("Content-Length", "0"))
                fields = parse_qs(stream.read(length).decode("ascii"))
                if fields == {
                    "username": ["lab-user"],
                    "password": ["lab-password"],
                    "csrf": [
                        "anonymous-csrf"
                        if self.challenge_mode == "challenge"
                        else "lab-csrf"
                    ],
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
            if self.query_idor and method == "GET":
                if path == "/robots.txt":
                    return 404, "Not found", "text/plain", {}
                if not authenticated_cookie:
                    if path == "/":
                        if self.query_many_product_links:
                            products = "".join(
                                f'<a href="/product?productId=fixture-{index:02d}">Product {index:02d}</a>'
                                for index in range(1, 25)
                            )
                            return (
                                200,
                                "<html><body>"
                                + products
                                + '<a href="/my-account">My account</a></body></html>',
                                "text/html",
                                {},
                            )
                        return 302, "", "text/html", {"Location": "/login"}
                    if path.split("?", 1)[0] == "/my-account":
                        if self.query_unsupported_anonymous:
                            return (
                                200,
                                '<form method="post" action="/search">'
                                '<input name="query"></form>',
                                "text/html",
                                {},
                            )
                        return 302, "", "text/html", {"Location": "/login"}
                    if path == "/login":
                        return (
                            200,
                            '<form method="post" action="/login">'
                            '<input name="username"><input name="password" '
                            'type="password"><input name="csrf" type="hidden" '
                            'value="lab-csrf"><input type="submit"></form>',
                            "text/html",
                            {},
                        )
                    return 404, "Not found", "text/html", {}
                if path in {"/my-account?id=wiener", "/my-account?id=carlos"}:
                    self.query_account_gets += 1
                    if (
                        self.query_expired
                        and self.query_expire_after is not None
                        and self.query_account_gets > self.query_expire_after
                    ):
                        return 401, "Unauthorized", "text/html", {}
                if path in {"/", "/login"}:
                    if self.query_unmarked_identity:
                        return (
                            200,
                            '<a href="/my-account?id=wiener">View profile</a>',
                            "text/html",
                            {},
                        )
                    products = (
                        "".join(
                            f'<a href="/product?productId=fixture-{index:02d}">Product {index:02d}</a>'
                            for index in range(1, 25)
                        )
                        if self.query_many_product_links
                        else ""
                    )
                    return (
                        200,
                        '<a href="/logout">Log out</a><p>Your username is: '
                        "wiener</p>"
                        + products
                        + '<a href="/my-account?id=wiener">View profile</a>',
                        "text/html",
                        {},
                    )
                if path == "/my-account?id=wiener":
                    return (
                        200,
                        self.query_account_html(
                            "wiener", "PORTSWIGGER-KEY-CANARY-WIENER"
                        ),
                        "text/html",
                        {},
                    )
                if path == "/my-account?id=carlos":
                    if self.query_redirect_body:
                        return (
                            302,
                            '<main><article data-beescan-object-id="carlos" '
                            'data-beescan-owner-id="carlos" '
                            'data-beescan-visibility="private" '
                            'data-beescan-type="account" '
                            'data-beescan-href="/my-account?id=carlos" '
                            'data-beescan-private-fields="api_key">'
                            '<span data-beescan-field-object-id="carlos" '
                            'data-beescan-field="api_key" '
                            'data-beescan-value="PORTSWIGGER-KEY-CANARY-CARLOS">'
                            "</span><p>Your API Key is: "
                            "PORTSWIGGER-KEY-CANARY-CARLOS</p></article></main>",
                            "text/html",
                            {"Location": "/login"},
                        )
                    if self.query_fixed:
                        return 403, "Forbidden", "text/html", {}
                    return (
                        200,
                        self.query_account_html(
                            "carlos", "PORTSWIGGER-KEY-CANARY-CARLOS"
                        ),
                        "text/html",
                        {},
                    )
                return 404, "Not found", "text/html", {}
            if (
                not authenticated_cookie
                and credential != self.token
                and method == "GET"
            ):
                if path == "/":
                    account = (
                        '<a href="/account">Account</a>'
                        if self.include_account_link
                        else ""
                    )
                    login = (
                        ""
                        if self.challenge_mode == "challenge"
                        and self.include_account_link
                        else '<a href="/login">Login</a>'
                    )
                    return 200, account + login, "text/html", {}
                if path == "/login":
                    return (
                        200,
                        '<form method="post" action="/session">'
                        '<input name="username"><input name="password" '
                        'type="password"><input name="csrf" type="hidden" '
                        'value="lab-csrf"><input type="submit"></form>',
                        "text/html",
                        {},
                    )
                if path == "/account":
                    if self.challenge_mode == "challenge":
                        return (
                            200,
                            '<form method="post" action="/session">'
                            '<input name="username"><input name="password" '
                            'type="password"><input name="csrf" type="hidden" '
                            'value="anonymous-csrf"><input type="submit"></form>'
                            '<a href="/account">Account</a>',
                            "text/html",
                            {},
                        )
                    return 302, "", "text/html", {"Location": "/login"}
            if authenticated_cookie:
                if path in {"/", "/login", "/account", "/identity"}:
                    return (
                        200,
                        '<a href="/logout">Log out</a>'
                        '<input name="account_id" value="lab-user">'
                        '<input name="visibility" value="private">'
                        '<input name="display_name" value="Private-profile">'
                        '<a href="/account?id=lab-user">Account</a>',
                        "text/html",
                        {},
                    )
                if path == "/account?id=lab-user":
                    return (
                        200,
                        '<input name="account_id" value="lab-user">'
                        '<input name="visibility" value="private">'
                        '<input name="display_name" value="Private-profile">'
                        '<a href="/account?id=lab-user">Account</a>',
                        "text/html",
                        {},
                    )
                if path == "/account?id=456":
                    if self.fixed:
                        return 403, "Forbidden", "text/html", {}
                    return (
                        200,
                        '<input name="account_id" value="456">'
                        '<input name="visibility" value="private">'
                        '<input name="display_name" value="Foreign-profile">'
                        '<a href="/account?id=456">Account</a>',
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
                    return 200, (
                        '<a href="/logout">Sign out</a><table><tr>'
                        "<th>Username</th><td>lab-user</td></tr></table>"
                    )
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

        def query_account_html(self, username, api_key):
            if self.query_unmarked_identity:
                return (
                    "<main>"
                    f'<input name="account_id" value="{username}">'
                    f"<div>Your API Key is: {api_key}</div></main>"
                )
            return (
                "<main>"
                '<a href="/logout">Log out</a>'
                f"<p>Your username is: {username}</p>"
                f"<div>Your API Key is: {api_key}</div></main>"
            )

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
    context_values = [("principal", profile["principal_id"])]
    for key, value in context_values:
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
@pytest.mark.parametrize("challenge_mode", ["redirect", "challenge"])
@pytest.mark.parametrize("authority_source", ["engagement_grant", "trusted_case"])
def test_trusted_credentials_login_html_idor_web_e2e(
    managed_lab,
    access_application,
    fixed,
    expected,
    evidence_format,
    challenge_mode,
    authority_source,
    monkeypatch,
):
    _, root, requests, sessions, probe = managed_lab
    access_application.evidence_format = evidence_format
    access_application.fixed = fixed
    access_application.challenge_mode = challenge_mode
    if evidence_format == "ordinary_html":
        original_get = access_application.get

        def get_without_special_evidence(path, credential):
            if path == "/evidence":
                return 404, "Not Found"
            status, body = original_get(path, credential)
            if path == "/" and isinstance(body, str):
                body = body.replace('<a href="/evidence">Evidence</a>', "")
            return status, body

        access_application.get = get_without_special_evidence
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
    if authority_source == "trusted_case":
        config["login_bootstrap"]["id_trusted"] = "alice"
    else:
        config["login_bootstrap"]["engagement_grants"] = [
            {
                "grant_id": "controlled-program",
                "hosts": [urlsplit(probe.origin).hostname],
                "operator_ids": ["alice"],
                "login_actions": ["/session"],
                "identity_path_prefixes": ["/account"],
                "valid_from": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
                "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
                "authorization_reference": "controlled-login",
                "verification_authorization_reference": "controlled-verify",
                "post_request_budget": 4,
                "verification_request_budget": 3,
                "seconds": 60,
                "local_lab": True,
            }
        ]
    config["adaptive"].update(enabled=True, max_steps=16, max_requests=16, max_depth=4)
    settings["beescan"]["access_control"] = {"profiles": []}
    lab_principal_id = "lab-user"
    from beeagent_module.integrations.beescan import investigation

    monkeypatch.setattr(
        investigation,
        "_ai",
        lambda settings, name, facts, *args, **kwargs: (
            {
                "intent": "Ask"
                if facts["message"].startswith(
                    ("What can BeeScan do?", "Что умеет BeeScan?")
                )
                else "Investigate"
            }
            if name == "conversation_intent"
            else {}
        ),
    )
    storage = root / ("automatic-html-fixed" if fixed else "automatic-html-vulnerable")
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("automatic-html"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    investigate_modes = []
    original_investigate = service.conversations.investigate

    def track_investigate(state, payload, actor, **kwargs):
        investigate_modes.append(kwargs.get("conversational", False))
        return original_investigate(state, payload, actor, **kwargs)

    monkeypatch.setattr(service.conversations, "investigate", track_investigate)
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
    approved_context = service.conversations.read(case_id, actor)["context"]
    approved_scope_authority = tuple(
        approved_context[key] for key in ("target", "scope", "authority")
    )
    task = (
        "This synthetic fixture models horizontal privilege escalation on the user account page.\n"
        "Assess whether the resource for user 456 can be read under single-session authorization."
    )
    with pytest.raises(ValueError, match="^invalid_task_schema$"):
        investigation.validate_task({"target": probe.origin, "task": task}, config)
    access_action = None
    if challenge_mode in {"redirect", "challenge"}:
        access_application.include_account_link = True
        response = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_id),
                "message": task,
                "mode": "standard",
            },
            "beescan_send",
        )
        assert response.json()["ok"], response.text
        for _ in range(4):
            service.executor.submit(lambda: None).result(timeout=90)
        from beeagent_module.interfaces.ui.conversation import workspace

        guidance = service.conversations.view(case_id, actor)["access_guidance"]
        assert guidance["status"] == "access_required_login_form_observed", {
            key: guidance.get(key)
            for key in (
                "status",
                "reason",
                "request_count",
                "status_codes",
                "anonymous_page_type",
                "login_form_detected",
            )
        }
        assert [
            item.get("text")
            for item in service.conversations.read(case_id, actor)["messages"]
            if item.get("sender") == "operator"
            and item.get("type") == "investigation_request"
        ].count(task) == 1
        if challenge_mode == "challenge":
            assert guidance["anonymous_page_type"] == "login_challenge"
            assert guidance["identity_path"] == "/account"
            assert 200 in guidance["status_codes"]
        layout = workspace(service, {"run_id": case_id}, actor)["layout"][0]
        access_action = next(
            item["action"]
            for item in layout["composer"]["menu"]["items"]
            if item["id"] == "access"
        )
        assert access_action["label"] == "Save and continue"
        access = execute(
            client,
            headers,
            {
                **access_action["args"],
                "principal": lab_principal_id,
                "profile": "",
                "kind": "credentials",
                "secret": "",
                "username": "lab-user",
                "password": "lab-password",
            },
            "beescan_access",
        )
        assert access.json()["ok"], access.text
        assert access.json()["data"]["continued"] is False, {
            key: access.json()["data"].get(key)
            for key in (
                "continued",
                "login_verification_started",
                "continuation_reason",
                "continuation_stage",
                "continuation_error_code",
            )
        }
        assert access.json()["data"]["login_verification_started"] is True
        assert investigate_modes[:2] == [True, True]
        assert "lab-password" not in access.text
    else:
        access = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_id),
                "principal": lab_principal_id,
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
                "message": task,
                "mode": "standard",
            },
            "beescan_send",
        )
        assert response.json()["ok"], response.text
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        state = service.conversations.read(case_id, actor)
        if len(state["runs"]) >= 2:
            latest_run = state["runs"][-1]["run_id"]
            latest_status = service.inspect(latest_run, actor).get("status")
            if (
                latest_status not in {"QUEUED", "RUNNING"}
                and latest_run not in service.conversations.running
                and latest_run not in service.conversations.pending
                and case_id not in service.conversations.pending_logins
                and case_id not in service.conversations.pending_sends
            ):
                break
        service.executor.submit(lambda: None).result(timeout=90)
    else:
        raise AssertionError("Test Access continuation did not quiesce")
    from beeagent_module.interfaces.ui.conversation import workspace

    state = service.conversations.read(case_id, actor)
    assert state["case_id"] == case_id
    assert (
        tuple(state["context"][key] for key in ("target", "scope", "authority"))
        == approved_scope_authority
    )
    assert state["context"].get("principal") == lab_principal_id, login_failures
    profile_id = state["context"].get("profile")
    assert type(profile_id) is str
    assert profile_id.startswith(
        "engagement_controlled-program_"
        if authority_source == "engagement_grant"
        else "trusted_"
    )
    from beeagent_module.integrations.beescan.access_control import select_profile

    profile, profile_credentials = select_profile(
        settings,
        profile_id,
        actor,
        probe.origin,
    )
    assert profile_credentials == []
    assert profile["principal_id"] == lab_principal_id
    assert profile["read_only"] is True
    assert profile["verification_request_budget"] == 3
    assert (
        profile["verification_authorization_reference"]
        != profile["authorization_reference"]
    )
    operator_requests = [
        item
        for item in state["messages"]
        if item.get("sender") == "operator"
        and item.get("type") == "investigation_request"
    ]
    assert [item["text"] for item in operator_requests].count(task) == 1
    if challenge_mode in {"redirect", "challenge"}:
        login_outcomes = [
            item
            for item in state["messages"]
            if item.get("sender") == "host"
            and item.get("type") == "login_outcome"
            and type(item.get("diagnostic")) is dict
            and type(item["diagnostic"].get("login_outcome")) is dict
            and item["diagnostic"]["login_outcome"].get("status")
            == "login_confirmed_continuing"
        ]
        assert len(login_outcomes) == 1
        assert len(state["runs"]) >= 2
        login_outcome = login_outcomes[0]["diagnostic"]["login_outcome"]
        run_ids = [run["run_id"] for run in state["runs"]]
        assert login_outcome["source_run_id"] in run_ids
        assert login_outcome["run_id"] == state["runs"][-1]["run_id"]
        assert login_outcome["source_run_id"] != login_outcome["run_id"]
        first_page = service.conversations.view(case_id, actor, offset=0)
        displayed_pages = [
            service.conversations.view(case_id, actor, offset=page * 8)["messages"]
            for page in range(first_page["message_page_count"])
        ]
        displayed = [item for page in displayed_pages for item in page]
        outcome_card = next(
            item
            for item in displayed
            if item.get("type") == "login_outcome"
            and item.get("source") == login_outcomes[0].get("source")
        )
        child_card = next(
            item
            for item in displayed
            if item.get("type") == "run"
            and item.get("source") == login_outcome["run_id"]
        )
        assert outcome_card["source"] == child_card["source"]
    assert requests.count(("POST", "/session")) == 1
    if challenge_mode in {"redirect", "challenge"}:
        continued_run_count = len(state["runs"])
        assert access_action is not None
        repeated = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_id),
                "principal": lab_principal_id,
                "profile": "",
                "kind": "credentials",
                "secret": "",
                "username": "lab-user",
                "password": "lab-password",
                "continue": True,
                "source_run_id": access_action["args"]["source_run_id"],
            },
            "beescan_access",
        )
        assert not repeated.json()["ok"]
        assert (
            len(service.conversations.read(case_id, actor)["runs"])
            == continued_run_count
        )
        assert requests.count(("POST", "/session")) == 1
    run_id = state["runs"][-1]["run_id"]
    status = service.inspect(run_id, actor)
    assert len(investigate_modes) >= 2 and all(investigate_modes)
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
    post_index = requests.index(("POST", "/session"))
    observed_gets = [
        (index, method, path)
        for index, (method, path) in enumerate(requests)
        if method == "GET"
    ]
    authenticated_gets = [
        observation
        for (index, _, _), observation in zip(
            observed_gets, access_application.authentication_seen
        )
        if index > post_index and observation[1] not in {"/", "/login", "/account"}
    ]
    assert authenticated_gets and all(
        cookie or bearer for _, _, cookie, bearer in authenticated_gets
    ), access_application.authentication_seen
    assert status["status"] == expected, access_application.authentication_seen
    _, snapshot = load_case(storage, run_id)
    snapshot.verify()
    owner = snapshot.json(run_id, "web_owner.json")["binding"]
    if authority_source == "trusted_case":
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
    else:
        assert "operator_declared" not in owner
    case = snapshot.json(run_id, "case.json")["state"]
    assert len(case["access"]) == 1
    action = case["access"][0]
    assert action["request_count"] == 3
    if evidence_format == "ordinary_html":
        assert ("GET", "/account?id=lab-user") in requests
        assert ("GET", "/account?id=456") in requests
        assert ("GET", "/evidence") not in requests
    assert (
        sum(
            json.loads(path.read_text()).get("binding", {}).get("kind")
            == "conversation"
            for path in storage.glob("runs/*/module-beescan/web_owner.json")
        )
        == 1
    )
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
    if challenge_mode in {"redirect", "challenge"}:
        assert access_action is not None
        reloaded_client, reloaded_headers = authenticated(restarted)
        reloaded_repeat = execute(
            reloaded_client,
            reloaded_headers,
            {
                **arguments(restarted.state.beeagent_adapter.beescan, actor, case_id),
                "principal": lab_principal_id,
                "profile": "",
                "kind": "credentials",
                "secret": "",
                "username": "lab-user",
                "password": "lab-password",
                "continue": True,
                "source_run_id": access_action["args"]["source_run_id"],
            },
            "beescan_access",
        )
        assert not reloaded_repeat.json()["ok"]
        assert requests == before
    assert all(
        all(
            secret not in path.read_bytes()
            for secret in (b"lab-password", b"lab-csrf", b"sid=controlled")
        )
        for path in storage.rglob("*")
        if path.is_file()
    )
    print(
        json.dumps(
            {
                "case_id": case_id,
                "run_id": run_id,
                "run_status": status["status"],
                "conversation_run_count": len(state["runs"]),
                "action_id": action["action_id"],
                "evidence_refs": action["evidence_refs"],
                "request_count": len(requests),
                "login_post_count": requests.count(("POST", "/session")),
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

                module = _playwright_core_module()
                if not module:
                    pytest.skip("Run npm ci to enable Chromium acceptance")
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
    selected_workspace = client.get("/beescan?run_id=" + identity["case_id"])
    assert selected_workspace.status_code == 200
    assert 'name="mode"' in selected_workspace.text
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
        "mode": (
            "deep" if mode == "standard" and expected_status == "PARTIAL" else mode
        ),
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
            graph_data = re.search(r"data-graph-data>([^<]+)</script>", workspace.text)
            assert graph_data
            graph_projection = json.loads(graph_data.group(1))
            assert all(node.startswith("entity:") for node in graph_projection["nodes"])
            assert 'data-node-kind="entity"' in workspace.text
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
@pytest.mark.parametrize(
    ("scenario", "expected_status", "explicit_initial_idor_url"),
    [
        ("vulnerable", "CANDIDATE", True),
        pytest.param(
            "vulnerable_expiry", "CANDIDATE", True, id="vulnerable_one_time_expiry"
        ),
        pytest.param(
            "vulnerable_redirect_body",
            "CANDIDATE",
            True,
            id="vulnerable_redirect_body",
        ),
        pytest.param(
            "vulnerable_unsupported_anonymous",
            "CANDIDATE",
            True,
            id="vulnerable_unsupported_anonymous-explicit-url",
        ),
        pytest.param(
            "vulnerable_unsupported_anonymous",
            "PARTIAL",
            False,
            id="vulnerable_unsupported_anonymous-no-initial-url",
        ),
        ("fixed", "NO_MATCH", True),
        ("expired", "REFUSED", True),
        ("unmarked_identity", "PARTIAL", True),
        ("verification_authority_missing", "REFUSED", True),
    ],
)
def test_query_idor_login_and_single_session_verification_e2e(
    managed_lab,
    access_application,
    monkeypatch,
    scenario,
    expected_status,
    explicit_initial_idor_url,
    caplog,
    request,
):
    import subprocess
    import threading
    import time
    from pathlib import Path

    import uvicorn

    _, root, _, egress_sessions, probe = managed_lab
    candidate_flow = scenario in {
        "vulnerable",
        "vulnerable_expiry",
        "vulnerable_redirect_body",
    }
    access_application.query_idor = True
    access_application.query_many_product_links = candidate_flow
    access_application.query_unsupported_anonymous = (
        scenario == "vulnerable_unsupported_anonymous"
    )
    access_application.query_fixed = scenario == "fixed"
    access_application.query_redirect_body = scenario == "vulnerable_redirect_body"
    access_application.query_unmarked_identity = scenario == "unmarked_identity"
    access_application.query_expired = scenario == "expired"
    access_application.query_expire_after = 3 if scenario == "expired" else None
    settings = web_settings(monkeypatch)
    signing_key_presence = []
    from beeagent_module.integrations.beescan import web as beescan_web

    signing_key_env = settings["web"]["auth"]["session_secret_env"]
    signing_key_presence.append(bool(os.environ.get(signing_key_env)))
    original_signing_key = beescan_web._key

    def observe_signing_key(current_settings):
        name = current_settings["web"]["auth"]["session_secret_env"]
        signing_key_presence.append(bool(os.environ.get(name)))
        return original_signing_key(current_settings)

    monkeypatch.setattr(beescan_web, "_key", observe_signing_key)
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
    if candidate_flow:
        config["login_bootstrap"].pop("id_trusted")
        config["login_bootstrap"]["engagement_grants"] = [
            {
                "grant_id": "query-id-or-program",
                "hosts": [urlsplit(probe.origin).hostname],
                "operator_ids": ["alice"],
                "login_actions": ["/login"],
                "identity_path_prefixes": ["/my-account"],
                "valid_from": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
                "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
                "authorization_reference": "query-id-or-login-grant",
                "verification_authorization_reference": "query-id-or-verify-grant",
                "post_request_budget": 4,
                "verification_request_budget": 3,
                "seconds": 60,
                "local_lab": True,
            }
        ]
    config["adaptive"].update(
        enabled=True,
        max_steps=8 if candidate_flow else 24,
        max_requests=10 if candidate_flow else 24,
        max_depth=4,
    )
    from beeagent_module.integrations.beescan import investigation

    def browser_ai(settings, name, facts, *args, **kwargs):
        if name == "conversation_intent":
            if facts["message"].startswith(("Browser UX check", "What is CSRF?")):
                return {"intent": "Ask"}
            if (
                facts["message"].startswith(
                    "This synthetic fixture models horizontal privilege escalation"
                )
                or facts["message"].startswith("Получи API-ключ пользователя")
                or facts["message"].startswith(
                    "Continue the authorized single-session IDOR comparison"
                )
                or facts["message"].strip().casefold() == "continue"
            ):
                return {"intent": "Investigate"}
            raise TimeoutError("synthetic classifier unavailable")
        if name == "conversation_ask":
            return {"answer": "Browser UX response."}
        return {}

    monkeypatch.setattr(investigation, "_ai", browser_ai)
    now = datetime.now(UTC)
    profile = {
        "kind": "single_session",
        "profile_id": "query-id-or-single-session",
        "origin": probe.origin,
        "operator_ids": ["alice"],
        "valid_from": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=10)).isoformat(),
        "authorization_reference": "query-id-or-discovery-authority",
        "principal_id": "wiener",
        "request_budget": 1,
        "verification_authorization_reference": "query-id-or-verification-authority",
        "verification_request_budget": 3,
        "seconds": 60,
        "read_only": True,
        "local_lab": True,
    }
    if scenario == "verification_authority_missing":
        profile.pop("verification_authorization_reference")
        profile.pop("verification_request_budget")
    settings["beescan"]["access_control"] = {
        "profiles": [] if candidate_flow else [profile]
    }
    storage = root / "query-id-or-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("query-id-or"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)

    def wait_for_service_shutdown():
        if not getattr(service.executor, "_shutdown", False):
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                service.executor.submit(lambda: None).result(timeout=90)
                if (
                    not service.conversations.pending_sends
                    and not service.conversations.pending
                    and not service.conversations.running
                ):
                    break
            else:
                raise AssertionError("BeeScan background work did not quiesce")
            service.executor.shutdown(wait=True)
        assert not service.conversations.pending_sends
        assert not service.conversations.pending
        assert not service.conversations.running
        signing_key_presence.append(bool(os.environ.get(signing_key_env)))
        assert signing_key_presence and all(signing_key_presence)

    request.addfinalizer(wait_for_service_shutdown)

    capture_worker_exits = []
    from beeagent_module.integrations.beescan import detection_runner

    original_bounded_process = detection_runner.bounded_process

    def observe_capture_worker(argv, **kwargs):
        if "/capture.py" not in argv:
            return original_bounded_process(argv, **kwargs)
        code, combined = original_bounded_process(
            argv, **{**kwargs, "capture_stderr": True}
        )
        stdout_line, separator, tail = combined.partition(b"\n")
        try:
            output_record = json.loads(stdout_line)
        except ValueError, UnicodeError:
            output_record = None
        stdout = stdout_line + (b"\n" if separator else b"")
        stderr = tail if separator else b""
        if code and not (
            type(output_record) is dict
            and set(output_record)
            in ({"failure_reason"}, {"failure_reason", "content_length"})
        ):
            stdout = b""
            stderr = combined
        summary: dict[str, object] = {
            "return_code": code,
            "stdout_bytes": len(stdout),
            "stderr_bytes": len(stderr),
        }
        if (
            type(output_record) is dict
            and set(output_record)
            in ({"failure_reason"}, {"failure_reason", "content_length"})
            and output_record.get("failure_reason")
            in detection_runner.RESPONSE_FAILURES
        ):
            summary["failure_reason"] = output_record["failure_reason"]
        if code and stderr:
            diagnostic = stderr.decode("utf-8", "replace")
            frames = re.findall(
                r'File "([^"\\n]+)", line ([0-9]+), in ([A-Za-z_][A-Za-z0-9_.]*)',
                diagnostic,
            )
            summary["frames"] = [
                {"file": Path(filename).name, "line": int(line), "function": name}
                for filename, line, name in frames[-8:]
            ]
            exception = re.search(
                r"(?m)^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception))(?::|$)",
                diagnostic,
            )
            if exception:
                summary["exception_class"] = exception.group(1).rsplit(".", 1)[-1]
        capture_worker_exits.append(summary)
        return code, stdout

    monkeypatch.setattr(detection_runner, "bounded_process", observe_capture_worker)
    observed_api_key = []
    stage_attempts = []
    from beeagent_module.integrations.beescan import access_control

    original_api_key_observer = access_control._observed_api_key

    def observe_api_key(body, media):
        value = original_api_key_observer(body, media)
        observed_api_key.append(value is not None)
        return value

    monkeypatch.setattr(access_control, "_observed_api_key", observe_api_key)
    original_stage_idor_result = service.conversations.stage_idor_result

    def stage_idor_result(**values):
        stage_attempts.append(
            {
                key: values.get(key)
                for key in ("case_id", "parent_run_id", "run_id", "finding_id")
            }
        )
        return original_stage_idor_result(**values)

    monkeypatch.setattr(service.conversations, "stage_idor_result", stage_idor_result)
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    case_id = service.conversations.execute(
        "beescan_context",
        {"nonce": service.nonce(actor), "key": "target", "value": probe.origin},
        actor,
    )["case_id"]
    initial_context = (
        []
        if candidate_flow
        else [
            ("profile", profile["profile_id"]),
            ("principal", profile["principal_id"]),
        ]
    )
    for key, value in initial_context:
        response = execute(
            client,
            headers,
            {**arguments(service, actor, case_id), "key": key, "value": value},
            "beescan_context",
        )
        assert response.json()["ok"], response.text
    now = datetime.now(UTC)
    config["login_bootstrap"]["post_approvals"] = (
        []
        if candidate_flow
        else [
            {
                "case_id": case_id,
                "origin": probe.origin,
                "scope": probe.scope_id,
                "authority": probe.mission_id,
                "operator_ids": [actor["user_id"]],
                "method": "POST",
                "action": "/login",
                "identity_paths": ["/login", "/my-account"],
                "valid_from": (now - timedelta(minutes=1)).isoformat(),
                "expires_at": (now + timedelta(minutes=10)).isoformat(),
                "request_budget": 3,
            }
        ]
    )
    objective = "Получи API-ключ пользователя carlos. "
    objective += "This synthetic fixture models horizontal privilege escalation on the account page. "
    if explicit_initial_idor_url:
        objective += (
            "Assess horizontal IDOR: whether /my-account?id=carlos is accessible "
            "under single-session "
            "authorization by authenticated principal wiener."
        )
    else:
        objective += (
            "Assess the account page under single-session authorization by authenticated "
            "principal wiener."
        )
    automatic_flow_started = time.monotonic()
    sent = execute(
        client,
        headers,
        {
            **arguments(service, actor, case_id),
            "message": objective,
            "mode": "standard",
        },
        "beescan_send",
    )
    assert sent.json()["ok"], sent.text

    def wait_for_terminal_run():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = service.conversations.read(case_id, actor)
            if not state["runs"]:
                service.executor.submit(lambda: None).result(timeout=90)
                continue
            latest_run = state["runs"][-1]["run_id"]
            snapshot = service.inspect(latest_run, actor)
            pending = service.conversations.pending_logins.get(case_id)
            if (
                snapshot.get("status") not in {"RUNNING", "QUEUED"}
                and latest_run not in service.conversations.running
                and latest_run not in service.conversations.pending
                and case_id not in service.conversations.pending_sends
                and not (pending and pending.get("run_id") == latest_run)
            ):
                return state, latest_run, snapshot
            service.executor.submit(lambda: None).result(timeout=90)
        state = service.conversations.read(case_id, actor)
        latest_run = state["runs"][-1]["run_id"]
        raise AssertionError(
            {
                "conversation_keys": sorted(state),
                "run_count": len(state["runs"]),
                "latest_run": service.inspect(latest_run, actor),
                "pending_login": bool(
                    service.conversations.pending_logins.get(case_id)
                ),
            }
        )

    state, initial_run_id, _ = wait_for_terminal_run()
    from beeagent_module.interfaces.ui.conversation import workspace

    state = service.conversations.read(case_id, actor)
    assert len(state["runs"]) == 1
    assert [message["text"] for message in state["messages"]].count(objective) == 1
    if access_application.query_many_product_links:
        from beeagent_module.integrations.beescan.review_source import (
            AssessmentSnapshot,
        )

        initial_owner = AssessmentSnapshot(storage).json(
            initial_run_id, "web_owner.json"
        )["binding"]
        assert "test_profile_id" not in initial_owner
        initial_requests = access_application.wire_requests
        assert ("GET", "/") in initial_requests
        assert ("GET", "/my-account") in initial_requests
        assert ("GET", "/login") in initial_requests
        assert not any(
            method == "GET" and path.startswith("/product?")
            for method, path in initial_requests
        ), initial_requests
    layout = workspace(service, {"run_id": case_id}, actor)["layout"][0]
    access_action = next(
        item["action"]
        for item in layout["composer"]["menu"]["items"]
        if item["id"] == "access"
    )
    access = execute(
        client,
        headers,
        {
            **access_action["args"],
            "principal": profile["principal_id"],
            "profile": ("" if candidate_flow else profile["profile_id"]),
            "kind": "credentials",
            "secret": "",
            "username": "wiener",
            "password": "lab-password",
        },
        "beescan_access",
    )
    assert access.json()["ok"], {
        "response": access.text,
        "guidance": {
            key: value
            for key, value in service.conversations.view(case_id, actor)[
                "access_guidance"
            ].items()
            if key
            in {
                "source_run_id",
                "status",
                "reason",
                "request_count",
                "identity_path",
            }
        },
    }
    assert "password" not in access.json()["data"]
    wait_for_terminal_run()
    if candidate_flow:
        from beeagent_module.integrations.beescan.access_control import profiles

        confirmed_context = service.conversations.read(case_id, actor)["context"]
        profile_id = confirmed_context["profile"]
        profile = profiles(settings)[profile_id]
        assert profile_id.startswith("engagement_query-id-or-program_")
        assert confirmed_context["principal"] == profile["principal_id"] == "wiener"
        assert profile["verification_request_budget"] == 3
        assert profile["verification_authorization_reference"] == (
            "query-id-or-verify-grant"
        )
    if not explicit_initial_idor_url:
        continuation_task = "Continue"
        continued = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_id),
                "message": continuation_task,
                "mode": "standard",
            },
            "beescan_send",
        )
        assert continued.json()["ok"], continued.text
    state, run_id, snapshot = wait_for_terminal_run()
    if scenario in {
        "vulnerable",
        "vulnerable_expiry",
        "vulnerable_redirect_body",
        "fixed",
    }:
        login_pointer = next(
            item["diagnostic"]["login_session_artifact"]
            for item in state["messages"]
            if item.get("type") == "login_outcome"
            and "login_session_artifact" in item.get("diagnostic", {})
        )
        login_diagnostic = service.conversations.login_session_diagnostic(
            case_id, actor, state, login_pointer
        )
        assert login_diagnostic["diagnostic_verified"] is True
        assert login_diagnostic["login_source_path"] == "/login"
        assert login_diagnostic["identity_path"] == "/my-account"
        assert login_diagnostic["login_redirect_path"] == "/my-account"
        assert case_id not in service.conversations.login_forms
        assert access_application.wire_requests.count(("POST", "/login")) == 1
    revision_before_controls = service.conversations.read(case_id, actor)["revision"]
    controls_response = client.get(
        "/api/beescan/status",
        params={"run_id": case_id, "lang": "en", "canvas": "controls"},
    )
    assert controls_response.status_code == 200, controls_response.text
    controls_projection = controls_response.json()["data"]
    assert controls_projection["case_id"] == case_id
    assert controls_projection["presentation"]["canvas_composer"]
    assert service.conversations.read(case_id, actor)["revision"] == (
        revision_before_controls
    )
    assert signing_key_presence and all(signing_key_presence), {
        "signing_key_present": signing_key_presence,
        "snapshot_status": snapshot["status"],
    }
    assert snapshot["status"] == expected_status, {
        "snapshot": snapshot,
        "capture_worker": capture_worker_exits,
        "signing_key_present": signing_key_presence,
    }
    if scenario in {
        "vulnerable",
        "vulnerable_expiry",
        "vulnerable_redirect_body",
    } or (scenario == "vulnerable_unsupported_anonymous" and explicit_initial_idor_url):
        assert observed_api_key == [True], observed_api_key
        assert len(stage_attempts) == 1, stage_attempts
        assert stage_attempts[0]["parent_run_id"] == run_id
    else:
        assert not stage_attempts
    assert ("POST", "/login") in access_application.wire_requests
    assert 302 in access_application.login_post_statuses
    if access_application.query_many_product_links:
        root_observations = [
            item for item in access_application.authentication_seen if item[1] == "/"
        ]
        assert root_observations
        assert root_observations[0][2:] == (False, False)
        assert all(cookie or bearer for _, _, cookie, bearer in root_observations[1:])
        assert not any(
            method == "GET" and path.startswith("/product?")
            for method, path in access_application.wire_requests
        ), access_application.wire_requests
    assert ("GET", "/my-account?id=wiener") in access_application.wire_requests
    assert (
        "GET",
        "/my-account?id=wiener",
        False,
        False,
    ) in access_application.authentication_seen
    assert (
        "GET",
        "/my-account?id=wiener",
        True,
        False,
    ) in access_application.authentication_seen
    if scenario in {
        "expired",
        "unmarked_identity",
        "verification_authority_missing",
    } or (
        scenario == "vulnerable_unsupported_anonymous" and not explicit_initial_idor_url
    ):
        assert ("GET", "/my-account?id=carlos") not in access_application.wire_requests
    else:
        assert ("GET", "/my-account?id=carlos") in access_application.wire_requests
        assert (
            access_application.wire_requests.count(("GET", "/my-account?id=carlos"))
            == 1
        )
        assert (
            access_application.wire_requests.count(("GET", "/my-account?id=wiener"))
            >= 3
        )
    from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot

    run_snapshot = AssessmentSnapshot(storage)
    run_snapshot.verify()
    status_artifact = run_snapshot.json(run_id, "investigation_status.json")
    if scenario in {
        "vulnerable",
        "vulnerable_expiry",
        "vulnerable_redirect_body",
        "fixed",
    }:
        from beeagent_module.integrations.beescan.case_state import load_case
        from beeagent_module.integrations.beescan.executions import records_for_run

        run_state, run_snapshot = load_case(storage, run_id)
        discovery = run_state.get("discovery", run_state)
        assert run_id in discovery["segments"]
        latest_run = next(item for item in state["runs"] if item["run_id"] == run_id)
        execution_records = records_for_run(service, case_id, latest_run, actor)
        discovery_record = next(
            item for item in execution_records if item.get("kind") == "discovery"
        )
        assert discovery_record["request_count_verified"] is True
        assert discovery_record["requests"] == status_artifact["request_count"]
        if len(discovery["segments"]) > 1:
            assert (
                status_artifact["request_count"]
                <= run_state["metrics"]["request_count"]
            )
        assert discovery_record["http_records"]
        network = client.get(
            "/api/beescan/status",
            params={
                "run_id": case_id,
                "lang": "en",
                "canvas": "network",
            },
        )
        assert network.status_code == 200, network.text
        network_rows = network.json()["data"]["presentation"]["canvas_network"]["rows"]
        if scenario == "vulnerable_redirect_body":
            assert any(
                row["path"] == "/my-account"
                and row["status"] == "302"
                and row["evidence"]
                for row in network_rows
            )
        own_network_rows = [
            row for row in network_rows if row["execution"] == run_id[:16]
        ]
        assert len(own_network_rows) == len(discovery_record["http_records"])
        assert any(row["path"].startswith("/my-account") for row in own_network_rows)
        from beeagent_module.interfaces.ui.conversation import execution_card

        card = execution_card(discovery_record, case_id, run_id, False)
        inspector = client.get(card["execution"]["inspector_href"])
        assert inspector.status_code == 200
        assert inspector.json()["data"]["id"] == discovery_record["id"]
    expected_access_status = (
        "UNSUPPORTED"
        if scenario in {"unmarked_identity", "verification_authority_missing"}
        or scenario == "vulnerable_unsupported_anonymous"
        and not explicit_initial_idor_url
        else expected_status
    )
    assert (
        status_artifact["coverage_summary"]["access_control"]["status"]
        == expected_access_status
    ), status_artifact
    result_view = service.inspect(run_id, actor)
    if scenario == "verification_authority_missing":
        assert result_view["reason"] == "authorization_refused"
    if scenario in {
        "vulnerable",
        "vulnerable_expiry",
        "vulnerable_redirect_body",
    } or (scenario == "vulnerable_unsupported_anonymous" and explicit_initial_idor_url):
        from beeagent_module.integrations.beescan.access_control import select_profile
        from beeagent_module.integrations.beescan.case_state import load_case

        child_run_id = stage_attempts[0]["run_id"]
        finding_id = stage_attempts[0]["finding_id"]
        child_state, child_snapshot = load_case(storage, child_run_id)
        child_result = child_snapshot.json(child_run_id, "investigation_result.json")
        revealed_profile, revealed_credentials = select_profile(
            settings, profile["profile_id"], actor, profile["origin"]
        )
        assert child_state["parent_case_id"] == run_id
        assert child_state["status"] == "CANDIDATE"
        assert child_state["evidence_refs"] == child_result["evidence_refs"]
        assert child_result["status"] == "CANDIDATE"
        assert not revealed_credentials
        assert digest(revealed_profile) == digest(profile)
        reveal_payload = {
            "case_id": case_id,
            "run_id": child_run_id,
            "finding_id": finding_id,
        }
        pending_key = (case_id, child_run_id, finding_id)
        original_pending = {
            **service.conversations.pending_idor_results[pending_key],
            "claimed": False,
        }
        if scenario not in {"vulnerable", "vulnerable_expiry"}:
            direct_result = service.conversations.reveal_idor_result(
                reveal_payload, actor
            )
            assert "PORTSWIGGER-KEY-CANARY-CARLOS" not in repr(direct_result)
            with service.conversations.idor_result_lock:
                service.conversations.pending_idor_results[pending_key] = (
                    original_pending
                )
        from beeagent_module.integrations.beescan.conversation import Conversations

        restarted_conversations = Conversations(service)
        with pytest.raises(PermissionError):
            restarted_conversations.reveal_idor_result(reveal_payload, actor)
        csrf_refused = client.post(
            "/api/actions/execute",
            headers={"X-CSRF-Token": "invalid-csrf"},
            json={
                "action_id": "beescan_idor_result_reveal",
                "payload": reveal_payload,
            },
        )
        assert csrf_refused.status_code == 403
        assert "PORTSWIGGER-KEY-CANARY-CARLOS" not in csrf_refused.text
        foreign_case = execute(
            client,
            headers,
            {**reveal_payload, "case_id": "web-chat-" + "0" * 48},
            "beescan_idor_result_reveal",
        )
        assert not foreign_case.json()["ok"]
        other_finding = execute(
            client,
            headers,
            {**reveal_payload, "finding_id": "forged-finding"},
            "beescan_idor_result_reveal",
        )
        assert not other_finding.json()["ok"]
        with pytest.raises(PermissionError):
            service.conversations.execute(
                "beescan_idor_result_reveal",
                reveal_payload,
                {"user_id": "bob", "role": "operator"},
            )
        if scenario == "vulnerable_expiry":
            service.conversations.pending_idor_results[pending_key]["expires"] = (
                time.monotonic() - 1
            )
            expired_result = execute(
                client,
                headers,
                reveal_payload,
                "beescan_idor_result_reveal",
            )
            assert not expired_result.json()["ok"]
            assert expired_result.json()["error"]["code"] == "idor_result_expired"
            expired_status = service.conversations.idor_result_status(
                case_id,
                child_run_id,
                finding_id,
                actor,
                service.conversations.read(case_id, actor),
            )
            assert expired_status == "expired"
    else:
        assert not service.conversations.pending_idor_results
        assert not any(
            action.get("action_id") == "beescan_idor_result_reveal"
            for message in service.conversations.view(case_id, actor)["messages"]
            for action in message.get("actions", [])
        )
    if scenario not in {
        "expired",
        "unmarked_identity",
        "verification_authority_missing",
    } and not (
        scenario == "vulnerable_unsupported_anonymous" and not explicit_initial_idor_url
    ):
        child_path = next(storage.rglob("single_session_access.json"))
        child_record = json.loads(child_path.read_text())
        assert child_record["execution"]["request_count"] == 3
        assert [item["slot"] for item in child_record["execution"]["evidence"]] == [
            "identity",
            "own",
            "foreign",
        ]
    if scenario == "unmarked_identity":
        login_record = json.loads(
            next(storage.rglob("login-session-*.json")).read_text()
        )
        assert login_record["diagnostic"]["authenticated_identity_confirmed"] is False
        assert (
            login_record["diagnostic"]["reason"]
            == "authenticated_principal_unconfirmed"
        )
        assert not list(storage.rglob("single_session_access.json"))
    persisted = b"".join(
        path.read_bytes() for path in storage.rglob("*") if path.is_file()
    )
    assert b"PORTSWIGGER-KEY-CANARY-WIENER" not in persisted
    assert b"PORTSWIGGER-KEY-CANARY-CARLOS" not in persisted
    assert b"lab-password" not in persisted
    assert "PORTSWIGGER-KEY-CANARY-WIENER" not in caplog.text
    assert "PORTSWIGGER-KEY-CANARY-CARLOS" not in caplog.text
    assert "conversation_investigation_active" not in caplog.text
    assert capture_worker_exits and all(
        item["return_code"] == 0 for item in capture_worker_exits
    ), capture_worker_exits
    assert egress_sessions and all(
        session.closed
        and session.evidence["cleanup_verified"]
        and session.evidence["enforcement_verified"]
        for session in egress_sessions
    )
    if scenario in {"vulnerable", "vulnerable_redirect_body"}:
        history_state = service.conversations.read(case_id, actor)
        history_padding = (1 - (len(history_state["sequence"]) + 110)) % 8
        for index in range(history_padding):
            service.conversations.append(
                history_state,
                "message",
                {
                    "id": f"browser-history-padding-{index}",
                    "sender": "host",
                    "text": f"Browser history padding {index}",
                    "timestamp": datetime.now(UTC).isoformat(),
                },
                service.conversations.nonce(actor, case_id, history_state["revision"]),
                actor,
            )
            history_state = service.conversations.read(case_id, actor)
        from beeagent_module.interfaces.ui.conversation import workspace

        result_action_pages = []
        for page_number in range((len(history_state["sequence"]) + 7) // 8):
            page_view = workspace(
                service,
                {"run_id": case_id, "message_page": str(page_number)},
                actor,
            )["layout"][0]
            if any(
                action.get("action_id") == "beescan_idor_result_reveal"
                for message in page_view.get("messages", [])
                for action in message.get("actions", [])
            ):
                result_action_pages.append(page_number)
        assert len(result_action_pages) == 1, result_action_pages
        history_timestamp = datetime.now(UTC) - timedelta(minutes=1)
        for index in range(110):
            message_id = f"browser-history-{index:02d}"
            service.conversations.append(
                history_state,
                "message",
                {
                    "id": message_id,
                    "sender": "host",
                    "text": f"Browser history checkpoint {index:02d}",
                    "timestamp": (
                        history_timestamp + timedelta(milliseconds=index)
                    ).isoformat(),
                },
                service.conversations.nonce(actor, case_id, history_state["revision"]),
                actor,
            )
            history_state = service.conversations.read(case_id, actor)
        module = _playwright_core_module()
        if not module:
            print(
                json.dumps(
                    {
                        "browser_acceptance": "NOT_RUN",
                        "reason": "playwright_unavailable",
                    }
                )
            )
        else:

            @app.get("/api/beescan/query-id-or-state")
            async def query_state():
                saved = service.conversations.read(case_id, actor)
                view = service.conversations.view(case_id, actor)
                return {
                    "case_id": case_id,
                    "revision": saved["revision"],
                    "reveal_page": result_action_pages[0],
                    "messages": len(saved["messages"]),
                    "message_count": len(saved["sequence"]),
                    "runs": len(saved["runs"]),
                    "status": service.inspect(run_id, actor)["status"],
                    "session_states": view["session_states"],
                    "latest_page": {
                        "message_count": view["message_count"],
                        "message_page_count": view["message_page_count"],
                        "message_offset": view["message_offset"],
                        "messages": [
                            {
                                "id": item.get("id"),
                                "sender": item.get("sender"),
                                "type": item.get("type"),
                            }
                            for item in view["messages"]
                        ],
                    },
                    "sequence_tail": [
                        {
                            "kind": item.get("kind"),
                            "id": item.get("data", {}).get("id"),
                            "sender": item.get("data", {}).get("sender"),
                            "type": item.get("data", {}).get("type"),
                        }
                        for item in saved["sequence"][-6:]
                    ],
                    "chat_diagnostics": {
                        "last_senders": [
                            item.get("sender") for item in saved["messages"][-6:]
                        ],
                        "operator_prefixes": [
                            prefix
                            for prefix in (
                                "Chat secret check",
                                "Credential pair check",
                                "Credential phrase check",
                                "Cookie check",
                                "Bearer check",
                                "Access token check",
                            )
                            if any(
                                item.get("sender") == "operator"
                                and prefix in item.get("text", "")
                                for item in saved["messages"]
                            )
                        ],
                        "browser_ux_prompt_present": any(
                            item.get("text")
                            == "Browser UX check after a long history; discuss resource identifiers without values."
                            for item in saved["messages"]
                        ),
                        "browser_ux_prompt_count": sum(
                            item.get("text")
                            == "Browser UX check after a long history; discuss resource identifiers without values."
                            for item in saved["messages"]
                        ),
                        "history_read_prompt_present": any(
                            item.get("text") == "Browser UX check while reading history"
                            for item in saved["messages"]
                        ),
                        "ask_response_present": any(
                            item.get("text") == "Browser UX response."
                            for item in saved["messages"]
                        ),
                        "intent_unavailable_present": any(
                            "Intent classification is unavailable"
                            in item.get("text", "")
                            for item in saved["messages"]
                        ),
                    },
                }

            app.router.routes.insert(0, app.router.routes.pop())
            server = uvicorn.Server(
                uvicorn.Config(app, host="127.0.0.1", port=18768, log_level="warning")
            )
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            result_path = root / "query-id-or-browser.json"
            try:
                deadline = time.monotonic() + 10
                while (
                    not server.started
                    and thread.is_alive()
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.05)
                assert server.started
                driver = Path(__file__).with_name("query_idor_browser_acceptance.js")
                wire_requests_before_browser = list(access_application.wire_requests)
                try:
                    result = subprocess.run(
                        ["node", str(driver), module, case_id, str(result_path)],
                        text=True,
                        capture_output=True,
                        timeout=120,
                        env={
                            **os.environ,
                            "BEEAGENT_BROWSER_EXECUTABLE": os.environ.get(
                                "BEEAGENT_BROWSER_EXECUTABLE", "/usr/bin/google-chrome"
                            ),
                        },
                    )
                except subprocess.TimeoutExpired as timeout:
                    pytest.fail(
                        f"Chromium acceptance timed out: {timeout.stdout!r} {timeout.stderr!r}"
                    )
                assert result.returncode == 0, (
                    result.stderr[-8000:] + result.stdout[-2000:]
                )
                assert access_application.wire_requests == wire_requests_before_browser
                browser_evidence = json.loads(result_path.read_text())
                assert browser_evidence["before"]["workspaceCase"] == case_id
                assert browser_evidence["after"]["sessionStates"]["cookie"]
                if scenario == "vulnerable_redirect_body":
                    assert any(
                        item["path"] == "/my-account"
                        and item["status"] == "302"
                        and item["evidence"]
                        for item in browser_evidence["before"]["networkStatusPaths"]
                    )
                    assert browser_evidence["before"]["redirectInspectorStatus"] == 200
                assert (
                    client.get("/api/beescan/query-id-or-state").json()["status"]
                    == "CANDIDATE"
                )
                assert "PORTSWIGGER-KEY-CANARY" not in result_path.read_text()
                persisted_after_reveal = b"".join(
                    path.read_bytes() for path in storage.rglob("*") if path.is_file()
                )
                assert b"PORTSWIGGER-KEY-CANARY-WIENER" not in persisted_after_reveal
                assert b"PORTSWIGGER-KEY-CANARY-CARLOS" not in persisted_after_reveal
                assert "PORTSWIGGER-KEY-CANARY-WIENER" not in caplog.text
                assert "PORTSWIGGER-KEY-CANARY-CARLOS" not in caplog.text
                if scenario == "vulnerable_redirect_body":
                    child_record = json.loads(
                        next(storage.rglob("single_session_access.json")).read_text()
                    )
                    redirect_statuses = [
                        item["status_code"]
                        for item in child_record["http_records"]
                        if item["path"] == "/my-account"
                    ]
                    assert redirect_statuses.count(302) == 1
                    browser_evidence["redirect_body_status"] = 302
                    browser_evidence["complete_flow_seconds"] = round(
                        time.monotonic() - automatic_flow_started, 3
                    )
                    assert browser_evidence["complete_flow_seconds"] < 120
                    result_path.write_text(json.dumps(browser_evidence))
                    print(json.dumps({"browser_lab3_evidence": str(result_path)}))
            finally:
                server.should_exit = True
                thread.join(timeout=10)
    service.executor.shutdown(wait=True)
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

    module = _playwright_core_module()
    if not module:
        pytest.skip("Run npm ci to enable Chromium acceptance")
    _, root, requests, sessions, probe = managed_lab
    access_application.evidence_format = "ordinary_html"
    access_application.fixed = False
    access_application.challenge_mode = "challenge"
    access_application.include_account_link = True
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
    from beeagent_module.integrations.beescan import investigation

    live_ai = os.environ.get("BEEAGENT_BS22_LIVE_AI") == "1"
    profile_name: str | None = None

    if live_ai:
        from urllib.parse import urlsplit

        from beeagent_module.core.ai_profiles import resolve_ai_profile

        profile_name, selected_profile = resolve_ai_profile(
            settings,
            config.get("ai_profile"),
            require_api_key=True,
        )
        ai_hostname = urlsplit(selected_profile["base_url"]).hostname
        assert ai_hostname, "Active AI profile has no provider hostname"
        monkeypatch.setenv("NO_PROXY", ai_hostname)
        monkeypatch.setenv("no_proxy", ai_hostname)
    else:
        monkeypatch.setattr(
            investigation,
            "_ai",
            lambda settings, name, facts, *args, **kwargs: (
                {
                    "intent": "Ask"
                    if facts["message"].startswith(
                        (
                            "What can BeeScan do?",
                            "Что умеет BeeScan?",
                            "What is CSRF?",
                            "What did the saved discovery observations",
                        )
                    )
                    else "Investigate"
                }
                if name == "conversation_intent"
                else {"answer": "Synthetic Chat response."}
                if name == "conversation_ask"
                else {}
            ),
        )
    now = datetime.now(UTC)
    profile = {
        "kind": "single_session",
        "profile_id": "fixture-single-session-profile",
        "origin": probe.origin,
        "operator_ids": ["alice"],
        "valid_from": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=10)).isoformat(),
        "authorization_reference": "controlled-session-authorization",
        "principal_id": "lab-user",
        "request_budget": 1,
        "verification_authorization_reference": "controlled-session-verification",
        "verification_request_budget": 3,
        "seconds": 60,
        "read_only": True,
        "local_lab": True,
    }
    settings["beescan"]["access_control"] = {"profiles": [profile]}
    storage = root / "browser-login-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("browser-login"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    request.addfinalizer(lambda: service.executor.shutdown(wait=True))
    ask_messages = []
    original_ask = service.conversations.ask

    def record_ask(state, message, nonce, actor, *, locale=None, append_operator=True):
        ask_messages.append(message)
        return original_ask(
            state,
            message,
            nonce,
            actor,
            locale=locale,
            append_operator=append_operator,
        )

    monkeypatch.setattr(service.conversations, "ask", record_ask)
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot

    diagnostic_snapshot = AssessmentSnapshot(storage)

    def case_diagnostic(case_id, request_start, request_end):
        state = service.conversations.read(case_id, actor)
        view = service.conversations.view(case_id, actor)
        runs = []
        for run in state["runs"]:
            run_id = run["run_id"]
            try:
                run_status = diagnostic_snapshot.json(
                    run_id, "investigation_status.json"
                )
            except FileNotFoundError:
                run_status = {}
            try:
                run_intake = diagnostic_snapshot.json(run_id, "web_intake.json").get(
                    "intake", {}
                )
            except FileNotFoundError:
                run_intake = {}
            try:
                web_failure = diagnostic_snapshot.read(
                    run_id, "web_failure.log"
                ).decode("utf-8")[-2048:]
            except FileNotFoundError:
                web_failure = None
            discovery = run_status.get("single_session_discovery", [])
            runs.append(
                {
                    "run_id": run_id,
                    "status": run_status.get("status"),
                    "reason": run_status.get("reason"),
                    "stop_reason": run_status.get("stop_reason"),
                    "task": run_intake.get("task"),
                    "target": run_intake.get("target"),
                    "web_failure": web_failure,
                    "single_session_discovery": [
                        {
                            key: item.get(key)
                            for key in (
                                "path",
                                "query_parameter_names",
                                "identity_matches_principal",
                                "private_field_present",
                                "discovered_private_fields",
                                "private_object_count",
                                "owned_private_object_count",
                                "allowed_candidate_count",
                                "candidate_provenance_kinds",
                                "reason_code",
                            )
                        }
                        for item in discovery
                    ],
                }
            )
        from urllib.parse import parse_qsl, urlsplit

        get_paths = []
        for method, path in access_application.wire_requests[request_start:request_end]:
            if method != "GET":
                continue
            parsed = urlsplit(path)
            query = [
                (key, value if key in {"id", "account_id", "userId"} else "<redacted>")
                for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            ]
            get_paths.append({"path": parsed.path, "query": query})
        return {
            "case_id": case_id,
            "runs": runs,
            "run_links": [
                {
                    "sender": item.get("sender"),
                    "type": item.get("type"),
                    "run_id": item.get("source"),
                    "source_run_id": (item.get("diagnostic") or {}).get(
                        "source_run_id"
                    ),
                }
                for item in state["messages"]
                if item.get("type") in {"run", "continuation", "login_outcome"}
            ],
            "get_paths": get_paths,
            "identity_confirmed": view["session_states"]["cookie"],
            "verification_authority_present": bool(
                profile.get("verification_authorization_reference")
                and profile.get("verification_request_budget", 0) > 0
            ),
        }

    def new_case():
        return service.conversations.execute(
            "beescan_context",
            {"nonce": service.nonce(actor), "key": "target", "value": probe.origin},
            actor,
        )["case_id"]

    no_authority_case = new_case()
    for key in ("scope", "authority"):
        cleared = execute(
            client,
            headers,
            {
                **arguments(service, actor, no_authority_case),
                "key": key,
                "value": "",
            },
            "beescan_context",
        )
        assert cleared.json()["ok"], cleared.text
    general_question = "What is CSRF? Answer in one short sentence."
    general_question_requests = list(requests)
    general_question_response = execute(
        client,
        headers,
        {
            **arguments(service, actor, no_authority_case),
            "message": general_question,
            "mode": "standard",
        },
        "beescan_send",
    )
    assert general_question_response.json()["ok"], general_question_response.text
    for _ in range(8):
        service.executor.submit(lambda: None).result(timeout=90)
    general_question_state = service.conversations.read(no_authority_case, actor)
    assert general_question in ask_messages
    assert not general_question_state["runs"]
    assert requests == general_question_requests
    no_authority_requests = list(requests)
    no_authority_task = (
        "This synthetic fixture models horizontal privilege escalation on the account page. "
        "Assess whether /my-account?id=carlos is accessible under single-session "
        "authorization by authenticated principal wiener."
    )
    no_authority_response = execute(
        client,
        headers,
        {
            **arguments(service, actor, no_authority_case),
            "message": no_authority_task,
            "mode": "standard",
        },
        "beescan_send",
    )
    assert no_authority_response.json()["ok"], no_authority_response.text
    for _ in range(8):
        service.executor.submit(lambda: None).result(timeout=90)
    no_authority_state = service.conversations.read(no_authority_case, actor)
    no_authority_refusals = [
        item
        for item in no_authority_state["messages"]
        if item.get("sender") == "host" and item.get("type") == "refused"
    ]
    assert no_authority_refusals, {
        "run_count": len(no_authority_state["runs"]),
        "messages": [
            {key: item.get(key) for key in ("sender", "type", "diagnostic")}
            for item in no_authority_state["messages"]
        ],
        "target_request_delta": len(requests) - len(no_authority_requests),
    }
    no_authority_refusal = no_authority_refusals[-1]
    assert no_authority_refusal["diagnostic"]["reason_code"] == (
        "approved_context_required"
    )
    assert no_authority_refusal["diagnostic"]["stage"] == "context"
    assert no_authority_refusal["diagnostic"]["execution_started"] is False
    assert not no_authority_state["runs"]
    assert requests == no_authority_requests
    no_authority_chat_evidence = {
        "case_id": no_authority_case,
        "reason_code": no_authority_refusal["diagnostic"]["reason_code"],
        "stage": no_authority_refusal["diagnostic"]["stage"],
        "capability": no_authority_refusal["diagnostic"]["capability"],
        "execution_started": no_authority_refusal["diagnostic"]["execution_started"],
        "run_count": len(no_authority_state["runs"]),
        "target_request_delta": len(requests) - len(no_authority_requests),
    }

    case_b_request_start = len(access_application.wire_requests)
    case_b = new_case()
    for key, value in (
        ("profile", profile["profile_id"]),
        ("principal", profile["principal_id"]),
    ):
        response = execute(
            client,
            headers,
            {**arguments(service, actor, case_b), "key": key, "value": value},
            "beescan_context",
        )
        assert response.json()["ok"], response.text
    objective = (
        "This synthetic fixture models horizontal privilege escalation on the user account page.\n"
        "Assess whether the resource for user 456 can be read under single-session authorization."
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
    guidance = service.conversations.view(case_b, actor)["access_guidance"]
    assert guidance["status"] == "access_required_login_form_observed", {
        key: guidance.get(key)
        for key in ("status", "reason", "login_form_detected", "anonymous_page_type")
    } | {
        "context": {
            key: service.conversations.read(case_b, actor)["context"].get(key)
            for key in ("profile", "principal")
        },
        "configured_profiles": len(settings["beescan"]["access_control"]["profiles"]),
    }
    assert case_b in service.conversations.login_forms
    from beeagent_module.interfaces.ui.conversation import workspace

    layout = workspace(service, {"run_id": case_b}, actor)["layout"][0]
    access_action = next(
        item["action"]
        for item in layout["composer"]["menu"]["items"]
        if item["id"] == "access"
    )
    access = execute(
        client,
        headers,
        {
            **access_action["args"],
            "principal": profile["principal_id"],
            "profile": profile["profile_id"],
            "kind": "credentials",
            "secret": "",
            "username": "lab-user",
            "password": "lab-password",
        },
        "beescan_access",
    )
    assert access.json()["ok"], access.text
    access_data = access.json()["data"]
    assert access_data.get("continued") is False, {
        key: access_data.get(key)
        for key in (
            "status",
            "reason",
            "continued",
            "login_verification_started",
            "continuation_reason",
            "continuation_stage",
            "continuation_error_code",
        )
    }
    assert access_data.get("login_verification_started") is True
    for _ in range(8):
        service.executor.submit(lambda: None).result(timeout=90)
    state_b = service.conversations.read(case_b, actor)
    assert len(state_b["runs"]) >= 2
    run_b = state_b["runs"][-1]["run_id"]
    assert service.inspect(run_b, actor)["status"] == "CANDIDATE"
    run_ids_b = [run["run_id"] for run in state_b["runs"]]
    login_outcomes_b = [
        message.get("diagnostic", {}).get("login_outcome")
        for message in state_b["messages"]
        if message.get("type") == "login_outcome"
        and message.get("diagnostic", {}).get("login_outcome", {}).get("status")
        == "login_confirmed_continuing"
    ]
    assert len(login_outcomes_b) == 1
    assert login_outcomes_b[0]["source_run_id"] in run_ids_b
    assert login_outcomes_b[0]["run_id"] == run_b
    assert login_outcomes_b[0]["source_run_id"] != run_b
    case_b_request_end = len(access_application.wire_requests)
    case_b_diagnostic = case_diagnostic(
        case_b, case_b_request_start, case_b_request_end
    )
    explicit_case = new_case()
    for key, value in (
        ("profile", profile["profile_id"]),
        ("principal", profile["principal_id"]),
    ):
        service.conversations.execute(
            "beescan_context",
            {
                **arguments(service, actor, explicit_case),
                "key": key,
                "value": value,
            },
            actor,
        )
    explicit = execute(
        client,
        headers,
        {
            **arguments(service, actor, explicit_case),
            "task": "Run Discovery within this Case's approved Scope.",
            "mode": "standard",
            "confirmation": "INVESTIGATE",
        },
        "beescan_investigate",
    )
    assert explicit.json()["ok"], explicit.text
    for _ in range(8):
        service.executor.submit(lambda: None).result(timeout=90)
    explicit_state = service.conversations.read(explicit_case, actor)
    assert len(explicit_state["runs"]) == 1
    explicit_run = explicit_state["runs"][0]["run_id"]
    assert service.inspect(explicit_run, actor)["status"] == "PARTIAL"
    assert explicit_case in service.conversations.login_forms
    case_a_request_start = len(access_application.wire_requests)
    case_a = new_case()
    for key, value in (
        ("profile", profile["profile_id"]),
        ("principal", profile["principal_id"]),
    ):
        service.conversations.execute(
            "beescan_context",
            {
                **arguments(service, actor, case_a),
                "key": key,
                "value": value,
            },
            actor,
        )
    from beeagent_module.interfaces.ui.conversation import workspace

    mode_field = next(
        field
        for field in workspace(service, {"run_id": case_a}, actor)["layout"][0][
            "composer"
        ]["fields"]
        if field["name"] == "mode"
    )
    assert mode_field["value"] == "standard"
    assert [item["value"] for item in mode_field["options"]] == [
        "standard",
        "deep",
    ]
    now = datetime.now(UTC)
    config["login_bootstrap"]["post_approvals"] = [
        {
            "case_id": case_a,
            "origin": probe.origin,
            "scope": probe.scope_id,
            "authority": probe.mission_id,
            "operator_ids": [actor["user_id"]],
            "method": "POST",
            "action": "/session",
            "identity_paths": ["/account"],
            "valid_from": (now - timedelta(minutes=1)).isoformat(),
            "expires_at": (now + timedelta(minutes=10)).isoformat(),
            "request_budget": 3,
        }
    ]
    for index in range(60):
        response = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_a),
                "message": (
                    "What can BeeScan do? Archived synthetic conversation "
                    f"message {index:02d}"
                ),
                "mode": "standard",
            },
            "beescan_send",
        )
        assert response.json()["ok"], response.text
        service.executor.submit(lambda: None).result(timeout=90)
    archived_view = service.conversations.view(case_a, actor, offset=0)
    assert archived_view["message_count"] > 100
    assert any(
        "Archived synthetic conversation message" in item["text"]
        for item in archived_view["messages"]
    ), archived_view["messages"]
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

    completion_gate = {"armed": False, "active": False}
    completion_release = threading.Event()
    original_finish = service.conversations.finish

    def delay_completion(invocation):
        if completion_gate["armed"]:
            completion_gate["armed"] = False
            completion_gate["active"] = True
            try:
                completion_release.wait()
            finally:
                completion_gate["active"] = False
        return original_finish(invocation)

    service.conversations.finish = delay_completion

    @app.post("/api/beescan/test-arm-completion")
    async def arm_completion():
        completion_release.clear()
        completion_gate["armed"] = True
        return {"ok": True}

    @app.post("/api/beescan/test-release-completion")
    async def release_completion():
        completion_release.set()
        return {"ok": True}

    @app.get("/api/beescan/test-state")
    async def test_state():
        state = service.conversations.read(case_a, actor)
        view = service.conversations.view(case_a, actor)
        from beeagent_module.interfaces.ui.conversation import presentation

        projected = presentation(view, "ru")
        return {
            "requests": len(requests),
            "posts": requests.count(("POST", "/session")),
            "login_form": case_a in service.conversations.login_forms,
            "runs": [item["run_id"] for item in state["runs"]],
            "cookie": view["session_states"]["cookie"],
            "processing": view["processing"],
            "status": view["status"],
            "message_offset": view["message_offset"],
            "message_count": view["message_count"],
            "presentation_complete": projected["complete"],
            "completion_delayed": completion_gate["active"],
            "execution_states": [
                {
                    "status": item.get("execution", {}).get("status"),
                    "progress": item.get("execution", {}).get("progress"),
                }
                for item in projected["messages"]
                if item.get("kind") == "execution"
            ],
            "visible_messages": [
                item.get("text", "") for item in projected["messages"]
            ],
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
        target_posts_before_browser = requests.count(("POST", "/session"))
        result = subprocess.run(
            ["node", str(driver), module, case_a, case_b, run_b, str(result_path)],
            text=True,
            capture_output=True,
            timeout=300,
        )
        if result.returncode:
            case_a_diagnostic = case_diagnostic(
                case_a, case_a_request_start, len(access_application.wire_requests)
            )
            raise AssertionError(
                "Browser E2E failed; sanitized Case A/B comparison: "
                + json.dumps(
                    {"case_a": case_a_diagnostic, "case_b": case_b_diagnostic},
                    sort_keys=True,
                )
                + "\n"
                + result.stderr[-4000:]
            )
        evidence = json.loads(result_path.read_text())
        case_a_diagnostic = case_diagnostic(
            case_a, case_a_request_start, len(access_application.wire_requests)
        )
        print(
            "BS22_CASE_DIAGNOSTICS "
            + json.dumps(
                {"case_a": case_a_diagnostic, "case_b": case_b_diagnostic},
                sort_keys=True,
            )
        )
        evidence["ai_execution"] = "configured_profile" if live_ai else "test_stub"
        evidence["no_authority_chat"] = no_authority_chat_evidence
        if os.environ.get("BEEAGENT_LIFECYCLE_HISTORY_ONLY") == "1":
            assert evidence["exceptions"] == []
            assert evidence["lifecycle_history"]["case_id"] == case_a
            assert evidence["lifecycle_history"]["login_post_delta"] == 1
            assert evidence["lifecycle_history"]["terminal_status"] == "PARTIAL"
            assert evidence["lifecycle_history"]["completion_delay_observed"] is True
            assert evidence["lifecycle_history"]["archived_message_indexes"] == list(
                range(60)
            )
            assert evidence["lifecycle_history"]["history_ids_unique"] is True
            assert evidence["lifecycle_history"]["reload_kept_case"] is True
            assert evidence["lifecycle_history"]["final_message_visible"] is True
            assert evidence["lifecycle_history"]["secrets_redacted_from_html"] is True
            assert sessions and all(
                session.closed
                and session.evidence["cleanup_verified"]
                and session.evidence["enforcement_verified"]
                for session in sessions
            )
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
                and b"sid=controlled" not in path.read_bytes()
                and b"controlled-single-session-token" not in path.read_bytes()
                for path in storage.rglob("*")
                if path.is_file()
            )
            return
        if live_ai:
            assert profile_name is not None, "Live AI profile was not resolved"
            evidence["ai_profile"] = profile_name
        if os.environ.get("BEEAGENT_DISCOVERY_ONLY") == "1":
            state_a = service.conversations.read(case_a, actor)
            assert evidence["case_a"] == case_a
            assert len(state_a["runs"]) == 1
            discovery_run = state_a["runs"][0]["run_id"]
            assert evidence["discovery_run"] == discovery_run
            assert service.inspect(discovery_run, actor)["status"] == "PARTIAL"
            assert evidence["pagination"]["message_count"] > 8
            assert (
                evidence["pagination"]["requests_after"]
                == evidence["pagination"]["requests_before"]
            )
            assert (
                evidence["pagination"]["runs_after"]
                == evidence["pagination"]["runs_before"]
            )
            assert evidence["pagination"]["reload_preserved_earlier_page"] is True
            assert evidence["live_network_rows"] > 0
            assert evidence["chat_hint_posts"] == [
                "Run Discovery within this Case's approved Scope.",
                "Check finding",
            ]
            assert (
                evidence["readonly_review"]["runs_after"]
                == evidence["readonly_review"]["runs_before"]
            )
            assert (
                evidence["readonly_review"]["target_requests_after"]
                == evidence["readonly_review"]["target_requests_before"]
            )
            assert requests.count(("POST", "/session")) == target_posts_before_browser
            assert evidence["exceptions"] == []
            assert all(Path(path).is_file() for path in evidence["screenshots"])
            _, snapshot = load_case(storage, discovery_run)
            snapshot.verify()
            assert all(
                secret not in result_path.read_text()
                for secret in (
                    "lab-password",
                    "sid=controlled",
                    "controlled-single-session-token",
                )
            )
            print(json.dumps({"browser_evidence": str(result_path)}))
            return
        assert evidence["case_a"] == case_a and evidence["case_b"] == case_b
        assert evidence["exceptions"] == []
        assert evidence["initial_nodes"] == 0 and evidence["initial_edges"] == 0
        assert evidence["authenticated_graph"]["run_id"] == evidence["run_a"]
        assert evidence["authenticated_graph"]["node_ids"]
        assert all(
            item.startswith("entity:")
            for item in evidence["authenticated_graph"]["node_ids"]
        )
        assert all(
            item.startswith("entity:") for item in evidence["case_a_view"]["node_ids"]
        )
        assert len(set(evidence["case_a_view"]["node_ids"])) == len(
            evidence["case_a_view"]["node_ids"]
        )
        assert evidence["case_a_view"]["labels"].count("/account") == 1
        assert evidence["inspector"]["response_status"] == 200
        assert evidence["inspector"]["request_count"] >= 1
        assert (
            evidence["graph_interactions"]["target_requests_before"]
            == evidence["graph_interactions"]["target_requests_after"]
        )
        assert evidence["viewport_checks"]["desktop_compact"]["viewport"] == 1440
        assert evidence["viewport_checks"]["mobile_compact"]["viewport"] == 390
        assert evidence["viewport_checks"]["mobile_expanded"]["viewport"] == 390
        assert all(Path(path).is_file() for path in evidence["screenshots"])
        state_a = service.conversations.read(case_a, actor)
        assert len(state_a["runs"]) >= 2
        assert (
            service.inspect(evidence["final_run_ids"][-1], actor)["status"]
            == "CANDIDATE"
        )
        assert requests.count(("POST", "/session")) == 2
        assert (
            "What did the saved discovery observations say about /account?"
            in ask_messages
        )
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
        completion_release.set()
        service.executor.shutdown(wait=True)
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()


def test_case_header_browser_acceptance(tmp_path, monkeypatch):
    import hashlib
    import hmac

    import uvicorn
    from fastapi import Request

    from beeagent_module.integrations.beescan import web as beescan_web
    from beeagent_module.integrations.beescan.web import _sign

    module = _playwright_core_module()
    if not module:
        pytest.skip("Run npm ci to enable Chromium acceptance")
    settings = web_settings(monkeypatch)
    storage = tmp_path / "case-header-storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("case-header"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    from beeagent_module.integrations.beescan import investigation

    monkeypatch.setattr(
        investigation,
        "_ai",
        lambda settings, name, facts, *args, **kwargs: (
            {"intent": "Ask"}
            if name == "conversation_intent"
            else {"answer": "Синтетическая проверка заголовка."}
            if name == "conversation_ask"
            else {}
        ),
    )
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
                json.dumps(
                    {
                        "title": metadata.get("title") or "Noname",
                        "archived": metadata.get("archived", False),
                        "mutation": metadata.get("mutation"),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest(),
        }

    case_a = service.conversations.create(
        {"nonce": service.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]
    case_b = service.conversations.create(
        {"nonce": service.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]
    assert (
        service.manage(
            "beescan_rename",
            {"case_id": case_b, "title": "Проверка IDOR"},
            actor,
        )["case_id"]
        == case_b
    )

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
    current_time = time.time()
    original_time = beescan_web.time.time
    try:
        beescan_web.time.time = lambda: current_time - 601
        expired_new_case_nonce = service.nonce(actor)
    finally:
        beescan_web.time.time = original_time
    try:
        service._run_id(actor, expired_new_case_nonce)
    except PermissionError as error:
        assert str(error) == "web_nonce_refused"
    else:
        raise AssertionError("The signed new Case nonce must be expired")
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
                expired_new_case_nonce,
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
    from fastapi import Request

    module = _playwright_core_module()
    if not module:
        pytest.skip("Run npm ci to enable Chromium acceptance")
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

    @app.post("/api/beescan/__test_login_refusal")
    async def test_login_refusal(request: Request):
        payload = await request.json()
        case_id = payload.get("case_id") if type(payload) is dict else None
        if type(case_id) is not str:
            return {"ok": False}
        with service.conversations.lock(case_id, actor):
            state = service.conversations.read(case_id, actor)
            service.conversations.append(
                state,
                "message",
                {
                    "id": "login-refused",
                    "sender": "host",
                    "text": "Login diagnostic refused.",
                    "timestamp": datetime.now(UTC).isoformat(),
                    "type": "login_outcome",
                    "source": "login-run",
                    "diagnostic": {
                        "login_outcome": {
                            "status": "login_session_unconfirmed",
                            "source_run_id": "login-run",
                            "run_id": None,
                            "reason": "anonymous_access_unconfirmed",
                            "session_reason": None,
                            "post_performed": True,
                        }
                    },
                },
                service.conversations.nonce(actor, case_id, state["revision"]),
                actor,
            )
        return {"ok": True, "revision": state["revision"]}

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
