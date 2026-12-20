import hashlib
import hmac
import json
import os
import re
import time
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit

from beeagent_module.integrations.beescan.case_state import digest, save_case
from beeagent_module.integrations.beescan.detection import _persist
from beeagent_module.integrations.beescan.investigation import _json

_ENGAGEMENT_PROFILES = {}


def register_engagement_profile(profile):
    required = {
        "kind",
        "profile_id",
        "origin",
        "operator_ids",
        "valid_from",
        "expires_at",
        "authorization_reference",
        "principal_id",
        "request_budget",
        "seconds",
        "read_only",
        "local_lab",
        "verification_authorization_reference",
        "verification_request_budget",
    }
    if type(profile) is not dict or set(profile) != required:
        raise ValueError("invalid_engagement_profile")
    record = deepcopy(profile)
    if record["profile_id"] in _ENGAGEMENT_PROFILES:
        raise PermissionError("engagement_profile_duplicate")
    _ENGAGEMENT_PROFILES[record["profile_id"]] = record


def revoke_engagement_profile(profile_id):
    _ENGAGEMENT_PROFILES.pop(profile_id, None)


def _selector(value):
    if (
        type(value) is not str
        or re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,3}", value
        )
        is None
        or len(value) > 128
    ):
        raise ValueError("invalid_proof_selector")


def _field(body, selector):
    value = body
    for part in selector.split("."):
        if type(value) is not dict:
            return None
        value = value.get(part)
    if (
        type(value) not in {str, int, float}
        or type(value) is str
        and not 1 <= len(value) <= 256
    ):
        return None
    return value


def _observed_api_key(body, media):
    if media in {"text/html", "application/xhtml+xml"} and type(body) is str:

        class PrivateFieldValues(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.blocks = []
                self.stack = []

            def handle_starttag(self, tag, attrs):
                if (
                    tag
                    in {
                        "div",
                        "main",
                        "section",
                        "article",
                        "aside",
                        "p",
                    }
                    and len(self.stack) < 16
                ):
                    block = {"tag": tag, "parts": [], "size": 0}
                    self.stack.append(block)

            def handle_data(self, data):
                for block in self.stack:
                    if block["size"] < 2048:
                        part = data[: 2048 - block["size"]]
                        block["parts"].append(part)
                        block["size"] += len(part)

            def handle_endtag(self, tag):
                for index in range(len(self.stack) - 1, -1, -1):
                    if self.stack[index]["tag"] == tag:
                        block = self.stack.pop(index)
                        self.blocks.append(" ".join("".join(block["parts"]).split()))
                        break

        parser = PrivateFieldValues()
        parser.feed(body)
        parser.close()
        values = [
            match.group(1)
            for block in parser.blocks
            if (
                match := re.fullmatch(
                    r"Your API Key is:\s*([A-Za-z0-9_.-]{1,256})",
                    block,
                    re.IGNORECASE,
                )
            )
        ]
        values = list(dict.fromkeys(values))
        return values[0] if len(values) == 1 else None
    if type(body) is dict and type(body.get("api_key")) is str:
        value = body["api_key"]
        return value if re.fullmatch(r"[A-Za-z0-9_.-]{1,256}", value) else None
    return None


def profiles(settings):
    config = settings.get("beescan", {}).get("access_control", {"profiles": []})
    if type(config) is not dict or set(config) != {"profiles"}:
        raise ValueError("invalid_access_control_settings")
    records = config["profiles"]
    if type(records) is not list or len(records) > 16:
        raise ValueError("invalid_access_control_profiles")
    if not records:
        result = {}
    else:
        result = None
    from beescan.domain.access_control import (
        read_only_resource,
        validate_resource_locator,
    )
    from beescan.domain.locators import canonical_locator
    from beescan.domain.models import TargetKind, validate_identifier, validate_text

    if result is None:
        result = {}
    for profile in records:
        if type(profile) is not dict:
            raise ValueError("invalid_access_control_profile")
        if profile.get("kind") == "single_session":
            expected = {
                "kind",
                "profile_id",
                "origin",
                "operator_ids",
                "valid_from",
                "expires_at",
                "authorization_reference",
                "principal_id",
                "request_budget",
                "seconds",
                "read_only",
                "local_lab",
            }
            verification_keys = {
                "verification_authorization_reference",
                "verification_request_budget",
            }
            if verification_keys & set(profile):
                expected |= verification_keys
            if set(profile) != expected:
                raise ValueError("invalid_single_session_profile")
            if profile["profile_id"] in result:
                raise ValueError("duplicate_access_control_profile")
            for key in ("profile_id", "authorization_reference", "principal_id"):
                validate_identifier(profile[key])
            if (
                canonical_locator(TargetKind.URL, profile["origin"])
                != profile["origin"]
            ):
                raise ValueError("invalid_access_control_origin")
            if (
                type(profile["operator_ids"]) is not list
                or not 1 <= len(profile["operator_ids"]) <= 16
                or len(set(profile["operator_ids"])) != len(profile["operator_ids"])
                or profile["read_only"] is not True
                or type(profile["local_lab"]) is not bool
                or not profile["local_lab"]
                and not profile["origin"].startswith("https://")
                or type(profile["request_budget"]) is not int
                or profile["request_budget"] != 1
                or type(profile["seconds"]) is not int
                or not 1 <= profile["seconds"] <= 60
            ):
                raise ValueError("invalid_single_session_profile")
            if verification_keys <= set(profile) and (
                type(profile["verification_request_budget"]) is not int
                or not 3 <= profile["verification_request_budget"] <= 3
                or profile["verification_authorization_reference"]
                == profile["authorization_reference"]
            ):
                raise ValueError("invalid_single_session_verification_authority")
            if verification_keys <= set(profile):
                validate_identifier(profile["verification_authorization_reference"])
            for actor in profile["operator_ids"]:
                validate_identifier(actor)
            start, end = (
                datetime.fromisoformat(profile[key])
                for key in ("valid_from", "expires_at")
            )
            if start.tzinfo is None or end.tzinfo is None or start >= end:
                raise ValueError("invalid_access_control_validity")
            result[profile["profile_id"]] = deepcopy(profile)
            continue
        autonomous = profile.get("discovery") is True
        expected = {
            "profile_id",
            "origin",
            "operator_ids",
            "valid_from",
            "expires_at",
            "authorization_reference",
            "principals",
            "resource",
            "relationship",
            "request_budget",
            "seconds",
            "read_only",
            "local_lab",
        }
        if autonomous:
            expected = expected - {"resource", "relationship"} | {
                "discovery",
                "expectation",
                "discovery_budget",
            }
        administrative = (
            autonomous and profile.get("expectation") == "administrative_restricted"
        )
        standalone_administrative = administrative and "principals" not in profile
        if standalone_administrative:
            expected = {
                "profile_id",
                "origin",
                "operator_ids",
                "valid_from",
                "expires_at",
                "authorization_reference",
                "discovery",
                "expectation",
                "discovery_budget",
                "request_budget",
                "seconds",
                "read_only",
                "local_lab",
                "restriction_reference",
                "restricted_resource_type",
                "resource_path",
                "negative_path",
            }
        if administrative:
            expected |= {"restriction_reference", "restricted_resource_type"}
        if set(profile) != expected:
            raise ValueError("invalid_access_control_profile")
        validate_identifier(profile["profile_id"])
        if profile["profile_id"] in result:
            raise ValueError("duplicate_access_control_profile")
        if canonical_locator(TargetKind.URL, profile["origin"]) != profile["origin"]:
            raise ValueError("invalid_access_control_origin")
        validate_identifier(profile["authorization_reference"])
        if (
            type(profile["operator_ids"]) is not list
            or not 1 <= len(profile["operator_ids"]) <= 16
            or len(set(profile["operator_ids"])) != len(profile["operator_ids"])
            or profile["read_only"] is not True
            or type(profile["local_lab"]) is not bool
            or not profile["local_lab"]
            and not profile["origin"].startswith("https://")
            or not autonomous
            and profile["relationship"] not in {"horizontal", "vertical"}
            or type(profile["request_budget"]) is not int
            or not 1 <= profile["request_budget"] <= 64
            or not autonomous
            and profile["request_budget"] != 8
            or type(profile["seconds"]) is not int
            or not 1 <= profile["seconds"] <= 60
        ):
            raise ValueError("invalid_access_control_authority")
        if autonomous and (
            profile["expectation"]
            not in {
                "owned_private",
                "role_restricted",
                "administrative_restricted",
                "public",
                "unknown",
            }
            or type(profile["discovery_budget"]) is not int
            or not 2 <= profile["discovery_budget"] <= 16
            or profile["discovery_budget"] > profile["request_budget"]
        ):
            raise ValueError("invalid_discovery_authority")
        for actor in profile["operator_ids"]:
            validate_identifier(actor)
        start, end = (
            datetime.fromisoformat(profile[k]) for k in ("valid_from", "expires_at")
        )
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            raise ValueError("invalid_access_control_validity")
        if standalone_administrative:
            validate_identifier(profile["restriction_reference"])
            validate_text(profile["restricted_resource_type"], 64)
            for key in ("resource_path", "negative_path"):
                validate_resource_locator(profile[key])
                if "?" in profile[key] or not read_only_resource(profile[key]):
                    raise ValueError("invalid_administrative_resource")
            if (
                profile["restriction_reference"] == profile["authorization_reference"]
                or profile["resource_path"] == profile["negative_path"]
                or profile["request_budget"] < 2
            ):
                raise ValueError("independent_administrative_policy_required")
            result[profile["profile_id"]] = deepcopy(profile)
            continue
        principals = profile["principals"]
        if type(principals) is not list or len(principals) != 2:
            raise ValueError("exactly_two_principals_required")
        for principal in principals:
            fields = {
                "principal_id",
                "role",
                "credential_env",
                "account_id",
                "identity_path",
                "identity_field",
                "role_field",
                "baseline_path",
                "object_field",
                "object_id",
            }
            if autonomous:
                fields = {"principal_id", "role", "credential_env", "account_id"}
            if type(principal) is not dict or set(principal) != fields:
                raise ValueError("invalid_test_principal")
            for key in ("principal_id", "role"):
                validate_identifier(principal[key])
            for key in ("account_id",) if autonomous else ("account_id", "object_id"):
                validate_text(principal[key], 256)
            if (
                re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", principal["credential_env"])
                is None
            ):
                raise ValueError("invalid_credential_reference")
            for key in () if autonomous else ("identity_path", "baseline_path"):
                validate_resource_locator(principal[key])
            for key in (
                () if autonomous else ("identity_field", "role_field", "object_field")
            ):
                _selector(principal[key])
        for key in (
            ("principal_id", "credential_env", "account_id")
            if autonomous
            else ("principal_id", "credential_env", "account_id", "object_id")
        ):
            if principals[0][key] == principals[1][key]:
                raise ValueError("independent_principals_required")
        if administrative:
            validate_identifier(profile["restriction_reference"])
            validate_text(profile["restricted_resource_type"], 64)
            if (
                profile["restriction_reference"] == profile["authorization_reference"]
                or principals[0]["role"] == principals[1]["role"]
            ):
                raise ValueError("independent_administrative_policy_required")
        if autonomous:
            result[profile["profile_id"]] = deepcopy(profile)
            continue
        if (principals[0]["role"] == principals[1]["role"]) != (
            profile["relationship"] == "horizontal"
        ):
            raise ValueError("invalid_role_relationship")
        resource = profile["resource"]
        if type(resource) is not dict or set(resource) != {
            "resource_id",
            "path",
            "owner_id",
            "object_field",
            "object_id",
            "private_fields",
            "expected_access",
            "public",
        }:
            raise ValueError("invalid_object_authorization")
        validate_identifier(resource["resource_id"])
        if resource["owner_id"] != principals[0]["principal_id"]:
            raise ValueError("unknown_object_owner")
        validate_resource_locator(resource["path"])
        _selector(resource["object_field"])
        validate_text(resource["object_id"], 256)
        if (
            resource["path"] != principals[0]["baseline_path"]
            or resource["object_id"] != principals[0]["object_id"]
            or resource["object_field"] != principals[0]["object_field"]
            or type(resource["private_fields"]) is not list
            or not 1 <= len(resource["private_fields"]) <= 8
            or len(set(resource["private_fields"])) != len(resource["private_fields"])
            or type(resource["public"]) is not bool
            or resource["expected_access"] not in ([True, False], [True, True], None)
            or resource["expected_access"] is not None
            and any(type(v) is not bool for v in resource["expected_access"])
            or resource["expected_access"] is not None
            and resource["public"] != resource["expected_access"][1]
        ):
            raise ValueError("invalid_private_object_proof")
        for selector in resource["private_fields"]:
            _selector(selector)
            if selector == resource["object_field"]:
                raise ValueError("private_proof_must_exceed_object_identifier")
        result[profile["profile_id"]] = deepcopy(profile)
    now = datetime.now(UTC)
    for profile_id, profile in list(_ENGAGEMENT_PROFILES.items()):
        if datetime.fromisoformat(profile["expires_at"]) <= now:
            _ENGAGEMENT_PROFILES.pop(profile_id, None)
            continue
        if profile_id not in result:
            result[profile_id] = deepcopy(profile)
    return result


def validate_access_settings(settings, *, validate_contracts=True):
    try:
        if not validate_contracts:
            config = settings.get("beescan", {}).get("access_control", {"profiles": []})
            if (
                type(config) is not dict
                or set(config) != {"profiles"}
                or type(config["profiles"]) is not list
                or len(config["profiles"]) > 16
            ):
                raise ValueError("invalid_access_control_settings")
            return
        profiles(settings)
    except ValueError, TypeError, KeyError, AttributeError:
        raise RuntimeError("Invalid beescan.access_control settings") from None


def select_profile(settings, profile_id, actor, origin):
    if type(profile_id) is not str or profile_id not in profiles(settings):
        raise PermissionError("test_profile_unavailable")
    profile = profiles(settings)[profile_id]
    now = datetime.now(UTC)
    if (
        actor["user_id"] not in profile["operator_ids"]
        or origin != profile["origin"]
        or not datetime.fromisoformat(profile["valid_from"]) <= now
        or now.timestamp() + profile["seconds"]
        > datetime.fromisoformat(profile["expires_at"]).timestamp()
    ):
        raise PermissionError("test_profile_authority_refused")
    if profile.get("kind") == "single_session":
        return profile, []
    credentials = [os.getenv(p["credential_env"], "") for p in profile["principals"]]
    if any(
        not 1 <= len(c) <= 4096 or any(ord(v) < 33 or ord(v) > 126 for v in c)
        for c in credentials
    ):
        raise PermissionError("test_credentials_unavailable")
    if hmac.compare_digest(*credentials):
        raise PermissionError("duplicate_test_sessions")
    return profile, credentials


def eligible_single_session_profiles(settings, actor, origin, principal_id=None):
    matches = []
    for profile_id, profile in profiles(settings).items():
        if (
            profile.get("kind") != "single_session"
            or "verification_authorization_reference" not in profile
            or profile.get("verification_request_budget") != 3
            or principal_id is not None
            and profile.get("principal_id") != principal_id
        ):
            continue
        try:
            selected, credentials = select_profile(settings, profile_id, actor, origin)
        except PermissionError:
            continue
        if selected == profile and not credentials:
            matches.append(profile_id)
    return matches


def available_test_profiles(settings, actor, origin):
    if not origin:
        return []
    available = []
    for profile_id, profile in profiles(settings).items():
        if "principals" not in profile and profile.get("kind") != "single_session":
            continue
        if profile.get("expectation") == "administrative_restricted":
            continue
        try:
            select_profile(settings, profile_id, actor, origin)
        except PermissionError:
            continue
        available.append(profile_id)
    return available


def select_administrative_profile(settings, profile_id, actor, origin):
    profile = profiles(settings).get(profile_id)
    now = datetime.now(UTC)
    if (
        profile is None
        or "principals" in profile
        or profile.get("kind") == "single_session"
        or actor["user_id"] not in profile["operator_ids"]
        or origin != profile["origin"]
        or not datetime.fromisoformat(profile["valid_from"]) <= now
        or now.timestamp() + profile["seconds"]
        > datetime.fromisoformat(profile["expires_at"]).timestamp()
    ):
        raise PermissionError("administrative_profile_authority_refused")
    return profile


def execute_single_session_access(
    service, invocation, hypothesis, bindings, *, execution_case_id, action_id
):
    from beescan.domain.single_session_access import (
        SingleSessionEvidence,
        SingleSessionExecution,
        SingleSessionIntent,
        evaluate_single_session,
    )

    from beeagent_module.integrations.beescan.conversation import active_session
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.detection_runner import (
        run_detection_provider,
    )
    from beeagent_module.integrations.beescan.egress import ManagedEgress
    from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot

    profile, values = select_profile(
        invocation.settings,
        invocation.profile_id,
        invocation.actor,
        invocation.task.target,
    )
    if (
        profile.get("kind") != "single_session"
        or values
        or "verification_authorization_reference" not in profile
        or profile.get("verification_request_budget") != 3
    ):
        raise PermissionError("single_session_profile_required")
    transport = invocation.policy.transport
    config = invocation.settings["beescan"]["investigation"]
    seconds = min(profile["seconds"], config["timeout_seconds"])
    identity_binding, own_binding, foreign_binding = (
        bindings["identity"],
        bindings["own"],
        bindings["foreign"],
    )

    def author_identity_binding_valid():
        if foreign_binding.get("correlation_kind") != "article_author_identity":
            return True
        from beeagent_module.integrations.beescan.access_discovery import safe_link

        source_path = foreign_binding.get("source_path")
        source_link = foreign_binding.get("observed_link_url")
        object_id = foreign_binding.get("object_id")
        parameter = foreign_binding.get("observed_identifier_parameter")
        owner_id = foreign_binding.get("owner_id")
        try:
            endpoint = own_binding.get("endpoint")
            own_parameter = own_binding.get("parameter")
            if (
                type(endpoint) is not str
                or not endpoint.startswith("/")
                or type(own_parameter) is not str
                or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", own_parameter) is None
                or type(object_id) is not str
                or re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", object_id) is None
            ):
                return False
            source_locator = safe_link(
                transport.origin,
                source_path,
                source_link,
            )
            if type(source_locator) is not str:
                return False
            source_pairs = parse_qsl(
                urlsplit(source_locator).query,
                strict_parsing=True,
                keep_blank_values=True,
            )
            candidate_url = foreign_binding["relative_url"]
            candidate_pairs = parse_qsl(
                urlsplit(candidate_url).query,
                strict_parsing=True,
                keep_blank_values=True,
            )
        except KeyError, TypeError, ValueError:
            return False
        expected_candidate_url = (
            endpoint + "?" + urlencode([(own_parameter, object_id)])
        )
        return bool(
            source_locator == source_link
            and len(source_pairs) == 1
            and source_pairs[0][0] == parameter
            and source_pairs[0][1] == object_id
            and len(candidate_pairs) == 1
            and candidate_pairs[0][0] == own_parameter
            and candidate_pairs[0][1] == object_id
            and urlsplit(candidate_url).path == endpoint
            and candidate_url == expected_candidate_url
            and foreign_binding.get("endpoint") == endpoint
            and foreign_binding.get("parameter") == own_parameter
            and foreign_binding.get("object_type") == "account"
            and own_binding.get("object_type") == "account"
            and owner_id != profile["principal_id"]
            and type(owner_id) is str
            and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", owner_id) is not None
        )

    mismatches = [
        name
        for name, valid in (
            ("action_id", hypothesis.identity == action_id),
            ("binding_type", all(type(item) is dict for item in bindings.values())),
            (
                "identity_case_id",
                identity_binding["case_id"] == hypothesis.own.case_id,
            ),
            ("own_case_id", own_binding["case_id"] == hypothesis.own.case_id),
            ("foreign_case_id", foreign_binding["case_id"] == hypothesis.own.case_id),
            ("source_ref", own_binding["source_ref"] == hypothesis.own.source_ref),
            (
                "provenance_ref",
                foreign_binding["source_ref"] == hypothesis.foreign.provenance_ref,
            ),
            ("response_id", own_binding["response_id"] == hypothesis.own.response_id),
            ("endpoint", own_binding["endpoint"] == hypothesis.own.relative_url),
            (
                "foreign_endpoint",
                foreign_binding["endpoint"] == hypothesis.foreign.endpoint_path,
            ),
            (
                "parameter",
                foreign_binding["parameter"] == hypothesis.foreign.parameter_name,
            ),
            ("object_ref", own_binding["object_ref"] == hypothesis.own.object_ref),
            (
                "candidate_ref",
                foreign_binding["candidate_ref"] == hypothesis.foreign.candidate_ref,
            ),
            ("own_session_id", own_binding["session_id"] == hypothesis.own.session_id),
            (
                "foreign_session_id",
                foreign_binding["session_id"] == hypothesis.foreign.session_id,
            ),
            (
                "source_sha256",
                all(
                    isinstance(item.get("source_sha256"), str)
                    for item in bindings.values()
                ),
            ),
            ("author_identity_binding", author_identity_binding_valid()),
        )
        if not valid
    ]
    if mismatches:
        api = _api(service.storage, execution_case_id, service.logger)
        _persist(api, "single_session_binding_diagnostic.json", {"fields": mismatches})
        raise PermissionError("single_session_binding_changed")
    intent = SingleSessionIntent(
        hypothesis.own.case_id,
        transport.target_id,
        transport.scope_id,
        transport.mission_id,
        invocation.actor["user_id"],
        profile["principal_id"],
        profile["profile_id"],
        own_binding["endpoint"],
        foreign_binding["endpoint"],
        profile["verification_authorization_reference"],
        profile["authorization_reference"],
        datetime.fromisoformat(profile["expires_at"]),
    )
    api = _api(service.storage, execution_case_id, service.logger)
    invocation.bind(api, execution_case_id)
    session = ManagedEgress(
        transport, artifacts=api, assessment_run_id=execution_case_id, seconds=seconds
    )
    evidence, count, exact, failure, failure_stage = [], 0, True, None, None
    http_records = []
    observed_foreign_api_key = None
    observed_foreign_principal_id = None

    def authorize():
        from beeagent_module.integrations.beescan.web import _read_owned

        invocation.verify()
        current, current_values = select_profile(
            service.reload_settings(),
            invocation.profile_id,
            invocation.actor,
            invocation.task.target,
        )
        if (
            current != profile
            or current_values
            or current.get("verification_request_budget") != 3
        ):
            raise PermissionError("single_session_authority_changed")
        snapshot = AssessmentSnapshot(service.storage)
        current_owner = _read_owned(
            service.storage, invocation.settings, invocation.run_id, invocation.actor
        )
        for binding in bindings.values():
            source_owner = _read_owned(
                service.storage,
                invocation.settings,
                binding["source_run_id"],
                invocation.actor,
            )
            if (
                source_owner.get("case_id") != binding["case_id"]
                or source_owner.get("parent_case_id")
                != current_owner.get("parent_case_id")
                or any(
                    source_owner.get(key) != current_owner.get(key)
                    for key in (
                        "principal_id",
                        "target",
                        "task_sha256",
                        "mode",
                        "authority_sha256",
                    )
                )
            ):
                raise PermissionError("single_session_source_owner_changed")
            if binding.get("provenance_kind") == "task":
                if binding.get("task_sha256") != digest(invocation.task.task):
                    raise PermissionError("single_session_task_changed")
                continue
            source = snapshot.json(binding["source_run_id"], "source.json")
            if digest(source) != binding["source_sha256"]:
                raise PermissionError("single_session_source_changed")
        invocation.verify(resolve=True)

    try:
        authorize()
        resolver = active_session.get()
        if resolver is None or resolver(transport) is None:
            raise PermissionError("single_session_reprovision_required")
        session.start()
        invocation.observe_execution(
            execution_case_id,
            "verification",
            "RUNNING",
            action_id=action_id,
            profile=profile["profile_id"],
        )
        identity_confirmed = False
        for slot, binding in (
            ("identity", identity_binding),
            ("own", own_binding),
            ("foreign", foreign_binding),
        ):
            failure_stage = slot
            path = binding["relative_url"]
            attempted = None

            def on_attempt(value):
                nonlocal count, exact, attempted
                attempted = value
                count += int(value is True)
                exact = exact and value is not None

            raw = run_detection_provider(
                transport,
                reauthorize=authorize,
                investigation={
                    "relative_url": path,
                    "body_bytes_max": config["body_bytes_max"],
                    "general": True,
                },
                on_attempt=on_attempt,
                deadline=time.monotonic() + seconds,
                allow_session_denied=slot == "foreign",
            )
            capture = _json(raw)
            if (
                attempted is not True
                or capture.get("request_count") != 1
                or capture.get("relative_url") != path
                or capture.get("method") != "GET"
                or capture.get("origin") != profile["origin"]
            ):
                raise ValueError("invalid_single_session_capture")
            body = capture.get("body", "")
            try:
                document = json.loads(body) if isinstance(body, str) else None
            except TypeError, ValueError:
                document = None
            html_identity, html_objects = None, ()
            if capture.get("content_type") in {"text/html", "application/xhtml+xml"}:
                from beeagent_module.integrations.beescan.access_discovery import (
                    observe,
                )

                html_identity, html_objects, _ = observe(
                    body,
                    capture["content_type"],
                    profile["origin"],
                    path,
                    {"account_id": profile["principal_id"], "role": "operator"},
                    expected_owner_id=(
                        binding.get("owner_id") if slot == "foreign" else None
                    ),
                    expected_object_id=(
                        binding.get("object_id") if slot == "foreign" else None
                    ),
                )
            complete = capture.get("complete") is True and "skip_reason" not in capture
            denied = capture.get("status_code") in {401, 403, 404}
            if (
                slot == "foreign"
                and capture.get("status_code") in {301, 302, 303, 307, 308}
                and capture.get("content_type")
                in {"text/html", "application/xhtml+xml"}
            ):
                from beeagent_module.integrations.beescan.access_discovery import (
                    observed_login_forms,
                )

                denied = bool(observed_login_forms(body))
            if slot == "identity":
                identity_confirmed = (
                    complete
                    and capture.get("status_code") == 200
                    and (
                        _field(document, binding["identity_selector"])
                        == profile["principal_id"]
                        or html_identity is not None
                    )
                )
                if not identity_confirmed:
                    raise PermissionError("single_session_identity_unconfirmed")
            authenticated = identity_confirmed
            expected_object = binding.get("object_id")
            expected_owner = binding.get("owner_id")
            html_object = next(
                (
                    item
                    for item in html_objects
                    if item.get("object_selector", item["object_key"])
                    == binding.get("object_selector")
                    and str(item["id"]) == str(expected_object)
                ),
                None,
            )
            object_bound = slot != "identity" and (
                _field(document, binding["object_selector"]) == expected_object
                or html_object is not None
                or slot == "foreign"
                and denied
            )
            owner_bound = slot != "identity" and (
                _field(document, binding["owner_selector"]) == expected_owner
                or html_object is not None
                and html_object["owner_selector"] == binding.get("owner_selector")
                and str(html_object["owner"]) == str(expected_owner)
            )
            foreign_bound = slot != "foreign" or (
                profile["verification_authorization_reference"]
                != profile["authorization_reference"]
                and object_bound
            )
            private_match = (
                slot != "identity"
                and object_bound
                and owner_bound
                and all(
                    _field(document, field) is not None
                    for field in binding["private_fields"]
                )
            )
            if html_object is not None:
                private_match = (
                    slot != "identity"
                    and object_bound
                    and owner_bound
                    and all(
                        field in html_object["fields"]
                        for field in binding["private_fields"]
                    )
                )
            if (
                slot == "foreign"
                and complete
                and not denied
                and authenticated
                and object_bound
                and foreign_bound
                and owner_bound
                and private_match
            ):
                observed_foreign_api_key = _observed_api_key(
                    document if isinstance(document, dict) else body,
                    capture.get("content_type"),
                )
                if type(expected_owner) is str and 1 <= len(expected_owner) <= 128:
                    observed_foreign_principal_id = expected_owner
            request_sha256 = digest([intent.identity, slot, path, count])
            response_sha256 = hashlib.sha256(raw).hexdigest()
            request_id = "ssr-" + request_sha256[:48]
            response_id = "ssp-" + response_sha256[:48]
            ref = "sse-" + digest([execution_case_id, response_id])[:48]
            item = SingleSessionEvidence(
                intent.identity,
                slot,
                request_id,
                response_id,
                ref,
                request_sha256,
                response_sha256,
                datetime.now(UTC),
                authenticated,
                object_bound,
                owner_bound,
                foreign_bound,
                private_match,
                denied,
                complete,
            )
            _persist(api, ref + ".json", _plain(item))
            evidence.append(item)
            safe_path = urlsplit(path).path
            if safe_path.startswith("/") and not any(
                ord(character) < 32 for character in safe_path
            ):
                http_records.append(
                    {
                        "method": "GET",
                        "path": safe_path[:512],
                        "status_code": capture["status_code"],
                        "evidence_ref": ref,
                        "observed_at": item.captured_at.isoformat(),
                    }
                )
    except PermissionError:
        failure = "REFUSED"
    except OSError, ValueError:
        failure = "ERROR"
    finally:
        try:
            session.close()
        except OSError, ValueError, RuntimeError:
            failure = "ERROR"
    lifecycle = AssessmentSnapshot(service.storage).json(
        execution_case_id, "egress_lifecycle.json"
    )
    execution = SingleSessionExecution(
        tuple(evidence),
        count,
        exact,
        lifecycle.get("cleanup_verified") is True
        and lifecycle.get("enforcement_verified") is True,
        failure,
    )
    result = evaluate_single_session(intent, execution)
    source_sha256 = sorted(
        {
            item["source_sha256"]
            for item in bindings.values()
            if item.get("provenance_kind") != "task"
        }
    )
    _persist(
        api,
        "single_session_access.json",
        {
            "intent": _plain(intent),
            "execution": _plain(execution),
            "action_id": action_id,
            "failure_stage": failure_stage if failure else None,
            "source_sha256": source_sha256,
            "http_records": http_records[:3],
        },
    )
    _persist(
        api,
        "single_session_observations.json",
        [_plain(item) for item in result.observations],
    )
    _persist(api, "investigation_result.json", _plain(result))
    _persist(
        api,
        "investigation_status.json",
        {
            "run_id": execution_case_id,
            "case_id": execution_case_id,
            "parent_case_id": invocation.case_id,
            "action_id": action_id,
            "status": result.status,
            "reason": result.reason,
            "complete": result.status in {"CANDIDATE", "NO_MATCH"},
            "request_count": count,
            "request_count_exact": exact,
            "evidence_refs": list(result.evidence_refs),
        },
    )
    save_case(
        api,
        {
            "schema_version": 10,
            "case_id": execution_case_id,
            "parent_case_id": invocation.case_id,
            "action_id": action_id,
            "segments": [execution_case_id],
            "pending": False,
            "terminal": True,
            "status": result.status,
            "reason": result.reason,
            "profile_id": profile["profile_id"],
            "profile_sha256": digest(profile),
            "source_sha256": source_sha256,
            "request_count": count,
            "request_count_exact": exact,
            "evidence_refs": list(result.evidence_refs),
        },
    )
    conversation_binding = getattr(invocation, "conversation_binding", None)
    if conversation_binding is None:
        conversation_binding = service.conversations.pending.get(invocation.run_id)
    if (
        result.status == "CANDIDATE"
        and len(result.findings) == 1
        and observed_foreign_api_key is not None
        and observed_foreign_principal_id is not None
        and conversation_binding
    ):
        case_id, _context, actor = conversation_binding[:3]
        service.conversations.stage_idor_result(
            case_id=case_id,
            parent_run_id=invocation.run_id,
            run_id=execution_case_id,
            finding_id=result.findings[0].finding_id,
            actor=actor,
            principal_id=profile["principal_id"],
            profile_id=profile["profile_id"],
            profile_sha256=digest(profile),
            origin=profile["origin"],
            display_principal=observed_foreign_principal_id,
            value=observed_foreign_api_key,
        )
    invocation.observe_execution(
        execution_case_id,
        "verification",
        "COMPLETED" if result.status in {"CANDIDATE", "NO_MATCH"} else result.status,
        action_id=action_id,
    )
    return {
        "case_id": execution_case_id,
        "status": result.status,
        "reason": result.reason,
        "failure_stage": failure_stage if failure else None,
        "execution": execution,
        "result": result,
        "request_count": count,
        "evidence_refs": tuple(item.evidence_ref for item in evidence),
    }


def execute_administrative_access(
    service, invocation, source, *, execution_case_id, action_id
):
    from beescan.domain.access_control import (
        AdministrativeEvidence,
        AdministrativeExecution,
        AdministrativeIntent,
        evaluate_administrative_access,
    )
    from beescan.domain.models import (
        EngagementScope,
        Mission,
        Project,
        Target,
        TargetKind,
    )

    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.detection_runner import (
        run_detection_provider,
    )
    from beeagent_module.integrations.beescan.egress import ManagedEgress
    from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot
    from beeagent_module.integrations.beescan.web import _key

    profile = select_administrative_profile(
        invocation.settings,
        invocation.profile_id,
        invocation.actor,
        invocation.task.target,
    )
    transport, config = (
        invocation.policy.transport,
        invocation.settings["beescan"]["investigation"],
    )
    snapshot = AssessmentSnapshot(service.storage)
    source_record = snapshot.json(source.source_run_id, "source.json")
    if (
        source_record.get("request_id") != source.request_id
        or source_record.get("response_id") != source.response_id
        or source_record["facts"]["request"].get("target_id") != transport.target_id
        or not source.evidence_refs
    ):
        raise PermissionError("administrative_source_changed")
    api = _api(service.storage, execution_case_id, service.logger)
    invocation.bind(api, execution_case_id)
    seconds = min(profile["seconds"], config["timeout_seconds"])
    intent = AdministrativeIntent(
        invocation.case_id,
        Project(transport.project_id, "Authorized administrative assessment"),
        EngagementScope(
            transport.scope_id,
            transport.project_id,
            (transport.target_id,),
            profile["authorization_reference"],
            valid_from=datetime.fromisoformat(profile["valid_from"]),
            expires_at=datetime.fromisoformat(profile["expires_at"]),
            approved_methods=("GET",),
            max_requests=3,
            max_seconds=seconds,
        ),
        Mission(
            transport.mission_id,
            transport.project_id,
            transport.scope_id,
            ("web.access_control",),
        ),
        Target(
            transport.target_id, transport.project_id, TargetKind.URL, profile["origin"]
        ),
        source.request_id,
        source.response_id,
        source.evidence_refs[0],
        profile["resource_path"],
        profile["profile_id"],
        profile["restriction_reference"],
    )
    started, count, exact, evidence = time.monotonic(), 0, True, []
    session = ManagedEgress(
        transport, artifacts=api, assessment_run_id=execution_case_id, seconds=seconds
    )

    def authorize():
        invocation.verify()
        if (
            select_administrative_profile(
                service.reload_settings(),
                invocation.profile_id,
                invocation.actor,
                invocation.task.target,
            )
            != profile
        ):
            raise PermissionError("administrative_policy_changed")
        invocation.verify(resolve=True)

    source_at = datetime.now(UTC)
    evidence.append(
        AdministrativeEvidence(
            intent.identity,
            "source",
            source.request_id,
            source.response_id,
            source.evidence_refs[0],
            digest(source_record["facts"]["request"]),
            digest(source_record["facts"]),
            source_at,
            True,
            False,
            True,
        )
    )
    try:
        authorize()
        session.start()
        invocation.observe_execution(
            execution_case_id,
            "verification",
            "RUNNING",
            action_id=action_id,
            profile=profile["profile_id"],
        )
        for slot, path in (
            ("anonymous", profile["resource_path"]),
            ("negative", profile["negative_path"]),
        ):
            authorize()
            attempted = None

            def on_attempt(value):
                nonlocal count, exact, attempted
                attempted = value
                count += int(value is True)
                exact = value is not None

            raw = run_detection_provider(
                transport,
                reauthorize=authorize,
                investigation={
                    "relative_url": path,
                    "body_bytes_max": config["body_bytes_max"],
                    "general": True,
                },
                on_attempt=on_attempt,
                deadline=started + seconds,
                authentication=None,
            )
            capture = _json(raw)
            if (
                attempted is not True
                or capture.get("request_count") != 1
                or capture.get("relative_url") != path
                or capture.get("method") != "GET"
                or capture.get("origin") != profile["origin"]
                or capture.get("connected_ip") != transport.connected_ip
            ):
                raise ValueError("invalid_administrative_capture")
            denied = (
                capture.get("status_code") in {401, 403, 404}
                or 300 <= capture.get("status_code", 0) < 400
            )
            equivalent = False
            now = datetime.now(UTC)
            request_id = "aaq-" + digest([intent.identity, slot, path])[:48]
            response_id = "aar-" + digest([request_id, count])[:48]
            ref = "aae-" + digest([execution_case_id, response_id])[:48]
            record = {
                "intent_id": intent.identity,
                "slot": slot,
                "request_id": request_id,
                "response_id": response_id,
                "evidence_ref": ref,
                "request_sha256": digest([request_id, path]),
                "response_sha256": hmac.digest(
                    _key(invocation.settings), raw, "sha256"
                ).hex(),
                "captured_at": now.isoformat(),
                "complete": capture.get("complete") is True
                and "skip_reason" not in capture,
                "denied": denied,
                "equivalent": equivalent,
            }
            _persist(api, ref + ".json", record)
            evidence.append(AdministrativeEvidence(**{**record, "captured_at": now}))
    finally:
        session.close()
    lifecycle = AssessmentSnapshot(service.storage).json(
        execution_case_id, "egress_lifecycle.json"
    )
    execution = AdministrativeExecution(
        tuple(evidence),
        datetime.now(UTC),
        count,
        exact,
        lifecycle.get("cleanup_verified") is True
        and lifecycle.get("enforcement_verified") is True,
        True,
    )
    result = evaluate_administrative_access(intent, execution)
    _persist(
        api,
        "administrative_comparison.json",
        {
            "intent": _plain(intent),
            "execution": _plain(execution),
            "source_sha256": digest(source_record),
            "profile_sha256": digest(profile),
        },
    )
    _persist(api, "investigation_result.json", _plain(result))
    save_case(
        api,
        {
            "schema_version": 8,
            "case_id": execution_case_id,
            "parent_case_id": invocation.case_id,
            "action_id": action_id,
            "source": _plain(source),
            "profile_id": profile["profile_id"],
            "profile_sha256": digest(profile),
            "source_sha256": digest(source_record),
            "request_count": count,
            "request_count_exact": exact,
            "status": result.status,
            "reason": result.reason,
            "evidence_refs": list(item.evidence_ref for item in evidence),
        },
    )
    invocation.observe_execution(
        execution_case_id,
        "verification",
        "COMPLETED" if result.status in {"CANDIDATE", "NO_MATCH"} else result.status,
    )
    return {
        "intent": intent,
        "execution": execution,
        "result": result,
        "request_count": count,
        "evidence_refs": tuple(item.evidence_ref for item in evidence),
    }


def _plain(value):
    return json.loads(json.dumps(asdict(value), default=lambda v: v.isoformat()))


def load_single_session_case(state, snapshot, case_id):
    if state.get("schema_version") == 10:
        required = {
            "schema_version",
            "case_id",
            "parent_case_id",
            "action_id",
            "segments",
            "pending",
            "terminal",
            "status",
            "reason",
            "profile_id",
            "profile_sha256",
            "source_sha256",
            "request_count",
            "request_count_exact",
            "evidence_refs",
        }
        record = snapshot.json(case_id, "single_session_access.json")
        result = snapshot.json(case_id, "investigation_result.json")
        observations = _json(snapshot.read(case_id, "single_session_observations.json"))
        lifecycle = snapshot.json(case_id, "egress_lifecycle.json")
        if (
            set(state) != required
            or state["case_id"] != case_id
            or type(state["parent_case_id"]) is not str
            or type(state["action_id"]) is not str
            or state["segments"] != [case_id]
            or state["pending"] is not False
            or state["terminal"] is not True
            or state["request_count"] != 3
            or state["request_count_exact"] is not True
            or record.get("action_id") != state["action_id"]
            or record.get("source_sha256") != state["source_sha256"]
            or record.get("execution", {}).get("request_count") != 3
            or result.get("status") != state["status"]
            or result.get("reason") != state["reason"]
            or result.get("evidence_refs") != state["evidence_refs"]
            or type(observations) is not list
            or any(type(item) is not dict for item in observations)
            or {ref for item in observations for ref in item.get("evidence_refs", [])}
            - set(state["evidence_refs"])
            or lifecycle.get("state") != "closed"
            or lifecycle.get("assessment_run_id") != case_id
        ):
            raise ValueError("single_session_checkpoint_changed")
        http_records = record.get("http_records", [])
        if (
            type(http_records) is not list
            or len(http_records) > 3
            or any(
                type(item) is not dict
                or set(item)
                != {"method", "path", "status_code", "evidence_ref", "observed_at"}
                or item["method"] != "GET"
                or type(item["path"]) is not str
                or not item["path"].startswith("/")
                or "?" in item["path"]
                or "#" in item["path"]
                or type(item["status_code"]) is not int
                or not 100 <= item["status_code"] <= 599
                or item["evidence_ref"] not in state["evidence_refs"]
                or type(item["observed_at"]) is not str
                for item in http_records
            )
        ):
            raise ValueError("single_session_http_records_changed")
        for ref in state["evidence_refs"]:
            snapshot.json(case_id, ref + ".json")
        snapshot.verify()
        return state, snapshot
    required = {
        "schema_version",
        "case_id",
        "segments",
        "pending",
        "terminal",
        "status",
        "reason",
        "profile_id",
        "profile_sha256",
        "request_count",
        "request_count_exact",
        "evidence_refs",
    }
    if (
        set(state) != required
        or state["case_id"] != case_id
        or state["segments"] != [case_id]
        or state["pending"] is not False
        or state["terminal"] is not True
        or type(state["request_count"]) is not int
        or state["request_count"] < 0
        or type(state["request_count_exact"]) is not bool
    ):
        raise ValueError("invalid_single_session_checkpoint")
    record = snapshot.json(case_id, "single_session_access.json")
    result = snapshot.json(case_id, "investigation_result.json")
    observations = _json(snapshot.read(case_id, "single_session_observations.json"))
    if (
        record.get("intent", {}).get("profile_id") != state["profile_id"]
        or record.get("execution", {}).get("request_count") != state["request_count"]
        or record.get("execution", {}).get("request_count_exact")
        != state["request_count_exact"]
        or result.get("status") != state["status"]
        or result.get("reason") != state["reason"]
        or result.get("evidence_refs") != state["evidence_refs"]
        or type(observations) is not list
        or any(type(item) is not dict for item in observations)
        or {ref for item in observations for ref in item.get("evidence_refs", [])}
        - set(state["evidence_refs"])
    ):
        raise ValueError("single_session_checkpoint_changed")
    for ref in state["evidence_refs"]:
        snapshot.json(case_id, ref + ".json")
    lifecycle = snapshot.json(case_id, "egress_lifecycle.json")
    if (
        lifecycle.get("state") != "closed"
        or lifecycle.get("assessment_run_id") != case_id
    ):
        raise ValueError("single_session_cleanup_changed")
    snapshot.verify()
    return state, snapshot


def load_administrative_case(state, snapshot, case_id):
    required = {
        "schema_version",
        "case_id",
        "parent_case_id",
        "action_id",
        "source",
        "profile_id",
        "profile_sha256",
        "source_sha256",
        "request_count",
        "request_count_exact",
        "status",
        "reason",
        "evidence_refs",
    }
    if (
        set(state) != required
        or state["case_id"] != case_id
        or state["request_count"] != 2
        or state["request_count_exact"] is not True
    ):
        raise ValueError("invalid_administrative_case")
    comparison = snapshot.json(case_id, "administrative_comparison.json")
    result = snapshot.json(case_id, "investigation_result.json")
    if (
        comparison.get("source_sha256") != state["source_sha256"]
        or comparison.get("profile_sha256") != state["profile_sha256"]
        or comparison.get("intent", {}).get("profile_id") != state["profile_id"]
        or comparison.get("execution", {}).get("source_reused") is not True
        or comparison.get("execution", {}).get("request_count") != 2
        or result.get("status") != state["status"]
        or tuple(state["evidence_refs"])
        != tuple(
            item["evidence_ref"]
            for item in comparison.get("execution", {}).get("evidence", [])
        )
    ):
        raise ValueError("administrative_case_changed")
    snapshot.verify()
    return state, snapshot


def restore(record):
    from beescan.domain.access_control import (
        AccessEvidence,
        AccessExecution,
        AccessIntent,
        PrincipalBinding,
    )
    from beescan.domain.models import (
        EngagementScope,
        Mission,
        Project,
        Target,
        TargetKind,
    )

    if type(record) is not dict or set(record) != {"intent", "execution"}:
        raise ValueError("invalid_access_control_record")
    raw = deepcopy(record["intent"])
    scope = raw["scope"]
    for key in ("target_ids", "excluded_target_ids", "approved_methods"):
        scope[key] = tuple(scope[key])
    for key in ("valid_from", "expires_at"):
        scope[key] = datetime.fromisoformat(scope[key])
    raw["project"] = Project(**raw["project"])
    raw["scope"] = EngagementScope(**scope)
    raw["mission"]["capability_ids"] = tuple(raw["mission"]["capability_ids"])
    raw["mission"] = Mission(**raw["mission"])
    raw["target"]["kind"] = TargetKind(raw["target"]["kind"])
    raw["target"] = Target(**raw["target"])
    raw["principals"] = tuple(PrincipalBinding(**p) for p in raw["principals"])
    if raw["expected_access"] is not None:
        raw["expected_access"] = tuple(raw["expected_access"])
    intent = AccessIntent(**raw)
    raw = deepcopy(record["execution"])
    raw["ended_at"] = datetime.fromisoformat(raw["ended_at"])
    raw["evidence"] = tuple(
        AccessEvidence(**{**e, "captured_at": datetime.fromisoformat(e["captured_at"])})
        for e in raw["evidence"]
    )
    return intent, AccessExecution(**raw)


def load_access_case(state, snapshot, case_id):
    from beescan.domain.access_control import evaluate_access

    if (
        set(state)
        != {
            "schema_version",
            "case_id",
            "segments",
            "pending",
            "terminal",
            "status",
            "reason",
            "profile_id",
            "profile_sha256",
            "credential_bindings",
            "metrics",
        }
        or state["case_id"] != case_id
        or state["segments"] != [case_id]
        or state["pending"] is not False
        or state["terminal"] is not True
    ):
        raise ValueError("invalid_access_control_checkpoint")
    record = snapshot.json(case_id, "access_control.json")
    intent, execution = restore(record)
    result = evaluate_access(intent, execution)
    if (
        intent.parent_run_id != case_id
        or state["status"] != result.status
        or state["reason"] != result.reason
    ):
        raise ValueError("access_control_checkpoint_changed")
    for evidence in execution.evidence:
        stored = snapshot.json(case_id, evidence.evidence_ref + ".json")
        if digest(stored) != evidence.artifact_sha256:
            raise ValueError("access_control_evidence_changed")
        expected = _plain(evidence)
        expected.pop("artifact_sha256")
        if stored != expected:
            raise ValueError("access_control_evidence_substitution")
    lifecycle = snapshot.json(case_id, "egress_lifecycle.json")
    if execution.cleanup_verified != (
        lifecycle.get("state") == "closed"
        and lifecycle.get("cleanup_verified") is True
        and lifecycle.get("enforcement_verified") is True
        and lifecycle.get("assessment_run_id") == case_id
    ):
        raise ValueError("access_control_cleanup_changed")
    status = snapshot.json(case_id, "investigation_status.json")
    if (
        status["status"] != result.status
        or status["request_count"] != execution.request_count
        or status["request_count_exact"] != execution.request_count_exact
    ):
        raise ValueError("access_control_accounting_changed")
    expected_result = _plain(result)
    if snapshot.json(case_id, "investigation_result.json") != expected_result:
        raise ValueError("access_control_result_changed")
    snapshot.verify()
    return state, snapshot


def execute_access(
    service,
    invocation,
    *,
    discovered_profile=None,
    record_name="access_control.json",
    finalize=True,
    deadline_limit=None,
    progress_base=0,
    progress_steps=(),
    execution_case_id=None,
):
    from beescan.domain.access_control import (
        SLOTS,
        AccessAction,
        AccessEvidence,
        AccessExecution,
        AccessIntent,
        PrincipalBinding,
        evaluate_access,
    )
    from beescan.domain.models import (
        EngagementScope,
        Mission,
        Project,
        Target,
        TargetKind,
    )

    from beeagent_module.integrations.beescan.assessment import _write_report
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.detection_runner import (
        run_detection_provider,
    )
    from beeagent_module.integrations.beescan.egress import ManagedEgress
    from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot
    from beeagent_module.integrations.beescan.web import _key

    authority_profile, credentials = select_profile(
        invocation.settings,
        invocation.profile_id,
        invocation.actor,
        invocation.task.target,
    )
    profile = (
        discovered_profile if discovered_profile is not None else authority_profile
    )
    if authority_profile.get("discovery") and discovered_profile is None:
        raise ValueError("authenticated_discovery_required")
    from beeagent_module.integrations.beescan.investigation import _load_domain

    _load_domain(
        local_lab=profile["local_lab"],
        policy=invocation.policy,
        local_context=invocation,
    )
    case_id = execution_case_id or invocation.case_id
    transport = invocation.policy.transport
    api = _api(service.storage, case_id, service.logger)
    key = _key(invocation.settings)
    bindings = [hmac.digest(key, c.encode(), "sha256").hex() for c in credentials]
    principal_list = [
        PrincipalBinding(
            p["principal_id"],
            p["role"],
            "session-" + hmac.digest(key, (case_id + b).encode(), "sha256").hex()[:48],
        )
        for p, b in zip(profile["principals"], bindings)
    ]
    principals = (principal_list[0], principal_list[1])
    resource = profile["resource"]
    config = invocation.settings["beescan"]["investigation"]
    seconds = min(profile["seconds"], config["timeout_seconds"])
    intent = AccessIntent(
        case_id,
        Project(transport.project_id, "Authorized access-control assessment"),
        EngagementScope(
            transport.scope_id,
            transport.project_id,
            (transport.target_id,),
            profile["authorization_reference"],
            valid_from=datetime.fromisoformat(profile["valid_from"]),
            expires_at=datetime.fromisoformat(profile["expires_at"]),
            approved_methods=("GET",),
            max_requests=8,
            max_seconds=seconds,
        ),
        Mission(
            transport.mission_id,
            transport.project_id,
            transport.scope_id,
            ("web.access_control",),
        ),
        Target(
            transport.target_id, transport.project_id, TargetKind.URL, profile["origin"]
        ),
        principals,
        resource["resource_id"],
        resource["path"].split("?", 1)[0],
        resource["owner_id"],
        tuple(resource["expected_access"])
        if resource["expected_access"] is not None
        else None,
        profile["relationship"],
        resource["public"],
        profile["restriction_reference"]
        if profile["relationship"] == "administrative"
        else None,
    )
    count, exact = 0, True
    failure = None
    evidence, steps = [], []
    started = time.monotonic()
    deadline = started + seconds
    if deadline_limit is not None:
        deadline = min(deadline, deadline_limit)
    session = ManagedEgress(
        transport, artifacts=api, assessment_run_id=case_id, seconds=seconds
    )
    owner_proof = None
    baseline_distinct = False

    def authorize():
        invocation.verify()
        current, values = select_profile(
            service.reload_settings(),
            invocation.profile_id,
            invocation.actor,
            invocation.task.target,
        )
        if current != authority_profile or values != credentials:
            raise PermissionError("test_principal_authority_changed")
        if time.monotonic() >= deadline:
            raise TimeoutError("comparison_deadline")
        invocation.verify(resolve=True)

    def persist_progress(status="RUNNING"):
        _persist(
            api,
            "investigation_status.json",
            {
                "run_id": case_id,
                "case_id": case_id,
                "status": status,
                "complete": False,
                "reason": "comparison_pending",
                "request_count": progress_base + count,
                "request_count_exact": exact,
            },
        )
        _persist(api, "investigation_steps.json", [*progress_steps, *steps])

    try:
        authorize()
        session.start()
        if finalize:
            invocation.observe_execution(
                case_id, "verification", "RUNNING", profile=invocation.profile_id
            )
        for slot in SLOTS:
            authorize()
            action = None
            if slot == "cross":
                if (
                    owner_proof is None
                    or not baseline_distinct
                    or resource["expected_access"] is None
                ):
                    break
                action = AccessAction(intent, evidence[2])
            index = 0 if slot in {"identity_a", "owner", "identity_a_end"} else 1
            principal = profile["principals"][index]
            identity = slot.startswith("identity_")
            path = (
                principal["identity_path"]
                if identity
                else principal["baseline_path"]
                if slot == "principal_baseline"
                else resource["path"]
            )
            anonymous = slot == "anonymous"
            attempted = None
            exact = False
            persist_progress()

            def on_attempt(value):
                nonlocal count, exact, attempted
                attempted = value
                count += int(value is True)
                exact = value is not None
                persist_progress()

            raw = run_detection_provider(
                transport,
                reauthorize=authorize,
                investigation={
                    "relative_url": path,
                    "body_bytes_max": config["body_bytes_max"],
                    "general": True,
                },
                on_attempt=on_attempt,
                deadline=deadline,
                authentication=None if anonymous else credentials[index],
            )
            authorize()
            capture = _json(raw)
            if (
                attempted is not True
                or capture.get("origin") != profile["origin"]
                or capture.get("connected_ip") != transport.connected_ip
                or capture.get("port") != transport.port
                or capture.get("method") != "GET"
                or capture.get("relative_url") != path
                or capture.get("request_count") != 1
                or capture.get("complete") is not True
            ):
                raise ValueError("invalid_authenticated_capture")
            body = (
                _json(capture["body"])
                if capture.get("content_type") == "application/json"
                and "body" in capture
                else {}
            )
            authenticated = not anonymous
            object_bound = private_match = False
            denied = capture["status_code"] in {403, 404} or (
                anonymous and capture["status_code"] == 401
            )
            if identity:
                authenticated = (
                    capture["status_code"] == 200
                    and _field(body, principal["identity_field"])
                    == principal["account_id"]
                    and _field(body, principal["role_field"]) == principal["role"]
                )
                if not authenticated:
                    raise PermissionError("principal_identity_unverified")
            elif slot in {"owner", "principal_baseline", "cross", "anonymous"} and (
                capture["status_code"] == 200 or slot in {"cross", "anonymous"}
            ):
                object_id = (
                    principal["object_id"]
                    if slot == "principal_baseline"
                    else resource["object_id"]
                )
                selector = (
                    principal["object_field"]
                    if slot == "principal_baseline"
                    else resource["object_field"]
                )
                object_bound = _field(body, selector) == object_id
                proof = tuple(
                    _field(body, field) for field in resource["private_fields"]
                )
                valid = object_bound and all(v is not None for v in proof)
                if slot == "owner":
                    owner_proof = proof if valid else None
                    private_match = valid
                elif slot == "principal_baseline":
                    baseline_distinct = (
                        valid and owner_proof is not None and proof != owner_proof
                    )
                    object_bound = object_bound and baseline_distinct
                else:
                    private_match = valid and baseline_distinct and owner_proof == proof
                    if private_match:
                        denied = False
            request_id = (
                action.request_id
                if action
                else "acq-" + digest([intent.identity, slot, path])[:48]
            )
            response_id = "acs-" + digest([request_id, count])[:48]
            ref = "ace-" + digest([response_id, case_id])[:48]
            captured_at = datetime.now(UTC)
            fields = dict(
                intent_id=intent.identity,
                slot=slot,
                principal_id="anonymous"
                if anonymous
                else principals[index].principal_id,
                session_id="anonymous" if anonymous else principals[index].session_id,
                resource_id=intent.resource_id,
                request_id=request_id,
                response_id=response_id,
                evidence_ref=ref,
                request_sha256=digest([request_id, path]),
                response_sha256=hmac.digest(key, raw, "sha256").hex(),
                captured_at=captured_at.isoformat(),
                authenticated=authenticated,
                object_bound=object_bound,
                private_match=private_match,
                denied=denied,
                complete=capture.get("content_type") == "application/json"
                and "body" in capture
                and "skip_reason" not in capture,
                source_request_id=action.source.request_id if action else None,
                source_response_id=action.source.response_id if action else None,
            )
            _persist(api, ref + ".json", fields)
            evidence.append(
                AccessEvidence(
                    **{
                        **fields,
                        "captured_at": captured_at,
                        "artifact_sha256": digest(fields),
                    }
                )
            )
            steps.append(
                {
                    "step": (
                        "identity"
                        if identity
                        else "comparison"
                        if slot == "cross"
                        else "baseline"
                    )
                    if discovered_profile is not None
                    else "baseline",
                    "status": "authenticated",
                    "request_count": 1,
                }
            )
            del raw, capture, body
            persist_progress()
    except KeyboardInterrupt:
        failure = "REFUSED"
    except PermissionError as error:
        from beeagent_module.integrations.beescan.web import record_failure

        record_failure(
            service.storage, service.logger, case_id, error, "access_comparison"
        )
        failure = "REFUSED"
    except TimeoutError:
        failure = "TIMEOUT"
    except (OSError, ValueError) as error:
        from beeagent_module.integrations.beescan.web import record_failure

        record_failure(
            service.storage, service.logger, case_id, error, "access_comparison"
        )
        failure = "ERROR"
    finally:
        owner_proof = None
        credentials.clear()
        try:
            session.close()
        except OSError, ValueError, RuntimeError:
            failure = "ERROR"
    lifecycle = AssessmentSnapshot(service.storage).json(
        case_id, "egress_lifecycle.json"
    )
    cleanup = (
        lifecycle.get("state") == "closed"
        and lifecycle.get("cleanup_verified") is True
        and lifecycle.get("enforcement_verified") is True
    )
    execution = AccessExecution(
        tuple(evidence), datetime.now(UTC), count, exact, cleanup, failure
    )
    result = evaluate_access(intent, execution)
    _persist(
        api,
        record_name,
        {"intent": _plain(intent), "execution": _plain(execution)},
    )
    if not finalize:
        return {
            "intent": intent,
            "execution": execution,
            "result": result,
            "steps": steps,
        }
    metrics = {
        "request_count": count,
        "request_count_exact": exact,
        "elapsed_seconds": time.monotonic() - started,
        "ai_calls": 0,
        "tokens": None,
        "cost": None,
        "usage_status": "unavailable",
    }
    state = {
        "schema_version": 5,
        "case_id": case_id,
        "segments": [case_id],
        "pending": False,
        "terminal": True,
        "status": result.status,
        "reason": result.reason,
        "profile_id": profile["profile_id"],
        "profile_sha256": digest(profile),
        "credential_bindings": bindings,
        "metrics": metrics,
    }
    _persist(api, "investigation_result.json", _plain(result))
    _persist(api, "investigation_steps.json", steps)
    _persist(
        api,
        "investigation_status.json",
        {
            "run_id": case_id,
            "case_id": case_id,
            "status": result.status,
            "reason": result.reason,
            "complete": result.status in {"CANDIDATE", "NO_MATCH"},
            "request_count": count,
            "request_count_exact": exact,
            "metrics": metrics,
            "evidence_refs": [e.evidence_ref for e in evidence],
        },
    )
    _persist(api, "report.json", _plain(result))
    _write_report(
        api,
        "report.md",
        "# Access-control assessment\n\n"
        + result.status
        + "\n\n"
        + result.reason
        + "\n",
    )
    save_case(api, state)
    if finalize:
        invocation.observe_execution(
            case_id,
            "verification",
            "COMPLETED"
            if result.status in {"CANDIDATE", "NO_MATCH"}
            else result.status,
        )
    return {"case_id": case_id, "status": result.status}
