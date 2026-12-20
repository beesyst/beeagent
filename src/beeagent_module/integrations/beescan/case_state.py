import hashlib
import json
import math
import os
import re
from dataclasses import asdict
from ipaddress import ip_address

from beeagent_module.integrations.beescan.detection import _persist
from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot


def digest(data):
    return hashlib.sha256(
        json.dumps(
            data, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode()
    ).hexdigest()


def save_case(artifacts, state):
    envelope = json.loads(json.dumps({"state": state, "sha256": digest(state)}))
    path = _persist(artifacts, "case.pending.json", envelope)
    destination = artifacts.artifact_dir() / "case.json"
    os.replace(path, destination)
    descriptor = os.open(artifacts.artifact_dir(), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    stored = artifacts.read_json("case.json")
    if stored != envelope:
        raise OSError("case_readback_failed")
    return stored


def load_case(storage_dir, case_id):
    try:
        return _load_case(storage_dir, case_id)
    except KeyError, TypeError, AttributeError, OverflowError, RecursionError:
        raise ValueError("invalid_case_checkpoint") from None


def _general_action_resource(action_id, surfaces, historical_surfaces):
    from beescan.domain.general_investigation import Resource

    for surface in surfaces:
        for resource in surface.resources:
            if resource.action_id == action_id:
                return resource
    for surface in historical_surfaces:
        for raw_resource in surface.get("resources", []):
            resource = Resource(
                **{
                    **raw_resource,
                    "evidence_refs": tuple(raw_resource["evidence_refs"]),
                }
            )
            if resource.action_id == action_id:
                return resource
    return None


def _load_case(storage_dir, case_id):
    from beescan.capabilities.http_probe import HostProvenance
    from beescan.domain.investigation_case import (
        FAMILIES,
        ActionOutcome,
        CaseDecision,
        DecisionKind,
    )
    from beescan.domain.locators import canonical_locator
    from beescan.domain.models import (
        TargetKind,
        validate_identifier,
        validate_references,
    )
    from beescan.domain.web_investigation import (
        InvestigationStatus,
        WebRequestIntent,
        WebResponseFacts,
    )

    validate_identifier(case_id)
    snapshot = AssessmentSnapshot(storage_dir)
    envelope = snapshot.json(case_id, "case.json")
    if (
        set(envelope) != {"state", "sha256"}
        or type(envelope["state"]) is not dict
        or envelope["sha256"] != digest(envelope["state"])
    ):
        raise ValueError("invalid_case_checkpoint")
    state = envelope["state"]
    if type(state.get("schema_version")) is int and state["schema_version"] == 7:
        from beeagent_module.integrations.beescan.discovery_dast import (
            load_multifamily_case,
        )

        return load_multifamily_case(state, snapshot, case_id)
    if type(state.get("schema_version")) is int and state["schema_version"] == 8:
        from beeagent_module.integrations.beescan.access_control import (
            load_administrative_case,
        )

        return load_administrative_case(state, snapshot, case_id)
    if type(state.get("schema_version")) is int and state["schema_version"] in {9, 10}:
        from beeagent_module.integrations.beescan.access_control import (
            load_single_session_case,
        )

        return load_single_session_case(state, snapshot, case_id)
    if type(state.get("schema_version")) is int and state["schema_version"] == 6:
        from beeagent_module.integrations.beescan.access_discovery import (
            load_discovery_case,
        )

        return load_discovery_case(state, snapshot, case_id)
    if type(state.get("schema_version")) is int and state["schema_version"] == 5:
        from beeagent_module.integrations.beescan.access_control import load_access_case

        return load_access_case(state, snapshot, case_id)
    if type(state.get("schema_version")) is int and state["schema_version"] == 4:
        from beeagent_module.integrations.beescan.discovery_dast import (
            load_integrated_case,
        )

        return load_integrated_case(state, snapshot, case_id)
    if type(state.get("schema_version")) is int and state["schema_version"] == 3:
        from beeagent_module.integrations.beescan.dast import load_dast_case

        return load_dast_case(state, snapshot, case_id)
    if type(state.get("schema_version")) is int and state["schema_version"] == 2:
        return _load_general_case(state, snapshot, case_id)
    if (
        set(state)
        != {
            "schema_version",
            "case_id",
            "identity",
            "origin",
            "connected_ip",
            "project_id",
            "scope_id",
            "mission_id",
            "target_id",
            "requested_field",
            "dependency_revision",
            "segments",
            "outcomes",
            "decisions",
            "status",
            "reason",
            "terminal",
            "pending",
            "metrics",
            "evidence_refs",
        }
        or type(state["schema_version"]) is not int
        or state["schema_version"] != 1
        or state["case_id"] != case_id
        or type(state["segments"]) is not list
        or not 1 <= len(state["segments"]) <= 8
        or type(state["outcomes"]) is not list
        or len(state["outcomes"]) > 2
        or type(state["decisions"]) is not list
        or len(state["decisions"]) > 24
        or type(state["evidence_refs"]) is not list
        or type(state["terminal"]) is not bool
        or type(state["pending"]) is not bool
        or state["status"]
        not in {"MATCH", "NO_MATCH", "INCONCLUSIVE", "REFUSED", "TIMEOUT", "ERROR"}
    ):
        raise ValueError("invalid_case_checkpoint")
    validate_references(tuple(state["segments"]))
    validate_references(tuple(state["evidence_refs"]), required=False)
    if canonical_locator(TargetKind.URL, state["origin"]) != state["origin"]:
        raise ValueError("invalid_case_origin")
    if (
        type(state["connected_ip"]) is not str
        or str(ip_address(state["connected_ip"])) != state["connected_ip"]
    ):
        raise ValueError("invalid_case_destination")
    validate_identifier(state["reason"])
    if (
        type(state["requested_field"]) not in {str, type(None)}
        or state["requested_field"] is not None
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", state["requested_field"])
        is None
        or type(state["dependency_revision"]) is not str
        or not (
            re.fullmatch(r"[0-9a-f]{40}", state["dependency_revision"])
            or state["dependency_revision"] == "editable:/home/bee/Pro/beescan"
        )
    ):
        raise ValueError("invalid_case_context")
    for raw in state["decisions"]:
        if type(raw) is not dict or set(raw) != {
            "kind",
            "reason",
            "evidence_refs",
            "task_family",
            "capability_id",
            "run_id",
            "explanation",
        }:
            raise ValueError("invalid_case_decision")
        decision = CaseDecision(
            DecisionKind(raw["kind"]),
            raw["reason"],
            tuple(raw["evidence_refs"]),
            raw["task_family"],
            raw["capability_id"],
        )
        if (
            type(raw["evidence_refs"]) is not list
            or raw["run_id"] not in state["segments"]
            or raw["explanation"] != decision.explanation
        ):
            raise ValueError("invalid_case_decision")
    for key in ("identity", "project_id", "scope_id", "mission_id", "target_id"):
        validate_identifier(state[key])
    metrics = state["metrics"]
    if (
        type(metrics) is not dict
        or set(metrics)
        != {
            "request_count",
            "request_count_exact",
            "capture_launch_count",
            "elapsed_seconds",
            "ai_calls",
            "tokens",
            "cost",
            "usage_status",
        }
        or any(
            type(metrics[key]) is not int or not 0 <= metrics[key] <= 48
            for key in ("request_count", "capture_launch_count", "ai_calls")
        )
        or type(metrics["request_count_exact"]) is not bool
        or type(metrics["elapsed_seconds"]) not in {float, int}
        or not math.isfinite(metrics["elapsed_seconds"])
        or metrics["elapsed_seconds"] < 0
        or metrics["tokens"] is not None
        or metrics["cost"] is not None
        or metrics["usage_status"] != "unavailable"
        or metrics["request_count"] > metrics["capture_launch_count"]
    ):
        raise ValueError("invalid_case_metrics")
    families = set()
    for entry in state["outcomes"]:
        if type(entry) is not dict or set(entry) != {
            "outcome",
            "sources",
            "segment_run_id",
            "sha256",
        }:
            raise ValueError("invalid_case_action")
        payload = {key: entry[key] for key in ("outcome", "sources", "segment_run_id")}
        if (
            digest(payload) != entry["sha256"]
            or entry["segment_run_id"] not in state["segments"]
        ):
            raise ValueError("invalid_case_action")
        raw = dict(entry["outcome"])
        raw["status"] = InvestigationStatus(raw["status"])
        raw["evidence_refs"] = tuple(raw["evidence_refs"])
        outcome = ActionOutcome(**raw)
        if (
            outcome.case_id != case_id
            or outcome.identity != state["identity"]
            or outcome.task_family in families
            or (outcome.task_family, outcome.capability_id) not in FAMILIES
        ):
            raise ValueError("inconsistent_case_action")
        families.add(outcome.task_family)
        stored = snapshot.json(
            entry["segment_run_id"], "case_action_" + outcome.task_family + ".json"
        )
        if stored != payload:
            raise ValueError("case_action_changed")
        if type(entry["sources"]) is not list or not 1 <= len(entry["sources"]) <= 3:
            raise ValueError("missing_case_evidence")
        refs = []
        for source in entry["sources"]:
            if (
                type(source) is not dict
                or set(source)
                != {
                    "run_id",
                    "request_id",
                    "response_id",
                    "evidence_refs",
                    "artifact",
                    "source_sha256",
                    "marker_sha256",
                }
                or source["artifact"] != "source.json"
            ):
                raise ValueError("invalid_case_source")
            record = snapshot.json(source["run_id"], "source.json")
            marker = snapshot.json(source["run_id"], "capture_status.json")
            if set(record) != {
                "schema_version",
                "parent_run_id",
                "integration_status",
                "dependency_revision",
                "run_id",
                "request_id",
                "response_id",
                "facts",
                "projection",
                "source_authentication",
            }:
                raise ValueError("invalid_case_source")
            facts = record["facts"]
            request = facts["request"]
            typed_request = WebRequestIntent(**request)
            typed_facts = dict(facts)
            typed_facts.update(
                request=typed_request,
                provenance=HostProvenance(**facts["provenance"]),
                evidence_refs=tuple(facts["evidence_refs"]),
                links=tuple(facts["links"]),
                failure=InvestigationStatus(facts["failure"])
                if facts["failure"]
                else None,
            )
            WebResponseFacts(**typed_facts)
            if (
                digest(record) != source["source_sha256"]
                or digest(marker) != source["marker_sha256"]
                or record["projection"] != "adaptive-redacted-v1"
                or record["parent_run_id"] != entry["segment_run_id"]
                or record["run_id"] != source["run_id"]
                or record["request_id"] != source["request_id"]
                or record["response_id"] != source["response_id"]
                or re.fullmatch(r"[0-9a-f]{64}", record["source_authentication"])
                is None
                or record["dependency_revision"] != state["dependency_revision"]
                or marker["parent_run_id"] != entry["segment_run_id"]
                or marker["complete"] is not True
                or type(marker["request_count"]) is not int
                or marker["request_count"] != 1
                or marker["run_id"] != source["run_id"]
                or request["run_id"] != outcome.run_id
                or request["origin"] != state["origin"]
                or request["mission_id"] != state["mission_id"]
                or request["target_id"] != state["target_id"]
                or facts["provenance"]["run_id"] != source["run_id"]
                or facts["evidence_refs"] != source["evidence_refs"]
                or facts["response_id"] != source["response_id"]
                or typed_request.child_run_id != source["run_id"]
                or typed_request.request_id != source["request_id"]
                or marker["request_id"] != source["request_id"]
                or marker["response_id"] != source["response_id"]
                or marker["evidence_refs"] != source["evidence_refs"]
                or facts["complete"] is not True
            ):
                raise ValueError("inconsistent_case_evidence")
            if facts["excerpt"] or facts["links"] or "capture" in record:
                raise ValueError("unsafe_case_evidence")
            refs.extend(facts["evidence_refs"])
        if outcome.sufficient and sorted(refs) != sorted(outcome.evidence_refs):
            raise ValueError("insufficient_case_evidence")
        lifecycle = snapshot.json(entry["segment_run_id"], "egress_lifecycle.json")
        if (
            lifecycle.get("cleanup_verified") is not True
            or lifecycle.get("enforcement_verified") is not True
            or lifecycle.get("assessment_run_id") != entry["segment_run_id"]
            or lifecycle.get("state") != "closed"
        ):
            raise ValueError("case_cleanup_unverified")
    snapshot.verify()
    if state["status"] == "MATCH" and not any(
        entry["outcome"]["status"] == "match" and entry["outcome"]["sufficient"]
        for entry in state["outcomes"]
    ):
        raise ValueError("incomplete_case_match")
    if (
        sorted(
            {
                ref
                for entry in state["outcomes"]
                for ref in entry["outcome"]["evidence_refs"]
            }
        )
        != state["evidence_refs"]
    ):
        raise ValueError("inconsistent_case_references")
    return state, snapshot


def restored_outcomes(state):
    from beescan.domain.investigation_case import ActionOutcome
    from beescan.domain.web_investigation import InvestigationStatus

    result = []
    for entry in state["outcomes"]:
        raw = dict(entry["outcome"])
        raw["status"] = InvestigationStatus(raw["status"])
        raw["evidence_refs"] = tuple(raw["evidence_refs"])
        if not raw["sufficient"] or raw.get("action_id") is None:
            raise ValueError("case_evidence_insufficient")
        result.append(ActionOutcome(**raw))
    return tuple(result)


def action_record(outcome, sources, segment_run_id):
    payload = json.loads(
        json.dumps(
            {
                "outcome": asdict(outcome),
                "sources": sources,
                "segment_run_id": segment_run_id,
            }
        )
    )
    return payload, {**payload, "sha256": digest(payload)}


def _load_general_case(state, snapshot, case_id):
    from beescan.capabilities.http_probe import HostProvenance
    from beescan.domain.general_investigation import Resource, Surface
    from beescan.domain.locators import canonical_locator
    from beescan.domain.models import TargetKind, validate_identifier
    from beescan.domain.web_investigation import (
        WebRequestIntent,
        WebResponseFacts,
        _relative,
    )

    if (
        set(state) - {"selection_history"}
        not in {
            frozenset(
                {
                    "schema_version",
                    "case_id",
                    "origin",
                    "connected_ip",
                    "dependency_revision",
                    "objective_id",
                    "requested_field",
                    "segments",
                    "outcomes",
                    "entries",
                    "decisions",
                    "status",
                    "reason",
                    "pending",
                    "terminal",
                    "metrics",
                }
            ),
            frozenset(
                {
                    "schema_version",
                    "case_id",
                    "origin",
                    "connected_ip",
                    "dependency_revision",
                    "objective_id",
                    "requested_field",
                    "segments",
                    "outcomes",
                    "entries",
                    "decisions",
                    "status",
                    "reason",
                    "pending",
                    "terminal",
                    "metrics",
                    "skipped_resources",
                }
            ),
            frozenset(
                {
                    "schema_version",
                    "case_id",
                    "origin",
                    "connected_ip",
                    "dependency_revision",
                    "objective_id",
                    "requested_field",
                    "segments",
                    "outcomes",
                    "entries",
                    "decisions",
                    "status",
                    "reason",
                    "pending",
                    "terminal",
                    "metrics",
                    "skipped_resources",
                    "redirect_resources",
                }
            ),
        }
        or state["case_id"] != case_id
        or canonical_locator(TargetKind.URL, state["origin"]) != state["origin"]
        or str(ip_address(state["connected_ip"])) != state["connected_ip"]
        or type(state["segments"]) is not list
        or not 1 <= len(state["segments"]) <= 8
        or type(state["entries"]) is not list
        or len(state["entries"]) > 32
        or "selection_history" in state
        and type(state["selection_history"]) is not list
        or len(state.get("selection_history", [])) > 32
        or state["outcomes"] != []
        or type(state["pending"]) is not bool
        or type(state["terminal"]) is not bool
        or state["status"]
        not in {"MATCH", "INCONCLUSIVE", "REFUSED", "TIMEOUT", "ERROR"}
        or type(state["dependency_revision"]) is not str
        or not (
            re.fullmatch(r"[0-9a-f]{40}", state["dependency_revision"])
            or state["dependency_revision"] == "editable:/home/bee/Pro/beescan"
        )
        or state["requested_field"] is not None
        and (
            type(state["requested_field"]) is not str
            or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", state["requested_field"])
            is None
        )
    ):
        raise ValueError("invalid_general_checkpoint")
    for value in [state["objective_id"], state["reason"], *state["segments"]]:
        validate_identifier(value)
    skipped_resources = state.get("skipped_resources", [])
    if (
        type(skipped_resources) is not list
        or len(skipped_resources) > 32
        or any(
            type(item) is not dict
            or set(item) != {"relative_url", "reason"}
            or type(item["relative_url"]) is not str
            or item["reason"]
            not in {
                "unsupported_response_type",
                "redirect_destination_refused",
                "redirect_followed",
                "redirect_location_missing",
                "prior_query_source_expired",
            }
            for item in skipped_resources
        )
    ):
        raise ValueError("invalid_general_skipped_resource")
    for item in skipped_resources:
        _relative(item["relative_url"])
    redirect_resources = state.get("redirect_resources", [])
    if (
        type(redirect_resources) is not list
        or len(redirect_resources) > 32
        or any(
            type(item) is not dict
            or frozenset(item)
            not in {
                frozenset({"relative_url", "status_code", "destination", "outcome"}),
                frozenset(
                    {
                        "relative_url",
                        "status_code",
                        "destination",
                        "outcome",
                        "evidence_refs",
                    }
                ),
            }
            or type(item["relative_url"]) is not str
            or item["status_code"]
            not in {
                200,
                201,
                202,
                203,
                204,
                205,
                206,
                207,
                208,
                226,
                301,
                302,
                303,
                307,
                308,
            }
            or item["destination"] is not None
            and type(item["destination"]) is not str
            or item["outcome"] not in {"refused", "followed", "captured"}
            or "evidence_refs" in item
            and (
                type(item["evidence_refs"]) is not list
                or any(type(value) is not str for value in item["evidence_refs"])
            )
            for item in redirect_resources
        )
    ):
        raise ValueError("invalid_general_redirect_resource")
    for item in redirect_resources:
        _relative(item["relative_url"])
        if item["destination"] is not None:
            _relative(item["destination"])
    surfaces = []
    historical_surfaces = []
    segment_positions = {
        run_id: index for index, run_id in enumerate(state["segments"])
    }

    def restore_selection_history(entry):
        segment_run_id = entry.get("segment_run_id") if type(entry) is dict else None
        if (
            segment_run_id not in segment_positions
            or segment_positions[segment_run_id] >= len(state["segments"]) - 1
        ):
            raise ValueError("invalid_general_selection_history")
        if segment_run_id == case_id:
            prior_discovery = state
            if entry not in prior_discovery.get("entries", []) and entry not in (
                prior_discovery.get("selection_history", [])
            ):
                raise ValueError("general_selection_history_changed")
            return entry["surface"]
        else:
            prior_state, prior_snapshot = load_case(
                snapshot.storage_dir, segment_run_id
            )
            prior_discovery = prior_state.get("discovery", prior_state)
        if entry not in prior_discovery.get("entries", []) and entry not in (
            prior_discovery.get("selection_history", [])
        ):
            raise ValueError("general_selection_history_changed")
        prior_receipt = prior_snapshot.json(segment_run_id, "web_receipt.json")
        receipt_files = prior_receipt.get("files")
        if (
            type(receipt_files) is not dict
            or re.fullmatch(r"[0-9a-f]{64}", prior_receipt.get("signature", "")) is None
        ):
            raise ValueError("general_selection_receipt_missing")
        for key, raw_bytes in prior_snapshot.files.items():
            if key[1] == "web_receipt.json":
                continue
            stored = snapshot.read(*key)
            if stored != raw_bytes:
                raise ValueError("general_selection_source_changed")
            reference = key[0] + "/" + key[1]
            if receipt_files.get(reference) != hashlib.sha256(stored).hexdigest():
                raise ValueError("general_selection_receipt_changed")
        snapshot.json(segment_run_id, "web_receipt.json")
        return entry["surface"]

    selection_history = state.get("selection_history", [])
    if type(selection_history) is not list or len(selection_history) > 32:
        raise ValueError("invalid_general_selection_history")
    for entry in selection_history:
        historical_surfaces.append(restore_selection_history(entry))

    for entry in state["entries"]:
        if (
            type(entry) is not dict
            or set(entry) != {"surface", "source", "segment_run_id"}
            or entry["segment_run_id"] not in state["segments"]
        ):
            raise ValueError("invalid_general_entry")
        raw = dict(entry["surface"])
        resources = []
        for item in raw["resources"]:
            item = dict(item)
            item["evidence_refs"] = tuple(item["evidence_refs"])
            resources.append(Resource(**item))
        raw.update(
            resources=tuple(resources),
            evidence_refs=tuple(raw["evidence_refs"]),
            parameter_names=tuple(raw["parameter_names"]),
        )
        from beescan.domain.assessment_selection import ObservedEntry

        raw["assessment_entries"] = tuple(
            ObservedEntry(
                **{
                    **entry,
                    "parameter_names": tuple(entry["parameter_names"]),
                    "evidence_refs": tuple(entry["evidence_refs"]),
                }
            )
            for entry in raw.get("assessment_entries", ())
        )
        surface = Surface(**raw)
        source = entry["source"]
        if (
            set(source)
            != {
                "run_id",
                "request_id",
                "response_id",
                "evidence_refs",
                "artifact",
                "source_sha256",
                "marker_sha256",
            }
            or source["artifact"] != "source.json"
        ):
            raise ValueError("invalid_general_source")
        record = snapshot.json(source["run_id"], "source.json")
        marker = snapshot.json(source["run_id"], "capture_status.json")
        if set(record) != {
            "schema_version",
            "parent_run_id",
            "integration_status",
            "dependency_revision",
            "run_id",
            "request_id",
            "response_id",
            "facts",
            "projection",
            "source_authentication",
        }:
            raise ValueError("invalid_general_source")
        facts = dict(record["facts"])
        request = WebRequestIntent(**facts["request"])
        facts.update(
            request=request,
            provenance=HostProvenance(**facts["provenance"]),
            evidence_refs=tuple(facts["evidence_refs"]),
            links=tuple(facts["links"]),
        )
        facts = WebResponseFacts(**facts)
        if (
            digest(record) != source["source_sha256"]
            or digest(marker) != source["marker_sha256"]
            or record["parent_run_id"] != entry["segment_run_id"]
            or record["dependency_revision"] != state["dependency_revision"]
            or record["projection"] != "adaptive-redacted-v1"
            or re.fullmatch(r"[0-9a-f]{64}", record["source_authentication"]) is None
            or record["run_id"] != request.child_run_id
            or source["run_id"] != request.child_run_id
            or request.run_id != entry["segment_run_id"]
            or request.origin != state["origin"]
            or surface.context_id != request.context_id
            or surface.relative_url != request.relative_url
            or surface.request_id != request.request_id
            or surface.source_run_id != request.child_run_id
            or surface.response_id != facts.response_id
            or surface.status_code != facts.status_code
            or surface.media_type != facts.content_type
            or not facts.complete
            or facts.links
            or facts.excerpt
            or tuple(source["evidence_refs"]) != facts.evidence_refs
            or surface.evidence_refs != facts.evidence_refs
            or source["response_id"] != facts.response_id
            or source["request_id"] != request.request_id
            or record["request_id"] != request.request_id
            or record["response_id"] != facts.response_id
            or marker.get("parent_run_id") != entry["segment_run_id"]
            or marker.get("run_id") != request.child_run_id
            or marker.get("request_id") != request.request_id
            or marker.get("response_id") != facts.response_id
            or marker.get("complete") is not True
            or type(marker.get("request_count")) is not int
            or marker["request_count"] != 1
            or tuple(marker.get("evidence_refs", [])) != facts.evidence_refs
        ):
            raise ValueError("inconsistent_general_evidence")
        if not surfaces and (surface.relative_url != "/" or surface.depth != 0):
            raise ValueError("invalid_general_discovery")
        selected = (
            not surfaces
            or entry["segment_run_id"] != state["segments"][-1]
            or any(
                resource.relative_url == surface.relative_url
                and resource.depth == surface.depth
                for previous in surfaces
                for resource in previous.resources
            )
        )
        if not selected and entry["segment_run_id"] == state["segments"][-1]:
            selected = any(
                resource.get("relative_url") == surface.relative_url
                and resource.get("depth") == surface.depth
                for previous in historical_surfaces
                for resource in previous.get("resources", [])
            )
            if not selected and "selection_history" not in state:
                for prior_run_id in state["segments"][:-1]:
                    prior_state, _ = load_case(snapshot.storage_dir, prior_run_id)
                    prior_discovery = prior_state.get("discovery", prior_state)
                    for prior_entry in prior_discovery.get("entries", []):
                        if not any(
                            resource.get("relative_url") == surface.relative_url
                            and resource.get("depth") == surface.depth
                            for resource in prior_entry.get("surface", {}).get(
                                "resources", []
                            )
                        ):
                            continue
                        historical_surfaces.append(
                            restore_selection_history(prior_entry)
                        )
                        selected = True
                        break
                    if selected:
                        break
        if (
            not selected
            and surface.relative_url == "/"
            and entry["segment_run_id"] == state["segments"][-1]
            and any(item.relative_url == "/" for item in surfaces)
        ):
            selected = True
        if not selected:
            raise ValueError("unselected_general_evidence")
        surfaces.append(surface)
    if len({item.relative_url for item in surfaces}) != len(surfaces) or len(
        {ref for item in surfaces for ref in item.evidence_refs}
    ) != sum(len(item.evidence_refs) for item in surfaces):
        raise ValueError("duplicate_general_evidence")
    supported_match = (
        any(item.answer_supported for item in surfaces)
        if state["requested_field"] is not None
        else any(
            item.source_disclosure and item.status_code == 200 for item in surfaces
        )
    ) and not any(item.ambiguous for item in surfaces)
    if state["status"] == "MATCH" and not supported_match:
        raise ValueError("unsupported_general_match")
    metrics = state["metrics"]
    general_metric_keys = {
        "request_count",
        "request_count_exact",
        "capture_launch_count",
        "elapsed_seconds",
        "ai_calls",
        "tokens",
        "cost",
        "usage_status",
    }
    diagnostic_metric_keys = {
        "dns_resolution_count",
        "dns_resolution_ms",
        "capture_elapsed_ms",
    }
    if (
        type(metrics) is not dict
        or set(metrics)
        not in (general_metric_keys, general_metric_keys | diagnostic_metric_keys)
        or any(
            type(metrics[key]) is not int or not 0 <= metrics[key] <= 256
            for key in ("request_count", "capture_launch_count", "ai_calls")
        )
        or type(metrics["request_count_exact"]) is not bool
        or metrics["request_count"] > metrics["capture_launch_count"]
        or type(metrics["elapsed_seconds"]) not in {int, float}
        or not math.isfinite(metrics["elapsed_seconds"])
        or metrics["elapsed_seconds"] < 0
        or metrics["tokens"] is not None
        or metrics["cost"] is not None
        or metrics["usage_status"] != "unavailable"
        or any(
            type(metrics.get(key, 0)) is not int
            or not 0 <= metrics.get(key, 0) <= limit
            for key, limit in (
                ("dns_resolution_count", 512),
                ("dns_resolution_ms", 14_400_000),
                ("capture_elapsed_ms", 14_400_000),
            )
        )
        or type(state["decisions"]) is not list
        or len(state["decisions"]) > 64
    ):
        raise ValueError("invalid_general_metrics")
    for decision in state["decisions"]:
        from beescan.domain.general_investigation import GeneralDecision

        if type(decision) is not dict or set(decision) != {
            "reason",
            "action_id",
            "guidance",
        }:
            raise ValueError("invalid_general_decision")
        if decision["reason"] == "authenticated_surface":
            resource = _general_action_resource(
                decision["action_id"], surfaces, historical_surfaces
            )
            if resource is None:
                raise ValueError("invalid_general_action")
            typed = GeneralDecision(decision["reason"], resource)
        else:
            typed = GeneralDecision(decision["reason"])
            if decision["action_id"] is not None:
                raise ValueError("invalid_general_action")
        if typed.guidance != decision["guidance"]:
            raise ValueError("invalid_general_guidance")
    if not state["pending"]:
        for segment in state["segments"]:
            lifecycle = snapshot.json(segment, "egress_lifecycle.json")
            if (
                lifecycle.get("state") != "closed"
                or lifecycle.get("cleanup_verified") is not True
                or lifecycle.get("enforcement_verified") is not True
                or lifecycle.get("assessment_run_id") != segment
            ):
                raise ValueError("case_cleanup_unverified")
    snapshot.verify()
    return state, snapshot
