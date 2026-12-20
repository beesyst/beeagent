import json
from types import SimpleNamespace

import pytest


def _graph(monkeypatch, runs, records_by_run=None):
    from beeagent_module.integrations.beescan import executions
    from beeagent_module.interfaces.ui import beescan_detail

    case_id = "web-chat-graph-identity-fixture"
    run_ids = tuple(runs)
    actor = {"user_id": "operator", "role": "operator"}
    view = {
        "case_id": case_id,
        "revision": len(run_ids),
        "conversation": True,
        "summary": {"findings_complete": True},
    }
    state = {
        "revision": len(run_ids),
        "runs": [{"run_id": run_id} for run_id in run_ids],
    }

    def inspect(run_id, *_args, **_kwargs):
        evidence_refs = {
            ref
            for case_data in runs.values()
            for entry in case_data.get("entries", [])
            for ref in entry["surface"]["evidence_refs"]
        }
        return {
            "case_id": case_id,
            "run_id": run_id,
            "evidence_authenticated": True,
            "findings": [],
            "evidence_refs": sorted(evidence_refs) or ["source-evidence"],
        }

    def load_case(_storage, run_id):
        return runs[run_id], None

    monkeypatch.setattr(beescan_detail, "load_case", load_case)
    monkeypatch.setattr(
        executions,
        "records_for_run",
        lambda _host, _case_id, run, _actor: (records_by_run or {}).get(
            run["run_id"],
            [{"run_id": "execution", "kind": "discovery", "status": "COMPLETED"}],
        ),
    )
    host = SimpleNamespace(
        conversations=SimpleNamespace(read=lambda *_args: state),
        inspect=inspect,
        storage="unused",
    )
    return beescan_detail._graph(host, view, actor, "en", [])[0]


def _case(entries):
    return {"schema_version": 2, "origin": "https://example.test", "entries": entries}


def _entry(path, response_id, surface_refs, resources=()):
    return {
        "surface": {
            "relative_url": path,
            "response_id": response_id,
            "evidence_refs": list(surface_refs),
            "resources": list(resources),
        }
    }


def _resource(url, relation, response_id, evidence_refs):
    return {
        "relative_url": url,
        "relation": relation,
        "source_response_id": response_id,
        "evidence_refs": list(evidence_refs),
    }


def test_graph_separates_query_instances_and_keeps_edge_provenance(monkeypatch):
    first_run = "web-graph-run-first"
    second_run = "web-graph-run-second"
    third_run = "web-graph-run-third"
    post_one = "11111111-1111-4111-8111-111111111111"
    post_two = "22222222-2222-4222-8222-222222222222"
    user_one = "33333333-3333-4333-8333-333333333333"
    user_two = "44444444-4444-4444-8444-444444444444"
    first = _case(
        [
            _entry(
                f"/post?postId={post_one}",
                "response-post-one",
                [
                    "evidence-post-one",
                    "evidence-author-one",
                    "evidence-identity-one",
                    "evidence-identity-two",
                ],
                [
                    _resource(
                        f"/blogs?userId={user_one}",
                        "author",
                        "response-post-one",
                        ["evidence-author-one"],
                    ),
                    _resource(
                        f"/blogs?userId={user_one}",
                        "identity",
                        "response-post-one",
                        ["evidence-identity-one"],
                    ),
                    _resource(
                        f"/blogs?userId={user_two}",
                        "identity",
                        "response-post-one",
                        ["evidence-identity-two"],
                    ),
                ],
            ),
            _entry(
                "/assets/site.css",
                "response-static",
                ["evidence-static"],
            ),
            _entry(
                f"/account/{user_one}",
                "response-account-guid",
                ["evidence-account-guid"],
            ),
        ]
    )
    second = _case(
        [
            _entry(
                f"/post?postId={post_one}",
                "response-post-repeat",
                ["evidence-post-repeat", "evidence-author-repeat"],
                [
                    _resource(
                        f"/blogs?userId={user_one}",
                        "author",
                        "response-post-repeat",
                        ["evidence-author-repeat"],
                    )
                ],
            )
        ]
    )
    third = _case(
        [
            _entry(
                f"/post?postId={post_two}",
                "response-post-two",
                ["evidence-post-two"],
            )
        ]
    )

    graph = _graph(
        monkeypatch,
        {first_run: first, second_run: second, third_run: third},
    )

    resources = [
        node for node in graph["nodes"] if node.get("entity_type") == "resource"
    ]
    blog_nodes = [node for node in resources if node["label"].startswith("/blogs")]
    post_nodes = [node for node in resources if node["label"].startswith("/post")]
    assert len(blog_nodes) == 2
    assert len(post_nodes) == 2
    assert len({node["id"] for node in blog_nodes}) == 2
    assert len({node["id"] for node in post_nodes}) == 2
    assert any(node["label"] == "/account/{id}" for node in resources)
    assert {node["resource_state"] for node in post_nodes} == {"HTTP-observed"}
    assert {node["resource_state"] for node in blog_nodes} == {"discovered-only"}
    assert len({node["presentation_group_key"] for node in blog_nodes}) == 1
    assert all(node["presentation_group_label"] == "/blogs" for node in blog_nodes)

    author_edges = [edge for edge in graph["edges"] if edge["label"] == "Author"]
    identity_edges = [edge for edge in graph["edges"] if edge["label"] == "Identity"]
    assert len(author_edges) == 1
    assert len(identity_edges) == 2
    repeated = next(edge for edge in author_edges if len(edge["evidence_refs"]) == 2)
    assert repeated["evidence_count"] == 2
    assert set(repeated["evidence_refs"]) == {
        "evidence-author-one",
        "evidence-author-repeat",
    }
    assert graph["counts"]["static_resource_count"] == 1
    assert graph["state"] == "incomplete"
    from beeui_module.pages.research import normalize_research_section

    normalized = normalize_research_section(graph)
    assert normalized["state"] == "incomplete"
    assert normalized.get("diagnostic_code") is None
    serialized = json.dumps(graph)
    for private_value in (post_one, post_two, user_one, user_two):
        assert private_value not in serialized


@pytest.mark.parametrize(
    "resource_refs",
    [[], ["evidence-from-another-response"]],
)
def test_graph_rejects_unproven_resource_edges(monkeypatch, resource_refs):
    run_id = "web-graph-run-mismatch"
    case_data = _case(
        [
            _entry(
                "/post?postId=55555555-5555-4555-8555-555555555555",
                "response-post",
                ["evidence-post"],
                [
                    _resource(
                        "/blogs?userId=66666666-6666-4666-8666-666666666666",
                        "author",
                        "response-post",
                        resource_refs,
                    )
                ],
            )
        ]
    )

    graph = _graph(monkeypatch, {run_id: case_data})

    assert not any(edge["label"] == "Author" for edge in graph["edges"])
    assert not any(
        node.get("label", "").startswith("/blogs") for node in graph["nodes"]
    )
    assert graph["state"] == "incomplete"
    from beeui_module.pages.research import normalize_research_section

    assert normalize_research_section(graph)["state"] == "incomplete"
    assert "66666666-6666-4666-8666-666666666666" not in json.dumps(graph)


def test_graph_preserves_prior_http_nodes_and_shows_signed_error_status(monkeypatch):
    prior_run = "web-graph-run-confirmed"
    error_run = "web-graph-run-error"
    failed_record = {
        "id": "execution-" + error_run,
        "run_id": error_run,
        "kind": "discovery",
        "status": "ERROR",
        "event_status": "ERROR",
        "observed_at": "2026-12-19T08:00:00+00:00",
        "reason": "execution_incomplete",
    }
    runs = {
        prior_run: _case(
            [_entry("/my-account", "response-account", ["evidence-account"])]
        ),
        error_run: _case([]),
    }

    graph = _graph(
        monkeypatch,
        runs,
        {error_run: [failed_record]},
    )

    assert any(node.get("label") == "/my-account" for node in graph["nodes"])
    status = next(node for node in graph["nodes"] if node["kind"] == "execution")
    assert status["label"] == "Run failed · ERROR"
    assert status["status"] == "error"
    assert status["inspector_id"] == "execution-" + error_run
