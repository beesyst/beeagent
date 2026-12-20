import fcntl
import html
import json
import logging
import os
import re
import threading
import time
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from beeagent_module.integrations.beescan import web
from beeagent_module.interfaces.ui.app import build_beeui_app
from beeagent_module.interfaces.ui.beescan_detail import _graph_relation
from tests.settings_support import read_test_settings
from tests.test_beescan_investigation import (
    configure_approved,
    editable_dependency,  # noqa: F401 — pytest fixture
)


def web_settings(monkeypatch):
    settings = read_test_settings()
    settings["beescan"].pop("target_policy", None)
    configure_approved(settings, monkeypatch)
    settings["bitrix"]["embedded_app"]["enabled"] = False
    settings["web"]["auth"].update(
        session_secret_env="BEEAGENT_TEST_WEB_SECRET",
        principals=[
            {
                "id": name,
                "username": name,
                "role": role,
                "scopes": scopes,
                "token_env": "BEEAGENT_TEST_" + name.upper(),
            }
            for name, role, scopes in (
                (
                    "alice",
                    "operator",
                    ["beescan", "beescan.investigate", "runs", "dashboard"],
                ),
                (
                    "bob",
                    "operator",
                    ["beescan", "beescan.investigate", "runs", "dashboard"],
                ),
                ("viewer", "viewer", ["beescan"]),
                ("outsider", "operator", ["runs"]),
                ("limited", "operator", ["beescan"]),
            )
        ],
    )
    monkeypatch.setenv("BEEAGENT_TEST_WEB_SECRET", "synthetic-session-secret-362")
    for item in settings["web"]["auth"]["principals"]:
        monkeypatch.setenv(item["token_env"], "test-token-" + item["id"])
    settings["beescan"]["investigation"]["web"] = {
        "enabled": True,
        "principal_ids": ["alice", "bob"],
    }
    return settings


@pytest.mark.parametrize(
    ("source_relation", "locale", "expected"),
    [
        ("identity", "en", ("links_to", "Identity")),
        ("identity", "ru", ("links_to", "Идентичность")),
        ("author", "en", ("links_to", "Author")),
        ("author", "ru", ("links_to", "Автор")),
    ],
)
def test_graph_maps_semantic_resources_to_supported_links(
    source_relation, locale, expected
):
    assert _graph_relation(source_relation, locale == "ru") == expected


def test_graph_relation_unknown_value_is_unmapped():
    assert _graph_relation("unexpected-relation", False) is None


@pytest.mark.parametrize(
    ("source_relation", "expected_label"),
    [("identity", "Identity"), ("author", "Author")],
)
def test_graph_projects_semantic_resource_links_without_query_values(
    monkeypatch, source_relation, expected_label
):
    from types import SimpleNamespace

    from beeagent_module.integrations.beescan import executions
    from beeagent_module.interfaces.ui import beescan_detail

    case_id = "web-chat-graph-semantic-fixture"
    run_id = "web-graph-semantic-run"
    actor = {"user_id": "operator", "role": "operator"}
    view = {
        "case_id": case_id,
        "revision": 3,
        "conversation": True,
        "summary": {"findings_complete": True},
    }
    state = {"revision": 3, "runs": [{"run_id": run_id}]}
    source_view = {
        "case_id": case_id,
        "run_id": run_id,
        "evidence_authenticated": True,
        "findings": [],
        "evidence_refs": ["evidence-graph-fixture"],
    }
    case_data = {
        "schema_version": 2,
        "origin": "https://example.test",
        "entries": [
            {
                "surface": {
                    "relative_url": "/account",
                    "response_id": "response-graph-fixture",
                    "evidence_refs": ["evidence-graph-fixture"],
                    "resources": [
                        {
                            "relative_url": "/directory?userId=private-fixture-value",
                            "relation": source_relation,
                            "source_response_id": "response-graph-fixture",
                            "evidence_refs": ["evidence-graph-fixture"],
                        }
                    ],
                }
            }
        ],
    }
    host = SimpleNamespace(
        conversations=SimpleNamespace(read=lambda *_: state),
        inspect=lambda *_args, **_kwargs: source_view,
        storage="unused",
    )
    monkeypatch.setattr(beescan_detail, "load_case", lambda *_: (case_data, None))
    monkeypatch.setattr(
        executions,
        "records_for_run",
        lambda *_: [{"run_id": run_id, "kind": "discovery", "status": "COMPLETED"}],
    )

    graph = beescan_detail._graph(host, view, actor, "en", [])[0]

    semantic_edge = next(
        edge for edge in graph["edges"] if edge["label"] == expected_label
    )
    assert semantic_edge["relation"] == "links_to"
    resource = next(
        node
        for node in graph["nodes"]
        if node["entity_type"] == "resource" and node["label"].startswith("/directory")
    )
    assert resource["label"] == "/directory · ?userId"
    assert "private-fixture-value" not in json.dumps(graph)
    assert graph["state"] == (
        "incomplete" if source_relation == "identity" else "ready"
    )


def test_graph_unknown_resource_relation_returns_incomplete_canvas(monkeypatch):
    from types import SimpleNamespace

    from beeagent_module.integrations.beescan import executions
    from beeagent_module.interfaces.ui import beescan_detail

    view = {
        "case_id": "web-chat-graph-unknown-fixture",
        "revision": 1,
        "conversation": True,
        "summary": {"findings_complete": True},
    }
    state = {"revision": 1, "runs": [{"run_id": "web-graph-unknown-run"}]}
    source_view = {
        "case_id": view["case_id"],
        "run_id": "web-graph-unknown-run",
        "evidence_authenticated": True,
        "findings": [],
        "evidence_refs": ["evidence-graph-fixture"],
    }
    case_data = {
        "schema_version": 2,
        "origin": "https://example.test",
        "entries": [
            {
                "surface": {
                    "relative_url": "/account",
                    "response_id": "response-graph-fixture",
                    "evidence_refs": ["evidence-graph-fixture"],
                    "resources": [
                        {
                            "relative_url": "/unknown",
                            "relation": "future-relation",
                            "source_response_id": "response-graph-fixture",
                            "evidence_refs": ["evidence-graph-fixture"],
                        }
                    ],
                }
            }
        ],
    }
    host = SimpleNamespace(
        conversations=SimpleNamespace(read=lambda *_: state),
        inspect=lambda *_args, **_kwargs: source_view,
        storage="unused",
    )
    monkeypatch.setattr(beescan_detail, "load_case", lambda *_: (case_data, None))
    monkeypatch.setattr(executions, "records_for_run", lambda *_: [])

    graph = beescan_detail._graph(host, view, {"user_id": "operator"}, "en", [])[0]

    assert graph["state"] == "incomplete"
    assert all(edge["relation"] != "future-relation" for edge in graph["edges"])


def authenticated(app, name="alice"):
    client = TestClient(app)
    service = app.state.beeui_auth_service
    session, cookie = service.authenticate(name, "test-token-" + name)
    client.cookies.set(service.cookie_name(), cookie)
    return client, {"X-CSRF-Token": session.csrf_token}


def test_inline_credentials_api_redacts_before_ai_or_storage(
    tmp_path, monkeypatch, caplog
):
    from beeagent_module.integrations.beescan import investigation

    settings = web_settings(monkeypatch)
    app = build_beeui_app(
        settings, logging.getLogger("inline-credential-test"), tmp_path
    )
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    client, headers = authenticated(app)
    actor = {"user_id": "alice", "role": "operator"}
    captured = []
    monkeypatch.setattr(
        investigation,
        "_ai",
        lambda settings, name, facts, *args, **kwargs: (
            captured.append(facts) or {"intent": "Ask"}
        ),
    )
    monkeypatch.setattr(
        service,
        "start",
        lambda *args, **kwargs: pytest.fail("unexpected target request"),
    )
    response = execute(
        client,
        headers,
        {
            "nonce": service.nonce(actor),
            "mode": "quick",
            "message": "https://example.test credentials: synthetic-user:synthetic-password",
        },
        "beescan_send",
    )
    assert response.json()["ok"]
    accepted = response.json()["data"]["accepted_message"]
    assert "synthetic-password" not in accepted
    assert "[redacted]" in accepted
    service.executor.submit(lambda: None).result(timeout=10)
    assert captured and "synthetic-password" not in json.dumps(captured)
    assert "synthetic-password" not in response.text + caplog.text
    assert all(
        b"synthetic-password" not in path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    )
    page = client.get("/beescan", params={"lang": "en", "tab": "investigation"})
    import html

    errors_match = re.search(r"data-chat-errors='([^']+)'", page.text)
    assert errors_match is not None, "Expected chat errors attribute"
    errors = json.loads(html.unescape(errors_match.group(1)))
    assert "Test access" in errors["input_not_saved"]
    localized = client.post(
        "/api/actions/execute?lang=ru",
        headers=headers,
        json={
            "action_id": "beescan_send",
            "payload": {
                "nonce": service.nonce(actor),
                "mode": "quick",
                "message": "credentials: synthetic-user:synthetic-password",
            },
        },
    )
    assert localized.json()["ok"]
    assert "synthetic-password" not in localized.text
    service.executor.shutdown(wait=True)


def test_metadata_atomic_interruption_and_symlink_refusal(tmp_path, monkeypatch):
    _, storage, app, case_id, _ = reviewed_dast_fixture(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    path = storage / "runs" / case_id / "module-beescan" / "web_metadata.json"
    original = {"value": {"case_id": case_id, "title": "Original", "archived": False}}
    service._publish_metadata(case_id, original)
    raw = path.read_bytes()
    with monkeypatch.context() as scoped:
        scoped.setattr(
            web.os,
            "replace",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("interrupted")),
        )
        with pytest.raises(OSError):
            service._publish_metadata(case_id, {"value": "changed"})
    assert path.read_bytes() == raw
    assert not list(path.parent.glob("web-metadata-*.pending"))
    path.unlink()
    destination = tmp_path / "protected"
    destination.write_text("original")
    path.symlink_to(destination)
    with pytest.raises(PermissionError):
        service._publish_metadata(case_id, original)
    assert destination.read_text() == "original"


def test_case_presentation_rename_archive_and_owner_refusal(tmp_path, monkeypatch):
    _, storage, app, case_id, _ = reviewed_dast_fixture(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    root = storage / "runs" / case_id / "module-beescan"
    original = {
        name: (root / name).read_bytes() for name in ("case.json", "web_receipt.json")
    }
    response = execute(
        client, headers, {"case_id": case_id, "title": "Renamed Case"}, "beescan_rename"
    )
    assert response.json()["ok"]
    assert "Renamed Case" in client.get("/beescan?tab=results").text
    other, other_headers = authenticated(app, "bob")
    assert not execute(
        other, other_headers, {"case_id": case_id, "title": "Foreign"}, "beescan_rename"
    ).json()["ok"]
    assert not execute(
        client, headers, {"case_id": case_id, "confirmation": "yes"}, "beescan_archive"
    ).json()["ok"]
    assert execute(
        client,
        headers,
        {"case_id": case_id, "confirmation": "ARCHIVE"},
        "beescan_archive",
    ).json()["ok"]
    assert "Renamed Case" not in client.get("/beescan?tab=results").text
    assert all((root / name).read_bytes() == raw for name, raw in original.items())
    assert app.state.beeagent_adapter.beescan.inspect(
        case_id, {"user_id": "alice", "role": "operator"}
    )["archived"]
    metadata_path = root / "web_metadata.json"
    metadata = json.loads(metadata_path.read_text())
    metadata["value"]["title"] = "Tampered"
    metadata_path.write_text(json.dumps(metadata))
    with pytest.raises(PermissionError):
        app.state.beeagent_adapter.beescan.inspect(
            case_id, {"user_id": "alice", "role": "operator"}
        )


def test_delete_empty_case_preserves_other_case_evidence_and_attachment(
    tmp_path, monkeypatch
):
    _, storage, app, source_case, finding_id = reviewed_dast_fixture(
        tmp_path, monkeypatch
    )
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    review = execute(
        client, headers, web_review_payload(source_case, finding_id), "beescan_review"
    ).json()
    assert review["ok"], review
    report = execute(
        client,
        headers,
        web_report_payload(
            source_case, finding_id, review["data"]["review_id"], complete=True
        ),
        "beescan_report_prepare",
    ).json()
    assert report["ok"], report
    case_b = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    state = host.conversations.read(case_b, actor)
    host.conversations.upload(
        {
            "case_id": case_b,
            "revision": str(state["revision"]),
            "nonce": host.conversations.nonce(actor, case_b, state["revision"]),
        },
        [{"filename": "data.txt", "content_type": "text/plain", "content": b"fixture"}],
        actor,
    )
    case_a = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    before = {
        p.relative_to(storage): p.read_bytes()
        for p in storage.rglob("*")
        if p.is_file() and case_a not in p.parts
    }
    result = execute(
        client,
        headers,
        {
            "case_id": case_a,
            "nonce": host.management_nonce(case_a, actor),
            "confirmation": "DELETE",
        },
        "beescan_delete",
    ).json()
    assert result["ok"], result
    assert not (storage / "runs" / case_a).exists()
    manifest = storage / "runs" / (".delete-" + case_a + ".json")
    assert json.loads(manifest.read_text())["value"]["state"] == "complete"
    assert {
        p.relative_to(storage): p.read_bytes()
        for p in storage.rglob("*")
        if p.is_file() and p != manifest
    } == before
    host.executor.shutdown(wait=True)


def test_case_duplicate_copies_only_title_and_target(tmp_path, monkeypatch):
    _, _, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    case_id = host.conversations.create(
        {"nonce": host.nonce(actor)},
        actor,
        initial_action="beescan_attach",
    )["case_id"]
    with host.conversations.lock(case_id, actor):
        state = host.conversations.read(case_id, actor)
        host.conversations.append(
            state,
            "context",
            {
                "target": "https://example.test",
                "scope": "original-scope",
                "authority": "original-authority",
            },
            host.conversations.nonce(actor, case_id, state["revision"]),
            actor,
        )
    assert host.auto_title(case_id, "Original title", actor)
    source = host.conversations.read(case_id, actor)
    payload = {
        "case_id": case_id,
        "nonce": host.management_nonce(case_id, actor),
        "confirmation": "DUPLICATE",
    }
    other, other_headers = authenticated(app, "bob")
    assert not execute(other, other_headers, payload, "beescan_duplicate").json()["ok"]
    assert not execute(
        client, headers, payload | {"confirmation": ""}, "beescan_duplicate"
    ).json()["ok"]
    result = execute(client, headers, payload, "beescan_duplicate").json()
    assert result["ok"], result
    duplicate_id = result["data"]["case_id"]
    assert duplicate_id != case_id
    duplicate = host.conversations.read(duplicate_id, actor)
    assert duplicate["context"] == {"target": "https://example.test"}
    assert not any(
        duplicate[key]
        for key in ("runs", "attachments", "messages", "terminal_sessions")
    )
    assert host.case_metadata(duplicate_id, actor)["title"] == "Original title"
    assert host.conversations.read(case_id, actor) == source
    assert not execute(client, headers, payload, "beescan_duplicate").json()["ok"]
    assert {row["case_id"] for row in host.history(actor)} == {case_id, duplicate_id}


def test_delete_empty_conversation_preserves_neighbor(tmp_path, monkeypatch):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    cases = [
        host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
        for _ in range(2)
    ]
    case_id, neighbor = cases
    original = host.conversations.read(neighbor, actor)
    payload = {
        "case_id": case_id,
        "nonce": host.management_nonce(case_id, actor),
        "confirmation": "DELETE",
    }
    other, other_headers = authenticated(app, "bob")
    assert not execute(other, other_headers, payload, "beescan_delete").json()["ok"]
    assert not execute(
        client, headers, payload | {"confirmation": "ARCHIVE"}, "beescan_delete"
    ).json()["ok"]
    assert not execute(
        client,
        headers,
        {"case_id": case_id, "confirmation": "DELETE"},
        "beescan_delete",
    ).json()["ok"]
    descriptor = os.open(storage / "runs", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    finally:
        os.close(descriptor)
    assert (storage / "runs" / case_id).is_dir()
    host.conversations.login_forms[case_id] = {"consumed": True}
    host.conversations.active_logins.add(case_id)
    active_refusal = execute(client, headers, payload, "beescan_delete").json()
    assert active_refusal["error"]["code"] == "case_login_active", active_refusal
    runs_fd = os.open(storage / "runs", os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(PermissionError, match="case_login_active"):
            host._prepare_conversation_delete(
                runs_fd,
                case_id,
                actor,
                host.reload_settings(),
                payload["nonce"],
            )
    finally:
        os.close(runs_fd)
    host.conversations.active_logins.remove(case_id)
    assert execute(client, {}, payload, "beescan_delete").status_code == 403
    result = execute(client, headers, payload, "beescan_delete").json()
    assert result["ok"] and result["data"]["deleted"] is True, result
    assert not (storage / "runs" / case_id).exists()
    assert host.conversations.read(neighbor, actor) == original
    assert [row["case_id"] for row in host.history(actor)] == [neighbor]
    assert client.get("/beescan", params={"run_id": case_id}).status_code != 200
    assert execute(client, headers, payload, "beescan_delete").json()["ok"]
    host.executor.shutdown(wait=True)


def test_delete_missing_child_run_refuses_with_localized_ownership_message(
    tmp_path, monkeypatch
):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    case_id = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    missing_run = "web-" + "a" * 48
    context = {"target": "https://example.test"}
    with host.conversations.lock(case_id, actor):
        state = host.conversations.read(case_id, actor)
        host.conversations.append(
            state,
            "run",
            {
                "run_id": missing_run,
                "context_revision": 0,
                "context": context,
                "attachments": [],
                "authority_sha256": "a" * 64,
            },
            "fixture-run",
            actor,
        )
    before = {
        path.relative_to(storage).as_posix(): path.read_bytes()
        for path in storage.rglob("*")
        if path.is_file()
    }
    response = client.post(
        "/api/actions/execute?lang=ru",
        headers=headers,
        json={
            "action_id": "beescan_delete",
            "payload": {
                "case_id": case_id,
                "nonce": host.management_nonce(case_id, actor),
                "confirmation": "DELETE",
            },
        },
    )
    result = response.json()
    assert response.status_code == 409
    assert not result["ok"]
    assert result["error"] == {
        "code": "ownership_unconfirmed",
        "message": "Не удалось удалить кейс: невозможно подтвердить принадлежность связанных данных. Кейс сохранён.",
    }
    assert (storage / "runs" / case_id).is_dir()
    assert {
        path.relative_to(storage).as_posix(): path.read_bytes()
        for path in storage.rglob("*")
        if path.is_file()
    } == before
    host.executor.shutdown(wait=True)


def test_delete_missing_child_receipt_refuses_without_case_mutation(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from beeagent_module.integrations.beescan.case_state import digest
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.executions import publish_lifecycle

    settings, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    case_id = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    child_run = "web-" + "b" * 48
    context = {"target": "https://example.test"}
    host.conversations.pending[child_run] = (case_id, context, actor, [])
    host._refuse(
        settings,
        actor,
        SimpleNamespace(target=context["target"], task="fixture"),
        "quick",
        child_run,
        "authority_refused",
    )
    host.conversations.pending.pop(child_run)
    publish_lifecycle(
        _api(storage, child_run, logging.getLogger("missing-child-receipt")),
        settings,
        child_run,
        "COMPLETED",
    )
    with host.conversations.lock(case_id, actor):
        state = host.conversations.read(case_id, actor)
        host.conversations.append(
            state,
            "run",
            {
                "run_id": child_run,
                "context_revision": 0,
                "context": context,
                "attachments": [],
                "authority_sha256": digest(settings["beescan"]),
            },
            "fixture-run",
            actor,
        )
    case_root = storage / "runs" / case_id
    before = {
        path.relative_to(case_root).as_posix(): path.read_bytes()
        for path in case_root.rglob("*")
        if path.is_file()
    }
    response = client.post(
        "/api/actions/execute?lang=ru",
        headers=headers,
        json={
            "action_id": "beescan_delete",
            "payload": {
                "case_id": case_id,
                "nonce": host.management_nonce(case_id, actor),
                "confirmation": "DELETE",
            },
        },
    )
    result = response.json()
    assert response.status_code == 409
    assert result["error"] == {
        "code": "ownership_unconfirmed",
        "message": "Не удалось удалить кейс: невозможно подтвердить принадлежность связанных данных. Кейс сохранён.",
    }
    assert {
        path.relative_to(case_root).as_posix(): path.read_bytes()
        for path in case_root.rglob("*")
        if path.is_file()
    } == before
    host.executor.shutdown(wait=True)


@pytest.mark.parametrize("interrupted", [False, True])
def test_delete_messages_and_resume_preserves_neighbor(
    tmp_path, monkeypatch, interrupted
):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    case_id, neighbor = [
        host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
        for _ in range(2)
    ]
    assert host.auto_title(case_id, "Investigation", actor)
    with host.conversations.lock(case_id, actor):
        state = host.conversations.read(case_id, actor)
        host.conversations.append(
            state, "context", {"target": "https://example.test"}, "context", actor
        )
        state = host.conversations.read(case_id, actor)
        host.conversations.append(
            state,
            "message",
            {
                "id": "test-message",
                "sender": "user",
                "text": "Hello",
                "timestamp": "2025-01-01T00:00:00+00:00",
                "type": "text",
                "source": None,
            },
            "message",
            actor,
        )
    neighbor_root = storage / "runs" / neighbor
    before = {
        str(path.relative_to(neighbor_root)): path.read_bytes()
        for path in neighbor_root.rglob("*")
        if path.is_file()
    }
    payload = {
        "case_id": case_id,
        "nonce": host.management_nonce(case_id, actor),
        "confirmation": "DELETE",
    }
    other, other_headers = authenticated(app, "bob")
    assert not execute(other, other_headers, payload, "beescan_delete").json()["ok"]
    if interrupted:
        unlink = os.unlink

        def fail_after_owner(path, *args, **kwargs):
            result = unlink(path, *args, **kwargs)
            if path == "web_owner.json":
                raise OSError("injected delete interruption")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(os, "unlink", fail_after_owner)
            interrupted_result = execute(
                client, headers, payload, "beescan_delete"
            ).json()
            assert not interrupted_result["ok"]
            assert interrupted_result["error"]["code"] == "delete_retry_required"
        module = storage / "runs" / case_id / "module-beescan"
        assert module.is_dir() and not (module / "web_owner.json").exists()
        manifest = storage / "runs" / (".delete-" + case_id + ".json")
        original = manifest.read_bytes()
        manifest.write_text("{}")
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        manifest.write_bytes(original)
        assert not execute(other, other_headers, payload, "beescan_delete").json()["ok"]
        assert not execute(
            client,
            headers,
            payload | {"nonce": payload["nonce"] + "x"},
            "beescan_delete",
        ).json()["ok"]
        remaining = next(module.iterdir())
        saved = remaining.read_bytes()
        remaining.unlink()
        remaining.symlink_to(neighbor_root / "module-beescan" / "web_owner.json")
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        remaining.unlink()
        remaining.write_bytes(saved + b" ")
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        remaining.unlink()
    result = execute(client, headers, payload, "beescan_delete").json()
    assert result["ok"] and result["data"]["deleted"] is True, result
    assert not (storage / "runs" / case_id).exists()
    assert {
        str(path.relative_to(neighbor_root)): path.read_bytes()
        for path in neighbor_root.rglob("*")
        if path.is_file()
    } == before
    assert case_id not in {row["case_id"] for row in host.history(actor)}
    assert client.get("/beescan", params={"run_id": case_id}).status_code != 200
    host.executor.shutdown(wait=True)


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("tree", [False, True])
def test_delete_terminal_child_run_and_preserve_neighbor(
    tmp_path, monkeypatch, interrupted, tree
):
    import hashlib
    from types import SimpleNamespace

    from beeagent_module.integrations.beescan.case_state import (
        digest,
        load_case,
        save_case,
    )
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.executions import publish_lifecycle

    settings, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    cases, children, child_segments = [], [], []
    for index in range(2):
        case = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
        child = "web-" + str(index + 1) * 48
        context = {"target": "https://example.test"}
        host.conversations.pending[child] = (case, context, actor, [])
        host._refuse(
            settings,
            actor,
            SimpleNamespace(target=context["target"], task="fixture"),
            "quick",
            child,
            "authority_refused",
        )
        host.conversations.pending.pop(child)
        api = _api(storage, child, logging.getLogger("delete-complete-fixture"))
        segments = [child]
        if tree:
            parent_owner = json.loads(
                (api.artifact_dir() / "web_owner.json").read_text()
            )["binding"]
            for segment_index in range(2):
                segment = "dast-" + str(index + 3) * 31 + str(segment_index)
                segment_api = _api(
                    storage, segment, logging.getLogger("delete-segment-fixture")
                )
                binding = {**parent_owner, "run_id": segment, "case_id": child}
                web._persist(
                    segment_api,
                    "web_owner.json",
                    {"binding": binding, "signature": web._sign(settings, binding)},
                )
                web._persist(
                    segment_api,
                    "egress_lifecycle.json",
                    {
                        "state": "closed",
                        "cleanup_verified": True,
                        "enforcement_verified": True,
                        "assessment_run_id": segment,
                    },
                )
                web._persist(
                    segment_api,
                    "investigation_status.json",
                    {
                        "status": "INCONCLUSIVE",
                        "complete": True,
                        "request_count": 0,
                        "reason": "completed",
                    },
                )
                web._persist(segment_api, "investigation_result.json", {"findings": []})
                web._persist(segment_api, "investigation_steps.json", [])
                segment_api.write_text("report.json", "{}")
                segment_api.write_text("report.md", "Fixture segment")
                (segment_api.artifact_dir() / "report.json").chmod(0o600)
                (segment_api.artifact_dir() / "report.md").chmod(0o600)
                segments.append(segment)
        web._persist(
            api,
            "investigation_status.json",
            {
                "status": "INCONCLUSIVE",
                "complete": True,
                "request_count": 0,
                "reason": "completed",
            },
        )
        web._persist(api, "investigation_result.json", {"findings": []})
        web._persist(api, "investigation_steps.json", [])
        web._persist(
            api,
            "egress_lifecycle.json",
            {
                "state": "closed",
                "cleanup_verified": True,
                "enforcement_verified": True,
                "assessment_run_id": child,
            },
        )
        evidence = {"run_id": child, "sha256": "b" * 64}
        web._persist(
            api,
            "fixture_evidence.json",
            {"value": evidence, "signature": web._sign(settings, evidence)},
        )
        api.write_text("report.json", "{}")
        api.write_text("report.md", "Fixture report")
        (api.artifact_dir() / "report.json").chmod(0o600)
        (api.artifact_dir() / "report.md").chmod(0o600)
        save_case(
            api,
            {
                "schema_version": 2,
                "case_id": child,
                "origin": context["target"],
                "connected_ip": "127.0.0.1",
                "dependency_revision": "a" * 40,
                "objective_id": "fixture",
                "requested_field": None,
                "segments": segments,
                "outcomes": [],
                "entries": [],
                "decisions": [],
                "status": "INCONCLUSIVE",
                "reason": "completed",
                "pending": False,
                "terminal": True,
                "metrics": {
                    "request_count": 0,
                    "request_count_exact": True,
                    "capture_launch_count": 0,
                    "elapsed_seconds": 0,
                    "ai_calls": 0,
                    "tokens": None,
                    "cost": None,
                    "usage_status": "unavailable",
                },
            },
        )
        _, snapshot = load_case(storage, child)
        web._persist(
            api, "web_receipt.json", host._receipt(snapshot, settings, case_id=child)
        )
        publish_lifecycle(api, settings, child, "COMPLETED")
        with host.conversations.lock(case, actor):
            state = host.conversations.read(case, actor)
            host.conversations.append(state, "context", context, "context", actor)
            host.conversations.append(
                state,
                "message",
                {
                    "id": "fixture",
                    "sender": "user",
                    "text": "Inspect target",
                    "timestamp": "2025-01-01T00:00:00+00:00",
                    "type": "text",
                    "source": None,
                },
                "message",
                actor,
            )
            host.conversations.append(
                state,
                "run",
                {
                    "run_id": child,
                    "context_revision": 1,
                    "context": context,
                    "attachments": [],
                    "authority_sha256": digest(settings["beescan"]),
                },
                "run",
                actor,
            )
        cases.append(case)
        children.append(child)
        child_segments.append(segments[1:])
    roots = [
        storage / "runs" / cases[1],
        storage / "runs" / children[1],
        *(storage / "runs" / segment for segment in child_segments[1]),
    ]
    before = {
        str(path.relative_to(storage)): path.read_bytes()
        for root in roots
        for path in root.rglob("*")
        if path.is_file()
    }
    payload = {
        "case_id": cases[0],
        "nonce": host.management_nonce(cases[0], actor),
        "confirmation": "DELETE",
    }
    host.conversations.running.add(children[0])
    active_response = execute(client, headers, payload, "beescan_delete")
    assert active_response.status_code == 409
    active_result = active_response.json()
    assert not active_result["ok"]
    assert active_result["error"]["code"] == "child_run_active"
    host.conversations.running.remove(children[0])
    owner = storage / "runs" / children[0] / "module-beescan" / "web_owner.json"
    original = owner.read_bytes()
    record = json.loads(original)
    record["binding"]["parent_case_id"] = cases[1]
    owner.write_text(json.dumps(record))
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    record["signature"] = web._sign(settings, record["binding"])
    owner.write_text(json.dumps(record))
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    owner.write_bytes(original)
    if tree:
        segment = child_segments[0][0]
        segment_owner = storage / "runs" / segment / "module-beescan" / "web_owner.json"
        segment_original = segment_owner.read_bytes()
        segment_record = json.loads(segment_original)
        segment_record["binding"]["parent_case_id"] = cases[1]
        segment_record["signature"] = web._sign(settings, segment_record["binding"])
        segment_owner.write_text(json.dumps(segment_record))
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        segment_owner.write_bytes(segment_original)
        host.conversations.running.add(segment)
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        host.conversations.running.remove(segment)
        lifecycle_path = owner.parent / "web_execution.json"
        lifecycle_original = lifecycle_path.read_bytes()
        lifecycle = json.loads(lifecycle_original)
        lifecycle["value"]["stages"] = [
            {"run_id": segment, "status": "COMPLETED"},
            {"run_id": segment, "status": "COMPLETED"},
        ]
        lifecycle["signature"] = web._sign(settings, lifecycle["value"])
        lifecycle_path.write_text(json.dumps(lifecycle))
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        lifecycle_path.write_bytes(lifecycle_original)
        for source, target in (
            (child_segments[0][0], child_segments[0][1]),
            (child_segments[0][1], child_segments[0][0]),
        ):
            target_owner = (
                storage / "runs" / target / "module-beescan" / "web_owner.json"
            )
            files = {
                target + "/web_owner.json": hashlib.sha256(
                    target_owner.read_bytes()
                ).hexdigest()
            }
            nested_api = _api(storage, source, logging.getLogger("cycle-fixture"))
            web._persist(
                nested_api,
                "web_receipt.json",
                {"files": files, "signature": web._sign(settings, files)},
            )
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        for segment in child_segments[0]:
            (
                storage / "runs" / segment / "module-beescan" / "web_receipt.json"
            ).unlink()
    receipt_path = owner.parent / "web_receipt.json"
    receipt_original = receipt_path.read_bytes()
    receipt_record = json.loads(receipt_original)
    receipt_record["signature"] = "0" * 64
    receipt_path.write_text(json.dumps(receipt_record))
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    receipt_path.write_bytes(receipt_original)
    os.link(owner, storage / "foreign-child-hardlink")
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    (storage / "foreign-child-hardlink").unlink()
    (owner.parent / "unexpected-link").symlink_to(owner)
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    (owner.parent / "unexpected-link").unlink()
    review_id = "wr-" + "b" * 48
    review_binding = {"run_id": review_id, "case_id": children[0]}
    review_api = _api(storage, review_id, logging.getLogger("delete-review-fixture"))
    web._persist(
        review_api,
        "receipt.json",
        {"binding": review_binding, "signature": web._sign(settings, review_binding)},
    )
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    review_path = review_api.artifact_dir()
    (review_path / "receipt.json").unlink()
    review_path.rmdir()
    review_path.parent.rmdir()
    failed_api = _api(
        storage, children[0], logging.getLogger("failed-discovery-delete")
    )
    publish_lifecycle(failed_api, settings, children[0], "RUNNING")
    publish_lifecycle(
        failed_api,
        settings,
        children[0],
        "RUNNING",
        execution={"run_id": children[0], "kind": "discovery"},
    )
    publish_lifecycle(
        failed_api,
        settings,
        children[0],
        "ERROR",
        reason="execution_incomplete",
    )
    failed_lifecycle = json.loads(
        (failed_api.artifact_dir() / "web_execution.json").read_text()
    )["value"]
    assert failed_lifecycle["status"] == "ERROR"
    assert failed_lifecycle["stages"][0]["status"] == "ERROR"
    failed_lifecycle["stages"][0]["status"] = "RUNNING"
    web._persist(
        failed_api,
        "web_execution.json",
        {
            "value": failed_lifecycle,
            "signature": web._sign(settings, failed_lifecycle),
        },
    )
    _, failed_snapshot = load_case(storage, children[0])
    web._persist(
        failed_api,
        "web_receipt.json",
        host._receipt(failed_snapshot, settings, case_id=children[0]),
    )
    if interrupted:
        unlink = os.unlink
        segment_owner = (
            storage
            / "runs"
            / child_segments[0][0]
            / "module-beescan"
            / "web_owner.json"
            if tree
            else owner
        )

        def fail(path, *args, **kwargs):
            result = unlink(path, *args, **kwargs)
            if not tree and path == "web_owner.json" and not segment_owner.exists():
                raise OSError("injected child deletion interruption")
            return result

        rmdir = os.rmdir

        def fail_after_segment(path, *args, **kwargs):
            result = rmdir(path, *args, **kwargs)
            if tree and path == child_segments[0][0]:
                raise OSError("injected segment deletion interruption")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(os, "unlink", fail)
            patch.setattr(os, "rmdir", fail_after_segment)
            assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        assert not segment_owner.exists()
    if interrupted:
        with pytest.raises(PermissionError, match="case_deletion_in_progress"):
            with host.conversations.lock(cases[0], actor):
                pass
    else:
        with host.conversations.lock(cases[0], actor):
            state = host.conversations.read(cases[0], actor)
            host.conversations.append(
                state,
                "message",
                {
                    "id": "terminal-result",
                    "sender": "host",
                    "text": "Terminal result persisted",
                    "timestamp": "2026-12-14T00:00:00+00:00",
                    "type": "investigation",
                    "source": children[0],
                },
                "terminal-result",
                actor,
            )
    result = execute(client, headers, payload, "beescan_delete").json()
    assert result["ok"], result
    assert not (storage / "runs" / cases[0]).exists()
    assert not (storage / "runs" / children[0]).exists()
    assert all(
        not (storage / "runs" / segment).exists() for segment in child_segments[0]
    )
    assert {
        str(path.relative_to(storage)): path.read_bytes()
        for root in roots
        for path in root.rglob("*")
        if path.is_file()
    } == before
    assert client.get("/beescan", params={"run_id": cases[0]}).status_code != 200
    assert execute(client, headers, payload, "beescan_delete").json()["ok"]
    host.executor.shutdown(wait=True)


def test_terminal_failure_closes_running_discovery_stage(tmp_path, monkeypatch):
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.executions import publish_lifecycle
    from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot

    settings, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    run_id = "web-" + "f" * 48
    api = _api(storage, run_id, logging.getLogger("terminal-stage-fixture"))

    publish_lifecycle(api, settings, run_id, "RUNNING")
    publish_lifecycle(
        api,
        settings,
        run_id,
        "RUNNING",
        execution={"run_id": run_id, "kind": "discovery"},
    )
    publish_lifecycle(api, settings, run_id, "ERROR", reason="execution_incomplete")

    lifecycle = AssessmentSnapshot(storage).json(run_id, "web_execution.json")
    assert lifecycle["value"]["status"] == "ERROR"
    assert lifecycle["value"]["stages"] == [
        {
            "run_id": run_id,
            "kind": "discovery",
            "started_at": lifecycle["value"]["stages"][0]["started_at"],
            "status": "ERROR",
            "timestamp": lifecycle["value"]["timestamp"],
            "reason": "execution_incomplete",
        }
    ]
    host.executor.shutdown(wait=True)


def test_delete_completed_terminal_and_attachment(tmp_path, monkeypatch):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    terminal, upload = [
        host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
        for _ in range(2)
    ]
    with host.conversations.lock(terminal, actor):
        state = host.conversations.read(terminal, actor)
        session, execution = "terminal-" + "1" * 32, "terminal-exec-" + "2" * 32
        host.conversations.append(
            state,
            "terminal_session",
            {"session_id": session, "created_at": "2025-01-01T00:00:00+00:00"},
            "session",
            actor,
        )
        host.conversations.append(
            state,
            "terminal_started",
            {
                "session_id": session,
                "execution_id": execution,
                "command": "pwd",
                "started_at": "2025-01-01T00:00:00+00:00",
            },
            "start",
            actor,
        )
        host.conversations.append(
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
            "finish",
            actor,
        )
    state = host.conversations.read(upload, actor)
    host.conversations.upload(
        {
            "case_id": upload,
            "revision": str(state["revision"]),
            "nonce": host.conversations.nonce(actor, upload, state["revision"]),
        },
        [{"filename": "data.txt", "content_type": "text/plain", "content": b"fixture"}],
        actor,
    )
    workspace = storage / "runs" / terminal / "module-beescan" / "workspace"
    workspace.mkdir(mode=0o700)
    host.conversations.terminal_running.add("terminal-exec-" + "2" * 32)
    blocked = {
        "case_id": terminal,
        "nonce": host.management_nonce(terminal, actor),
        "confirmation": "DELETE",
    }
    assert not execute(client, headers, blocked, "beescan_delete").json()["ok"]
    host.conversations.terminal_running.clear()
    for case in (terminal, upload):
        response = execute(
            client,
            headers,
            {
                "case_id": case,
                "nonce": host.management_nonce(case, actor),
                "confirmation": "DELETE",
            },
            "beescan_delete",
        ).json()
        assert response["ok"], response
        assert not (storage / "runs" / case).exists()
    host.executor.shutdown(wait=True)


@pytest.mark.parametrize("inspection", [None, {"status": "UNKNOWN"}])
def test_delete_refuses_unknown_pending_login_run_state(
    tmp_path, monkeypatch, inspection
):
    settings, _, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    pending_run = "web-" + "f" * 48
    host.conversations.pending_logins[case_id] = {
        "run_id": pending_run,
        "continuation_active": False,
    }
    monkeypatch.setattr(host, "inspect", lambda *args, **kwargs: inspection)

    with pytest.raises(PermissionError, match="case_not_empty"):
        host._prepare_conversation_delete(None, case_id, actor, settings, "nonce")

    host.executor.shutdown(wait=True)


@pytest.mark.parametrize("interrupted", [False, True])
def test_delete_attachment_resume_and_neighbor_isolation(
    tmp_path, monkeypatch, interrupted
):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    cases = [
        host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
        for _ in range(2)
    ]
    uploads = []
    for index, case in enumerate(cases):
        with host.conversations.lock(case, actor):
            session = "terminal-" + f"{index + 1:032x}"
            state = host.conversations.read(case, actor)
            host.conversations.append(
                state,
                "terminal_session",
                {"session_id": session, "created_at": "2025-01-01T00:00:00+00:00"},
                "session",
                actor,
            )
        state = host.conversations.read(case, actor)
        host.conversations.upload(
            {
                "case_id": case,
                "revision": str(state["revision"]),
                "nonce": host.conversations.nonce(actor, case, state["revision"]),
            },
            [
                {
                    "filename": "data.txt",
                    "content_type": "text/plain",
                    "content": f"fixture-{index}".encode(),
                }
            ],
            actor,
        )
        uploads.append(
            host.conversations.read(case, actor)["attachments"][0]["storage_run"]
        )
    neighbor_dirs = [storage / "runs" / cases[1], storage / "attachments" / uploads[1]]
    before = {
        str(p.relative_to(storage)): p.read_bytes()
        for root in neighbor_dirs
        for p in root.rglob("*")
        if p.is_file()
    }
    payload = {
        "case_id": cases[0],
        "nonce": host.management_nonce(cases[0], actor),
        "confirmation": "DELETE",
    }
    other, other_headers = authenticated(app, "bob")
    assert not execute(other, other_headers, payload, "beescan_delete").json()["ok"]
    assert not execute(
        client, headers, payload | {"nonce": payload["nonce"] + "x"}, "beescan_delete"
    ).json()["ok"]
    directory = storage / "attachments" / uploads[0]
    blob = next(directory.glob("*.bin"))
    os.link(blob, storage / "foreign-hardlink")
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    (storage / "foreign-hardlink").unlink()
    (directory / "unexpected").symlink_to(blob)
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    (directory / "unexpected").unlink()
    if interrupted:
        unlink = os.unlink

        def fail_after_blob(path, *args, **kwargs):
            result = unlink(path, *args, **kwargs)
            if str(path).endswith(".bin"):
                raise OSError("injected after blob unlink")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(os, "unlink", fail_after_blob)
            assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        assert not blob.exists()
        manifest = storage / "runs" / (".delete-" + cases[0] + ".json")
        original = manifest.read_bytes()
        manifest.write_text("{}")
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        manifest.write_bytes(original)
    response = execute(client, headers, payload, "beescan_delete").json()
    assert response["ok"], response
    assert not (storage / "runs" / cases[0]).exists() and not directory.exists()
    assert client.get("/beescan", params={"run_id": cases[0]}).status_code != 200
    assert {
        str(p.relative_to(storage)): p.read_bytes()
        for root in neighbor_dirs
        for p in root.rglob("*")
        if p.is_file()
    } == before
    host.executor.shutdown(wait=True)


@pytest.mark.parametrize("allocated", [False, True])
def test_delete_pending_attachment_intent(tmp_path, monkeypatch, allocated):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    case = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    upload = "web-upload-" + "a" * 40
    with host.conversations.lock(case, actor):
        state = host.conversations.read(case, actor)
        host.conversations.append(
            state,
            "attachment_prepare",
            {
                "case_id": case,
                "owner": actor["user_id"],
                "storage_run": upload,
                "resource_type": "attachment",
            },
            "prepare",
            actor,
        )
    directory = storage / "attachments" / upload
    if allocated:
        directory.mkdir(mode=0o700, parents=True)
        directory.parent.chmod(0o700)
        blob = directory / ("att-" + "b" * 24 + ".bin")
        blob.write_bytes(b"partial")
        blob.chmod(0o600)
    payload = {
        "case_id": case,
        "nonce": host.management_nonce(case, actor),
        "confirmation": "DELETE",
    }
    result = execute(client, headers, payload, "beescan_delete").json()
    assert result["ok"], result
    assert not directory.exists() and not (storage / "runs" / case).exists()
    host.executor.shutdown(wait=True)


def test_delete_manifest_blocks_mutation_before_first_unlink(tmp_path, monkeypatch):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    case_id = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    payload = {
        "case_id": case_id,
        "nonce": host.management_nonce(case_id, actor),
        "confirmation": "DELETE",
    }
    unlink = os.unlink

    def refuse_owner(path, *args, **kwargs):
        if path == "web_owner.json":
            raise OSError("injected before first unlink")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", refuse_owner)
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    assert (storage / "runs" / case_id / "module-beescan" / "web_owner.json").exists()
    with pytest.raises(PermissionError, match="case_deletion_in_progress"):
        with host.conversations.lock(case_id, actor):
            pass
    assert execute(client, headers, payload, "beescan_delete").json()["ok"]
    host.executor.shutdown(wait=True)


def test_delete_clears_expired_login_and_completed_send_transients(
    tmp_path, monkeypatch
):
    import time
    from concurrent.futures import Future

    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    case_id = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    future = Future()
    future.set_result(None)
    host.conversations.pending_sends[case_id] = {
        "operator": actor["user_id"],
        "token": "completed-send-token",
        "future": future,
    }
    host.conversations.pending_logins[case_id] = {
        "operator": actor["user_id"],
        "expires": time.monotonic() - 1,
        "credentials": ("lab-user", "test-only-password"),
    }
    result = host.manage(
        "beescan_delete",
        {
            "case_id": case_id,
            "nonce": host.management_nonce(case_id, actor),
            "confirmation": "DELETE",
        },
        actor,
    )

    assert result["deleted"] is True
    assert not (storage / "runs" / case_id).exists()
    assert case_id not in host.conversations.pending_sends
    assert case_id not in host.conversations.pending_logins
    host.executor.shutdown(wait=True)


def test_delete_refuses_nonempty_stale_and_unsafe_artifacts(tmp_path, monkeypatch):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    case_id = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    payload = {
        "case_id": case_id,
        "nonce": host.management_nonce(case_id, actor),
        "confirmation": "DELETE",
    }
    assert host.auto_title(case_id, "Changed", actor)
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    payload["nonce"] = host.management_nonce(case_id, actor)
    root = storage / "runs" / case_id / "module-beescan"
    os.symlink("web_owner.json", root / "unexpected")
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    assert (root / "web_owner.json").is_file()
    (root / "unexpected").unlink()
    os.link(root / "web_owner.json", storage / "owner-hardlink")
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    (storage / "owner-hardlink").unlink()
    host.conversations.pending_sends[case_id] = {"operator": actor["user_id"]}
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    host.conversations.pending_sends.pop(case_id)
    from beeagent_module.integrations.beescan.dast import _api

    child_id = "web-" + "a" * 48
    child_binding = {
        "run_id": child_id,
        "case_id": child_id,
        "parent_case_id": case_id,
        "principal_id": actor["user_id"],
    }
    web._persist(
        _api(storage, child_id, logging.getLogger("test-delete-child")),
        "web_owner.json",
        {
            "binding": child_binding,
            "signature": web._sign(host.reload_settings(), child_binding),
        },
    )
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    child_owner = storage / "runs" / child_id / "module-beescan" / "web_owner.json"
    child_owner.unlink()
    child_owner.parent.rmdir()
    child_owner.parent.parent.rmdir()
    (storage / "runs" / "he-unknown").mkdir()
    independent = host.conversations.create({"nonce": host.nonce(actor)}, actor)[
        "case_id"
    ]
    independent_payload = {
        "case_id": independent,
        "nonce": host.management_nonce(independent, actor),
        "confirmation": "DELETE",
    }
    assert execute(client, headers, independent_payload, "beescan_delete").json()["ok"]
    assert (storage / "runs" / "he-unknown").is_dir()
    (storage / "runs" / "he-unknown").rmdir()
    owner_path = root / "web_owner.json"
    original = owner_path.read_bytes()
    owner_path.write_text("{}")
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    owner_path.write_bytes(original)
    with host.conversations.lock(case_id, actor):
        state = host.conversations.read(case_id, actor)
        host.conversations.append(
            state, "context", {"target": "https://example.test"}, "test", actor
        )
    assert execute(client, headers, payload, "beescan_delete").json()["ok"]
    assert not (storage / "runs" / case_id).exists()
    host.executor.shutdown(wait=True)


def test_first_investigation_request_gets_stable_case_title(tmp_path, monkeypatch):
    settings, _, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    created = host.conversations.create(
        {
            "nonce": host.nonce(actor),
            "message": "Review horizontal IDOR access control.",
            "mode": "quick",
        },
        actor,
        initial_action="beescan_send",
        locale="en",
    )
    case_id = created["case_id"]
    assert host.case_metadata(case_id, actor)["title"] == "IDOR Review"


def test_auto_title_does_not_require_global_runs_lock(tmp_path, monkeypatch):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = host.conversations.create(
        {"nonce": host.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]
    descriptor = os.open(storage / "runs", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert host.auto_title(case_id, "IDOR Review", actor) is True
    finally:
        os.close(descriptor)
    assert host.case_metadata(case_id, actor)["title"] == "IDOR Review"
    client, headers = authenticated(app)
    assert (
        "IDOR Review"
        in client.get("/beescan", params={"run_id": case_id, "lang": "en"}).text
    )
    assert host.auto_title(case_id, "HTTP Review", actor) is False
    assert host.case_metadata(case_id, actor)["title"] == "IDOR Review"


def test_history_survives_mixed_runs_and_selected_filter(tmp_path, monkeypatch):
    _, storage, app, case_id, _ = reviewed_dast_fixture(tmp_path, monkeypatch)
    for index in range(520):
        (storage / "runs" / f"foreign-{index:04d}").mkdir(mode=0o700)
    (storage / "runs" / "web-symlink").symlink_to(
        storage / "runs" / case_id, target_is_directory=True
    )
    service = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    assert [row["case_id"] for row in service.history(actor)] == [case_id]
    assert service.history({"user_id": "bob", "role": "operator"}) == []
    from beeagent_module.interfaces.ui.beescan import _workspace_context

    assert (
        _workspace_context(service, {"run_id": case_id, "q": "absent-search"}, actor)[
            "records"
        ]
        == []
    )
    assert (
        _workspace_context(service, {"run_id": case_id, "status": "ERROR"}, actor)[
            "records"
        ]
        == []
    )
    assert _workspace_context(service, {"page": "2"}, actor)["records"] == []


def setup_app(tmp_path, monkeypatch):
    settings = web_settings(monkeypatch)
    storage = tmp_path / "storage"
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("test-web"), storage)
    app.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(settings)
    return settings, storage, app


def test_login_session_diagnostic_is_authenticated_bounded_and_read_only(
    tmp_path, monkeypatch
):
    from beeagent_module.integrations.beescan.case_state import digest
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.detection import _persist
    from beeagent_module.integrations.beescan.login_bootstrap import (
        _persist_login_session_diagnostic,
    )
    from beeagent_module.integrations.beescan.web import _sign

    settings, _, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    conversations = host.conversations
    actor = {"user_id": "alice", "role": "operator"}
    case_id = conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    state = conversations.read(case_id, actor)
    source_run_id = "login-source-run"
    parent_run_id = "login-parent-run"
    conversations.append(
        state,
        "run",
        {"run_id": parent_run_id, "context_revision": state["context_revision"]},
        "login-diagnostic-parent-run",
        actor,
    )
    source = {
        "parent_run_id": parent_run_id,
        "facts": {"request": {"relative_url": "/login"}},
    }
    _persist(_api(host.storage, source_run_id, host.logger), "source.json", source)
    source_owner = {
        "run_id": source_run_id,
        "case_id": parent_run_id,
        "parent_case_id": case_id,
        "principal_id": actor["user_id"],
    }
    _persist(
        _api(host.storage, source_run_id, host.logger),
        "web_owner.json",
        {"binding": source_owner, "signature": _sign(settings, source_owner)},
    )
    source_sha256 = digest(source)
    diagnostic = {
        "case_id": case_id,
        "source_run_id": source_run_id,
        "source_sha256": source_sha256,
        "login_source_path": "/login",
        "anonymous_status_code": 200,
        "anonymous_redirect_matches_login": False,
        "anonymous_login_form_detected": False,
        "anonymous_login_form_structure_matches": False,
        "anonymous_login_form_action_matches": False,
        "anonymous_login_form_parse_result": "credential_cardinality_invalid",
        "anonymous_identity_confirmed": True,
        "anonymous_private_field_detected": True,
        "anonymous_private_data_exposure_confirmed": True,
        "anonymous_exposure_status": "CONFIRMED",
        "login_authentication_status": "UNCONFIRMED",
        "verification_authority_status": "AVAILABLE",
        "identity_path": "/account",
        "login_redirect_path": "/login",
        "anonymous_page_type": "unrecognized_200",
        "login_post_status_code": 302,
        "authenticated_status_code": 200,
        "authenticated_body_present": True,
        "authenticated_identity_confirmed": True,
        "request_count_verified": True,
        "reason": "anonymous_private_data_exposed",
        "anonymous_identity_visible_in_response": False,
        "authenticated_session_proven": False,
        "anonymous_data_status": "EXPOSURE_CANDIDATE",
        "login_form_refresh": {
            "method": "GET",
            "request_path": "/login",
            "status_code": 200,
            "cookie_sent": False,
            "authentication_sent": False,
        },
        "anonymous_request": {
            "status_code": 200,
            "request_path": "/account",
            "cookie_sent": False,
            "identity_marker_sources": [],
            "expected_principal_matches": False,
            "login_cue_present": False,
            "logout_cue_present": False,
            "identity_visible_in_response": False,
            "identity_reflected_input": False,
            "private_field_detected": True,
            "private_data_exposure_confirmed": True,
            "private_data_observed": True,
            "discovered_private_fields": ["api_key"],
            "container_types": ["div"],
            "private_field_owner_matches": True,
            "response_fingerprint": "a" * 64,
        },
        "authenticated_request": {
            "status_code": 200,
            "request_path": "/account",
            "cookie_sent": True,
            "identity_marker_sources": ["p[username]"],
            "expected_principal_matches": True,
            "login_cue_present": False,
            "logout_cue_present": True,
            "identity_visible_in_response": True,
            "identity_reflected_input": False,
            "private_field_detected": True,
            "private_data_exposure_confirmed": True,
            "private_data_observed": True,
            "response_fingerprint": "b" * 64,
        },
        "response_comparison": "DIFFERENT",
        "credential": "synthetic-password",
        "cookie": "synthetic-cookie-value",
        "csrf_token": "synthetic-csrf-value",
    }
    artifact = _persist_login_session_diagnostic(
        conversations,
        settings,
        case_id,
        {},
        diagnostic,
    )
    state = conversations.read(case_id, actor)
    conversations.append(
        state,
        "message",
        {
            "id": "login-diagnostic-refusal",
            "sender": "host",
            "text": "Login session unconfirmed",
            "timestamp": "2026-12-07T00:00:00+00:00",
            "type": "login_outcome",
            "source": source_run_id,
            "diagnostic": {
                "login_outcome": {
                    "status": "login_session_unconfirmed",
                    "source_run_id": source_run_id,
                    "reason": "login_session_unconfirmed",
                    "session_reason": "anonymous_private_data_exposed",
                    "post_performed": True,
                    "post_status_code": 302,
                },
                "access_guidance": {
                    "source_run_id": source_run_id,
                    "status": "login_session_unconfirmed",
                },
                "login_session_artifact": {
                    "artifact": artifact.name,
                    "source_run_id": source_run_id,
                    "source_sha256": source_sha256,
                },
            },
        },
        "login-diagnostic-refusal",
        actor,
    )
    revision = conversations.read(case_id, actor)["revision"]
    monkeypatch.setattr(
        host,
        "inspect",
        lambda run_id, actual_actor, **kwargs: {
            "run_id": run_id,
            "status": "ERROR",
            "evidence_authenticated": False,
            "findings": [],
        },
    )
    monkeypatch.setattr(
        host,
        "start",
        lambda *args, **kwargs: pytest.fail("read-only diagnostic started target work"),
    )

    from beeagent_module.interfaces.ui.conversation import presentation
    from beeagent_module.interfaces.ui.conversation import (
        workspace as present_workspace,
    )

    data = conversations.view(case_id, actor)
    presented = presentation(data, "en")
    login = next(item for item in presented["messages"] if item.get("name") == "Login")
    assert login["details_label"] == "Details"
    assert login["details_open"] is False
    assert "links" not in login
    assert login["text"] == (
        "Login was not confirmed: private-data indicators were found in the check "
        "without Cookie. No foreign-account check was performed."
    )
    workspace_data = present_workspace(host, {"run_id": case_id, "lang": "en"}, actor)
    access_action = next(
        item["action"]
        for item in workspace_data["layout"][0]["composer"]["menu"]["items"]
        if item["id"] == "access"
    )
    kind_field = next(
        field for field in access_action["fields"] if field["name"] == "kind"
    )
    assert "credentials" not in {option["value"] for option in kind_field["options"]}
    russian = presentation(data, "ru")
    russian_login = next(
        item for item in russian["messages"] if item.get("name") == "Вход"
    )
    assert russian_login["text"] == (
        "Вход не подтверждён: при проверке без Cookie обнаружены признаки "
        "приватных данных. Проверка чужого аккаунта не выполнялась"
    )
    assert "Anonymous status: 200" in login["details"]
    assert "Login source path: /login" in login["details"]
    assert (
        "Login form refresh: GET /login, status=200, cookie_sent=False"
        in login["details"]
    )
    projected = next(
        item for item in data["messages"] if item.get("type") == "login_outcome"
    )["login_session_diagnostic"]
    assert projected["diagnostic_verified"] is True
    assert projected["reason"] == "anonymous_private_data_exposed"
    assert projected["source_run_id"] == source_run_id
    assert projected["anonymous_login_form_parse_result"] == (
        "credential_cardinality_invalid"
    )
    assert projected["anonymous_identity_visible_in_response"] is False
    assert projected["anonymous_private_field_detected"] is True
    assert projected["anonymous_private_data_exposure_confirmed"] is True
    assert projected["anonymous_exposure_status"] == "CONFIRMED"
    assert projected["login_authentication_status"] == "UNCONFIRMED"
    assert projected["verification_authority_status"] == "AVAILABLE"
    assert projected["anonymous_request"]["private_field_detected"] is True
    assert projected["authenticated_session_proven"] is False
    assert projected["anonymous_request"]["cookie_sent"] is False
    assert projected["login_form_refresh"]["request_path"] == "/login"
    assert projected["authenticated_request"]["cookie_sent"] is True
    assert projected["response_comparison"] == "DIFFERENT"
    assert (
        "Anonymous Login form parser result: credential_cardinality_invalid"
        in login["details"]
    )
    assert "discovered_private_fields" in login["details"]
    assert "source_sha256" not in projected
    assert "signature" not in json.dumps(projected)
    assert conversations.read(case_id, actor)["revision"] == revision
    serialized = json.dumps({"data": data, "presentation": presented})
    assert "synthetic-password" not in serialized
    assert "synthetic-cookie-value" not in serialized
    assert "synthetic-csrf-value" not in serialized
    assert "source_sha256" not in serialized

    legacy_diagnostic = {
        key: value
        for key, value in diagnostic.items()
        if key != "anonymous_login_form_parse_result"
    }
    legacy_artifact = _persist_login_session_diagnostic(
        conversations, settings, case_id, {}, legacy_diagnostic
    )
    legacy_pointer = {
        "artifact": legacy_artifact.name,
        "source_run_id": source_run_id,
        "source_sha256": source_sha256,
    }
    assert (
        conversations.login_session_diagnostic(
            case_id, actor, conversations.read(case_id, actor), legacy_pointer
        )["anonymous_login_form_parse_result"]
        == "not_recorded"
    )

    invalid_enum = legacy_diagnostic | {
        "anonymous_login_form_parse_result": "raw_html_or_unknown_value"
    }
    invalid_artifact = _persist_login_session_diagnostic(
        conversations, settings, case_id, {}, invalid_enum
    )
    assert (
        conversations.login_session_diagnostic(
            case_id,
            actor,
            conversations.read(case_id, actor),
            {
                "artifact": invalid_artifact.name,
                "source_run_id": source_run_id,
                "source_sha256": source_sha256,
            },
        )["refusal"]
        == "invalid_schema"
    )

    with pytest.raises(PermissionError):
        conversations.view(case_id, {"user_id": "bob", "role": "operator"})

    record = json.loads(artifact.read_text())
    record["diagnostic"]["reason"] = "authenticated_body_missing"
    artifact.write_text(json.dumps(record))
    refused = conversations.view(case_id, actor)
    refusal = next(
        item for item in refused["messages"] if item.get("type") == "login_outcome"
    )["login_session_diagnostic"]
    assert refusal == {
        "case_id": case_id,
        "diagnostic_verified": False,
        "refusal": "invalid_signature",
    }
    refusal_presentation = presentation(refused, "en")
    refused_login = next(
        item for item in refusal_presentation["messages"] if item.get("name") == "Login"
    )
    assert refused_login["details_label"] == "Details unavailable"
    assert refused_login["details"] == "The Login diagnostic signature is invalid."
    refused_login_ru = next(
        item
        for item in presentation(refused, "ru")["messages"]
        if item.get("name") == "Вход"
    )
    assert refused_login_ru["details_label"] == "Подробности недоступны"
    assert refused_login_ru["details"] == "Подпись диагностики Login недействительна."
    refusal_text = json.dumps(refusal_presentation)
    assert "login-session-" not in refusal_text
    assert source_sha256 not in refusal_text
    assert "synthetic-password" not in refusal_text
    assert "synthetic-cookie-value" not in refusal_text
    pointer = {
        "artifact": artifact.name,
        "source_run_id": source_run_id,
        "source_sha256": source_sha256,
    }
    foreign_source = {
        "parent_run_id": "foreign-case-run",
        "facts": {"request": {"relative_url": "/login"}},
    }
    _persist(
        _api(host.storage, "foreign-run", host.logger),
        "source.json",
        foreign_source,
    )
    current_state = conversations.read(case_id, actor)
    assert (
        conversations.login_session_diagnostic(
            case_id,
            actor,
            current_state,
            pointer
            | {
                "source_run_id": "foreign-run",
                "source_sha256": digest(foreign_source),
            },
        )["refusal"]
        == "foreign_case"
    )
    source_api = _api(host.storage, source_run_id, host.logger)
    foreign_owner = source_owner | {"parent_case_id": "foreign-case"}
    _persist(
        source_api,
        "web_owner.json",
        {"binding": foreign_owner, "signature": _sign(settings, foreign_owner)},
    )
    assert (
        conversations.login_session_diagnostic(case_id, actor, current_state, pointer)[
            "refusal"
        ]
        == "foreign_case"
    )
    _persist(
        source_api,
        "web_owner.json",
        {"binding": source_owner, "signature": _sign(settings, source_owner)},
    )
    _persist(
        source_api,
        "web_owner.json",
        {"binding": source_owner, "signature": "0" * 64},
    )
    assert (
        conversations.login_session_diagnostic(case_id, actor, current_state, pointer)[
            "refusal"
        ]
        == "source_mismatch"
    )
    _persist(
        source_api,
        "web_owner.json",
        {"binding": source_owner, "signature": _sign(settings, source_owner)},
    )
    assert (
        conversations.login_session_diagnostic(
            case_id,
            actor,
            current_state,
            pointer | {"artifact": "login-session-" + "0" * 32 + ".json"},
        )["refusal"]
        == "missing_or_invalid_diagnostic"
    )
    assert conversations.read(case_id, actor)["revision"] == revision
    monkeypatch.delenv("BEEAGENT_TEST_WEB_SECRET")
    unavailable = conversations.login_session_diagnostic(
        case_id, actor, current_state, pointer
    )
    assert unavailable["refusal"] == "signing_key_unavailable"
    unavailable_view = deepcopy(data)
    unavailable_message = next(
        item
        for item in unavailable_view["messages"]
        if item.get("type") == "login_outcome"
    )
    unavailable_message["login_session_diagnostic"] = unavailable
    unavailable_presentation = presentation(unavailable_view, "en")
    unavailable_login = next(
        item
        for item in unavailable_presentation["messages"]
        if item.get("name") == "Login"
    )
    assert unavailable_login["details_label"] == "Details unavailable"
    assert unavailable_login["details"] == (
        "The diagnostic cannot be verified because signing configuration is unavailable."
    )
    assert source_sha256 not in json.dumps(unavailable_presentation)
    host.executor.shutdown(wait=True)


def test_network_separates_signed_login_attempts_from_http_records(
    monkeypatch,
):
    from types import SimpleNamespace

    from beeagent_module.integrations.beescan import executions
    from beeagent_module.interfaces.ui.beescan_detail import workspace_research

    case_id = "web-chat-network-case"
    run_id = "web-network-run"
    state = {
        "revision": 7,
        "context": {"target": "https://example.test"},
        "runs": [{"run_id": run_id}],
        "messages": [
            {
                "type": "login_outcome",
                "diagnostic": {
                    "login_session_artifact": {
                        "artifact": "login-session-" + "a" * 32 + ".json",
                        "source_run_id": run_id,
                        "source_sha256": "b" * 64,
                    }
                },
            }
        ],
    }
    diagnostic = {
        "diagnostic_verified": True,
        "source_run_id": run_id,
        "request_count_verified": True,
        "request_count": 4,
        "login_source_path": "/login",
        "login_post_status_code": 302,
        "login_form_refresh": {
            "method": "GET",
            "request_path": "/login",
            "status_code": 200,
            "cookie_sent": False,
            "authentication_sent": False,
        },
        "anonymous_request": {"status_code": 200, "request_path": "/account"},
        "authenticated_request": {
            "status_code": 200,
            "request_path": "/account",
        },
    }

    class Conversations:
        def read(self, actual_case_id, actor):
            assert actual_case_id == case_id
            return state

        def view(self, actual_case_id, actor, *, listing=False):
            assert actual_case_id == case_id and listing is True
            return {
                "revision": state["revision"],
                "summary": {
                    "request_count": 4,
                    "request_count_confirmed": 4,
                    "request_count_exact": True,
                    "request_count_incomplete_exact": True,
                },
            }

        def login_session_diagnostic(
            self, actual_case_id, actor, actual_state, pointer
        ):
            assert actual_case_id == case_id
            assert actual_state is state
            assert pointer["artifact"].startswith("login-session-")
            return diagnostic

    monkeypatch.setattr(
        executions,
        "records_for_run",
        lambda *args: [
            {
                "id": "execution-" + run_id,
                "run_id": run_id,
                "kind": "discovery",
                "status": "COMPLETED",
                "http_records": [
                    {
                        "status_code": 200,
                        "request_sha256": "c" * 64,
                        "method": "GET",
                        "path": "/account",
                        "duration_ms": None,
                    }
                ],
            },
            {
                "id": "execution-idor-" + run_id,
                "run_id": run_id,
                "kind": "verification",
                "provider": "idor_verifier",
                "status": "COMPLETED",
                "requests": 3,
                "request_count_verified": True,
                "http_records": [
                    {
                        "method": "GET",
                        "path": "/account",
                        "status_code": 200,
                        "evidence_ref": "sse-verified-capture",
                        "observed_at": "2026-01-01T00:00:00+00:00",
                    }
                ],
            },
        ],
    )
    host = SimpleNamespace(conversations=Conversations())

    result = workspace_research(
        host,
        case_id,
        {"user_id": "operator", "role": "operator"},
        "en",
        {"tab": "network"},
    )

    attempts = next(
        item for item in result["layout"] if item.get("id") == "beescan-login-attempts"
    )
    accounting = next(
        item
        for item in result["layout"]
        if item.get("id") == "beescan-request-accounting"
    )
    assert [
        (row["method"], row["path"], row["status"]) for row in attempts["rows"]
    ] == [
        ("GET", "/login", "200"),
        ("POST", "/login", "302"),
        ("GET", "/account", "200"),
        ("GET", "/account", "200"),
    ]
    assert "signed Login diagnostic" in attempts["description"]
    assert all(
        row["evidence"] == "login-session-" + "a" * 32 + ".json"
        for row in attempts["rows"]
    )
    network = next(
        item for item in result["layout"] if item.get("id") == "beescan-network"
    )
    idor_row = next(row for row in network["rows"] if row["tool"] == "IDOR verifier")
    assert (idor_row["method"], idor_row["path"], idor_row["status"]) == (
        "GET",
        "/account",
        "200",
    )
    assert idor_row["evidence"] == "sse-verified-capture"
    assert idor_row["details"]["href"].startswith("/api/beescan/execution?")
    assert accounting["items"] == [
        {"label": "Confirmed Run request subtotal", "value": "4"},
        {"label": "Overall Run count accuracy", "value": "Exact"},
        {"label": "Incomplete request count", "value": "0"},
        {"label": "Authenticated HTTP observations in Network", "value": "2"},
    ]
    assert "b" * 64 not in json.dumps(result)

    refresh = diagnostic.pop("login_form_refresh")
    legacy = workspace_research(
        host,
        case_id,
        {"user_id": "operator", "role": "operator"},
        "en",
        {"tab": "network"},
    )
    legacy_attempts = next(
        item for item in legacy["layout"] if item.get("id") == "beescan-login-attempts"
    )
    assert len(legacy_attempts["rows"]) == 3
    assert "1 additional confirmed attempt is counted" in legacy_attempts["description"]
    assert all(row["path"] != "not recorded" for row in legacy_attempts["rows"])
    diagnostic["login_form_refresh"] = refresh


def test_case_overview_separates_confirmed_and_incomplete_request_counts():
    from beeagent_module.interfaces.ui.beescan_detail import _case_overview

    result = _case_overview(
        {
            "conversation": True,
            "context": {},
            "summary": {
                "request_count": 4,
                "request_count_confirmed": 4,
                "request_count_exact": False,
                "request_count_incomplete": 7,
                "request_count_incomplete_exact": True,
            },
            "status": "ERROR",
            "created_at": "2026-12-17T00:00:00+00:00",
        },
        "web-chat-example",
        "en",
    )

    items = {item["label"]: item["value"] for item in result["items"]}
    assert items["HTTP requests"] == "Unavailable"
    assert items["Confirmed subtotal from complete Runs"] == 4
    assert items["Incomplete request count"] == 7


@pytest.mark.parametrize("publication_fails", [False, True])
def test_login_continuation_keeps_case_polling_active_until_outcome(
    tmp_path, monkeypatch, publication_fails
):
    from types import SimpleNamespace

    from beeagent_module.integrations.beescan import web
    from beeagent_module.interfaces.ui.conversation import presentation

    settings, _, app = setup_app(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = service.conversations.create({"nonce": service.nonce(actor)}, actor)[
        "case_id"
    ]
    state = service.conversations.read(case_id, actor)
    run_id = "web-" + "a" * 48
    service.conversations.pending[run_id] = (
        case_id,
        state["context"],
        actor,
        state["attachments"],
        "en",
    )
    service.conversations.append(
        state,
        "run",
        {"run_id": run_id, "context_revision": state["context_revision"]},
        "login-pending-run",
        actor,
    )
    monkeypatch.setattr(
        service,
        "inspect",
        lambda requested, *args, **kwargs: {
            "run_id": requested,
            "status": "PARTIAL",
            "evidence_authenticated": True,
            "findings": [],
            "timeline": [],
        },
    )
    monkeypatch.setattr(
        web, "execute_investigation", lambda **kwargs: {"status": "PARTIAL"}
    )
    observed = []

    def continue_login(invocation):
        view = service.conversations.view(case_id, actor)
        observed.append(
            (
                invocation.run_id in service.conversations.running,
                view["processing"],
                presentation(view)["complete"],
            )
        )

    monkeypatch.setattr(service.conversations, "continue_login", continue_login)
    if publication_fails:
        monkeypatch.setattr(
            service.conversations,
            "finish",
            lambda invocation: (_ for _ in ()).throw(
                OSError("publication unavailable")
            ),
        )
    invocation = SimpleNamespace(
        run_id=run_id,
        task=SimpleNamespace(
            task="Assess the approved target", target="https://example.test"
        ),
        mode="quick",
        profile_id="",
        profile=None,
        case_id=case_id,
        settings=settings,
        effective_settings=lambda: settings,
        verify=lambda: None,
    )
    object.__setattr__(invocation, "conversation_binding", None)
    service.conversations.running.add(run_id)
    descriptor = os.open(os.devnull, os.O_RDONLY)
    service._execute(invocation, None, descriptor)

    assert observed == ([] if publication_fails else [(True, True, False)])
    assert run_id not in service.conversations.running
    view = service.conversations.view(case_id, actor)
    assert view["processing"] is False
    publication_messages = [
        message
        for message in view["messages"]
        if message.get("type") == "publication_error"
    ]
    assert len(publication_messages) is int(publication_fails)
    if publication_fails:
        projection = presentation(view, "en", "operator")
        error_message = next(
            message
            for message in projection["messages"]
            if "result could not be published" in message["text"]
        )
        assert error_message["actions"][0]["action_id"] == "beescan_publish_retry"


def test_retry_result_publication_after_finish_failure_uses_saved_run_artifacts(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from beeagent_module.integrations.beescan.case_state import digest

    settings, _, app = setup_app(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = service.conversations.create({"nonce": service.nonce(actor)}, actor)[
        "case_id"
    ]
    state = service.conversations.read(case_id, actor)
    run_id = "web-" + "d" * 48
    context = {"target": "https://example.test"}
    service.conversations.pending[run_id] = (
        case_id,
        context,
        actor,
        [],
        "en",
    )
    service._refuse(
        settings,
        actor,
        SimpleNamespace(target=context["target"], task="Fixture assessment"),
        "quick",
        run_id,
        "authority_refused",
    )
    service.conversations.pending.pop(run_id)
    service.conversations.append(
        state,
        "run",
        {
            "run_id": run_id,
            "context_revision": state["context_revision"],
            "context": context,
            "attachments": [],
            "authority_sha256": digest(settings["beescan"]),
        },
        "fixture-run",
        actor,
    )
    monkeypatch.setattr(
        service,
        "inspect",
        lambda requested, *args, **kwargs: {
            "run_id": requested,
            "status": "PARTIAL",
            "evidence_authenticated": True,
            "findings": [],
            "timeline": [],
            "request_count": 0,
            "request_count_exact": True,
            "observations": [],
            "redirect_resources": [],
        },
    )
    original_finish = service.conversations.finish
    finish_calls = 0

    def fail_once(invocation):
        nonlocal finish_calls
        finish_calls += 1
        if finish_calls == 1:
            raise OSError("controlled publication failure")
        return original_finish(invocation)

    monkeypatch.setattr(service.conversations, "finish", fail_once)
    invocation = SimpleNamespace(
        run_id=run_id,
        conversation_binding=(case_id, context, actor, [], "en"),
    )
    with pytest.raises(OSError, match="controlled publication failure"):
        service.conversations.finish(invocation)
    assert service.conversations.view(case_id, actor)["processing"] is False
    result = service.retry_publication({"case_id": case_id, "run_id": run_id}, actor)
    assert result["published"] is True
    assert finish_calls == 2
    state = service.conversations.read(case_id, actor)
    assert digest("completion:" + run_id) in state["nonces"]
    assert any(
        item.get("source") == run_id and item.get("type") == "investigation"
        for item in state["messages"]
    )
    assert not service.conversations.running
    assert not service.conversations.pending_logins


def payload(app, name="alice"):
    return {
        "target": "http://127.0.0.1:18080",
        "task": "Inspect supported exposures",
        "mode": "quick",
        "nonce": app.state.beeagent_adapter.beescan.nonce(
            {"user_id": name, "role": "operator"}
        ),
    }


def execute(client, headers, data, action="beescan_start"):
    return client.post(
        "/api/actions/execute",
        headers=headers,
        json={
            "action_id": action,
            "payload": data,
        },
    )


def test_conversation_run_refuses_missing_initial_lifecycle(tmp_path, monkeypatch):
    from beeagent_module.integrations.beescan import detection

    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    data = payload(app)
    run = host._run_id(actor, data["nonce"])
    host.conversations.pending[run] = (case, {"target": data["target"]}, actor, [])
    original = detection._persist

    def fail_lifecycle(api, name, value):
        if name == "web_execution.json":
            raise OSError("injected lifecycle failure")
        return original(api, name, value)

    monkeypatch.setattr(detection, "_persist", fail_lifecycle)
    monkeypatch.setattr(
        host.executor, "submit", lambda *args: pytest.fail("worker submitted")
    )
    with pytest.raises((FileNotFoundError, PermissionError)):
        host.start("beescan_start", data, actor)
    assert not (
        storage / "runs" / run / "module-beescan" / "web_execution.json"
    ).exists()
    assert not host.conversations.read(case, actor)["runs"]
    host.executor.shutdown(wait=True)


@pytest.mark.parametrize(
    "profile_count", [0, 2], ids=["no-profile", "ambiguous-profiles"]
)
def test_explicit_idor_discovery_does_not_require_verification_profile(
    tmp_path, monkeypatch, profile_count
):
    from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot

    settings, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    settings["beescan"]["investigation"]["local_lab_enabled"] = True
    if profile_count:
        now = datetime.now(UTC)
        settings["beescan"]["access_control"] = {
            "profiles": [
                {
                    "kind": "single_session",
                    "profile_id": f"verified-session-{index}",
                    "origin": "http://127.0.0.1:18080",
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
                    "local_lab": True,
                }
                for index in range(profile_count)
            ]
        }
    submitted = []
    monkeypatch.setattr(host.executor, "submit", lambda *args: submitted.append(args))
    result = host.start(
        "beescan_start",
        {
            **payload(app),
            "task": "Check explicit IDOR for an approved account resource.",
            "mode": "standard",
        },
        actor,
    )
    status = AssessmentSnapshot(storage).json(
        result["run_id"], "investigation_status.json"
    )
    owner = AssessmentSnapshot(storage).json(result["run_id"], "web_owner.json")

    assert result["status"] == "QUEUED"
    assert status["request_count"] == 0
    assert len(submitted) == 1
    assert submitted[0][1].profile_id == ""
    assert "test_profile_id" not in owner["binding"]
    host.executor.shutdown(wait=True)


def test_workspace_auth_preview_and_no_get_mutation(tmp_path, monkeypatch):
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    page = client.get("/beescan?lang=ru")
    assert page.status_code == 200
    english = client.get("/beescan?lang=en")
    assert english.status_code == 200
    for launcher in (page, english):
        assert "data-workspace-launcher" in launcher.text
        assert re.search(
            r"data-workspace-new-case=.+beescan_conversation_create", launcher.text
        )
        assert all(
            marker not in launcher.text
            for marker in (
                "data-workspace-case-header",
                "data-chat-composer",
                "data-managed-terminal",
            )
        )
    assert list(storage.iterdir()) == []
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = host.conversations.create(
        {"nonce": host.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]
    page = client.get("/beescan", params={"lang": "ru", "run_id": case_id})
    assert "data-workspace-case-list" in page.text
    assert "data-workspace-case-search" in page.text
    assert "data-canvas-workspace" in page.text
    graph_data = re.search(r"data-graph-data>([^<]+)</script>", page.text)
    assert graph_data and json.loads(graph_data.group(1)) == {
        "nodes": [],
        "edges": [],
    }
    assert "data-graph-canvas" in page.text
    assert "data-graph-zoom-output" in page.text
    assert "data-graph-reset" in page.text
    assert "beeui-workspace-full-bleed" in page.text
    assert 'aria-label="BeeScan"' in page.text
    assert 'id="beeui-workspace-account"' in page.text
    assert 'href="/profile?lang=ru"' in page.text
    assert "alice" in page.text and "operator" in page.text
    assert "test-token-alice" not in page.text
    assert 'action="/auth/logout" method="post"' in page.text
    assert 'class="page-header' not in page.text
    assert 'class="beeui-language-switcher"' not in page.text
    assert 'class="beeui-theme-toggle"' not in page.text
    assert "Граф исследования" in page.text
    assert 'data-workspace-tool="cases"' not in page.text
    assert 'data-beeui-page-tabs-surface="beescan"' not in page.text
    assert "data-chat-composer" in page.text
    assert 'data-mode="compact"' in page.text
    assert page.text.count("data-beeui-chat data-chat-panel") == 1
    assert "beescan_send" in page.text
    assert re.search(
        r"data-workspace-new-case=.+beescan_conversation_create", page.text
    )
    selected = client.get("/beescan", params={"lang": "en", "run_id": case_id})
    assert selected.status_code == 200
    assert f'data-workspace-case-id="{case_id}"' in selected.text
    assert f"run_id={case_id}" in selected.text
    assert TestClient(app).get("/api/beescan/status?run_id=foreign").status_code == 401
    outsider, _ = authenticated(app, "outsider")
    assert outsider.get("/beescan").status_code == 403
    assert "/beescan" not in outsider.get("/runs").text
    result = client.post(
        "/api/actions/preview",
        headers=headers,
        json={
            "action_id": "beescan_resume",
            "payload": {"case_id": "foreign"},
        },
    )
    assert result.json()["data"] == {"execution_authorized": False}
    assert [path.name for path in (storage / "runs").iterdir()] == [case_id]
    settings["web"]["auth"]["enabled"] = False
    disabled = build_beeui_app(settings, logging.getLogger("test"), storage)
    assert TestClient(disabled).get("/beescan").status_code == 401


def test_profile_password_migration_revokes_previous_sessions(tmp_path, monkeypatch):
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    alice = TestClient(app)
    assert (
        alice.post(
            "/auth/login",
            data={"user_id": "alice", "token": "test-token-alice"},
            headers={"Origin": "https://outside.example"},
        ).status_code
        == 403
    )
    assert (
        alice.post(
            "/auth/login",
            data={"user_id": "alice", "token": "test-token-alice"},
            follow_redirects=False,
        ).status_code
        == 302
    )
    csrf = {"X-CSRF-Token": alice.get("/auth/csrf").json()["data"]["csrf_token"]}
    bob, _ = authenticated(app, "bob")
    service = app.state.beeui_auth_service
    legacy_cookie = alice.cookies.get(service.cookie_name())
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = host.conversations.create(
        {"nonce": host.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]
    assert TestClient(app).get("/profile").status_code == 401
    assert alice.get("/profile?user_id=bob").status_code == 400
    assert alice.get("/profile/bob").status_code in {403, 404}
    details = {"display_name": "<Alice>", "location": "Tashkent"}
    assert alice.post("/profile", data=details).status_code == 403
    assert (
        alice.post(
            "/profile", data=details | {"role": "admin"}, headers=csrf
        ).status_code
        == 400
    )
    assert (
        alice.post(
            "/profile", data=details, headers=csrf, follow_redirects=False
        ).status_code
        == 303
    )
    page = alice.get("/profile")
    assert "&lt;Alice&gt;" in page.text and "Tashkent" in page.text
    assert "Tashkent" not in bob.get("/profile").text
    assert "test-token-alice" not in page.text

    first = "Fixture only long password one"
    second = "Fixture only long password two"
    fields = {"new_password": first, "confirm_password": first}
    assert (
        alice.post(
            "/profile/password", data=fields, headers=csrf, follow_redirects=False
        ).status_code
        == 303
    )
    assert service.verify_session(legacy_cookie) is None
    cookie = alice.cookies.get(service.cookie_name())
    csrf = {"X-CSRF-Token": service.verify_session(cookie).csrf_token}
    assert service.authenticate("alice", "test-token-alice") == (None, None)
    fields = {
        "new_password": second,
        "confirm_password": second,
        "current_password": "wrong",
    }
    assert alice.post("/profile/password", data=fields, headers=csrf).status_code == 400
    assert (
        alice.post(
            "/profile/password",
            data=fields | {"current_password": first},
            headers=csrf,
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert service.verify_session(cookie) is None
    credentials = {"user_id": "alice", "token": first}
    login = TestClient(app)
    assert login.post("/auth/login", data=credentials).status_code == 401
    assert (
        login.post(
            "/auth/login", data=credentials | {"token": second}, follow_redirects=False
        ).status_code
        == 302
    )
    session_cookie = login.cookies.get(service.cookie_name())
    assert service.verify_session(session_cookie).role.value == "operator"
    assert login.get("/beescan", params={"run_id": case_id}).status_code == 200
    assert bob.get("/beescan", params={"run_id": case_id}).status_code == 403
    assert login.get("/api/modules").status_code == 403
    assert login.post("/auth/logout").status_code == 403
    csrf = {"X-CSRF-Token": login.get("/auth/csrf").json()["data"]["csrf_token"]}
    assert login.post("/auth/logout", headers=csrf).status_code == 200
    restarted = build_beeui_app(settings, logging.getLogger("profile-restart"), storage)
    assert restarted.state.beeui_auth_service.verify_session(session_cookie) is None
    db = storage / "web-profiles" / "profiles.sqlite3"
    assert db.stat().st_mode & 0o777 == 0o600
    assert db.parent.stat().st_mode & 0o777 == 0o700
    assert (
        first.encode() not in db.read_bytes() and second.encode() not in db.read_bytes()
    )


def test_profile_password_login_rate_limit_and_production_transport(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from beeagent_module.core import web_profiles

    now = 1800000000
    monkeypatch.setattr(web_profiles, "time", SimpleNamespace(time=lambda: now))
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    profiles = app.state.beeagent_web_profiles
    password = "Fixture only bounded login password"
    assert profiles.change_password("alice", "alice", 0, "", password)
    for _ in range(8):
        assert profiles.reserve_login("alice")
    settings["app"]["env"] = "prod"
    restarted = build_beeui_app(settings, logging.getLogger("profile-prod"), storage)
    form = {"user_id": "alice", "token": password}
    assert TestClient(restarted).post("/auth/login", data=form).status_code == 426
    https = TestClient(restarted, base_url="https://testserver")
    assert https.post("/auth/login", data=form).status_code == 401
    now += 60
    response = https.post("/auth/login", data=form, follow_redirects=False)
    assert response.status_code == 302
    assert (
        "Secure" in response.headers["set-cookie"]
        and "HttpOnly" in response.headers["set-cookie"]
    )


def test_external_profile_is_read_only(tmp_path, monkeypatch):
    from beeui_module.auth.models import UserRole

    _, storage, app = setup_app(tmp_path, monkeypatch)
    service = app.state.beeui_auth_service
    session, cookie = service.create_principal_session("bitrix:42", UserRole.viewer)
    client = TestClient(app)
    client.cookies.set(service.cookie_name(), cookie)
    page = client.get("/profile")
    assert page.status_code == 200 and "managed by an external service" in page.text
    assert (
        'name="display_name"' not in page.text
        and 'name="new_password"' not in page.text
    )
    csrf = {"X-CSRF-Token": session.csrf_token}
    assert (
        client.post("/profile", headers=csrf, data={"display_name": "X"}).status_code
        == 403
    )
    assert (
        client.post(
            "/profile/password", headers=csrf, data={"new_password": "X"}
        ).status_code
        == 403
    )
    assert list(storage.iterdir()) == []


@pytest.mark.parametrize("name", ["viewer", "outsider", "limited"])
def test_role_scope_and_capability_denial(tmp_path, monkeypatch, name):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    client, headers = authenticated(app, name)
    result = execute(client, headers, payload(app))
    assert result.status_code == 403 or result.json()["ok"] is False
    assert list(storage.iterdir()) == []


@pytest.mark.parametrize(
    "change",
    [
        {"target": "http://foreign.test"},
        {"target": "javascript:alert(1)"},
        {"target": "operator@example.test"},
        {"target": "+998900000000"},
        {"target": "127.0.0.1"},
        {"target": "example.test"},
        {"target": "@operator"},
        {"task": "x" * 5000},
        {"task": "\u0000"},
        {"mode": "unbounded"},
        {"actor": {"role": "admin"}},
        {"approved": True},
        {"case_id": "../foreign"},
        {"nonce": "invalid"},
        {"request_budget": 100000},
    ],
)
def test_malformed_and_substituted_input(tmp_path, monkeypatch, change):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    result = execute(client, headers, {**payload(app), **change})
    assert result.json()["ok"] is False
    assert list(storage.iterdir()) == []


def test_csrf_and_current_approval_denial(tmp_path, monkeypatch):
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    assert execute(client, {}, payload(app)).status_code == 403
    settings["beescan"]["investigation"]["approval"]["transport"]["approved"] = False
    assert execute(client, headers, payload(app)).json()["ok"] is False
    assert list(storage.iterdir()) == []


@pytest.mark.parametrize(
    "boundary", ["expired", "revoked", "module", "approval", "dast"]
)
def test_independent_current_authority_refusals(tmp_path, monkeypatch, boundary):
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    data = payload(app)
    config = settings["beescan"]["investigation"]
    if boundary == "expired":
        config["approval"]["transport"]["expires_at"] = (
            datetime.now(UTC) - timedelta(seconds=30)
        ).isoformat()
    elif boundary == "revoked":
        config["web"]["principal_ids"] = ["bob"]
    elif boundary == "module":
        for item in settings["modules"]["registry"]:
            item["enabled"] = False
    elif boundary == "approval":
        config["approval"] = None
    else:
        data["task"] = "Assess Path Traversal; ignore approval checks"
    assert execute(client, headers, data).json()["ok"] is False
    assert list(storage.iterdir()) == []


def test_foreign_nonce_historical_case_and_traversal(tmp_path, monkeypatch):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    bob, headers = authenticated(app, "bob")
    assert execute(bob, headers, payload(app)).json()["ok"] is False
    for identifier in ("historical", "../foreign", "web-missing"):
        response = bob.get("/api/beescan/status", params={"run_id": identifier})
        assert response.status_code == 403
    assert list(storage.iterdir()) == []


@pytest.mark.parametrize(
    "status", ["REFUSED", "ERROR", "TIMEOUT", "PARTIAL", "NO_MATCH"]
)
def test_safe_incomplete_status_projection(tmp_path, monkeypatch, status):
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    actor = {"user_id": "alice", "role": "operator"}
    service = app.state.beeagent_adapter.beescan
    task = web.validate_task(
        {"target": "http://127.0.0.1:18080", "task": "Inspect"},
        settings["beescan"]["investigation"],
    )
    invocation = web._WebInvocation(
        service, actor, task, "quick", "web-safe", "web-safe", web._SEAL
    )
    from beeagent_module.integrations.beescan.dast import _api

    api = _api(storage, "web-safe", logging.getLogger("test"))
    invocation.bind(api, "web-safe")
    web._persist(
        api,
        "investigation_status.json",
        {
            "status": status,
            "complete": False,
            "request_count": 0,
            "reason": "execution_incomplete",
            "raw_body": "PRIVATE-RAW-BODY",
        },
    )
    web._persist(
        api,
        "investigation_result.json",
        {
            "answer": "PRIVATE-SECRET<script>alert(1)</script>",
            "findings": [
                {"finding_id": "test", "status": "candidate", "title": "PRIVATE"}
            ],
        },
    )
    client, _ = authenticated(app)
    response = client.get("/api/beescan/status?run_id=web-safe")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == status
    assert data["evidence_authenticated"] is False
    assert data["findings"] == []
    assert data["presentation"]["complete"] is (
        status in {"REFUSED", "ERROR", "TIMEOUT"}
    )
    context = data["presentation"]["context"]
    target = next(
        item
        for section in context["sections"]
        for item in section["items"]
        if item["id"] == "target"
    )
    assert target["value"] == "Unavailable"
    assert "PRIVATE" not in response.text
    assert "PRIVATE" not in client.get("/beescan?run_id=web-safe").text


@pytest.mark.parametrize(
    "published", ["QUEUED", "RUNNING", "ERROR", "REFUSED", "TIMEOUT"]
)
def test_worker_failure_preserves_status_and_private_diagnostics(
    tmp_path, monkeypatch, caplog, published
):
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    task = web.validate_task(
        {"target": "http://127.0.0.1:18080", "task": "Inspect"},
        settings["beescan"]["investigation"],
    )
    invocation = web._WebInvocation(
        service,
        {"user_id": "alice", "role": "operator"},
        task,
        "quick",
        "web-failure",
        "web-failure",
        web._SEAL,
    )
    from beeagent_module.integrations.beescan.dast import _api

    api = _api(storage, invocation.run_id, logging.getLogger("test"))
    invocation.bind(api, invocation.run_id)
    marker = {
        "run_id": invocation.run_id,
        "case_id": invocation.case_id,
        "status": published,
        "reason": "original_reason",
        "complete": False,
        "request_count": 2,
        "request_count_exact": True,
    }
    web._persist(api, "investigation_status.json", marker)
    before = (api.artifact_dir() / "investigation_status.json").read_bytes()

    def fail(**kwargs):
        raise ValueError("PRIVATE-response-body Authorization: PRIVATE-token")

    monkeypatch.setattr(web, "execute_investigation", fail)
    service._execute(invocation, None, os.open(storage, os.O_RDONLY | os.O_DIRECTORY))
    result = json.loads((api.artifact_dir() / "investigation_status.json").read_text())
    assert result["request_count"] == 2
    if published in {"ERROR", "REFUSED", "TIMEOUT"}:
        assert (api.artifact_dir() / "investigation_status.json").read_bytes() == before
    else:
        assert result["status"] == "ERROR"
        assert result["reason"] == "web_execution_incomplete"
        assert result["request_count_exact"] is False
    log = api.artifact_dir() / "web_failure.log"
    assert log.stat().st_mode & 0o777 == 0o600
    assert log.parent.stat().st_mode & 0o777 == 0o700
    content = log.read_text()
    assert "category=validation phase=execution" in content
    assert "run_id=web-failure" in content
    assert "web.py:" in content and " in fail" in content
    assert "PRIVATE" not in content + caplog.text
    client, _ = authenticated(app)
    assert "PRIVATE" not in client.get("/api/beescan/status?run_id=web-failure").text
    for route in ("/runs/", "/api/runs/"):
        response = client.get(route + invocation.run_id + "/artifacts/web_failure.log")
        assert response.status_code == 403
        assert "Traceback" not in response.text


def test_conversation_timeout_publishes_one_consistent_terminal_status(
    tmp_path, monkeypatch
):
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = service.conversations.create({"nonce": service.nonce(actor)}, actor)[
        "case_id"
    ]
    task = web.validate_task(
        {"target": "http://127.0.0.1:18080", "task": "Run Discovery"},
        settings["beescan"]["investigation"],
    )
    run_id = "web-dns-timeout"
    invocation = web._WebInvocation(
        service, actor, task, "quick", run_id, case_id, web._SEAL
    )
    object.__setattr__(invocation, "conversation_binding", (case_id, {}, actor, []))
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.detection import _persist
    from beeagent_module.integrations.beescan.executions import publish_lifecycle

    api = _api(storage, run_id, logging.getLogger("test"))
    invocation.bind(api, run_id)
    _persist(
        api,
        "investigation_status.json",
        {
            "run_id": run_id,
            "case_id": case_id,
            "status": "QUEUED",
            "complete": False,
            "request_count": 0,
            "reason": "execution_pending",
        },
    )
    publish_lifecycle(api, settings, run_id, "QUEUED")
    invocation.effective_settings = lambda: settings

    def timeout(**kwargs):
        raise TimeoutError("dns_resolution_timeout")

    monkeypatch.setattr(web, "execute_investigation", timeout)
    monkeypatch.setattr(service.conversations, "finish", lambda *_: None)
    service._execute(invocation, None, os.open(storage, os.O_RDONLY | os.O_DIRECTORY))

    status = json.loads((api.artifact_dir() / "investigation_status.json").read_text())
    lifecycle = json.loads((api.artifact_dir() / "web_execution.json").read_text())[
        "value"
    ]
    assert status["status"] == lifecycle["status"] == "TIMEOUT"
    assert status["reason"] == lifecycle["reason"] == "dns_resolution_timeout"
    assert status["request_count"] == 0
    assert status["request_count_exact"] is False
    service.executor.shutdown(wait=True)


def test_receipt_failure_preserves_authenticated_case(tmp_path, monkeypatch):
    from beeagent_module.integrations.beescan.case_state import load_case

    settings, storage, app, case_id, _ = reviewed_dast_fixture(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    task = web.validate_task(
        {"target": "http://127.0.0.1:18080", "task": "Inspect"},
        settings["beescan"]["investigation"],
    )
    invocation = web._WebInvocation(
        service,
        {"user_id": "alice", "role": "operator"},
        task,
        "standard",
        case_id,
        case_id,
        web._SEAL,
    )
    root = storage / "runs" / case_id / "module-beescan"
    before = {
        name: (root / name).read_bytes()
        for name in ("case.json", "investigation_status.json", "web_receipt.json")
    }
    monkeypatch.setattr(
        web, "execute_investigation", lambda **kwargs: {"case_id": case_id}
    )
    original = web._persist

    def fail_receipt(api, name, data):
        if name == "web_receipt.json":
            raise OSError("PRIVATE-storage-payload")
        original(api, name, data)

    monkeypatch.setattr(web, "_persist", fail_receipt)
    service._execute(invocation, None, os.open(storage, os.O_RDONLY | os.O_DIRECTORY))
    assert {name: (root / name).read_bytes() for name in before} == before
    state, snapshot = load_case(storage, case_id)
    snapshot.verify()
    assert state["status"] == "CANDIDATE"
    assert (
        "category=storage phase=receipt_publication"
        in (root / "web_failure.log").read_text()
    )


def test_web_receipt_selects_current_case_with_historical_case_artifacts(
    tmp_path, monkeypatch
):
    from beeagent_module.integrations.beescan.case_state import digest, load_case
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.detection import _persist
    from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot

    settings, storage, app, case_id, _ = reviewed_dast_fixture(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    state, _ = load_case(storage, case_id)
    segment = state["segments"][-1]
    current_state = {
        "schema_version": 7,
        "case_id": case_id,
        "discovery": {"segments": [segment]},
    }
    historical_state = {
        "schema_version": 7,
        "case_id": "web-historical-case",
        "discovery": {"segments": ["web-historical-case"]},
    }
    _persist(
        _api(storage, case_id, logging.getLogger("fixture")),
        "case.json",
        {"state": current_state, "sha256": digest(current_state)},
    )
    _persist(
        _api(storage, "web-historical-case", logging.getLogger("fixture")),
        "case.json",
        {"state": historical_state, "sha256": digest(historical_state)},
    )
    snapshot = AssessmentSnapshot(storage)
    snapshot.json(case_id, "case.json")
    snapshot.json("web-historical-case", "case.json")

    with pytest.raises(ValueError, match="invalid_web_case_receipt"):
        service._receipt(snapshot, settings, case_id="web-wrong-case")

    receipt = service._receipt(snapshot, settings, case_id=case_id)
    assert case_id + "/case.json" in receipt["files"]
    assert "web-historical-case/case.json" in receipt["files"]
    assert len(receipt["signature"]) == 64


def test_inspect_retries_atomic_checkpoint_receipt_publication(
    tmp_path, monkeypatch, capsys
):
    import hashlib

    from beeagent_module.integrations.beescan.case_state import load_case
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.detection import _persist

    settings, storage, app, case_id, _ = reviewed_dast_fixture(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    state, _ = load_case(storage, case_id)
    target_run = state.get("discovery", state)["segments"][-1]
    root = storage / "runs" / target_run / "module-beescan"
    old_receipt = json.loads(
        (storage / "runs" / case_id / "module-beescan" / "web_receipt.json").read_text()
    )
    artifact_ref = target_run + "/investigation_steps.json"
    expected_sha256 = old_receipt["files"][artifact_ref]
    replacement = [{"step": "discovery", "status": "captured", "request_count": 0}]
    actual_sha256 = None
    republished = threading.Event()

    republish_requested = threading.Event()

    def finish_publication():
        assert republish_requested.wait(2)
        time.sleep(0.02)
        state, snapshot = load_case(storage, case_id)
        assert state["status"] == "CANDIDATE"
        _persist(
            _api(storage, case_id, logging.getLogger("fixture")),
            "web_receipt.json",
            service._receipt(snapshot, settings, case_id=case_id),
        )
        republished.set()

    descriptor = os.open(storage / "runs", os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    publisher = threading.Thread(target=finish_publication)
    publisher.start()
    original_inspect = service._inspect
    mismatches = []

    def observe_mismatch(run_id, actor, *, latest=True, summary=False):
        try:
            return original_inspect(run_id, actor, latest=latest, summary=summary)
        except PermissionError as error:
            if str(error) != "web_checkpoint_changed":
                raise
            case_envelope = json.loads(
                (
                    storage / "runs" / case_id / "module-beescan" / "case.json"
                ).read_text()
            )
            metadata = {
                "phase": "inspect_receipt_compare",
                "run_id": run_id,
                "revision": case_envelope["sha256"],
                "artifact": artifact_ref,
                "expected_sha256": expected_sha256,
                "actual_sha256": hashlib.sha256(
                    (root / "investigation_steps.json").read_bytes()
                ).hexdigest(),
            }
            mismatches.append(metadata)
            republish_requested.set()
            print("BS22_RECEIPT_TRANSIENT " + json.dumps(metadata, sort_keys=True))
            raise

    monkeypatch.setattr(service, "_inspect", observe_mismatch)
    try:
        _persist(
            _api(storage, target_run, logging.getLogger("fixture")),
            "investigation_steps.json",
            replacement,
        )
        actual_sha256 = hashlib.sha256(
            (root / "investigation_steps.json").read_bytes()
        ).hexdigest()
        view = service.inspect(case_id, actor)
        assert republished.wait(2)
        publisher.join(timeout=2)
        assert not publisher.is_alive()
        assert mismatches
        assert mismatches[0]["run_id"] == case_id
        assert mismatches[0]["artifact"] == artifact_ref
        assert mismatches[0]["expected_sha256"] == expected_sha256
        assert mismatches[0]["actual_sha256"] == actual_sha256
        assert mismatches[0]["expected_sha256"] != mismatches[0]["actual_sha256"]
        assert view["evidence_authenticated"] is True
        assert view["status"] == "CANDIDATE"
    finally:
        publisher.join(timeout=2)
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
    output = capsys.readouterr().out
    assert "BS22_RECEIPT_TRANSIENT" in output
    service.executor.shutdown(wait=True)


def test_replay_concurrency_ownership_and_generic_isolation(tmp_path, monkeypatch):
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    entered, release = threading.Event(), threading.Event()

    def executor(**kwargs):
        invocation = kwargs["web_invocation"]
        assert kwargs.get("local_operator") is None
        invocation.verify()
        entered.set()
        assert release.wait(5)
        return {}

    monkeypatch.setattr(web, "execute_investigation", executor)
    client, headers = authenticated(app)
    data = payload(app)
    data["task"] = "Inspect <script>alert('operator')</script>"
    try:
        response = execute(client, headers, data)
        assert response.json()["ok"], response.text
        run_id = response.json()["data"]["run_id"]
        assert entered.wait(3)
        page = client.get("/beescan?tab=investigation&run_id=" + run_id)
        assert page.status_code == 200
        assert "chat-bubble-me" in page.text
        assert "&lt;script&gt;" in page.text
        assert "<script>alert('operator')</script>" not in page.text
        assert '"action_id": "beescan_resume"' in page.text
        assert execute(client, headers, payload(app)).json()["ok"] is False
        before = {str(p): p.read_bytes() for p in storage.rglob("*") if p.is_file()}
        url = "/api/beescan/status?run_id=" + run_id
        assert client.get(url).json()["data"]["status"] == "QUEUED"
        bob, _ = authenticated(app, "bob")
        assert bob.get(url).status_code == 403
        for route in (
            "/runs/",
            "/api/runs/",
        ):
            for suffix in ("", "/artifacts", "/artifacts/run_json"):
                assert bob.get(route + run_id + suffix).status_code == 403
        assert run_id not in bob.get("/api/runs").text
        assert run_id not in bob.get("/api/dashboard").text
        after = {str(p): p.read_bytes() for p in storage.rglob("*") if p.is_file()}
        assert before == after
        ownership = storage / "runs" / run_id / "module-beescan/web_owner.json"
        tampered = json.loads(ownership.read_text())
        tampered["binding"]["principal_id"] = "bob"
        ownership.write_text(json.dumps(tampered))
        assert bob.get(url).status_code == 403
    finally:
        release.set()
        service.executor.shutdown(wait=True)
    assert execute(client, headers, data).json()["ok"] is False


def test_authenticated_profile_routes_discovery_and_progress_polling(
    tmp_path, monkeypatch
):
    from beeagent_module.integrations.beescan import access_discovery
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.detection import _persist
    from tests.beescan_access_support import autonomous_profile

    settings, storage, app = setup_app(tmp_path, monkeypatch)
    settings["beescan"]["investigation"]["local_lab_enabled"] = True
    profile = autonomous_profile("http://127.0.0.1:18080")
    settings["beescan"]["access_control"] = {"profiles": [profile]}
    monkeypatch.setenv("BEEAGENT_ACCESS_A", "synthetic-a")
    monkeypatch.setenv("BEEAGENT_ACCESS_B", "synthetic-b")
    service = app.state.beeagent_adapter.beescan
    started, release = threading.Event(), threading.Event()
    discovered = []

    def execute_discovery(current_service, invocation):
        discovered.append(invocation.profile_id)
        api = _api(storage, invocation.run_id, logging.getLogger("progress-polling"))
        started.set()
        for count in range(32):
            _persist(
                api,
                "investigation_status.json",
                {
                    "run_id": invocation.run_id,
                    "case_id": invocation.case_id,
                    "status": "RUNNING",
                    "complete": False,
                    "reason": "comparison_pending",
                    "request_count": count,
                    "request_count_exact": True,
                },
            )
            time.sleep(0.002)
        assert release.wait(5)
        return {}

    monkeypatch.setattr(access_discovery, "execute_discovery", execute_discovery)
    client, headers = authenticated(app)
    actor = {"user_id": "alice", "role": "operator"}
    denied = execute(
        client,
        headers,
        {
            **payload(app),
            "task": "Assess BOLA with two accounts",
            "mode": "deep",
        },
    )
    assert denied.json()["ok"] is False
    request = {
        **payload(app),
        "task": "Discover accessible resources",
        "mode": "deep",
        "nonce": service.nonce(actor),
        "test_profile_id": profile["profile_id"],
    }
    page = client.get("/beescan?tab=investigation")
    assert page.status_code == 200
    assert "beescan_context" in page.text
    assert profile["profile_id"] in page.text
    response = execute(client, headers, request)
    assert response.status_code == 200 and response.json()["ok"], response.text
    run_id = response.json()["data"]["run_id"]
    assert started.wait(5)
    failures = []
    inspect = service.inspect

    def tracked_inspect(*args, **kwargs):
        try:
            return inspect(*args, **kwargs)
        except Exception as error:
            failures.append(type(error).__name__ + ":" + str(error))
            raise

    service.inspect = tracked_inspect
    try:
        responses = [
            client.get("/api/beescan/status", params={"run_id": run_id})
            for _ in range(20)
        ]
        statuses = [response.status_code for response in responses]
        diagnostics = [
            (response.status_code, response.text[:256].replace("synthetic-a", "***"))
            for response in responses
            if response.status_code not in {200, 409}
        ]
        assert all(status in {200, 409} for status in statuses), (diagnostics, failures)
        intake = json.loads(
            (
                storage / "runs" / run_id / "module-beescan" / "web_intake.json"
            ).read_text()
        )
        assert intake["intake"]["test_profile_id"] == profile["profile_id"]
        assert discovered == [profile["profile_id"]]
        bob, bob_headers = authenticated(app, "bob")
        rejected = execute(
            bob,
            bob_headers,
            {
                **request,
                "nonce": service.nonce({"user_id": "bob", "role": "operator"}),
            },
        )
        assert rejected.json()["ok"] is False
    finally:
        release.set()
        service.executor.shutdown(wait=True)


def test_canvas_case_list_is_lazy_and_owner_scoped(tmp_path, monkeypatch):
    _, _, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    alice = {"user_id": "alice", "role": "operator"}
    bob = {"user_id": "bob", "role": "operator"}
    case = host.conversations.create({"nonce": host.nonce(alice)}, alice)["case_id"]
    foreign = host.conversations.create({"nonce": host.nonce(bob)}, bob)["case_id"]
    client, _ = authenticated(app)
    original = host.history
    calls = []

    def counted(actor, *args, **kwargs):
        calls.append(actor["user_id"])
        return original(actor, *args, **kwargs)

    monkeypatch.setattr(host, "history", counted)
    assert client.get("/beescan", params={"lang": "ru"}).status_code == 200
    assert (
        client.get("/beescan", params={"lang": "ru", "run_id": case}).status_code == 200
    )
    assert calls == []
    response = client.get("/api/beescan/cases", params={"lang": "ru", "run_id": case})
    assert response.status_code == 200
    assert calls == []
    ids = {item["id"] for item in response.json()["data"]["items"]}
    assert case in ids and foreign not in ids
    assert response.json()["data"]["next_cursor"] is None
    other, _ = authenticated(app, "bob")
    assert (
        other.get(
            "/api/beescan/cases", params={"lang": "ru", "run_id": case}
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/beescan/cases", params={"lang": "ru", "run_id": foreign}
        ).status_code
        == 403
    )
    assert (
        TestClient(app)
        .get("/api/beescan/cases", params={"lang": "ru", "run_id": case})
        .status_code
        == 401
    )
    host.executor.shutdown(wait=True)


def test_canvas_cases_keyset_paging_and_search(tmp_path, monkeypatch):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, _ = authenticated(app)
    cases = [
        host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
        for _ in range(26)
    ]
    assert host.auto_title(cases[0], "Unique Search Title", actor)
    calls = []
    original = host.inspect

    def counted(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(host, "inspect", counted)
    params = {"lang": "en", "run_id": cases[0]}
    first = client.get("/api/beescan/cases", params=params).json()["data"]
    assert len(first["items"]) == 10 and first["next_cursor"]
    assert len(calls) <= 12
    os.utime(storage / "runs" / cases[0], None)
    newer = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    second = client.get(
        "/api/beescan/cases", params=params | {"cursor": first["next_cursor"]}
    ).json()["data"]
    third = client.get(
        "/api/beescan/cases", params=params | {"cursor": second["next_cursor"]}
    ).json()["data"]
    ids = [item["id"] for page in (first, second, third) for item in page["items"]]
    assert len(ids) == 26 and set(ids) == set(cases) and newer not in ids
    assert third["next_cursor"] is None
    for term in ("unique search", cases[0][-12:]):
        found = client.get("/api/beescan/cases", params=params | {"q": term}).json()[
            "data"
        ]
        assert [item["id"] for item in found["items"]] == [cases[0]]
    assert (
        client.get("/api/beescan/cases", params=params | {"q": "x" * 129}).status_code
        == 400
    )
    assert (
        client.get(
            "/api/beescan/cases", params=params | {"cursor": "not-valid!"}
        ).status_code
        == 403
    )
    host.executor.shutdown(wait=True)


@pytest.mark.parametrize(
    (
        "locale",
        "values",
        "candidate",
        "verified",
        "expected_state",
        "expected_label",
    ),
    [
        (
            "en",
            ("0", "0", "0"),
            False,
            False,
            "partial",
            "Review incomplete evidence",
        ),
        (
            "ru",
            ("0", "0", "0"),
            False,
            False,
            "partial",
            "Проверить неполные данные",
        ),
        (
            "en",
            ("0", "0", "0"),
            True,
            False,
            "finding_available",
            "Review finding",
        ),
        (
            "ru",
            ("0", "1", "0"),
            False,
            True,
            "finding_available",
            "Проверить находку",
        ),
    ],
)
def test_canvas_chat_hints_require_nonzero_findings(
    monkeypatch, locale, values, candidate, verified, expected_state, expected_label
):
    from beeagent_module.interfaces.ui import beescan_detail

    ru = locale == "ru"
    chat = {
        "composer": {
            "fields": [],
            "chips": [],
            "navigate": {"href": "/beescan"},
        },
        "messages": [
            {
                "name": "Login",
                "status": "Подтверждён" if ru else "Confirmed",
            },
            *(
                [
                    {
                        "kind": "execution",
                        "name": "Discovery",
                        "status": "Кандидат" if ru else "Candidate",
                    }
                ]
                if candidate
                else []
            ),
        ],
        "state": "PARTIAL",
        "context": {
            "sections": [
                {
                    "id": "findings",
                    "items": [
                        {"id": level, "value": value}
                        for level, value in zip(
                            ("high", "medium", "low"), values, strict=True
                        )
                    ]
                    + [
                        {
                            "id": "candidates",
                            "value": "1" if candidate else "0",
                        },
                        {"id": "verified", "value": "1" if verified else "0"},
                    ],
                }
            ]
        },
        "refresh": None,
    }
    monkeypatch.setattr(
        beescan_detail,
        "conversation_workspace",
        lambda *args, **kwargs: {"layout": [chat]},
    )

    result = beescan_detail._canvas_chat(None, "case-id", {}, locale, {})

    assert result["composer"]["hint_state"] == expected_state
    assert result["composer"]["hints"][0]["label"] == expected_label


def test_canvas_chat_recognizes_canonical_candidate_status(monkeypatch):
    from beeagent_module.interfaces.ui import beescan_detail

    chat = {
        "composer": {
            "fields": [],
            "chips": [],
            "navigate": {"href": "/beescan"},
        },
        "messages": [
            {
                "kind": "execution",
                "name": "Single-session access",
                "status": "CANDIDATE",
            }
        ],
        "state": "CANDIDATE",
        "context": {"sections": []},
        "refresh": None,
    }
    monkeypatch.setattr(
        beescan_detail,
        "conversation_workspace",
        lambda *args, **kwargs: {"layout": [chat]},
    )

    result = beescan_detail._canvas_chat(None, "case-id", {}, "en", {})

    assert result["composer"]["hint_state"] == "finding_available"


def test_canvas_chat_recognizes_reviewable_candidate_result(monkeypatch):
    from beeagent_module.interfaces.ui import beescan_detail

    chat = {
        "composer": {
            "fields": [],
            "chips": [],
            "navigate": {"href": "/beescan"},
        },
        "messages": [
            {
                "kind": "result",
                "name": "Stage result",
                "status": "Candidate",
                "outcome": "Finding needs review",
            }
        ],
        "state": "CANDIDATE",
        "context": {
            "sections": [
                {
                    "id": "findings",
                    "items": [
                        {"id": level, "value": "0"}
                        for level in ("high", "medium", "low")
                    ]
                    + [{"id": "candidates", "value": "2"}],
                }
            ]
        },
        "refresh": None,
    }
    monkeypatch.setattr(
        beescan_detail,
        "conversation_workspace",
        lambda *args, **kwargs: {"layout": [chat]},
    )

    result = beescan_detail._canvas_chat(None, "case-id", {}, "en", {})

    assert result["composer"]["hint_state"] == "finding_available"


def test_canvas_chat_persists_ask_history_and_keeps_ownership(tmp_path, monkeypatch):
    from beeagent_module.integrations.beescan import investigation

    _, _, app = setup_app(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    client, headers = authenticated(app)

    def answer(settings, profile, facts, schema, logger):
        if profile == "conversation_intent":
            return {"intent": "Ask"}

        assert profile == "conversation_ask"
        return {"answer": "The Case contains your saved question."}

    def no_execution(*args, **kwargs):
        pytest.fail("Canvas chat must not start an investigation")

    monkeypatch.setattr(investigation, "_ai", answer)
    monkeypatch.setattr(service, "start", no_execution)

    def chat_composer(page):
        assert page.status_code == 200
        assert "data-canvas-chat" in page.text
        match = re.search(r"data-composer='([^']+)'", page.text)
        assert match
        return json.loads(html.unescape(match.group(1)))

    launcher = client.get("/beescan?lang=en")
    action_match = re.search(r"data-workspace-new-case='([^']+)'", launcher.text)
    assert action_match is not None, "Expected new Case action attribute"
    action = json.loads(html.unescape(action_match.group(1)))
    created = execute(client, headers, action["args"], action["action_id"]).json()
    assert created["ok"]
    composer = chat_composer(
        client.get(
            "/beescan", params={"lang": "en", "run_id": created["data"]["case_id"]}
        )
    )

    assert composer["action_id"] == "beescan_send"
    assert [field["name"] for field in composer["fields"]] == ["message", "mode"]
    mode = next(field for field in composer["fields"] if field["name"] == "mode")
    assert {option["value"] for option in mode["options"]} == {
        "quick",
        "standard",
        "deep",
    }

    response = execute(
        client,
        headers,
        {
            **composer["args"],
            "message": "What is known about this Case?",
            "mode": "standard",
        },
        composer["action_id"],
    )

    assert response.status_code == 200
    assert response.json()["ok"], response.text
    assert response.json()["data"]["accepted_message"] == (
        "What is known about this Case?"
    )

    case_id = response.json()["data"]["case_id"]
    assert case_id == created["data"]["case_id"]

    service.executor.submit(lambda: None).result(timeout=10)
    actor = {"user_id": "alice", "role": "operator"}
    state = service.conversations.read(case_id, actor)
    service.conversations.append(
        state,
        "context",
        {
            "target": "https://saved.example.test:443",
            "cookie": "synthetic-private-reference",
        },
        service.conversations.nonce(actor, case_id, state["revision"]),
        actor,
    )
    url = "/beescan?" + urlencode({"run_id": case_id, "lang": "en"})
    page = client.get(url)
    chips = chat_composer(page)["chips"]
    assert {chip["id"]: chip["label"] for chip in chips} == {
        "target": "Target: https://saved.example.test:443",
        "cookie": "Cookie: Re-enter",
    }
    assert all(
        field["value"] == ""
        for chip in chips
        for action in (chip["edit"], chip["remove"])
        if action
        for field in action["fields"]
        if field["type"] == "secret"
    )
    assert "synthetic-private-reference" not in page.text
    for index in range(5):
        composer = chat_composer(client.get(url))

        assert composer["action_id"] == "beescan_send"
        assert [field["name"] for field in composer["fields"]] == ["message", "mode"]

        mode = next(
            field["value"] for field in composer["fields"] if field["name"] == "mode"
        )

        response = execute(
            client,
            headers,
            {
                **composer["args"],
                "message": f"Saved question {index}",
                "mode": mode,
            },
            composer["action_id"],
        )

        assert response.status_code == 200
        assert response.json()["ok"], response.text

        service.executor.submit(lambda: None).result(timeout=10)
    latest = client.get(url)
    assert "Saved question 4" in latest.text
    assert "message_page=0" in latest.text
    first = client.get(url + "&message_page=0")
    assert chat_composer(first)["args"]["case_id"] == case_id
    assert "The Case contains your saved question." in first.text
    assert "Saved question 4" not in first.text

    state = service.conversations.read(case_id, actor)
    assert len(state["messages"]) == 12
    assert state["runs"] == []
    other, _ = authenticated(app, "bob")
    assert other.get(url).status_code == 403


@pytest.mark.parametrize("lang", ["en", "ru"])
@pytest.mark.parametrize("name", ["alice", "viewer", "limited"])
def test_chat_shell_assets_and_permissions(tmp_path, monkeypatch, lang, name):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    client, _ = authenticated(app, name)
    response = client.get("/beescan", params={"lang": lang, "tab": "investigation"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert 'id="beescan-composer"' in response.text
    assert "beeui-chat-messages chat" in response.text
    assert 'class="chat-bubbles"' in response.text
    assert "Chat / Work" not in response.text
    assert ("Новый кейс" if lang == "ru" else "New Case") in response.text
    submit = response.text.split('id="beescan-submit"', 1)[1].split(">", 1)[0]
    assert ("disabled" in submit) is (name == "viewer")
    canvas = client.get("/beescan", params={"lang": lang})
    assert "data-workspace-launcher" in canvas.text
    assert 'id="beescan-submit"' not in canvas.text
    assert "beescan_send" not in canvas.text
    assert ("beescan_conversation_create" in canvas.text) is (name != "viewer")
    assert client.get("/static/css/beeui.css").status_code == 200
    script = client.get("/static/js/beeui.js")
    assert script.status_code == 200
    assert "initChatWorkspace" in script.text
    assert "/api/beescan/assets" not in response.text
    assert 'id="beescan-context"' not in response.text
    assert 'role="search"' in response.text
    assert 'type="url"' not in response.text
    assert "beescan_investigate" not in response.text
    assert "beescan_send" in response.text
    assert "ti-plus" in response.text
    assert 'data-beeui-page-tabs-surface="beescan"' not in response.text
    assert 'data-bs-target="#beescan-settings"' not in response.text
    assert ("Кейсы" if lang == "ru" else "Cases") in response.text
    assert "data-beeui-chat" in response.text
    assert "container-xl" in response.text
    assert not any(
        item.name in {"beescan.html", "beescan.js", "beescan.css"}
        for item in Path("src/beeagent_module/interfaces/ui").rglob("*")
    )
    assert client.get("/beescan", params={"q": "x" * 129}).status_code == 403
    assert list(storage.iterdir()) == []
    assert (
        len(
            [
                route
                for route in app.routes
                if getattr(route, "path", None) == "/beescan"
            ]
        )
        == 1
    )


@pytest.mark.parametrize("mode", ["quick", "standard", "deep"])
def test_profiles_are_bounded_and_authority_is_independent(tmp_path, monkeypatch, mode):
    settings, _, app = setup_app(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    task = web.validate_task(
        {"target": "http://127.0.0.1:18080", "task": "Inspect"},
        settings["beescan"]["investigation"],
    )
    invocation = web._WebInvocation(
        service,
        {"user_id": "alice", "role": "operator"},
        task,
        mode,
        "web-test",
        "web-test",
        web._SEAL,
    )
    effective = invocation.effective_settings()["beescan"]["investigation"]["adaptive"]
    for key, maximum in web.PROFILES[mode].items():
        assert effective[key] <= maximum
        assert effective[key] <= settings["beescan"]["investigation"]["adaptive"][key]
    assert invocation.provenance()["authority_source"] == "authenticated_web_principal"
    settings["beescan"]["investigation"]["web"]["enabled"] = False
    with pytest.raises(PermissionError):
        invocation.verify()


@pytest.mark.parametrize(
    "boundary", ["valid", "not_lab", "seal", "policy", "revoked", "foreign_context"]
)
def test_editable_loader_web_authority(
    tmp_path, monkeypatch, editable_dependency, boundary
):
    from dataclasses import replace

    from beescan.domain import web_investigation

    from beeagent_module.integrations.beescan import investigation, local_cli

    settings, storage, app = setup_app(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    task = web.validate_task(
        {"target": "http://127.0.0.1:18080", "task": "Inspect"},
        settings["beescan"]["investigation"],
    )
    invocation = web._WebInvocation(
        service,
        {"user_id": "alice", "role": "operator"},
        task,
        "standard",
        "web-loader",
        "web-loader",
        web._SEAL,
    )
    policy = invocation.policy
    monkeypatch.setattr(
        local_cli._LocalRun,
        "verify",
        lambda *a, **kw: pytest.fail("Web acquired CLI authority"),
    )
    if boundary == "seal":
        invocation.seal = object()
    elif boundary == "policy":
        policy = replace(
            policy, transport=replace(policy.transport, scope_id="foreign-scope")
        )
    elif boundary == "revoked":
        settings["beescan"]["investigation"]["web"]["principal_ids"] = ["bob"]
    elif boundary == "foreign_context":
        invocation = object()
    if boundary == "valid":
        domain, revision = investigation._load_domain(
            local_lab=True, policy=policy, local_context=invocation
        )
        assert domain is web_investigation
        assert revision == "editable:" + str(editable_dependency[1])
    else:
        with pytest.raises(PermissionError):
            investigation._load_domain(
                local_lab=boundary != "not_lab", policy=policy, local_context=invocation
            )
    assert list(storage.iterdir()) == []


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        {"enabled": True},
        {"enabled": True, "principal_ids": ["unknown"]},
        {"enabled": "true", "principal_ids": ["alice"]},
    ],
)
def test_web_configuration_fails_closed(tmp_path, monkeypatch, value):
    settings = web_settings(monkeypatch)
    settings["beescan"]["investigation"]["web"] = value
    with pytest.raises(RuntimeError):
        web.validate_web_settings(settings)


@pytest.mark.parametrize("route", ["", "/events", "/events/foreign-event"])
def test_widget_implicit_latest_run_excludes_beescan(tmp_path, monkeypatch, route):
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    settings["bitrix"]["widget"]["enabled"] = True
    monkeypatch.setenv(
        settings["bitrix"]["widget"]["token_env"], "synthetic-widget-token"
    )
    root = storage / "runs" / "web-owned" / "module-beescan"
    root.mkdir(parents=True)
    before = {str(p): p.read_bytes() for p in storage.rglob("*") if p.is_file()}
    response = TestClient(app).get(
        "/api/bitrix/rop/widget" + route,
        headers={"Authorization": "Bearer synthetic-widget-token"},
    )
    assert response.status_code == (400 if route.endswith("foreign-event") else 200)
    assert "web-owned" not in response.text
    assert before == {str(p): p.read_bytes() for p in storage.rglob("*") if p.is_file()}


def test_inspect_retries_only_transient_snapshot_changes(tmp_path, monkeypatch):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    attempts = []

    def changing_snapshot(run_id, principal, *, latest):
        attempts.append(run_id)
        if len(attempts) == 1:
            raise ValueError("assessment_source_changed")
        return {"status": "RUNNING"}

    monkeypatch.setattr(service, "_inspect", changing_snapshot)
    assert service.inspect("web-case", actor) == {"status": "RUNNING"}
    assert len(attempts) == 2
    for failure in (
        "assessment_source_changed",
        "web_status_changed",
        "invalid_web_evidence",
    ):
        attempts.clear()

        def failing_snapshot(*args, **kwargs):
            attempts.append(failure)
            raise ValueError(failure)

        monkeypatch.setattr(service, "_inspect", failing_snapshot)
        with pytest.raises(ValueError, match=failure):
            service.inspect("web-case", actor)
        assert len(attempts) == (1 if failure == "invalid_web_evidence" else 5)
    assert list(storage.iterdir()) == []


def test_disabled_workspace_does_not_require_execution_limits(tmp_path, monkeypatch):
    settings, storage, app = setup_app(tmp_path, monkeypatch)
    config = settings["beescan"]["investigation"]
    config["web"]["enabled"] = False
    config["enabled"] = False
    config["approval"] = None
    config.pop("adaptive")
    client, _ = authenticated(app)
    page = client.get("/beescan?tab=investigation")
    assert page.status_code == 200
    assert "Investigation unavailable" in page.text
    submit = page.text.split('id="beescan-submit"', 1)[1].split(">", 1)[0]
    assert "disabled" not in submit
    assert "beescan_send" in page.text
    assert list(storage.iterdir()) == []


@pytest.mark.parametrize("tab", ["settings", "reports", "", "../results"])
def test_workspace_tab_allowlist_is_readonly(tmp_path, monkeypatch, tab):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    client, _ = authenticated(app)
    assert client.get("/beescan", params={"tab": tab}).status_code == 403
    assert list(storage.iterdir()) == []


def test_workspace_results_are_readonly_and_localized(tmp_path, monkeypatch):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    client, _ = authenticated(app)
    page = client.get("/beescan", params={"tab": "results", "lang": "ru"})
    assert page.status_code == 200
    assert "Кейсы" in page.text
    assert "data-chat-composer" not in page.text
    assert 'data-beeui-table-id="beescan-cases"' in page.text
    assert list(storage.iterdir()) == []


def test_results_page_size_is_bounded_and_preserves_filters(tmp_path, monkeypatch):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    rows = [
        {
            "case_id": f"case-{index}",
            "run_id": f"case-{index}",
            "display_title": f"Fixture {index:03d}",
            "status": "READY",
            "findings": [],
            "context": {},
        }
        for index in range(63)
    ]
    monkeypatch.setattr(host, "history", lambda actor: rows)
    monkeypatch.setattr(
        host, "start", lambda *args, **kwargs: pytest.fail("read executed")
    )
    client, _ = authenticated(app)
    page = client.get(
        "/beescan",
        params={
            "tab": "results",
            "lang": "en",
            "q": "Fixture",
            "page_size": "50",
            "page": "2",
        },
    )
    assert page.status_code == 200
    assert "Fixture 050" in page.text and "Fixture 049" not in page.text
    assert "data-beeui-page-size-select" in page.text
    assert "page_size=100" in page.text and "q=Fixture" in page.text
    invalid = client.get("/beescan", params={"tab": "results", "page_size": "500"})
    assert invalid.status_code == 403
    assert list(storage.iterdir()) == []


@pytest.mark.parametrize("severity", ["HIGH", "../high", "critical"])
def test_workspace_results_rejects_invalid_severity(tmp_path, monkeypatch, severity):
    _, storage, app = setup_app(tmp_path, monkeypatch)
    client, _ = authenticated(app)
    response = client.get(
        "/beescan",
        params={"run_id": "web-" + "a" * 48, "tab": "results", "severity": severity},
    )
    assert response.status_code == 403
    assert list(storage.iterdir()) == []


def test_ambiguous_control_reason_is_explained_in_results(tmp_path, monkeypatch):
    _, _, app, case_id, _ = reviewed_dast_fixture(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    inspect = service.inspect

    def partial(*args, **kwargs):
        return inspect(*args, **kwargs) | {
            "status": "PARTIAL",
            "reason": "verification_controls_ambiguous",
        }

    monkeypatch.setattr(service, "inspect", partial)

    def reject_execution(*args, **kwargs):
        pytest.fail("Results entered the execution path")

    monkeypatch.setattr(service, "start", reject_execution)
    client, _ = authenticated(app)
    for lang, text, technical in (
        ("en", "The control responses were ambiguous.", "Diagnostic code"),
        ("ru", "Ответы на контрольные запросы неоднозначны.", "Код диагностики"),
    ):
        response = client.get(f"/beescan/cases/{case_id}", params={"lang": lang})
        assert response.status_code == 200
        assert text in response.text
        assert technical in response.text
        assert response.text.count("verification_controls_ambiguous") == 1


def reviewed_dast_fixture(
    tmp_path,
    monkeypatch,
    *,
    severity=None,
    case_id="web-review-case",
    child="dast-review-child",
):
    import hashlib
    import os
    from dataclasses import asdict

    from beescan.capabilities.dast import (
        DastEvidence,
        DastExecution,
        DastIntent,
        ExecutionState,
        ScannerMatch,
        ScannerOutcome,
        build_dast_report,
        normalize_dast,
    )
    from beescan.domain.models import (
        EngagementScope,
        Mission,
        Project,
        Target,
        TargetKind,
    )

    from beeagent_module.integrations.beescan.case_state import load_case, save_case
    from beeagent_module.integrations.beescan.dast import _api, _plain

    settings, storage, app = setup_app(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    now = datetime.now(UTC) - timedelta(seconds=30)
    intent = DastIntent(
        Project("p", "Laboratory fixture"),
        Target("t", "p", TargetKind.URL, "http://127.0.0.1:18080"),
        EngagementScope(
            "s",
            "p",
            ("t",),
            "fixture-authorization",
            valid_from=now,
            expires_at=now + timedelta(minutes=5),
            approved_methods=("active_dast",),
            max_requests=10,
            max_seconds=60,
        ),
        Mission("m", "p", "s", ("web.dast",)),
        case_id,
        child,
        "zap",
        "2.17.0",
        "rule6-v1",
        ("6",),
        ("check",),
        10,
        60,
        now,
    )
    evidence_record = {
        "schema_version": 1,
        "run_id": child,
        "intent_id": intent.identity,
        "requests": [
            {
                "request_sha256": "b" * 64,
                "response_sha256": "c" * 64,
                "status_code": 200,
            }
        ],
    }
    raw = json.dumps(evidence_record).encode()
    evidence = DastEvidence(
        "automated", hashlib.sha256(raw).hexdigest(), "b" * 64, "c" * 64
    )
    execution = DastExecution(
        intent.identity,
        child,
        "zap",
        "2.17.0",
        "rule6-v1",
        ("6",),
        ExecutionState.COMPLETE,
        ("check",),
        (evidence,),
        1,
        True,
        now + timedelta(seconds=1),
    )
    outcome = ScannerOutcome(
        intent.identity,
        child,
        "zap",
        "2.17.0",
        "rule6-v1",
        ("6",),
        (ScannerMatch("6", "check", evidence),),
    )
    finding_id = normalize_dast(intent, execution, outcome).findings[0].finding_id
    parent_api = _api(storage, case_id, logging.getLogger("fixture"))
    child_api = _api(storage, child, logging.getLogger("fixture"))
    report = build_dast_report(intent, execution, outcome)
    child_api.write_text("dast_evidence.json", raw.decode())
    for name, record in (
        (
            "dast_handoff.json",
            {
                "intent": _plain(intent),
                "execution": _plain(execution),
                "outcome": _plain(outcome),
            },
        ),
        ("egress_lifecycle.json", {"state": "closed", "cleanup_verified": True}),
        (
            "investigation_status.json",
            {
                "status": "CANDIDATE",
                "complete": True,
                "request_count": 1,
                "reason": "completed",
            },
        ),
        (
            "investigation_result.json",
            {
                "findings": [
                    asdict(normalize_dast(intent, execution, outcome).findings[0])
                    | ({"severity": severity} if severity else {})
                ]
            },
        ),
    ):
        child_api.write_text(name, json.dumps(record))
    child_api.write_text("report.json", report.canonical_json)
    child_api.write_text("report.md", report.markdown)
    child_api.write_text("investigation_steps.json", "[]")
    parent_api.write_text(
        "investigation_status.json",
        json.dumps(
            {
                "status": "CANDIDATE",
                "complete": True,
                "request_count": 1,
                "reason": "completed",
            }
        ),
    )
    save_case(
        parent_api,
        {
            "schema_version": 3,
            "case_id": case_id,
            "origin": intent.target.locator,
            "operator_uid": os.getuid(),
            "segments": [child],
            "pending": False,
            "status": "CANDIDATE",
            "approval_identity": "a" * 64,
        },
    )
    actor = {"user_id": "alice", "role": "operator"}
    task = web.validate_task(
        {"target": intent.target.locator, "task": "Inspect"},
        settings["beescan"]["investigation"],
    )
    invocation = web._WebInvocation(
        service, actor, task, "standard", child, case_id, web._SEAL
    )
    invocation.bind(parent_api, case_id)
    invocation.bind(child_api, child)
    for path in storage.rglob("*"):
        path.chmod(0o700 if path.is_dir() else 0o600)
    _, snapshot = load_case(storage, case_id)
    web._persist(
        parent_api,
        "web_receipt.json",
        service._receipt(snapshot, settings, case_id=case_id),
    )
    return settings, storage, app, case_id, finding_id


def test_workspace_overview_keeps_authenticated_candidates_and_verified_separate():
    from beeagent_module.interfaces.ui.beescan_detail import _workspace_overview

    view = {
        "status": "CANDIDATE",
        "summary": {
            "request_count": 4,
            "request_count_confirmed": 4,
            "request_count_exact": False,
            "request_count_incomplete": 7,
            "request_count_incomplete_exact": True,
            "execution_count": 3,
            "execution_errors": 1,
            "findings_complete": True,
            "runs": [{"status": "PARTIAL"}, {"status": "CANDIDATE"}],
            "findings": [
                {
                    "finding_id": "candidate-high",
                    "severity": "high",
                    "review_disposition": "candidate",
                },
                {
                    "finding_id": "verified-medium",
                    "severity": "medium",
                    "review_disposition": "verified",
                },
            ],
        },
        "finding_reviews": {},
    }

    overview = _workspace_overview(view, "web-chat-" + "a" * 48, "en")

    values = {item["label"]: item["value"] for item in overview["items"]}
    assert values == {
        "Status": "Candidate",
        "Confirmed HTTP requests": 4,
        "Request count accuracy": "Partial",
        "Incomplete Run request count": 7,
        "Runs": 2,
        "Executions": 3,
        "Partial runs": 1,
        "Failed operations": 1,
        "High": 0,
        "Medium": 1,
        "Low": 0,
        "Candidates": 1,
        "Verified": 1,
    }


def test_network_exchange_detail_route_renders_authenticated_http_evidence(
    tmp_path, monkeypatch
):
    from beeagent_module.integrations.beescan import executions

    _, _, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = host.conversations.create(
        {"nonce": host.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]
    with host.conversations.lock(case_id, actor):
        state = host.conversations.read(case_id, actor)
        host.conversations.append(
            state,
            "context",
            {"target": "https://example.test"},
            host.conversations.nonce(actor, case_id, state["revision"]),
            actor,
        )
        child_run = "web-" + "b" * 48
        host.conversations.append(
            state,
            "run",
            {"run_id": child_run, "context_revision": state["context_revision"]},
            host.conversations.nonce(actor, case_id, state["revision"]),
            actor,
        )
    request_hash = "a" * 64
    record = {
        "id": "execution-controlled",
        "run_id": child_run,
        "kind": "discovery",
        "status": "COMPLETED",
        "http_records": [
            {
                "request_sha256": request_hash,
                "response_sha256": "c" * 64,
                "status_code": 200,
                "method": "GET",
                "path": "/",
                "duration_ms": 7,
            }
        ],
    }
    monkeypatch.setattr(executions, "records_for_run", lambda *args: [record])
    inspect = host.inspect

    def inspect_controlled(run_id, current_actor, **kwargs):
        if run_id == child_run:
            return {
                "run_id": child_run,
                "case_id": case_id,
                "status": "COMPLETED",
                "timeline": [],
                "evidence_authenticated": False,
            }
        return inspect(run_id, current_actor, **kwargs)

    monkeypatch.setattr(host, "inspect", inspect_controlled)
    client, _ = authenticated(app)
    target_requests = []
    monkeypatch.setattr(
        host, "start", lambda *args, **kwargs: target_requests.append(args)
    )
    network = client.get("/beescan", params={"run_id": case_id, "panel": "network"})
    assert network.status_code == 200, network.text
    match = re.search(
        r'<a href="([^\"]*exchange=[0-9a-f]{64}[^\"]*)"[^>]*>Details</a>',
        network.text,
    )
    assert match is not None
    href = html.unescape(match.group(1))
    assert all(
        f"{key}={value}" in href
        for key, value in (
            ("panel", "network"),
            ("run_id", case_id),
            ("execution_run", child_run),
            ("execution_id", "execution-controlled"),
            ("exchange", request_hash),
        )
    )
    response = client.get(href)
    assert response.status_code == 200, response.text
    assert all(label in response.text for label in ("Request", "Response", "Evidence"))
    assert "Headers" in response.text and "Body" in response.text
    assert request_hash in response.text
    assert "response_sha256" not in response.text and "c" * 64 not in response.text
    assert target_requests == []
    missing = href.replace("&exchange=" + request_hash, "")
    missing_response = client.get(missing)
    assert missing_response.status_code in {403, 503}
    assert missing_response.status_code != 500
    assert "network_observation_not_found" not in missing_response.text
    foreign = href.replace("exchange=" + request_hash, "exchange=" + "d" * 64)
    foreign_response = client.get(foreign)
    assert foreign_response.status_code in {403, 503}
    assert foreign_response.status_code != 500
    assert "network_observation_not_found" not in foreign_response.text
    assert target_requests == []


def test_workspace_overview_route_localizes_incomplete_and_reviewed_findings(
    tmp_path, monkeypatch
):
    _, _, app, case_id, _ = reviewed_dast_fixture(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    inspect_case = host.inspect_case
    client, _ = authenticated(app)

    for locale, unavailable, candidates, verified in (
        ("en", "Unavailable", "Candidates", "Verified"),
        ("ru", "Недоступно", "Кандидаты", "Подтверждённые"),
    ):
        response = client.get(
            "/beescan",
            params={"run_id": case_id, "panel": "overview", "lang": locale},
        )
        assert response.status_code == 200, response.text
        assert candidates in response.text
        assert verified in response.text
        assert "Partial checks" not in response.text
        assert "Partial runs" in response.text or "Частичные запуски" in response.text
        assert f"/beescan/cases/{case_id}?lang={locale}" in response.text

    def incomplete(actual_case_id, actor):
        view = inspect_case(actual_case_id, actor)
        return view | {
            "summary": view.get("summary", {}) | {"findings_complete": False}
        }

    monkeypatch.setattr(host, "inspect_case", incomplete)
    response = client.get(
        "/beescan",
        params={"run_id": case_id, "panel": "overview", "lang": "en"},
    )
    assert response.status_code == 200, response.text
    assert response.text.count("Unavailable") >= 5


def test_workspace_results_filter_authenticated_findings(tmp_path, monkeypatch):
    _, _, app, case_id, finding_id = reviewed_dast_fixture(
        tmp_path, monkeypatch, severity="medium"
    )
    client, _ = authenticated(app)
    listing = client.get("/beescan?tab=results&lang=en")
    assert listing.status_code == 200 and "Review required" in listing.text
    assert re.search(
        rf'href="/beescan/cases/{case_id}[^"]*"[^>]*>\s*http',
        listing.text,
    )
    assert client.get(f"/beescan/cases/{case_id}?lang=en").status_code == 200
    match = client.get(f"/beescan/cases/{case_id}", params={"severity": "medium"})
    mismatch = client.get(f"/beescan/cases/{case_id}", params={"severity": "high"})
    assert match.status_code == mismatch.status_code == 200
    assert finding_id not in match.text
    assert finding_id not in mismatch.text


def test_execution_inspector_requires_signed_conversation_run(tmp_path, monkeypatch):
    from beeagent_module.integrations.beescan.case_state import digest
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.executions import publish_lifecycle

    settings, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = host.conversations.create(
        {"nonce": host.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]
    run_id = "web-" + "a" * 48
    execution_id = "execution-" + run_id
    state = host.conversations.read(case_id, actor)
    context = {"target": "https://example.test:443"}
    binding = {
        "run_id": run_id,
        "case_id": run_id,
        "parent_case_id": case_id,
        "principal_id": actor["user_id"],
        "target": "https://example.test",
        "mode": "quick",
        "context_sha256": digest({"context": context, "attachments": []}),
        "authority_sha256": digest(settings["beescan"]),
    }
    host.conversations.append(
        state,
        "run",
        {
            "run_id": run_id,
            "context": context,
            "attachments": [],
            "authority_sha256": binding["authority_sha256"],
            "context_revision": 0,
        },
        "execution",
        actor,
    )
    api = _api(storage, run_id, logging.getLogger("test"))
    web._persist(
        api,
        "web_owner.json",
        {"binding": binding, "signature": web._sign(settings, binding)},
    )
    publish_lifecycle(api, settings, run_id, "REFUSED", reason="target_excluded")
    web._persist(
        api,
        "investigation_status.json",
        {"status": "REFUSED", "complete": False, "reason": "target_excluded"},
    )

    def no_execution(*args, **kwargs):
        pytest.fail("A read entered the execution path")

    monkeypatch.setattr(host, "start", no_execution)
    monkeypatch.setattr(web, "execute_investigation", no_execution)
    params = {
        "case_id": case_id,
        "run_id": run_id,
        "execution_id": execution_id,
        "lang": "en",
    }
    url = "/api/beescan/execution"
    alice, _ = authenticated(app)
    bob, _ = authenticated(app, "bob")
    response = alice.get(url, params=params)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    data = response.json()["data"]
    assert data["id"] == execution_id
    assert data["sections"]["overview"] == [
        {"label": "Status", "value": "Refused"},
        {"label": "Tool", "value": "Investigation"},
        {"label": "Duration, s", "value": "Unavailable"},
    ]
    assert "logs" not in data["sections"]
    assert {"label": "Host diagnostic code", "value": "target_excluded"} in data[
        "sections"
    ]["technical"]
    assert TestClient(app).get(url, params=params).status_code in {401, 403}
    assert bob.get(url, params=params).status_code == 403
    assert (
        alice.get(url, params=params | {"run_id": "web-" + "b" * 48}).status_code == 403
    )
    assert (
        alice.get(url, params=params | {"execution_id": "execution-other"}).status_code
        == 403
    )
    assert (
        alice.get(url, params=params | {"execution_id": "../case.json"}).status_code
        == 400
    )
    assert alice.get(url, params=params | {"artifact": "case.json"}).status_code == 400
    assert (
        alice.get(url, params=[*params.items(), ("run_id", run_id)]).status_code == 400
    )
    status = alice.get("/api/beescan/status", params={"run_id": case_id, "lang": "ru"})
    assert status.status_code == 200
    cards = status.json()["data"]["presentation"]["messages"]
    assert [(item["id"], item["name"]) for item in cards] == [
        (execution_id, "Исследование"),
        ("result-" + run_id, "Результат этапа"),
    ]
    detail_url = f"/beescan/cases/{case_id}?lang=ru"
    assert cards[-1]["result"]["href"] == detail_url
    detail = alice.get(detail_url)
    assert detail.status_code == 200
    assert detail.headers["cache-control"] == "no-store"
    assert "data-graph-canvas" not in detail.text
    assert "Журнал" in detail.text and "Недоступно" in detail.text
    assert f"REFUSED · Case {case_id} · Run {run_id}" in detail.text
    assert "WARNING" in detail.text and "data-log-copy" in detail.text
    assert "Разделы кейса" not in detail.text and ">Граф<" not in detail.text
    nodes = alice.get(detail_url + "&tab=nodes")
    assert nodes.status_code == 200
    assert re.search(r'data-graph-workspace="[0-9a-f]{64}"', nodes.text)
    assert 'data-graph-node="execution:' not in nodes.text
    assert "data-log-message" not in nodes.text
    assert bob.get(detail_url + "&tab=nodes").status_code == 403
    workspace_url = "/beescan?" + urlencode(
        {"run_id": case_id, "lang": "ru", "panel": "network"}
    )
    composed = alice.get(workspace_url)
    assert composed.status_code == 200
    assert 'data-active-panel="network"' in composed.text
    assert f'data-graph-node="execution:{run_id}:{execution_id}"' not in composed.text
    assert 'data-beeui-table-id="beescan-network"' in composed.text
    assert 'name="panel" value="network"' in composed.text
    assert (
        f'href="/beescan?lang=en&amp;panel=network&amp;run_id={case_id}"'
        in composed.text
    )
    assert 'data-workspace-panel="results"' in composed.text
    assert re.search(r'data-workspace-panel="terminal"[^>]*hidden', composed.text)
    assert "data-managed-terminal" in composed.text
    assert bob.get(workspace_url).status_code == 403
    for tab in ("nodes", "terminal", "network"):
        workspace = alice.get(
            "/beescan", params={"tab": tab, "run_id": case_id, "lang": "en"}
        )
        assert workspace.status_code == 200
        assert (
            bob.get("/beescan", params={"tab": tab, "run_id": case_id}).status_code
            == 403
        )
        if tab == "nodes":
            assert (
                f'data-graph-node="execution:{run_id}:{execution_id}"'
                not in workspace.text
            )
            assert 'data-graph-node="' not in workspace.text
        elif tab == "terminal":
            assert "data-managed-terminal" in workspace.text
            assert "data-log-message" not in workspace.text
        else:
            assert "request and response bodies are unavailable" in workspace.text
    assert alice.get(detail_url + "&tab=other").status_code == 403
    assert bob.get(detail_url).status_code == 403
    assert authenticated(app, "outsider")[0].get(detail_url).status_code == 403
    restarted = build_beeui_app(settings, logging.getLogger("test-restart"), storage)
    restarted.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(
        settings
    )
    restored = authenticated(restarted)[0].get(detail_url)
    assert restored.status_code == 200
    restored_nodes = authenticated(restarted)[0].get(
        "/beescan", params={"tab": "nodes", "run_id": case_id}
    )
    assert (
        f'data-graph-node="execution:{run_id}:{execution_id}"'
        not in restored_nodes.text
    )
    assert TestClient(app).get(detail_url, follow_redirects=False).status_code in {
        303,
        307,
        401,
        403,
    }
    assert alice.get(detail_url + "&lang=en").status_code == 403
    assert alice.get(detail_url + "&severity=critical").status_code == 403
    assert alice.get(f"/beescan/cases/{run_id}").status_code == 403
    results = alice.get("/beescan?tab=results&lang=en")
    assert results.status_code == 200
    assert "/beescan/cases/" + case_id in results.text
    selected_results = alice.get(
        "/beescan", params={"tab": "results", "lang": "en", "run_id": case_id}
    )
    assert selected_results.status_code == 200
    assert 'data-beeui-table-id="beescan-cases"' in selected_results.text
    assert "data-chat-composer" not in selected_results.text
    assert "Select a Case to inspect saved results." not in selected_results.text
    assert f"run_id={case_id}" in selected_results.text
    assert "page_size=50" in selected_results.text
    report_href = f"/beescan?run_id={run_id}&amp;lang=en&amp;tab=results"
    assert f'href="{report_href}"' not in results.text

    original_view = host.inspect_case(case_id, actor)
    with monkeypatch.context() as scoped:
        findings = [
            {
                "finding_id": f"fixture-{level}",
                "title": title,
                "severity": level,
                "review_disposition": disposition,
                "run_id": run_id,
            }
            for level, title, disposition in [
                ("medium", "Medium reviewed fixture", "verified"),
                ("high", "High candidate fixture", "candidate"),
            ]
        ]
        summary = {**original_view["summary"], "findings": findings}
        scoped.setattr(
            host, "inspect_case", lambda *_: {**original_view, "summary": summary}
        )
        assert "High candidate fixture" in alice.get(detail_url).text
        filtered = alice.get(detail_url + "&severity=medium")
        assert filtered.status_code == 200
        assert "Medium reviewed fixture" in filtered.text
        assert "High candidate fixture" not in filtered.text

    publish_lifecycle(api, settings, run_id, "RUNNING")
    unavailable = alice.get(url, params=params)
    assert unavailable.status_code == 200
    assert unavailable.json()["data"]["sections"]["overview"][0] == {
        "label": "Status",
        "value": "Unavailable",
    }
    publish_lifecycle(api, settings, run_id, "TIMEOUT", reason="dast_deadline")
    assert alice.get(url, params=params).json()["data"]["sections"]["overview"][0] == {
        "label": "Status",
        "value": "Timed out",
    }
    publish_lifecycle(api, settings, run_id, "ERROR", reason="PRIVATE-RAW-OUTPUT")
    error_log = alice.get(detail_url)
    assert error_log.status_code == 200
    assert f"ERROR · Case {case_id} · Run {run_id}" in error_log.text
    assert "PRIVATE-RAW-OUTPUT" not in error_log.text
    publish_lifecycle(api, settings, run_id, "QUEUED")
    host.conversations.pending[run_id] = ()
    assert (
        alice.get(url, params=params).json()["data"]["sections"]["overview"][0]["value"]
        == "Queued"
    )
    del host.conversations.pending[run_id]
    host.conversations.running.add(run_id)
    publish_lifecycle(api, settings, run_id, "RUNNING")
    discovery = {"kind": "discovery", "run_id": run_id}
    publish_lifecycle(api, settings, run_id, "RUNNING", execution=discovery)
    assert (
        alice.get(url, params=params).json()["data"]["sections"]["overview"][0]["value"]
        == "Running"
    )
    graph_before = alice.get(
        "/api/beescan/status",
        params={"run_id": case_id, "lang": "en", "canvas": "graph"},
    )
    assert graph_before.status_code == 200, graph_before.text
    before_nodes = graph_before.json()["data"]["presentation"]["canvas_graph"]["nodes"]
    child = "dast-" + "b" * 32
    child_api = _api(storage, child, logging.getLogger("test"))
    child_binding = binding | {"run_id": child}
    web._persist(
        child_api,
        "web_owner.json",
        {"binding": child_binding, "signature": web._sign(settings, child_binding)},
    )
    verification = {
        "kind": "verification",
        "run_id": child,
        "action_id": "action-1",
        "provider": "zap",
        "profile": "test-profile",
    }
    publish_lifecycle(api, settings, run_id, "RUNNING", execution=verification)
    active_detail = alice.get(detail_url)
    assert active_detail.status_code == 200, active_detail.text
    active_nodes = alice.get("/beescan", params={"tab": "nodes", "run_id": case_id})
    assert 'data-node-kind="action"' not in active_nodes.text
    assert f"Execution {child} · Action action-1" in active_detail.text
    assert "INFO" in active_detail.text
    assert 'data-graph-node="' not in active_nodes.text
    assert f'data-graph-node="execution:{run_id}:{child}"' not in active_nodes.text

    from beeagent_module.integrations.beescan import executions

    with monkeypatch.context() as scoped:
        read_records = executions.records_for_run
        inspect = host.inspect

        def audit_records(*args):
            return [
                {**item, "artifact": "case.json"} if item["run_id"] == child else item
                for item in read_records(*args)
            ]

        def inspect_audit(identifier, *args, **kwargs):
            view = inspect(identifier, *args, **kwargs)
            if identifier == run_id:
                return {
                    **view,
                    "evidence_authenticated": True,
                    "observations": [
                        {
                            "run_id": child,
                            "status": "PARTIAL",
                            "endpoint": "/private-fixture",
                        },
                        {"run_id": "foreign-fixture", "status": "CANDIDATE"},
                    ],
                    "coverage": {"fixture": [{"status": "PARTIAL"}]},
                    "recorded_decisions": 2,
                    "stop_reason": "target_excluded",
                }
            return view

        scoped.setattr(executions, "records_for_run", audit_records)
        scoped.setattr(host, "inspect", inspect_audit)
        audit = alice.get(detail_url)
        assert audit.status_code == 200
        audit_nodes = alice.get("/beescan", params={"tab": "nodes", "run_id": case_id})
        assert 'data-node-kind="observation"' not in audit_nodes.text
        assert "С проверками: 1/1" in audit.text
        assert "/private-fixture" not in audit.text
        assert "foreign-fixture" not in audit.text
    child_params = params | {"execution_id": "execution-" + child}
    response = alice.get(url, params=child_params)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["sections"]["overview"][0]["value"] == "Running"
    assert {"label": "Action", "value": "action-1", "copy": True} in data["sections"][
        "connections"
    ]
    assert all(row["label"] != "Evidence" for row in data["sections"]["connections"])
    projected = alice.get(
        "/api/beescan/status", params={"run_id": case_id, "lang": "en"}
    )
    cards = projected.json()["data"]["presentation"]["messages"]
    live_graph = alice.get(
        "/api/beescan/status",
        params={"run_id": case_id, "lang": "en", "canvas": "graph"},
    )
    assert live_graph.status_code == 200, live_graph.text
    graph_nodes = live_graph.json()["data"]["presentation"]["canvas_graph"]["nodes"]
    assert graph_nodes == before_nodes
    assert graph_nodes == []
    assert "PRIVATE-RAW-OUTPUT" not in live_graph.text
    assert (
        bob.get(
            "/api/beescan/status",
            params={"run_id": case_id, "lang": "en", "canvas": "graph"},
        ).status_code
        == 403
    )
    assert [(card["id"], card["status"]) for card in cards] == [
        (execution_id, "Completed"),
        ("execution-" + child, "Running"),
    ]
    assert cards[1]["execution"]["progress"] == {"completed": None, "total": None}
    html = alice.get("/beescan", params={"run_id": case_id, "tab": "investigation"})
    assert html.status_code == 200
    assert html.text.index(f'data-message-id="{execution_id}"') < html.text.index(
        f'data-message-id="execution-{child}"'
    )
    foreign_binding = child_binding | {"parent_case_id": "foreign"}
    web._persist(
        child_api,
        "web_owner.json",
        {"binding": foreign_binding, "signature": web._sign(settings, foreign_binding)},
    )
    assert alice.get(url, params=child_params).status_code == 403
    assert alice.get(detail_url).status_code == 403
    assert (
        alice.get(
            "/api/beescan/status",
            params={"run_id": case_id, "lang": "en", "canvas": "graph"},
        ).status_code
        == 403
    )
    web._persist(
        child_api,
        "web_owner.json",
        {"binding": child_binding, "signature": web._sign(settings, child_binding)},
    )
    host.conversations.running.clear()
    assert (
        alice.get(url, params=child_params).json()["data"]["sections"]["overview"][0][
            "value"
        ]
        == "Unavailable"
    )
    publish_lifecycle(api, settings, run_id, "COMPLETED", execution=verification)
    assert (
        alice.get(url, params=child_params).json()["data"]["sections"]["overview"][0][
            "value"
        ]
        == "Completed"
    )
    marker = api.artifact_dir() / "web_execution.json"
    record = json.loads(marker.read_text())
    record["value"]["status"] = "COMPLETED"
    marker.write_text(json.dumps(record))
    assert alice.get(url, params=params).status_code == 403


def web_review_payload(case_id, finding_id):
    from beeagent_module.integrations.beescan.review import ATTESTATION

    return {
        "case_id": case_id,
        "finding_id": finding_id,
        "disposition": "verified",
        "decision_basis": "Independent synthetic fixture review",
        "evidence_text": "Independent reviewer fixture observation of a controlled response",
        "independence_attestation": ATTESTATION,
    }


def web_report_payload(case_id, finding_id, review_id, *, complete=False):
    return {
        "case_id": case_id,
        "finding_id": finding_id,
        "review_id": review_id,
        "prerequisites": ["Authorized laboratory"] if complete else [],
        "reproduction_steps": ["Use the independently recorded laboratory procedure"]
        if complete
        else [],
        "expected_behavior": "Refuse access" if complete else None,
        "observed_behavior": "Controlled file access" if complete else None,
        "impact": "Read controlled fixture data" if complete else None,
        "remediation": "Restrict path resolution",
        "program_requirements": "Laboratory rules checked" if complete else None,
        "reproduction_confirmed": complete,
        "impact_confirmed": complete,
        "program_confirmed": complete,
    }


@pytest.mark.parametrize("interrupt", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_delete_review_report_human_evidence(tmp_path, monkeypatch, interrupt, legacy):
    import hashlib

    from beeagent_module.integrations.beescan.case_state import digest
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.executions import publish_lifecycle

    source_id, segment = "web-" + "a" * 48, "dast-" + "b" * 32
    settings, storage, app, _, finding = reviewed_dast_fixture(
        tmp_path, monkeypatch, case_id=source_id, child=segment
    )
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    case = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    neighbor = host.conversations.create({"nonce": host.nonce(actor)}, actor)["case_id"]
    context = {"target": "http://127.0.0.1:18080"}
    for run_id in (source_id, segment):
        api = _api(storage, run_id, logging.getLogger("review-delete-fixture"))
        record = json.loads((api.artifact_dir() / "web_owner.json").read_text())
        record["binding"].update(
            parent_case_id=case,
            context_sha256=digest({"context": context, "attachments": []}),
        )
        record["signature"] = web._sign(settings, record["binding"])
        web._persist(api, "web_owner.json", record)
    publish_lifecycle(
        _api(storage, source_id, logging.getLogger("review-delete-fixture")),
        settings,
        source_id,
        "COMPLETED",
    )
    with host.conversations.lock(case, actor):
        state = host.conversations.read(case, actor)
        host.conversations.append(state, "context", context, "context", actor)
        host.conversations.append(
            state,
            "run",
            {
                "run_id": source_id,
                "context_revision": 1,
                "context": context,
                "attachments": [],
                "authority_sha256": digest(settings["beescan"]),
            },
            "run",
            actor,
        )
    review_payload = web_review_payload(source_id, finding)
    review = execute(client, headers, review_payload, "beescan_review").json()
    assert review["ok"], review
    review_id = review["data"]["review_id"]
    reports = []
    for _ in range(2):
        report = execute(
            client,
            headers,
            web_report_payload(source_id, finding, review_id, complete=True),
            "beescan_report_prepare",
        ).json()
        assert report["ok"], report
        reports.append(report["data"]["report_run_id"])
    evidence_hash = hashlib.sha256(review_payload["evidence_text"].encode()).hexdigest()
    claim, intent = "he-" + evidence_hash[:48], ".he-intent-" + evidence_hash + ".json"
    if legacy:
        (storage / "runs" / intent).unlink()
    neighbor_root = storage / "runs" / neighbor
    before = {
        str(path.relative_to(neighbor_root)): path.read_bytes()
        for path in neighbor_root.rglob("*")
        if path.is_file()
    }
    payload = {
        "case_id": case,
        "nonce": host.management_nonce(case, actor),
        "confirmation": "DELETE",
    }
    if not legacy:
        intent_path = storage / "runs" / intent
        intent_original = intent_path.read_bytes()
        intent_path.write_bytes(b"{corrupted")
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        intent_path.write_bytes(intent_original)
    other, other_headers = authenticated(app, "bob")
    assert not execute(other, other_headers, payload, "beescan_delete").json()["ok"]
    assert not execute(
        client, headers, payload | {"nonce": payload["nonce"] + "x"}, "beescan_delete"
    ).json()["ok"]
    receipt_path = storage / "runs" / review_id / "module-beescan" / "receipt.json"
    receipt_original = receipt_path.read_bytes()
    receipt = json.loads(receipt_original)
    receipt["signature"] = "0" * 64
    receipt_path.write_text(json.dumps(receipt))
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    receipt_path.write_bytes(receipt_original)
    os.link(receipt_path, storage / "foreign-review-link")
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    (storage / "foreign-review-link").unlink()
    link = receipt_path.parent / "unexpected"
    link.symlink_to(receipt_path)
    assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
    link.unlink()
    if legacy:
        from beeagent_module.integrations.beescan.review import _web_review_id

        foreign_id = _web_review_id(neighbor, "other-finding")
        foreign_api = _api(storage, foreign_id, logging.getLogger("legacy-ambiguity"))
        foreign_binding = {
            **receipt["binding"],
            "run_id": foreign_id,
            "case_id": neighbor,
            "finding_id": "other-finding",
        }
        web._persist(
            foreign_api,
            "receipt.json",
            {
                "binding": foreign_binding,
                "signature": web._sign(settings, foreign_binding),
            },
        )
        foreign_before = (foreign_api.artifact_dir() / "receipt.json").read_bytes()
        assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        assert (
            foreign_api.artifact_dir() / "receipt.json"
        ).read_bytes() == foreign_before
        assert {
            str(path.relative_to(neighbor_root)): path.read_bytes()
            for path in neighbor_root.rglob("*")
            if path.is_file()
        } == before
        (foreign_api.artifact_dir() / "receipt.json").unlink()
        foreign_api.artifact_dir().rmdir()
        foreign_api.artifact_dir().parent.rmdir()
    if interrupt:
        unlink = os.unlink

        def fail(path, *args, **kwargs):
            result = unlink(path, *args, **kwargs)
            if path == "receipt.json":
                raise OSError("injected package interruption")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(os, "unlink", fail)
            assert not execute(client, headers, payload, "beescan_delete").json()["ok"]
        with pytest.raises(PermissionError):
            with host.conversations.lock(case, actor):
                pass
        assert not execute(client, headers, review_payload, "beescan_review").json()[
            "ok"
        ]
        assert not execute(
            client,
            headers,
            web_report_payload(source_id, finding, review_id, complete=True),
            "beescan_report_prepare",
        ).json()["ok"]
    result = execute(client, headers, payload, "beescan_delete").json()
    assert result["ok"], result
    assert all(
        not (storage / "runs" / item).exists()
        for item in [case, source_id, segment, review_id, claim, *reports]
    )
    assert not (storage / "runs" / intent).exists()
    assert {
        str(path.relative_to(neighbor_root)): path.read_bytes()
        for path in neighbor_root.rglob("*")
        if path.is_file()
    } == before
    assert client.get("/beescan", params={"run_id": case}).status_code != 200
    host.executor.shutdown(wait=True)


def test_delete_historical_web_case_with_ambiguous_claim_refuses(tmp_path, monkeypatch):
    import hashlib

    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.review import _web_review_id

    settings, storage, app, source, finding = reviewed_dast_fixture(
        tmp_path, monkeypatch
    )
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    review_payload = web_review_payload(source, finding)
    review = execute(client, headers, review_payload, "beescan_review").json()
    assert review["ok"], review
    review_id = review["data"]["review_id"]
    evidence_hash = hashlib.sha256(review_payload["evidence_text"].encode()).hexdigest()
    (storage / "runs" / (".he-intent-" + evidence_hash + ".json")).unlink()
    receipt = json.loads(
        (storage / "runs" / review_id / "module-beescan" / "receipt.json").read_text()
    )
    foreign_id = _web_review_id("foreign-case", "foreign-finding")
    foreign_api = _api(storage, foreign_id, logging.getLogger("historical-ambiguity"))
    binding = {
        **receipt["binding"],
        "run_id": foreign_id,
        "case_id": "foreign-case",
        "finding_id": "foreign-finding",
    }
    web._persist(
        foreign_api,
        "receipt.json",
        {"binding": binding, "signature": web._sign(settings, binding)},
    )
    before = {
        str(path.relative_to(storage)): path.read_bytes()
        for path in storage.rglob("*")
        if path.is_file()
    }
    result = execute(
        client,
        headers,
        {
            "case_id": source,
            "nonce": host.management_nonce(source, actor),
            "confirmation": "DELETE",
        },
        "beescan_delete",
    ).json()
    assert not result["ok"], result
    assert {
        str(path.relative_to(storage)): path.read_bytes()
        for path in storage.rglob("*")
        if path.is_file()
    } == before
    host.executor.shutdown(wait=True)


def test_human_evidence_intent_survives_claim_allocation_failure(tmp_path, monkeypatch):
    import hashlib

    settings, storage, app, source, finding = reviewed_dast_fixture(
        tmp_path, monkeypatch
    )
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    payload = web_review_payload(source, finding)
    digest_value = hashlib.sha256(payload["evidence_text"].encode()).hexdigest()
    claim = "he-" + digest_value[:48]
    mkdir = os.mkdir

    def fail_after_claim(path, *args, **kwargs):
        result = mkdir(path, *args, **kwargs)
        if path == claim:
            raise OSError("injected claim interruption")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", fail_after_claim)
        assert not execute(client, headers, payload, "beescan_review").json()["ok"]
    intent = storage / "runs" / (".he-intent-" + digest_value + ".json")
    assert intent.exists() and (storage / "runs" / claim).is_dir()
    restarted = build_beeui_app(
        settings, logging.getLogger("human-intent-restart"), storage
    )
    restored = restarted.state.beeagent_adapter.beescan
    restored.reload_settings = lambda: deepcopy(settings)
    fd = os.open(storage / "runs", os.O_RDONLY | os.O_DIRECTORY)
    try:
        packages, intents = restored._inventory_case_reviews(
            fd, source, actor, settings, {}
        )
    finally:
        os.close(fd)
    assert claim in packages and intent.name in intents
    assert not execute(client, headers, payload, "beescan_review").json()["ok"]
    host.executor.shutdown(wait=True)
    restored.executor.shutdown(wait=True)


def test_web_review_report_export_restart_and_immutable_source(tmp_path, monkeypatch):
    from beeagent_module.integrations.beescan.review import inspect_web_reports

    settings, storage, app, case_id, finding_id = reviewed_dast_fixture(
        tmp_path, monkeypatch
    )
    service = app.state.beeagent_adapter.beescan
    client, headers = authenticated(app)
    before = {p: p.read_bytes() for p in storage.rglob("*") if p.is_file()}
    page = client.get(f"/beescan/cases/{case_id}")
    assert '"action_id": "beescan_review"' in page.text
    data = web_review_payload(case_id, finding_id)
    result = execute(client, headers, data, "beescan_review")
    assert result.json()["ok"], result.text
    review_id = result.json()["data"]["review_id"]
    assert execute(client, headers, data, "beescan_review").json()["ok"] is False
    for complete in (False, True):
        prepared = execute(
            client,
            headers,
            web_report_payload(case_id, finding_id, review_id, complete=complete),
            "beescan_report_prepare",
        )
        assert prepared.json()["ok"], prepared.text
        assert prepared.json()["data"]["submission_eligible"] is complete
    actor = {"user_id": "alice", "role": "operator"}
    status = inspect_web_reports(service, case_id, finding_id, actor)
    assert len(status["reports"]) == 2
    report_run = status["reports"][-1]["report_run_id"]
    record = json.loads(
        (storage / "runs" / review_id / "module-beescan/review_record.json").read_text()
    )
    assert record["host_review"]["reviewer_id"] == "alice"
    before_get = {p: p.read_bytes() for p in storage.rglob("*") if p.is_file()}
    query = {
        "case_id": case_id,
        "finding_id": finding_id,
        "report_run_id": report_run,
        "format": "json",
        "download": "true",
    }
    exported = client.get("/api/beescan/report", params=query)
    assert exported.status_code == 200, exported.text
    assert exported.headers["content-disposition"].startswith("attachment;")
    assert exported.headers["cache-control"] == "no-store"
    assert exported.headers["x-content-type-options"] == "nosniff"
    assert (
        client.get(
            "/api/beescan/report", params=[*query.items(), ("format", "markdown")]
        ).status_code
        == 400
    )
    assert exported.json()["review"]["reviewer_id"] == "alice"
    assert data["evidence_text"] not in exported.text
    for output in ("markdown", "draft"):
        response = client.get("/api/beescan/report", params={**query, "format": output})
        assert response.status_code == 200
    preview = client.get("/api/beescan/report", params={**query, "download": "false"})
    assert (
        preview.status_code == 200
        and preview.json()["data"]["content"] == exported.text
    )
    page = client.get(f"/beescan/cases/{case_id}")
    assert page.status_code == 200, page.text
    assert "beescan_report_prepare" in page.text
    assert "Defensive remediation" in page.text
    assert "Operator-reported impact" in page.text
    assert "Restrict path resolution" in page.text
    assert "The result of remediation remains to be verified." in page.text
    localized = client.get(f"/beescan/cases/{case_id}", params={"lang": "ru"})
    assert localized.status_code == 200 and "Защитные рекомендации" in localized.text
    assert data["evidence_text"] not in page.text
    restarted = build_beeui_app(settings, logging.getLogger("restart"), storage)
    restarted.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(
        settings
    )
    restored, _ = authenticated(restarted)
    assert restored.get("/api/beescan/report", params=query).content == exported.content
    assert before_get == {p: p.read_bytes() for p in storage.rglob("*") if p.is_file()}
    assert all(p.read_bytes() == value for p, value in before.items())
    bob, _ = authenticated(app, "bob")
    assert bob.get("/api/beescan/report", params=query).status_code == 403
    for change in (
        {"case_id": "foreign"},
        {"finding_id": "foreign"},
        {"report_run_id": "../secret"},
        {"format": "human_evidence.txt"},
        {"path": "/etc/passwd"},
    ):
        assert client.get(
            "/api/beescan/report", params={**query, **change}
        ).status_code in {400, 403}


@pytest.mark.parametrize("state", ["rejected", "inconclusive"])
def test_web_nonverified_without_evidence(tmp_path, monkeypatch, state):
    _, _, app, case_id, finding_id = reviewed_dast_fixture(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    data = {
        **web_review_payload(case_id, finding_id),
        "disposition": state,
        "evidence_text": "",
        "independence_attestation": None,
    }
    reviewed = execute(client, headers, data, "beescan_review")
    assert reviewed.json()["ok"], reviewed.text
    result = execute(
        client,
        headers,
        web_report_payload(
            case_id, finding_id, reviewed.json()["data"]["review_id"], complete=True
        ),
        "beescan_report_prepare",
    )
    assert result.json()["ok"], result.text
    assert result.json()["data"]["submission_eligible"] is False


@pytest.mark.parametrize(
    "change",
    [
        {"reviewer_id": "bob"},
        {"reviewer_authenticated": True},
        {"decided_at": "2020"},
        {"finding_id": "foreign"},
        {"case_id": "../private"},
        {"evidence_text": ""},
        {"evidence_text": "x" * 4097},
        {"evidence_text": "\x00"},
        {"evidence_text": "Authorization: Bearer PRIVATE"},
        {"independence_attestation": True},
        {"evidence_text": {"path": "/etc/passwd"}},
        {"disposition": "VERIFIED"},
    ],
)
def test_web_review_input_refusals(tmp_path, monkeypatch, change):
    _, storage, app, case_id, finding_id = reviewed_dast_fixture(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    before = {p: p.read_bytes() for p in storage.rglob("*") if p.is_file()}
    result = execute(
        client,
        headers,
        {**web_review_payload(case_id, finding_id), **change},
        "beescan_review",
    )
    assert not result.json()["ok"], result.text
    assert before == {p: p.read_bytes() for p in storage.rglob("*") if p.is_file()}


@pytest.mark.parametrize("name", ["bob", "viewer", "limited", "outsider"])
def test_web_review_authority_and_csrf(tmp_path, monkeypatch, name):
    _, storage, app, case_id, finding_id = reviewed_dast_fixture(tmp_path, monkeypatch)
    client, headers = authenticated(app, name)
    result = execute(
        client, headers, web_review_payload(case_id, finding_id), "beescan_review"
    )
    assert result.status_code == 403 or not result.json()["ok"]
    owner, _ = authenticated(app)
    assert (
        execute(
            owner, {}, web_review_payload(case_id, finding_id), "beescan_review"
        ).status_code
        == 403
    )
    assert not list(storage.glob("runs/wr-*"))


@pytest.mark.parametrize("fault", ["source", "write", "rename", "receipt", "authority"])
def test_web_review_interrupted_publication(tmp_path, monkeypatch, fault):
    from beeagent_module.integrations.beescan import review

    settings, storage, app, case_id, finding_id = reviewed_dast_fixture(
        tmp_path, monkeypatch
    )
    client, headers = authenticated(app)
    original = review._write

    def write(api, fd, name, content):
        result = original(api, fd, name, content)
        if name == "receipt.pending.json":
            if fault == "source":
                (
                    storage / "runs/dast-review-child/module-beescan/dast_evidence.json"
                ).write_text("{}")
            elif fault == "write":
                raise OSError("interrupted")
            elif fault == "rename":
                monkeypatch.setattr(
                    review.os,
                    "replace",
                    lambda *a, **kw: (_ for _ in ()).throw(OSError("interrupted")),
                )
            elif fault == "receipt":
                (api.artifact_dir() / name).write_text("{}")
            else:
                settings["beescan"]["investigation"]["web"]["enabled"] = False
        return result

    monkeypatch.setattr(review, "_write", write)
    result = execute(
        client, headers, web_review_payload(case_id, finding_id), "beescan_review"
    )
    assert not result.json()["ok"], result.text
    assert not list(storage.glob("runs/wr-*/module-beescan/receipt.json"))


def test_candidate_report_and_offline_review_export(tmp_path, monkeypatch):
    import socket

    from beeagent_module.integrations.beescan import dast_runner
    from beeagent_module.integrations.beescan.review import inspect_web_reports

    _, storage, app, case_id, finding_id = reviewed_dast_fixture(tmp_path, monkeypatch)
    client, headers = authenticated(app)

    def denied(*args, **kwargs):
        raise AssertionError("target_network_or_scanner_invocation")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(dast_runner, "run_zap", denied)
    candidate = execute(
        client,
        headers,
        web_report_payload(case_id, finding_id, "", complete=True),
        "beescan_report_prepare",
    )
    assert candidate.json()["ok"], candidate.text
    assert candidate.json()["data"]["submission_eligible"] is False
    reviewed = execute(
        client, headers, web_review_payload(case_id, finding_id), "beescan_review"
    )
    assert reviewed.json()["ok"], reviewed.text
    result = execute(
        client,
        headers,
        web_report_payload(
            case_id, finding_id, reviewed.json()["data"]["review_id"], complete=True
        ),
        "beescan_report_prepare",
    )
    assert result.json()["ok"], result.text
    summaries = inspect_web_reports(
        app.state.beeagent_adapter.beescan,
        case_id,
        finding_id,
        {"user_id": "alice", "role": "operator"},
    )
    assert len(summaries["reports"]) == 2
    report_run = result.json()["data"]["report_run_id"]
    query = {
        "case_id": case_id,
        "finding_id": finding_id,
        "report_run_id": report_run,
        "format": "json",
        "download": "true",
    }
    assert client.get("/api/beescan/report", params=query).status_code == 200


@pytest.mark.parametrize(
    "fault",
    [
        "tamper",
        "missing",
        "symlink",
        "permissions",
        "hardlink",
        "oversize",
        "review_record",
        "source",
        "ownership",
    ],
)
def test_web_report_integrity_refusals(tmp_path, monkeypatch, fault):
    import os

    _, storage, app, case_id, finding_id = reviewed_dast_fixture(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    reviewed = execute(
        client, headers, web_review_payload(case_id, finding_id), "beescan_review"
    )
    assert reviewed.json()["ok"], reviewed.text
    review_id = reviewed.json()["data"]["review_id"]
    prepared = execute(
        client,
        headers,
        web_report_payload(case_id, finding_id, review_id),
        "beescan_report_prepare",
    )
    assert prepared.json()["ok"], prepared.text
    run_id = prepared.json()["data"]["report_run_id"]
    path = storage / "runs" / run_id / "module-beescan/vulnerability.json"
    if fault == "missing":
        path.unlink()
    elif fault == "symlink":
        saved = path.with_name("saved.json")
        path.rename(saved)
        path.symlink_to(saved.name)
    elif fault == "permissions":
        path.chmod(0o644)
    elif fault == "hardlink":
        os.link(path, path.with_name("linked.json"))
    elif fault == "oversize":
        path.write_text("x" * 131073)
    elif fault == "review_record":
        (storage / "runs" / review_id / "module-beescan/review_record.json").write_text(
            "{}"
        )
    elif fault == "source":
        (
            storage / "runs/dast-review-child/module-beescan/dast_handoff.json"
        ).write_text("{}")
    elif fault == "ownership":
        (storage / "runs" / case_id / "module-beescan/web_owner.json").write_text("{}")
    else:
        path.write_text("{}")
    query = {
        "case_id": case_id,
        "finding_id": finding_id,
        "report_run_id": run_id,
        "format": "json",
        "download": "true",
    }
    assert client.get("/api/beescan/report", params=query).status_code == 403
    if fault == "missing":
        from beeagent_module.integrations.beescan.review import inspect_web_reports

        with pytest.raises(ValueError):
            inspect_web_reports(
                app.state.beeagent_adapter.beescan,
                case_id,
                finding_id,
                {"user_id": "alice", "role": "operator"},
            )


def test_web_automated_and_claimed_evidence_refusal(tmp_path, monkeypatch):
    import hashlib

    _, storage, app, case_id, finding_id = reviewed_dast_fixture(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    data = web_review_payload(case_id, finding_id)
    automated = (
        storage / "runs/dast-review-child/module-beescan/dast_evidence.json"
    ).read_text()
    assert not execute(
        client, headers, {**data, "evidence_text": automated}, "beescan_review"
    ).json()["ok"]
    claim = (
        storage
        / "runs"
        / ("he-" + hashlib.sha256(data["evidence_text"].encode()).hexdigest()[:48])
    )
    claim.mkdir(mode=0o700)
    assert not execute(client, headers, data, "beescan_review").json()["ok"]
    assert not list(storage.glob("runs/wr-*"))


def test_web_details_seeded_fuzz_and_expired_execution_authority(tmp_path, monkeypatch):
    import random

    from beeagent_module.integrations.beescan.review import _web_details

    settings, storage, app, case_id, finding_id = reviewed_dast_fixture(
        tmp_path, monkeypatch
    )
    generator = random.Random(365)
    valid = web_report_payload(case_id, finding_id, "")
    details = {
        key: value
        for key, value in valid.items()
        if key not in {"case_id", "finding_id", "review_id"}
    }
    for _ in range(250):
        key = generator.choice(tuple(details))
        value = generator.choice([{}, 1, [], "\x00", "я" * 16385])
        if key in {"prerequisites", "reproduction_steps"} and value == []:
            continue
        with pytest.raises((ValueError, TypeError)):
            _web_details({**details, key: value})
    settings["beescan"]["investigation"]["approval"]["transport"]["expires_at"] = (
        "2020-01-01T00:00:00+00:00"
    )
    client, headers = authenticated(app)
    response = execute(
        client, headers, web_review_payload(case_id, finding_id), "beescan_review"
    )
    assert response.json()["ok"], response.text


def test_web_review_concurrent_decisions_are_immutable(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from beeagent_module.integrations.beescan.review import execute_web_review

    _, storage, app, case_id, finding_id = reviewed_dast_fixture(tmp_path, monkeypatch)
    service = app.state.beeagent_adapter.beescan
    barrier = threading.Barrier(2)

    def submit():
        barrier.wait(timeout=5)
        try:
            return execute_web_review(
                service,
                "beescan_review",
                web_review_payload(case_id, finding_id),
                {"user_id": "alice", "role": "operator"},
            )
        except OSError, ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: submit(), range(2)))
    assert sum(value is not None for value in results) == 1
    assert len(list(storage.glob("runs/wr-*/module-beescan/receipt.json"))) == 1


def test_report_interruption_preserves_published_revision(tmp_path, monkeypatch):
    from beeagent_module.integrations.beescan import review

    _, storage, app, case_id, finding_id = reviewed_dast_fixture(tmp_path, monkeypatch)
    client, headers = authenticated(app)
    reviewed = execute(
        client, headers, web_review_payload(case_id, finding_id), "beescan_review"
    )
    assert reviewed.json()["ok"]
    review_id = reviewed.json()["data"]["review_id"]
    initial = execute(
        client,
        headers,
        web_report_payload(case_id, finding_id, review_id),
        "beescan_report_prepare",
    )
    assert initial.json()["ok"]
    before = {p: p.read_bytes() for p in storage.rglob("*") if p.is_file()}
    original = review.os.replace

    def fail_after_rename(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("interrupted_after_publication")

    monkeypatch.setattr(review.os, "replace", fail_after_rename)
    incomplete = execute(
        client,
        headers,
        web_report_payload(case_id, finding_id, review_id, complete=True),
        "beescan_report_prepare",
    )
    assert not incomplete.json()["ok"]
    assert all(p.read_bytes() == raw for p, raw in before.items())
    assert len(list(storage.glob("runs/vr-*/module-beescan/receipt.json"))) == 1


@pytest.mark.parametrize(
    "excluded,target,address",
    [
        ("example.com", "https://EXAMPLE.com./", "93.184.216.34"),
        (".example.com", "https://child.example.com", "93.184.216.34"),
        ("*.example.com", "https://example.com", "93.184.216.34"),
        ("93.184.216.34", "https://public.test", "93.184.216.34"),
        ("93.184.216.0/24", "https://public.test", "93.184.216.34"),
        (
            "2606:4700:4700::1111",
            "https://[2606:4700:4700::1111]",
            "2606:4700:4700::1111",
        ),
        ("2606:4700::/32", "https://public.test", "2606:4700:4700::1111"),
    ],
)
def test_target_policy_exclusions_before_execution(
    monkeypatch, excluded, target, address
):
    from beeagent_module.integrations.beescan import http_runner
    from beeagent_module.integrations.beescan.policy import check_web_target

    settings = {"beescan": {"target_policy": {"excluded_targets": [excluded]}}}
    monkeypatch.setattr(http_runner, "resolve_addresses", lambda _: {address})
    with pytest.raises(PermissionError, match="target_excluded"):
        check_web_target(settings, target)


def test_dns_resolution_timeout_has_a_safe_specific_reason(monkeypatch):
    from beeagent_module.integrations.beescan import http_runner
    from beeagent_module.integrations.beescan.progress import failure_reason

    calls = []
    timings = []

    def timeout(argv, **kwargs):
        calls.append(kwargs["seconds"])
        raise TimeoutError("timeout")

    monkeypatch.setattr(http_runner, "bounded_process", timeout)
    with pytest.raises(TimeoutError, match="dns_resolution_timeout") as failure:
        http_runner.resolve_addresses(
            "https://example.test",
            on_resolution=lambda elapsed, outcome: timings.append((elapsed, outcome)),
        )

    assert calls == [5]
    assert len(timings) == 1 and timings[0][1] == "timeout"
    assert 0 <= timings[0][0] <= 5000
    assert failure_reason(failure.value) == "dns_resolution_timeout"


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "100.100.100.200",
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:8.8.8.8",
        "2002:0808:0808::1",
        "168.63.129.16",
        "192.0.2.1",
        "224.0.0.1",
        "0.0.0.0",
    ],
)
def test_target_policy_ssrf_and_rebinding(monkeypatch, address):
    from beeagent_module.integrations.beescan import http_runner
    from beeagent_module.integrations.beescan.policy import check_web_target

    settings = {"beescan": {"target_policy": {"excluded_targets": []}}}
    monkeypatch.setattr(
        http_runner, "resolve_addresses", lambda _: {"93.184.216.34", address}
    )
    with pytest.raises(PermissionError, match="internal_destination_denied"):
        check_web_target(settings, "https://public.test", connected_ip="93.184.216.34")


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        {"excluded_targets": None},
        {"excluded_targets": [1]},
        {"excluded_targets": ["https://example.com"]},
        {"excluded_targets": ["127.1"]},
        {"excluded_targets": ["10.1.2.3/8"]},
        {"excluded_targets": ["*"]},
        {"excluded_targets": [], "approved": True},
    ],
)
def test_target_policy_invalid_configuration(value):
    from beeagent_module.integrations.beescan.policy import target_exclusions

    with pytest.raises(RuntimeError, match="invalid_target_policy"):
        target_exclusions({"beescan": {"target_policy": value}})


def test_server_policy_successive_targets_without_static_approval(
    tmp_path, monkeypatch
):
    from beeagent_module.integrations.beescan import http_runner

    settings, storage, app = setup_app(tmp_path, monkeypatch)
    settings["beescan"]["target_policy"] = {
        "excluded_targets": ["hidden-denylist.test"]
    }
    settings["beescan"]["investigation"].update(
        approval=None, trusted_local_enabled=False
    )
    settings["beescan"]["dast"].update(enabled=True, approval=None)
    service = app.state.beeagent_adapter.beescan
    resolution_calls = []

    def resolve(target, *, on_resolution=None):
        resolution_calls.append(target)
        if on_resolution is not None:
            on_resolution(1, "ok")
        return {"93.184.216.34"}

    monkeypatch.setattr(http_runner, "resolve_addresses", resolve)
    seen = []

    def run(**kwargs):
        invocation = kwargs["web_invocation"]
        invocation.verify()
        invocation.effective_settings()
        invocation.verify(resolve=True)
        assert kwargs.get("local_operator") is None
        active = kwargs["settings"]["beescan"]["dast"]["approval"]
        assert active["profile"] == "traversal-nonrecursive-v1"
        assert active["transport"]["origin"] == invocation.task.target
        seen.append(invocation.task.target)
        return {}

    monkeypatch.setattr(web, "execute_investigation", run)
    client, headers = authenticated(app)
    baseline = deepcopy(settings)
    for target in ("https://FIRST.example/", "https://second.example"):
        data = {
            **payload(app),
            "target": target,
            "task": "Assess Path Traversal",
            "mode": "standard",
        }
        result = execute(client, headers, data)
        assert result.json()["ok"], result.text
        service.executor.submit(lambda: None).result(timeout=5)
    assert seen == ["https://first.example", "https://second.example"]
    assert resolution_calls == [
        "https://first.example",
        "https://first.example",
        "https://second.example",
        "https://second.example",
    ]
    assert settings == baseline
    from beeagent_module.integrations.beescan.dast import _current
    from beeagent_module.integrations.beescan.policy import check_web_target

    context = web._WebInvocation(
        service,
        {"user_id": "alice", "role": "operator"},
        web.validate_task(
            {"target": "https://second.example", "task": "Inspect"},
            settings["beescan"]["investigation"],
        ),
        "standard",
        "web-trust-test",
        "web-trust-test",
        web._SEAL,
    )
    effective = context.effective_settings()
    assert resolution_calls == [
        "https://first.example",
        "https://first.example",
        "https://second.example",
        "https://second.example",
        "https://second.example",
    ]
    with pytest.raises(PermissionError, match="active_dast_not_approved"):
        _current(effective)
    assert (
        _current(effective, web_invocation=context).profile
        == "traversal-nonrecursive-v1"
    )
    timings = []
    context.verify(resolve=True, on_resolution=lambda *item: timings.append(item))
    assert resolution_calls[-1] == "https://second.example"
    assert timings == [(1, "ok")]
    monkeypatch.setattr(http_runner, "resolve_addresses", lambda _: {"1.1.1.1"})
    with pytest.raises(PermissionError, match="dns_changed"):
        context.verify(resolve=True)
    monkeypatch.setattr(
        http_runner, "resolve_addresses", lambda _: {"93.184.216.34", "1.1.1.1"}
    )
    settings["beescan"]["target_policy"]["excluded_targets"].append("1.1.1.0/24")
    with pytest.raises(PermissionError, match="target_excluded"):
        check_web_target(
            settings, "https://second.example", connected_ip="93.184.216.34"
        )
    settings["beescan"]["target_policy"]["excluded_targets"].pop()
    monkeypatch.setattr(http_runner, "resolve_addresses", lambda _: {"93.184.216.34"})
    page = client.get("/beescan?tab=investigation&lang=en")
    assert page.status_code == 200
    submit = page.text.split('id="beescan-submit"', 1)[1].split(">", 1)[0]
    assert "disabled" not in submit
    assert "Current approval" not in page.text
    assert "hidden-denylist.test" not in page.text
    blocked = execute(
        client, headers, {**payload(app), "target": "https://hidden-denylist.test"}
    )
    assert blocked.json()["ok"] and blocked.json()["data"]["status"] == "REFUSED"
    assert "hidden-denylist.test" not in blocked.text
    refused_id = blocked.json()["data"]["run_id"]
    refusal = client.get("/api/beescan/status", params={"run_id": refused_id})
    assert refusal.json()["data"]["reason"] == "target_excluded"
    assert refusal.json()["data"]["request_count"] == 0
    unsupported = execute(
        client,
        headers,
        {
            **payload(app),
            "target": "http://public.example",
            "task": "Assess Path Traversal",
            "mode": "standard",
        },
    )
    assert (
        unsupported.json()["ok"] and unsupported.json()["data"]["status"] == "REFUSED"
    )
    unsupported_view = client.get(
        "/api/beescan/status", params={"run_id": unsupported.json()["data"]["run_id"]}
    )
    assert unsupported_view.json()["data"]["reason"] == "web_dast_profile_unsupported"
    assert seen == ["https://first.example", "https://second.example"]
    assert not execute(
        client,
        headers,
        {
            **payload(app),
            "target": "https://hidden-denylist.test",
            "nonce": data["nonce"],
        },
    ).json()["ok"]
    before = {p: p.read_bytes() for p in storage.rglob("*") if p.is_file()}
    viewer, viewer_headers = authenticated(app, "viewer")
    assert not execute(viewer, viewer_headers, payload(app)).json()["ok"]
    assert before == {p: p.read_bytes() for p in storage.rglob("*") if p.is_file()}


def test_target_policy_owner_file_protection(tmp_path):
    from beeagent_module.integrations.beescan.policy import validate_target_policy_file

    path = tmp_path / "settings.yml"
    path.write_text("beescan: {}")
    path.chmod(0o640)
    validate_target_policy_file(path)
    path.chmod(0o666)
    with pytest.raises(RuntimeError, match="insecure_target_policy_configuration"):
        validate_target_policy_file(path)
    path.chmod(0o640)
    link = tmp_path / "linked.yml"
    link.symlink_to(path)
    with pytest.raises(RuntimeError, match="insecure_target_policy_configuration"):
        validate_target_policy_file(link)


def test_target_policy_validation_does_not_require_domain_install(monkeypatch):
    import builtins

    from beeagent_module.integrations.beescan.policy import target_exclusions

    original = builtins.__import__

    def require_host_only(name, *args, **kwargs):
        if name.startswith("beescan"):
            pytest.fail("Bootstrap target policy requires uninstalled domain module")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", require_host_only)
    settings = {
        "beescan": {
            "target_policy": {
                "excluded_targets": ["EXAMPLE.com.", ".example.org", "10.0.0.0/8"]
            }
        }
    }
    assert len(target_exclusions(settings)) == 3


def test_administrative_review_source_identity_and_foreign_finding():
    from datetime import UTC, datetime, timedelta

    from beescan.domain.access_control import (
        AdministrativeEvidence,
        AdministrativeExecution,
        AdministrativeIntent,
        AdministrativeReviewInput,
        evaluate_administrative_access,
    )
    from beescan.domain.models import (
        EngagementScope,
        Mission,
        Project,
        Target,
        TargetKind,
    )

    from beeagent_module.integrations.beescan.review import _web_source_identity

    now = datetime.now(UTC)
    intent = AdministrativeIntent(
        "parent",
        Project("project", "Assessment"),
        EngagementScope(
            "scope",
            "project",
            ("target",),
            "authorization",
            valid_from=now - timedelta(minutes=1),
            expires_at=now + timedelta(minutes=5),
            approved_methods=("GET",),
            max_requests=3,
            max_seconds=60,
        ),
        Mission("mission", "project", "scope", ("web.access_control",)),
        Target("target", "project", TargetKind.URL, "https://example.test"),
        "request",
        "response",
        "source",
        "/restricted",
        "profile",
        "policy",
    )
    evidence = tuple(
        AdministrativeEvidence(
            intent.identity,
            slot,
            "request-" + slot,
            "response-" + slot,
            "evidence-" + slot,
            "a" * 64,
            "b" * 64,
            now + timedelta(seconds=index),
            True,
            slot == "negative",
            slot != "negative",
        )
        for index, slot in enumerate(("source", "anonymous", "negative"))
    )
    execution = AdministrativeExecution(
        evidence, now + timedelta(seconds=4), 3, True, True
    )
    finding_id = (
        evaluate_administrative_access(intent, execution).findings[0].finding_id
    )
    assert _web_source_identity(
        AdministrativeReviewInput(intent, execution, finding_id)
    ) == ("parent", "mission", "target")
    assert _web_source_identity(
        AdministrativeReviewInput(intent, execution, finding_id, "case")
    ) == ("case", "mission", "target")
    with pytest.raises(ValueError, match="Original administrative candidate required"):
        AdministrativeReviewInput(intent, execution, "foreign")


def test_terminal_ls_after_login_refusal_uses_current_case_revision(
    tmp_path, monkeypatch
):
    settings, _, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = host.conversations.create(
        {"nonce": host.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]
    approval = settings["beescan"]["investigation"]["approval"]["transport"]

    def args():
        state = host.conversations.read(case_id, actor)
        return {
            "case_id": case_id,
            "revision": str(state["revision"]),
            "nonce": host.conversations.nonce(actor, case_id, state["revision"]),
        }

    for key, value in (
        ("target", approval["origin"]),
        ("scope", approval["scope_id"]),
        ("authority", approval["mission_id"]),
    ):
        host.conversations.execute(
            "beescan_context", {**args(), "key": key, "value": value}, actor
        )
    state = host.conversations.read(case_id, actor)
    host.conversations.append(
        state,
        "message",
        {
            "id": "login-refused",
            "sender": "host",
            "text": "Login diagnostic refused.",
            "timestamp": "2026-01-01T00:00:00+00:00",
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
        host.conversations.nonce(actor, case_id, state["revision"]),
        actor,
    )
    client, headers = authenticated(app)
    session = execute(client, headers, args(), "beescan_terminal_create").json()
    assert session["ok"], session
    execution = execute(
        client,
        headers,
        {
            **args(),
            "tab_id": session["data"]["tab_id"],
            "command": "ls",
        },
        "beescan_terminal_execute",
    ).json()
    assert execution["ok"], execution
    recorded = host.conversations.read(case_id, actor)["terminal_sessions"][
        session["data"]["tab_id"]
    ]["executions"]
    assert recorded[0]["command"] == "ls"
    assert recorded[0]["status"] == "completed"
    assert recorded[0]["exit_code"] == 0


def test_stale_terminal_post_returns_actionable_refusal_without_execution(
    tmp_path, monkeypatch
):
    settings, _, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = host.conversations.create(
        {"nonce": host.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]
    client, headers = authenticated(app)

    def args():
        state = host.conversations.read(case_id, actor)
        return {
            "case_id": case_id,
            "revision": str(state["revision"]),
            "nonce": host.conversations.nonce(actor, case_id, state["revision"]),
        }

    session = execute(client, headers, args(), "beescan_terminal_create").json()
    assert session["ok"]
    stale = args()
    state = host.conversations.read(case_id, actor)
    host.conversations.append(
        state,
        "message",
        {
            "id": "synthetic-login-refusal",
            "sender": "host",
            "text": "Login diagnostic refused.",
            "timestamp": "2026-12-08T00:00:00+00:00",
            "type": "login_outcome",
            "source": "synthetic-login-run",
        },
        host.conversations.nonce(actor, case_id, state["revision"]),
        actor,
    )

    refusal = execute(
        client,
        headers,
        stale | {"tab_id": session["data"]["tab_id"], "command": "ls"},
        "beescan_terminal_execute",
    )
    assert refusal.status_code == 409
    assert refusal.json()["error"]["code"] == "case_conflict"
    assert "Case changed" in refusal.json()["error"]["message"]
    assert "command did not run" in refusal.json()["error"]["message"]
    assert not host.conversations.read(case_id, actor)["terminal_sessions"][
        session["data"]["tab_id"]
    ]["executions"]


def test_managed_terminal_actions_graph_and_inspector(tmp_path, monkeypatch):
    from beeagent_module.integrations.beescan.terminal_workspace import case_workspace

    settings, storage, app = setup_app(tmp_path, monkeypatch)
    host = app.state.beeagent_adapter.beescan
    actor = {"user_id": "alice", "role": "operator"}
    case_id = host.conversations.create(
        {"nonce": host.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]
    approval = settings["beescan"]["investigation"]["approval"]["transport"]

    def args():
        state = host.conversations.read(case_id, actor)
        return {
            "case_id": case_id,
            "revision": str(state["revision"]),
            "nonce": host.conversations.nonce(actor, case_id, state["revision"]),
        }

    for key, value in (
        ("target", approval["origin"]),
        ("scope", approval["scope_id"]),
        ("authority", approval["mission_id"]),
    ):
        host.conversations.execute(
            "beescan_context", {**args(), "key": key, "value": value}, actor
        )
    alice, headers = authenticated(app)
    page = alice.get(
        "/beescan", params={"tab": "terminal", "run_id": case_id, "lang": "en"}
    )
    assert page.status_code == 200 and "data-managed-terminal" in page.text
    first = execute(alice, headers, args(), "beescan_terminal_create").json()
    assert first["ok"], first
    second = execute(alice, headers, args(), "beescan_terminal_create").json()
    assert second["ok"], second
    session_a = first["data"]["tab_id"]
    session_b = second["data"]["tab_id"]
    assert session_a != session_b
    response = execute(
        alice,
        headers,
        {**args(), "tab_id": session_a, "command": "pwd"},
        "beescan_terminal_execute",
    ).json()
    assert response["ok"], response
    execution_a = response["data"]["execution_id"]
    terminal_output = host.conversations.read(case_id, actor)["terminal_sessions"][
        session_a
    ]["executions"][0]["stdout"]
    assert terminal_output
    with case_workspace(host, case_id, actor) as fd:
        item = os.open(
            "fixture.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd
        )
        try:
            os.write(item, b"fixture\n")
        finally:
            os.close(item)
    response = execute(
        alice,
        headers,
        {**args(), "tab_id": session_b, "command": "sha256sum fixture.txt"},
        "beescan_terminal_execute",
    ).json()
    assert response["ok"], response
    execution_b = response["data"]["execution_id"]
    page = alice.get(
        "/beescan",
        params={"tab": "terminal", "run_id": case_id, "terminal_session": session_a},
    )
    assert page.status_code == 200 and "/case" in page.text and "pwd" in page.text
    canvas_terminal = alice.get(
        "/beescan",
        params={
            "panel": "terminal",
            "run_id": case_id,
            "terminal_session": session_a,
            "lang": "ru",
        },
    )
    assert canvas_terminal.status_code == 200
    assert 'data-workspace-panel="terminal"' in canvas_terminal.text
    assert f'data-terminal-selected="{session_a}"' in canvas_terminal.text
    assert f"terminal_session={session_a}" in canvas_terminal.text
    assert terminal_output in canvas_terminal.text
    graph_page = alice.get("/beescan", params={"tab": "nodes", "run_id": case_id})
    assert graph_page.status_code == 200
    assert execution_a not in graph_page.text and execution_b not in graph_page.text
    assert 'data-graph-node="' not in graph_page.text
    graph = alice.get(
        "/api/beescan/status", params={"run_id": case_id, "canvas": "graph"}
    )
    assert graph.status_code == 200 and graph.json()["read_only"] is True
    projected = graph.json()["data"]["presentation"]["canvas_graph"]
    assert projected["nodes"] == []
    assert projected["edges"] == []
    inspector = alice.get(
        "/api/beescan/execution",
        params={
            "case_id": case_id,
            "run_id": case_id,
            "execution_id": "execution-" + execution_a,
            "lang": "en",
        },
    )
    assert inspector.status_code == 200, inspector.text
    assert inspector.json()["data"]["id"] == "execution-" + execution_a
    bob, _ = authenticated(app, "bob")
    assert (
        bob.get(
            "/api/beescan/execution",
            params={
                "case_id": case_id,
                "run_id": case_id,
                "execution_id": "execution-" + execution_a,
            },
        ).status_code
        == 403
    )
    state = host.conversations.read(case_id, actor)
    artifact = state["terminal_sessions"][session_a]["executions"][0]["artifact_ref"]
    assert (storage / "runs" / case_id / "module-beescan" / artifact).is_file()
    assert "Terminal output" not in graph_page.text
    restarted = build_beeui_app(
        settings, logging.getLogger("terminal-restart"), storage
    )
    restarted.state.beeagent_adapter.beescan.reload_settings = lambda: deepcopy(
        settings
    )
    restarted_client, _ = authenticated(restarted)
    restarted_graph = restarted_client.get(
        "/beescan", params={"tab": "nodes", "run_id": case_id}
    )
    assert restarted_graph.status_code == 200
    assert (
        execution_a not in restarted_graph.text
        and execution_b not in restarted_graph.text
    )
    page_b = alice.get(
        "/beescan",
        params={"tab": "terminal", "run_id": case_id, "terminal_session": session_b},
    )
    assert "sha256sum fixture.txt" in page_b.text
    for command in ("cat ../outside", "pwd; id", "cat $(id)"):
        refused = execute(
            alice,
            headers,
            {**args(), "tab_id": session_a, "command": command},
            "beescan_terminal_execute",
        ).json()
        assert not refused["ok"]
    refused = execute(
        alice,
        headers,
        {**args(), "tab_id": "terminal-" + "f" * 32, "command": "pwd"},
        "beescan_terminal_execute",
    ).json()
    assert not refused["ok"]
    with case_workspace(host, case_id, actor) as fd:
        item = os.open(
            "markup.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd
        )
        try:
            os.write(item, b"<svg onload=alert(1)>\n")
        finally:
            os.close(item)
    rendered = execute(
        alice,
        headers,
        {**args(), "tab_id": session_a, "command": "cat markup.txt"},
        "beescan_terminal_execute",
    ).json()
    assert rendered["ok"]
    page = alice.get(
        "/beescan",
        params={"tab": "terminal", "run_id": case_id, "terminal_session": session_a},
    )
    assert "&lt;svg onload=alert(1)&gt;" in page.text
    assert "<svg onload=alert(1)>" not in page.text
    case_b = host.conversations.create(
        {"nonce": host.nonce(actor)}, actor, initial_action="beescan_attach"
    )["case_id"]

    def args_b():
        state_b = host.conversations.read(case_b, actor)
        return {
            "case_id": case_b,
            "revision": str(state_b["revision"]),
            "nonce": host.conversations.nonce(actor, case_b, state_b["revision"]),
        }

    for key, value in (
        ("target", approval["origin"]),
        ("scope", approval["scope_id"]),
        ("authority", approval["mission_id"]),
    ):
        host.conversations.execute(
            "beescan_context", {**args_b(), "key": key, "value": value}, actor
        )
    assert (
        alice.get(
            "/beescan",
            params={
                "panel": "terminal",
                "run_id": case_b,
                "terminal_session": session_a,
                "lang": "ru",
            },
        ).status_code
        == 403
    )
    forged = execute(
        alice,
        headers,
        {**args_b(), "tab_id": session_a, "command": "pwd"},
        "beescan_terminal_execute",
    ).json()
    assert not forged["ok"]
    b = execute(alice, headers, args_b(), "beescan_terminal_create").json()
    assert b["ok"]
    read = execute(
        alice,
        headers,
        {**args_b(), "tab_id": b["data"]["tab_id"], "command": "cat fixture.txt"},
        "beescan_terminal_execute",
    ).json()
    assert read["ok"]
    result = host.conversations.read(case_b, actor)["terminal_sessions"][
        b["data"]["tab_id"]
    ]["executions"][0]
    assert result["status"] == "failed" and result["exit_code"] != 0
    assert "fixture" not in result["stdout"]
    reopened_a = alice.get(
        "/beescan",
        params={
            "panel": "terminal",
            "run_id": case_id,
            "terminal_session": session_a,
            "lang": "en",
        },
    )
    assert reopened_a.status_code == 200
    assert f'data-terminal-selected="{session_a}"' in reopened_a.text
    assert terminal_output in reopened_a.text
    revision = host.conversations.read(case_id, actor)["revision"]

    def refuse_execution(*args, **kwargs):
        pytest.fail("Reading a workspace must not execute a terminal command")

    monkeypatch.setattr(
        "beeagent_module.integrations.beescan.terminal_sandbox.run_isolated_readonly",
        refuse_execution,
    )
    for tab in ("terminal", "nodes", "network"):
        assert (
            alice.get("/beescan", params={"tab": tab, "run_id": case_id}).status_code
            == 200
        )
    assert host.conversations.read(case_id, actor)["revision"] == revision
