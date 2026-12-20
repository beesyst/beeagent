import hmac
import json
import re
import secrets
import time
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit

from beeagent_module.integrations.beescan.case_state import digest
from beeagent_module.integrations.beescan.dast import _api
from beeagent_module.integrations.beescan.detection_runner import run_detection_provider
from beeagent_module.integrations.beescan.egress import ManagedEgress
from beeagent_module.integrations.beescan.investigation import InvestigationPolicy
from beeagent_module.integrations.beescan.policy import web_execution_policy
from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot
from beeagent_module.integrations.beescan.web import require_web_execution_authority

_SEAL = object()


def _read_login_session_diagnostic(
    record, settings, case_id, source_run_id, source_sha256
):
    from beeagent_module.integrations.beescan.web import _sign

    if type(record) is not dict or set(record) != {"diagnostic", "signature"}:
        raise PermissionError("login_diagnostic_invalid")
    diagnostic = record["diagnostic"]
    if type(diagnostic) is not dict:
        raise PermissionError("login_diagnostic_invalid")
    if (
        diagnostic.get("case_id") != case_id
        or diagnostic.get("source_run_id") != source_run_id
    ):
        raise PermissionError("login_diagnostic_foreign_case")
    if diagnostic.get("source_sha256") != source_sha256:
        raise PermissionError("login_diagnostic_source_mismatch")
    if not hmac.compare_digest(_sign(settings, diagnostic), str(record["signature"])):
        raise PermissionError("login_diagnostic_invalid")
    return diagnostic


def _persist_login_session_diagnostic(
    conversations, settings, case_id, form, diagnostic
):
    from beeagent_module.integrations.beescan.detection import _persist
    from beeagent_module.integrations.beescan.web import _sign

    return _persist(
        _api(conversations.host.storage, case_id, conversations.host.logger),
        "login-session-" + secrets.token_hex(16) + ".json",
        {"diagnostic": diagnostic, "signature": _sign(settings, diagnostic)},
    )


def _login_response_fingerprint(settings, capture, path):
    from beeagent_module.integrations.beescan.web import _sign

    body = capture.get("body")
    if capture.get("complete") is not True or type(body) is not str:
        return None
    normalized = "\n".join(" ".join(line.split()) for line in body.splitlines())
    return _sign(
        settings,
        {
            "status_code": capture.get("status_code"),
            "content_type": capture.get("content_type"),
            "request_path": path,
            "normalized_body": normalized.strip(),
        },
    )


class LoginGrant:
    __slots__ = (
        "_seal",
        "action",
        "authority",
        "body",
        "body_sha256",
        "case_id",
        "consumed",
        "expires",
        "fields",
        "operator",
        "origin",
        "scope",
        "session_bound",
        "source_path",
        "source_sha256",
    )

    def __init__(
        self,
        *,
        case_id,
        operator,
        origin,
        scope,
        authority,
        source_sha256,
        body_sha256,
        action,
        body,
        source_path,
        fields,
        session_bound,
        expires,
        seal,
    ):
        if seal is not _SEAL:
            raise PermissionError("login_grant_constructor_refused")
        self.case_id = case_id
        self.operator = operator
        self.origin = origin
        self.scope = scope
        self.authority = authority
        self.source_sha256 = source_sha256
        self.body_sha256 = body_sha256
        self.action = action
        self.body = body
        self.source_path = source_path
        self.fields = fields
        self.session_bound = session_bound
        self.expires = expires
        self.consumed = False
        self._seal = seal

    def verify(self, policy):
        if (
            self._seal is not _SEAL
            or self.consumed
            or time.monotonic() >= self.expires
            or policy.origin != self.origin
            or policy.scope_id != self.scope
            or policy.mission_id != self.authority
            or not re.fullmatch(r"/[A-Za-z0-9_./~-]{0,511}", self.action)
            or any(part in {".", ".."} for part in self.action.split("/"))
            or type(self.body) is not bytes
            or not 1 <= len(self.body) <= 4096
            or type(self.source_path) is not str
            or not re.fullmatch(r"/[A-Za-z0-9_./~-]{0,511}", self.source_path)
            or any(part in {".", ".."} for part in self.source_path.split("/"))
            or type(self.fields) is not tuple
            or not 2 <= len(self.fields) <= 8
            or any(
                type(item) is not tuple
                or len(item) != 2
                or item[0] not in {"text", "email", "password", "hidden"}
                or type(item[1]) is not str
                or re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", item[1]) is None
                for item in self.fields
            )
            or sum(item[0] in {"text", "email"} for item in self.fields) != 1
            or sum(item[0] == "password" for item in self.fields) != 1
            or len({item[1] for item in self.fields}) != len(self.fields)
            or type(self.session_bound) is not bool
        ):
            raise PermissionError("login_grant_invalid")

    def consume(self, policy):
        self.verify(policy)
        self.consumed = True


def _capture_json(raw):
    if type(raw) is not bytes or len(raw) > 73728 * 6 + 4096:
        raise PermissionError("login_capture_invalid")
    data = json.loads(raw)
    if type(data) is not dict or data.get("complete") is not True:
        raise PermissionError("login_capture_invalid")
    return data


def validate_post_approvals(config):
    from beescan.domain.access_control import (
        read_only_resource,
        validate_resource_locator,
    )
    from beescan.domain.locators import canonical_locator
    from beescan.domain.models import TargetKind

    approvals = config.get("post_approvals", [])
    target_approvals = config.get("target_post_approvals", [])
    engagement_grants = config.get("engagement_grants", [])
    if (
        type(approvals) is not list
        or type(target_approvals) is not list
        or len(approvals) + len(target_approvals) > 16
    ):
        raise ValueError("invalid_login_approval")
    fields = {
        "case_id",
        "origin",
        "scope",
        "authority",
        "operator_ids",
        "method",
        "action",
        "identity_paths",
        "valid_from",
        "expires_at",
        "request_budget",
    }
    for approval, target_level in [(item, False) for item in approvals] + [
        (item, True) for item in target_approvals
    ]:
        required = fields - {"case_id"} if target_level else fields
        if type(approval) is not dict or set(approval) != required:
            raise ValueError("invalid_login_approval")
        if (
            approval["method"] != "POST"
            or type(approval["origin"]) is not str
            or canonical_locator(TargetKind.URL, approval["origin"])
            != approval["origin"]
            or not approval["origin"].startswith(("http://", "https://"))
            or any(
                type(approval[key]) is not str
                or (
                    re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", approval[key])
                    is None
                    and not (
                        target_level
                        and key in {"scope", "authority"}
                        and approval[key] == "$case"
                    )
                )
                for key in (
                    ("scope", "authority")
                    if target_level
                    else ("case_id", "scope", "authority")
                )
            )
            or target_level
            and ((approval["scope"] == "$case") != (approval["authority"] == "$case"))
            or type(approval["operator_ids"]) is not list
            or not 1 <= len(approval["operator_ids"]) <= 16
            or any(
                type(value) is not str
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) is None
                for value in approval["operator_ids"]
            )
            or len(set(approval["operator_ids"])) != len(approval["operator_ids"])
            or type(approval["identity_paths"]) is not list
            or not 1 <= len(approval["identity_paths"]) <= 8
            or type(approval["request_budget"]) is not int
            or not 3 <= approval["request_budget"] <= 4
        ):
            raise ValueError("invalid_login_approval")
        for path in [approval["action"], *approval["identity_paths"]]:
            if type(path) is not str or "?" in path or not path.startswith("/"):
                raise ValueError("invalid_login_approval")
            validate_resource_locator(path)
        if any(not read_only_resource(path) for path in approval["identity_paths"]):
            raise ValueError("invalid_login_approval")
        if len(set(approval["identity_paths"])) != len(approval["identity_paths"]):
            raise ValueError("invalid_login_approval")
        try:
            start, end = (
                datetime.fromisoformat(approval[key])
                for key in ("valid_from", "expires_at")
            )
        except TypeError, ValueError:
            raise ValueError("invalid_login_approval") from None
        if start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError("invalid_login_approval")
    if type(engagement_grants) is not list or len(engagement_grants) > 16:
        raise ValueError("invalid_engagement_grant")
    required = {
        "grant_id",
        "hosts",
        "operator_ids",
        "login_actions",
        "identity_path_prefixes",
        "valid_from",
        "expires_at",
        "authorization_reference",
        "verification_authorization_reference",
        "post_request_budget",
        "verification_request_budget",
        "seconds",
        "local_lab",
    }
    for grant in engagement_grants:
        if type(grant) is not dict or set(grant) != required:
            raise ValueError("invalid_engagement_grant")
        if any(
            type(grant[key]) is not str
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", grant[key]) is None
            for key in (
                "grant_id",
                "authorization_reference",
                "verification_authorization_reference",
            )
        ):
            raise ValueError("invalid_engagement_grant")
        if (
            grant["authorization_reference"]
            == grant["verification_authorization_reference"]
        ):
            raise ValueError("invalid_engagement_grant")
        if (
            type(grant["hosts"]) is not list
            or not 1 <= len(grant["hosts"]) <= 16
            or type(grant["operator_ids"]) is not list
            or not 1 <= len(grant["operator_ids"]) <= 16
            or type(grant["login_actions"]) is not list
            or not 1 <= len(grant["login_actions"]) <= 8
            or type(grant["identity_path_prefixes"]) is not list
            or not 1 <= len(grant["identity_path_prefixes"]) <= 8
            or type(grant["post_request_budget"]) is not int
            or not 3 <= grant["post_request_budget"] <= 4
            or type(grant["verification_request_budget"]) is not int
            or grant["verification_request_budget"] != 3
            or type(grant["seconds"]) is not int
            or not 1 <= grant["seconds"] <= 60
            or type(grant["local_lab"]) is not bool
        ):
            raise ValueError("invalid_engagement_grant")
        for host in grant["hosts"]:
            if (
                type(host) is not str
                or re.fullmatch(
                    r"(?:\*\.)?[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9-]{1,63})*",
                    host,
                )
                is None
            ):
                raise ValueError("invalid_engagement_grant")
        for actor in grant["operator_ids"]:
            if (
                type(actor) is not str
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", actor) is None
            ):
                raise ValueError("invalid_engagement_grant")
        for path in [*grant["login_actions"], *grant["identity_path_prefixes"]]:
            if type(path) is not str or not path.startswith("/") or "?" in path:
                raise ValueError("invalid_engagement_grant")
            validate_resource_locator(path.rstrip("/") or "/")
        try:
            start, end = (
                datetime.fromisoformat(grant[key])
                for key in ("valid_from", "expires_at")
            )
        except TypeError, ValueError:
            raise ValueError("invalid_engagement_grant") from None
        if start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError("invalid_engagement_grant")


def validate_trusted_operator(settings, config):
    trusted = config.get("id_trusted")
    if trusted is None:
        return
    if trusted is not None and (
        type(trusted) is not str
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", trusted) is None
    ):
        raise ValueError("invalid_trusted_operator")
    web = settings.get("web", {})
    auth = web.get("auth", {}) if type(web) is dict else {}
    if (
        web.get("host") not in {"127.0.0.1", "::1", "localhost"}
        or auth.get("enabled") is not True
        or auth.get("mode") != "beeui_session"
    ):
        raise ValueError("invalid_trusted_operator")


def _trusted_case_approval(settings, config, case_id, actor, context, form=None):
    trusted = config.get("id_trusted") == actor.get("user_id")
    if config.get("id_trusted") is not None:
        validate_trusted_operator(settings, config)
    if not case_id or not all(
        context.get(key) for key in ("target", "scope", "authority")
    ):
        return None
    from beeagent_module.integrations.beescan.web import principal

    record = next(
        (
            item
            for item in settings["web"]["auth"]["principals"]
            if item.get("id") == actor.get("user_id")
        ),
        None,
    )
    owner = bool(
        record
        and record.get("role") == "admin"
        and set(record.get("scopes", ())) == {"*"}
    )
    if not owner and not trusted:
        return None
    principal(settings, actor, execute=True)
    if form is None:
        return {}
    from beescan.domain.access_control import (
        read_only_resource,
        validate_resource_locator,
    )

    paths = []
    for path in form.get("observed_paths", []):
        try:
            validate_resource_locator(path)
        except ValueError:
            continue
        if read_only_resource(path) and path not in paths:
            paths.append(path)
    return {
        "trusted_case": True,
        "request_budget": 4 if owner else 3,
        "identity_paths": paths,
        "verification_authorization_reference": "trusted_case_verification",
        "authorization_reference": "trusted_case_login",
    }


def _host_in_grant(origin, hosts):
    host = urlsplit(origin).hostname
    if host is None:
        return False
    return any(
        host == item
        or item.startswith("*.")
        and host.endswith(item[1:])
        and host != item[2:]
        for item in hosts
    )


def _engagement_approval(config, actor, context, form):
    now = datetime.now(UTC)
    matches = []
    for grant in config.get("engagement_grants", []):
        if not (
            actor["user_id"] in grant["operator_ids"]
            and _host_in_grant(context["target"], grant["hosts"])
            and form["action"] in grant["login_actions"]
            and datetime.fromisoformat(grant["valid_from"]) <= now
            and now + timedelta(seconds=60)
            <= datetime.fromisoformat(grant["expires_at"])
        ):
            continue
        matches.append(grant)
    if len(matches) != 1:
        return None
    grant = matches[0]
    return {
        "engagement_grant": grant,
        "request_budget": grant["post_request_budget"],
        "identity_paths": grant["identity_path_prefixes"],
        "authorization_reference": grant["authorization_reference"],
        "verification_authorization_reference": grant[
            "verification_authorization_reference"
        ],
    }


def select_post_approval(
    config, case_id, actor, context, form, *, automatic=False, settings=None
):
    validate_post_approvals(config)
    now = datetime.now(UTC)
    candidates = config.get("post_approvals", []) + (
        config.get("target_post_approvals", []) if automatic else []
    )
    matches = [
        item
        for item in candidates
        if (
            ("case_id" not in item or item["case_id"] == case_id)
            and item["origin"] == context["target"]
            and (
                item["scope"] == context["scope"]
                or item["scope"] == "$case"
                and context["scope"] == case_id
            )
            and (
                item["authority"] == context["authority"]
                or item["authority"] == "$case"
                and context["authority"] == case_id
            )
            and actor["user_id"] in item["operator_ids"]
            and item["action"] == form["action"]
            and datetime.fromisoformat(item["valid_from"]) <= now
            and now + timedelta(seconds=60)
            <= datetime.fromisoformat(item["expires_at"])
        )
    ]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise PermissionError("login_post_approval_required")
    engagement = (
        _engagement_approval(config, actor, context, form) if automatic else None
    )
    if engagement is not None:
        return engagement
    trusted = (
        _trusted_case_approval(settings, config, case_id, actor, context, form)
        if settings is not None
        else None
    )
    if trusted is None:
        raise PermissionError("login_post_approval_required")
    return trusted


def automatic_login_authorization_available(settings, config, case_id, actor, context):
    """Reject credential-led discovery when no case-bound POST authority can exist."""
    validate_post_approvals(config)
    now = datetime.now(UTC)
    for item in config.get("post_approvals", []) + config.get(
        "target_post_approvals", []
    ):
        if (
            ("case_id" not in item or item["case_id"] == case_id)
            and item["origin"] == context["target"]
            and (
                item["scope"] == context["scope"]
                or item["scope"] == "$case"
                and context["scope"] == case_id
            )
            and (
                item["authority"] == context["authority"]
                or item["authority"] == "$case"
                and context["authority"] == case_id
            )
            and actor["user_id"] in item["operator_ids"]
            and datetime.fromisoformat(item["valid_from"]) <= now
            and now + timedelta(seconds=60)
            <= datetime.fromisoformat(item["expires_at"])
        ):
            return
    for grant in config.get("engagement_grants", []):
        if (
            actor["user_id"] in grant["operator_ids"]
            and _host_in_grant(context["target"], grant["hosts"])
            and datetime.fromisoformat(grant["valid_from"]) <= now
            and now + timedelta(seconds=60)
            <= datetime.fromisoformat(grant["expires_at"])
        ):
            return
    if _trusted_case_approval(settings, config, case_id, actor, context) is not None:
        return
    raise PermissionError("login_post_approval_required")


def execute_login(conversations, state, payload, actor):
    expected = {
        "case_id",
        "revision",
        "nonce",
        "username",
        "password",
        "principal",
        "identity_path",
        "confirmation",
    }
    if set(payload) != expected or payload["confirmation"] != "LOGIN":
        raise PermissionError("login_confirmation_required")
    try:
        pointer = _execute_login(conversations, state, payload, actor, automatic=False)
        if type(pointer) is dict:
            state = conversations.read(state["case_id"], actor)
            child_run_id = state["runs"][-1]["run_id"] if state["runs"] else None
            status = (
                "login_confirmed_continuing"
                if child_run_id
                else "login_confirmed_continuation_unavailable"
            )
            conversations.append(
                state,
                "message",
                {
                    "id": secrets.token_hex(16),
                    "sender": "host",
                    "text": "Login was confirmed; authenticated research continued."
                    if child_run_id
                    else "Login was confirmed, but authenticated research did not start.",
                    "timestamp": datetime.now(UTC).isoformat(),
                    "type": "login_outcome",
                    "source": child_run_id or pointer["source_run_id"],
                    "diagnostic": {
                        "login_outcome": {
                            "status": status,
                            "source_run_id": pointer["source_run_id"],
                            "run_id": child_run_id,
                        },
                        "access_guidance": {
                            "source_run_id": pointer["source_run_id"],
                            "status": status,
                        },
                        "login_session_artifact": pointer,
                    },
                },
                conversations.nonce(actor, state["case_id"], state["revision"]),
                actor,
            )
        return pointer
    except Exception as failure:
        pointer = getattr(failure, "session_diagnostic", None)
        session_reason = getattr(failure, "session_reason", None)
        if (
            type(pointer) is dict
            and set(pointer) == {"artifact", "source_run_id", "source_sha256"}
            and session_reason
            in {
                "request_count_unverified",
                "anonymous_access_unconfirmed",
                "anonymous_identity_observed",
                "anonymous_identity_ambiguous",
                "anonymous_private_data_exposed",
                "authenticated_session_unproven",
                "anonymous_response_unconfirmed",
                "authenticated_status_unconfirmed",
                "authenticated_body_missing",
                "authenticated_principal_unconfirmed",
            }
        ):
            source_run_id = pointer["source_run_id"]
            outcome = {
                "status": "login_session_unconfirmed",
                "source_run_id": source_run_id,
                "run_id": None,
                "reason": "login_session_unconfirmed",
                "session_reason": session_reason,
                "post_performed": True,
            }
            conversations.append(
                state,
                "message",
                {
                    "id": secrets.token_hex(16),
                    "sender": "host",
                    "text": "Login session unconfirmed. Do not enter credentials again; review the signed diagnostic.",
                    "timestamp": datetime.now(UTC).isoformat(),
                    "type": "login_outcome",
                    "source": source_run_id,
                    "diagnostic": {
                        "login_outcome": outcome,
                        "login_session_artifact": pointer,
                        "access_guidance": {
                            "source_run_id": source_run_id,
                            "status": "login_session_unconfirmed",
                            "reason": "login_session_unconfirmed",
                            "session_reason": session_reason,
                            "post_performed": True,
                        },
                    },
                },
                payload["nonce"],
                actor,
            )
        raise


def execute_automatic_login(conversations, state, actor, username, password):
    payload = {
        "case_id": state["case_id"],
        "revision": str(state["revision"]),
        "nonce": conversations.nonce(actor, state["case_id"], state["revision"]),
        "username": username,
        "password": password,
        "principal": username,
        "identity_path": "",
    }
    return _execute_login(conversations, state, payload, actor, automatic=True)


def _single_session_profile(
    settings, actor, origin, principal_id, selected_profile_id=None
):
    from beeagent_module.integrations.beescan.access_control import (
        eligible_single_session_profiles,
    )

    matches = eligible_single_session_profiles(settings, actor, origin, principal_id)
    if selected_profile_id:
        return selected_profile_id if selected_profile_id in matches else None
    return matches[0] if len(matches) == 1 else None


def _execute_login(conversations, state, payload, actor, *, automatic):
    case_id = state["case_id"]
    form = conversations.login_forms.get(case_id)
    active = conversations.active_logins
    if case_id in active:
        raise PermissionError("login_in_progress")
    active.add(case_id)
    try:
        return _execute_login_attempt(
            conversations, state, payload, actor, automatic=automatic
        )
    finally:
        active.discard(case_id)
        if (
            form is not None
            and form.get("consumed") is True
            and conversations.login_forms.get(case_id) is form
        ):
            conversations.login_forms.pop(case_id, None)


def _execute_login_attempt(conversations, state, payload, actor, *, automatic):
    case_id = state["case_id"]
    settings = conversations.host.reload_settings()
    require_web_execution_authority(settings, actor)
    config = settings["beescan"]["investigation"]
    if config.get("login_bootstrap", {}).get("enabled") is not True:
        raise PermissionError("login_bootstrap_disabled")
    context = state["context"]
    if not all(context.get(key) for key in ("target", "scope", "authority")):
        raise PermissionError("approved_context_required")
    if any(key in context for key in ("bearer", "cookie")):
        raise PermissionError("login_existing_session")
    username, password, user_id = (
        payload["username"],
        payload["password"],
        payload["principal"],
    )
    for value, limit in ((username, 128), (password, 256), (user_id, 128)):
        if (
            type(value) is not str
            or not 1 <= len(value) <= limit
            or any(ord(char) < 33 or ord(char) > 126 for char in value)
        ):
            raise ValueError("invalid_login_credentials")
    path = payload["identity_path"]
    from beescan.domain.access_control import (
        read_only_resource,
        validate_resource_locator,
    )

    if type(path) is not str or path and not path.startswith("/"):
        raise ValueError("invalid_login_identity_path")
    if path:
        validate_resource_locator(path)
        if not read_only_resource(path):
            raise ValueError("invalid_login_identity_path")
    form = conversations.login_forms.get(case_id)
    if not form or form["expires"] <= time.monotonic():
        raise PermissionError("login_form_expired")
    if path and "?" in path and path not in form.get("observed_paths", []):
        raise PermissionError("login_identity_path_unapproved")
    if any(item["run_id"] in conversations.running for item in state["runs"]):
        raise PermissionError("conversation_investigation_active")
    if (
        form["operator"] != actor["user_id"]
        or form["origin"] != context["target"]
        or form["scope"] != context["scope"]
        or form["authority"] != context["authority"]
    ):
        raise PermissionError("login_form_binding_changed")
    attempt_facts = []
    from beeagent_module.integrations.beescan.web import principal

    principal(settings, actor, execute=True)
    policy = (
        web_execution_policy(settings, context["target"], case_id)
        if "target_policy" in settings["beescan"]
        else InvestigationPolicy.from_config(config["approval"])
    )
    policy.authorize(context["target"], at=datetime.now(UTC))
    private_lab = (
        config.get("local_lab_enabled") is True
        and policy.transport.allow_private_lab
        and not ip_address(policy.transport.connected_ip).is_global
    )
    if not private_lab and not ip_address(policy.transport.connected_ip).is_global:
        raise PermissionError("login_controlled_lab_only")
    if not private_lab and not context["target"].startswith("https://"):
        raise PermissionError("login_https_required")
    approval = select_post_approval(
        config["login_bootstrap"],
        case_id,
        actor,
        context,
        form,
        automatic=automatic,
        settings=settings,
    )
    if (
        config.get("adaptive", {}).get("enabled") is not True
        or config["adaptive"]["max_requests"] < 3
    ):
        raise PermissionError("login_request_budget_unavailable")
    if (form["scope"], form["authority"]) != (
        policy.transport.scope_id,
        policy.transport.mission_id,
    ):
        raise PermissionError("login_authority_changed")

    snapshot = AssessmentSnapshot(conversations.host.storage)
    source = snapshot.json(form["source"], "source.json")
    snapshot.verify()
    if digest(source) != form["source_sha256"]:
        raise PermissionError("login_source_changed")
    source_path = source.get("facts", {}).get("request", {}).get("relative_url")
    if (
        type(source_path) is not str
        or not re.fullmatch(r"/[A-Za-z0-9_./~-]{0,511}", source_path)
        or any(part in {".", ".."} for part in source_path.split("/"))
    ):
        raise PermissionError("login_form_session_unavailable")
    fields = []
    for kind, name, value in form["fields"]:
        if kind in {"text", "email"}:
            fields.append((name, username))
        elif kind == "password":
            fields.append((name, password))
        elif kind == "hidden":
            fields.append((name, value))
        else:
            raise PermissionError("login_form_invalid")
    raw_body = urlencode(fields).encode("ascii")
    if not 1 <= len(raw_body) <= 4096:
        raise ValueError("login_body_limit")
    grant = LoginGrant(
        case_id=case_id,
        operator=actor["user_id"],
        origin=form["origin"],
        scope=form["scope"],
        authority=form["authority"],
        source_sha256=form["source_sha256"],
        body_sha256=form["body_sha256"],
        action=form["action"],
        body=raw_body,
        source_path=source_path,
        fields=tuple((kind, name) for kind, name, _ in form["fields"]),
        session_bound=approval["request_budget"] == 4,
        expires=min(time.monotonic() + 120, form["expires"]),
        seal=_SEAL,
    )

    def reauthorize():
        if conversations.host.reload_settings() != settings:
            raise PermissionError("login_policy_changed")
        require_web_execution_authority(settings, actor)
        current = conversations.login_forms.get(case_id)
        if (
            current is not form
            or current["expires"] <= time.monotonic()
            or current.get("consumed") is not True
        ):
            raise PermissionError("login_form_changed")
        conversations.owned(case_id, actor)
        policy.authorize(context["target"], at=datetime.now(UTC))
        snapshot.verify()
        if (
            digest(snapshot.json(form["source"], "source.json"))
            != form["source_sha256"]
        ):
            raise PermissionError("login_source_changed")
        current_approval = select_post_approval(
            conversations.host.reload_settings()["beescan"]["investigation"][
                "login_bootstrap"
            ],
            case_id,
            actor,
            context,
            form,
            automatic=automatic,
            settings=settings,
        )
        if current_approval != approval:
            raise PermissionError("login_authority_changed")
        if len(attempt_facts) >= approval["request_budget"]:
            raise PermissionError("login_request_budget_exceeded")
        from beeagent_module.integrations.beescan.http_runner import verify_resolution

        verify_resolution(policy.transport)

    limits = {"body_bytes_max": config["body_bytes_max"], "general": True}
    login_attempts = 2 if grant.session_bound else 1

    def mark(value):
        attempt_facts.append(value)

    if form.get("consumed"):
        raise PermissionError("login_grant_replayed")
    form["consumed"] = True
    egress = ManagedEgress(
        policy.transport,
        artifacts=_api(conversations.host.storage, case_id, conversations.host.logger),
        assessment_run_id=case_id,
        seconds=60,
    )
    try:
        reauthorize_current = reauthorize
        egress.start()
        from beeagent_module.integrations.beescan.detection import _persist

        status = []
        post_completed = False
        try:
            try:
                post_raw, cookie = run_detection_provider(
                    policy.transport,
                    reauthorize=reauthorize_current,
                    investigation={"relative_url": grant.action, **limits},
                    login_grant=grant,
                    on_attempt=mark,
                    on_login_status=status.append,
                    use_active_session=False,
                )
                post = _capture_json(post_raw)
                login_form_refresh = post.get("login_form_refresh")
                if grant.session_bound:
                    expected_refresh_path = urlsplit(grant.source_path).path
                    if (
                        type(login_form_refresh) is not dict
                        or set(login_form_refresh)
                        != {
                            "method",
                            "request_path",
                            "status_code",
                            "cookie_sent",
                            "authentication_sent",
                        }
                        or login_form_refresh.get("method") != "GET"
                        or login_form_refresh.get("request_path")
                        != expected_refresh_path
                        or login_form_refresh.get("status_code") != 200
                        or login_form_refresh.get("cookie_sent") is not False
                        or login_form_refresh.get("authentication_sent") is not False
                    ):
                        raise PermissionError("login_post_not_confirmed")
                elif login_form_refresh is not None:
                    raise PermissionError("login_post_not_confirmed")
                post_completed = True
            except OSError, ValueError, RuntimeError, KeyError, TypeError:
                if grant.session_bound and attempt_facts == [True] and not status:
                    raise PermissionError("login_form_session_unavailable") from None
                if len(status) == 1 and 400 <= status[0] < 500:
                    failure = PermissionError("login_post_rejected")
                    object.__setattr__(failure, "post_status_code", status[0])
                    raise failure from None
                raise
        finally:
            exact = attempt_facts == [True] * login_attempts
            code = status[0] if len(status) == 1 else None
            outcome = (
                "accepted"
                if post_completed and code in {200, 302, 303}
                else "refused"
                if code is not None and 400 <= code < 500
                else "error"
            )
            _persist(
                _api(conversations.host.storage, case_id, conversations.host.logger),
                "login-post-" + secrets.token_hex(16) + ".json",
                {
                    "case_id": case_id,
                    "source_run_id": form["source"],
                    "source_sha256": form["source_sha256"],
                    "method": "POST",
                    "outcome": outcome,
                    "status_code": code,
                    "request_count": 1 if exact else None,
                    "request_count_exact": exact,
                },
            )
        if attempt_facts != [True] * login_attempts or post.get("status_code") not in {
            200,
            302,
            303,
        }:
            if post.get("status_code") is not None and 400 <= post["status_code"] < 500:
                failure = PermissionError("login_post_rejected")
                object.__setattr__(failure, "post_status_code", post["status_code"])
                raise failure
            raise PermissionError("login_post_not_confirmed")
        redirect = post.get("redirect_location")
        if redirect:
            try:
                validate_resource_locator(redirect)
            except ValueError:
                raise PermissionError("login_redirect_unapproved") from None
            if not read_only_resource(redirect):
                raise PermissionError("login_redirect_unapproved")
        observed = set(form.get("observed_paths", []))
        if redirect:
            observed.add(redirect)
            observed.add(urlsplit(redirect).path)

        def approved_identity_path(value):
            candidate = urlsplit(value).path
            if approval.get("trusted_case") is True:
                return redirect is not None and candidate == urlsplit(redirect).path
            return any(
                candidate == prefix or candidate.startswith(prefix.rstrip("/") + "/")
                for prefix in approval["identity_paths"]
            )

        if redirect and not approved_identity_path(redirect):
            raise PermissionError("login_redirect_unapproved")
        candidates = [item for item in observed if approved_identity_path(item)]
        if path and path not in candidates:
            raise PermissionError("login_identity_path_unapproved")
        if redirect and (not path or path == urlsplit(redirect).path):
            path = redirect
        elif not path:
            path = candidates[0] if len(candidates) == 1 else ""
        if not path:
            raise PermissionError("login_identity_source_required")
        anonymous = _capture_json(
            run_detection_provider(
                policy.transport,
                reauthorize=reauthorize_current,
                investigation={"relative_url": path, **limits},
                on_attempt=mark,
                allow_session_denied=True,
                capture_cookie_presence=True,
                use_active_session=False,
            )
        )
        authenticated = _capture_json(
            run_detection_provider(
                policy.transport,
                reauthorize=reauthorize_current,
                investigation={"relative_url": path, **limits},
                on_attempt=mark,
                authentication=cookie,
                authentication_kind="cookie",
                allow_session_denied=True,
                capture_cookie_presence=True,
                use_active_session=False,
            )
        )
        from beeagent_module.integrations.beescan.access_discovery import (
            observe,
            observed_login_form_diagnostic,
            observed_login_form_result,
            safe_link,
        )

        login_source_path = (
            source.get("facts", {}).get("request", {}).get("relative_url")
        )
        location = anonymous.get("redirect_location")
        login_redirect = (
            anonymous.get("status_code") in {301, 302, 303, 307, 308}
            and type(login_source_path) is str
            and type(location) is str
            and (destination := safe_link(policy.transport.origin, path, location))
            is not None
            and urlsplit(destination).path == login_source_path
        )
        principal = {"account_id": user_id, "role": "operator"}
        identity = None
        links = []
        if (
            authenticated.get("status_code") == 200
            and isinstance(authenticated.get("body"), str)
            and authenticated["body"].strip()
        ):
            authenticated_observation = {}
            identity, _, links = observe(
                authenticated["body"],
                authenticated.get("content_type"),
                policy.transport.origin,
                path,
                principal,
                diagnostic=authenticated_observation,
            )
        else:
            authenticated_observation = {}
        login_challenge = False
        anonymous_login_form_detected = False
        anonymous_login_form_structure_matches = False
        anonymous_login_form_action_matches = False
        anonymous_login_form_parse_result = "not_checked"
        anonymous_login_form_diagnostic = None
        anonymous_identity = None
        anonymous_identity_ambiguous = False
        anonymous_observation = {}
        if (
            anonymous.get("status_code") == 200
            and anonymous.get("content_type") in {"text/html", "application/xhtml+xml"}
            and isinstance(anonymous.get("body"), str)
        ):
            try:
                anonymous_identity, _, _ = observe(
                    anonymous["body"],
                    anonymous.get("content_type"),
                    policy.transport.origin,
                    path,
                    principal,
                    diagnostic=anonymous_observation,
                )
            except TypeError, ValueError:
                anonymous_identity_ambiguous = True
            try:
                forms, result = observed_login_form_result(anonymous["body"])
                anonymous_login_form_parse_result = result
                if result not in {"registered", "form_absent", "ambiguous"}:
                    anonymous_login_form_diagnostic = observed_login_form_diagnostic(
                        anonymous["body"],
                        policy.transport.origin,
                        path,
                        form["action"],
                        form["fields"],
                    )
                if result == "registered" and len(forms) == 1:
                    anonymous_login_form_detected = True
                    challenge = forms[0]
                    action = urlsplit(
                        urljoin(policy.transport.origin + path, challenge["action"])
                    )
                    anonymous_login_form_structure_matches = sorted(
                        (kind, name)
                        for kind, name, _ in challenge["fields"]
                        if kind in {"text", "email", "password"}
                    ) == sorted(
                        (kind, name)
                        for kind, name, _ in form["fields"]
                        if kind in {"text", "email", "password"}
                    )
                    anonymous_login_form_action_matches = (
                        action.scheme + "://" + action.netloc == form["origin"]
                        and action.path == form["action"]
                        and not action.query
                        and not action.fragment
                    )
                    login_challenge = (
                        anonymous_login_form_structure_matches
                        and anonymous_login_form_action_matches
                        and anonymous_identity is None
                        and not anonymous_identity_ambiguous
                    )
            except TypeError, ValueError:
                login_challenge = False
                anonymous_login_form_parse_result = "parse_error"
        sensitive = [password, cookie, cookie.partition("=")[2]] + [
            value for kind, _, value in form["fields"] if kind == "hidden"
        ]

        def diagnostic_path(value):
            if not value:
                return None
            result = urlsplit(value).path
            return (
                "[redacted]"
                if any(item and item in unquote(result) for item in sensitive)
                else result
            )

        anonymous_query_values = {
            value
            for _, value in parse_qsl(
                urlsplit(path).query, keep_blank_values=True, strict_parsing=False
            )
        }
        anonymous_identity_reflected_input = (
            anonymous_observation.get("expected_principal_matches") is True
            and user_id in anonymous_query_values
            and anonymous_observation.get("private_data_exposure_confirmed") is not True
        )
        anonymous_private_data_exposed = (
            anonymous_observation.get("private_data_exposure_confirmed") is True
        )
        anonymous_identity_visible = (
            anonymous_observation.get("identity_visible_in_response") is True
        )
        anonymous_identity_effective = anonymous_identity_visible and not (
            anonymous_identity_reflected_input and not anonymous_private_data_exposed
        )
        anonymous_cookie_sent = anonymous.get("cookie_sent")
        authenticated_cookie_sent = authenticated.get("cookie_sent")
        authenticated_request_path = authenticated.get("relative_url")
        anonymous_request_path = anonymous.get("relative_url")
        authenticated_identity_confirmed = (
            identity is not None
            and authenticated_observation.get("expected_principal_matches") is True
            and (
                identity[1] not in {"input[identity-field]", "dl[identity-field]"}
                or authenticated_observation.get("logout_cue_present") is True
            )
        )
        response_fingerprints = {
            "anonymous": _login_response_fingerprint(settings, anonymous, path),
            "authenticated": _login_response_fingerprint(settings, authenticated, path),
        }
        response_comparison = (
            "INCOMPLETE"
            if any(value is None for value in response_fingerprints.values())
            or anonymous_request_path != path
            or authenticated_request_path != path
            else "MATCH"
            if response_fingerprints["anonymous"]
            == response_fingerprints["authenticated"]
            else "DIFFERENT"
        )
        authenticated_session_proven = (
            authenticated_identity_confirmed
            and authenticated_cookie_sent is True
            and anonymous_cookie_sent is False
            and authenticated_request_path == path
            and anonymous_request_path == path
            and authenticated_observation.get("logout_cue_present") is True
            and (
                response_comparison == "DIFFERENT" or login_redirect or login_challenge
            )
        )
        verification_profile = _single_session_profile(
            settings,
            actor,
            policy.transport.origin,
            user_id,
            context.get("profile"),
        )
        anonymous_exposure_status = (
            "CONFIRMED"
            if anonymous_private_data_exposed
            else "UNCONFIRMED"
            if anonymous_observation.get("private_field_detected") is True
            else "NOT_OBSERVED"
        )

        session_check = {
            "case_id": case_id,
            "source_run_id": form["source"],
            "source_sha256": form["source_sha256"],
            "login_source_path": diagnostic_path(login_source_path),
            "anonymous_status_code": anonymous.get("status_code"),
            "anonymous_redirect_matches_login": login_redirect,
            "anonymous_login_form_detected": anonymous_login_form_detected,
            "anonymous_login_form_structure_matches": (
                anonymous_login_form_structure_matches
            ),
            "anonymous_login_form_action_matches": (
                anonymous_login_form_action_matches
            ),
            "anonymous_login_form_parse_result": (anonymous_login_form_parse_result),
            "anonymous_identity_confirmed": anonymous_identity_effective,
            "anonymous_private_field_detected": (
                anonymous_observation.get("private_field_detected") is True
            ),
            "anonymous_private_data_exposure_confirmed": (
                anonymous_private_data_exposed
            ),
            "anonymous_exposure_status": anonymous_exposure_status,
            "anonymous_identity_visible_in_response": anonymous_identity_visible,
            "authenticated_session_proven": authenticated_session_proven,
            "login_authentication_status": "CONFIRMED"
            if authenticated_session_proven
            else "UNCONFIRMED",
            "verification_authority_status": "AVAILABLE"
            if verification_profile is not None
            else "UNAVAILABLE",
            "anonymous_data_status": "EXPOSURE_CANDIDATE"
            if anonymous_private_data_exposed
            else "IDENTITY_REFLECTED"
            if anonymous_identity_reflected_input
            else "IDENTITY_VISIBLE"
            if anonymous_identity_visible
            else "NOT_OBSERVED",
            "anonymous_request": {
                "status_code": anonymous.get("status_code"),
                "request_path": diagnostic_path(anonymous_request_path),
                "cookie_sent": anonymous_cookie_sent,
                "authentication_sent": anonymous.get("authentication_sent"),
                "identity_marker_sources": anonymous_observation.get(
                    "identity_marker_sources", []
                ),
                "expected_principal_matches": anonymous_observation.get(
                    "expected_principal_matches", False
                ),
                "login_cue_present": anonymous_login_form_detected,
                "logout_cue_present": anonymous_observation.get(
                    "logout_cue_present", False
                ),
                "identity_visible_in_response": anonymous_identity_visible,
                "identity_reflected_input": anonymous_identity_reflected_input,
                "private_field_detected": anonymous_observation.get(
                    "private_field_detected", False
                ),
                "private_data_exposure_confirmed": anonymous_private_data_exposed,
                "private_data_observed": anonymous_private_data_exposed,
                "discovered_private_fields": anonymous_observation.get(
                    "discovered_private_fields", []
                ),
                "container_types": anonymous_observation.get("container_types", []),
                "private_field_owner_matches": anonymous_observation.get(
                    "private_field_owner_matches", False
                ),
                "response_fingerprint": response_fingerprints["anonymous"],
            },
            "authenticated_request": {
                "status_code": authenticated.get("status_code"),
                "request_path": diagnostic_path(authenticated_request_path),
                "cookie_sent": authenticated_cookie_sent,
                "authentication_sent": authenticated.get("authentication_sent"),
                "identity_marker_sources": authenticated_observation.get(
                    "identity_marker_sources", []
                ),
                "expected_principal_matches": authenticated_observation.get(
                    "expected_principal_matches", False
                ),
                "login_cue_present": False,
                "logout_cue_present": authenticated_observation.get(
                    "logout_cue_present", False
                ),
                "identity_visible_in_response": authenticated_observation.get(
                    "identity_visible_in_response", False
                ),
                "identity_reflected_input": False,
                "private_field_detected": authenticated_observation.get(
                    "private_field_detected", False
                ),
                "private_data_exposure_confirmed": authenticated_observation.get(
                    "private_data_exposure_confirmed", False
                ),
                "private_data_observed": authenticated_observation.get(
                    "private_data_exposure_confirmed", False
                ),
                "discovered_private_fields": authenticated_observation.get(
                    "discovered_private_fields", []
                ),
                "container_types": authenticated_observation.get("container_types", []),
                "private_field_owner_matches": authenticated_observation.get(
                    "private_field_owner_matches", False
                ),
                "response_fingerprint": response_fingerprints["authenticated"],
            },
            "response_comparison": response_comparison,
            "identity_path": diagnostic_path(path),
            "login_redirect_path": diagnostic_path(redirect),
            "anonymous_page_type": (
                "login_challenge"
                if login_challenge
                else "login_redirect"
                if login_redirect
                else "unrecognized_200"
                if anonymous.get("status_code") == 200
                else "unconfirmed"
            ),
            "login_post_status_code": code,
            "request_count": len(attempt_facts),
            "authenticated_status_code": authenticated.get("status_code"),
            "authenticated_body_present": (
                isinstance(authenticated.get("body"), str)
                and bool(authenticated["body"].strip())
            ),
            "authenticated_identity_confirmed": authenticated_identity_confirmed,
            "request_count_verified": (
                attempt_facts == [True] * (login_attempts + 2)
                and (not grant.session_bound or login_form_refresh is not None)
            ),
            "authenticated_session_status": "CONFIRMED"
            if authenticated_session_proven
            else "UNCONFIRMED",
        }
        if login_form_refresh is not None:
            session_check["login_form_refresh"] = login_form_refresh
        restriction_confirmed = (
            anonymous.get("status_code") in {401, 403}
            or login_redirect
            or login_challenge
        )
        session_check["anonymous_access_restriction"] = (
            "IDENTITY_OBSERVED"
            if anonymous_private_data_exposed
            else "AMBIGUOUS"
            if anonymous_identity_ambiguous
            else "CONFIRMED"
            if restriction_confirmed
            else "UNVERIFIED"
        )
        if anonymous_login_form_diagnostic is not None:
            session_check["anonymous_login_form_diagnostic"] = (
                anonymous_login_form_diagnostic
            )
        if not session_check["request_count_verified"]:
            session_check["reason"] = "request_count_unverified"
        elif authenticated.get("status_code") != 200:
            session_check["reason"] = "authenticated_status_unconfirmed"
        elif not session_check["authenticated_body_present"]:
            session_check["reason"] = "authenticated_body_missing"
        elif not authenticated_identity_confirmed:
            session_check["reason"] = "authenticated_principal_unconfirmed"
        elif not authenticated_session_proven:
            session_check["reason"] = "authenticated_session_unproven"
        elif not restriction_confirmed and anonymous.get("status_code") != 200:
            session_check["reason"] = "anonymous_response_unconfirmed"
        if "reason" in session_check:
            artifact = _persist_login_session_diagnostic(
                conversations, settings, case_id, form, session_check
            )
            failure = PermissionError("login_session_unconfirmed")
            object.__setattr__(failure, "session_reason", session_check["reason"])
            object.__setattr__(
                failure,
                "session_diagnostic",
                {
                    "artifact": artifact.name,
                    "source_run_id": form["source"],
                    "source_sha256": form["source_sha256"],
                },
            )
            raise failure
        session_check.setdefault(
            "reason",
            "anonymous_access_restriction_confirmed"
            if restriction_confirmed
            else "anonymous_access_unconfirmed",
        )
        continued = []
        for link in links:
            if len(attempt_facts) >= min(
                approval["request_budget"], config["adaptive"]["max_requests"]
            ):
                break
            relative = urlsplit(link)
            if (
                relative.scheme
                or relative.netloc
                or relative.query
                or relative.fragment
            ):
                continue
            try:
                validate_resource_locator(relative.path)
            except ValueError:
                continue
            if (
                relative.path == path
                or not relative.path.startswith("/")
                or not read_only_resource(relative.path)
            ):
                continue
            response = _capture_json(
                run_detection_provider(
                    policy.transport,
                    reauthorize=reauthorize_current,
                    investigation={"relative_url": relative.path, **limits},
                    on_attempt=mark,
                    authentication=cookie,
                    authentication_kind="cookie",
                    allow_session_denied=True,
                    use_active_session=False,
                )
            )
            if response.get("status_code") == 200:
                continued.append(relative.path)
            break
    finally:
        egress.close()
    if len(attempt_facts) not in {3, 4} or any(
        item is not True for item in attempt_facts
    ):
        raise PermissionError("login_request_count_unverified")
    if not egress.evidence["cleanup_verified"]:
        raise PermissionError("login_cleanup_unverified")
    session_check["cleanup_verified"] = True
    diagnostic_artifact = _persist_login_session_diagnostic(
        conversations, settings, case_id, form, session_check
    )
    diagnostic_pointer = {
        "artifact": diagnostic_artifact.name,
        "source_run_id": form["source"],
        "source_sha256": form["source_sha256"],
    }
    conversations.login_forms.pop(case_id, None)
    new_context = {**context, "principal": user_id}
    if approval.get("trusted_case") is True:
        new_context["trusted_login"] = {
            "case_id": case_id,
            "operator_id": actor["user_id"],
            "origin": context["target"],
            "form_action": form["action"],
            "form_source_sha256": form["source_sha256"],
        }
    if automatic:
        profile_id = _single_session_profile(
            settings,
            actor,
            context["target"],
            user_id,
            context.get("profile"),
        )
        if profile_id is None and (
            "engagement_grant" in approval or approval.get("trusted_case") is True
        ):
            from beeagent_module.integrations.beescan.access_control import (
                register_engagement_profile,
            )

            grant_config = approval.get("engagement_grant")
            profile_id = (
                "engagement_" + grant_config["grant_id"] + "_" + secrets.token_hex(16)
                if grant_config is not None
                else "trusted_" + secrets.token_hex(24)
            )
            expires_at = (
                grant_config["expires_at"]
                if grant_config is not None
                else (
                    datetime.now(UTC)
                    + timedelta(seconds=config["timeout_seconds"] * 2 + 15)
                ).isoformat()
            )
            profile = {
                "kind": "single_session",
                "profile_id": profile_id,
                "origin": context["target"],
                "operator_ids": [actor["user_id"]],
                "valid_from": datetime.now(UTC).isoformat(),
                "expires_at": expires_at,
                "authorization_reference": approval["authorization_reference"],
                "verification_authorization_reference": approval[
                    "verification_authorization_reference"
                ],
                "principal_id": user_id,
                "request_budget": 1,
                "verification_request_budget": (
                    grant_config["verification_request_budget"]
                    if grant_config is not None
                    else 3
                ),
                "seconds": grant_config["seconds"]
                if grant_config is not None
                else config["timeout_seconds"],
                "read_only": True,
                "local_lab": grant_config["local_lab"]
                if grant_config is not None
                else private_lab,
            }
            register_engagement_profile(profile)
        if profile_id is not None:
            new_context["profile"] = profile_id
    conversations.append(state, "context", new_context, payload["nonce"], actor)
    conversations.session(
        state,
        {
            "case_id": case_id,
            "revision": str(state["revision"]),
            "nonce": conversations.nonce(actor, case_id, state["revision"]),
            "kind": "cookie",
            "secret": cookie,
        },
        actor,
    )
    original_task = next(
        (
            item["text"]
            for item in reversed(state["messages"])
            if item.get("type") == "investigation_request"
        ),
        "Discover the approved target",
    )
    conversations.investigate(
        state,
        {
            "case_id": case_id,
            "revision": str(state["revision"]),
            "nonce": conversations.nonce(actor, case_id, state["revision"]),
            "task": original_task,
            "mode": state["context"].get("mode", "standard"),
        },
        actor,
        conversational=True,
    )
    return diagnostic_pointer
