import hmac
import json
import re
import secrets
import time
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from urllib.parse import urlencode, urlsplit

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
    path, settings, case_id, source_run_id, source_sha256
):
    from beeagent_module.integrations.beescan.web import _sign

    record = json.loads(path.read_text())
    if set(record) != {"diagnostic", "signature"}:
        raise PermissionError("login_diagnostic_invalid")
    diagnostic = record["diagnostic"]
    if (
        type(diagnostic) is not dict
        or not hmac.compare_digest(
            _sign(settings, diagnostic), str(record["signature"])
        )
        or diagnostic.get("case_id") != case_id
        or diagnostic.get("source_run_id") != source_run_id
        or diagnostic.get("source_sha256") != source_sha256
    ):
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
            # Includes the bound anonymous/authenticated identity GETs;
            # the POST itself is independently required to occur once.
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
    return _execute_login(conversations, state, payload, actor, automatic=False)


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


def _single_session_profile(settings, actor, origin, principal_id):
    from beeagent_module.integrations.beescan.access_control import (
        profiles,
        select_profile,
    )

    matches = []
    for profile_id, profile in profiles(settings).items():
        if (
            profile.get("kind") != "single_session"
            or profile.get("principal_id") != principal_id
            or "verification_authorization_reference" not in profile
        ):
            continue
        try:
            select_profile(settings, profile_id, actor, origin)
        except PermissionError:
            continue
        matches.append(profile_id)
    return matches[0] if len(matches) == 1 else None


def _execute_login(conversations, state, payload, actor, *, automatic):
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

    if type(path) is not str or path and (not path.startswith("/") or "?" in path):
        raise ValueError("invalid_login_identity_path")
    if path:
        validate_resource_locator(path)
        if not read_only_resource(path):
            raise ValueError("invalid_login_identity_path")
    if any(item["run_id"] in conversations.running for item in state["runs"]):
        raise PermissionError("conversation_investigation_active")
    form = conversations.login_forms.get(case_id)
    if not form or form["expires"] <= time.monotonic():
        raise PermissionError("login_form_expired")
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
                )
                post = _capture_json(post_raw)
                post_completed = True
            except OSError, ValueError, RuntimeError, KeyError, TypeError:
                if grant.session_bound and attempt_facts == [True] and not status:
                    raise PermissionError("login_form_session_unavailable") from None
                if len(status) == 1 and 400 <= status[0] < 500:
                    raise PermissionError("login_post_not_confirmed") from None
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
            )
        )
        from beeagent_module.integrations.beescan.access_discovery import safe_link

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
        session_check = {
            "case_id": case_id,
            "source_run_id": form["source"],
            "source_sha256": form["source_sha256"],
            "anonymous_status_code": anonymous.get("status_code"),
            "anonymous_redirect_matches_login": login_redirect,
            "authenticated_status_code": authenticated.get("status_code"),
            "authenticated_body_present": (
                isinstance(authenticated.get("body"), str)
                and bool(authenticated["body"].strip())
            ),
            "request_count_verified": (attempt_facts == [True] * (login_attempts + 2)),
        }
        if not session_check["request_count_verified"]:
            session_check["reason"] = "request_count_unverified"
        elif anonymous.get("status_code") not in {401, 403} and not login_redirect:
            session_check["reason"] = "anonymous_access_unconfirmed"
        elif authenticated.get("status_code") != 200:
            session_check["reason"] = "authenticated_status_unconfirmed"
        elif not session_check["authenticated_body_present"]:
            session_check["reason"] = "authenticated_body_missing"
        if "reason" in session_check:
            _persist_login_session_diagnostic(
                conversations, settings, case_id, form, session_check
            )
            raise PermissionError("login_session_unconfirmed")
        from beeagent_module.integrations.beescan.access_discovery import observe

        identity, _, links = observe(
            authenticated["body"],
            authenticated.get("content_type"),
            policy.transport.origin,
            path,
            {"account_id": user_id, "role": "operator"},
        )
        if identity is None:
            raise PermissionError("login_principal_unconfirmed")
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
            settings, actor, context["target"], user_id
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
            "mode": "standard",
            "confirmation": "INVESTIGATE",
        },
        actor,
    )
