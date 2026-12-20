import base64
import binascii
import fcntl
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import stat
import time
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime
from ipaddress import ip_address
from itertools import islice
from types import SimpleNamespace
from urllib.parse import urlsplit

from beeagent_module.integrations.beescan.case_state import digest, load_case
from beeagent_module.integrations.beescan.detection import _persist
from beeagent_module.integrations.beescan.investigation import (
    InvestigationPolicy,
    execute_investigation,
    validate_task,
)
from beeagent_module.integrations.beescan.review_source import (
    AssessmentSnapshot,
    open_child,
    open_directory,
)

PROFILES = {
    "quick": {"max_steps": 2, "max_requests": 2, "max_depth": 1},
    "standard": {"max_steps": 8, "max_requests": 10, "max_depth": 3},
    "deep": {"max_steps": 16, "max_requests": 20, "max_depth": 4},
}
_SEAL = object()
_TASK_CREDENTIAL = re.compile(
    r"(?i)\b(?:credentials?|password|login)[ \t]*(?:are|is|:|=)?[ \t]*"
    r"[A-Za-z0-9._-]{1,128}:[^\s]{1,256}"
)


def record_failure(storage, logger, run_id, error, phase):
    from beeagent_module.integrations.beescan.assessment import _write_report
    from beeagent_module.integrations.beescan.dast import _api
    from beeagent_module.integrations.beescan.progress import failure_reason

    category = next(
        (
            name
            for kind, name in (
                (TimeoutError, "deadline"),
                (PermissionError, "authorization"),
                (OSError, "storage"),
                (ValueError, "validation"),
                (RuntimeError, "runtime"),
            )
            if isinstance(error, kind)
        ),
        "unexpected",
    )
    logger.error(
        "BeeScan Web failure: run_id=%s category=%s phase=%s",
        run_id,
        category,
        phase,
    )
    try:
        lines = [
            f"{datetime.now(UTC).isoformat()} run_id={run_id} "
            f"category={category} phase={phase} reason={failure_reason(error)}",
            "Traceback (frames only; exception values and source omitted):",
        ]
        for frame, line in islice(traceback.walk_tb(error.__traceback__), 32):
            filename = os.path.basename(frame.f_code.co_filename)
            filename = re.sub(r"[^a-zA-Z0-9_.-]", "_", filename)[:96]
            function = re.sub(r"[^a-zA-Z0-9_]", "_", frame.f_code.co_name)[:96]
            lines.append(f"  {filename}:{line} in {function}")
        snapshot = AssessmentSnapshot(storage)
        try:
            previous = snapshot.read(run_id, "web_failure.log").decode("utf-8")
        except FileNotFoundError:
            previous = ""
        _write_report(
            _api(storage, run_id, logger),
            "web_failure.log",
            previous[-32768:] + "\n".join(lines) + "\n",
        )
    except Exception:
        logger.error("BeeScan Web diagnostic unavailable: run_id=%s", run_id)


def validate_web_settings(settings):
    config = settings.get("beescan", {}).get("investigation", {})
    if "web" not in config:
        return
    web = config["web"]
    principals = settings.get("web", {}).get("auth", {}).get("principals", [])
    if type(principals) is not list or any(
        type(item) is not dict or type(item.get("id")) is not str for item in principals
    ):
        raise RuntimeError("Invalid Web principals")
    ids = {item["id"] for item in principals}
    if (
        type(web) is not dict
        or set(web) != {"enabled", "principal_ids"}
        or type(web["enabled"]) is not bool
        or type(web["principal_ids"]) is not list
        or any(
            type(value) is not str or value not in ids for value in web["principal_ids"]
        )
        or len(set(web["principal_ids"])) != len(web["principal_ids"])
        or web["enabled"]
        and (
            not web["principal_ids"]
            or settings.get("web", {}).get("auth", {}).get("enabled") is not True
            or config.get("enabled") is not True
            or config.get("approval") is None
            and "target_policy" not in settings.get("beescan", {})
            or not config.get("adaptive", {}).get("max_depth")
        )
    ):
        raise RuntimeError("Invalid beescan.investigation.web settings")
    if "target_policy" in settings.get("beescan", {}):
        from beeagent_module.integrations.beescan.policy import target_exclusions

        target_exclusions(settings)


def principal(settings, actor, *, execute=False):
    if settings.get("web", {}).get("auth", {}).get("enabled") is not True:
        raise PermissionError("web_auth_required")
    if type(actor) is not dict:
        raise PermissionError("web_principal_required")
    records = settings["web"]["auth"]["principals"]
    record = next((p for p in records if p["id"] == actor.get("user_id")), None)
    if record is None or record["role"] != actor.get("role"):
        raise PermissionError("web_principal_changed")
    scopes = set(record["scopes"])
    wildcard = record["role"] == "admin" and scopes == {"*"}
    if not wildcard and "beescan" not in scopes:
        raise PermissionError("beescan_scope_required")
    if execute and (
        record["role"] not in {"operator", "admin"}
        or not wildcard
        and "beescan.investigate" not in scopes
    ):
        raise PermissionError("beescan_execution_required")
    return record["id"]


def require_web_execution_authority(settings, actor):
    actor_id = principal(settings, actor, execute=True)
    config = settings["beescan"]["investigation"]
    web = config.get("web", {})
    if (
        web.get("enabled") is not True
        or actor_id not in web.get("principal_ids", [])
        or config.get("enabled") is not True
        or not any(
            p.get("id") == "beescan" and p.get("enabled") is True
            for p in settings.get("modules", {}).get("registry", [])
        )
    ):
        raise PermissionError("web_investigation_not_approved")


def _key(settings):
    name = settings["web"]["auth"]["session_secret_env"]
    key = os.getenv(name, "")
    if not key:
        raise PermissionError("web_signing_key_unavailable")
    return hmac.digest(key.encode(), b"beeagent-beescan-web-v1", "sha256")


def _sign(settings, value):
    return hmac.digest(_key(settings), digest(value).encode(), "sha256").hex()


def _read_owned(storage, settings, run_id, actor):
    record = AssessmentSnapshot(storage).json(run_id, "web_owner.json")
    if set(record) != {"binding", "signature"}:
        raise PermissionError("web_ownership_invalid")
    binding = record["binding"]
    if (
        type(binding) is not dict
        or not hmac.compare_digest(_sign(settings, binding), str(record["signature"]))
        or binding.get("run_id") != run_id
        or binding.get("principal_id") != principal(settings, actor)
    ):
        raise PermissionError("web_ownership_refused")
    return binding


def _literal_target(target):
    try:
        ip_address(urlsplit(target).hostname)
    except ValueError:
        return False
    return True


class _WebInvocation:
    def __init__(
        self, service, actor, task, mode, run_id, case_id, seal, profile_id=""
    ):
        self.service = service
        self.actor = dict(actor)
        self.task = task
        self.mode = mode
        self.run_id = run_id
        self.case_id = case_id
        self.seal = seal
        self.settings = deepcopy(service.reload_settings())
        self.profile_id = profile_id
        self.profile = None
        self.credential_bindings = None
        if profile_id:
            from beeagent_module.integrations.beescan.access_control import (
                profiles,
                select_administrative_profile,
                select_profile,
            )

            if (
                profiles(self.settings).get(profile_id, {}).get("kind")
                == "single_session"
            ):
                self.profile, values = select_profile(
                    self.settings, profile_id, self.actor, task.target
                )
            elif "principals" not in profiles(self.settings).get(profile_id, {}):
                self.profile = select_administrative_profile(
                    self.settings, profile_id, self.actor, task.target
                )
                values = []
            else:
                self.profile, values = select_profile(
                    self.settings, profile_id, self.actor, task.target
                )
            if mode == "quick" and not self.profile.get("discovery"):
                raise PermissionError("test_profile_requires_standard_mode")
            limits = self.settings["beescan"]["investigation"]["adaptive"]
            if not self.profile.get("discovery") and (
                min(limits["max_requests"], PROFILES[mode]["max_requests"]) < 8
                or min(limits["max_steps"], PROFILES[mode]["max_steps"]) < 8
            ):
                raise PermissionError("test_profile_budget_insufficient")
            self.credential_bindings = [
                hmac.digest(_key(self.settings), value.encode(), "sha256").hex()
                for value in values
            ]
        self.created_at = datetime.now(UTC).isoformat()
        self._verify_authority()
        self.dynamic = "target_policy" in self.settings["beescan"]
        if self.profile and self.profile["local_lab"]:
            config = self.settings["beescan"]["investigation"]
            if config.get("local_lab_enabled") is not True:
                raise PermissionError("local_lab_not_approved")
            self.dynamic = False
        if self.dynamic:
            from beeagent_module.integrations.beescan.policy import web_execution_policy

            bound = None
            if case_id != run_id:
                owned = _read_owned(service.storage, self.settings, case_id, self.actor)
                bound = owned.get("destination_ip")
                if bound is None:
                    state, snapshot = load_case(service.storage, case_id)
                    bound = state.get("discovery", state).get("connected_ip")
                    snapshot.verify()
            conversation = service.conversations.pending.get(run_id)
            authority_case = conversation[0] if conversation else case_id
            self.policy = web_execution_policy(
                self.settings, task.target, authority_case, connected_ip=bound
            )
        else:
            self.policy = InvestigationPolicy.from_config(
                self.settings["beescan"]["investigation"]["approval"]
            )
        self.verify()

    def _verify_authority(self):
        if self.seal is not _SEAL or self.service.reload_settings() != self.settings:
            raise PermissionError("web_authority_changed")
        require_web_execution_authority(self.settings, self.actor)

    def verify(self, policy=None, *, resolve=False, on_resolution=None):
        resolution_verified = False
        self._verify_authority()
        if self.profile_id:
            from beeagent_module.integrations.beescan.access_control import (
                profiles,
                select_administrative_profile,
                select_profile,
            )

            settings = self.service.reload_settings()
            if (
                profiles(settings).get(self.profile_id, {}).get("kind")
                == "single_session"
            ):
                profile, values = select_profile(
                    settings, self.profile_id, self.actor, self.task.target
                )
            elif "principals" not in profiles(settings).get(self.profile_id, {}):
                profile = select_administrative_profile(
                    settings, self.profile_id, self.actor, self.task.target
                )
                values = []
            else:
                profile, values = select_profile(
                    settings, self.profile_id, self.actor, self.task.target
                )
            if profile != self.profile or self.credential_bindings != [
                hmac.digest(_key(self.settings), value.encode(), "sha256").hex()
                for value in values
            ]:
                raise PermissionError("test_principal_authority_changed")
            if profile["local_lab"] and not self.policy.transport.allow_private_lab:
                raise PermissionError("local_lab_not_approved")
            if resolve and profile["local_lab"]:
                from beeagent_module.integrations.beescan.http_runner import (
                    resolve_addresses,
                )

                addresses = (
                    resolve_addresses(self.task.target)
                    if on_resolution is None or _literal_target(self.task.target)
                    else resolve_addresses(
                        self.task.target, on_resolution=on_resolution
                    )
                )
                if self.policy.transport.connected_ip not in addresses:
                    raise PermissionError("dns_changed")
                if "target_policy" in self.settings["beescan"]:
                    from beeagent_module.integrations.beescan.policy import (
                        check_target_exclusions,
                    )

                    check_target_exclusions(
                        self.settings, self.task.target, addresses=addresses
                    )
                resolution_verified = True
        if policy is not None and policy != self.policy:
            raise PermissionError("web_investigation_not_approved")
        self.policy.authorize(self.task.target, at=datetime.now(UTC))
        if self.dynamic and resolve:
            from beeagent_module.integrations.beescan.policy import check_web_target

            check_web_target(
                self.settings,
                self.task.target,
                connected_ip=self.policy.transport.connected_ip,
                on_resolution=on_resolution,
            )
            resolution_verified = True
        return resolution_verified

    def effective_settings(self):
        self.verify()
        result = deepcopy(self.settings)
        if self.dynamic:
            from beeagent_module.integrations.beescan.dast import _plain

            config = result["beescan"]["investigation"]
            config["approval"] = _plain(self.policy)
            active = result["beescan"].get("dast", {})
            if active.get("enabled") is True and self.task.target.startswith("https:"):
                active["approval"] = {
                    "transport": _plain(self.policy)["transport"],
                    "approved": True,
                    "method": "active_dast",
                    "entries": [],
                    "entry_selection": "authenticated_discovery",
                    "max_candidates": 1,
                    "profile": "traversal-nonrecursive-v1",
                    "request_budget": 10,
                    "seconds": min(55, max(10, config["timeout_seconds"])),
                }
                if "allowed_profiles" in active:
                    active["approval"]["allowed_profiles"] = active["allowed_profiles"]
        limits = result["beescan"]["investigation"]["adaptive"]
        for key, maximum in PROFILES[self.mode].items():
            limits[key] = min(limits[key], maximum)
        conversation = getattr(
            self, "conversation_binding", None
        ) or self.service.conversations.pending.get(self.run_id)
        if conversation and any(
            kind in conversation[1] for kind in ("bearer", "cookie")
        ):
            result["beescan"].get("dast", {})["enabled"] = False
        return result

    def provenance(self):
        return {
            "authority_source": "authenticated_web_principal",
            "principal_id": self.actor["user_id"],
            "third_party_authorization_verified": False,
            "origin": self.policy.transport.origin,
            "scope_id": self.policy.transport.scope_id,
            "mode": self.mode,
        }

    def bind(self, api, run_id):
        self.verify()
        binding = {
            "run_id": run_id,
            "case_id": self.case_id,
            "principal_id": self.actor["user_id"],
            "task_sha256": digest(self.task.task),
            "target": self.task.target,
            "mode": self.mode,
            "authority_sha256": digest(self.settings["beescan"]),
        }
        conversation = getattr(
            self, "conversation_binding", None
        ) or self.service.conversations.pending.get(self.run_id)
        if conversation:
            binding["parent_case_id"] = conversation[0]
            binding["context_sha256"] = digest(
                {"context": conversation[1], "attachments": conversation[3]}
            )
            trusted = conversation[1].get("trusted_login")
            if trusted is not None:
                if (
                    type(trusted) is not dict
                    or trusted.get("case_id") != conversation[0]
                    or trusted.get("operator_id") != self.actor["user_id"]
                    or trusted.get("origin") != self.policy.transport.origin
                    or type(trusted.get("form_action")) is not str
                    or type(trusted.get("form_source_sha256")) is not str
                ):
                    raise PermissionError("trusted_login_binding_changed")
                binding["operator_declared"] = trusted
            if self.case_id != run_id:
                binding["resumed_case_id"] = self.case_id
        if self.profile_id:
            binding["test_profile_id"] = self.profile_id
            binding["credential_bindings"] = self.credential_bindings
        if self.dynamic:
            binding["destination_ip"] = self.policy.transport.connected_ip
        path = api.artifact_dir() / "web_owner.json"
        if path.exists():
            old = _read_owned(self.service.storage, self.settings, run_id, self.actor)
            if "parent_case_id" in old:
                binding["parent_case_id"] = old["parent_case_id"]
                binding["context_sha256"] = old["context_sha256"]
            if "created_at" in old:
                binding["created_at"] = old["created_at"]
            if "destination_ip" not in old:
                binding.pop("destination_ip", None)
            if old != binding:
                raise PermissionError("web_binding_changed")
        else:
            binding["created_at"] = self.created_at
            _persist(
                api,
                "web_owner.json",
                {"binding": binding, "signature": _sign(self.settings, binding)},
            )

    def observe_execution(self, run_id, kind, status, **identity):
        if not getattr(self, "conversation_binding", None):
            return
        from beeagent_module.integrations.beescan.dast import _api
        from beeagent_module.integrations.beescan.executions import publish_lifecycle

        try:
            api = _api(self.service.storage, self.run_id, self.service.logger)
            publish_lifecycle(
                api,
                self.settings,
                self.run_id,
                status,
                execution={"run_id": run_id, "kind": kind, **identity},
            )
        except OSError, ValueError:
            self.service.logger.warning(
                "Web execution lifecycle unavailable: run_id=%s", self.run_id
            )


class WebInvestigations:
    def __init__(self, storage, settings, reload_settings):
        self.storage = storage
        self.settings = settings
        self.reload_settings = reload_settings
        self.executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="beescan-web"
        )
        self.logger = logging.getLogger(__name__)
        from beeagent_module.integrations.beescan.conversation import Conversations

        self.conversations = Conversations(self)

    def nonce(self, actor):
        actor_id = principal(self.settings, actor)
        value = f"{int(time.time())}.{secrets.token_hex(16)}"
        return value + "." + _sign(self.settings, [actor_id, value])

    def _run_id(self, actor, nonce):
        if type(nonce) is not str or not re.fullmatch(
            r"[0-9]{10}\.[0-9a-f]{32}\.[0-9a-f]{64}", nonce
        ):
            raise ValueError("invalid_web_nonce")
        timestamp, random, signature = nonce.split(".")
        if not 0 <= time.time() - int(timestamp) <= 600 or not hmac.compare_digest(
            signature,
            _sign(self.settings, [actor["user_id"], timestamp + "." + random]),
        ):
            raise PermissionError("web_nonce_refused")
        return "web-" + hashlib.sha256(nonce.encode()).hexdigest()[:48]

    def start(self, action, payload, actor):
        current = self.reload_settings()
        principal(current, actor, execute=True)
        expected = {"target", "task", "mode", "nonce"}
        if type(payload) is dict and "test_profile_id" in payload:
            expected.add("test_profile_id")
        if action == "beescan_resume":
            expected.add("case_id")
        if (
            action not in {"beescan_start", "beescan_resume"}
            or type(payload) is not dict
            or set(payload) != expected
            or type(payload["mode"]) is not str
            or payload["mode"] not in PROFILES
            or "test_profile_id" in payload
            and type(payload["test_profile_id"]) is not str
        ):
            raise ValueError("invalid_web_action")
        if type(payload["task"]) is str and (
            self.conversations.redact(payload["task"], actor) != payload["task"]
            or _TASK_CREDENTIAL.search(payload["task"])
        ):
            raise ValueError("secret_in_web_objective")
        task = validate_task(
            {key: payload[key] for key in ("target", "task")},
            current["beescan"]["investigation"],
        )
        if (
            not payload.get("test_profile_id")
            and re.search(r"\b(?:bola|idor)\b", task.task, re.IGNORECASE)
            and re.search(
                r"\b(?:two|2)\s+(?:test\s+)?(?:accounts?|users?|principals?)\b",
                task.task,
                re.IGNORECASE,
            )
        ):
            raise PermissionError("test_principal_selection_required")
        if "target_policy" in current["beescan"]:
            from beescan.domain.locators import canonical_locator
            from beescan.domain.models import TargetKind

            from beeagent_module.integrations.beescan.investigation import (
                InvestigationTask,
            )

            task = InvestigationTask(
                canonical_locator(TargetKind.URL, task.target), task.task
            )
        run_id = self._run_id(actor, payload["nonce"])
        case_id = payload.get("case_id", run_id)
        try:
            invocation = _WebInvocation(
                self,
                actor,
                task,
                payload["mode"],
                run_id,
                case_id,
                _SEAL,
                payload.get("test_profile_id", ""),
            )
            from beeagent_module.integrations.beescan.dast import _current, is_dast_task

            if not invocation.profile_id and is_dast_task(task.task):
                if invocation.dynamic and not task.target.startswith("https:"):
                    raise PermissionError("web_dast_profile_unsupported")
                active = _current(
                    invocation.effective_settings(), web_invocation=invocation
                )
                active.authorize(invocation, at=datetime.now(UTC))
                if (
                    active.entry_selection != "authenticated_discovery"
                    or active.profile
                    in {
                        "traversal-nonrecursive-v1",
                        "traversal-start-prefix-v1",
                    }
                    and payload["mode"] == "quick"
                ):
                    raise PermissionError("web_dast_profile_unsupported")
        except PermissionError as error:
            if str(error) in {
                "no_approved_verification_profile",
                "ambiguous_verification_profile",
            }:
                return self._refuse(
                    current, actor, task, payload["mode"], run_id, str(error)
                )
            if "target_policy" not in current["beescan"] or str(error) not in {
                "target_excluded",
                "internal_destination_denied",
                "dns_changed",
                "dns_unverified",
                "web_dast_profile_unsupported",
                "active_dast_not_approved",
            }:
                raise
            return self._refuse(
                current, actor, task, payload["mode"], run_id, str(error)
            )
        prior = None
        reused = None
        if action == "beescan_resume":
            prior = _read_owned(self.storage, current, case_id, actor)
            if (
                prior.get("test_profile_id", "") != invocation.profile_id
                or prior.get("credential_bindings") != invocation.credential_bindings
            ):
                raise PermissionError("web_resume_test_principals_changed")
            if any(
                prior[key] != value
                for key, value in {
                    "task_sha256": digest(task.task),
                    "target": task.target,
                    "authority_sha256": digest(current["beescan"]),
                }.items()
            ):
                raise PermissionError("web_resume_identity_changed")
            state, snapshot = load_case(self.storage, case_id)
            receipt = snapshot.json(case_id, "web_receipt.json")
            if receipt != self._receipt(snapshot, current, case_id=case_id):
                raise PermissionError("web_checkpoint_changed")
            snapshot.verify()
            if state["pending"]:
                raise PermissionError("web_checkpoint_pending")
            if state["schema_version"] in {5, 6} and state["profile_sha256"] != digest(
                invocation.profile
            ):
                raise PermissionError("web_resume_test_profile_changed")
            if state.get("discovery", state).get("terminal") is True:
                discovery = state.get("discovery", state)
                reused = {
                    "case_id": case_id,
                    "run_id": discovery["segments"][-1],
                    "status": state["status"],
                    "reused": True,
                }
        self.storage.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = open_directory(self.storage)
        try:
            try:
                os.mkdir("runs", mode=0o700, dir_fd=descriptor)
            except FileExistsError:
                pass
            runs = open_child(descriptor, "runs")
        finally:
            os.close(descriptor)
        try:
            fcntl.flock(runs, fcntl.LOCK_EX | fcntl.LOCK_NB)
            invocation.verify()
            os.mkdir(run_id, mode=0o700, dir_fd=runs)
            from beeagent_module.integrations.beescan.dast import _api

            api = _api(self.storage, run_id, self.logger)
            invocation.bind(api, run_id)
            if run_id in self.conversations.pending:
                from beeagent_module.integrations.beescan.executions import (
                    _signed_lifecycle,
                    publish_lifecycle,
                )

                publish_lifecycle(api, current, run_id, "QUEUED")
                lifecycle = _signed_lifecycle(
                    AssessmentSnapshot(self.storage).json(run_id, "web_execution.json"),
                    run_id,
                    current,
                )
                if lifecycle.get("status") != "QUEUED":
                    raise PermissionError("web_lifecycle_publication_failed")
            if prior is None:
                intake = {
                    "case_id": case_id,
                    "target": task.target,
                    "task": task.task,
                    "mode": payload["mode"],
                }
                if invocation.profile_id:
                    intake["test_profile_id"] = invocation.profile_id
                _persist(
                    api,
                    "web_intake.json",
                    {
                        "intake": intake,
                        "signature": _sign(current, intake),
                    },
                )
            _persist(
                api,
                "investigation_status.json",
                {
                    "run_id": run_id,
                    "case_id": case_id,
                    "status": reused["status"] if reused else "QUEUED",
                    "complete": bool(
                        reused
                        and reused["status"] in {"MATCH", "CANDIDATE", "NO_MATCH"}
                    ),
                    "request_count": 0,
                    "reason": (
                        "authenticated_case_reused" if reused else "execution_pending"
                    ),
                },
            )
            descriptor = open_directory(api.artifact_dir())
            try:
                os.fsync(descriptor)
                os.fsync(runs)
            finally:
                os.close(descriptor)
            if reused:
                os.close(runs)
                return reused
            self.executor.submit(self._execute, invocation, prior, runs)
        except BaseException:
            os.close(runs)
            raise
        return {"case_id": case_id, "run_id": run_id, "status": "QUEUED"}

    def _refuse(self, settings, actor, task, mode, run_id, reason):
        from beeagent_module.integrations.beescan.dast import _api

        principal_id = principal(settings, actor, execute=True)
        if self.reload_settings() != settings:
            raise PermissionError("web_authority_changed")
        self.storage.mkdir(mode=0o700, parents=True, exist_ok=True)
        root = open_directory(self.storage)
        try:
            try:
                os.mkdir("runs", 0o700, dir_fd=root)
            except FileExistsError:
                pass
            runs = open_child(root, "runs")
        finally:
            os.close(root)
        try:
            fcntl.flock(runs, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.mkdir(run_id, 0o700, dir_fd=runs)
            api = _api(self.storage, run_id, self.logger)
            binding = {
                "run_id": run_id,
                "case_id": run_id,
                "created_at": datetime.now(UTC).isoformat(),
                "principal_id": principal_id,
                "task_sha256": digest(task.task),
                "target": task.target,
                "mode": mode,
                "authority_sha256": digest(settings["beescan"]),
            }
            conversation = self.conversations.pending.get(run_id)
            if conversation:
                binding["parent_case_id"] = conversation[0]
                binding["context_sha256"] = digest(
                    {"context": conversation[1], "attachments": conversation[3]}
                )
            intake = {
                "case_id": run_id,
                "target": task.target,
                "task": task.task,
                "mode": mode,
            }
            _persist(
                api,
                "web_owner.json",
                {"binding": binding, "signature": _sign(settings, binding)},
            )
            _persist(
                api,
                "web_intake.json",
                {"intake": intake, "signature": _sign(settings, intake)},
            )
            _persist(
                api,
                "investigation_status.json",
                {
                    "run_id": run_id,
                    "case_id": run_id,
                    "status": "REFUSED",
                    "complete": False,
                    "request_count": 0,
                    "request_count_exact": True,
                    "reason": reason,
                },
            )
            if conversation:
                from beeagent_module.integrations.beescan.executions import (
                    publish_lifecycle,
                )

                publish_lifecycle(api, settings, run_id, "REFUSED", reason=reason)
            os.fsync(runs)
        finally:
            os.close(runs)
        return {
            "case_id": run_id,
            "run_id": run_id,
            "status": "REFUSED",
            "reason": reason,
        }

    def _receipt(self, snapshot, settings, *, case_id):
        from beeagent_module.integrations.beescan.progress import _identifier

        cases = [
            key for key in snapshot.files if key[1] == "case.json" and key[0] == case_id
        ]
        if len(cases) != 1:
            raise ValueError("invalid_web_case_receipt")
        state = snapshot.json(*cases[0])["state"]
        if not _identifier(case_id) or state.get("case_id") != case_id:
            raise ValueError("invalid_web_case_receipt")
        for run_id in state.get("discovery", state)["segments"]:
            for name in (
                "investigation_status.json",
                "investigation_result.json",
                "investigation_steps.json",
                "report.json",
                "report.md",
            ):
                snapshot.read(run_id, name)
            try:
                source_manifest = snapshot.json(run_id, "investigation_sources.json")
            except FileNotFoundError:
                continue
            sources = source_manifest.get("sources")
            if (
                source_manifest.get("schema_version") != 1
                or source_manifest.get("run_id") != run_id
                or type(sources) is not list
                or len(sources) > 64
            ):
                raise ValueError("invalid_web_source_manifest")
            for source in sources:
                if (
                    type(source) is not dict
                    or not _identifier(source.get("run_id"))
                    or source.get("artifact") != "source.json"
                ):
                    raise ValueError("invalid_web_source_manifest")
                source_run_id = source["run_id"]
                capture = snapshot.json(source_run_id, "source.json")
                marker = snapshot.json(source_run_id, "capture_status.json")
                if (
                    capture.get("parent_run_id") != run_id
                    or capture.get("run_id") != source_run_id
                    or capture.get("request_id") != source.get("request_id")
                    or capture.get("response_id") != source.get("response_id")
                    or capture.get("facts", {}).get("evidence_refs")
                    != source.get("evidence_refs")
                    or marker.get("parent_run_id") != run_id
                    or marker.get("run_id") != source_run_id
                    or marker.get("request_id") != source.get("request_id")
                    or marker.get("response_id") != source.get("response_id")
                ):
                    raise ValueError("web_source_manifest_changed")
        values = {
            run + "/" + name: hashlib.sha256(raw).hexdigest()
            for (run, name), raw in snapshot.files.items()
            if name != "web_receipt.json"
        }
        return {"files": values, "signature": _sign(settings, values)}

    def _execute(self, invocation, prior, lock):
        phase = "execution"
        from beeagent_module.integrations.beescan.conversation import active_session

        token = active_session.set(self.conversations.resolver(invocation))
        publish: Callable[[str, str | None], None] | None = None
        failure_status = None
        terminal_reason = None
        completion_published = False
        try:
            if getattr(invocation, "conversation_binding", None):
                from beeagent_module.integrations.beescan.dast import _api
                from beeagent_module.integrations.beescan.executions import (
                    publish_lifecycle,
                )

                api = _api(self.storage, invocation.run_id, self.logger)

                def publish_status(status: str, reason: str | None) -> None:
                    publish_lifecycle(
                        api,
                        invocation.settings,
                        invocation.run_id,
                        status,
                        reason=reason,
                    )

                publish = publish_status
                publish("RUNNING", None)
            from beeagent_module.integrations.beescan.investigation import (
                is_multi_family_task,
            )

            multi = is_multi_family_task(invocation.task.task) or bool(
                invocation.profile_id
                and invocation.profile.get("kind") == "single_session"
            )
            if (
                invocation.profile_id
                and invocation.profile.get("kind") != "single_session"
                and not (multi and invocation.profile.get("discovery"))
            ):
                from beeagent_module.integrations.beescan.access_control import (
                    execute_access,
                )

                if invocation.profile.get("discovery"):
                    from beeagent_module.integrations.beescan.access_discovery import (
                        execute_discovery,
                    )

                    result = execute_discovery(self, invocation)
                else:
                    result = execute_access(self, invocation)
            else:
                result = execute_investigation(
                    task=invocation.task,
                    web_invocation=invocation,
                    settings=invocation.effective_settings(),
                    reload_settings=invocation.effective_settings,
                    storage_dir=self.storage,
                    logger=self.logger,
                    general=True,
                    multifamily=multi,
                    resume_case_id=invocation.case_id if prior else None,
                )
            if result.get("case_id"):
                phase = "case_authentication"
                _, snapshot = load_case(self.storage, invocation.case_id)
                from beeagent_module.integrations.beescan.dast import _api

                api = _api(self.storage, invocation.case_id, self.logger)
                phase = "receipt_publication"
                _persist(
                    api,
                    "web_receipt.json",
                    self._receipt(
                        snapshot, invocation.settings, case_id=invocation.case_id
                    ),
                )
                if publish:
                    publish("COMPLETED", result.get("reason"))
            elif publish and result.get("status") in {
                "REFUSED",
                "ERROR",
                "TIMEOUT",
                "PARTIAL",
            }:
                publish(result["status"], result.get("reason"))
            self.logger.info("BeeScan Web completed: run_id=%s", invocation.run_id)
        except Exception as error:
            record_failure(self.storage, self.logger, invocation.run_id, error, phase)
            try:
                if publish:
                    from beeagent_module.integrations.beescan.progress import (
                        failure_reason,
                    )

                    failure_status = (
                        "TIMEOUT"
                        if isinstance(error, TimeoutError)
                        else "REFUSED"
                        if isinstance(error, PermissionError)
                        else "ERROR"
                    )
                    terminal_reason = failure_reason(error)
                    publish(failure_status, terminal_reason)
                from beeagent_module.integrations.beescan.dast import _api

                snapshot = AssessmentSnapshot(self.storage)
                try:
                    published = snapshot.json(
                        invocation.run_id, "investigation_status.json"
                    )
                except FileNotFoundError:
                    published = {}
                if published.get("status") in {"ERROR", "REFUSED", "TIMEOUT"}:
                    snapshot.verify()
                    return
                if published.get("status") not in {None, "QUEUED", "RUNNING"}:
                    try:
                        state, source = load_case(self.storage, invocation.case_id)
                        source.verify()
                        snapshot.verify()
                        if state["status"] == published["status"]:
                            return
                    except OSError, ValueError, RuntimeError:
                        pass
                count = published.get("request_count")
                if type(count) is not int or not 0 <= count <= 256:
                    count = None
                api = _api(self.storage, invocation.run_id, self.logger)
                _persist(
                    api,
                    "investigation_status.json",
                    {
                        "run_id": invocation.run_id,
                        "case_id": invocation.case_id,
                        "status": failure_status or "ERROR",
                        "reason": terminal_reason or "web_execution_incomplete",
                        "complete": False,
                        "request_count": count,
                        "request_count_exact": False,
                    },
                )
            except OSError, ValueError:
                self.logger.error("BeeScan Web publication failed")
        finally:
            try:
                self.conversations.finish(invocation)
                completion_published = True
            except OSError, ValueError, RuntimeError, KeyError, TypeError:
                self.logger.error(
                    "Conversation result publication unavailable: run_id=%s",
                    invocation.run_id,
                )
            active_session.reset(token)
            os.close(lock)
            try:
                if completion_published:
                    try:
                        self.conversations.continue_login(invocation)
                    except OSError, ValueError, RuntimeError, KeyError, TypeError:
                        self.logger.error(
                            "Automatic login continuation unavailable: run_id=%s",
                            invocation.run_id,
                        )
            finally:
                self.conversations.running.discard(invocation.run_id)

    def retry_publication(self, payload, actor):
        settings = self.reload_settings()
        principal(settings, actor, execute=True)
        if (
            type(payload) is not dict
            or set(payload) != {"case_id", "run_id"}
            or type(payload["case_id"]) is not str
            or re.fullmatch(r"web-chat-[0-9a-f]{48}", payload["case_id"]) is None
            or type(payload["run_id"]) is not str
            or re.fullmatch(r"web-[0-9a-f]{48}", payload["run_id"]) is None
        ):
            raise ValueError("invalid_publication_retry")
        case_id = payload["case_id"]
        run_id = payload["run_id"]
        if run_id in self.conversations.running or run_id in self.conversations.pending:
            raise PermissionError("publication_worker_active")
        with self.conversations.lock(case_id, actor, wait=True):
            state = self.conversations.read(case_id, actor)
            run = next(
                (item for item in state["runs"] if item["run_id"] == run_id), None
            )
            if run is None:
                raise PermissionError("publication_run_unavailable")
            if digest("completion:" + run_id) in state["nonces"]:
                return {"case_id": case_id, "run_id": run_id, "published": True}
            owner = _read_owned(self.storage, settings, run_id, actor)
            if (
                owner.get("case_id") != run_id
                or owner.get("parent_case_id") != case_id
                or owner.get("principal_id") != principal(settings, actor)
                or owner.get("authority_sha256") != run.get("authority_sha256")
            ):
                raise PermissionError("publication_run_binding_invalid")
            result = self.inspect(run_id, actor, latest=False)
            if (
                type(result) is not dict
                or result.get("run_id") != run_id
                or result.get("status") in {"QUEUED", "RUNNING"}
                or result.get("evidence_authenticated") is not True
            ):
                raise PermissionError("publication_source_unverified")
            invocation = SimpleNamespace(
                run_id=run_id,
                conversation_binding=(
                    case_id,
                    state["context"],
                    dict(actor),
                    state["attachments"],
                    "en",
                ),
            )
        self.conversations.finish(invocation)
        return {"case_id": case_id, "run_id": run_id, "published": True}

    def inspect_case(self, case_id, actor):
        binding = _read_owned(self.storage, self.reload_settings(), case_id, actor)
        if binding["case_id"] != case_id or binding.get("parent_case_id"):
            raise PermissionError("web_case_reference_refused")
        view = self.inspect(case_id, actor)
        if type(view) is not dict or view.get("case_id") != case_id:
            raise PermissionError("web_case_reference_refused")
        return {
            **view,
            "created_at": binding.get("created_at"),
            "owner_target": binding.get("target"),
        }

    def inspect(self, run_id, actor, *, latest=True, summary=False):
        if isinstance(run_id, str) and run_id.startswith("web-chat-"):
            return self.conversations.view(run_id, actor, listing=summary)
        for attempt in range(5):
            try:
                return self._inspect(
                    run_id,
                    actor,
                    latest=latest,
                    **({"summary": True} if summary else {}),
                )
            except ValueError as exc:
                if str(exc) not in {"assessment_source_changed", "web_status_changed"}:
                    raise
                if attempt == 4:
                    raise
                time.sleep(0.01 * (attempt + 1))
            except PermissionError as exc:
                if str(exc) != "web_checkpoint_changed" or attempt == 4:
                    raise
                time.sleep(0.01 * (attempt + 1))

    def _inspect(self, run_id, actor, *, latest=True, summary=False):
        current = self.reload_settings()
        owned = _read_owned(self.storage, current, run_id, actor)
        snapshot = AssessmentSnapshot(self.storage)
        status = snapshot.json(run_id, "investigation_status.json")
        if summary:
            metadata = self.case_metadata(owned["case_id"], actor)
            try:
                intake_record = snapshot.json(owned["case_id"], "web_intake.json")
                intake = intake_record["intake"]
                if intake_record.get("signature") != _sign(current, intake):
                    raise PermissionError("web_intake_changed")
            except FileNotFoundError:
                intake = None
            findings = []
            findings_complete = False
            try:
                receipt = snapshot.json(owned["case_id"], "web_receipt.json")
                if receipt.get("signature") != _sign(current, receipt["files"]):
                    raise PermissionError("web_checkpoint_changed")
                result = snapshot.json(run_id, "investigation_result.json")
                for name in ("investigation_status.json", "investigation_result.json"):
                    if (
                        receipt["files"].get(run_id + "/" + name)
                        != hashlib.sha256(snapshot.read(run_id, name)).hexdigest()
                    ):
                        raise PermissionError("web_checkpoint_changed")
                findings = result.get("findings", [])[:16]
                findings_complete = len(result.get("findings", [])) <= 16
            except FileNotFoundError:
                pass
            snapshot.verify()
            return {
                "case_id": owned["case_id"],
                "run_id": run_id,
                "status": status["status"],
                "mode": owned["mode"],
                "intake": intake,
                "owner_target": owned.get("target"),
                "findings": findings,
                "findings_complete": findings_complete,
                "display_title": metadata.get("title") or "Noname",
                "archived": metadata.get("archived", False),
                "created_at": owned.get("created_at"),
                "report_readiness": "unavailable",
            }
        if status.get("status") not in {
            "QUEUED",
            "RUNNING",
            "REFUSED",
            "PARTIAL",
            "ERROR",
            "TIMEOUT",
            "INCONCLUSIVE",
            "MATCH",
            "CANDIDATE",
            "NO_MATCH",
        }:
            raise ValueError("invalid_web_status")
        if status.get("reason") is not None and (
            type(status["reason"]) is not str
            or re.fullmatch(r"[a-z_]{1,80}", status["reason"]) is None
        ):
            raise ValueError("invalid_web_reason")
        if (
            status.get("request_count") is not None
            and (
                type(status["request_count"]) is not int
                or not 0 <= status["request_count"] <= 256
            )
            or type(status.get("complete")) is not bool
            or status.get("request_count_exact") is not None
            and type(status["request_count_exact"]) is not bool
        ):
            raise ValueError("invalid_web_accounting")
        keys = {"status", "complete", "reason", "request_count", "request_count_exact"}
        data = {key: status.get(key) for key in keys}
        data.update(run_id=run_id, case_id=owned["case_id"], mode=owned["mode"])
        metrics = status.get("metrics", {})
        if type(metrics) is not dict:
            raise ValueError("invalid_web_metrics")
        data["metrics"] = {
            key: metrics.get(key)
            for key in (
                "request_count",
                "request_count_exact",
                "elapsed_seconds",
                "ai_calls",
                "tokens",
                "cost",
                "usage_status",
            )
        }
        for value in data["metrics"].values():
            if value is None or type(value) is bool:
                continue
            if type(value) is int or type(value) is float:
                if not math.isfinite(value) or value < 0:
                    raise ValueError("invalid_web_metrics")
            elif value != "unavailable":
                raise ValueError("invalid_web_metrics")
        refs = status.get("evidence_refs", [])
        if type(refs) is not list or len(refs) > 64:
            raise ValueError("invalid_web_evidence")
        data["evidence_refs"] = refs
        if any(
            type(ref) is not str
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", ref) is None
            for ref in data["evidence_refs"]
        ):
            raise ValueError("invalid_web_evidence")
        authenticated = False
        state = None
        case_snapshot = None
        try:
            state, case_snapshot = load_case(self.storage, owned["case_id"])
            receipt = case_snapshot.json(owned["case_id"], "web_receipt.json")
            authenticated = receipt == self._receipt(
                case_snapshot, current, case_id=owned["case_id"]
            )
            data["case_status"] = state["status"]
        except OSError, ValueError:
            data["case_status"] = "unavailable"
        if (
            not authenticated
            and (
                self.storage
                / "runs"
                / owned["case_id"]
                / "module-beescan"
                / "web_receipt.json"
            ).exists()
        ):
            active = False
            descriptor = open_directory(self.storage / "runs")
            try:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    active = True
            finally:
                os.close(descriptor)
            if not active or run_id == owned["case_id"]:
                raise PermissionError("web_checkpoint_changed")
        data["evidence_authenticated"] = authenticated
        if authenticated and status.get("verification_budget_plan") is not None:
            plan = status["verification_budget_plan"]
            if (
                type(plan) is not dict
                or set(plan)
                not in (
                    {
                        "baseline_requests",
                        "conditional_requests",
                        "required_requests",
                        "effective_requests",
                        "sufficient",
                    },
                    {
                        "baseline_requests",
                        "conditional_requests",
                        "required_requests",
                        "effective_requests",
                        "sufficient",
                        "approval_budget",
                        "remaining_budget",
                    },
                )
                or any(
                    type(plan[key]) is not int or not 0 <= plan[key] <= 100
                    for key in (
                        "baseline_requests",
                        "conditional_requests",
                        "required_requests",
                        "effective_requests",
                    )
                )
                or plan["baseline_requests"] + plan["conditional_requests"]
                != plan["required_requests"]
                or type(plan["sufficient"]) is not bool
                or plan["sufficient"]
                != (plan["effective_requests"] >= plan["required_requests"])
                or "approval_budget" in plan
                and (
                    any(
                        type(plan[key]) is not int or not 0 <= plan[key] <= 100
                        for key in ("approval_budget", "remaining_budget")
                    )
                    or plan["effective_requests"]
                    != min(plan["approval_budget"], plan["remaining_budget"])
                )
            ):
                raise ValueError("invalid_verification_budget_plan")
            data["verification_budget_plan"] = dict(plan)
        if authenticated and state is not None and latest:
            last_run = state.get("discovery", state)["segments"][-1]
            if last_run != run_id:
                return self.inspect(last_run, actor)
        if authenticated and case_snapshot is not None:
            if case_snapshot.json(run_id, "investigation_status.json") != status:
                raise ValueError("web_status_changed")
            snapshot = case_snapshot
        try:
            result = snapshot.json(run_id, "investigation_result.json")
        except OSError, ValueError:
            result = {}
        if type(result.get("findings", [])) is not list:
            raise ValueError("invalid_web_findings")
        data["findings"] = [
            {
                "finding_id": finding["finding_id"],
                "status": finding["status"],
                "title": finding["title"]
                if state and state["schema_version"] == 7
                else "Access-control candidate"
                if state and state["schema_version"] in {5, 6, 9}
                else "External DAST candidate",
                **(
                    {"severity": finding["severity"].lower()}
                    if isinstance(finding.get("severity"), str)
                    and finding["severity"].lower() in {"high", "medium", "low"}
                    else {}
                ),
            }
            for finding in (result.get("findings", [])[:16] if authenticated else [])
            if type(finding) is dict
            and finding.get("status") == "candidate"
            and type(finding.get("finding_id")) is str
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", finding["finding_id"])
        ]
        data["report"] = {
            "status": data["status"],
            "reason": data.get("reason"),
            "disposition": (
                "CANDIDATE"
                if authenticated and result.get("disposition") == "CANDIDATE"
                else None
            ),
            "answer": result.get("answer")
            if authenticated
            and result.get("answer")
            in {
                "Requested field established from authenticated source; "
                "value redacted.",
                "Authenticated source/configuration resource observed.",
            }
            else None,
            "limitations": [
                "Only bounded same-origin resources were inspected; "
                "absence of disclosure does not establish target safety.",
                "Sensitive values are transient; "
                "candidates require independent human verification.",
            ],
        }
        if authenticated:
            lifecycle = status.get("login_lifecycle", {})
            if type(lifecycle) is dict:
                data["login_lifecycle"] = {
                    key: lifecycle.get(key)
                    for key in (
                        "credentials",
                        "binding",
                        "authenticated_session",
                        "authentication_navigation",
                    )
                    if lifecycle.get(key)
                    in {
                        "available",
                        "unavailable",
                        "matched",
                        "mismatched",
                        "selected",
                        "not_selected",
                    }
                }
            redirects = status.get("redirect_resources", [])
            if type(redirects) is list and len(redirects) <= 64:
                data["redirect_resources"] = [
                    {
                        key: item.get(key)
                        for key in (
                            "relative_url",
                            "status_code",
                            "destination",
                            "outcome",
                        )
                        if key in item
                        and (
                            key in {"relative_url", "destination"}
                            and type(item[key]) is str
                            and len(item[key]) <= 2048
                            or key == "status_code"
                            and type(item[key]) is int
                            and 100 <= item[key] <= 599
                            or key == "outcome"
                            and item[key] in {"refused", "followed", "captured"}
                        )
                    }
                    for item in redirects
                    if type(item) is dict
                ]
        if authenticated and state is not None and state["schema_version"] == 9:
            record = snapshot.json(run_id, "single_session_access.json")
            execution = record.get("execution", {})
            evidence = execution.get("evidence", [])
            if (
                record.get("intent", {}).get("profile_id") != state["profile_id"]
                or type(evidence) is not list
                or any(type(item) is not dict for item in evidence)
                or {item.get("slot") for item in evidence}
                - {"identity", "own", "foreign"}
            ):
                raise ValueError("single_session_view_changed")
            data["single_session"] = {
                "profile": state["profile_id"],
                "own": next(
                    (
                        "confirmed"
                        if item.get("owner_bound") and item.get("private_match")
                        else "inconclusive"
                        for item in evidence
                        if item["slot"] == "own"
                    ),
                    "missing",
                ),
                "foreign": next(
                    (
                        "denied"
                        if item.get("denied") and item.get("foreign_bound")
                        else "confirmed"
                        if item.get("foreign_bound") and item.get("owner_bound")
                        else "inconclusive"
                        for item in evidence
                        if item["slot"] == "foreign"
                    ),
                    "missing",
                ),
                "controls": [
                    {
                        "slot": item["slot"],
                        "status": "denied"
                        if item.get("denied")
                        else "confirmed"
                        if item.get("complete")
                        else "inconclusive",
                    }
                    for item in evidence
                ],
            }
        try:
            steps = json.loads(snapshot.read(run_id, "investigation_steps.json"))
        except OSError, ValueError:
            steps = []
        if type(steps) is not list or len(steps) > 64:
            raise ValueError("invalid_web_steps")
        data["steps"] = [
            {key: step.get(key) for key in ("step", "status", "request_count")}
            for step in steps[:64]
            if type(step) is dict
        ]
        if any(
            step["step"]
            not in {
                "discovery",
                "resource",
                "baseline",
                "mutation",
                "diagnostic",
                "identity",
                "hypothesis",
                "comparison",
            }
            or step["status"]
            not in {"incomplete", "captured", "authenticated", "redirected", "skipped"}
            or step["request_count"] not in {None, 0, 1}
            for step in data["steps"]
        ):
            raise ValueError("invalid_web_steps")
        for step in data["steps"]:
            step["tool"] = "host-web-capture"
        assessment = status.get("assessment") if authenticated else None
        if assessment is not None:
            if (
                type(assessment) is not dict
                or assessment.get("status")
                not in {"CANDIDATE", "NO_MATCH", "PARTIAL", "ERROR"}
                or type(assessment.get("request_count")) is not int
                or not 0 <= assessment["request_count"] <= 100
            ):
                raise ValueError("invalid_web_assessment")
            data["steps"].append(
                {
                    "step": "active_dast",
                    "tool": "zap",
                    "status": assessment["status"],
                    "request_count": assessment["request_count"],
                }
            )
        data["coverage"] = status.get("coverage", {}) if authenticated else {}
        data["coverage_summary"] = (
            status.get("coverage_summary", {}) if authenticated else {}
        )
        data["stop_reason"] = status.get("stop_reason") if authenticated else None
        if authenticated and state is not None:
            decision_state = state.get("discovery", state)
            decisions = decision_state.get("decisions")
            if isinstance(decisions, list):
                data["recorded_decisions"] = len(decisions)
        if authenticated and state is not None and state["schema_version"] == 7:
            from beescan.domain.assessment_selection import (
                VerificationOutcome,
                verification_coverage_data,
            )

            expected_coverage = verification_coverage_data(
                tuple(
                    VerificationOutcome(
                        **{
                            **item,
                            "evidence_refs": tuple(item["evidence_refs"]),
                            "finding_ids": tuple(item["finding_ids"]),
                        }
                    )
                    for item in state["outcomes"]
                )
            )
            expected_coverage = json.loads(json.dumps(expected_coverage))
            if latest and data["coverage"] != expected_coverage:
                raise ValueError("multifamily_coverage_changed")
            for record in state["assessments"]:
                data["steps"].append(
                    {
                        "step": "active_dast",
                        "tool": "zap",
                        "status": record["status"],
                        "request_count": record["request_count"],
                    }
                )
        data["intake"] = None
        intake_snapshot = AssessmentSnapshot(self.storage)
        try:
            record = intake_snapshot.json(owned["case_id"], "web_intake.json")
        except FileNotFoundError:
            record = None
        if record is not None:
            intake = record.get("intake")
            if (
                type(intake) is not dict
                or set(record) != {"intake", "signature"}
                or set(intake)
                not in (
                    {"case_id", "target", "task", "mode"},
                    {"case_id", "target", "task", "mode", "test_profile_id"},
                )
                or intake.get("test_profile_id", "") != owned.get("test_profile_id", "")
                or record["signature"] != _sign(current, intake)
                or intake["case_id"] != owned["case_id"]
                or intake["target"] != owned["target"]
                or intake["mode"] != owned["mode"]
                and not (
                    owned.get("resumed_case_id") == owned["case_id"]
                    and intake["mode"] in PROFILES
                    and owned.get("mode") in PROFILES
                )
                or digest(intake["task"]) != owned["task_sha256"]
            ):
                raise PermissionError("web_intake_changed")
            validate_task(
                {key: intake[key] for key in ("target", "task")},
                current["beescan"]["investigation"],
            )
            intake_snapshot.verify()
            data["intake"] = intake
        data["events"] = []
        data["completed_steps"] = None
        if latest:
            segments = (
                state.get("discovery", state)["segments"]
                if authenticated and state is not None
                else [run_id]
            )
            completed = 0
            for segment in segments:
                view = self.inspect(segment, actor, latest=False)
                if type(view) is not dict:
                    raise PermissionError("web_case_view_unavailable")
                for index, step in enumerate(view["steps"]):
                    completed += step["status"] in {
                        "authenticated",
                        "CANDIDATE",
                        "NO_MATCH",
                    }
                    data["events"].append(
                        {
                            "id": segment + ":step:" + str(index),
                            "author": "BeeAgent",
                            "text": (
                                f"{step['tool']} / {step['step']}: {step['status']}"
                                f"; requests: {step['request_count']}"
                            ),
                        }
                    )
                data["events"].append(
                    {
                        "id": segment + ":status",
                        "author": "BeeAgent",
                        "text": view["status"]
                        + " / "
                        + str(view.get("stop_reason") or view["reason"]),
                    }
                )
            data["events"] = data["events"][-64:]
            data["events"].extend(
                {
                    "id": "finding:" + finding["finding_id"],
                    "author": "BeeScan",
                    "text": finding["title"] + " / " + finding["status"],
                }
                for finding in data["findings"]
            )
            if authenticated and state is not None and state["schema_version"] == 7:
                for family, checks in data["coverage"].items():
                    data["events"].append(
                        {
                            "id": "coverage:" + family,
                            "author": "BeeScan",
                            "text": family
                            + ": "
                            + (
                                ", ".join(item["status"] for item in checks)
                                if checks
                                else "UNSUPPORTED: required evidence or approved profile unavailable"
                            ),
                        }
                    )
            data["completed_steps"] = completed
        metadata = self.case_metadata(owned["case_id"], actor)
        data["display_title"] = metadata.get("title") or "Noname"
        data["archived"] = metadata.get("archived", False)
        data["report_readiness"] = "unavailable"
        data["finding_reviews"] = {}
        if authenticated and data["findings"]:
            from beeagent_module.integrations.beescan.review import inspect_web_reports

            readiness = []
            for finding in data["findings"]:
                report_status = inspect_web_reports(
                    self, owned["case_id"], finding["finding_id"], actor
                )
                data["finding_reviews"][finding["finding_id"]] = report_status[
                    "review_disposition"
                ]
                readiness.append(
                    report_status["reports"][-1]["report_readiness"]
                    if report_status["reports"]
                    else "review_required"
                )
            data["report_readiness"] = ", ".join(sorted(set(readiness)))
        from beeagent_module.integrations.beescan.progress import (
            authenticated_observations,
            investigation_timeline,
        )

        authenticated_files = set(snapshot.files)
        data["observations"] = (
            authenticated_observations(state, snapshot) if authenticated else []
        )
        if set(snapshot.files) != authenticated_files:
            raise PermissionError("web_observation_source_not_authenticated")

        data["timeline"] = investigation_timeline(
            self.storage,
            owned,
            status,
            steps,
            state,
            authenticated,
            child_owner=lambda child_id: _read_owned(
                self.storage, current, child_id, actor
            ),
        )
        data["timeline"].extend(
            {
                "id": "progress-finding-" + finding["finding_id"],
                "kind": "finding",
                "reference": finding["finding_id"],
                "status": "CANDIDATE",
                "authenticated": True,
                "reason": "independent_review_required",
            }
            for finding in data["findings"]
        )
        encoded = json.dumps(data, allow_nan=False)
        if len(encoded.encode()) > 65536:
            raise ValueError("web_projection_limit")
        snapshot.verify()
        return data

    def history_page(self, actor, *, cursor=None, search=""):
        settings = self.reload_settings()
        principal(settings, actor)
        if type(search) is not str or len(search) > 128:
            raise ValueError("invalid_history_search")
        after = None
        if cursor:
            try:
                if type(cursor) is not str or len(cursor) > 512:
                    raise ValueError
                decoded = base64.b64decode(
                    cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
                )
                after = json.loads(decoded)
                if (
                    type(after) is not list
                    or len(after) != 2
                    or any(type(item) is not str or len(item) > 128 for item in after)
                ):
                    raise ValueError
                after = tuple(after)
            except ValueError, TypeError, binascii.Error:
                raise ValueError("invalid_history_cursor") from None
        root = self.storage / "runs"
        if not root.exists():
            return [], None
        candidates = []
        for path in root.iterdir():
            if not path.name.startswith("web-"):
                continue
            try:
                binding = _read_owned(self.storage, settings, path.name, actor)
                if binding["case_id"] != path.name or binding.get("parent_case_id"):
                    continue
                created = binding.get("created_at") or ""
                if type(created) is not str or len(created) > 128:
                    continue
                key = (created, path.name)
                if after is None or key < after:
                    candidates.append(key)
            except OSError, ValueError, TypeError, KeyError:
                continue
        candidates.sort(reverse=True)
        rows = []
        term = search.casefold()
        for key in candidates:
            try:
                if term:
                    metadata = self.case_metadata(key[1], actor)
                    title = metadata.get("title") or "Noname"
                    if term not in title.casefold() and term not in key[1].casefold():
                        continue
                view = self.inspect(key[1], actor, summary=True)
                if type(view) is not dict:
                    continue
                if view["case_id"] != key[1] or view.get("archived"):
                    continue
                if len(rows) == 10:
                    previous = rows[-1][0]
                    token = (
                        base64.urlsafe_b64encode(
                            json.dumps(previous, separators=(",", ":")).encode()
                        )
                        .decode()
                        .rstrip("=")
                    )
                    return [row for _, row in rows], token
                view.setdefault("created_at", key[0])
                rows.append((key, view))
            except OSError, ValueError, TypeError, KeyError:
                continue
        return [row for _, row in rows], None

    def history(self, actor, *, limit=None):
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("invalid_history_limit")
        settings = self.reload_settings()
        principal(settings, actor)
        if limit == 0:
            return []
        root = self.storage / "runs"
        if not root.exists():
            return []
        result = []
        seen = set()

        def recency(path):
            try:
                info = path.stat(follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    return (-1, path.name)
                return (info.st_mtime_ns, path.name)
            except OSError:
                return (-1, path.name)

        for path in sorted(
            (path for path in root.iterdir() if path.name.startswith("web-")),
            key=recency,
            reverse=True,
        ):
            try:
                binding = _read_owned(self.storage, settings, path.name, actor)
                if binding["case_id"] != path.name or binding.get("parent_case_id"):
                    continue
                view = self.inspect(binding["case_id"], actor, summary=True)
                if type(view) is not dict:
                    continue
                if view["case_id"] in seen:
                    continue
                seen.add(view["case_id"])
                if view.get("archived"):
                    continue
                view.setdefault("created_at", binding.get("created_at"))
                result.append(view)
                if limit is not None and len(result) >= limit:
                    break
            except OSError, ValueError, TypeError, KeyError:
                continue
        return sorted(
            result,
            key=lambda row: (row.get("created_at") or "", row["case_id"]),
            reverse=True,
        )

    def case_metadata(self, case_id, actor):
        current = self.reload_settings()
        _read_owned(self.storage, current, case_id, actor)
        try:
            record = AssessmentSnapshot(self.storage).json(case_id, "web_metadata.json")
        except FileNotFoundError:
            return {}
        value = record.get("value")
        if (
            type(value) is not dict
            or set(value)
            not in (
                {"case_id", "title", "archived"},
                {"case_id", "title", "archived", "mutation"},
            )
            or "mutation" in value
            and (
                type(value["mutation"]) is not str
                or re.fullmatch(r"[0-9a-f]{64}", value["mutation"]) is None
            )
            or value["case_id"] != case_id
            or type(value["title"]) is not str
            or len(value["title"]) > 160
            or type(value["archived"]) is not bool
            or record.get("signature") != _sign(current, value)
        ):
            raise PermissionError("web_metadata_changed")
        return value

    def management_nonce(self, case_id, actor):
        metadata = self.case_metadata(case_id, actor)
        token = self.nonce(actor)
        return (
            token
            + "."
            + _sign(
                self.reload_settings(), [case_id, actor["user_id"], metadata, token]
            )
        )

    def auto_title(self, case_id, title, actor):
        if type(title) is not str or not title.strip() or len(title) > 160:
            return False
        current = self.reload_settings()
        principal(current, actor, execute=True)
        with self.conversations.lock(case_id, actor, wait=True):
            metadata = self.case_metadata(case_id, actor)
            if metadata.get("title") or metadata.get("archived"):
                return False
            value = {"case_id": case_id, "title": title.strip(), "archived": False}
            self._publish_metadata(
                case_id, {"value": value, "signature": _sign(current, value)}
            )
            return True

    def manage(self, action, payload, actor):
        current = self.reload_settings()
        principal(current, actor, execute=True)
        expected = (
            {"case_id", "title"}
            if action == "beescan_rename"
            else {"case_id", "confirmation"}
        )
        if (
            action
            not in {
                "beescan_rename",
                "beescan_archive",
                "beescan_duplicate",
                "beescan_delete",
            }
            or type(payload) is not dict
            or set(payload) not in (expected, expected | {"nonce"})
        ):
            raise ValueError("invalid_case_management")
        case_id = payload["case_id"]
        if type(case_id) is not str:
            raise ValueError("invalid_case_management")
        if action == "beescan_delete" and (
            set(payload) != expected | {"nonce"}
            or type(payload["nonce"]) is not str
            or payload["confirmation"] != "DELETE"
            or re.fullmatch(r"web-chat-[0-9a-f]{48}", case_id) is None
        ):
            raise PermissionError("delete_confirmation_required")
        if action == "beescan_duplicate" and (
            set(payload) != expected | {"nonce"}
            or type(payload["nonce"]) is not str
            or payload["confirmation"] != "DUPLICATE"
            or not case_id.startswith("web-chat-")
        ):
            raise PermissionError("duplicate_confirmation_required")
        root = open_directory(self.storage / "runs")
        try:
            fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if action == "beescan_delete":
                try:
                    os.stat(
                        self._delete_manifest_name(case_id),
                        dir_fd=root,
                        follow_symlinks=False,
                    )
                except FileNotFoundError:
                    pass
                else:
                    return self._resume_conversation_delete(
                        root, case_id, actor, payload["nonce"], current
                    )
            with (
                self.conversations.lock(case_id, actor)
                if case_id.startswith("web-chat-")
                else nullcontext()
            ):
                view = self.inspect(case_id, actor)
                if type(view) is not dict:
                    raise PermissionError("web_case_view_unavailable")
                if action == "beescan_archive" and view["status"] in {
                    "QUEUED",
                    "RUNNING",
                }:
                    raise PermissionError("case_active")
                if action == "beescan_delete" and view.get("status") not in {
                    "READY",
                    "COMPLETED",
                    "PARTIAL",
                    "REFUSED",
                    "ERROR",
                    "CANDIDATE",
                    "NO_MATCH",
                    "TIMEOUT",
                    "INCONCLUSIVE",
                    "MATCH",
                }:
                    raise PermissionError("case_state_unavailable")
                metadata = self.case_metadata(case_id, actor)
                if "nonce" in payload:
                    token, signature = payload["nonce"].rsplit(".", 1)
                    self._run_id(actor, token)
                    expected_signature = _sign(
                        current, [case_id, actor["user_id"], metadata, token]
                    )
                    if not hmac.compare_digest(signature, expected_signature):
                        raise PermissionError("case_management_replay_or_conflict")
                if action == "beescan_delete":
                    self._prepare_conversation_delete(
                        root, case_id, actor, current, payload["nonce"]
                    )
                    return self._resume_conversation_delete(
                        root, case_id, actor, payload["nonce"], current, locked=True
                    )
                if action == "beescan_duplicate":
                    if "nonce" not in payload:
                        raise PermissionError("duplicate_confirmation_required")
                    token = payload["nonce"].rsplit(".", 1)[0]
                    if metadata.get("archived"):
                        raise PermissionError("case_archived")
                    state = self.conversations.read(case_id, actor)
                    duplicate = self.conversations.create(
                        {"nonce": token},
                        actor,
                        initial_action="beescan_attach",
                        duplicate_target=state["context"].get("target"),
                    )
                    if metadata.get("title"):
                        title = self.conversations.redact(metadata["title"], actor)
                        self.auto_title(duplicate["case_id"], title, actor)
                    return duplicate
                title = payload.get("title", metadata.get("title", ""))
                if (
                    type(title) is not str
                    or not title.strip()
                    and action == "beescan_rename"
                    or len(title) > 160
                    or any(ord(c) < 32 for c in title)
                    or self.conversations.redact(title, actor) != title
                ):
                    raise ValueError("invalid_case_title")
                if action == "beescan_archive" and payload["confirmation"] != "ARCHIVE":
                    raise PermissionError("archive_confirmation_required")
                value = {
                    "case_id": case_id,
                    "title": title.strip(),
                    "archived": action == "beescan_archive"
                    or metadata.get("archived", False),
                    **(
                        {
                            "mutation": hashlib.sha256(
                                payload["nonce"].encode()
                            ).hexdigest()
                        }
                        if "nonce" in payload
                        else {}
                    ),
                }
                self._publish_metadata(
                    case_id, {"value": value, "signature": _sign(current, value)}
                )
                result = {"case_id": case_id, "archived": value["archived"]}
                if action == "beescan_rename" and "nonce" in payload:
                    result.update(
                        title=value["title"],
                        nonce=self.management_nonce(case_id, actor),
                    )
                return result
        finally:
            os.close(root)

    def _prepare_conversation_delete(self, runs, case_id, actor, settings, nonce):
        from beeagent_module.integrations.beescan.detection_runner import read_regular

        state = self.conversations.read(case_id, actor)
        sessions = state["terminal_sessions"]
        if case_id in self.conversations.active_logins:
            raise PermissionError("case_login_active")
        if any(
            execution["id"] in self.conversations.terminal_running
            for session in sessions.values()
            for execution in session["executions"]
        ):
            raise PermissionError("case_not_empty")
        pending_send = self.conversations.pending_sends.get(case_id)
        pending_future = (
            pending_send.get("future") if pending_send is not None else None
        )
        pending_done = getattr(pending_future, "done", None)
        if pending_send is not None and not (callable(pending_done) and pending_done()):
            raise PermissionError("case_not_empty")
        pending_login = self.conversations.pending_logins.get(case_id)
        if pending_login:
            pending_run = pending_login.get("run_id")
            pending_active = pending_login.get("continuation_active") is True
            if type(pending_run) is str:
                try:
                    pending_view = self.inspect(pending_run, actor)
                    pending_status = (
                        pending_view.get("status")
                        if type(pending_view) is dict
                        else None
                    )
                    pending_active |= pending_status not in {
                        "COMPLETED",
                        "PARTIAL",
                        "REFUSED",
                        "ERROR",
                        "CANDIDATE",
                        "NO_MATCH",
                        "TIMEOUT",
                        "INCONCLUSIVE",
                        "MATCH",
                    }
                except (
                    OSError,
                    PermissionError,
                    RuntimeError,
                    ValueError,
                    KeyError,
                    TypeError,
                ):
                    pending_active = True
            if pending_active:
                raise PermissionError("case_not_empty")
        state_run_ids = {item["run_id"] for item in state["runs"]}
        if any(
            binding[0] == case_id and run_id not in state_run_ids
            for run_id, binding in self.conversations.pending.items()
        ):
            raise PermissionError("case_not_empty")
        children = self._inventory_child_runs(runs, case_id, actor, settings, state)
        names = os.listdir(runs)
        for name in names:
            if name == case_id or name.startswith("web-chat-"):
                continue
            if not name.startswith(("wr-", "vr-", "he-")):
                artifact = "web_owner.json"
            else:
                continue
            try:
                record = AssessmentSnapshot(self.storage).json(name, artifact)
                binding = record["binding"]
                valid = (
                    type(binding) is dict
                    and binding.get("run_id") == name
                    and hmac.compare_digest(
                        _sign(settings, binding), str(record["signature"])
                    )
                )
            except OSError, ValueError, KeyError, TypeError, PermissionError:
                continue
            if type(binding) is dict and (
                binding.get("parent_case_id") == case_id
                and name not in children
                or artifact == "receipt.json"
                and binding.get("case_id") in ({case_id} | set(children))
            ):
                raise PermissionError("case_has_child_run")
            if not valid:
                continue
        case = open_child(runs, case_id, private=True)
        try:
            case_info = os.fstat(case)
            if case_info.st_dev != os.fstat(runs).st_dev:
                raise PermissionError("case_filesystem_boundary")
            if os.listdir(case) != ["module-beescan"]:
                raise PermissionError("unexpected_case_structure")
            module = open_child(case, "module-beescan", private=True)
            try:
                module_info = os.fstat(module)
                if module_info.st_dev != case_info.st_dev:
                    raise PermissionError("case_filesystem_boundary")
                expected = {"web_owner.json"}
                if state["revision"]:
                    expected.add("conversation_head.json")
                    expected.update(
                        f"conversation-{index:08d}.json"
                        for index in range(1, state["revision"] + 1)
                    )
                if self.case_metadata(case_id, actor):
                    expected.add("web_metadata.json")
                for name in os.listdir(module):
                    if name == "egress_lifecycle.json":
                        record = json.loads(
                            read_regular(
                                name, limit=131072, dir_fd=module, owner_uid=os.getuid()
                            )
                        )
                        if (
                            record.get("assessment_run_id") != case_id
                            or record.get("state") != "closed"
                            or record.get("cleanup_verified") is not True
                            or record.get("enforcement_verified") is not True
                        ):
                            raise PermissionError("case_egress_unverified")
                        expected.add(name)
                    elif re.fullmatch(r"login-post-[0-9a-f]{32}\.json", name):
                        record = json.loads(
                            read_regular(
                                name, limit=131072, dir_fd=module, owner_uid=os.getuid()
                            )
                        )
                        source_id = record.get("source_run_id")
                        if (
                            record.get("case_id") != case_id
                            or source_id not in children
                            or record.get("method") != "POST"
                            or type(record.get("source_sha256")) is not str
                            or digest(
                                AssessmentSnapshot(self.storage).json(
                                    source_id, "source.json"
                                )
                            )
                            != record["source_sha256"]
                        ):
                            raise PermissionError("login_post_source_changed")
                        expected.add(name)
                workspace = None
                if "workspace" in os.listdir(module):
                    directory = open_child(module, "workspace", private=True)
                    try:
                        info = os.fstat(directory)
                        if info.st_dev != module_info.st_dev or os.listdir(directory):
                            raise PermissionError("unexpected_terminal_workspace")
                        workspace = {"dev": info.st_dev, "ino": info.st_ino}
                    finally:
                        os.close(directory)
                if set(os.listdir(module)) != expected | (
                    {"workspace"} if workspace else set()
                ):
                    raise PermissionError("unexpected_case_artifact")
                checked = {}
                for name in sorted(expected):
                    data = read_regular(
                        name, limit=131072, dir_fd=module, owner_uid=os.getuid()
                    )
                    info = os.stat(name, dir_fd=module, follow_symlinks=False)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_uid != os.getuid()
                        or info.st_nlink != 1
                        or info.st_dev != module_info.st_dev
                    ):
                        raise PermissionError("case_artifact_changed")
                    checked[name] = {
                        "dev": info.st_dev,
                        "ino": info.st_ino,
                        "size": info.st_size,
                        "mtime_ns": info.st_mtime_ns,
                        "ctime_ns": info.st_ctime_ns,
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                if self.reload_settings() != settings:
                    raise PermissionError("case_authority_changed")

                def same_directory(current, original):
                    return (
                        os.path.samestat(current, original)
                        and current.st_mode == original.st_mode
                        and current.st_uid == original.st_uid
                        and current.st_gid == original.st_gid
                        and current.st_nlink == original.st_nlink
                        and current.st_mtime_ns == original.st_mtime_ns
                        and current.st_ctime_ns == original.st_ctime_ns
                    )

                if not same_directory(
                    os.stat(case_id, dir_fd=runs, follow_symlinks=False), case_info
                ):
                    raise PermissionError("case_directory_changed")
                if not same_directory(
                    os.stat("module-beescan", dir_fd=case, follow_symlinks=False),
                    module_info,
                ):
                    raise PermissionError("case_directory_changed")
                attachments = self._inventory_case_attachments(state)
                reviews, intents = self._inventory_case_reviews(
                    runs, case_id, actor, settings, children
                )
                manifest = {
                    "case_id": case_id,
                    "owner": actor["user_id"],
                    "nonce_sha256": hashlib.sha256(nonce.encode()).hexdigest(),
                    "state": "deleting",
                    "files": checked,
                    "case": {"dev": case_info.st_dev, "ino": case_info.st_ino},
                    "module": {"dev": module_info.st_dev, "ino": module_info.st_ino},
                    "attachments": attachments,
                    "workspace": workspace,
                    "children": children,
                    "reviews": reviews,
                    "human_intents": intents,
                }
                self._publish_delete_manifest(runs, case_id, manifest, settings)
                self._clear_conversation_transients(case_id, state, set(children))
            finally:
                os.close(module)
        finally:
            os.close(case)

    def _clear_conversation_transients(self, case_id, state, child_run_ids):
        conversations = self.conversations
        conversations.pending_sends.pop(case_id, None)
        conversations.pending_logins.pop(case_id, None)
        conversations.login_forms.pop(case_id, None)
        for kind in ("bearer", "cookie"):
            conversations.secrets.pop(state["context"].get(kind), None)
        for run_id in child_run_ids:
            conversations.running.discard(run_id)
            binding = conversations.pending.get(run_id)
            if binding is not None and binding[0] == case_id:
                conversations.pending.pop(run_id, None)
        with conversations.idor_result_lock:
            for key in [
                item
                for item in conversations.pending_idor_results
                if item[0] == case_id
            ]:
                conversations.pending_idor_results.pop(key, None)

    def _inventory_case_reviews(self, runs, case_id, actor, settings, children):
        from beeagent_module.integrations.beescan.detection_runner import read_regular
        from beeagent_module.integrations.beescan.review import (
            _load_web_review,
            _read_web_package,
            _web_report_id,
            _web_review_id,
        )
        from beeagent_module.integrations.beescan.review_source import load_web_dast

        sources = {case_id} | set(children)
        packages, intents, review_claims, global_claims = {}, {}, {}, {}
        records = []
        for name in os.listdir(runs):
            if name.startswith(("wr-", "vr-")):
                try:
                    record = AssessmentSnapshot(self.storage).json(name, "receipt.json")
                    binding = record["binding"]
                except OSError, ValueError, KeyError, TypeError:
                    continue
                if (
                    name.startswith("wr-")
                    and type(binding) is dict
                    and set(record) == {"binding", "signature"}
                    and record["signature"] == _sign(settings, binding)
                    and binding.get("run_id") == name
                    and binding.get("kind") == "review"
                    and type(binding.get("files")) is dict
                ):
                    evidence_hash = binding["files"].get("human_evidence.txt")
                    if type(evidence_hash) is str and re.fullmatch(
                        r"[0-9a-f]{64}", evidence_hash
                    ):
                        global_claims.setdefault("he-" + evidence_hash[:48], set()).add(
                            name
                        )
                if type(binding) is dict and binding.get("case_id") in sources:
                    records.append((name, record))
            elif re.fullmatch(r"\.he-intent-[0-9a-f]{64}\.json", name):
                try:
                    raw = read_regular(
                        name, limit=131072, dir_fd=runs, owner_uid=os.getuid()
                    )
                    record = json.loads(raw)
                    value = record["value"]
                except OSError, ValueError, KeyError, TypeError:
                    continue
                if type(value) is not dict or value.get("case_id") != case_id:
                    continue
                if (
                    set(record) != {"value", "signature"}
                    or record["signature"] != _sign(settings, value)
                    or set(value)
                    != {
                        "case_id",
                        "source_case_id",
                        "principal_id",
                        "review_id",
                        "finding_id",
                        "evidence_sha256",
                        "claim",
                    }
                    or value["source_case_id"] not in sources
                    or value["principal_id"] != actor["user_id"]
                    or name != ".he-intent-" + value["evidence_sha256"] + ".json"
                    or value["claim"] != "he-" + value["evidence_sha256"][:48]
                    or value["review_id"]
                    != _web_review_id(value["source_case_id"], value["finding_id"])
                ):
                    raise PermissionError("human_evidence_intent_invalid")
                info = os.stat(name, dir_fd=runs, follow_symlinks=False)
                intents[name] = {
                    "dev": info.st_dev,
                    "ino": info.st_ino,
                    "size": info.st_size,
                    "mtime_ns": info.st_mtime_ns,
                    "ctime_ns": info.st_ctime_ns,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
                review_claims[value["claim"]] = value
        recorded_names = {name for name, _ in records}
        pending_reviews = {value["review_id"] for value in review_claims.values()}
        for source_id, child in children.items():
            if child.get("depth", 0) != 0:
                continue
            view = self.inspect(source_id, actor)
            if type(view) is not dict:
                raise PermissionError("web_report_binding_invalid")
            for finding in view.get("findings", []):
                finding_id = finding.get("finding_id")
                if type(finding_id) is not str:
                    raise PermissionError("web_report_binding_invalid")
                review_id = _web_review_id(source_id, finding_id)
                for package_id in (
                    review_id,
                    *(_web_report_id(review_id, index) for index in range(16)),
                ):
                    try:
                        os.stat(package_id, dir_fd=runs, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if (
                        package_id not in recorded_names
                        and package_id not in pending_reviews
                    ):
                        raise PermissionError("web_report_receipt_unavailable")
        for name, record in records:
            binding = record["binding"]
            if (
                set(record) != {"binding", "signature"}
                or record["signature"] != _sign(settings, binding)
                or binding.get("run_id") != name
                or binding.get("principal_id") != actor["user_id"]
            ):
                raise PermissionError("web_report_binding_invalid")
            source_id, finding = binding.get("case_id"), binding.get("finding_id")
            review_id = _web_review_id(source_id, finding)
            kind = binding.get("kind")
            if kind == "review":
                if name != review_id:
                    raise PermissionError("web_report_binding_invalid")
            elif kind == "report":
                revision = binding.get("revision")
                if (
                    type(revision) is not int
                    or not 0 <= revision < 16
                    or name != _web_report_id(review_id, revision)
                    or binding.get("review_id") not in (None, review_id)
                ):
                    raise PermissionError("web_report_binding_invalid")
            else:
                raise PermissionError("web_report_binding_invalid")
            source, snapshot = load_web_dast(self, settings, source_id, finding, actor)
            _, package = _read_web_package(
                self, settings, actor, name, source, snapshot, kind
            )
            if kind == "review":
                _load_web_review(self, settings, actor, source, snapshot)
                if "human_evidence.txt" in binding["files"]:
                    evidence = package.read(name, "human_evidence.txt")
                    evidence_hash = hashlib.sha256(evidence).hexdigest()
                    claim = "he-" + evidence_hash[:48]
                    intent_name = ".he-intent-" + evidence_hash + ".json"
                    try:
                        os.stat(intent_name, dir_fd=runs, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        if intent_name not in intents:
                            raise PermissionError("human_evidence_intent_invalid")
                    previous = review_claims.get(claim)
                    if previous and (
                        previous["review_id"] != name
                        or previous["evidence_sha256"] != evidence_hash
                    ):
                        raise PermissionError("human_evidence_ownership_ambiguous")
                    review_claims[claim] = {
                        "review_id": name,
                        "evidence_sha256": evidence_hash,
                    }
            packages[name] = self._inventory_child_directory(runs, name, depth=2)
        if len(packages) > 128 or len(intents) > 128:
            raise PermissionError("review_inventory_limit")
        for claim, binding in review_claims.items():
            if global_claims.get(claim, set()) - {binding["review_id"]}:
                raise PermissionError("human_evidence_ownership_ambiguous")
            if "source_case_id" in binding and binding["review_id"] not in packages:
                try:
                    pending_root = open_child(runs, binding["review_id"], private=True)
                except FileNotFoundError:
                    pass
                else:
                    try:
                        root_stat = os.fstat(pending_root)
                        contents = set(os.listdir(pending_root))
                        if not contents:
                            partial = {
                                "root": {
                                    "dev": root_stat.st_dev,
                                    "ino": root_stat.st_ino,
                                },
                                "module": None,
                                "files": {},
                                "depth": 2,
                            }
                        elif contents == {"module-beescan"}:
                            partial = self._inventory_child_directory(
                                runs, binding["review_id"], depth=2
                            )
                        else:
                            raise PermissionError(
                                "incomplete_review_ownership_unconfirmed"
                            )
                    finally:
                        os.close(pending_root)
                    if set(partial["files"]) - {
                        "human_evidence.txt",
                        "review_record.json",
                        "receipt.pending.json",
                    }:
                        raise PermissionError("incomplete_review_ownership_unconfirmed")
                    evidence = partial["files"].get("human_evidence.txt")
                    if evidence and evidence["sha256"] != binding["evidence_sha256"]:
                        raise PermissionError("incomplete_review_ownership_unconfirmed")
                    packages[binding["review_id"]] = partial
            try:
                root = open_child(runs, claim, private=True)
            except FileNotFoundError:
                if set(binding) == {"review_id", "evidence_sha256"}:
                    raise PermissionError("human_evidence_missing")
                continue
            try:
                info = os.fstat(root)
                contents = set(os.listdir(root))
                if contents == set():
                    packages[claim] = {
                        "root": {"dev": info.st_dev, "ino": info.st_ino},
                        "module": None,
                        "files": {},
                        "depth": 3,
                    }
                elif contents == {"module-beescan"}:
                    packages[claim] = self._inventory_child_directory(
                        runs, claim, depth=3
                    )
                    if packages[claim]["files"]:
                        raise PermissionError("human_evidence_claim_changed")
                else:
                    raise PermissionError("human_evidence_claim_changed")
            finally:
                os.close(root)
        return packages, intents

    def _delete_human_intents(
        self, runs, intents, *, dry_run=False, require_absent=False
    ):
        from beeagent_module.integrations.beescan.detection_runner import read_regular

        if type(intents) is not dict or len(intents) > 128:
            raise PermissionError("human_intent_inventory_invalid")
        for name, expected in intents.items():
            if (
                type(name) is not str
                or re.fullmatch(r"\.he-intent-[0-9a-f]{64}\.json", name) is None
            ):
                raise PermissionError("human_intent_inventory_invalid")
            try:
                raw = read_regular(
                    name, limit=131072, dir_fd=runs, owner_uid=os.getuid()
                )
            except FileNotFoundError:
                continue
            info = os.stat(name, dir_fd=runs, follow_symlinks=False)
            actual = {
                "dev": info.st_dev,
                "ino": info.st_ino,
                "size": info.st_size,
                "mtime_ns": info.st_mtime_ns,
                "ctime_ns": info.st_ctime_ns,
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
            if require_absent or actual != expected:
                raise PermissionError("human_intent_inventory_changed")
            if not dry_run:
                os.unlink(name, dir_fd=runs)
                os.fsync(runs)

    def _inventory_child_runs(self, runs, case_id, actor, settings, state):
        from beeagent_module.integrations.beescan.executions import _signed_lifecycle

        children = {}
        if len(state["runs"]) > 128:
            raise PermissionError("child_run_limit")
        for run in state["runs"]:
            run_id = run["run_id"]
            if re.fullmatch(r"web-[0-9a-f]{48}", run_id) is None or run_id in children:
                raise PermissionError("child_run_binding_invalid")
            try:
                owner = _read_owned(self.storage, settings, run_id, actor)
            except FileNotFoundError as error:
                raise PermissionError("child_run_missing") from error
            owner_case_valid = owner.get("case_id") == run_id
            if not owner_case_valid and owner.get("resumed_case_id") == owner.get(
                "case_id"
            ):
                try:
                    resumed_owner = _read_owned(
                        self.storage, settings, owner["resumed_case_id"], actor
                    )
                except (FileNotFoundError, KeyError) as error:
                    raise PermissionError("child_run_binding_invalid") from error
                owner_case_valid = (
                    resumed_owner.get("case_id") == owner["resumed_case_id"]
                    and resumed_owner.get("target") == owner.get("target")
                    and resumed_owner.get("task_sha256") == owner.get("task_sha256")
                )
            if (
                not owner_case_valid
                or owner.get("parent_case_id") != case_id
                or owner.get("authority_sha256") != run.get("authority_sha256")
                or owner.get("context_sha256")
                != digest(
                    {
                        "context": run.get("context"),
                        "attachments": run.get("attachments"),
                    }
                )
                or owner.get("target") != run.get("context", {}).get("target")
            ):
                raise PermissionError("child_run_binding_invalid")
            snapshot = AssessmentSnapshot(self.storage)
            try:
                lifecycle = _signed_lifecycle(
                    snapshot.json(run_id, "web_execution.json"), run_id, settings
                )
            except FileNotFoundError as error:
                raise PermissionError("child_run_evidence_missing") from error
            if lifecycle.get("status") not in {
                "RUNNING",
                "COMPLETED",
                "PARTIAL",
                "ERROR",
                "REFUSED",
                "TIMEOUT",
            }:
                raise PermissionError("child_run_active")
            if lifecycle.get("status") in {"RUNNING", "QUEUED"}:
                raise PermissionError("child_run_active")
            stages = lifecycle.get("stages", [])
            if (
                type(stages) is not list
                or len(stages) > 64
                or any(type(stage) is not dict for stage in stages)
            ):
                raise PermissionError("child_run_active")
            stage_ids = [stage.get("run_id") for stage in stages]
            if len(stage_ids) != len(set(stage_ids)):
                raise PermissionError("child_run_duplicate")
            descendants = set()
            terminal_checkpoint_confirmed = False
            try:
                receipt = snapshot.json(run_id, "web_receipt.json")
            except FileNotFoundError:
                if lifecycle.get("status") in {"RUNNING", "COMPLETED"}:
                    raise PermissionError("child_run_receipt_missing")
            else:
                files = receipt.get("files")
                if type(files) is not dict or receipt.get("signature") != _sign(
                    settings, files
                ):
                    raise PermissionError("child_run_receipt_invalid")
                for ref, expected in files.items():
                    parts = ref.split("/")
                    if len(parts) != 2 or not re.fullmatch(
                        r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", parts[0]
                    ):
                        raise PermissionError("child_run_external_dependency")
                    descendants.add(parts[0])
                    try:
                        actual = hashlib.sha256(
                            snapshot.read(parts[0], parts[1])
                        ).hexdigest()
                    except FileNotFoundError as error:
                        raise PermissionError("child_run_evidence_missing") from error
                    if actual != expected:
                        raise PermissionError("child_run_receipt_invalid")
                try:
                    checkpoint, checkpoint_snapshot = load_case(self.storage, run_id)
                except FileNotFoundError as error:
                    raise PermissionError("child_run_evidence_missing") from error
                if (
                    checkpoint.get("pending")
                    or checkpoint.get("status") in {None, "RUNNING", "QUEUED"}
                    or receipt
                    != self._receipt(checkpoint_snapshot, settings, case_id=run_id)
                ):
                    raise PermissionError("child_run_receipt_invalid")
                checkpoint_snapshot.verify()
                terminal_checkpoint_confirmed = True
            if (
                run_id in self.conversations.running
                or run_id in self.conversations.pending
            ):
                raise PermissionError("child_run_active")
            if any(
                stage.get("status")
                not in {"COMPLETED", "PARTIAL", "ERROR", "REFUSED", "TIMEOUT"}
                and not (
                    terminal_checkpoint_confirmed and stage.get("status") == "RUNNING"
                )
                for stage in stages
            ):
                raise PermissionError("child_run_active")
            descendants.discard(run_id)
            for name in os.listdir(runs):
                if name == run_id or name.startswith(
                    ("web-chat-", "wr-", "vr-", "he-", ".")
                ):
                    continue
                try:
                    candidate = AssessmentSnapshot(self.storage).json(
                        name, "web_owner.json"
                    )
                    binding = candidate["binding"]
                except OSError, ValueError, KeyError, TypeError:
                    continue
                if (
                    type(binding) is dict
                    and binding.get("parent_case_id") == case_id
                    and binding.get("case_id") == run_id
                ):
                    descendants.add(name)
            if len(children) + len(descendants) + 1 > 128:
                raise PermissionError("child_run_limit")
            if any(
                stage_id != run_id and stage_id not in descendants
                for stage_id in stage_ids
            ):
                raise PermissionError("child_run_external_dependency")
            depths = {}
            edges = {run_id: set(descendants)}
            for segment in descendants:
                try:
                    nested = snapshot.json(segment, "web_receipt.json")
                except FileNotFoundError:
                    edges[segment] = set()
                    continue
                nested_files = nested.get("files")
                if type(nested_files) is not dict or nested.get("signature") != _sign(
                    settings, nested_files
                ):
                    raise PermissionError("child_run_receipt_invalid")
                references = set()
                for ref, expected in nested_files.items():
                    parts = ref.split("/")
                    if len(parts) != 2 or parts[0] not in descendants | {run_id}:
                        raise PermissionError("child_run_external_dependency")
                    try:
                        actual = hashlib.sha256(
                            snapshot.read(parts[0], parts[1])
                        ).hexdigest()
                    except FileNotFoundError as error:
                        raise PermissionError("child_run_evidence_missing") from error
                    if actual != expected:
                        raise PermissionError("child_run_receipt_invalid")
                    if parts[0] != segment:
                        references.add(parts[0])
                edges[segment] = references
            visiting = set()

            def assign_depth(node, depth):
                if node in visiting:
                    raise PermissionError("child_run_cycle")
                if node in depths and depths[node] >= depth:
                    return
                visiting.add(node)
                depths[node] = max(depths.get(node, 0), depth)
                for target in edges.get(node, set()):
                    assign_depth(target, depth + 1)
                visiting.remove(node)

            assign_depth(run_id, 0)
            segment_ids = sorted(descendants)
            for segment in segment_ids:
                if (
                    segment in children
                    or segment == case_id
                    or segment in self.conversations.running
                    or segment in self.conversations.pending
                ):
                    raise PermissionError("child_run_duplicate_or_active")
                segment_owner = _read_owned(self.storage, settings, segment, actor)
                if any(
                    segment_owner.get(key) != owner.get(key)
                    for key in (
                        "case_id",
                        "parent_case_id",
                        "principal_id",
                        "target",
                        "context_sha256",
                        "authority_sha256",
                        "task_sha256",
                    )
                ):
                    raise PermissionError("child_run_binding_invalid")
                try:
                    os.lstat(self.storage / "attachments" / segment)
                except FileNotFoundError:
                    pass
                else:
                    raise PermissionError("child_run_external_dependency")
                children[segment] = self._inventory_child_directory(
                    runs, segment, depth=depths[segment]
                )
            try:
                os.lstat(self.storage / "attachments" / run_id)
            except FileNotFoundError:
                pass
            else:
                raise PermissionError("child_run_external_dependency")
            children[run_id] = self._inventory_child_directory(runs, run_id, depth=0)
            snapshot.verify()
        return children

    def _inventory_child_directory(self, runs, run_id, *, depth):
        from beeagent_module.integrations.beescan.detection_runner import read_regular

        run_fd = open_child(runs, run_id, private=True)
        try:
            root_stat = os.fstat(run_fd)
            if root_stat.st_dev != os.fstat(runs).st_dev or set(os.listdir(run_fd)) != {
                "module-beescan"
            }:
                raise PermissionError("child_run_structure_invalid")
            module = open_child(run_fd, "module-beescan", private=True)
            try:
                module_stat = os.fstat(module)
                names = os.listdir(module)
                if module_stat.st_dev != root_stat.st_dev or len(names) > 512:
                    raise PermissionError("child_run_structure_invalid")
                inventory = {}
                for name in names:
                    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name) is None:
                        raise PermissionError("child_run_structure_invalid")
                    raw = read_regular(
                        name, limit=16777216, dir_fd=module, owner_uid=os.getuid()
                    )
                    info = os.stat(name, dir_fd=module, follow_symlinks=False)
                    if info.st_dev != module_stat.st_dev:
                        raise PermissionError("child_run_structure_invalid")
                    inventory[name] = {
                        "dev": info.st_dev,
                        "ino": info.st_ino,
                        "size": info.st_size,
                        "mtime_ns": info.st_mtime_ns,
                        "ctime_ns": info.st_ctime_ns,
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    }
                result = {
                    "root": {"dev": root_stat.st_dev, "ino": root_stat.st_ino},
                    "module": {"dev": module_stat.st_dev, "ino": module_stat.st_ino},
                    "files": inventory,
                    "depth": depth,
                }
            finally:
                os.close(module)
        finally:
            os.close(run_fd)
        return result

    def _delete_child_runs(
        self, runs, children, *, dry_run=False, require_absent=False
    ):
        from beeagent_module.integrations.beescan.detection_runner import read_regular

        if type(children) is not dict or len(children) > 128:
            raise PermissionError("child_inventory_invalid")
        for run_id, saved in sorted(
            children.items(),
            key=lambda entry: (
                -entry[1].get("depth", 0) if isinstance(entry[1], dict) else 0
            ),
        ):
            if (
                type(run_id) is not str
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", run_id) is None
                or type(saved) is not dict
                or set(saved)
                not in (
                    {"root", "module", "files"},
                    {"root", "module", "files", "depth"},
                )
                or type(saved.get("depth", 0)) is not int
                or not 0 <= saved.get("depth", 0) <= 128
                or type(saved["files"]) is not dict
            ):
                raise PermissionError("child_inventory_invalid")
            try:
                root = open_child(runs, run_id, private=True)
            except FileNotFoundError:
                continue
            try:
                info = os.fstat(root)
                if (
                    require_absent
                    or {"dev": info.st_dev, "ino": info.st_ino} != saved["root"]
                    or set(os.listdir(root)) - {"module-beescan"}
                ):
                    raise PermissionError("child_inventory_changed")
                try:
                    module = open_child(root, "module-beescan", private=True)
                except FileNotFoundError:
                    module = None
                if module is not None:
                    try:
                        info = os.fstat(module)
                        if {"dev": info.st_dev, "ino": info.st_ino} != saved["module"]:
                            raise PermissionError("child_inventory_changed")
                        names = set(os.listdir(module))
                        if names - set(saved["files"]):
                            raise PermissionError("child_inventory_changed")
                        for name in names:
                            if (
                                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name)
                                is None
                            ):
                                raise PermissionError("child_inventory_invalid")
                            data = read_regular(
                                name,
                                limit=16777216,
                                dir_fd=module,
                                owner_uid=os.getuid(),
                            )
                            info = os.stat(name, dir_fd=module, follow_symlinks=False)
                            actual = {
                                "dev": info.st_dev,
                                "ino": info.st_ino,
                                "size": info.st_size,
                                "mtime_ns": info.st_mtime_ns,
                                "ctime_ns": info.st_ctime_ns,
                                "sha256": hashlib.sha256(data).hexdigest(),
                            }
                            if actual != saved["files"][name]:
                                raise PermissionError("child_inventory_changed")
                        if not dry_run:
                            for name in sorted(
                                names, key=lambda item: (item != "web_owner.json", item)
                            ):
                                info = os.stat(
                                    name, dir_fd=module, follow_symlinks=False
                                )
                                expected = saved["files"][name]
                                if (
                                    not stat.S_ISREG(info.st_mode)
                                    or info.st_nlink != 1
                                    or info.st_dev != expected["dev"]
                                    or info.st_ino != expected["ino"]
                                    or info.st_ctime_ns != expected["ctime_ns"]
                                ):
                                    raise PermissionError("child_inventory_changed")
                                os.unlink(name, dir_fd=module)
                                os.fsync(module)
                    finally:
                        os.close(module)
                    if not dry_run:
                        info = os.stat(
                            "module-beescan", dir_fd=root, follow_symlinks=False
                        )
                        if (
                            not stat.S_ISDIR(info.st_mode)
                            or {"dev": info.st_dev, "ino": info.st_ino}
                            != saved["module"]
                        ):
                            raise PermissionError("child_inventory_changed")
                        os.rmdir("module-beescan", dir_fd=root)
                        os.fsync(root)
            finally:
                os.close(root)
            if not dry_run:
                info = os.stat(run_id, dir_fd=runs, follow_symlinks=False)
                if (
                    not stat.S_ISDIR(info.st_mode)
                    or {"dev": info.st_dev, "ino": info.st_ino} != saved["root"]
                ):
                    raise PermissionError("child_inventory_changed")
                os.rmdir(run_id, dir_fd=runs)
                os.fsync(runs)

    def _inventory_case_attachments(self, state):
        from beeagent_module.integrations.beescan.detection_runner import read_regular

        intents = state["attachment_intents"]
        completed = {item["storage_run"]: item for item in state["attachments"]}
        if set(completed) - set(intents) or len(intents) > 10000:
            raise PermissionError("attachment_ownership_unconfirmed")
        result = {}
        try:
            root = open_directory(self.storage / "attachments")
        except FileNotFoundError:
            if completed:
                raise PermissionError("attachment_missing")
            return {key: None for key in intents}
        try:
            for name, intent in intents.items():
                if re.fullmatch(r"web-upload-[0-9a-f]{40}", name) is None:
                    raise PermissionError("attachment_ownership_unconfirmed")
                try:
                    directory = open_child(root, name, private=True)
                except FileNotFoundError:
                    if intent["status"] == "complete":
                        raise PermissionError("attachment_missing")
                    result[name] = None
                    continue
                try:
                    info = os.fstat(directory)
                    if info.st_dev != os.fstat(root).st_dev:
                        raise PermissionError("attachment_filesystem_boundary")
                    files = {}
                    names = os.listdir(directory)
                    if len(names) > 32:
                        raise PermissionError("attachment_structure_invalid")
                    for filename in names:
                        if not re.fullmatch(
                            r"(?:att-[0-9a-f]{24}\.bin|attachment_manifest\.json|\.att_(?:blob|manifest)\.[A-Za-z0-9_-]{6,32})",
                            filename,
                        ):
                            raise PermissionError("attachment_structure_invalid")
                        raw = read_regular(
                            filename,
                            limit=2097152,
                            dir_fd=directory,
                            owner_uid=os.getuid(),
                        )
                        item = os.stat(
                            filename, dir_fd=directory, follow_symlinks=False
                        )
                        if item.st_dev != info.st_dev:
                            raise PermissionError("attachment_filesystem_boundary")
                        files[filename] = {
                            "dev": item.st_dev,
                            "ino": item.st_ino,
                            "size": item.st_size,
                            "mtime_ns": item.st_mtime_ns,
                            "ctime_ns": item.st_ctime_ns,
                            "sha256": hashlib.sha256(raw).hexdigest(),
                        }
                    if intent["status"] == "complete":
                        for item in completed[name]["items"]:
                            digest_value = item["sha256"]
                            blob = "att-" + digest_value[:24] + ".bin"
                            if files.get(blob, {}).get("sha256") != digest_value:
                                raise PermissionError("attachment_content_changed")
                        if "attachment_manifest.json" not in files:
                            raise PermissionError("attachment_missing")
                    result[name] = {
                        "dev": info.st_dev,
                        "ino": info.st_ino,
                        "files": files,
                    }
                finally:
                    os.close(directory)
        finally:
            os.close(root)
        return result

    def _delete_case_attachments(
        self, inventory, *, dry_run=False, require_absent=False
    ):
        from beeagent_module.integrations.beescan.detection_runner import read_regular

        if type(inventory) is not dict or len(inventory) > 10000:
            raise PermissionError("attachment_inventory_invalid")
        try:
            root = open_directory(self.storage / "attachments")
        except FileNotFoundError:
            return
        try:
            for name, entry in inventory.items():
                if (
                    type(name) is not str
                    or re.fullmatch(r"web-upload-[0-9a-f]{40}", name) is None
                ):
                    raise PermissionError("attachment_inventory_invalid")
                try:
                    directory = open_child(root, name, private=True)
                except FileNotFoundError:
                    continue
                try:
                    if (
                        require_absent
                        or entry is None
                        or type(entry) is not dict
                        or set(entry) != {"dev", "ino", "files"}
                    ):
                        raise PermissionError("attachment_inventory_changed")
                    info = os.fstat(directory)
                    if (
                        info.st_dev != entry["dev"]
                        or info.st_ino != entry["ino"]
                        or type(entry["files"]) is not dict
                    ):
                        raise PermissionError("attachment_inventory_changed")
                    names = set(os.listdir(directory))
                    if names - set(entry["files"]):
                        raise PermissionError("attachment_inventory_changed")
                    for filename in names:
                        if not re.fullmatch(
                            r"(?:att-[0-9a-f]{24}\.bin|attachment_manifest\.json|\.att_(?:blob|manifest)\.[A-Za-z0-9_-]{6,32})",
                            filename,
                        ):
                            raise PermissionError("attachment_inventory_invalid")
                        data = read_regular(
                            filename,
                            limit=2097152,
                            dir_fd=directory,
                            owner_uid=os.getuid(),
                        )
                        info = os.stat(
                            filename, dir_fd=directory, follow_symlinks=False
                        )
                        actual = {
                            "dev": info.st_dev,
                            "ino": info.st_ino,
                            "size": info.st_size,
                            "mtime_ns": info.st_mtime_ns,
                            "ctime_ns": info.st_ctime_ns,
                            "sha256": hashlib.sha256(data).hexdigest(),
                        }
                        if actual != entry["files"][filename]:
                            raise PermissionError("attachment_inventory_changed")
                    if not dry_run:
                        for filename in sorted(
                            names, key=lambda item: (not item.endswith(".bin"), item)
                        ):
                            info = os.stat(
                                filename, dir_fd=directory, follow_symlinks=False
                            )
                            saved = entry["files"][filename]
                            if (
                                not stat.S_ISREG(info.st_mode)
                                or info.st_nlink != 1
                                or info.st_dev != saved["dev"]
                                or info.st_ino != saved["ino"]
                                or info.st_ctime_ns != saved["ctime_ns"]
                            ):
                                raise PermissionError("attachment_inventory_changed")
                            os.unlink(filename, dir_fd=directory)
                            os.fsync(directory)
                finally:
                    os.close(directory)
                if not dry_run:
                    info = os.stat(name, dir_fd=root, follow_symlinks=False)
                    if (
                        not stat.S_ISDIR(info.st_mode)
                        or info.st_dev != entry["dev"]
                        or info.st_ino != entry["ino"]
                    ):
                        raise PermissionError("attachment_inventory_changed")
                    os.rmdir(name, dir_fd=root)
                    os.fsync(root)
        finally:
            os.close(root)

    @staticmethod
    def _delete_manifest_name(case_id):
        return ".delete-" + case_id + ".json"

    def ensure_case_not_deleting(self, case_id):
        try:
            os.lstat(self.storage / "runs" / self._delete_manifest_name(case_id))
        except FileNotFoundError:
            return
        raise PermissionError("case_deletion_in_progress")

    def _publish_delete_manifest(
        self, runs, case_id, value, settings, *, replace=False
    ):
        from beeagent_module.integrations.beescan.detection_runner import read_regular

        name = self._delete_manifest_name(case_id)
        temporary = ".delete-pending-" + secrets.token_hex(16)
        data = json.dumps(
            {"value": value, "signature": _sign(settings, value)}, sort_keys=True
        ).encode()
        if len(data) > 4194304:
            raise ValueError("delete_manifest_too_large")
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=runs,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if replace:
                os.replace(temporary, name, src_dir_fd=runs, dst_dir_fd=runs)
            else:
                try:
                    os.stat(name, dir_fd=runs, follow_symlinks=False)
                except FileNotFoundError:
                    os.rename(temporary, name, src_dir_fd=runs, dst_dir_fd=runs)
                else:
                    raise PermissionError("delete_manifest_already_exists")
            os.fsync(runs)
            if (
                read_regular(name, limit=4194304, dir_fd=runs, owner_uid=os.getuid())
                != data
            ):
                raise PermissionError("delete_manifest_readback_failed")
        finally:
            try:
                os.unlink(temporary, dir_fd=runs)
            except FileNotFoundError:
                pass

    def _resume_conversation_delete(
        self, runs, case_id, actor, nonce, settings, *, locked=False
    ):
        from beeagent_module.integrations.beescan.detection_runner import read_regular

        name = self._delete_manifest_name(case_id)
        record = json.loads(
            read_regular(name, limit=4194304, dir_fd=runs, owner_uid=os.getuid())
        )
        value = record.get("value")
        if (
            set(record) != {"value", "signature"}
            or type(value) is not dict
            or set(value)
            not in (
                {
                    "case_id",
                    "owner",
                    "nonce_sha256",
                    "state",
                    "files",
                    "case",
                    "module",
                },
                {
                    "case_id",
                    "owner",
                    "nonce_sha256",
                    "state",
                    "files",
                    "case",
                    "module",
                    "attachments",
                    "workspace",
                },
                {
                    "case_id",
                    "owner",
                    "nonce_sha256",
                    "state",
                    "files",
                    "case",
                    "module",
                    "attachments",
                    "workspace",
                    "children",
                },
                {
                    "case_id",
                    "owner",
                    "nonce_sha256",
                    "state",
                    "files",
                    "case",
                    "module",
                    "attachments",
                    "workspace",
                    "children",
                    "reviews",
                    "human_intents",
                },
            )
            or value["case_id"] != case_id
            or value["owner"] != actor["user_id"]
            or value["state"] not in {"deleting", "complete"}
            or not hmac.compare_digest(str(record["signature"]), _sign(settings, value))
            or not hmac.compare_digest(
                str(value["nonce_sha256"]), hashlib.sha256(nonce.encode()).hexdigest()
            )
            or type(value["files"]) is not dict
            or not value["files"]
        ):
            raise PermissionError("delete_manifest_invalid")
        for filename, identity in value["files"].items():
            if (
                not re.fullmatch(
                    r"(?:web_owner\.json|web_metadata\.json|conversation_head\.json|"
                    r"conversation-[0-9]{8}\.json|egress_lifecycle\.json|login-post-[0-9a-f]{32}\.json)",
                    filename,
                )
                or type(identity) is not dict
                or set(identity)
                != {"dev", "ino", "size", "mtime_ns", "ctime_ns", "sha256"}
            ):
                raise PermissionError("delete_manifest_invalid")
        self._delete_case_attachments(value.get("attachments", {}), dry_run=True)
        self._delete_child_runs(runs, value.get("children", {}), dry_run=True)
        self._delete_child_runs(runs, value.get("reviews", {}), dry_run=True)
        self._delete_human_intents(runs, value.get("human_intents", {}), dry_run=True)
        if value["state"] == "complete":
            self._delete_case_attachments(
                value.get("attachments", {}), require_absent=True
            )
            self._delete_child_runs(
                runs, value.get("children", {}), require_absent=True
            )
            self._delete_child_runs(runs, value.get("reviews", {}), require_absent=True)
            self._delete_human_intents(
                runs, value.get("human_intents", {}), require_absent=True
            )
            try:
                os.stat(case_id, dir_fd=runs, follow_symlinks=False)
            except FileNotFoundError:
                return {"case_id": case_id, "deleted": True}
            raise PermissionError("case_deletion_incomplete")
        try:
            case = open_child(runs, case_id, private=True)
        except FileNotFoundError:
            case = None
        if case is not None:
            try:
                info = os.fstat(case)
                if {"dev": info.st_dev, "ino": info.st_ino} != value["case"]:
                    raise PermissionError("case_directory_changed")
                if set(os.listdir(case)) - {"module-beescan"}:
                    raise PermissionError("unexpected_case_structure")
                try:
                    module = open_child(case, "module-beescan", private=True)
                except FileNotFoundError:
                    module = None
                if module is not None:
                    try:
                        if not locked:
                            fcntl.flock(module, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        info = os.fstat(module)
                        if {"dev": info.st_dev, "ino": info.st_ino} != value["module"]:
                            raise PermissionError("case_directory_changed")
                        present = set(os.listdir(module))
                        workspace = value.get("workspace")
                        if (
                            present
                            - set(value["files"])
                            - ({"workspace"} if workspace else set())
                        ):
                            raise PermissionError("unexpected_case_artifact")
                        if self.reload_settings() != settings:
                            raise PermissionError("case_authority_changed")
                        if "workspace" in present:
                            directory = open_child(module, "workspace", private=True)
                            try:
                                info = os.fstat(directory)
                                if {
                                    "dev": info.st_dev,
                                    "ino": info.st_ino,
                                } != workspace or os.listdir(directory):
                                    raise PermissionError(
                                        "unexpected_terminal_workspace"
                                    )
                            finally:
                                os.close(directory)
                            present.remove("workspace")
                        for filename in sorted(present):
                            data = read_regular(
                                filename,
                                limit=131072,
                                dir_fd=module,
                                owner_uid=os.getuid(),
                            )
                            info = os.stat(
                                filename, dir_fd=module, follow_symlinks=False
                            )
                            expected = value["files"][filename]
                            if (
                                not stat.S_ISREG(info.st_mode)
                                or info.st_uid != os.getuid()
                                or info.st_nlink != 1
                                or info.st_dev != expected["dev"]
                                or info.st_ino != expected["ino"]
                                or info.st_size != expected["size"]
                                or info.st_mtime_ns != expected["mtime_ns"]
                                or info.st_ctime_ns != expected["ctime_ns"]
                                or hashlib.sha256(data).hexdigest()
                                != expected["sha256"]
                            ):
                                raise PermissionError("case_artifact_changed")
                        self._delete_child_runs(runs, value.get("reviews", {}))
                        self._delete_human_intents(runs, value.get("human_intents", {}))
                        self._delete_child_runs(runs, value.get("children", {}))
                        self._delete_case_attachments(value.get("attachments", {}))
                        if workspace:
                            try:
                                info = os.stat(
                                    "workspace", dir_fd=module, follow_symlinks=False
                                )
                                if (
                                    not stat.S_ISDIR(info.st_mode)
                                    or {"dev": info.st_dev, "ino": info.st_ino}
                                    != workspace
                                ):
                                    raise PermissionError(
                                        "unexpected_terminal_workspace"
                                    )
                                os.rmdir("workspace", dir_fd=module)
                                os.fsync(module)
                            except FileNotFoundError:
                                pass
                        for filename in sorted(
                            present, key=lambda item: (item != "web_owner.json", item)
                        ):
                            info = os.stat(
                                filename, dir_fd=module, follow_symlinks=False
                            )
                            expected = value["files"][filename]
                            if (
                                not stat.S_ISREG(info.st_mode)
                                or info.st_uid != os.getuid()
                                or info.st_nlink != 1
                                or info.st_dev != expected["dev"]
                                or info.st_ino != expected["ino"]
                                or info.st_size != expected["size"]
                                or info.st_mtime_ns != expected["mtime_ns"]
                                or info.st_ctime_ns != expected["ctime_ns"]
                            ):
                                raise PermissionError("case_artifact_changed")
                            os.unlink(filename, dir_fd=module)
                            os.fsync(module)
                    finally:
                        os.close(module)
                    entry = os.stat(
                        "module-beescan", dir_fd=case, follow_symlinks=False
                    )
                    if (
                        not stat.S_ISDIR(entry.st_mode)
                        or {"dev": entry.st_dev, "ino": entry.st_ino} != value["module"]
                    ):
                        raise PermissionError("case_directory_changed")
                    os.rmdir("module-beescan", dir_fd=case)
                    os.fsync(case)
            finally:
                os.close(case)
            entry = os.stat(case_id, dir_fd=runs, follow_symlinks=False)
            if (
                not stat.S_ISDIR(entry.st_mode)
                or {"dev": entry.st_dev, "ino": entry.st_ino} != value["case"]
            ):
                raise PermissionError("case_directory_changed")
            os.rmdir(case_id, dir_fd=runs)
            os.fsync(runs)
        try:
            os.stat(case_id, dir_fd=runs, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise OSError("case_deletion_incomplete")
        self._delete_case_attachments(value.get("attachments", {}), require_absent=True)
        self._delete_child_runs(runs, value.get("children", {}), require_absent=True)
        self._delete_child_runs(runs, value.get("reviews", {}), require_absent=True)
        self._delete_human_intents(
            runs, value.get("human_intents", {}), require_absent=True
        )
        if value["state"] != "complete":
            self._publish_delete_manifest(
                runs, case_id, {**value, "state": "complete"}, settings, replace=True
            )
        return {"case_id": case_id, "deleted": True}

    def _publish_metadata(self, case_id, record):
        from beeagent_module.integrations.beescan.detection_runner import read_regular

        directory = open_directory(self.storage / "runs" / case_id / "module-beescan")
        temporary = "web-metadata-" + secrets.token_hex(16) + ".pending"
        try:
            try:
                previous = os.stat(
                    "web_metadata.json", dir_fd=directory, follow_symlinks=False
                )
                if (
                    not stat.S_ISREG(previous.st_mode)
                    or previous.st_nlink != 1
                    or previous.st_uid != os.getuid()
                ):
                    raise PermissionError("unsafe_web_metadata")
            except FileNotFoundError:
                pass
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(json.dumps(record, sort_keys=True).encode())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(
                temporary,
                "web_metadata.json",
                src_dir_fd=directory,
                dst_dir_fd=directory,
            )
            os.fsync(directory)
            if (
                json.loads(
                    read_regular(
                        "web_metadata.json",
                        limit=131072,
                        dir_fd=directory,
                        owner_uid=os.getuid(),
                    )
                )
                != record
            ):
                raise OSError("web_metadata_readback_failed")
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
            os.close(directory)
