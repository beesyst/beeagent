import json
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from beeagent_module.integrations.beescan import access_control as host
from beeagent_module.integrations.beescan import detection_runner, egress
from beeagent_module.integrations.beescan.detection import _persist
from beeagent_module.interfaces.ui.app import build_beeui_app
from tests.beescan_access_support import AccessApplication, make_test_profile
from tests.test_beescan_web import (
    authenticated,
    execute,
    payload,
    setup_app,
    web_report_payload,
    web_review_payload,
)


def test_login_form_observation_is_bounded_and_source_bound():
    from hashlib import sha256

    from beeagent_module.integrations.beescan.access_discovery import (
        observed_login_forms,
    )

    body = (
        '<form method="post" action="/session">'
        '<input name="account"><input type="password" name="pass">'
        '<input type="hidden" name="csrf" value="one-time">'
        "</form>"
    )
    assert observed_login_forms(body) == [
        {
            "action": "/session",
            "fields": [
                ("text", "account", ""),
                ("password", "pass", ""),
                ("hidden", "csrf", "one-time"),
            ],
            "source_sha256": sha256(body.encode()).hexdigest(),
        }
    ]
    assert observed_login_forms(body.replace('name="pass"', 'name="account"')) == []
    assert observed_login_forms(body.replace('method="post"', 'method="get"')) == []


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ('<form method="get" action="/session"></form>', "form_method_invalid"),
        ('<form method="post"></form>', "form_action_invalid"),
        (
            '<form method="post" action="/session" enctype="multipart/form-data"></form>',
            "form_enctype_invalid",
        ),
        (
            '<form method="post" action="/session"><input name="account"><input type="password" name="pass"><input type="file" name="file"></form>',
            "input_type_unsupported",
        ),
        (
            '<form method="post" action="/session"><input name="account"><input name="other"><input type="password" name="pass"></form>',
            "credential_cardinality_invalid",
        ),
        (
            '<form method="post" action="/search"><input name="query"><button>Search</button></form>',
            "unsupported_structure",
        ),
    ],
)
def test_login_form_observation_reports_bounded_structure_reason(body, reason):
    from beeagent_module.integrations.beescan.access_discovery import (
        observed_login_form_result,
    )

    forms, actual = observed_login_form_result(body)
    assert forms == []
    assert actual == reason


def test_login_form_observation_ignores_standard_submit_control():
    from beeagent_module.integrations.beescan.access_discovery import (
        observed_login_form_result,
    )

    forms, result = observed_login_form_result(
        '<form method="post" action="/session">'
        '<input name="username"><input type="password" name="password">'
        '<input type="hidden" name="csrf" value="bounded">'
        '<input type="submit" value="Sign in"></form>'
    )
    assert result == "registered"
    assert len(forms) == 1


def test_login_form_observation_selects_one_credential_form_among_post_forms():
    from beeagent_module.integrations.beescan.access_discovery import (
        observed_login_form_result,
    )

    forms, result = observed_login_form_result(
        '<form method="post" action="/search"><input name="query"></form>'
        '<form method="post" action="/session">'
        '<input name="username"><input type="password" name="password"></form>'
    )
    assert result == "registered"
    assert [form["action"] for form in forms] == ["/session"]


def test_login_form_observation_normalizes_username_input_type():
    from beeagent_module.integrations.beescan.access_discovery import (
        observed_login_form_result,
    )

    forms, result = observed_login_form_result(
        '<form method="post" action="/session">'
        '<input type="username" name="username">'
        '<input type="password" name="password">'
        '<input type="hidden" name="csrf" value="bounded">'
        '<input type="submit" value="Sign in"></form>'
    )
    assert result == "registered"
    assert forms[0]["fields"] == [
        ("text", "username", ""),
        ("password", "password", ""),
        ("hidden", "csrf", "bounded"),
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            "/records/one?token=secret&session=private&key=value#fragment",
            "/records/one",
        ),
        ("/records/one", "/records/one"),
    ],
)
def test_discovery_diagnostic_url_excludes_query_values(value, expected):
    from beeagent_module.integrations.beescan.access_discovery import (
        diagnostic_relative_url,
    )

    assert diagnostic_relative_url(value) == expected


@pytest.mark.parametrize(
    "path",
    ["/admin/destroy", "/admin/revoke", "/admin/grant", "/admin/deleteUser?id=owned"],
)
def test_discovery_refuses_destructive_administrative_links(path):
    from beeagent_module.integrations.beescan.access_discovery import safe_link

    assert safe_link("https://example.test", "/", path) is None


def prepare(
    tmp_path,
    monkeypatch,
    mode="vulnerable",
    relationship="horizontal",
    application=None,
):
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    from beescan.domain import web_investigation

    from beeagent_module.integrations.beescan import investigation

    monkeypatch.setattr(
        investigation, "_load_domain", lambda **_: (web_investigation, "a" * 40)
    )
    application = application or AccessApplication(mode, relationship)
    for name, value in zip(("A", "B"), application.tokens):
        monkeypatch.setenv("BEEAGENT_ACCESS_" + name, value)
    profile = make_test_profile(
        "http://127.0.0.1:18080", relationship, mode == "public"
    )
    settings["beescan"]["access_control"] = {"profiles": [profile]}
    settings["beescan"]["investigation"]["local_lab_enabled"] = True

    class ControlledEgress:
        def __init__(self, policy, *, artifacts, assessment_run_id, seconds):
            self.artifacts = artifacts
            self.run_id = assessment_run_id

        def start(self):
            pass

        def close(self):
            _persist(
                self.artifacts,
                "egress_lifecycle.json",
                {
                    "assessment_run_id": self.run_id,
                    "state": "closed",
                    "cleanup_verified": mode != "cleanup",
                    "enforcement_verified": True,
                },
            )

    def capture(
        policy, *, investigation, authentication, on_attempt, reauthorize, **kwargs
    ):
        reauthorize()
        on_attempt(True)
        status, body = application.get(investigation["relative_url"], authentication)
        return json.dumps(
            {
                "origin": policy.origin,
                "connected_ip": policy.connected_ip,
                "port": policy.port,
                "method": "GET",
                "relative_url": investigation["relative_url"],
                "request_count": 1,
                "status_code": status,
                "content_type": "text/html"
                if type(body) is str
                else "application/json",
                "body": body if type(body) is str else json.dumps(body),
                "complete": True,
            }
        ).encode()

    monkeypatch.setattr(egress, "ManagedEgress", ControlledEgress)
    monkeypatch.setattr(detection_runner, "run_detection_provider", capture)
    return settings, storage, app, application


@pytest.mark.parametrize("relationship", ["horizontal", "vertical"])
@pytest.mark.parametrize(
    "mode,expected",
    [
        ("vulnerable", "CANDIDATE"),
        ("denial_disclosure", "CANDIDATE"),
        ("anonymous_disclosure", "PARTIAL"),
        ("fixed", "NO_MATCH"),
        ("public", "NO_MATCH"),
        ("ambiguous", "PARTIAL"),
        ("expired", "REFUSED"),
        ("substituted", "REFUSED"),
        ("cleanup", "PARTIAL"),
        ("missing_private", "PARTIAL"),
    ],
)
def test_protected_comparison_and_reports(
    tmp_path, monkeypatch, relationship, mode, expected
):
    settings, storage, app, target = prepare(tmp_path, monkeypatch, mode, relationship)
    client, headers = authenticated(app)
    service = app.state.beeagent_adapter.beescan
    request = {
        **payload(app),
        "mode": "standard",
        "test_profile_id": "controlled-access",
    }
    started = execute(client, headers, request)
    assert started.json()["ok"], started.text
    case_id = started.json()["data"]["case_id"]
    service.executor.submit(lambda: None).result(timeout=10)
    view = service.inspect(case_id, {"user_id": "alice", "role": "operator"})
    assert view["status"] == expected, view
    assert view["evidence_authenticated"]
    assert view["request_count"] == len(target.requests)
    if expected == "REFUSED":
        assert all(path != "/records/b" for path, _ in target.requests)
    if mode not in {"expired", "substituted", "missing_private"}:
        assert len(target.requests) == 8
    if expected == "CANDIDATE":
        finding = view["findings"][0]["finding_id"]
        reviewed = execute(
            client, headers, web_review_payload(case_id, finding), "beescan_review"
        )
        assert reviewed.json()["ok"], reviewed.text
        review_id = reviewed.json()["data"]["review_id"]
        report = execute(
            client,
            headers,
            web_report_payload(case_id, finding, review_id, complete=True),
            "beescan_report_prepare",
        )
        assert report.json()["ok"], report.text
        assert report.json()["data"]["submission_eligible"]
        query = {
            "case_id": case_id,
            "finding_id": finding,
            "report_run_id": report.json()["data"]["report_run_id"],
            "format": "json",
            "download": "true",
        }
        exported = client.get("/api/beescan/report", params=query)
        assert exported.status_code == 200
        assert exported.json()["finding_type"] == "access_control"
        assert exported.json()["schema_version"] == 2
        assert (
            client.get(
                "/api/beescan/report", params={**query, "format": "markdown"}
            ).status_code
            == 200
        )
        bob, bob_headers = authenticated(app, "bob")
        assert bob.get("/api/beescan/report", params=query).status_code == 403
        assert not execute(
            bob,
            bob_headers,
            web_report_payload(case_id, finding, review_id),
            "beescan_report_prepare",
        ).json()["ok"]
        restarted = build_beeui_app(settings, logging.getLogger("restart"), storage)
        restarted.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(
            settings
        )
        restored, _ = authenticated(restarted)
        assert (
            restored.get("/api/beescan/report", params=query).content
            == exported.content
        )
        assert len(target.requests) == 8
        assert (
            client.get(
                "/beescan", params={"tab": "results", "run_id": case_id}
            ).status_code
            == 200
        )
        resumed = execute(
            client,
            headers,
            {
                **request,
                "case_id": case_id,
                "nonce": service.nonce({"user_id": "alice", "role": "operator"}),
            },
            "beescan_resume",
        )
        assert resumed.json()["ok"] and resumed.json()["data"]["reused"], resumed.text
        monkeypatch.setenv("BEEAGENT_ACCESS_B", "rotated-credential")
        refused = execute(
            client,
            headers,
            {
                **request,
                "case_id": case_id,
                "nonce": service.nonce({"user_id": "alice", "role": "operator"}),
            },
            "beescan_resume",
        )
        assert not refused.json()["ok"]
        assert len(target.requests) == 8
    else:
        assert not view["findings"]
    for path in storage.rglob("*"):
        if path.is_file():
            text = path.read_text()
            assert all(token not in text for token in target.tokens)
            assert all(obj["private"] not in text for obj in target.objects)
            assert "Authorization:" not in text
    service.executor.shutdown(wait=True)


@pytest.mark.parametrize(
    "fault", ["rotation", "dns", "timeout", "cancel", "malformed", "inexact"]
)
def test_interrupted_comparison_preserves_accounting(tmp_path, monkeypatch, fault):
    settings, storage, app, target = prepare(tmp_path, monkeypatch)
    original = detection_runner.run_detection_provider

    def interrupted(policy, **kwargs):
        if len(target.requests) == 4:
            if fault == "rotation":
                monkeypatch.setenv("BEEAGENT_ACCESS_A", "rotated")
                kwargs["reauthorize"]()
            if fault == "dns":
                from beeagent_module.integrations.beescan import http_runner

                monkeypatch.setattr(
                    http_runner, "resolve_addresses", lambda _: {"192.0.2.2"}
                )
                kwargs["reauthorize"]()
            if fault == "timeout":
                raise TimeoutError("timeout")
            if fault == "cancel":
                raise KeyboardInterrupt
            if fault == "inexact":
                kwargs["on_attempt"](None)
            raise ValueError("malformed_capture")
        return original(policy, **kwargs)

    monkeypatch.setattr(detection_runner, "run_detection_provider", interrupted)
    client, headers = authenticated(app)
    started = execute(
        client,
        headers,
        {**payload(app), "mode": "standard", "test_profile_id": "controlled-access"},
    )
    assert started.json()["ok"]
    service = app.state.beeagent_adapter.beescan
    service.executor.submit(lambda: None).result(timeout=10)
    view = service.inspect(
        started.json()["data"]["case_id"], {"user_id": "alice", "role": "operator"}
    )
    assert view["status"] in {"REFUSED", "TIMEOUT", "ERROR"}
    assert view["request_count"] == len(target.requests) == 4
    assert not view["request_count_exact"]
    assert not view["findings"]


@pytest.mark.parametrize(
    "fault",
    ["source_response_id", "session_id", "response_sha256", "receipt", "case_id"],
)
def test_authenticated_evidence_tamper_refused(tmp_path, monkeypatch, fault):
    settings, storage, app, target = prepare(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    started = execute(
        client,
        headers,
        {**payload(app), "mode": "standard", "test_profile_id": "controlled-access"},
    )
    service = app.state.beeagent_adapter.beescan
    service.executor.submit(lambda: None).result(timeout=10)
    case_id = started.json()["data"]["case_id"]
    root = storage / "runs" / case_id / "module-beescan"
    if fault == "receipt":
        path = root / "web_receipt.json"
        record = json.loads(path.read_text())
        record["signature"] = "0" * 64
    elif fault == "case_id":
        path = root / "case.json"
        record = json.loads(path.read_text())
        record["state"]["case_id"] = "foreign"
        record["sha256"] = host.digest(record["state"])
    else:
        path = root / "access_control.json"
        record = json.loads(path.read_text())
        record["execution"]["evidence"][5][fault] = (
            "f" * 64 if fault == "response_sha256" else "foreign"
        )
    path.write_text(json.dumps(record))
    with pytest.raises((ValueError, PermissionError)):
        service.inspect(case_id, {"user_id": "alice", "role": "operator"})
    assert len(target.requests) == 8


def test_csrf_principal_budget_and_unknown_ownership(tmp_path, monkeypatch):
    settings, storage, app, target = prepare(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    request = {
        **payload(app),
        "mode": "standard",
        "test_profile_id": "controlled-access",
    }
    assert execute(client, {}, request).status_code == 403
    for actor in ("viewer", "limited", "bob"):
        other, other_headers = authenticated(app, actor)
        nonce = app.state.beeagent_adapter.beescan.nonce(
            {"user_id": actor, "role": "viewer" if actor == "viewer" else "operator"}
        )
        assert not execute(other, other_headers, {**request, "nonce": nonce}).json()[
            "ok"
        ]
    settings["beescan"]["investigation"]["adaptive"]["max_requests"] = 7
    assert not execute(client, headers, request).json()["ok"]
    assert target.requests == []
    settings["beescan"]["investigation"]["adaptive"]["max_requests"] = 20
    settings["beescan"]["access_control"]["profiles"][0]["resource"][
        "expected_access"
    ] = None
    started = execute(client, headers, request)
    assert started.json()["ok"]
    service = app.state.beeagent_adapter.beescan
    service.executor.submit(lambda: None).result(timeout=10)
    view = service.inspect(
        started.json()["data"]["case_id"], {"user_id": "alice", "role": "operator"}
    )
    assert view["status"] == "PARTIAL" and not view["findings"]
    assert len(target.requests) == 5


@pytest.mark.parametrize(
    "change",
    [
        "duplicate",
        "missing",
        "origin",
        "expired",
        "operator",
        "ownership",
        "unknown_profile",
        "quick",
    ],
)
def test_authority_refuses_before_target(tmp_path, monkeypatch, change):
    settings, storage, app, target = prepare(tmp_path, monkeypatch)
    profile = settings["beescan"]["access_control"]["profiles"][0]
    request = {
        **payload(app),
        "mode": "standard",
        "test_profile_id": "controlled-access",
    }
    if change == "duplicate":
        monkeypatch.setenv("BEEAGENT_ACCESS_B", target.tokens[0])
    elif change == "missing":
        monkeypatch.delenv("BEEAGENT_ACCESS_B")
    elif change == "origin":
        request["target"] = "https://other.test"
    elif change == "expired":
        profile["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    elif change == "operator":
        profile["operator_ids"] = ["bob"]
    elif change == "ownership":
        profile["resource"]["owner_id"] = "foreign"
    elif change == "unknown_profile":
        request["test_profile_id"] = "unknown"
    else:
        request["mode"] = "quick"
    client, headers = authenticated(app)
    assert not execute(client, headers, request).json()["ok"]
    assert target.requests == []


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        True,
        {"profiles": None},
        {"profiles": [None]},
        {"profiles": [True]},
        {"profiles": [{}]},
    ],
)
def test_profile_fuzz_refusal(value):
    with pytest.raises(RuntimeError):
        host.validate_access_settings({"beescan": {"access_control": value}})


def test_single_session_profile_is_separate_from_two_principal_contract():
    now = datetime.now(UTC)
    profile = {
        "kind": "single_session",
        "profile_id": "single-session",
        "origin": "https://example.test",
        "operator_ids": ["alice"],
        "valid_from": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=1)).isoformat(),
        "authorization_reference": "authorization",
        "principal_id": "alice",
        "request_budget": 1,
        "seconds": 10,
        "read_only": True,
        "local_lab": False,
    }
    settings = {"beescan": {"access_control": {"profiles": [profile]}}}
    selected, credentials = host.select_profile(
        settings, "single-session", {"user_id": "alice"}, "https://example.test"
    )
    assert selected == profile and credentials == []


def test_eligible_single_session_profiles_require_unique_current_verification_authority():
    now = datetime.now(UTC)
    profile = {
        "kind": "single_session",
        "profile_id": "verified-session",
        "origin": "https://example.test",
        "operator_ids": ["alice"],
        "valid_from": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "authorization_reference": "discovery-approval",
        "verification_authorization_reference": "verification-approval",
        "principal_id": "alice-account",
        "request_budget": 1,
        "verification_request_budget": 3,
        "seconds": 60,
        "read_only": True,
        "local_lab": False,
    }
    actor = {"user_id": "alice"}

    def select(records, *, origin=profile["origin"], principal_id="alice-account"):
        return host.eligible_single_session_profiles(
            {"beescan": {"access_control": {"profiles": records}}},
            actor,
            origin,
            principal_id,
        )

    assert select([profile]) == [profile["profile_id"]]
    assert select([]) == []
    assert select([profile], origin="https://other.test") == []
    assert select([profile], principal_id="other-account") == []
    assert select([{**profile, "operator_ids": ["bob"]}]) == []
    no_verification_grant = {
        key: value
        for key, value in profile.items()
        if key
        not in {
            "verification_authorization_reference",
            "verification_request_budget",
        }
    }
    assert select([no_verification_grant]) == []
    with pytest.raises(
        ValueError, match="invalid_single_session_verification_authority"
    ):
        select([{**profile, "verification_request_budget": 2}])
    assert (
        select(
            [
                {
                    **profile,
                    "valid_from": (now - timedelta(minutes=10)).isoformat(),
                    "expires_at": (now - timedelta(minutes=1)).isoformat(),
                }
            ]
        )
        == []
    )
    ambiguous = [profile, {**profile, "profile_id": "second-session"}]
    assert len(select(ambiguous)) == 2


@pytest.mark.parametrize("value", [None, False, 0, [], {}])
def test_malformed_profile_selection_has_no_fallback(tmp_path, monkeypatch, value):
    _, _, app, target = prepare(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    with pytest.raises(ValueError):
        service.start(
            "beescan_start",
            {**payload(app), "mode": "standard", "test_profile_id": value},
            {"user_id": "alice", "role": "operator"},
        )
    assert not target.requests


def test_comparison_obeys_current_capture_limits(tmp_path, monkeypatch):
    import time

    settings, _, app, _ = prepare(tmp_path, monkeypatch)
    settings["beescan"]["investigation"].update(body_bytes_max=1024, timeout_seconds=2)
    original = detection_runner.run_detection_provider
    observed = []

    def bounded(policy, **kwargs):
        observed.append(
            (
                kwargs["investigation"]["body_bytes_max"],
                kwargs["deadline"] - time.monotonic(),
            )
        )
        return original(policy, **kwargs)

    monkeypatch.setattr(detection_runner, "run_detection_provider", bounded)
    service = app.state.beeagent_adapter.beescan
    service.start(
        "beescan_start",
        {**payload(app), "mode": "standard", "test_profile_id": "controlled-access"},
        {"user_id": "alice", "role": "operator"},
    )
    service.executor.submit(lambda: None).result(timeout=10)
    assert observed and all(size == 1024 and seconds <= 2 for size, seconds in observed)


@pytest.mark.parametrize("exclusion", ["127.0.0.1", "127.0.0.0/8"])
def test_local_profile_cannot_override_server_exclusion(
    tmp_path, monkeypatch, exclusion
):
    settings, _, app, target = prepare(tmp_path, monkeypatch)
    settings["beescan"]["target_policy"] = {"excluded_targets": [exclusion]}
    client, headers = authenticated(app)
    result = execute(
        client,
        headers,
        {**payload(app), "mode": "standard", "test_profile_id": "controlled-access"},
    )
    service = app.state.beeagent_adapter.beescan
    service.executor.submit(lambda: None).result(timeout=10)
    assert result.json()["ok"], result.text
    view = service.inspect(
        result.json()["data"]["case_id"], {"user_id": "alice", "role": "operator"}
    )
    assert view["status"] == "REFUSED", view
    assert not target.requests


def test_skipped_denial_body_cannot_complete_negative(tmp_path, monkeypatch):
    _, _, app, _ = prepare(tmp_path, monkeypatch, "fixed")
    original = detection_runner.run_detection_provider

    def skipped(policy, **kwargs):
        capture = json.loads(original(policy, **kwargs))
        if capture["status_code"] == 403:
            capture.pop("body")
            capture.pop("content_type")
            capture["skip_reason"] = "unsupported_response_type"
        return json.dumps(capture).encode()

    monkeypatch.setattr(detection_runner, "run_detection_provider", skipped)
    service = app.state.beeagent_adapter.beescan
    result = service.start(
        "beescan_start",
        {**payload(app), "mode": "standard", "test_profile_id": "controlled-access"},
        {"user_id": "alice", "role": "operator"},
    )
    service.executor.submit(lambda: None).result(timeout=10)
    assert (
        service.inspect(result["case_id"], {"user_id": "alice", "role": "operator"})[
            "status"
        ]
        == "PARTIAL"
    )


@pytest.mark.parametrize("relationship", ["horizontal", "vertical"])
@pytest.mark.parametrize("alternate", [False, True])
@pytest.mark.parametrize(
    "mode,expected",
    [
        ("vulnerable", "CANDIDATE"),
        ("fixed", "NO_MATCH"),
        ("public", "NO_MATCH"),
        ("ambiguous", "PARTIAL"),
        ("no_owner", "PARTIAL"),
        ("html", "CANDIDATE"),
        ("login", "PARTIAL"),
        ("multiple", "CANDIDATE"),
        ("expired", "REFUSED"),
        ("substituted", "PARTIAL"),
    ],
)
def test_autonomous_discovery_workflow(
    tmp_path, monkeypatch, relationship, alternate, mode, expected
):
    from tests.beescan_access_support import AutonomousApplication, autonomous_profile

    target = AutonomousApplication(mode, relationship, alternate)
    settings, storage, app, _ = prepare(tmp_path, monkeypatch, application=target)
    settings["beescan"]["access_control"]["profiles"] = [
        autonomous_profile("http://127.0.0.1:18080", relationship)
    ]
    settings["beescan"]["investigation"]["timeout_seconds"] = 60
    client, headers = authenticated(app)
    service = app.state.beeagent_adapter.beescan
    request = {**payload(app), "mode": "deep", "test_profile_id": "controlled-access"}
    start = execute(client, headers, request)
    assert start.json()["ok"], start.text
    case_id = start.json()["data"]["case_id"]
    service.executor.submit(lambda: None).result(timeout=20)
    view = service.inspect(case_id, {"user_id": "alice", "role": "operator"})
    assert view["status"] == expected, view
    assert view["evidence_authenticated"]
    assert view["request_count"] == len(target.requests) <= 20
    root = storage / "runs" / case_id / "module-beescan"
    state = json.loads((root / "case.json").read_text())["state"]
    assert state["schema_version"] == 6
    if mode == "multiple":
        assert len(state["comparisons"]) == 2
        assert len(target.requests) == 20
    if expected == "CANDIDATE":
        finding = view["findings"][0]["finding_id"]
        reviewed = execute(
            client, headers, web_review_payload(case_id, finding), "beescan_review"
        )
        assert reviewed.json()["ok"], reviewed.text
        report = execute(
            client,
            headers,
            web_report_payload(
                case_id, finding, reviewed.json()["data"]["review_id"], complete=True
            ),
            "beescan_report_prepare",
        )
        assert report.json()["ok"], report.text
        query = {
            "case_id": case_id,
            "finding_id": finding,
            "report_run_id": report.json()["data"]["report_run_id"],
            "format": "json",
            "download": "true",
        }
        downloaded = client.get("/api/beescan/report", params=query)
        assert (
            downloaded.status_code == 200 and downloaded.json()["submission_eligible"]
        )
        before = len(target.requests)
        restarted = build_beeui_app(settings, logging.getLogger("restart"), storage)
        restarted.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(
            settings
        )
        restored, _ = authenticated(restarted)
        assert (
            restored.get("/api/beescan/report", params=query).content
            == downloaded.content
        )
        assert len(target.requests) == before
    for path in storage.rglob("*"):
        if path.is_file():
            assert all(token not in path.read_text() for token in target.tokens)
            assert all(
                str(body.get("private", "never-present-value")) not in path.read_text()
                for _, _, _, body in target.resources
            )
    service.executor.shutdown(wait=True)


@pytest.mark.parametrize(
    "mode,expected_count", [("quick", 2), ("standard", 12), ("deep", 20)]
)
def test_autonomous_effort_and_unknown_authorization(
    tmp_path, monkeypatch, mode, expected_count
):
    from tests.beescan_access_support import AutonomousApplication, autonomous_profile

    target = AutonomousApplication("multiple")
    settings, _, app, _ = prepare(tmp_path, monkeypatch, application=target)
    profile = autonomous_profile("http://127.0.0.1:18080")
    settings["beescan"]["access_control"]["profiles"] = [profile]
    client, headers = authenticated(app)
    service = app.state.beeagent_adapter.beescan
    started = execute(
        client,
        headers,
        {**payload(app), "mode": mode, "test_profile_id": profile["profile_id"]},
    )
    assert started.json()["ok"]
    service.executor.submit(lambda: None).result(timeout=20)
    view = service.inspect(
        started.json()["data"]["case_id"], {"user_id": "alice", "role": "operator"}
    )
    assert len(target.requests) == view["request_count"] == expected_count
    assert view["status"] == ("CANDIDATE" if mode == "deep" else "PARTIAL")
    profile["expectation"] = "unknown"
    before = len(target.requests)
    started = execute(
        client,
        headers,
        {**payload(app), "mode": "deep", "test_profile_id": profile["profile_id"]},
    )
    service.executor.submit(lambda: None).result(timeout=20)
    view = service.inspect(
        started.json()["data"]["case_id"], {"user_id": "alice", "role": "operator"}
    )
    assert view["status"] == "PARTIAL"
    assert len(target.requests) - before == 4
    assert view["reason"] == "authorization_expectation_required"
    service.executor.shutdown(wait=True)


def test_autonomous_html_json_links_and_source_limits():
    from beeagent_module.integrations.beescan.access_discovery import observe, safe_link

    principal = {"account_id": "account-a", "role": "user"}
    identity, objects, links = observe(
        '<a href="/api"></a><form method="get" action="/read">'
        '<input name="id" value="123"></form>'
        '<form method="post" action="/write"></form>'
        '<a href="https://foreign.test/private">bad</a>',
        "text/html",
        "https://app.test",
        "/",
        principal,
    )
    assert identity is None and not objects and links == ["/api", "/read?id=123"]
    identity, objects, links = observe(
        '<input name="account_id" value="account-a">'
        '<input name="visibility" value="private">'
        '<input name="display_name" value="Alice">'
        '<a href="/account?id=account-a">Account</a>',
        "text/html",
        "https://app.test",
        "/",
        principal,
    )
    assert identity == ("/", "input[identity-field]", "", "account-a")
    assert links == ["/account?id=account-a"]
    assert objects == [
        {
            "url": "/account?id=account-a",
            "object_key": "id",
            "object_selector": "input[name=account_id]",
            "id": "account-a",
            "owner": "account-a",
            "owner_selector": "input[name=account_id]",
            "fields": ("display_name",),
            "visibility": "private",
            "type": "account",
        }
    ]

    for body in (
        "<p>Your username is: <strong>account-a</strong></p>",
        '<input name="username" value="account-a">',
        "<dl><dt>Username</dt><dd>account-a</dd></dl>",
        "<p>Your username is: <strong>other-user</strong></p>",
    ):
        identity, objects, _ = observe(
            body,
            "text/html",
            "https://app.test",
            "/my-account",
            principal,
        )
        if body == "<p>Your username is: <strong>account-a</strong></p>":
            assert identity == (
                "/my-account",
                "p[username]",
                "identity_marker",
                "account-a",
            )
        else:
            assert identity is None
        assert not objects
    identity, objects, _ = observe(
        "<dl><dt>Account ID</dt><dd>account-a</dd>"
        "<dt>Username</dt><dd>account-a</dd>"
        "<dt>Visibility</dt><dd>private</dd>"
        "<dt>Display name</dt><dd>Alice</dd></dl>"
        '<a href="/account?id=account-a">Account</a>',
        "text/html",
        "https://app.test",
        "/",
        principal,
    )
    assert identity == (
        "/",
        "dl[identity-field]",
        "",
        "account-a",
    )
    assert objects == [
        {
            "url": "/account?id=account-a",
            "object_key": "id",
            "object_selector": "dl[dt=account id]",
            "id": "account-a",
            "owner": "account-a",
            "owner_selector": "dl[dt=account id]",
            "fields": ("username", "display_name"),
            "visibility": "private",
            "type": "account",
        }
    ]
    identity, objects, _ = observe(
        '<input name="account_id" value="account-a">'
        '<input name="visibility" value="public">'
        '<input name="display_name" value="Alice">'
        '<a href="/account?id=account-a">Account</a>',
        "text/html",
        "https://app.test",
        "/",
        principal,
    )
    assert identity == ("/", "input[identity-field]", "", "account-a")
    assert not objects
    identity, objects, links = observe(
        "<dl><dt>Account ID</dt><dd>account-a</dd>"
        "<dt>Visibility</dt><dd>private</dd>"
        "<dt>Display name</dt><dd>Alice</dd></dl>"
        '<a href="/account?id=account-a">Account</a>',
        "text/html",
        "https://app.test",
        "/",
        principal,
    )
    assert identity == (
        "/",
        "dl[identity-field]",
        "",
        "account-a",
    )
    assert links == ["/account?id=account-a"]
    assert objects == [
        {
            "url": "/account?id=account-a",
            "object_key": "id",
            "object_selector": "dl[dt=account id]",
            "id": "account-a",
            "owner": "account-a",
            "owner_selector": "dl[dt=account id]",
            "fields": ("display_name",),
            "visibility": "private",
            "type": "account",
        }
    ]
    _, _, links = observe(
        '<link rel="stylesheet" href="/static/app.css"><a href="/api">API</a>',
        "text/html",
        "https://app.test",
        "/",
        principal,
    )
    assert links == ["/api"]
    for path in (
        "/delete?id=1",
        "/read?token=value",
        "https://foreign.test/path",
        "/../private",
        "/read?id=1&id=2",
    ):
        assert safe_link("https://app.test", "/", path) is None
    _, _, links = observe(
        json.dumps(
            {
                "openapi": "3.0.0",
                "paths": {
                    "/inventory": {"get": {"x-readOnly": True}},
                    "/write": {"post": {}},
                    "/objects/{id}": {"get": {"x-readOnly": True}},
                },
            }
        ),
        "application/json",
        "https://app.test",
        "/",
        principal,
    )
    assert links == ["/inventory"]
    with pytest.raises(ValueError):
        observe(
            json.dumps({"items": [{}] * 33}),
            "application/json",
            "https://app.test",
            "/",
            principal,
        )


def test_ordinary_html_table_identity_is_not_session_proof():
    from beeagent_module.integrations.beescan.access_discovery import observe

    principal = {"account_id": "account-a", "role": "user"}
    identity, objects, _ = observe(
        '<a href="/logout">Sign out</a><table><tr><th>Username</th>'
        "<td>account-a</td></tr></table>",
        "text/html",
        "https://app.test",
        "/my-account",
        principal,
    )
    assert identity == (
        "/my-account",
        "table[th=username]",
        "identity_marker",
        "account-a",
    )
    assert not objects
    for body in (
        "<table><tr><th>Username</th><td>other-user</td></tr></table>",
        "<table><tr><th>Username</th><td>account-a</td></tr>"
        "<tr><th>Username</th><td>other-user</td></tr></table>",
    ):
        identity, _, _ = observe(
            body,
            "text/html",
            "https://app.test",
            "/my-account",
            principal,
        )
        assert identity is None
    identity, _, _ = observe(
        "<p>Your username is account-a</p>",
        "text/html",
        "https://app.test",
        "/my-account",
        principal,
    )
    assert identity is None


def test_ordinary_html_paragraph_identity_is_separate_from_session_proof():
    from beeagent_module.integrations.beescan.access_discovery import observe

    principal = {"account_id": "wiener", "role": "user"}
    cue = '<a href="/logout">Log out</a>'

    def identity(body):
        result, _, _ = observe(
            body,
            "text/html",
            "https://app.test",
            "/my-account?tab=profile",
            principal,
        )
        return result

    assert identity(cue + "<p>Your username is: <strong>wiener</strong></p>") == (
        "/my-account?tab=profile",
        "p[username]",
        "identity_marker",
        "wiener",
    )
    assert identity("<p>Your username is: <strong>wiener</strong></p>") == (
        "/my-account?tab=profile",
        "p[username]",
        "identity_marker",
        "wiener",
    )
    assert identity(
        '<a href="https://outside.test/logout">Log out</a>'
        "<p>Your username is: <strong>wiener</strong></p>"
    ) == ("/my-account?tab=profile", "p[username]", "identity_marker", "wiener")
    assert identity(cue + "<p>Your username is: other-user</p>") is None
    assert (
        identity(
            cue
            + "<p>Your username is: wiener</p>"
            + "<p>Your username is: other-user</p>"
        )
        is None
    )
    assert (
        identity(
            cue
            + "<table><tr><th>Username</th><td>other-user</td></tr></table>"
            + "<p>Your username is: wiener</p>"
        )
        is None
    )


def test_html_observation_separates_visible_identity_logout_and_private_data():
    from beeagent_module.integrations.beescan.access_discovery import observe

    principal = {"account_id": "wiener", "role": "user"}
    public = {}
    identity, _, _ = observe(
        '<a href="/logout">Log out</a><p>Your username is: <strong>wiener</strong></p>',
        "text/html",
        "https://app.test",
        "/my-account?user=wiener",
        principal,
        diagnostic=public,
    )
    assert identity is not None
    assert {
        key: public[key]
        for key in (
            "identity_marker_sources",
            "expected_principal_matches",
            "logout_cue_present",
            "identity_visible_in_response",
            "private_data_observed",
        )
    } == {
        "identity_marker_sources": ["p[username]"],
        "expected_principal_matches": True,
        "logout_cue_present": True,
        "identity_visible_in_response": True,
        "private_data_observed": False,
    }
    exposed = {}
    observe(
        '<a href="/logout">Log out</a>'
        "<p>Your username is: <strong>wiener</strong></p>"
        "<p>Your API key is: <strong>fixture-secret</strong></p>",
        "text/html",
        "https://app.test",
        "/my-account",
        principal,
        diagnostic=exposed,
    )
    assert exposed["identity_visible_in_response"] is True
    assert exposed["private_field_detected"] is True
    assert exposed["private_data_exposure_confirmed"] is False
    assert exposed["private_data_observed"] is False


def test_unowned_container_field_is_detected_but_not_confirmed_as_exposure():
    from beeagent_module.integrations.beescan.access_discovery import observe

    principal = {"account_id": "wiener", "role": "user"}
    diagnostic = {}
    body = (
        '<nav><a href="/logout">Log out</a></nav>'
        "<main><p>Your username is: wiener</p>"
        '<div data-beescan-owner-id="carlos">'
        "Your API Key is: TEST_ONLY_FOREIGN_VALUE"
        "</div></main>"
    )
    identity, objects, _ = observe(
        body,
        "text/html",
        "https://app.test",
        "/my-account?id=wiener",
        principal,
        diagnostic=diagnostic,
    )

    assert identity is not None
    assert objects == []
    assert diagnostic["private_field_detected"] is True
    assert diagnostic["private_data_exposure_confirmed"] is False
    assert diagnostic["private_data_observed"] is False


def test_owned_container_field_confirms_anonymous_private_exposure():
    from beeagent_module.integrations.beescan.access_discovery import observe

    diagnostic = {}
    observe(
        '<nav><a href="/logout">Log out</a></nav>'
        "<main><p>Your username is: wiener</p>"
        "<div>Your API Key is: TEST_ONLY_OWN_VALUE</div></main>",
        "text/html",
        "https://app.test",
        "/my-account?id=wiener",
        {"account_id": "wiener", "role": "user"},
        diagnostic=diagnostic,
    )

    assert diagnostic["private_field_detected"] is True
    assert diagnostic["private_data_exposure_confirmed"] is True
    assert diagnostic["private_data_observed"] is True


def test_account_query_must_match_principal_to_confirm_private_exposure():
    from beeagent_module.integrations.beescan.access_discovery import observe

    diagnostic = {}
    identity, objects, _ = observe(
        '<nav><a href="/logout">Log out</a></nav>'
        "<main><p>Your username is: wiener</p>"
        "<div>Your API Key is: TEST_ONLY_VALUE</div></main>",
        "text/html",
        "https://app.test",
        "/my-account?id=carlos",
        {"account_id": "wiener", "role": "user"},
        diagnostic=diagnostic,
    )

    assert identity is not None
    assert objects == []
    assert diagnostic["private_field_detected"] is True
    assert diagnostic["private_field_owner_matches"] is False
    assert diagnostic["private_data_exposure_confirmed"] is False


def test_query_account_observation_requires_bound_identity_and_private_field():
    from beeagent_module.integrations.beescan.access_discovery import observe

    body = (
        '<a href="/logout">Log out</a>'
        "<p>Your username is: <strong>wiener</strong></p>"
        "<p>Your API Key is: <strong>api-key-canary</strong></p>"
    )
    identity, objects, _ = observe(
        body,
        "text/html",
        "https://app.test",
        "/my-account?id=wiener",
        {"account_id": "wiener", "role": "user"},
    )
    assert identity == (
        "/my-account?id=wiener",
        "p[username]",
        "identity_marker",
        "wiener",
    )
    assert objects == [
        {
            "url": "/my-account?id=wiener",
            "object_key": "id",
            "object_selector": "query[id]",
            "id": "wiener",
            "owner": "wiener",
            "owner_selector": "p[username]",
            "fields": ("api_key",),
            "visibility": "private",
            "type": "account",
        }
    ]
    assert "api-key-canary" not in repr(objects)


def test_ordinary_html_table_discovers_owned_private_account_without_beescan_attributes():
    from beeagent_module.integrations.beescan.access_discovery import observe

    body = (
        '<nav><a href="/logout">Log out</a></nav>'
        "<table><tbody>"
        "<tr><th>Username</th><td>wiener</td></tr>"
        "<tr><th>API Key</th><td>synthetic-private-value</td></tr>"
        "</tbody></table>"
    )
    diagnostic = {}
    identity, objects, _ = observe(
        body,
        "text/html",
        "https://app.test",
        "/my-account?id=wiener",
        {"account_id": "wiener", "role": "user"},
        diagnostic=diagnostic,
    )

    assert identity == (
        "/my-account?id=wiener",
        "table[th=username]",
        "identity_marker",
        "wiener",
    )
    assert len(objects) == 1
    assert objects[0]["id"] == "wiener"
    assert objects[0]["owner"] == "wiener"
    assert objects[0]["fields"] == ("api_key",)
    assert diagnostic["owned_private_object_count"] == 1
    assert "synthetic-private-value" not in repr(objects)


def test_heading_account_page_discovers_owned_private_account_without_beescan_attributes():
    from beeagent_module.integrations.beescan.access_discovery import observe

    principal = "operator-17"
    private_value = "synthetic-private-api-key"
    body = (
        '<nav><a href="/logout">Log out</a></nav>'
        "<main><h1>My account</h1>"
        f"<p>Your username is: <strong>{principal}</strong></p>"
        f"<h3>Your API Key is: <code>{private_value}</code></h3>"
        f'<a href="/my-account?id={principal}">My account</a></main>'
    )
    identity, objects, links = observe(
        body,
        "text/html",
        "https://app.test",
        "/my-account?id=operator-17",
        {"account_id": principal, "role": "user"},
    )

    assert identity == (
        "/my-account?id=operator-17",
        "p[username]",
        "identity_marker",
        principal,
    )
    assert len(objects) == 1
    assert objects[0]["owner"] == principal
    assert objects[0]["fields"] == ("api_key",)
    assert "/my-account?id=operator-17" in links
    assert private_value not in repr(objects)


def test_ordinary_html_binds_opaque_account_id_to_authenticated_identity_link():
    from beeagent_module.integrations.beescan.access_discovery import observe

    principal = "operator-17"
    object_id = "d2b46b86-0564-4a43-a804-682ad8a6a5a1"
    private_value = "synthetic-private-api-key"
    path = "/my-account?id=" + object_id
    body = (
        '<nav><a href="/logout">Log out</a></nav>'
        "<main><h1>My account</h1>"
        f"<p>Your username is: <strong>{principal}</strong></p>"
        f"<h3>Your API Key is: <code>{private_value}</code></h3>"
        f'<a href="{path}">My account</a></main>'
    )
    diagnostic = {}
    identity, objects, _ = observe(
        body,
        "text/html",
        "https://app.test",
        path,
        {"account_id": principal, "role": "user"},
        diagnostic=diagnostic,
    )

    assert identity[3] == principal
    assert len(objects) == 1
    assert objects[0]["id"] == object_id
    assert objects[0]["owner"] == principal
    assert diagnostic["owned_private_object_count"] == 1
    assert diagnostic["private_data_exposure_confirmed"] is True
    assert private_value not in repr(objects)


def test_ordinary_html_linked_opaque_foreign_identity_is_not_owned():
    from beeagent_module.integrations.beescan.access_discovery import observe

    foreign_id = "bd80b115-77f5-4c32-8629-76c795ac9959"
    path = "/my-account?id=" + foreign_id
    diagnostic = {}
    identity, objects, _ = observe(
        '<nav><a href="/logout">Log out</a></nav>'
        "<main><p>Your username is: carlos</p>"
        "<div>Your API Key is: synthetic-private-value</div>"
        f'<a href="{path}">My account</a></main>',
        "text/html",
        "https://app.test",
        path,
        {"account_id": "operator-17", "role": "user"},
        diagnostic=diagnostic,
    )

    assert identity is None
    assert objects == []
    assert diagnostic["owned_private_object_count"] == 0
    assert diagnostic["private_data_exposure_confirmed"] is False


def test_article_author_identity_is_bound_to_opaque_user_id_link():
    from beeagent_module.integrations.beescan.access_discovery import observe

    object_id = "da4c958f-82bc-43f1-a2af-5a51e8e9893b"
    diagnostic = {}
    _, objects, _ = observe(
        "<article><span>Author:</span>"
        f'<a href="/authors?userId={object_id}">carlos</a>'
        "</article>",
        "text/html",
        "https://app.test",
        "/blogs",
        {"account_id": "operator-17", "role": "user"},
        diagnostic=diagnostic,
    )

    relation = next(item for item in objects if item.get("relation_kind"))
    assert relation["id"] == object_id
    assert relation["owner"] == "carlos"
    assert relation["relation_status"] == "observed"
    assert relation["fields"] == ()
    assert diagnostic["author_link_status"] == "observed"
    assert object_id not in repr(diagnostic)


def test_discovery_prioritizes_confirmed_identity_and_author_links():
    from beeagent_module.integrations.beescan.access_discovery import observe

    object_id = "opaque-author-reference"
    _, _, links = observe(
        '<a href="/products">Products</a>'
        '<link rel="stylesheet" href="/static/app.css">'
        '<a href="/accounts?uid=own">Account identity</a>'
        '<a href="/accounts/related">Related resources</a>'
        "<article><span>Author:</span>"
        f'<a href="/authors?userId={object_id}">writer</a></article>',
        "text/html",
        "https://app.test",
        "/",
        {"account_id": "operator-17", "role": "user"},
    )

    assert links[:3] == [
        "/accounts?uid=own",
        "/accounts/related",
        "/authors?userId=" + object_id,
    ]
    assert links.index("/products") > 2


@pytest.mark.parametrize("container", ["div", "section", "p"])
def test_author_identity_link_is_bound_in_unique_ordinary_html_container(container):
    from beeagent_module.integrations.beescan.access_discovery import observe

    object_id = "da4c958f-82bc-43f1-a2af-5a51e8e9893b"
    diagnostic = {}
    if container == "p":
        body = f'<p>Author: <a href="/authors?userId={object_id}">carlos</a></p>'
    else:
        body = (
            f"<{container}><span>Author:</span>"
            f'<a href="/authors?userId={object_id}">carlos</a>'
            f"</{container}>"
        )
    _, objects, _ = observe(
        body,
        "text/html",
        "https://app.test",
        "/blogs",
        {"account_id": "operator-17", "role": "user"},
        diagnostic=diagnostic,
    )

    relation = next(item for item in objects if item.get("relation_kind"))
    assert relation["id"] == object_id
    assert relation["owner"] == "carlos"
    assert relation["object_selector"] == f"{container}[author_link]"
    assert relation["relation_status"] == "observed"
    assert diagnostic["author_link_status"] == "observed"
    assert object_id not in repr(diagnostic)


def test_conflicting_article_author_identity_mappings_are_ambiguous():
    from beeagent_module.integrations.beescan.access_discovery import observe

    first_id = "da4c958f-82bc-43f1-a2af-5a51e8e9893b"
    second_id = "4da06b10-3023-46fd-af7c-b3daa6959e4c"
    diagnostic = {}
    _, objects, _ = observe(
        "<article><span>Author:</span>"
        f'<a href="/authors?userId={first_id}">carlos</a></article>'
        "<article><span>Author:</span>"
        f'<a href="/authors?userId={second_id}">carlos</a></article>',
        "text/html",
        "https://app.test",
        "/blogs",
        {"account_id": "operator-17", "role": "user"},
        diagnostic=diagnostic,
    )

    relations = [item for item in objects if item.get("relation_kind")]
    assert len(relations) == 2
    assert {item["relation_status"] for item in relations} == {"ambiguous"}
    assert diagnostic["author_link_status"] == "ambiguous"


def test_independent_author_mapping_survives_an_unresolved_neighboring_block():
    from beeagent_module.integrations.beescan.access_discovery import observe

    diagnostic = {}
    _, objects, _ = observe(
        "<article><div><span>By writer</span>"
        '<a href="/members?userId=writer-1">writer</a></div></article>'
        "<article><span>By editor</span>"
        '<a href="https://foreign.test/members?userId=editor-2">editor</a>'
        "</article>",
        "text/html",
        "https://app.test",
        "/blogs",
        {"account_id": "operator-17", "role": "user"},
        diagnostic=diagnostic,
    )

    relation = next(item for item in objects if item.get("relation_kind"))
    assert relation["id"] == "writer-1"
    assert relation["relation_status"] == "observed"
    assert diagnostic["author_mapping_diagnostic"]["reason_code"] == (
        "author_url_invalid"
    )


def test_nested_author_block_is_not_repeated_by_ancestor_containers():
    from beeagent_module.integrations.beescan.access_discovery import observe

    diagnostic = {}
    _, objects, _ = observe(
        "<div><section><article><div>By writer "
        '<a href="/members?userId=writer-1">writer</a></div>'
        "</article></section></div>",
        "text/html",
        "https://app.test",
        "/blogs",
        {"account_id": "operator-17", "role": "user"},
        diagnostic=diagnostic,
    )

    relations = [item for item in objects if item.get("relation_kind")]
    assert len(relations) == 1
    assert relations[0]["relation_status"] == "observed"
    assert diagnostic["author_link_count"] == 1


def test_conflicting_names_do_not_taint_an_independent_author_block():
    from beeagent_module.integrations.beescan.access_discovery import observe

    diagnostic = {}
    _, objects, _ = observe(
        '<article>By writer <a href="/members?userId=writer-1">writer</a>'
        "</article><article>By writer By editor "
        '<a href="/members?userId=writer-2">writer</a>'
        '<a href="/members?userId=editor-2">editor</a></article>',
        "text/html",
        "https://app.test",
        "/blogs",
        {"account_id": "operator-17", "role": "user"},
        diagnostic=diagnostic,
    )

    relations = [item for item in objects if item.get("relation_kind")]
    assert len(relations) == 1
    assert relations[0]["id"] == "writer-1"
    assert relations[0]["relation_status"] == "observed"
    assert diagnostic["author_mapping_diagnostic"]["ambiguity"] is True


def test_unrelated_opaque_link_does_not_establish_author_identity():
    from beeagent_module.integrations.beescan.access_discovery import observe

    diagnostic = {}
    _, objects, _ = observe(
        '<article><a href="/authors?userId=da4c958f-82bc-43f1-a2af-5a51e8e9893b">'
        "Profile</a></article>",
        "text/html",
        "https://app.test",
        "/blogs",
        {"account_id": "operator-17", "role": "user"},
        diagnostic=diagnostic,
    )

    assert not any(item.get("relation_kind") for item in objects)
    assert diagnostic["author_link_status"] == "unconfirmed"


def test_port_swigger_lab_two_blog_author_blocks_map_observed_guids_independently():
    from beeagent_module.integrations.beescan.access_discovery import observe

    first = "71f6e94b-a7cf-4dc6-b9e3-f74a21dba338"
    second = "c806bbd1-f72b-4f6d-a34e-3840debaa48c"
    diagnostic = {}
    _, objects, _ = observe(
        '<article><span id="blog-author">'
        f'<a href="/blogs?userId={first}">carlos</a></span></article>'
        '<article><span id="blog-author">'
        f'<a href="/blogs?userId={second}">administrator</a></span></article>',
        "text/html",
        "https://lab.test",
        "/post",
        {"account_id": "wiener", "role": "user"},
        diagnostic=diagnostic,
    )

    mappings = [
        item for item in objects if item.get("relation_kind") == "author_identity"
    ]
    assert len(mappings) == 2
    assert {item["relation_status"] for item in mappings} == {"observed"}
    assert diagnostic["author_mapping_diagnostic"]["matching_anchor_count"] == 2
    assert first not in repr(diagnostic) and second not in repr(diagnostic)


@pytest.mark.parametrize(
    "body, expected_reason",
    [
        (
            '<span id="blog-author"><a href="/blogs?userId=71f6e94b-a7cf-4dc6-b9e3-f74a21dba338">carlos</a>'
            '<a href="/blogs?userId=c806bbd1-f72b-4f6d-a34e-3840debaa48c">carlos</a></span>',
            "author_mapping_ambiguous",
        ),
        (
            '<span id="blog-author">Author: carlos <a href="/blogs?userId=71f6e94b-a7cf-4dc6-b9e3-f74a21dba338">mallory</a></span>',
            "author_anchor_mismatch",
        ),
        ('<span id="blog-author">carlos</span>', "author_name_absent"),
        (
            '<span id="blog-author"><a href="https://foreign.test/blogs?userId=71f6e94b-a7cf-4dc6-b9e3-f74a21dba338">carlos</a></span>',
            "author_url_invalid",
        ),
        (
            '<span id="blog-author"><a href="/blogs?user_id=71f6e94b-a7cf-4dc6-b9e3-f74a21dba338">carlos</a></span>',
            "author_identifier_invalid",
        ),
        (
            '<span id="blog-author"><a href="/blogs?userId=not-a-guid">carlos</a></span>',
            "author_identifier_invalid",
        ),
        (
            '<span id="blog-author"><a href="/users?userId=71f6e94b-a7cf-4dc6-b9e3-f74a21dba338">carlos</a></span>',
            "author_identifier_invalid",
        ),
        (
            '<span id="blog-author"><a href="/blogs?userId=71f6e94b-a7cf-4dc6-b9e3-f74a21dba338&view=all">carlos</a></span>',
            "author_identifier_invalid",
        ),
    ],
)
def test_port_swigger_lab_two_rejects_ambiguous_or_substituted_author_markup(
    body, expected_reason
):
    from beeagent_module.integrations.beescan.access_discovery import observe

    diagnostic = {}
    _, objects, _ = observe(
        body,
        "text/html",
        "https://lab.test",
        "/post",
        {"account_id": "wiener", "role": "user"},
        diagnostic=diagnostic,
    )

    assert not any(item.get("relation_kind") == "author_identity" for item in objects)
    assert diagnostic["author_mapping_diagnostic"]["reason_code"] == expected_reason
    assert "71f6e94b" not in repr(diagnostic)


@pytest.mark.parametrize(
    "body, expected_code, expected_count",
    [
        (
            '<article><div><span>By</span><a href="/members?uid=writer-1">writer</a></div></article>',
            "author_identifier_invalid",
            0,
        ),
        (
            '<article><div><span>By writer</span><a href="/members?userId=writer-1">writer</a></div></article>',
            "author_mapping_observed",
            1,
        ),
        (
            '<article>By writer <a href="/members?userId=writer-1">writer</a></article>'
            '<article>By editor <a href="/members?userId=editor-2">editor</a></article>',
            "author_mapping_observed",
            2,
        ),
        (
            '<article><a href="/members?userId=writer-1">writer</a></article>',
            "author_cue_absent",
            0,
        ),
        (
            '<article><span>By writer</span><a href="https://foreign.test/members?userId=writer-1">writer</a></article>',
            "author_url_invalid",
            0,
        ),
        (
            '<article><span>By writer</span><a href="/members?userId=%2F">writer</a></article>',
            "author_url_invalid",
            0,
        ),
        (
            '<article><span>By writer</span><a href="/members?userId=writer-1">other</a></article>',
            "author_anchor_mismatch",
            0,
        ),
    ],
)
def test_author_mapping_structural_diagnostics_are_bounded(
    body, expected_code, expected_count
):
    from beeagent_module.integrations.beescan.access_discovery import observe

    diagnostic = {}
    _, objects, _ = observe(
        body,
        "text/html",
        "https://app.test",
        "/posts",
        {"account_id": "operator-17", "role": "user"},
        diagnostic=diagnostic,
    )
    structure = diagnostic["author_mapping_diagnostic"]
    assert structure["reason_code"] == expected_code
    assert (
        sum(item.get("relation_kind") == "author_identity" for item in objects)
        == expected_count
    )
    assert "writer-1" not in repr(structure)
    assert "%2F" not in repr(structure)


def test_ambiguous_author_mapping_diagnostic_contains_no_identifiers():
    from beeagent_module.integrations.beescan.access_discovery import observe

    diagnostic = {}
    observe(
        '<section>By writer <a href="/members?userId=first-id">writer</a>'
        '<a href="/members?userId=second-id">writer</a></section>',
        "text/html",
        "https://app.test",
        "/posts",
        {"account_id": "operator-17", "role": "user"},
        diagnostic=diagnostic,
    )
    structure = diagnostic["author_mapping_diagnostic"]
    assert structure["matching_anchor_count"] == 2
    assert structure["ambiguity"] is True
    assert structure["reason_code"] == "author_mapping_ambiguous"
    assert "first-id" not in repr(structure)


@pytest.mark.parametrize(
    "expected_owner, expected_count",
    [("carlos", 1), ("mallory", 0)],
)
def test_foreign_html_object_requires_expected_identity_and_opaque_id(
    expected_owner, expected_count
):
    from beeagent_module.integrations.beescan.access_discovery import observe

    object_id = "da4c958f-82bc-43f1-a2af-5a51e8e9893b"
    path = "/my-account?id=" + object_id
    diagnostic = {}
    identity, objects, _ = observe(
        '<nav><a href="/logout">Log out</a></nav>'
        "<main><p>Your username is: carlos</p>"
        "<div>Your API Key is: TEST_ONLY_PRIVATE_VALUE</div></main>",
        "text/html",
        "https://app.test",
        path,
        {"account_id": "operator-17", "role": "user"},
        expected_owner_id=expected_owner,
        expected_object_id=object_id,
        diagnostic=diagnostic,
    )

    assert identity is None
    assert len(objects) == expected_count
    assert diagnostic["owned_private_object_count"] == 0
    assert diagnostic["private_data_exposure_confirmed"] is False
    if objects:
        assert objects[0]["id"] == object_id
        assert objects[0]["owner"] == expected_owner
        assert objects[0]["owner_selector"] == "p[username]"
        assert objects[0]["fields"] == ("api_key",)


def test_ordinary_html_div_private_account_field_is_discovered_when_owned():
    from beeagent_module.integrations.beescan.access_discovery import observe

    body = (
        '<main class="account"><nav><a href="/logout">Log out</a></nav>'
        "<p>Your username is: <strong>wiener</strong></p>"
        "<div>Your API Key is: TEST_ONLY_VALUE</div></main>"
    )
    diagnostic = {}
    identity, objects, _ = observe(
        body,
        "text/html",
        "https://app.test",
        "/my-account?id=wiener",
        {"account_id": "wiener", "role": "user"},
        diagnostic=diagnostic,
    )

    assert identity == (
        "/my-account?id=wiener",
        "p[username]",
        "identity_marker",
        "wiener",
    )
    assert objects == [
        {
            "url": "/my-account?id=wiener",
            "object_key": "id",
            "object_selector": "query[id]",
            "id": "wiener",
            "owner": "wiener",
            "owner_selector": "p[username]",
            "fields": ("api_key",),
            "visibility": "private",
            "type": "account",
        }
    ]
    assert diagnostic["container_types"] == ["div", "main"]
    assert diagnostic["username_marker_present"] is True
    assert diagnostic["private_field_present"] is True
    assert diagnostic["discovered_private_fields"] == ["api_key"]
    assert diagnostic["private_field_owner_matches"] is True
    assert diagnostic["rejection_reason"] is None
    assert "TEST_ONLY_VALUE" not in repr((objects, diagnostic))


def test_idor_api_key_reveal_extracts_value_from_owned_div():
    from beeagent_module.integrations.beescan.access_control import (
        _observed_api_key,
    )

    value = _observed_api_key(
        "<main><p>Your username is: wiener</p>"
        "<div>Your API Key is: TEST_ONLY_VALUE</div></main>",
        "text/html",
    )

    assert value == "TEST_ONLY_VALUE"


def test_idor_api_key_reveal_extracts_allowed_nested_lab_html():
    from beeagent_module.integrations.beescan.access_control import (
        _observed_api_key,
    )

    value = _observed_api_key(
        '<main><section class="container"><div>Your API key is: '
        "<strong>TEST_ONLY_NESTED_VALUE</strong></div></section></main>",
        "text/html",
    )

    assert value == "TEST_ONLY_NESTED_VALUE"


def test_idor_api_key_reveal_rejects_ambiguous_div_values():
    from beeagent_module.integrations.beescan.access_control import (
        _observed_api_key,
    )

    value = _observed_api_key(
        "<main><div>Your API Key is: TEST_ONLY_FIRST</div>"
        "<section>Your API Key is: TEST_ONLY_SECOND</section></main>",
        "text/html",
    )

    assert value is None


def test_nested_private_field_with_foreign_owner_marker_is_not_owned_by_parent():
    from beeagent_module.integrations.beescan.access_discovery import observe

    body = (
        '<a href="/logout">Log out</a><main class="account">'
        "<p>Your username is: <strong>wiener</strong></p>"
        '<section data-beescan-owner-id="carlos">'
        "<div>Your API Key is: TEST_ONLY_FOREIGN_VALUE</div>"
        "</section></main>"
    )
    diagnostic = {}
    identity, objects, _ = observe(
        body,
        "text/html",
        "https://app.test",
        "/my-account?id=wiener",
        {"account_id": "wiener", "role": "user"},
        diagnostic=diagnostic,
    )

    assert identity is not None
    assert objects == []
    assert diagnostic["rejection_reason"] == "private_object_not_observed"
    assert diagnostic["private_field_present"] is True
    assert diagnostic["discovered_private_fields"] == ["api_key"]
    assert diagnostic["private_field_owner_matches"] is False
    assert "TEST_ONLY_FOREIGN_VALUE" not in repr(diagnostic)


def test_non_html_observation_can_publish_bounded_parser_diagnostics():
    from beeagent_module.integrations.beescan.access_discovery import observe

    diagnostic = {}
    identity, objects, _ = observe(
        '{"account":{"id":"wiener"}}',
        "application/json",
        "https://app.test",
        "/api/account",
        {"account_id": "wiener", "role": "user"},
        diagnostic=diagnostic,
    )

    assert identity is None
    assert objects == []
    assert diagnostic["container_types"] == []
    assert diagnostic["private_field_present"] is False
    assert diagnostic["discovered_private_fields"] == []
    assert diagnostic["author_link_count"] == 0
    assert diagnostic["author_link_status"] == "unconfirmed"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "/my-account?id=wiener",
            '<a href="/logout">Log out</a><main><p>Your username is: wiener</p></main>',
        ),
        (
            "/my-account?id=wiener",
            '<a href="/logout">Log out</a><main><div>Your API Key is: private</div></main>',
        ),
        (
            "/my-account?id=carlos",
            '<a href="/logout">Log out</a><main><p>Your username is: wiener</p>'
            "<div>Your API Key is: private</div></main>",
        ),
        (
            "/my-account?id=wiener",
            '<a href="/logout">Log out</a><main><p>Your username is: wiener</p>'
            "<section><p>Your username is: carlos</p>"
            "<div>Your API Key is: private</div></section></main>",
        ),
        (
            "/my-account",
            '<a href="/logout">Log out</a><main><p>Your username is: wiener</p>'
            "<div>Your API Key is: private</div></main>",
        ),
        (
            "/my-account?id=wiener&id=carlos",
            '<a href="/logout">Log out</a><main><p>Your username is: wiener</p>'
            "<div>Your API Key is: private</div></main>",
        ),
        (
            "/my-account?id=wiener",
            "<main><p>Your username is: wiener</p>"
            "<div>Your API Key is: private</div></main>",
        ),
    ],
)
def test_ordinary_html_div_private_fields_require_unambiguous_owned_session(path, body):
    from beeagent_module.integrations.beescan.access_discovery import observe

    _, objects, _ = observe(
        body,
        "text/html",
        "https://app.test",
        path,
        {"account_id": "wiener", "role": "user"},
    )
    assert objects == []


@pytest.mark.parametrize(
    ("path", "body", "reason"),
    [
        (
            "/my-account?id=wiener",
            '<a href="/logout">Log out</a><table><tr><th>Username</th>'
            "<td>wiener</td></tr></table>",
            "private_object_not_observed",
        ),
        (
            "/my-account?id=wiener",
            '<a href="/logout">Log out</a><table><tr><th>Username</th>'
            "<td>carlos</td></tr></table><table><tr><th>API Key</th>"
            "<td>synthetic-private-value</td></tr></table>",
            "identity_not_observed",
        ),
        (
            "/my-account?id=wiener",
            "<table><tr><th>Username</th><td>wiener</td></tr>"
            "<tr><th>API Key</th><td>synthetic-private-value</td></tr></table>",
            "private_object_not_observed",
        ),
    ],
)
def test_ordinary_html_table_requires_private_owner_and_logout_evidence(
    path, body, reason
):
    from beeagent_module.integrations.beescan.access_discovery import observe

    diagnostic = {}
    identity, objects, _ = observe(
        body,
        "text/html",
        "https://app.test",
        path,
        {"account_id": "wiener", "role": "user"},
        diagnostic=diagnostic,
    )
    assert not objects
    assert diagnostic["rejection_reason"] == reason


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "/my-account?id=wiener&id=carlos",
            '<a href="/logout">Log out</a><p>Your username is: wiener</p>'
            "<p>Your API Key is: private</p>",
        ),
        (
            "/my-account?id=wiener&view=profile",
            '<a href="/logout">Log out</a><p>Your username is: wiener</p>'
            "<p>Your API Key is: private</p>",
        ),
        (
            "/my-account?id=carlos",
            '<a href="/logout">Log out</a><p>Your username is: wiener</p>'
            "<p>Your API Key is: private</p>",
        ),
        (
            "/my-account?id=wiener",
            "<p>Your username is: wiener</p><p>Your API Key is: private</p>",
        ),
        (
            "/my-account?id=wiener",
            '<a href="/logout">Log out</a><p>Your username is: wiener</p>',
        ),
    ],
)
def test_query_account_observation_rejects_ambiguous_or_unbound_query(path, body):
    from beeagent_module.integrations.beescan.access_discovery import observe

    _, objects, _ = observe(
        body,
        "text/html",
        "https://app.test",
        path,
        {"account_id": "wiener", "role": "user"},
    )
    assert objects == []


@pytest.mark.parametrize(
    "fault", ["rotation", "dns", "timeout", "cancel", "response_length", "cleanup"]
)
def test_autonomous_failure_accounting(tmp_path, monkeypatch, fault):
    from tests.beescan_access_support import AutonomousApplication, autonomous_profile

    target = AutonomousApplication()
    settings, _, app, _ = prepare(
        tmp_path,
        monkeypatch,
        mode="cleanup" if fault == "cleanup" else "vulnerable",
        application=target,
    )
    settings["beescan"]["access_control"]["profiles"] = [
        autonomous_profile("http://127.0.0.1:18080")
    ]
    original = detection_runner.run_detection_provider

    def interrupted(policy, **kwargs):
        if len(target.requests) == 1:
            if fault == "rotation":
                monkeypatch.setenv("BEEAGENT_ACCESS_A", "rotated")
                kwargs["reauthorize"]()
            if fault == "dns":
                from beeagent_module.integrations.beescan import http_runner

                monkeypatch.setattr(
                    http_runner, "resolve_addresses", lambda _: {"192.0.2.2"}
                )
                kwargs["reauthorize"]()
            if fault == "timeout":
                raise TimeoutError
            if fault == "cancel":
                raise KeyboardInterrupt
        result = original(policy, **kwargs)
        if fault == "response_length" and len(target.requests) == 1:
            from beeagent_module.integrations.beescan.capture_worker import (
                ResponseLengthExceeded,
            )

            raise ResponseLengthExceeded(1000000)
        return result

    monkeypatch.setattr(detection_runner, "run_detection_provider", interrupted)
    client, headers = authenticated(app)
    start = execute(
        client,
        headers,
        {**payload(app), "mode": "deep", "test_profile_id": "controlled-access"},
    )
    assert start.json()["ok"]
    service = app.state.beeagent_adapter.beescan
    service.executor.submit(lambda: None).result(timeout=20)
    view = service.inspect(
        start.json()["data"]["case_id"], {"user_id": "alice", "role": "operator"}
    )
    assert view["status"] in {"REFUSED", "TIMEOUT", "ERROR"}
    assert not view["findings"]
    assert view["request_count"] == len(target.requests)
    assert len(target.requests) == (4 if fault == "cleanup" else 1)
    service.executor.shutdown(wait=True)


@pytest.mark.parametrize(
    "fault", ["session", "source", "hypothesis", "receipt", "foreign_operator"]
)
def test_autonomous_provenance_refuses_substitution(tmp_path, monkeypatch, fault):
    from tests.beescan_access_support import AutonomousApplication, autonomous_profile

    target = AutonomousApplication()
    settings, storage, app, _ = prepare(tmp_path, monkeypatch, application=target)
    settings["beescan"]["access_control"]["profiles"] = [
        autonomous_profile("http://127.0.0.1:18080")
    ]
    client, headers = authenticated(app)
    start = execute(
        client,
        headers,
        {**payload(app), "mode": "standard", "test_profile_id": "controlled-access"},
    )
    service = app.state.beeagent_adapter.beescan
    service.executor.submit(lambda: None).result(timeout=20)
    case = start.json()["data"]["case_id"]
    actor = {"user_id": "alice", "role": "operator"}
    root = storage / "runs" / case / "module-beescan"
    if fault == "foreign_operator":
        actor["user_id"] = "bob"
    else:
        name = (
            "web_receipt.json"
            if fault == "receipt"
            else "case.json"
            if fault == "hypothesis"
            else "discovery_evidence.json"
        )
        path = root / name
        data = json.loads(path.read_text())
        if fault == "receipt":
            data["signature"] = "0" * 64
        elif fault == "hypothesis":
            data["state"]["hypotheses"][0]["owner"]["object_ref"] = "foreign"
            data["sha256"] = host.digest(data["state"])
        else:
            data["objects"][0]["session_id" if fault == "session" else "source_ref"] = (
                "foreign"
            )
        path.write_text(json.dumps(data))
    with pytest.raises((PermissionError, ValueError, KeyError)):
        service.inspect(case, actor)
    assert len(target.requests) == 12
    service.executor.shutdown(wait=True)


def test_public_directory_is_not_identity_proof():
    from beeagent_module.integrations.beescan.access_discovery import observe

    body = {
        "directory": {
            "first": {"id": "account-a", "role": "user"},
            "second": {"id": "account-b", "role": "user"},
        }
    }
    for name in ("a", "b"):
        identity, _, _ = observe(
            json.dumps(body),
            "application/json",
            "https://app.test",
            "/",
            {"account_id": "account-" + name, "role": "user"},
        )
        assert identity is None


def test_autonomous_step_ceiling_stops_before_comparison(tmp_path, monkeypatch):
    from tests.beescan_access_support import AutonomousApplication, autonomous_profile

    target = AutonomousApplication()
    settings, _, app, _ = prepare(tmp_path, monkeypatch, application=target)
    settings["beescan"]["access_control"]["profiles"] = [
        autonomous_profile("http://127.0.0.1:18080")
    ]
    settings["beescan"]["investigation"]["adaptive"]["max_steps"] = 2
    client, headers = authenticated(app)
    start = execute(
        client,
        headers,
        {**payload(app), "mode": "deep", "test_profile_id": "controlled-access"},
    )
    service = app.state.beeagent_adapter.beescan
    service.executor.submit(lambda: None).result(timeout=10)
    view = service.inspect(
        start.json()["data"]["case_id"], {"user_id": "alice", "role": "operator"}
    )
    assert view["status"] == "PARTIAL" and len(target.requests) == 2
    service.executor.shutdown(wait=True)


def test_autonomous_discovery_excludes_known_foreign_objects(tmp_path, monkeypatch):
    from tests.beescan_access_support import AutonomousApplication, autonomous_profile

    target = AutonomousApplication("fixed")
    original = target.get

    def response(path, credential):
        status, body = original(path, credential)
        if path == "/":
            body["resources"].append(
                {
                    "id": "foreign-object",
                    "owner_id": "third-party",
                    "href": "/third-party-private",
                    "private": "not-retained-foreign-data",
                }
            )
        return status, body

    target.get = response
    settings, _, app, _ = prepare(tmp_path, monkeypatch, application=target)
    settings["beescan"]["access_control"]["profiles"] = [
        autonomous_profile("http://127.0.0.1:18080")
    ]
    client, headers = authenticated(app)
    start = execute(
        client,
        headers,
        {**payload(app), "mode": "deep", "test_profile_id": "controlled-access"},
    )
    service = app.state.beeagent_adapter.beescan
    service.executor.submit(lambda: None).result(timeout=20)
    view = service.inspect(
        start.json()["data"]["case_id"], {"user_id": "alice", "role": "operator"}
    )
    assert view["status"] == "PARTIAL"
    assert all(path != "/third-party-private" for path, _ in target.requests)
    service.executor.shutdown(wait=True)


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("vulnerable", "CANDIDATE"),
        ("fixed", "NO_MATCH"),
        ("generic200", "PARTIAL"),
        ("login", "PARTIAL"),
        ("public", "PARTIAL"),
        ("missing_negative", "PARTIAL"),
    ],
)
def test_administrative_access_requires_independent_controls(
    tmp_path, monkeypatch, mode, expected
):
    from tests.beescan_access_support import AutonomousApplication, autonomous_profile

    target = AutonomousApplication(
        "vulnerable" if mode == "missing_negative" else "fixed", "vertical"
    )
    original = target.get

    def response(path, credential):
        code, body = original(path, credential)
        if mode == "public" and path == "/":
            for item in body["resources"]:
                item["visibility"] = "public"
        if credential is None and path == target.resources[0][0] and mode != "fixed":
            return (
                (302, {})
                if mode == "login"
                else (200, {"message": "Welcome"})
                if mode == "generic200"
                else (200, target.resources[0][3])
            )
        return code, body

    target.get = response
    current, storage, app, _ = prepare(tmp_path, monkeypatch, application=target)
    profile = autonomous_profile(
        "http://127.0.0.1:18080", "vertical", "administrative_restricted"
    )
    profile.update(
        restriction_reference="independent-administration-policy",
        restricted_resource_type="resource-0",
    )
    current["beescan"]["access_control"] = {"profiles": [profile]}
    client, headers = authenticated(app)
    service = app.state.beeagent_adapter.beescan
    started = execute(
        client,
        headers,
        {**payload(app), "mode": "deep", "test_profile_id": "controlled-access"},
    )
    assert started.json()["ok"], started.text
    case_id = started.json()["data"]["case_id"]
    service.executor.submit(lambda: None).result(timeout=20)
    view = service.inspect(case_id, {"user_id": "alice", "role": "operator"})
    assert view["status"] == expected, view
    assert bool(view["findings"]) == (expected == "CANDIDATE")
    assert view["request_count"] == len(target.requests)
    if expected == "CANDIDATE":
        root = storage / "runs" / case_id / "module-beescan"
        record = json.loads((root / "access-comparison-0.json").read_text())
        assert record["intent"]["restriction_ref"] == profile["restriction_reference"]
        assert record["intent"]["relationship"] == "administrative"
    service.executor.shutdown(wait=True)


@pytest.mark.parametrize(
    "change", ["missing", "self_asserted", "same_role", "wrong_type"]
)
def test_administrative_policy_refuses_unproven_scope(tmp_path, monkeypatch, change):
    from tests.beescan_access_support import AutonomousApplication, autonomous_profile

    target = AutonomousApplication("fixed", "vertical")
    current, _, app, _ = prepare(tmp_path, monkeypatch, application=target)
    profile = autonomous_profile(
        "http://127.0.0.1:18080", "vertical", "administrative_restricted"
    )
    profile.update(
        restriction_reference="independent-policy",
        restricted_resource_type="resource-0",
    )
    if change == "missing":
        profile.pop("restriction_reference")
    elif change == "self_asserted":
        profile["restriction_reference"] = profile["authorization_reference"]
    elif change == "same_role":
        profile["principals"][0]["role"] = "user"
    else:
        profile["restricted_resource_type"] = None
    current["beescan"]["access_control"] = {"profiles": [profile]}
    with pytest.raises((ValueError, TypeError)):
        host.profiles(current)
    assert not target.requests
    app.state.beeagent_adapter.beescan.executor.shutdown(wait=True)
