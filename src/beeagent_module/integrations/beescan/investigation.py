import hashlib
import hmac
import json
import logging
import math
import os
import re
import stat
import time
import unicodedata
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from html.parser import HTMLParser
from ipaddress import ip_address, ip_network
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

import yaml

from beeagent_module.core.ai_profiles import resolve_ai_profile
from beeagent_module.core.ai_transport import call_structured_ai
from beeagent_module.core.artifact_api import ArtifactAPI
from beeagent_module.core.module_contract import AuthorityLevel
from beeagent_module.core.paths import get_project_root
from beeagent_module.core.runtime_context import (
    RuntimeContext,
    generate_run_id,
    generate_session_id,
)
from beeagent_module.integrations.beescan import local_cli
from beeagent_module.integrations.beescan.capture_worker import (
    RESPONSE_FAILURES,
    ResponseLengthExceeded,
)
from beeagent_module.integrations.beescan.policy import ProbePolicy

LAB_NETWORKS = tuple(
    ip_network(network)
    for network in (
        "127.0.0.0/8",
        "::1/128",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "2001:db8::/32",
    )
)


def _authority_digest(settings: dict[str, Any]) -> str:
    from beeagent_module.integrations.beescan.case_state import digest

    projection = deepcopy(settings["beescan"])
    adaptive = projection.get("investigation", {}).get("adaptive")
    if type(adaptive) is dict:
        for key in ("max_steps", "max_requests", "max_depth"):
            adaptive.pop(key, None)
    return digest(projection)


def _general_entries_parent_first(entries):
    return sorted(entries, key=lambda entry: entry["surface"]["depth"])


def _replace_general_entry(previous_case, relative_url):
    entries = previous_case.get("entries", [])
    replaced = [
        entry
        for entry in entries
        if entry.get("surface", {}).get("relative_url") == relative_url
    ]
    history = [*previous_case.get("selection_history", []), *replaced]
    unique_history = []
    seen = set()
    for entry in history:
        source = entry.get("source", {})
        identity = (entry.get("segment_run_id"), source.get("run_id"))
        if identity not in seen:
            unique_history.append(entry)
            seen.add(identity)
    return {
        **previous_case,
        "entries": [
            entry
            for entry in entries
            if entry.get("surface", {}).get("relative_url") != relative_url
        ],
        "selection_history": unique_history,
    }


def _source_bound_general_decisions(decisions, resources, selection_history=()):
    action_ids = {resource.action_id for resource in resources}
    for entry in selection_history:
        surface = entry.get("surface", {}) if type(entry) is dict else {}
        for resource in surface.get("resources", []) if type(surface) is dict else []:
            if type(resource) is dict:
                try:
                    from beescan.domain.general_investigation import Resource

                    action_ids.add(
                        Resource(
                            **{
                                **resource,
                                "evidence_refs": tuple(resource["evidence_refs"]),
                            }
                        ).action_id
                    )
                except KeyError, TypeError, ValueError:
                    continue
    return [
        decision
        for decision in decisions
        if decision.get("action_id") is None or decision.get("action_id") in action_ids
    ]


def _expired_query_fallback(
    pending, status_code, response_path, selected_path, source_path
):
    if (
        pending is not None
        and status_code in {404, 410}
        and response_path == source_path
        and selected_path == source_path
    ):
        return pending
    return None


@dataclass(frozen=True)
class InvestigationPolicy:
    transport: ProbePolicy
    discovery: bool
    baseline: bool
    mutation: bool
    method: str
    mutation_profile: str
    request_budget: int

    @classmethod
    def from_config(cls, config):
        if type(config) is not dict or set(config) != set(cls.__dataclass_fields__):
            raise ValueError("invalid_investigation_approval")
        values = dict(config)
        values["transport"] = ProbePolicy.from_config(values["transport"])
        return cls(**values)

    def __post_init__(self):
        if (
            any(
                type(value) is not bool
                for value in (self.discovery, self.baseline, self.mutation)
            )
            or self.method != "GET"
            or self.mutation_profile != "numeric_invalid_v1"
            or type(self.request_budget) is not int
            or self.request_budget != 3
            or self.transport.network_namespace != "/beeagent-managed/ns/net"
            or self.transport.user_namespace != "/beeagent-managed/ns/user"
        ):
            raise ValueError("invalid_investigation_approval")

    def authorize(self, target, *, at):
        if not all((self.discovery, self.baseline, self.mutation)):
            raise PermissionError("investigation_not_approved")
        if target != self.transport.origin:
            raise PermissionError("target_not_approved")
        self.transport.authorize(
            self.transport.intent(), operator_uid=os.getuid(), at=at
        )


def named_ai_profile(settings, *, require_key=True):
    config = settings["beescan"]["investigation"]
    if "ai_profile" in config and config["ai_profile"] is None:
        raise ValueError("invalid_investigation_ai_profile")
    try:
        _, selected = resolve_ai_profile(settings, config.get("ai_profile"))
    except RuntimeError:
        raise ValueError("invalid_investigation_ai_profile") from None
    parsed = urlsplit(selected["base_url"])
    if (
        selected["provider"] not in {"openai_responses", "openai_compatible"}
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.port is not None
        and not 1 <= parsed.port <= 65535
        or any(ord(c) < 33 or ord(c) > 126 for c in selected["base_url"])
        or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", selected["api_key_env"])
    ):
        raise ValueError("invalid_investigation_ai_profile")
    if require_key and not os.getenv(selected["api_key_env"], "").strip():
        raise ValueError("investigation_ai_key_missing")
    return selected


def validate_investigation_settings(
    settings, *, validate_contracts=True, require_ai_key=True
):
    beescan = settings.get("beescan", {})
    if "investigation" not in beescan:
        return
    config = beescan["investigation"]
    limits = {
        "task_bytes_max": (128, 16384),
        "task_chars_max": (32, 4000),
        "timeout_seconds": (1, 60),
        "input_chars_max": (512, 16000),
        "output_chars_max": (128, 4000),
        "body_bytes_max": (1024, 73728),
    }
    if (
        type(config) is not dict
        or type(require_ai_key) is not bool
        or set(config)
        - {
            "local_lab_enabled",
            "ai_profile",
            "trusted_local_enabled",
            "adaptive",
            "web",
            "login_bootstrap",
        }
        != {"enabled", "approval", *limits}
        or type(config["enabled"]) is not bool
        or type(config.get("local_lab_enabled", False)) is not bool
        or type(config.get("trusted_local_enabled", False)) is not bool
    ):
        raise RuntimeError("Invalid beescan.investigation settings")
    if "login_bootstrap" in config:
        login_bootstrap = config["login_bootstrap"]
        if (
            type(login_bootstrap) is not dict
            or "enabled" not in login_bootstrap
            or set(login_bootstrap)
            - {
                "enabled",
                "id_trusted",
                "post_approvals",
                "target_post_approvals",
                "engagement_grants",
            }
            or type(login_bootstrap["enabled"]) is not bool
        ):
            raise RuntimeError("Invalid beescan.investigation.login_bootstrap settings")
        if login_bootstrap["enabled"]:
            try:
                from beeagent_module.integrations.beescan.login_bootstrap import (
                    validate_post_approvals,
                    validate_trusted_operator,
                )

                validate_post_approvals(login_bootstrap)
                validate_trusted_operator(settings, login_bootstrap)
            except ValueError, TypeError, KeyError, ImportError:
                raise RuntimeError(
                    "Invalid beescan.investigation.login_bootstrap settings"
                ) from None
    for key, (low, high) in limits.items():
        if type(config[key]) is not int or not low <= config[key] <= high:
            raise RuntimeError("Invalid beescan.investigation limits")
    if "adaptive" in config:
        adaptive = config["adaptive"]
        if (
            type(adaptive) is not dict
            or set(adaptive) - {"max_depth"} != {"enabled", "max_steps", "max_requests"}
            or "max_depth" in adaptive
            and (
                type(adaptive["max_depth"]) is not int
                or not 1 <= adaptive["max_depth"] <= 7
            )
            or type(adaptive["enabled"]) is not bool
            or type(adaptive["max_steps"]) is not int
            or not 1 <= adaptive["max_steps"] <= 32
            or type(adaptive["max_requests"]) is not int
            or not 1 <= adaptive["max_requests"] <= 32
            or adaptive["enabled"]
            and config.get("trusted_local_enabled") is not True
            and not (
                config.get("web", {}).get("enabled") is True
                and "target_policy" in beescan
            )
        ):
            raise RuntimeError("Invalid beescan.investigation.adaptive settings")
    if config["approval"] is not None and type(config["approval"]) is not dict:
        raise RuntimeError("Invalid beescan.investigation approval")
    from beeagent_module.integrations.beescan.web import validate_web_settings

    validate_web_settings(settings)
    active = config["enabled"] or config.get("trusted_local_enabled", False)
    if active:
        enabled = any(
            item.get("id") == "beescan" and item.get("enabled") is True
            for item in settings.get("modules", {}).get("registry", [])
        )
        if not enabled:
            raise RuntimeError("BeeScan investigation requires independent approval")
    try:
        named_ai_profile(settings, require_key=active and require_ai_key)
        if validate_contracts and config["approval"] is not None:
            InvestigationPolicy.from_config(config["approval"])
    except ImportError, KeyError, TypeError, ValueError:
        raise RuntimeError(
            "Invalid beescan.investigation contract or AI profile"
        ) from None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _json(raw):
    try:
        return json.loads(raw, object_pairs_hook=_unique)
    except ValueError, UnicodeError, RecursionError:
        raise ValueError("invalid_investigation_json") from None


def _optional_assistance_deadline(deadline):
    now = time.monotonic()
    remaining = deadline - now
    if remaining <= 0:
        return None
    return now + remaining * 0.25


def read_task(path, config):
    path = Path(path)
    if ".." in path.parts or not path.name or len(str(path)) > 4096:
        raise ValueError("unsafe_task_path")
    parts = path.parts[1:] if path.is_absolute() else path.parts
    directory = os.open(
        "/" if path.is_absolute() else ".", os.O_RDONLY | os.O_DIRECTORY
    )
    try:
        for part in parts[:-1]:
            next_directory = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            os.close(directory)
            directory = next_directory
        descriptor = os.open(
            parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory,
        )
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_uid != os.getuid()
                or before.st_mode & 0o077
                or before.st_nlink != 1
                or not 1 <= before.st_size <= config["task_bytes_max"]
            ):
                raise ValueError("unsafe_task_file")
            raw = stream.read(config["task_bytes_max"] + 1)
            after = os.fstat(stream.fileno())
            if (
                any(
                    getattr(after, key) != getattr(before, key)
                    for key in (
                        "st_dev",
                        "st_ino",
                        "st_size",
                        "st_uid",
                        "st_mode",
                        "st_nlink",
                        "st_mtime_ns",
                        "st_ctime_ns",
                    )
                )
                or len(raw) != before.st_size
            ):
                raise ValueError("task_file_changed")
    finally:
        os.close(directory)
    return validate_task(_json(raw), config)


@dataclass(frozen=True)
class InvestigationTask:
    target: str
    task: str

    def __getitem__(self, key):
        if key not in {"target", "task"}:
            raise KeyError(key)
        return getattr(self, key)


def validate_task(value, config):
    if type(value) is not dict or set(value) != {"target", "task"}:
        raise ValueError("invalid_task_schema")
    if (
        type(value["target"]) is not str
        or len(value["target"]) > 2048
        or type(value["task"]) is not str
        or not value["task"].strip()
        or not 1 <= len(value["task"]) <= config["task_chars_max"]
        or any(
            unicodedata.category(c).startswith("C")
            for c in value["task"] + value["target"]
        )
    ):
        raise ValueError("invalid_task_schema")
    from beescan.domain.locators import canonical_locator
    from beescan.domain.models import TargetKind

    canonical_locator(TargetKind.URL, value["target"])
    return InvestigationTask(value["target"], value["task"])


def _prompt(settings, name, facts):
    path = get_project_root() / settings["ai"]["prompts"]["path"]
    prompt = yaml.safe_load(path.read_text(encoding="utf-8"))["beescan"][name]
    result = (
        prompt["system"]
        + "\n"
        + prompt["user"].replace(
            "{facts_json}", json.dumps(facts, ensure_ascii=False, sort_keys=True)
        )
    )
    if len(result) > settings["beescan"]["investigation"]["input_chars_max"]:
        raise ValueError("investigation_ai_input_limit")
    return result


def _ai(
    settings,
    name,
    facts,
    schema,
    logger,
    *,
    deadline=None,
    on_call=None,
    diagnostic_sink=None,
):
    config = settings["beescan"]["investigation"]
    if isinstance(diagnostic_sink, dict):
        diagnostic_sink.clear()
        diagnostic_sink.update(
            category="runtime_dependency_unavailable",
            reason_code="runtime_dependency_unavailable",
            http_status=None,
        )
    try:
        profile = named_ai_profile(settings)
    except ValueError as exc:
        code = str(exc)
        if code == "investigation_ai_key_missing":
            category, reason = "missing_ai_credential", "credential_missing"
        else:
            category, reason = "invalid_profile", "profile_invalid"
        if isinstance(diagnostic_sink, dict):
            diagnostic_sink.update(category=category, reason_code=reason)
        raise
    except ImportError:
        if isinstance(diagnostic_sink, dict):
            diagnostic_sink.update(
                category="runtime_dependency_unavailable",
                reason_code="runtime_dependency_unavailable",
            )
        raise
    private_logger = logging.Logger("beescan.ai.private")
    private_logger.addHandler(logging.NullHandler())
    timeout = config["timeout_seconds"]
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            if isinstance(diagnostic_sink, dict):
                diagnostic_sink.update(
                    category="timeout", reason_code="deadline_expired"
                )
            raise TimeoutError("investigation_deadline")
    try:
        prompt = _prompt(settings, name, facts)
    except ImportError:
        if isinstance(diagnostic_sink, dict):
            diagnostic_sink.update(
                category="runtime_dependency_unavailable",
                reason_code="runtime_dependency_unavailable",
            )
        raise
    except OSError, KeyError, TypeError, ValueError, yaml.YAMLError:
        if isinstance(diagnostic_sink, dict):
            diagnostic_sink.update(
                category="prompt_validation_failure",
                reason_code="prompt_invalid",
            )
        raise
    if on_call is not None:
        on_call()
    diagnostics = {}
    raw = call_structured_ai(
        prompt=prompt,
        provider=profile["provider"],
        model=profile["model"],
        api_key=os.getenv(profile["api_key_env"], ""),
        base_url=profile["base_url"],
        timeout_seconds=timeout,
        max_output_tokens=max(1, config["output_chars_max"] // 4),
        temperature=0.0,
        responses_text_format={
            "type": "json_schema",
            "name": name,
            "strict": True,
            "schema": schema,
        },
        output_chars_max=config["output_chars_max"],
        logger=private_logger,
        reasoning_enabled=(
            False
            if name in {"conversation_ask", "conversation_intent"}
            and urlsplit(profile["base_url"]).hostname == "openrouter.ai"
            else None
        ),
        diagnostics=diagnostics,
    )
    if isinstance(diagnostic_sink, dict):
        category = diagnostics.get(
            "category", "success" if raw else "invalid_json_schema"
        )
        reason_code = diagnostics.get("reason_code", "invalid_response")
        if category == "configuration":
            category, reason_code = "invalid_profile", "profile_invalid"
        diagnostic_sink.clear()
        diagnostic_sink.update(
            category=category,
            reason_code=reason_code,
            http_status=diagnostics.get("http_status"),
        )
    if type(raw) is not str or not 1 <= len(raw) <= config["output_chars_max"]:
        category = diagnostics.get("category", "unavailable")
        logger.warning(
            "BeeScan AI failure: category=%s http_status=%s",
            category,
            diagnostics.get("http_status"),
        )
        raise ValueError("investigation_ai_" + category)
    try:
        return _json(raw)
    except ValueError:
        if isinstance(diagnostic_sink, dict):
            diagnostic_sink.update(
                category="invalid_json_schema",
                reason_code="schema_rejected",
                http_status=diagnostics.get("http_status"),
            )
        raise


def classify_task(settings, task, logger, *, deadline=None):
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["intent"],
        "properties": {
            "intent": {
                "type": "string",
                "enum": [
                    "framework_version_disclosure",
                    "debug_page_secret_disclosure",
                    "unsupported",
                    "ambiguous",
                ],
            }
        },
    }
    plan = _ai(
        settings,
        "task_classification",
        {"task": task},
        schema,
        logger,
        deadline=deadline,
    )
    if (
        type(plan) is not dict
        or set(plan) != {"intent"}
        or type(plan["intent"]) is not str
    ):
        raise ValueError("invalid_investigation_plan")
    if plan["intent"] not in {
        "framework_version_disclosure",
        "debug_page_secret_disclosure",
    }:
        raise ValueError("unsupported_investigation_task")
    return plan["intent"]


def requested_debug_field(task):
    selectors = re.findall(r"(?<![A-Za-z0-9_])field=([^\s,;]*)", task)
    pattern = r"[A-Za-z_][A-Za-z0-9_]{0,63}"
    if not selectors:
        pattern = r"[A-Z_][A-Z0-9_]{1,63}"
        selectors = [
            token.strip("`'\"()[]{}!?").removesuffix(".").strip("`'\"()[]{}!?")
            for token in re.findall(r"[^\s,;]+", task)
            if re.search(r"[A-Z_][A-Z0-9_]+", token)
        ]
    if len(selectors) != 1 or re.fullmatch(pattern, selectors[0]) is None:
        raise ValueError("invalid_requested_field")
    return selectors[0]


def adaptive_objective(settings, task, logger, *, deadline, on_call=None):
    choices = {
        "framework_version_disclosure": ("framework_version_disclosure",),
        "debug_page_secret_disclosure": ("debug_page_secret_disclosure",),
        "supported_disclosures": (
            "framework_version_disclosure",
            "debug_page_secret_disclosure",
        ),
    }
    result = _ai(
        settings,
        "adaptive_objective",
        {"task": task},
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["objective"],
            "properties": {
                "objective": {"type": "string", "enum": [*choices, "unsupported"]}
            },
        },
        logger,
        deadline=deadline,
        on_call=on_call,
    )
    if (
        type(result) is not dict
        or set(result) != {"objective"}
        or type(result["objective"]) is not str
        or result["objective"] not in choices
    ):
        raise ValueError("unsupported_investigation_task")
    return choices[result["objective"]]


def _load_debug_domain(domain):
    import importlib

    module = importlib.import_module("beescan.domain.debug_disclosure")
    module_file = getattr(module, "__file__", None)
    domain_file = getattr(domain, "__file__", None)
    if (
        not isinstance(module_file, str)
        or not isinstance(domain_file, str)
        or Path(module_file).resolve()
        != Path(domain_file).resolve().with_name("debug_disclosure.py")
    ):
        raise ImportError("reviewed_it11_revision_unavailable")
    return module


def explain_result(settings, facts, logger, *, deadline=None):
    allowed = {"status", "framework", "version", "evidence_refs", "disposition"}
    if type(facts) is not dict or set(facts) != allowed:
        raise ValueError("invalid_explanation_facts")
    if (
        type(facts["status"]) is not str
        or facts["status"]
        not in {"match", "no_match", "inconclusive", "refused", "timeout", "error"}
        or type(facts["evidence_refs"]) is not list
        or len(facts["evidence_refs"]) > 12
        or any(
            type(ref) is not str
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", ref) is None
            for ref in facts["evidence_refs"]
        )
    ):
        raise ValueError("invalid_explanation_facts")
    if facts["status"] == "match":
        if (
            type(facts["framework"]) is not str
            or re.fullmatch(r"[A-Za-z][A-Za-z0-9 -]{0,63}", facts["framework"]) is None
            or type(facts["version"]) is not str
            or re.fullmatch(r"[0-9][A-Za-z0-9.-]{0,31}", facts["version"]) is None
            or facts["disposition"] != "candidate"
            or not facts["evidence_refs"]
        ):
            raise ValueError("invalid_explanation_facts")
        expected = (
            f"The response disclosed {facts['framework']} {facts['version']}; "
            "this is a candidate observation requiring independent human verification."
        )
    else:
        if any(
            facts[key] is not None for key in ("framework", "version", "disposition")
        ):
            raise ValueError("invalid_explanation_facts")
        expected = (
            "No framework version disclosure was established "
            "from the bounded response evidence."
        )
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["facts", "explanation"],
        "properties": {
            "facts": {
                "type": "object",
                "additionalProperties": False,
                "required": sorted(allowed),
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": [
                            "match",
                            "no_match",
                            "inconclusive",
                            "refused",
                            "timeout",
                            "error",
                        ],
                    },
                    "framework": {"type": ["string", "null"], "maxLength": 64},
                    "version": {"type": ["string", "null"], "maxLength": 32},
                    "disposition": {
                        "type": ["string", "null"],
                        "enum": ["candidate", None],
                    },
                    "evidence_refs": {
                        "type": "array",
                        "maxItems": 12,
                        "items": {
                            "type": "string",
                            "maxLength": 64,
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$",
                        },
                    },
                },
            },
            "explanation": {"type": "string", "enum": [expected]},
        },
    }
    response = _ai(
        settings,
        "result_explanation",
        {
            "facts": facts,
            "allowed_explanation": expected,
        },
        schema,
        logger,
        deadline=deadline,
    )
    if (
        type(response) is not dict
        or set(response) != {"facts", "explanation"}
        or response["facts"] != facts
        or response["explanation"] != expected
        or type(response["explanation"]) is not str
        or not 1 <= len(response["explanation"]) <= 1000
        or any(ord(c) < 32 or ord(c) == 127 for c in response["explanation"])
    ):
        raise ValueError("invalid_investigation_explanation")
    return {"authoritative": False, "explanation": response["explanation"]}


def _validate_request_pair(baseline, mutation):
    first, second = urlsplit(baseline.relative_url), urlsplit(mutation.relative_url)
    before = parse_qsl(first.query, strict_parsing=True, keep_blank_values=True)
    after = parse_qsl(second.query, strict_parsing=True, keep_blank_values=True)
    changes = [(old, new) for old, new in zip(before, after) if old != new]
    if (
        first.path != second.path
        or first.scheme
        or first.netloc
        or first.fragment
        or second.scheme
        or second.netloc
        or second.fragment
        or not before
        or len(before) != len(after)
        or len({key for key, _ in before}) != len(before)
        or len(changes) != 1
        or changes[0][0][0] != changes[0][1][0]
        or re.fullmatch(r"[0-9]{1,18}", changes[0][0][1]) is None
        or changes[0][1][1] != "invalid"
    ):
        raise PermissionError("invalid_investigation_mutation")


class _CaptureHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.text = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if self.hidden:
            return
        if tag == "a":
            hrefs = [value for name, value in attrs if name == "href"]
            if len(hrefs) > 1:
                raise ValueError("ambiguous_discovery_link")
            if hrefs:
                value = hrefs[0]
                if type(value) is not str or not 1 <= len(value) <= 512:
                    raise ValueError("invalid_discovery_link")
                self.links.append(value)
                if len(self.links) > 64:
                    raise ValueError("discovery_link_limit")
        if tag in {"p", "div", "pre", "br", "h1", "h2", "h3", "li"}:
            self.text.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1
        if not self.hidden and tag in {"p", "div", "pre", "h1", "h2", "h3", "li"}:
            self.text.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data)


def capture_to_facts(
    selected,
    captured,
    *,
    policy,
    domain,
    provider_id,
    provider_version,
    response_id,
    evidence_ref,
    elapsed_seconds,
    body_bytes_max,
    redacted=False,
):
    from beescan.capabilities.http_probe import HostProvenance

    expected = {
        "origin": policy.transport.origin,
        "connected_ip": policy.transport.connected_ip,
        "port": policy.transport.port,
        "method": "GET",
        "relative_url": selected.relative_url,
        "request_count": 1,
        "complete": True,
    }
    if (
        type(captured) is not dict
        or set(captured) != {*expected, "status_code", "content_type", "body"}
        or any(
            type(captured[key]) is not type(value) or captured[key] != value
            for key, value in expected.items()
        )
        or selected.origin != policy.transport.origin
        or type(body_bytes_max) is not int
        or not 1024 <= body_bytes_max <= 73728
        or type(captured["body"]) is not str
        or len(captured["body"].encode("utf-8")) > body_bytes_max
    ):
        raise ValueError("invalid_investigation_capture")
    links, excerpt = (), ""
    if not redacted and captured["content_type"] in {
        "text/html",
        "application/xhtml+xml",
    }:
        parser = _CaptureHTML()
        parser.feed(captured["body"])
        parser.close()
        if selected.stage == "discovery":
            links = tuple(parser.links)
        if selected.stage == "mutation":
            excerpt = "".join(parser.text)
    elif not redacted and selected.stage == "mutation":
        excerpt = captured["body"]
    if len(excerpt) > 16384:
        raise ValueError("investigation_excerpt_limit")
    return domain.WebResponseFacts(
        request=selected,
        provenance=HostProvenance(selected.child_run_id, provider_id, provider_version),
        response_id=response_id,
        evidence_refs=(evidence_ref,),
        status_code=captured["status_code"],
        content_type=captured["content_type"],
        complete=True,
        elapsed_seconds=elapsed_seconds,
        excerpt=excerpt,
        links=links,
    )


def collect_investigation(
    intent,
    *,
    policy,
    domain,
    capture,
    reload_policy,
    persist_source,
    verify_source,
    clock=lambda: datetime.now(UTC),
    monotonic=time.monotonic,
    debug_domain=None,
    transient_content=None,
):
    deadline = monotonic() + policy.transport.time_budget_seconds
    sources: list[Any] = []
    request_count = 0

    def checkpoint():
        if monotonic() >= deadline:
            raise TimeoutError("investigation_deadline")
        current = reload_policy()
        if current != policy:
            raise PermissionError("approval_changed")
        policy.authorize(intent.origin, at=clock())
        intent.validate_at(clock())

    def request(selected):
        nonlocal request_count
        checkpoint()
        if (
            len(sources) >= policy.request_budget
            or selected.http_method != policy.method
            or selected.origin != policy.transport.origin
            or selected.mission_id != policy.transport.mission_id
            or selected.target_id != policy.transport.target_id
            or selected.run_id != intent.run_id
        ):
            raise PermissionError("investigation_request_refused")
        facts, actual_count = capture(selected, reauthorize=checkpoint)
        if type(actual_count) is not int or actual_count != 1:
            raise ValueError("invalid_investigation_request_count")
        request_count += actual_count
        if (
            facts.request != selected
            or facts.provenance.run_id != selected.child_run_id
        ):
            raise ValueError("invalid_investigation_source")
        persist_source(facts)
        sources.append(facts)
        if verify_source(facts) is not True:
            raise ValueError("unauthenticated_investigation_source")
        checkpoint()
        return facts

    discovery = request(intent.discovery)
    if debug_domain is not None:
        if transient_content is None:
            raise ValueError("invalid_investigation_capture")

        selection = debug_domain.select_debug_resource(
            intent, discovery, transient_content.pop(discovery.response_id), at=clock()
        )
        response = request(selection.diagnostic) if selection.status is None else None
        checkpoint()
        for facts in sources:
            if verify_source(facts) is not True:
                raise ValueError("investigation_source_changed")
        result = debug_domain.analyze_debug_disclosure(
            selection,
            response,
            transient_content.pop(response.response_id) if response else None,
            at=clock(),
        )
        return result, tuple(sources), request_count
    selection = domain.select_investigation(intent, discovery, at=clock())
    baseline = mutation = None
    if selection.status is None:
        _validate_request_pair(selection.baseline, selection.mutation)
        baseline = request(selection.baseline)
        if baseline.complete and baseline.status_code == 200:
            mutation = request(selection.mutation)
    checkpoint()
    for facts in sources:
        if verify_source(facts) is not True:
            raise ValueError("investigation_source_changed")
    result = domain.analyze_investigation(selection, baseline, mutation, at=clock())
    return result, tuple(sources), request_count


def _load_domain(*, local_lab=False, policy=None, local_context=None):
    import importlib
    import importlib.metadata
    import tomllib

    project_file = (get_project_root() / "pyproject.toml").resolve()
    project = tomllib.loads(project_file.read_text())
    source = project.get("tool", {}).get("uv", {}).get("sources", {}).get("beescan", {})
    editable_local = local_context is not None and source == {
        "path": "../beescan",
        "editable": True,
    }
    if local_lab is True or editable_local:
        if type(policy) is not InvestigationPolicy:
            raise PermissionError("local_laboratory_not_approved")
        if policy.transport is None:
            raise PermissionError("local_laboratory_not_approved")
        if editable_local:
            from beeagent_module.integrations.beescan.local_cli import _LocalRun
            from beeagent_module.integrations.beescan.web import _WebInvocation

            if (
                type(local_context) is _LocalRun
                or type(local_context) is _WebInvocation
                and (local_lab is True or local_context.dynamic)
            ):
                local_context.verify(policy)
            else:
                raise PermissionError("local_invocation_refused")
        policy.authorize(policy.transport.origin, at=datetime.now(UTC))
        address = ip_address(policy.transport.connected_ip)
        if any(address in network for network in LAB_NETWORKS):
            if local_lab is not True or not policy.transport.allow_private_lab:
                raise PermissionError("local_laboratory_not_approved")
        elif not (editable_local and address.is_global):
            raise PermissionError("local_laboratory_target_required")
    if editable_local or (
        local_lab is True and type(source) is dict and "git" not in source
    ):
        expected_path = project_file.parent.parent / "beescan"
        expected = expected_path.resolve()
        if (
            source != {"path": "../beescan", "editable": True}
            or expected_path.is_symlink()
            or (project_file.parent / source["path"]).resolve() != expected
        ):
            raise ImportError("local_editable_dependency_unavailable")
        distribution = importlib.metadata.distribution("beescan")
        direct = _json(distribution.read_text("direct_url.json") or "{}")
        if (
            type(direct) is not dict
            or set(direct) != {"url", "dir_info"}
            or direct["dir_info"] != {"editable": True}
            or type(direct["url"]) is not str
        ):
            raise ImportError("local_editable_dependency_unavailable")
        installed = urlsplit(direct["url"])
        if (
            installed.scheme != "file"
            or installed.netloc
            or installed.query
            or installed.fragment
            or not Path(unquote(installed.path)).is_absolute()
            or Path(unquote(installed.path)).resolve() != expected
        ):
            raise ImportError("local_editable_dependency_unavailable")
        for name in (
            "beescan",
            "beescan.domain.models",
            "beescan.domain.scope",
            "beescan.capabilities.http_probe",
            "beescan.domain.web_investigation",
        ):
            module = importlib.import_module(name)
            suffix = name.replace(".", "/") + (
                "/__init__.py" if name == "beescan" else ".py"
            )
            module_file = getattr(module, "__file__", None)
            if (
                not isinstance(module_file, str)
                or not module_file
                or Path(module_file).resolve() != expected / "src" / suffix
            ):
                raise ImportError("local_editable_dependency_unavailable")
        return module, "editable:" + str(expected)
    git_url = "https://github.com/beesyst/beescan.git"
    if (
        type(source) is not dict
        or source.get("git") != git_url
        or "path" in source
        or "editable" in source
    ):
        raise ImportError("reviewed_it10_revision_unavailable")
    try:
        lock = tomllib.loads((project_file.parent / "uv.lock").read_text())
        packages = lock.get("package")
        if type(packages) is not list:
            raise ImportError("reviewed_it10_revision_unavailable")
        locked = [
            package
            for package in packages
            if type(package) is dict and package.get("name") == "beescan"
        ]
        if len(locked) != 1:
            raise ImportError("reviewed_it10_revision_unavailable")
        package = locked[0]
        locked_source = package.get("source")
        version = package.get("version")
        requirement = (
            project.get("project", {}).get("optional-dependencies", {}).get("beescan")
        )
        if (
            type(locked_source) is not dict
            or set(locked_source) != {"git"}
            or type(locked_source["git"]) is not str
            or type(version) is not str
            or not version
            or requirement != [f"beescan=={version}"]
        ):
            raise ImportError("reviewed_it10_revision_unavailable")
        match = re.fullmatch(
            re.escape(git_url) + r"#([0-9a-f]{40})", locked_source["git"]
        )
        if match is None:
            raise ImportError("reviewed_it10_revision_unavailable")
        revision = match.group(1)
        distribution = importlib.metadata.distribution("beescan")
        direct = _json(distribution.read_text("direct_url.json") or "{}")
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise ImportError("reviewed_it10_revision_unavailable") from exc
    if (
        distribution.version != version
        or type(direct) is not dict
        or direct.get("url") != git_url
        or "dir_info" in direct
        or "archive_info" in direct
        or type(direct.get("vcs_info")) is not dict
        or direct["vcs_info"].get("vcs") != "git"
        or direct["vcs_info"].get("commit_id") != revision
    ):
        raise ImportError("reviewed_it10_revision_unavailable")
    domain = importlib.import_module("beescan.domain.web_investigation")
    installed_file = distribution.locate_file("beescan/domain/web_investigation.py")
    module_file = getattr(domain, "__file__", None)
    if (
        not isinstance(module_file, str)
        or not module_file
        or Path(module_file).resolve() != Path(str(installed_file)).resolve()
    ):
        raise ImportError("reviewed_it10_revision_unavailable")
    return domain, revision


def _prepare_intent(
    domain,
    policy,
    run_id,
    *,
    debug_domain=None,
    requested_field=None,
    general_budget=None,
    assessment=False,
):
    from beescan.domain.models import (
        EngagementScope,
        Mission,
        MissionSpec,
        Project,
        Target,
        TargetKind,
    )

    transport = policy.transport
    capability = domain.CAPABILITY if debug_domain is None else domain.DEBUG_CAPABILITY
    budget = 3 if debug_domain is None else 2
    prepare = (
        domain.prepare_investigation
        if debug_domain is None
        else debug_domain.prepare_debug_investigation
    )
    options = {} if debug_domain is None else {"requested_field": requested_field}
    if general_budget is not None:
        capability = domain.GENERAL_CAPABILITY
        budget = general_budget
        prepare = domain.InvestigationIntent
        options = {"task_family": domain.GENERAL_TASK}
    return prepare(
        Project(transport.project_id, "Approved web investigation"),
        (
            Target(
                transport.target_id,
                transport.project_id,
                TargetKind.URL,
                transport.origin,
            ),
        ),
        EngagementScope(
            transport.scope_id,
            transport.project_id,
            (transport.target_id,),
            transport.scope_id,
            valid_from=transport.valid_from,
            expires_at=transport.expires_at,
            approved_methods=(domain.METHOD,),
            max_requests=budget,
            max_seconds=transport.time_budget_seconds,
        ),
        Mission(
            transport.mission_id,
            transport.project_id,
            transport.scope_id,
            (capability, "web.dast", "web.access_control")
            if assessment
            else (capability,),
        ),
        MissionSpec(
            transport.mission_id,
            transport.target_id,
            capability,
            domain.METHOD,
            budget,
            transport.time_budget_seconds,
        ),
        **(
            {"started_at": datetime.now(UTC)}
            if general_budget is not None
            else {"at": datetime.now(UTC)}
        ),
        run_id=run_id,
        provider_id="host-web-capture",
        provider_version="1",
        **options,
    )


def _publish_investigation_result(
    *,
    status,
    analysis,
    explanation,
    ai_profile,
    assessment_findings,
    local_selected,
    artifacts,
    general,
    policy,
    general_case,
    integrated,
    steps,
    storage_dir,
    run_id,
    source_manifest,
    authorize,
):
    from beeagent_module.integrations.beescan.assessment import _write_report
    from beeagent_module.integrations.beescan.detection import _persist
    from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot

    accepted = analysis if status["reason"] == "ok" else None
    result = {
        **status,
        "ai_provider": ai_profile["provider"] if ai_profile else None,
        "ai_model": ai_profile["model"] if ai_profile else None,
        "framework": accepted.framework if accepted is not None else None,
        "version": accepted.version if accepted is not None else None,
        "findings": [asdict(accepted.candidate)]
        if accepted is not None and accepted.candidate
        else assessment_findings,
        "explanation": explanation if accepted is not None else None,
    }
    if local_selected:
        result["report_location"] = str(artifacts.artifact_dir() / "report.md")
        result["disposition"] = (
            "CANDIDATE"
            if result["findings"]
            or general
            and status.get("disposition") == "CANDIDATE"
            else None
        )
        status.update(
            framework=result["framework"],
            version=result["version"],
            disposition=result["disposition"],
            report_location=result["report_location"],
        )
    report = accepted.report() if accepted is not None else None
    _persist(artifacts, "investigation_steps.json", steps)
    _persist(artifacts, "investigation_result.json", result)
    if report is not None:
        _write_report(artifacts, "report.json", report.canonical_json)
        _write_report(artifacts, "report.md", report.markdown)
    elif general:
        summary = {
            "target": policy.transport.origin if policy is not None else None,
            "objective_id": general_case.objective_id
            if general_case is not None
            else None,
            "status": result["status"],
            "reason": result["reason"],
            "disposition": result.get("disposition"),
            "answer": result.get("answer"),
            "inspected_resources": result.get("inspected_resources", []),
            "skipped_resources": result.get("skipped_resources", []),
            "evidence_refs": result.get("evidence_refs", []),
            "decisions": result.get("decisions", []),
            "metrics": result.get("metrics"),
            "limitations": result.get("limitations", []),
            "next_actions": result.get("next_actions", []),
            "source_analysis": result.get("source_analysis"),
            **(
                {
                    "assessment": result.get("assessment"),
                    "findings": result["findings"],
                    "assessment_guidance": result.get("assessment_guidance"),
                    **(
                        {
                            "coverage": result.get("coverage"),
                            "coverage_summary": result.get("coverage_summary"),
                            "stop_reason": result.get("stop_reason"),
                        }
                        if "coverage" in result
                        else {}
                    ),
                }
                if integrated
                else {}
            ),
        }
        _persist(artifacts, "report.json", result)
        _write_report(
            artifacts,
            "report.md",
            "# General web investigation\n\n## Result\n\n```json\n"
            + json.dumps(summary, indent=2, sort_keys=True)
            + "\n```\n",
        )
    else:
        _persist(artifacts, "report.json", result)
        _write_report(
            artifacts,
            "report.md",
            "# Web investigation\n\nStatus: "
            + status["status"]
            + "\n\nReason: "
            + status["reason"]
            + "\n",
        )
    output = AssessmentSnapshot(storage_dir)
    for name in (
        "investigation_steps.json",
        "investigation_result.json",
        "report.json",
        "report.md",
    ):
        output.read(run_id, name)
    if (
        _json(output.read(run_id, "investigation_steps.json")) != steps
        or output.json(run_id, "investigation_result.json") != _json(json.dumps(result))
        or output.json(run_id, "report.json")
        != (report.data if report is not None else _json(json.dumps(result)))
        or report is not None
        and output.read(run_id, "report.md") != report.markdown.encode()
    ):
        raise OSError("result_readback_failed")
    if accepted is not None:
        if output.json(run_id, "investigation_sources.json") != {
            "schema_version": 1,
            "run_id": run_id,
            "sources": source_manifest,
        }:
            raise OSError("manifest_readback_failed")
        authorize()
    _persist(artifacts, "investigation_status.pending.json", status)
    output.verify()
    if accepted is not None:
        authorize()
    os.replace(
        artifacts.artifact_dir() / "investigation_status.pending.json",
        artifacts.artifact_dir() / "investigation_status.json",
    )
    descriptor = os.open(artifacts.artifact_dir(), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    if output.json(run_id, "investigation_status.json") != status:
        raise OSError("terminal_readback_failed")
    output.verify()
    if accepted is not None:
        authorize()
    if integrated:
        from beeagent_module.integrations.beescan.case_state import digest

        _persist(
            artifacts,
            "unified_report_receipt.json",
            {
                "report_sha256": digest(output.json(run_id, "report.json")),
                "markdown_sha256": hashlib.sha256(
                    output.read(run_id, "report.md")
                ).hexdigest(),
                "status_sha256": digest(
                    output.json(run_id, "investigation_status.json")
                ),
            },
        )
    return output


_EXPLICIT_TASK_IDENTIFIER_RE = re.compile(
    r"(?iu)(?<![A-Za-zА-Яа-я0-9_])"
    r"(?:for\s+(?:the\s+)?(?:user|account|object|record|resource)\s+id"
    r"|(?:user|account|object|record|resource)\s+id"
    r"|id\s+(?:пользовател(?:я|ю)|аккаунта|объекта|записи|ресурса)"
    r"|идентификатор\s+(?:пользовател(?:я|ю)|аккаунта|объекта|записи|ресурса))"
    r"(?:\s+|[:#]\s*)(?P<identifier>[A-Za-z0-9_.-]{1,128})"
    r"(?![A-Za-z0-9_.-])"
)
_TASK_IDENTIFIER_STOPWORDS = frozenset(
    {
        "page",
        "pages",
        "using",
        "id",
        "ids",
        "name",
        "names",
        "details",
        "field",
        "fields",
        "data",
        "private",
        "key",
        "token",
        "account",
        "accounts",
        "user",
        "users",
    }
)


def _explicit_task_identifiers(
    task, principal_id, endpoint_path=None, parameter_name=None, target_origin=None
):
    candidates = set()
    for match in _EXPLICIT_TASK_IDENTIFIER_RE.finditer(task):
        value = match.group("identifier").rstrip(".")
        if not value:
            continue
        if value.casefold() in _TASK_IDENTIFIER_STOPWORDS:
            continue
        if value == principal_id:
            continue
        candidates.add(value)
    for match in re.finditer(
        r"(?iu)(?<![A-Za-zА-Яа-я0-9_])(?:users?|accounts?|пользовател(?:ь|я|ю)|"
        r"аккаунт(?:а|у)?)\s+(?P<identifier>[0-9]{1,20})(?![A-Za-z0-9_.-])",
        task,
    ):
        value = match.group("identifier")
        if value != principal_id:
            candidates.add(value)
    if endpoint_path is not None and parameter_name is not None:
        for match in re.finditer(
            r"(?<![A-Za-z0-9_./:-])(?:(?P<scheme>https?)://"
            r"(?P<authority>[^/\s?#]+))?"
            r"(?P<path>/[A-Za-z0-9_./~-]{1,256})\?"
            r"(?P<query>[A-Za-z0-9_.~%=&-]{1,512})",
            task,
        ):
            if match.group("authority") is not None:
                parsed_origin = urlsplit(
                    f"{match.group('scheme')}://{match.group('authority')}"
                )
                if (
                    target_origin is None
                    or f"{parsed_origin.scheme}://{parsed_origin.netloc}"
                    != target_origin
                ):
                    continue
            if match.group("path") != endpoint_path:
                continue
            query = match.group("query").removesuffix(".")
            try:
                pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True)
            except ValueError:
                continue
            if len(pairs) != 1:
                continue
            name, value = pairs[0]
            if (
                name == parameter_name
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value)
                and value != principal_id
                and query == urlencode([(name, value)])
            ):
                candidates.add(value)
    return candidates


def _explicit_task_usernames(task, principal_id):
    pattern = re.compile(
        r"(?iu)(?<![A-Za-zА-Яа-я0-9_])"
        r"(?:users?|accounts?|profiles?|пользовател(?:ь|я|ю)|аккаунт(?:а|у)?)"
        r"\s+([A-Za-z0-9_.-]{1,128})(?![A-Za-z0-9_.-])"
    )
    return {
        match.group(1).rstrip(".").casefold()
        for match in pattern.finditer(task)
        if not match.group(1).isdigit()
        if match.group(1).casefold() != principal_id.casefold()
        and match.group(1).casefold() not in _TASK_IDENTIFIER_STOPWORDS
    }


def is_multi_family_task(value):
    from beescan.domain.debug_disclosure import TransientText
    from beescan.domain.general_investigation import multi_family_objective

    return multi_family_objective(TransientText(value))


def execute_investigation(
    *,
    task_path=None,
    task=None,
    local_operator=None,
    web_invocation=None,
    settings,
    reload_settings,
    storage_dir,
    logger,
    progress=None,
    adaptive=False,
    resume_case_id=None,
    general=False,
    multifamily=False,
):
    from beeagent_module.integrations.beescan.assessment import _write_report
    from beeagent_module.integrations.beescan.detection import _persist
    from beeagent_module.integrations.beescan.detection_runner import (
        run_detection_provider,
    )
    from beeagent_module.integrations.beescan.egress import ManagedEgress, checkpoint
    from beeagent_module.integrations.beescan.http_runner import verify_resolution
    from beeagent_module.integrations.beescan.review_source import (
        AssessmentSnapshot,
        open_child,
        open_directory,
    )

    adaptive = bool(adaptive or general)
    settings = deepcopy(settings)
    if web_invocation is not None:
        from beeagent_module.integrations.beescan.web import _WebInvocation

        if type(web_invocation) is not _WebInvocation or local_operator is not None:
            raise PermissionError("web_invocation_refused")
        web_invocation.verify()
    run_id = (
        web_invocation.run_id if web_invocation else generate_run_id("investigation")
    )
    session_id = generate_session_id()

    def api(child_run_id):
        Path(storage_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = open_directory(storage_dir)
        try:
            for part in ("runs", child_run_id, "module-beescan"):
                try:
                    os.mkdir(part, mode=0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
                child = open_child(descriptor, part)
                os.close(descriptor)
                descriptor = child
        finally:
            os.close(descriptor)
        result = ArtifactAPI(
            RuntimeContext(
                run_id=child_run_id,
                session_id=session_id,
                case_type="web_investigation",
                module_id="beescan",
                authority=AuthorityLevel.EXECUTION_CAPABLE,
            ),
            storage_dir,
            logger,
        )
        result.artifact_dir().chmod(0o700)
        if web_invocation is not None and child_run_id != resume_case_id:
            web_invocation.bind(result, child_run_id)
        return result

    artifacts = api(run_id)
    sensitive_presenter = local_cli.present_sensitive_value
    status: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "status": "REFUSED",
        "complete": False,
        "reason": "capability_disabled",
        "request_count": 0,
        "request_count_exact": True,
        "capture_launch_count": 0,
        "dns_resolution_count": 0,
        "dns_resolution_ms": 0,
        "capture_elapsed_ms": 0,
        "evidence_refs": [],
        "integration_status": "BLOCKED",
    }
    if web_invocation is not None:
        status.update(status="RUNNING", reason="execution_pending")
    _persist(artifacts, "investigation_status.json", status)
    config = settings.get("beescan", {}).get("investigation", {})
    steps: list[dict[str, Any]] = []
    source_manifest: list[dict[str, Any]] = []
    records: dict[str, tuple[dict[str, Any], ArtifactAPI]] = {}
    snapshot = AssessmentSnapshot(storage_dir)
    session = policy = intent = None
    analysis = explanation = None
    ai_profile = None
    started = time.monotonic()
    deadline = None
    local_context = None
    domain = ModuleType("uninitialized_beescan_domain")
    revision = ""
    debug_domain = sensitive = None
    transient_content: dict[str, Any] = {}
    source_key = os.urandom(32)
    transient_query_sources: dict[str, Any] = {}
    redacted_query_redirects: set[str] = set()
    publication_snapshot = case_snapshot = None
    case = case_domain = case_artifacts = case_lock = None
    case_history = []
    case_decisions = []
    previous_case = resume_snapshot = None
    redirect_evidence_authority = None
    action_start = 0
    ai_calls = 0
    general_case = None
    general_entries = []
    skipped_resources = []
    redirect_resources = []
    from beeagent_module.integrations.beescan.discovery_dast import discovery_selected

    multifamily = bool(
        multifamily or general and task is not None and is_multi_family_task(task.task)
    )
    integrated = general and (discovery_selected(settings) or multifamily)
    verification_outcomes = []
    assessments = []
    access_children = []
    discovery_egress_runs = []
    verification_entries = {}
    single_session_objects = []
    single_session_foreign_records = []
    single_session_identity_links = []
    target_identity_covered = False
    single_session_sources = {}
    single_session_bindings = {}
    single_session_identity = False
    single_session_preference = None
    prior_case_metrics = {}
    prior_step_count = 0
    case_step_budget = 0
    prior_active_count = 0
    assessment_state = None
    assessment_findings = []
    candidate_target = None

    def record_dns_resolution(elapsed_ms, outcome):
        status["dns_resolution_count"] = min(512, status["dns_resolution_count"] + 1)
        status["dns_resolution_ms"] = min(
            300000, status["dns_resolution_ms"] + elapsed_ms
        )
        status["dns_last_outcome"] = outcome

    def authorize(*, resolve=False):
        current_policy = policy
        if current_policy is None:
            raise PermissionError("investigation_not_approved")
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("investigation_deadline")
        if reload_settings() != settings:
            raise PermissionError("approval_changed")
        resolution_verified = False
        if local_context is not None:
            resolution_verified = local_context.verify(
                current_policy,
                resolve=resolve,
                on_resolution=record_dns_resolution if resolve else None,
            )
        current_policy.authorize(current_policy.transport.origin, at=datetime.now(UTC))
        if intent is not None:
            intent.validate_at(datetime.now(UTC))
        snapshot.verify()
        if resume_snapshot is not None:
            resume_snapshot.verify()
        if resolve and not resolution_verified:
            verify_resolution(
                current_policy.transport, on_resolution=record_dns_resolution
            )
        if session is not None and not session.closed:
            checkpoint(current_policy.transport)
        return current_policy

    def persist_source_manifest():
        manifest_path = (run_id, "investigation_sources.json")
        previous_manifest = {
            "schema_version": 1,
            "run_id": run_id,
            "sources": source_manifest[:-1],
        }
        cached = snapshot.files.get(manifest_path)
        if cached is not None and _json(cached) != previous_manifest:
            raise ValueError("source_manifest_changed")
        snapshot.files.pop(manifest_path, None)
        manifest = {
            "schema_version": 1,
            "run_id": run_id,
            "sources": source_manifest,
        }
        _persist(artifacts, "investigation_sources.json", manifest)
        if snapshot.json(run_id, "investigation_sources.json") != manifest:
            raise OSError("manifest_readback_failed")

    def persist_source(facts):
        record, child = records[facts.response_id]
        _persist(child, "source.json", record)
        child_status = {
            "schema_version": 1,
            "parent_run_id": run_id,
            "integration_status": status["integration_status"],
            "dependency_revision": status["dependency_revision"],
            "run_id": facts.request.child_run_id,
            "request_id": facts.request.request_id,
            "response_id": facts.response_id,
            "complete": True,
            "request_count": 1,
            "evidence_refs": list(facts.evidence_refs),
            "observed_at": datetime.now(UTC).isoformat(),
        }
        _persist(child, "capture_status.json", child_status)
        if (
            snapshot.json(facts.request.child_run_id, "source.json")
            != _json(json.dumps(record))
            or snapshot.json(facts.request.child_run_id, "capture_status.json")
            != child_status
        ):
            raise ValueError("source_readback_failed")
        source_manifest.append(
            {
                "run_id": facts.request.child_run_id,
                "request_id": facts.request.request_id,
                "response_id": facts.response_id,
                "evidence_refs": list(facts.evidence_refs),
                "artifact": "source.json",
            }
        )
        persist_source_manifest()
        steps[-1]["status"] = "authenticated"
        _persist(artifacts, "investigation_steps.json", steps)

    def persist_redirect_source(captured, selected, child):
        response_id = generate_run_id("response")
        evidence_ref = generate_run_id("web-source")
        observed_at = datetime.now(UTC).isoformat()
        source_facts = {
            "request": {
                "http_method": "GET",
                "relative_url": selected.relative_url,
            },
            "status_code": captured["status_code"],
            "redirect_location": captured["redirect_location"],
            "evidence_refs": [evidence_ref],
        }
        if captured.get("body"):
            source_facts.update(
                content_type=captured["content_type"],
                body_bytes=len(captured["body"].encode("utf-8")),
                body_sha256=hashlib.sha256(
                    captured["body"].encode("utf-8")
                ).hexdigest(),
            )
        record = {
            "schema_version": 1,
            "parent_run_id": run_id,
            "integration_status": status["integration_status"],
            "dependency_revision": status["dependency_revision"],
            "run_id": selected.child_run_id,
            "request_id": selected.request_id,
            "response_id": response_id,
            "facts": source_facts,
            "projection": "adaptive-redacted-v1",
            "source_authentication": hmac.digest(
                source_key,
                json.dumps(
                    {
                        "request_id": selected.request_id,
                        "response_id": response_id,
                        "evidence_ref": evidence_ref,
                        "capture": captured,
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                ).encode(),
                "sha256",
            ).hex(),
        }
        child_status = {
            "schema_version": 1,
            "parent_run_id": run_id,
            "integration_status": status["integration_status"],
            "dependency_revision": status["dependency_revision"],
            "run_id": selected.child_run_id,
            "request_id": selected.request_id,
            "response_id": response_id,
            "complete": True,
            "request_count": 1,
            "evidence_refs": [evidence_ref],
            "observed_at": observed_at,
        }
        _persist(child, "source.json", record)
        _persist(child, "capture_status.json", child_status)
        if (
            snapshot.json(selected.child_run_id, "source.json")
            != _json(json.dumps(record))
            or snapshot.json(selected.child_run_id, "capture_status.json")
            != child_status
        ):
            raise ValueError("redirect_source_readback_failed")
        source_manifest.append(
            {
                "run_id": selected.child_run_id,
                "request_id": selected.request_id,
                "response_id": response_id,
                "evidence_refs": [evidence_ref],
                "artifact": "source.json",
            }
        )
        persist_source_manifest()
        return [evidence_ref]

    def verify_source(facts):
        record, _ = records[facts.response_id]
        snapshot.verify()
        return snapshot.json(facts.request.child_run_id, "source.json") == _json(
            json.dumps(record)
        )

    def capture(selected, *, reauthorize):
        current_policy = authorize()
        if progress is not None:
            progress(selected.stage)
        current_intent = intent
        if current_intent is None:
            raise PermissionError("investigation_not_approved")
        if (
            status["capture_launch_count"]
            >= (
                config["adaptive"]["max_requests"]
                if adaptive
                else current_intent.spec.request_budget
            )
            or adaptive
            and status["capture_launch_count"] - action_start
            >= current_intent.spec.request_budget
        ):
            raise PermissionError("request_budget_exceeded")
        status["capture_launch_count"] += 1
        child = api(selected.child_run_id)
        attempted = False
        step = {
            "step": selected.stage,
            "run_id": selected.child_run_id,
            "request_id": selected.request_id,
            "status": "incomplete",
        }
        steps.append(step)
        _persist(artifacts, "investigation_steps.json", steps)
        count_was_exact = status["request_count_exact"]
        status["request_count_exact"] = False
        child_status = {
            "schema_version": 1,
            "parent_run_id": run_id,
            "run_id": selected.child_run_id,
            "request_id": selected.request_id,
            "complete": False,
            "request_count": 0,
            "request_count_exact": False,
        }
        _persist(child, "capture_status.json", child_status)
        _persist(artifacts, "investigation_status.json", status)

        def on_attempt(value):
            nonlocal attempted
            attempted = value is True
            status["request_count"] += int(attempted)
            status["request_count_exact"] = count_was_exact and value is not None
            child_status.update(
                request_count=int(attempted), request_count_exact=value is not None
            )
            step.update(
                request_count=int(attempted), request_count_exact=value is not None
            )
            _persist(child, "capture_status.json", child_status)
            _persist(artifacts, "investigation_steps.json", steps)
            _persist(artifacts, "investigation_status.json", status)

        begin = time.monotonic()
        wire_url = selected.relative_url
        if general and integrated and "?" in wire_url:
            source = transient_query_sources.get(wire_url)
            if source is None:
                raise PermissionError("transient_query_source_unavailable")
            wire_url = source.reveal_to_host()
        try:
            raw = run_detection_provider(
                current_policy.transport,
                reauthorize=lambda: (reauthorize(), authorize(resolve=True)),
                investigation={
                    "relative_url": wire_url,
                    "body_bytes_max": config["body_bytes_max"],
                    **({"general": True} if general else {}),
                },
                on_attempt=on_attempt,
                deadline=deadline,
            )
        finally:
            elapsed_ms = min(300000, round((time.monotonic() - begin) * 1000))
            status["capture_elapsed_ms"] = min(
                300000, status["capture_elapsed_ms"] + elapsed_ms
            )
            step["capture_elapsed_ms"] = elapsed_ms
            _persist(artifacts, "investigation_steps.json", steps)
            _persist(artifacts, "investigation_status.json", status)
        if not attempted or not status["request_count_exact"]:
            raise ValueError("request_count_unverified")
        authorize()
        captured = _json(raw)
        authenticated_capture = captured
        if wire_url != selected.relative_url:
            if type(captured) is not dict or captured.get("relative_url") != wire_url:
                raise ValueError("invalid_investigation_capture")
            captured = {**captured, "relative_url": selected.relative_url}
            if "redirect_location" in captured:
                if captured["redirect_location"] is not None:
                    redacted_query_redirects.add(selected.relative_url)
                captured["redirect_location"] = None
        redirect_capture_keys = {
            "origin",
            "connected_ip",
            "port",
            "method",
            "relative_url",
            "request_count",
            "status_code",
            "redirect_location",
            "complete",
        }
        if general and (
            frozenset(captured)
            in {
                frozenset(redirect_capture_keys),
                frozenset(redirect_capture_keys | {"content_type", "body"}),
            }
            and all(
                captured[key] == value
                for key, value in {
                    "origin": current_policy.transport.origin,
                    "connected_ip": current_policy.transport.connected_ip,
                    "port": current_policy.transport.port,
                    "method": "GET",
                    "relative_url": selected.relative_url,
                    "request_count": 1,
                    "complete": True,
                }.items()
            )
            and captured["status_code"] in {301, 302, 303, 307, 308}
            and (
                "body" not in captured
                or type(captured["body"]) is str
                and type(captured.get("content_type")) is str
                and (
                    captured["content_type"]
                    in {
                        "text/html",
                        "application/xhtml+xml",
                        "text/plain",
                        "text/xml",
                        "application/xml",
                        "application/json",
                        "application/javascript",
                        "text/javascript",
                    }
                    or captured["content_type"] == ""
                    and captured["body"] == ""
                )
                and len(captured["body"].encode("utf-8")) <= config["body_bytes_max"]
            )
            and (
                captured["redirect_location"] is None
                or type(captured["redirect_location"]) is str
                and 1 <= len(captured["redirect_location"]) <= 512
                and captured["redirect_location"].isascii()
            )
        ):
            child_status.update(
                complete=True,
                status_code=captured["status_code"],
                redirect_location=captured["redirect_location"],
            )
            step.update(
                status="redirected",
                status_code=captured["status_code"],
                redirect_location=captured["redirect_location"],
            )
            _persist(child, "capture_status.json", child_status)
            _persist(artifacts, "investigation_steps.json", steps)
            return captured, 1
        if general and (
            set(captured)
            == {
                "origin",
                "connected_ip",
                "port",
                "method",
                "relative_url",
                "request_count",
                "status_code",
                "skip_reason",
                "complete",
            }
            and all(
                captured[key] == value
                for key, value in {
                    "origin": current_policy.transport.origin,
                    "connected_ip": current_policy.transport.connected_ip,
                    "port": current_policy.transport.port,
                    "method": "GET",
                    "relative_url": selected.relative_url,
                    "request_count": 1,
                    "skip_reason": "unsupported_response_type",
                    "complete": True,
                }.items()
            )
            and type(captured["status_code"]) is int
            and 200 <= captured["status_code"] <= 599
        ):
            child_status.update(complete=True, skip_reason=captured["skip_reason"])
            step.update(status="skipped", reason=captured["skip_reason"])
            _persist(child, "capture_status.json", child_status)
            _persist(artifacts, "investigation_steps.json", steps)
            return None, 1
        response_id = generate_run_id("response")
        evidence_ref = generate_run_id("web-source")
        facts = capture_to_facts(
            selected,
            captured,
            policy=current_policy,
            domain=domain,
            provider_id=current_intent.provider_id,
            provider_version=current_intent.provider_version,
            response_id=response_id,
            evidence_ref=evidence_ref,
            elapsed_seconds=int(time.monotonic() - begin),
            body_bytes_max=config["body_bytes_max"],
            redacted=general or debug_domain is not None or adaptive and case is None,
        )
        if debug_domain is not None or adaptive:
            from beescan.domain.debug_disclosure import TransientText

            transient_content[response_id] = TransientText(captured["body"])
        persisted_facts = asdict(facts)
        if adaptive:
            persisted_facts.update(excerpt="", links=[])
        record = {
            "schema_version": 1,
            "parent_run_id": run_id,
            "integration_status": status["integration_status"],
            "dependency_revision": status["dependency_revision"],
            "run_id": selected.child_run_id,
            "request_id": selected.request_id,
            "response_id": response_id,
            "facts": persisted_facts,
            **(
                {
                    "projection": "adaptive-redacted-v1"
                    if adaptive
                    else "debug-redacted-v1",
                    "source_authentication": hmac.digest(
                        source_key,
                        json.dumps(
                            {
                                "request_id": selected.request_id,
                                "response_id": response_id,
                                "evidence_ref": evidence_ref,
                                "capture": authenticated_capture,
                            },
                            sort_keys=True,
                            ensure_ascii=True,
                        ).encode(),
                        "sha256",
                    ).hex(),
                }
                if debug_domain is not None or adaptive
                else {"capture": captured}
            ),
        }
        records[response_id] = record, child
        step.update(response_id=response_id, status="captured")
        return facts, 1

    def close_egress():
        if session is None:
            return
        session.close()
        egress_run = (
            session.evidence.get("assessment_run_id") if multifamily else run_id
        )
        evidence = snapshot.json(egress_run, "egress_lifecycle.json")
        if (
            not session.closed
            or evidence != session.evidence
            or evidence.get("assessment_run_id") != egress_run
            or evidence.get("state") != "closed"
            or evidence.get("cleanup_verified") is not True
            or evidence.get("enforcement_verified") is not True
            or any(
                process is None or process.poll() is None
                for process in (session.helper, session.supervisor)
            )
        ):
            raise RuntimeError("cleanup_unverified")
        if multifamily and egress_run not in discovery_egress_runs:
            discovery_egress_runs.append(egress_run)
        snapshot.verify()

    def case_checkpoint(*, pending):
        if case is None or case_artifacts is None:
            return
        current_policy = policy
        if current_policy is None:
            raise PermissionError("investigation_not_approved")
        from beeagent_module.integrations.beescan.case_state import save_case

        old_metrics = previous_case["metrics"] if previous_case else {}
        state = {
            "schema_version": 1,
            "case_id": case.case_id,
            "identity": case.identity,
            "origin": current_policy.transport.origin,
            "connected_ip": current_policy.transport.connected_ip,
            "project_id": current_policy.transport.project_id,
            "scope_id": current_policy.transport.scope_id,
            "mission_id": current_policy.transport.mission_id,
            "target_id": current_policy.transport.target_id,
            "requested_field": case.requested_field,
            "dependency_revision": status["dependency_revision"],
            "segments": (previous_case["segments"] if previous_case else []) + [run_id],
            "outcomes": case_history,
            "decisions": _source_bound_general_decisions(
                (previous_case["decisions"] if previous_case else []) + case_decisions,
                general_case.resources if general_case is not None else (),
                previous_case.get("selection_history", []) if previous_case else (),
            ),
            "status": status["status"],
            "reason": status["reason"],
            "terminal": bool(
                case_decisions
                and case_decisions[-1]["reason"] in {"match", "no_eligible_action"}
            ),
            "pending": pending,
            "evidence_refs": sorted(
                {
                    ref
                    for entry in case_history
                    for ref in entry["outcome"]["evidence_refs"]
                }
            ),
            "metrics": {
                "request_count": old_metrics.get("request_count", 0)
                + status["request_count"],
                "request_count_exact": old_metrics.get("request_count_exact", True)
                and status["request_count_exact"],
                "capture_launch_count": old_metrics.get("capture_launch_count", 0)
                + status["capture_launch_count"],
                "elapsed_seconds": old_metrics.get("elapsed_seconds", 0)
                + time.monotonic()
                - started,
                "ai_calls": old_metrics.get("ai_calls", 0) + ai_calls,
                "tokens": None,
                "cost": None,
                "usage_status": "unavailable",
            },
        }
        save_case(case_artifacts, state)
        summary = {
            "case_id": case.case_id,
            "status": state["status"],
            "reason": state["reason"],
            "pending": pending,
            "completed_checks": [entry["outcome"] for entry in case_history],
            "evidence_refs": state["evidence_refs"],
            "metrics": state["metrics"],
            "next_actions": status.get(
                "next_actions",
                ["Inspect evidence and current authority before continuation."],
            ),
            "limitations": [
                "Only two bounded disclosure families are supported; negative checks do not establish target safety.",
                "Response-observed candidates require independent human verification.",
                "Redacted artifacts cannot reconstruct raw HTTP responses or replay sensitive values.",
            ],
        }
        _persist(case_artifacts, "case_report.json", summary)
        _write_report(
            case_artifacts,
            "case_report.md",
            "# Adaptive investigation\n\n```json\n"
            + json.dumps(summary, indent=2)
            + "\n```\n",
        )
        status.update(case_id=case.case_id, metrics=state["metrics"])

    def general_checkpoint(*, pending):
        if general_case is None or case_artifacts is None or policy is None:
            return
        from beeagent_module.integrations.beescan.case_state import save_case

        old_metrics = previous_case["metrics"] if previous_case else {}
        if multifamily:
            assessment_findings.sort(key=lambda item: item["finding_id"])
        active_count = (
            sum(item["request_count"] for item in (*assessments, *access_children))
            if multifamily
            else assessment_state["request_count"]
            if assessment_state
            else 0
        )
        metrics = {
            "request_count": old_metrics.get("request_count", 0)
            + status["request_count"]
            - active_count
            + (prior_active_count if multifamily else 0),
            "request_count_exact": old_metrics.get("request_count_exact", True)
            and status["request_count_exact"],
            "capture_launch_count": old_metrics.get("capture_launch_count", 0)
            + status["capture_launch_count"],
            "dns_resolution_count": old_metrics.get("dns_resolution_count", 0)
            + status["dns_resolution_count"],
            "dns_resolution_ms": old_metrics.get("dns_resolution_ms", 0)
            + status["dns_resolution_ms"],
            "capture_elapsed_ms": old_metrics.get("capture_elapsed_ms", 0)
            + status["capture_elapsed_ms"],
            "elapsed_seconds": old_metrics.get("elapsed_seconds", 0)
            + time.monotonic()
            - started,
            "ai_calls": old_metrics.get("ai_calls", 0) + ai_calls,
            "tokens": None,
            "cost": None,
            "usage_status": "unavailable",
        }
        state = {
            "schema_version": 2,
            "case_id": general_case.case_id,
            "origin": policy.transport.origin,
            "connected_ip": policy.transport.connected_ip,
            "dependency_revision": status["dependency_revision"],
            "objective_id": general_case.objective_id,
            "requested_field": general_case.requested_field,
            "segments": (previous_case["segments"] if previous_case else []) + [run_id],
            "outcomes": [],
            "entries": _general_entries_parent_first(
                (previous_case["entries"] if previous_case else []) + general_entries
            ),
            "selection_history": (
                previous_case.get("selection_history", []) if previous_case else []
            ),
            "decisions": (previous_case["decisions"] if previous_case else [])
            + case_decisions,
            "skipped_resources": list(skipped_resources),
            "redirect_resources": list(redirect_resources),
            "status": status["status"],
            "reason": status.get("stop_reason", status["reason"])
            if multifamily
            else status["reason"],
            "pending": pending,
            "terminal": status["complete"]
            or status["reason"] in {"no_eligible_action", "ambiguous_evidence"},
            "metrics": metrics,
        }
        if multifamily:
            state["status"] = (
                status["status"]
                if status["status"] in {"ERROR", "TIMEOUT", "REFUSED"}
                else "INCONCLUSIVE"
            )
            state["terminal"] = status["complete"] or state["reason"] == (
                "no_eligible_action"
            )
            state = {
                "schema_version": 7,
                "case_id": general_case.case_id,
                "origin": policy.transport.origin,
                "operator_uid": os.getuid(),
                "authority_sha256": _authority_digest(settings),
                "discovery": state,
                "assessments": assessments,
                "access": access_children,
                "outcomes": [asdict(item) for item in verification_outcomes],
                "findings": assessment_findings,
                "status": "PARTIAL"
                if (
                    status["status"] not in {"ERROR", "REFUSED", "TIMEOUT", "PARTIAL"}
                    and any(
                        item["pending"] for item in (*assessments, *access_children)
                    )
                )
                else status["status"],
                "metrics": {
                    **metrics,
                    "request_count": metrics["request_count"] + active_count,
                },
                "pending": pending
                or any(item["pending"] for item in (*assessments, *access_children)),
                "egress_runs": discovery_egress_runs,
                "context": json.loads(
                    json.dumps(
                        asdict(general_case.intent),
                        default=lambda value: value.isoformat(),
                    )
                ),
            }
            metrics = state["metrics"]
        elif integrated:
            from beeagent_module.integrations.beescan.dast import _current
            from beeagent_module.integrations.beescan.discovery_dast import wrap_case

            if state["status"] not in {"ERROR", "TIMEOUT", "REFUSED"}:
                state["status"] = "INCONCLUSIVE"
            state["terminal"] = assessment_state is not None
            state = wrap_case(
                state,
                assessment_state,
                _current(settings, web_invocation=web_invocation),
            )
            metrics = state["metrics"]
        save_case(case_artifacts, state)
        status.update(case_id=general_case.case_id, metrics=metrics)
        if web_invocation is not None:
            _persist(artifacts, "investigation_status.json", status)
        if resume_case_id is None:
            _persist(case_artifacts, "case_report.json", state)
            _write_report(
                case_artifacts,
                "case_report.md",
                "# General investigation\n\n```json\n"
                + json.dumps(
                    {
                        "case_id": state["case_id"],
                        "schema_version": state["schema_version"],
                        "status": state["status"],
                        "pending": state["pending"],
                        "request_count": metrics["request_count"],
                        "request_count_exact": metrics["request_count_exact"],
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n```\n",
            )

    def verification_step_count():
        return sum(item.reason is None for item in verification_outcomes) + sum(
            max(0, record.get("step_count", 1) - 1) for record in access_children
        )

    def case_request_budget():
        from beescan.domain.models import MAX_REQUESTS

        return min(
            MAX_REQUESTS,
            prior_case_metrics.get("request_count", 0)
            + config["adaptive"]["max_requests"],
        )

    def run_verifications(current_task, current_deadline):
        nonlocal assessment_findings, session, target_identity_covered
        from beescan.capabilities.catalog import (
            ACCESS_CONTROL_GET,
            ACCESS_CONTROL_SINGLE_SESSION_GET,
            TRAVERSAL_NONRECURSIVE,
            TRAVERSAL_START_PREFIX,
            Capability,
            EffortMode,
            ToolCatalog,
            ToolDefinition,
        )
        from beescan.domain.assessment_selection import (
            VerificationOutcome,
            decide_verification,
        )
        from beescan.domain.debug_disclosure import TransientText

        from beeagent_module.integrations.beescan.case_state import digest
        from beeagent_module.integrations.beescan.dast import (
            _current,
            _plain,
            _restore,
            execute_dast_investigation,
        )
        from beeagent_module.integrations.beescan.discovery_dast import (
            SelectedAssessment,
            access_verification_refs,
            completed_access_owner_paths,
            disclosure_finding,
        )

        verification_case = general_case
        if verification_case is None:
            raise ValueError("general_case_unavailable")

        mode = (
            EffortMode(web_invocation.mode) if web_invocation else EffortMode.STANDARD
        )
        active_policy = (
            _current(settings, web_invocation=web_invocation)
            if discovery_selected(settings)
            else None
        )
        access_profile = (
            web_invocation.profile_id
            if web_invocation is not None
            and web_invocation.profile
            and web_invocation.profile.get("discovery")
            else None
        )
        single_session_profile = (
            web_invocation.profile
            if web_invocation is not None
            and web_invocation.profile
            and web_invocation.profile.get("kind") == "single_session"
            else None
        )
        catalog = ToolCatalog(
            (
                Capability("web.dast", "Governed traversal"),
                Capability("web.access_control", "Governed comparative GET"),
            ),
            (
                ToolDefinition("zap", ("web.dast",), "2.17.0"),
                ToolDefinition("host-web-capture", ("web.access_control",), "1"),
            ),
            (
                TRAVERSAL_START_PREFIX,
                TRAVERSAL_NONRECURSIVE,
                ACCESS_CONTROL_GET,
                ACCESS_CONTROL_SINGLE_SESSION_GET,
            ),
        )

        def defer_verification(decision, reason, budget_plan=None):
            source = decision.source
            if decision.family == "path_traversal":
                record = {
                    "action": _plain(source),
                    "action_id": decision.action_id,
                    "run_id": None,
                    "pending": False,
                    "status": "PARTIAL",
                    "request_count": 0,
                    "source_sha256": digest(
                        snapshot.json(source.entry.source_run_id, "source.json")
                    ),
                    "deferred": reason,
                }
                if budget_plan is not None:
                    record["budget_plan"] = budget_plan
                    status["verification_budget_plan"] = {
                        key: budget_plan[key]
                        for key in (
                            "baseline_requests",
                            "conditional_requests",
                            "required_requests",
                            "effective_requests",
                            "sufficient",
                            "approval_budget",
                            "remaining_budget",
                        )
                        if key in budget_plan
                    }
                elif reason == "request_budget_exhausted":
                    record["budget_plan"] = {
                        "kind": "case_segment",
                        "request_budget": case_request_budget(),
                        "request_count_at_stop": (
                            prior_case_metrics.get("request_count", 0)
                            + status["request_count"]
                        ),
                    }
                refs = source.entry.evidence_refs
                assessments.append(record)
            else:
                access_children.append(
                    {
                        "action_id": decision.action_id,
                        "source": _plain(source),
                        "profile_id": access_profile,
                        "run_id": None,
                        "pending": False,
                        "request_count": 0,
                        "evidence_refs": list(source.evidence_refs),
                        "step_count": 0,
                        "deferred": reason,
                    }
                )
                refs = source.evidence_refs
            verification_outcomes.append(
                VerificationOutcome(
                    decision.family,
                    decision.action_id,
                    "PARTIAL",
                    tuple(refs),
                    reason=reason,
                )
            )
            status.update(reason=reason, stop_reason=reason)

        while True:
            inspected_access_paths = set()
            excluded_owner_paths = set()
            for record in access_children:
                if (
                    record["pending"]
                    or record.get("deferred")
                    or not record.get("run_id")
                ):
                    continue
                child = snapshot.json(record["run_id"], "case.json")["state"]
                if child.get("schema_version") in {8, 10}:
                    continue
                inspected_access_paths.update(
                    item["relative_url"]
                    for item in snapshot.json(
                        record["run_id"], "discovery_evidence.json"
                    )["observations"]
                    if item["complete"] is True
                )
                excluded_owner_paths.update(
                    completed_access_owner_paths(child, snapshot)
                )
            try:
                decision = decide_verification(
                    verification_case,
                    TransientText(current_task.task),
                    catalog=catalog,
                    available_capabilities=tuple(
                        capability
                        for capability, enabled in (
                            ("web.dast", active_policy is not None),
                            (
                                "web.access_control",
                                access_profile is not None
                                or single_session_profile is not None,
                            ),
                        )
                        if enabled
                    ),
                    available_profiles=(
                        (active_policy.allowed_profiles or (active_policy.profile,))
                        if active_policy
                        else ()
                    )
                    + ((ACCESS_CONTROL_GET.profile_id,) if access_profile else ())
                    + (
                        (ACCESS_CONTROL_SINGLE_SESSION_GET.profile_id,)
                        if single_session_profile
                        else ()
                    ),
                    mode=mode,
                    outcomes=tuple(verification_outcomes),
                    single_session_objects=(
                        tuple(single_session_objects)
                        if web_invocation is not None
                        and web_invocation.profile
                        and web_invocation.profile.get("kind") == "single_session"
                        else ()
                    ),
                    expectation=(
                        "owned_private"
                        if single_session_profile is not None
                        else "unknown"
                    ),
                    expectation_ref=(
                        single_session_profile["authorization_reference"]
                        if single_session_profile is not None
                        else None
                    ),
                    access_profile_id=access_profile,
                    inspected_access_paths=tuple(sorted(inspected_access_paths)),
                    selectable_entries=(
                        tuple(
                            entry
                            for entry in verification_entries
                            if entry.relation in {"image", "form"}
                        )
                        or tuple(verification_entries)
                    ),
                    at=datetime.now(UTC),
                )
            except ValueError as error:
                if str(error) == "investigation_deadline":
                    raise TimeoutError("investigation_deadline") from None
                raise
            if decision.family is None:
                reason = decision.reason
                if (
                    reason == "eligible_single_session_resource_missing"
                    and single_session_profile is not None
                ):
                    accounting = status.get("budget_accounting")
                    budget_hit = type(accounting) is dict and (
                        accounting.get("available_requests") == 0
                        or accounting.get("available_steps") == 0
                    )
                    reason = (
                        "budget_exhausted" if budget_hit else "insufficient_evidence"
                    )
                status.update(
                    reason=reason,
                    stop_reason=reason,
                    verification_reason=reason,
                    **(
                        {
                            "next_actions": [
                                "Continue the remaining authorized resource checks in a new Run with an approved Case budget."
                            ]
                        }
                        if reason == "budget_exhausted"
                        else {}
                    ),
                )
                return
            if decision.family == "information_disclosure":
                source = asdict(decision.source)
                finding = disclosure_finding(verification_case.case_id, source)
                assessment_findings.append(finding)
                verification_outcomes.append(
                    VerificationOutcome(
                        decision.family,
                        decision.action_id,
                        "CANDIDATE",
                        tuple(source["evidence_refs"]),
                        (finding["finding_id"],),
                    )
                )
                continue
            if decision.reason == "authenticated_single_session_ownership":
                bindings = tuple(
                    single_session_sources.get(source_ref)
                    for source_ref in {
                        decision.source.own.source_ref,
                        single_session_bindings.get("identity", {}).get("source_ref"),
                        (
                            decision.source.foreign.provenance_ref
                            if decision.source.foreign.provenance_kind
                            == "authenticated_http"
                            else None
                        ),
                    }
                    if source_ref is not None
                )
                if None in bindings:
                    raise PermissionError("single_session_source_unavailable")
                transient = {
                    "identity": single_session_bindings.get("identity"),
                    "own": single_session_bindings.get(decision.source.own.object_ref),
                    "foreign": single_session_bindings.get(
                        decision.source.foreign.candidate_ref
                    ),
                }
                if any(value is None for value in transient.values()):
                    raise PermissionError("single_session_binding_unavailable")
                source_digests = sorted(
                    {
                        binding["source_sha256"]
                        for binding in transient.values()
                        if binding is not None
                        and binding.get("provenance_kind") != "task"
                    }
                )
                source_projection = json.loads(json.dumps(asdict(decision.source)))
                hypothesis_sha256 = digest(source_projection)
                refs = tuple(
                    sorted(
                        {
                            ref
                            for binding in bindings
                            if binding is not None
                            for ref in binding["evidence_refs"]
                        }
                    )
                )
                if (
                    single_session_profile is None
                    or single_session_profile.get("verification_request_budget") != 3
                    or not single_session_profile.get(
                        "verification_authorization_reference"
                    )
                ):
                    access_children.append(
                        {
                            "action_id": decision.action_id,
                            "source_digests": source_digests,
                            "source": source_projection,
                            "hypothesis_sha256": hypothesis_sha256,
                            "reason": "verification_authority_required",
                            "run_id": None,
                            "pending": False,
                            "request_count": 0,
                            "evidence_refs": list(refs),
                            "step_count": 0,
                            "kind": "single_session",
                        }
                    )
                    verification_outcomes.append(
                        VerificationOutcome(
                            decision.family, decision.action_id, "REFUSED", refs
                        )
                    )
                    status.update(
                        reason="verification_authority_required",
                        stop_reason="verification_authority_required",
                    )
                    return
                remaining = (
                    case_request_budget()
                    - prior_case_metrics.get("request_count", 0)
                    - status["request_count"]
                )
                seconds = math.floor(current_deadline - time.monotonic())
                if remaining < 3 or seconds < 1:
                    reason = (
                        "request_budget_exhausted"
                        if remaining < 3
                        else "time_budget_exhausted"
                    )
                    access_children.append(
                        {
                            "action_id": decision.action_id,
                            "source_digests": source_digests,
                            "source": source_projection,
                            "hypothesis_sha256": hypothesis_sha256,
                            "reason": reason,
                            "run_id": None,
                            "pending": False,
                            "request_count": 0,
                            "evidence_refs": list(refs),
                            "step_count": 0,
                            "kind": "single_session",
                            "request_budget": case_request_budget(),
                            "request_count_at_stop": (
                                prior_case_metrics.get("request_count", 0)
                                + status["request_count"]
                            ),
                        }
                    )
                    verification_outcomes.append(
                        VerificationOutcome(
                            decision.family,
                            decision.action_id,
                            "PARTIAL",
                            refs,
                            reason=reason,
                        )
                    )
                    status.update(
                        reason=reason,
                        stop_reason=reason,
                    )
                    return
                from beeagent_module.integrations.beescan.access_control import (
                    execute_single_session_access,
                )

                child_id = generate_run_id("single-session-access")
                from beeagent_module.integrations.beescan.dast import _api

                if web_invocation is None:
                    raise PermissionError("web_invocation_refused")
                web_invocation.bind(
                    _api(
                        web_invocation.service.storage,
                        child_id,
                        web_invocation.service.logger,
                    ),
                    child_id,
                )
                record = {
                    "action_id": decision.action_id,
                    "source_digests": source_digests,
                    "source": source_projection,
                    "hypothesis_sha256": hypothesis_sha256,
                    "reason": None,
                    "run_id": child_id,
                    "pending": True,
                    "request_count": 0,
                    "evidence_refs": [],
                    "step_count": 3,
                    "kind": "single_session",
                }
                access_children.append(record)
                count_was_exact = status["request_count_exact"]
                status["request_count_exact"] = False
                general_checkpoint(pending=True)
                completed = execute_single_session_access(
                    web_invocation.service,
                    web_invocation,
                    decision.source,
                    transient,
                    execution_case_id=child_id,
                    action_id=decision.action_id,
                )
                record.update(
                    pending=False,
                    request_count=completed["request_count"],
                    evidence_refs=list(completed["evidence_refs"]),
                    reason=completed["reason"],
                )
                findings = [_plain(item) for item in completed["result"].findings]
                refs = completed["evidence_refs"]
                result_status = completed["status"]
                if decision.source.foreign.provenance_kind == "task":
                    target_identity_covered = True
                child_exact = completed["execution"].request_count_exact
                execution_reason = completed["reason"]
                assessment_findings.extend(findings)
                verification_outcomes.append(
                    VerificationOutcome(
                        decision.family,
                        decision.action_id,
                        result_status,
                        tuple(sorted(set(refs))),
                        tuple(f["finding_id"] for f in findings),
                    )
                )
                status.update(
                    request_count=status["request_count"] + record["request_count"],
                    request_count_exact=count_was_exact and child_exact,
                    status=result_status,
                    evidence_refs=sorted(set(status["evidence_refs"]) | set(refs)),
                )
                general_checkpoint(pending=True)
                if result_status in {"REFUSED", "ERROR", "TIMEOUT"}:
                    status["reason"] = execution_reason
                    return
                return
            if (
                len(verification_case.surfaces) + verification_step_count()
                >= case_step_budget
            ):
                defer_verification(decision, "step_budget_exhausted")
                return
            remaining = (
                case_request_budget()
                - prior_case_metrics.get("request_count", 0)
                - status["request_count"]
            )
            seconds = math.floor(current_deadline - time.monotonic())
            if remaining < 1:
                defer_verification(decision, "request_budget_exhausted")
                return
            if seconds < 1:
                defer_verification(decision, "time_budget_exhausted")
                return
            if decision.family == "path_traversal" and seconds < 10:
                defer_verification(decision, "verification_time_insufficient")
                return
            if decision.family == "path_traversal" and decision.source.profile in {
                "traversal-nonrecursive-v1",
                "traversal-start-prefix-v1",
            }:
                if active_policy is None:
                    raise PermissionError("web_dast_profile_unsupported")
                from beeagent_module.integrations.beescan.dast_budget import (
                    traversal_budget_plan,
                )

                action = decision.source
                if action.entry not in verification_entries:
                    raise PermissionError("transient_verification_source_unavailable")
                entry = verification_entries[action.entry].reveal_to_host()
                plan = traversal_budget_plan(
                    entry,
                    active_policy.request_budget,
                    remaining,
                    remaining,
                    profile=action.profile,
                )
                if not plan["sufficient"]:
                    defer_verification(
                        decision,
                        "request_budget_exhausted",
                        {
                            **plan,
                            "approval_budget": active_policy.request_budget,
                            "remaining_budget": remaining,
                            "request_budget": case_request_budget(),
                            "request_count_at_stop": (
                                prior_case_metrics.get("request_count", 0)
                                + status["request_count"]
                            ),
                        },
                    )
                    return
            authorize(resolve=True)
            close_egress()
            authorize(resolve=True)
            if decision.family == "path_traversal":
                action = decision.source
                if action.entry not in verification_entries:
                    raise PermissionError("transient_verification_source_unavailable")
                observations = snapshot.json(
                    action.entry.source_run_id, "assessment_observations.json"
                )
                if _plain(action.entry) not in observations["entries"]:
                    raise ValueError("assessment_source_changed")
                record = {
                    "action": _plain(action),
                    "action_id": action.action_id,
                    "run_id": None,
                    "pending": True,
                    "status": "PARTIAL",
                    "request_count": 0,
                    "source_sha256": digest(
                        snapshot.json(action.entry.source_run_id, "source.json")
                    ),
                }
                assessments.append(record)
                count_was_exact = status["request_count_exact"]
                status["request_count_exact"] = False
                general_checkpoint(pending=True)
                _persist(artifacts, "investigation_status.json", status)
                child = execute_dast_investigation(
                    task=current_task,
                    settings=settings,
                    reload_settings=reload_settings,
                    storage_dir=storage_dir,
                    logger=logger,
                    local_operator=local_operator,
                    web_invocation=web_invocation,
                    _assessment=SelectedAssessment(
                        verification_case,
                        action,
                        verification_entries[action.entry],
                        remaining,
                        seconds,
                        authorize,
                    ),
                )
                _, execution, _, report = _restore(snapshot, child["run_id"])
                record.update(
                    run_id=child["run_id"],
                    pending=False,
                    status=report.data["status"],
                    request_count=execution.request_count,
                )
                findings = report.data["findings"]
                refs = tuple(report.data["evidence_refs"])
                result_status = report.data["status"]
                child_exact = True
                execution_reason = child["reason"]
            else:
                from beeagent_module.integrations.beescan.access_control import profiles

                if web_invocation is None or access_profile is None:
                    raise PermissionError("web_invocation_refused")
                approved_profile = profiles(settings)[access_profile]
                if "principals" not in approved_profile:
                    from beeagent_module.integrations.beescan.access_control import (
                        execute_administrative_access,
                    )

                    child_id = generate_run_id("administrative-access")
                    record = {
                        "action_id": decision.action_id,
                        "source": _plain(decision.source),
                        "profile_id": access_profile,
                        "run_id": child_id,
                        "pending": True,
                        "request_count": 0,
                        "evidence_refs": [],
                        "step_count": 2,
                        "kind": "administrative",
                    }
                    access_children.append(record)
                    count_was_exact = status["request_count_exact"]
                    status["request_count_exact"] = False
                    general_checkpoint(pending=True)
                    completed = execute_administrative_access(
                        web_invocation.service,
                        web_invocation,
                        decision.source,
                        execution_case_id=child_id,
                        action_id=decision.action_id,
                    )
                    record.update(
                        pending=False,
                        request_count=completed["request_count"],
                        evidence_refs=list(completed["evidence_refs"]),
                    )
                    findings = [_plain(item) for item in completed["result"].findings]
                    refs = completed["evidence_refs"]
                    result_status = completed["result"].status
                    child_exact = completed["execution"].request_count_exact
                    execution_reason = completed["result"].reason
                else:
                    from beeagent_module.integrations.beescan.access_discovery import (
                        execute_discovery,
                    )

                    child_id = generate_run_id("access-discovery")
                    record = {
                        "action_id": decision.action_id,
                        "source": _plain(decision.source),
                        "profile_id": access_profile,
                        "run_id": child_id,
                        "pending": True,
                        "request_count": 0,
                        "evidence_refs": [],
                        "step_count": 0,
                    }
                    access_children.append(record)
                    count_was_exact = status["request_count_exact"]
                    status["request_count_exact"] = False
                    general_checkpoint(pending=True)
                    execute_discovery(
                        web_invocation.service,
                        web_invocation,
                        execution_case_id=child_id,
                        action_id=decision.action_id,
                        request_limit=remaining,
                        deadline_limit=current_deadline,
                        continue_after_match=True,
                        source_path=decision.source.relative_url,
                        excluded_paths=tuple(sorted(inspected_access_paths)),
                        excluded_owner_paths=tuple(sorted(excluded_owner_paths)),
                        step_budget=config["adaptive"]["max_steps"]
                        - len(verification_case.surfaces)
                        - verification_step_count(),
                    )
                    from beeagent_module.integrations.beescan.case_state import (
                        load_case,
                    )

                    child_state, child_snapshot = load_case(storage_dir, child_id)
                    snapshot.files.update(child_snapshot.files)
                    result = snapshot.json(child_id, "investigation_result.json")
                    findings = result["findings"]
                    refs = access_verification_refs(child_state, snapshot, result)
                    record.update(
                        pending=False,
                        request_count=child_state["metrics"]["request_count"],
                        evidence_refs=list(refs),
                        step_count=child_state["discovery_request_count"]
                        + len(child_state["comparisons"]),
                    )
                    result_status = result["status"]
                    child_exact = child_state["metrics"]["request_count_exact"]
                    execution_reason = result["reason"]
            assessment_findings.extend(findings)
            verification_outcomes.append(
                VerificationOutcome(
                    decision.family,
                    decision.action_id,
                    result_status,
                    refs,
                    tuple(f["finding_id"] for f in findings),
                )
            )
            status.update(
                request_count=status["request_count"] + record["request_count"],
                request_count_exact=count_was_exact and child_exact,
                status=result_status,
                evidence_refs=sorted(set(status["evidence_refs"]) | set(refs)),
            )
            general_checkpoint(pending=True)
            if result_status in {"REFUSED", "ERROR", "TIMEOUT"}:
                status["reason"] = execution_reason
                return

    def run_general():
        nonlocal intent, general_case, session, sensitive, ai_calls, ai_profile
        nonlocal redirect_evidence_authority
        nonlocal previous_case, prior_case_metrics
        nonlocal assessment_state, assessment_findings, candidate_target
        nonlocal single_session_identity
        nonlocal single_session_preference
        nonlocal prior_step_count
        nonlocal case_step_budget
        nonlocal target_identity_covered
        import importlib

        from beescan.capabilities.catalog import Capability, ToolCatalog, ToolDefinition
        from beescan.domain.access_control import read_only_resource
        from beescan.domain.access_discovery import (
            DiscoveredObject,
            ForeignCandidate,
        )
        from beescan.domain.debug_disclosure import TransientText

        from beeagent_module.integrations.beescan.case_state import digest

        current_task = task
        current_policy = policy
        current_deadline = deadline
        current_domain = domain
        task_target_usernames = (
            _explicit_task_usernames(
                current_task.task,
                web_invocation.profile["principal_id"],
            )
            if web_invocation is not None
            and web_invocation.profile
            and web_invocation.profile.get("kind") == "single_session"
            and type(current_task) is InvestigationTask
            else set()
        )
        if not task_target_usernames:
            target_identity_covered = True
        if (
            current_policy is None
            or type(current_task) is not InvestigationTask
            or type(current_policy) is not InvestigationPolicy
            or type(current_deadline) is not float
            or current_domain is None
        ):
            raise PermissionError("investigation_not_approved")
        if current_policy.transport is None:
            raise PermissionError("investigation_not_approved")
        single_session_profile = (
            web_invocation.profile
            if web_invocation is not None
            and web_invocation.profile
            and web_invocation.profile.get("kind") == "single_session"
            else None
        )

        def next_action(decision):
            if decision.resource is None:
                return decision.guidance
            return (
                "Continue bounded discovery with evidence-derived resource "
                + decision.resource.relative_url
                + " ("
                + decision.reason
                + ")."
            )

        def budget_accounting():
            if multifamily:
                current_case = general_case
                if current_case is None:
                    raise PermissionError("case_unverified")
                used_steps = len(current_case.surfaces) + verification_step_count()
            else:
                used_steps = len(general_entries)
            used_requests = min(
                256,
                prior_case_metrics.get("request_count", 0) + status["request_count"],
            )
            used_steps = min(256, used_steps)
            return {
                "used_requests": used_requests,
                "request_budget": case_request_budget(),
                "available_requests": max(0, case_request_budget() - used_requests),
                "used_steps": used_steps,
                "step_budget": case_step_budget,
                "available_steps": max(0, case_step_budget - used_steps),
            }

        def account_resource_score(resource):
            parsed = urlsplit(resource.relative_url)
            query_names = [key for key, _ in parse_qsl(parsed.query)]
            names = [parsed.path, *query_names]
            words = set()
            for value in names:
                value = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
                words.update(
                    word[:-1] if word.endswith("s") and len(word) > 3 else word
                    for word in re.findall(r"[a-z0-9]+", value.lower())
                )
            score = {
                "author": 16,
                "identity": 14,
                "authentication": 10,
                "link": 2,
                "resource": 0,
                "comment": 1,
                "metadata": -2,
                "standard": -8,
                "backup": -10,
                "form": 0,
                "robots": -8,
                "sitemap": -4,
                "image": -10,
            }.get(resource.relation, 0)
            if words & {
                "account",
                "auth",
                "identity",
                "user",
                "profile",
                "owner",
                "member",
                "role",
                "permission",
                "session",
                "tenant",
            }:
                score += 7
            if words & {
                "relation",
                "related",
                "object",
                "record",
                "workspace",
                "case",
                "item",
            }:
                score += 1
            if words & {"blog", "article", "author"}:
                score += 9
            elif "post" in words:
                score += 5
            if words & {"account", "identity", "profile", "user"} and any(
                name.lower() in {"id", "account_id", "user_id", "principal_id"}
                for name in query_names
            ):
                score += 7
            path_words = set(re.findall(r"[a-z0-9]+", parsed.path.lower()))
            path_words = {
                word[:-1] if word.endswith("s") and len(word) > 3 else word
                for word in path_words
            }
            if any(
                name.lower().endswith("_ref") and name.lower()[:-4] in path_words
                for name in query_names
            ):
                score += 3
            if re.search(
                r"(?i)\.(?:css|js|mjs|png|jpe?g|gif|svg|ico|woff2?|ttf|map)(?:$|\?)",
                parsed.path,
            ):
                score -= 12
            if "product" in words:
                score -= 8
            return score

        api_domain = importlib.import_module("beescan.domain.general_investigation")
        api_file = getattr(api_domain, "__file__", None)
        domain_file = getattr(current_domain, "__file__", None)
        if (
            not isinstance(api_file, str)
            or not isinstance(domain_file, str)
            or Path(api_file).resolve()
            != Path(domain_file).resolve().with_name("general_investigation.py")
        ):
            raise ImportError("reviewed_it13_revision_unavailable")
        if "max_depth" not in config["adaptive"]:
            raise ValueError("general_discovery_limits_missing")
        field = api_domain.requested_source_field(TransientText(current_task["task"]))
        intent = _prepare_intent(
            current_domain,
            current_policy,
            run_id,
            general_budget=config["adaptive"]["max_requests"],
            assessment=integrated,
        )
        fresh = api_domain.start_general(
            resume_case_id or run_id,
            intent,
            TransientText(current_task["task"]),
            requested_field=field,
            max_steps=config["adaptive"]["max_steps"],
            max_depth=config["adaptive"]["max_depth"],
        )
        if previous_case is None:
            general_case = fresh
        else:
            from beescan.domain.general_investigation import Resource, Surface

            if (
                previous_case["terminal"]
                or previous_case["origin"] != current_policy.transport.origin
                or previous_case["connected_ip"]
                != current_policy.transport.connected_ip
                or previous_case["objective_id"] != fresh.objective_id
                or previous_case["requested_field"] != field
            ):
                raise PermissionError("general_case_identity_changed")
            surfaces = []
            for entry in previous_case["entries"]:
                raw = dict(entry["surface"])
                raw["resources"] = tuple(
                    Resource(**{**item, "evidence_refs": tuple(item["evidence_refs"])})
                    for item in raw["resources"]
                )
                raw["evidence_refs"] = tuple(raw["evidence_refs"])
                raw["parameter_names"] = tuple(raw["parameter_names"])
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
                surfaces.append(Surface(**raw))
            if (
                previous_case.get("origin") != current_policy.transport.origin
                or previous_case.get("connected_ip")
                != current_policy.transport.connected_ip
                or previous_case.get("objective_id") != fresh.objective_id
                or previous_case.get("requested_field") != field
            ):
                raise PermissionError("general_case_identity_changed")
            general_case = api_domain.GeneralCase(
                resume_case_id,
                intent,
                fresh.objective_id,
                field,
                tuple(surfaces),
                min(
                    api_domain.MAX_RESPONSES,
                    len(surfaces) + config["adaptive"]["max_steps"],
                ),
                config["adaptive"]["max_depth"],
                tuple(
                    sorted(
                        {
                            surface.context_id
                            for surface in surfaces
                            if surface.context_id != intent.binding
                        }
                    )
                ),
            )
            skipped_resources.extend(previous_case.get("skipped_resources", []))
            redirect_resources.extend(previous_case.get("redirect_resources", []))
        prior_step_count = (
            len(general_case.surfaces) + verification_step_count()
            if multifamily
            else len(general_entries)
        )
        case_step_budget = min(
            api_domain.MAX_RESPONSES,
            prior_step_count + config["adaptive"]["max_steps"],
        )
        catalog = ToolCatalog(
            (
                Capability(
                    api_domain.CAPABILITY, "Governed same-origin resource discovery"
                ),
            ),
            (ToolDefinition("host-web-capture", (api_domain.CAPABILITY,), "1"),),
        )
        status.update(
            status="PARTIAL" if multifamily else "INCONCLUSIVE",
            reason="discovery_incomplete",
            complete=False,
            task_family="general_web_research",
            effective_request_budget=case_request_budget(),
            step_budget=case_step_budget,
        )
        general_checkpoint(pending=True)
        authorize(resolve=True)

        def open_discovery_egress():
            nonlocal session
            egress_id = generate_run_id("discovery-egress") if multifamily else run_id
            session = ManagedEgress(
                current_policy.transport,
                artifacts=api(egress_id) if multifamily else artifacts,
                assessment_run_id=egress_id,
                seconds=max(1, math.ceil(current_deadline - time.monotonic())),
            )
            session.start()
            return session

        session = open_discovery_egress()
        binding = None
        conversation_binding = (
            getattr(web_invocation, "conversation_binding", None)
            if web_invocation is not None
            else None
        )
        if web_invocation is not None and conversation_binding:
            binding = web_invocation.service.conversations.pending_logins.get(
                conversation_binding[0]
            )
        credentials_available = bool(
            binding
            and binding.get("run_id") == run_id
            and binding.get("expires", 0) > time.monotonic()
        )
        session_credential_present = bool(
            web_invocation is not None
            and conversation_binding
            and any(kind in conversation_binding[1] for kind in ("bearer", "cookie"))
        )
        confirmed_login_session = False
        confirmed_login_diagnostic = None
        confirmed_login_pointer = None
        conversation_state = None
        if (
            single_session_profile is not None
            and session_credential_present
            and web_invocation is not None
            and conversation_binding
        ):
            try:
                conversation_state = web_invocation.service.conversations.read(
                    conversation_binding[0], conversation_binding[2]
                )
                for message in reversed(conversation_state["messages"]):
                    diagnostic = message.get("diagnostic")
                    pointer = (
                        diagnostic.get("login_session_artifact")
                        if type(diagnostic) is dict
                        else None
                    )
                    if pointer is None:
                        continue
                    login_diagnostic = (
                        web_invocation.service.conversations.login_session_diagnostic(
                            conversation_binding[0],
                            conversation_binding[2],
                            conversation_state,
                            pointer,
                        )
                    )
                    if (
                        login_diagnostic.get("diagnostic_verified") is True
                        and login_diagnostic.get("login_authentication_status")
                        == "CONFIRMED"
                        and login_diagnostic.get("authenticated_session_status")
                        == "CONFIRMED"
                        and login_diagnostic.get("authenticated_identity_confirmed")
                        is True
                        and login_diagnostic.get("authenticated_body_present") is True
                    ):
                        confirmed_login_session = True
                        confirmed_login_diagnostic = login_diagnostic
                        confirmed_login_pointer = pointer
                        break
            except OSError, PermissionError, RuntimeError, ValueError, KeyError:
                confirmed_login_session = False
        authenticated_session = confirmed_login_session
        login_navigation = bool(
            web_invocation is not None and multifamily and not authenticated_session
        )
        status["login_lifecycle"] = {
            "credentials": "available" if credentials_available else "unavailable",
            "binding": "matched" if credentials_available else "mismatched",
            "authenticated_session": "available"
            if confirmed_login_session
            else "unavailable",
            "authentication_navigation": "selected"
            if login_navigation
            else "not_selected",
        }
        if web_invocation is not None:
            web_invocation.observe_execution(
                run_id, "discovery", "RUNNING", provider="host-web-capture"
            )
        observed_login_resources = set()

        def excluded_resources():
            prioritize_access_resources = login_navigation or (
                single_session_profile is not None and authenticated_session
            )
            low_priority = (
                {
                    item.relative_url
                    for item in general_case.resources
                    if prioritize_access_resources and account_resource_score(item) < 0
                }
                if general_case is not None
                else set()
            )
            return tuple(
                sorted(
                    {
                        *(item["relative_url"] for item in skipped_resources),
                        *observed_login_resources,
                        *low_priority,
                    }
                )
            )

        rediscovery_path = None
        rediscovery_source_surface = None
        rediscovery_depth = 0
        rediscovery_parented = False
        pending_expired_query_source = None
        redirect_evidence_case = previous_case
        redirect_evidence_snapshot = None
        login_diagnostic = confirmed_login_diagnostic
        if (
            redirect_evidence_case is None
            and confirmed_login_session
            and login_diagnostic is not None
            and confirmed_login_pointer is not None
            and conversation_state is not None
            and conversation_binding is not None
        ):
            from beeagent_module.integrations.beescan.case_state import load_case

            expected_context = conversation_binding[1]
            prior_runs = {
                item.get("run_id"): item
                for item in conversation_state.get("runs", [])
                if type(item) is dict and type(item.get("run_id")) is str
            }
            from beeagent_module.integrations.beescan.review_source import (
                AssessmentSnapshot,
            )

            login_source_run_id = login_diagnostic.get("source_run_id")
            try:
                login_source_snapshot = AssessmentSnapshot(storage_dir)
                login_source = login_source_snapshot.json(
                    login_source_run_id, "source.json"
                )
                login_source_snapshot.verify()
            except OSError, PermissionError, RuntimeError, ValueError, KeyError:
                login_source = None
            login_source_facts = (
                login_source.get("facts", {}) if type(login_source) is dict else {}
            )
            login_source_request = login_source_facts.get("request", {})
            prior_run_id = (
                login_source.get("parent_run_id")
                if type(login_source) is dict
                else None
            )
            prior_run = prior_runs.get(prior_run_id)
            prior_context = (
                prior_run.get("context", {}) if type(prior_run) is dict else {}
            )
            if (
                type(login_source) is dict
                and login_source_request.get("http_method") == "GET"
                and login_source_request.get("relative_url")
                == login_diagnostic.get("login_source_path")
                and prior_run is not None
                and prior_context.get("target") == expected_context.get("target")
                and prior_context.get("scope") == expected_context.get("scope")
                and prior_context.get("authority") == expected_context.get("authority")
            ):
                try:
                    loaded_case, redirect_evidence_snapshot = load_case(
                        storage_dir, prior_run_id
                    )
                    redirect_evidence_snapshot.verify()
                except OSError, PermissionError, RuntimeError, ValueError:
                    redirect_evidence_snapshot = None
                    status["protected_resource_selection"] = "prior_case_load_failed"
                else:
                    integrated_authority_matches = False
                    restored_discovery = loaded_case.get("discovery")
                    if loaded_case.get("schema_version") == 4:
                        try:
                            from beeagent_module.integrations.beescan.dast import (
                                _current,
                                approval_identity,
                            )

                            integrated_authority_matches = loaded_case.get(
                                "approval_identity"
                            ) == approval_identity(
                                _current(
                                    settings,
                                    web_invocation=web_invocation,
                                )
                            )
                        except PermissionError, RuntimeError, ValueError:
                            integrated_authority_matches = False
                        from beescan.domain.debug_disclosure import TransientText

                        if (
                            type(restored_discovery) is dict
                            and general_case.requested_field is None
                            and restored_discovery.get("requested_field")
                            in {"API", "HTTP", "HTTPS"}
                            and isinstance(task, InvestigationTask)
                            and api_domain.requested_source_field(
                                TransientText(task.task)
                            )
                            is None
                        ):
                            restored_discovery = {
                                **restored_discovery,
                                "requested_field": None,
                            }
                    if (
                        loaded_case.get("schema_version") in {4, 7}
                        and type(restored_discovery) is dict
                        and (
                            loaded_case.get("schema_version") != 4
                            or integrated_authority_matches
                        )
                        and prior_run_id in restored_discovery.get("segments", [])
                        and loaded_case.get("origin") == current_policy.transport.origin
                    ):
                        restored_case = restored_discovery
                        if type(restored_case) is not dict:
                            raise PermissionError("prior_case_binding_mismatch")
                        redirect_evidence_case = restored_case
                        redirect_evidence_authority = prior_run.get("authority_sha256")
                        from beeagent_module.integrations.beescan.discovery_dast import (
                            restore_surface,
                        )

                        prior_surfaces = []
                        for entry in restored_case.get("entries", []):
                            restored_surface = restore_surface(entry["surface"])
                            prior_surfaces.append(
                                replace(
                                    restored_surface,
                                    context_id=general_case.intent.binding,
                                    assessment_entries=tuple(
                                        replace(
                                            item,
                                            context_id=general_case.intent.binding,
                                        )
                                        for item in restored_surface.assessment_entries
                                    ),
                                )
                            )
                        prior_surfaces = tuple(prior_surfaces)
                        if (
                            restored_case.get("origin")
                            != current_policy.transport.origin
                            or restored_case.get("connected_ip")
                            != current_policy.transport.connected_ip
                            or restored_case.get("objective_id")
                            != general_case.objective_id
                            or restored_case.get("requested_field")
                            != general_case.requested_field
                        ):
                            raise PermissionError("general_case_identity_changed")
                        if previous_case is None:
                            previous_case = restored_case
                            prior_case_metrics = dict(restored_case["metrics"])
                            if multifamily:
                                status["effective_request_budget"] = (
                                    case_request_budget()
                                )
                                prior_step_count = (
                                    len(prior_surfaces) + verification_step_count()
                                )
                                case_step_budget = min(
                                    api_domain.MAX_RESPONSES,
                                    prior_step_count + config["adaptive"]["max_steps"],
                                )
                                prior_surfaces = tuple(
                                    surface for surface in prior_surfaces
                                )
                            general_case = replace(
                                general_case,
                                intent=intent,
                                surfaces=prior_surfaces,
                                context_bindings=tuple(
                                    sorted(
                                        {
                                            surface.context_id
                                            for surface in prior_surfaces
                                            if surface.context_id != intent.binding
                                        }
                                    )
                                ),
                                max_steps=case_step_budget
                                if multifamily
                                else general_case.max_steps,
                            )
                        protected_redirect_urls = {
                            redirect.get("relative_url")
                            for redirect in restored_case.get("redirect_resources", [])
                            if redirect.get("outcome") == "followed"
                            and redirect.get("destination")
                            == login_diagnostic.get("login_source_path")
                        }
                        existing_expired_urls = {
                            item.get("relative_url")
                            for item in skipped_resources
                            if item.get("reason") == "prior_query_source_expired"
                        }
                        for prior_surface in prior_surfaces:
                            for resource in prior_surface.resources:
                                if (
                                    "?" in resource.relative_url
                                    and resource.relative_url
                                    not in protected_redirect_urls
                                    and resource.relative_url
                                    not in existing_expired_urls
                                ):
                                    skipped_resources.append(
                                        {
                                            "relative_url": resource.relative_url,
                                            "reason": "prior_query_source_expired",
                                        }
                                    )
                                    existing_expired_urls.add(resource.relative_url)
                        status["protected_resource_selection"] = "prior_case_loaded"
                    else:
                        redirect_evidence_snapshot = None
                        status["protected_resource_selection"] = (
                            "prior_case_binding_mismatch"
                        )
            elif login_diagnostic is None or type(login_source) is not dict:
                status["protected_resource_selection"] = "login_source_unavailable"
            elif login_source_request.get(
                "http_method"
            ) != "GET" or login_source_request.get(
                "relative_url"
            ) != login_diagnostic.get("login_source_path"):
                status["protected_resource_selection"] = "login_source_binding_mismatch"
            elif prior_run is None:
                status["protected_resource_selection"] = "prior_run_missing"
            elif prior_context.get("target") != expected_context.get("target"):
                status["protected_resource_selection"] = "prior_target_mismatch"
            elif prior_context.get("scope") != expected_context.get("scope"):
                status["protected_resource_selection"] = "prior_scope_mismatch"
            elif prior_context.get("authority") != expected_context.get("authority"):
                status["protected_resource_selection"] = (
                    "prior_authority_context_mismatch"
                )
            else:
                status["protected_resource_selection"] = "prior_run_binding_mismatch"
        if (
            confirmed_login_session
            and redirect_evidence_case is None
            and status.get("protected_resource_selection") is None
        ):
            status["protected_resource_selection"] = "prior_case_unavailable"
        prior_case_for_redirect = redirect_evidence_case
        if (
            (credentials_available or confirmed_login_session)
            and web_invocation is not None
            and conversation_binding
            and confirmed_login_session
            and login_diagnostic is not None
            and type(prior_case_for_redirect) is dict
            and conversation_state is not None
        ):
            from beeagent_module.integrations.beescan.case_state import load_case
            from beeagent_module.integrations.beescan.executions import records_for_run

            login_source = login_diagnostic.get("login_source_path")
            post_redirect_path = login_diagnostic.get("login_redirect_path")
            identity_path = login_diagnostic.get("identity_path")
            expected_context = conversation_binding[1]
            prior_runs = {
                item.get("run_id"): item
                for item in conversation_state.get("runs", [])
                if type(item) is dict and type(item.get("run_id")) is str
            }
            context_matches = (
                expected_context.get("target") == current_policy.transport.origin
                and expected_context.get("scope") == current_policy.transport.scope_id
                and expected_context.get("authority")
                == current_policy.transport.mission_id
                and prior_case_for_redirect.get("origin")
                == current_policy.transport.origin
            )
            try:
                canonical_login_source = api_domain.canonical_resource(
                    current_policy.transport.origin, "/", login_source
                )
                canonical_identity = api_domain.canonical_resource(
                    current_policy.transport.origin, "/", identity_path
                )
                canonical_post_redirect = (
                    api_domain.canonical_resource(
                        current_policy.transport.origin, "/", post_redirect_path
                    )
                    if post_redirect_path is not None
                    else None
                )
            except TypeError, ValueError:
                canonical_login_source = None
                canonical_identity = None
                canonical_post_redirect = None
            if (
                context_matches
                and canonical_login_source == login_source
                and canonical_identity == identity_path
                and read_only_resource(login_source)
                and read_only_resource(identity_path)
                and (
                    post_redirect_path is None
                    or canonical_post_redirect == post_redirect_path
                    and read_only_resource(post_redirect_path)
                )
            ):
                verified_protected_paths = set()
                protected_redirect_candidates = 0
                for redirect in prior_case_for_redirect.get("redirect_resources", []):
                    source_path = redirect.get("relative_url")
                    destination = redirect.get("destination")
                    if (
                        redirect.get("outcome") != "followed"
                        or destination != login_source
                        or not read_only_resource(source_path)
                        or api_domain.canonical_resource(
                            current_policy.transport.origin, "/", source_path
                        )
                        != source_path
                    ):
                        continue
                    protected_redirect_candidates += 1
                    for prior_run_id in prior_case_for_redirect.get("segments", []):
                        prior_run = prior_runs.get(prior_run_id)
                        if (
                            prior_run is None
                            or redirect_evidence_authority is None
                            or prior_run.get("authority_sha256")
                            != redirect_evidence_authority
                            or prior_run.get("context", {}).get("target")
                            != current_policy.transport.origin
                            or prior_run.get("context", {}).get("scope")
                            != current_policy.transport.scope_id
                            or prior_run.get("context", {}).get("authority")
                            != current_policy.transport.mission_id
                        ):
                            continue
                        try:
                            prior_records = records_for_run(
                                web_invocation.service,
                                conversation_binding[0],
                                prior_run,
                                conversation_binding[2],
                            )
                        except OSError, PermissionError, RuntimeError, ValueError:
                            continue
                        verified_redirect = False
                        for record in prior_records:
                            for http_record in record.get("http_records", []):
                                if (
                                    http_record.get("method") != "GET"
                                    or http_record.get("path") != source_path
                                    or http_record.get("status_code")
                                    != redirect.get("status_code")
                                ):
                                    continue
                                if redirect_evidence_snapshot is None:
                                    continue
                                try:
                                    previous_source = redirect_evidence_snapshot.json(
                                        http_record["source_run_id"], "source.json"
                                    )
                                except KeyError, OSError, ValueError:
                                    continue
                                facts = previous_source.get("facts", {})
                                request = facts.get("request", {})
                                if (
                                    digest(previous_source)
                                    != http_record.get("request_sha256")
                                    or request.get("http_method") != "GET"
                                    or request.get("relative_url") != source_path
                                    or facts.get("status_code")
                                    != redirect.get("status_code")
                                ):
                                    continue
                                try:
                                    observed_destination = (
                                        api_domain.canonical_resource(
                                            current_policy.transport.origin,
                                            source_path,
                                            facts.get("redirect_location"),
                                        )
                                    )
                                except TypeError, ValueError:
                                    continue
                                if observed_destination == login_source:
                                    verified_redirect = True
                                    break
                            if verified_redirect:
                                break
                        if verified_redirect:
                            verified_protected_paths.add(source_path)
                            break
                if len(verified_protected_paths) == 1:
                    protected_path = next(iter(verified_protected_paths))
                    matching_surfaces = [
                        entry["surface"]
                        for entry in prior_case_for_redirect.get("entries", [])
                        if any(
                            resource.get("relative_url") == protected_path
                            for resource in entry.get("surface", {}).get(
                                "resources", []
                            )
                        )
                    ]
                    if len(matching_surfaces) == 1:
                        from beeagent_module.integrations.beescan.discovery_dast import (
                            restore_surface,
                        )

                        candidate_surface = restore_surface(matching_surfaces[0])
                        if candidate_surface.context_id == general_case.intent.binding:
                            rediscovery_path = protected_path
                            rediscovery_source_surface = candidate_surface
                            rediscovery_depth = next(
                                resource.depth
                                for resource in candidate_surface.resources
                                if resource.relative_url == protected_path
                            )
                            rediscovery_parented = True
                            status["protected_resource_selection"] = (
                                "prior_signed_redirect"
                            )
                        else:
                            status["protected_resource_selection"] = (
                                "prior_resource_context_mismatch"
                            )
                    else:
                        status["protected_resource_selection"] = (
                            "prior_resource_evidence_unavailable"
                        )
                elif len(verified_protected_paths) > 1:
                    status["protected_resource_selection"] = (
                        "ambiguous_signed_redirects"
                    )
                elif protected_redirect_candidates:
                    status["protected_resource_selection"] = "signed_source_unavailable"
                    status["reason"] = "protected_resource_evidence_unavailable"
                    status["next_actions"] = [
                        "A protected-resource redirect was recorded, but its signed HTTP source could not be verified. Repeat authorized discovery before continuing; no resource was selected from an unverified redirect."
                    ]
                from beeagent_module.integrations.beescan.discovery_dast import (
                    restore_surface,
                )

                expired_sources = []
                expired_urls = {
                    item["relative_url"]
                    for item in skipped_resources
                    if item.get("reason") == "prior_query_source_expired"
                }
                for entry in prior_case_for_redirect.get("entries", []):
                    try:
                        candidate_surface = restore_surface(entry["surface"])
                    except KeyError, TypeError, ValueError:
                        continue
                    relevant = [
                        resource
                        for resource in candidate_surface.resources
                        if resource.relative_url in expired_urls
                        and resource.relation in {"author", "identity", "link"}
                    ]
                    if not relevant:
                        continue
                    try:
                        canonical_source = api_domain.canonical_resource(
                            current_policy.transport.origin,
                            "/",
                            candidate_surface.relative_url,
                        )
                    except TypeError, ValueError:
                        continue
                    if (
                        canonical_source == candidate_surface.relative_url
                        and read_only_resource(candidate_surface.relative_url)
                        and candidate_surface.status_code == 200
                    ):
                        expired_sources.append(candidate_surface)
                if expired_sources:
                    candidate_surface = next(
                        (item for item in expired_sources if item.relative_url == "/"),
                        expired_sources[0],
                    )
                    if rediscovery_path is None:
                        rediscovery_path = candidate_surface.relative_url
                        rediscovery_source_surface = candidate_surface
                        rediscovery_depth = candidate_surface.depth
                        rediscovery_parented = False
                        status["protected_resource_selection"] = (
                            "prior_query_source_expired"
                        )
                    elif rediscovery_path != candidate_surface.relative_url:
                        pending_expired_query_source = candidate_surface
            if redirect_evidence_snapshot is not None:
                redirect_evidence_snapshot.verify()
            snapshot.verify()
        if rediscovery_path is None and multifamily:
            expired_urls = {
                item.get("relative_url")
                for item in skipped_resources
                if item.get("reason") == "prior_query_source_expired"
            }
            expired_paths = {
                urlsplit(value).path for value in expired_urls if type(value) is str
            }
            expired_sources = [
                surface
                for surface in general_case.surfaces
                if surface.status_code == 200
                and any(
                    urlsplit(resource.relative_url).path in expired_paths
                    and resource.relation in {"author", "identity", "link"}
                    for resource in surface.resources
                )
            ]
            status["resume_refresh_source_count"] = len(expired_sources)
            status["resume_stale_endpoint_count"] = len(expired_paths)
            if expired_sources:
                candidate_surface = next(
                    (item for item in expired_sources if item.relative_url == "/"),
                    expired_sources[0],
                )
                rediscovery_path = candidate_surface.relative_url
                rediscovery_source_surface = candidate_surface
                rediscovery_depth = candidate_surface.depth
                rediscovery_parented = False
                status["protected_resource_selection"] = "prior_query_source_expired"
        if resume_case_id is not None and multifamily and rediscovery_path is None:
            root_surface = next(
                (
                    surface
                    for surface in general_case.surfaces
                    if surface.relative_url == "/"
                ),
                None,
            )
            if root_surface is not None and any(
                "?" in resource.relative_url for resource in root_surface.resources
            ):
                rediscovery_path = root_surface.relative_url
                rediscovery_source_surface = root_surface
                rediscovery_depth = root_surface.depth
                status["protected_resource_selection"] = "resume_root_refresh"
        if rediscovery_path is not None:
            skipped_resources[:] = [
                item
                for item in skipped_resources
                if not (
                    item.get("reason") == "redirect_followed"
                    and item.get("relative_url") == rediscovery_path
                )
            ]

        if general_case.surfaces:
            initial = api_domain.decide_general(
                general_case,
                catalog=catalog,
                available_capabilities=(api_domain.CAPABILITY,),
                at=datetime.now(UTC),
                continue_verification=multifamily,
                prioritize_navigation=login_navigation,
                excluded_relative_urls=excluded_resources(),
            )
            selected = (
                intent.request("resource", initial.resource.relative_url)
                if initial.resource
                else None
            )
            depth = initial.resource.depth if initial.resource else 0
            if initial.resource is None and multifamily:
                status["reason"] = initial.reason
        else:
            selected = intent.discovery
            depth = 0
        if rediscovery_path is not None and general_case.surfaces:
            selected = intent.request("resource", rediscovery_path)
            depth = rediscovery_depth
        redirect_chain = []
        while selected is not None:
            identity_confirmed = False
            authorize()
            if (len(general_case.surfaces) if multifamily else len(general_entries)) + (
                verification_step_count() if multifamily else 0
            ) >= case_step_budget:
                reason = (
                    "budget_exhausted"
                    if single_session_profile is not None
                    else "step_budget_exhausted"
                )
                status.update(
                    reason=reason,
                    budget_accounting=budget_accounting(),
                    next_actions=[
                        "Continue the remaining authorized resource checks in a new Run with an approved Case budget."
                    ],
                )
                break
            if (
                status["request_count"] + prior_case_metrics.get("request_count", 0)
                if multifamily
                else status["capture_launch_count"]
            ) >= case_request_budget():
                reason = (
                    "budget_exhausted"
                    if single_session_profile is not None
                    else "request_budget_exhausted"
                )
                status.update(
                    reason=reason,
                    budget_accounting=budget_accounting(),
                    next_actions=[
                        "Continue the remaining authorized resource checks in a new Run with an approved Case budget."
                    ],
                )
                break
            if (
                integrated
                and "?" in selected.relative_url
                and selected.relative_url not in transient_query_sources
            ):
                status.update(
                    reason="no_eligible_source",
                    next_actions=[
                        "Rediscover the authorized source before continuing; query values are not retained."
                    ],
                )
                break
            general_checkpoint(pending=True)
            facts, count = capture(selected, reauthorize=authorize)
            redirect_terminal = False
            if type(facts) is dict:
                redirect_evidence_refs = persist_redirect_source(
                    facts, selected, api(selected.child_run_id)
                )
                location = facts["redirect_location"]
                redirect_resources.append(
                    {
                        "relative_url": selected.relative_url,
                        "status_code": facts["status_code"],
                        "destination": None,
                        "outcome": "refused",
                        "evidence_refs": redirect_evidence_refs,
                    }
                )
                if location is not None and len(redirect_chain) < 3:
                    try:
                        destination = api_domain.canonical_resource(
                            current_policy.transport.origin,
                            selected.relative_url,
                            location,
                        )
                        if (
                            multifamily
                            and destination is not None
                            and not read_only_resource(destination)
                        ):
                            destination = None
                    except ValueError:
                        destination = None
                    if destination is not None and destination not in redirect_chain:
                        redirect_resources[-1]["destination"] = destination
                        redirect_resources[-1]["outcome"] = "followed"
                        redirect_chain.append(selected.relative_url)
                        selected = intent.request("resource", destination)
                        continue
                skipped_resources.append(
                    {
                        "relative_url": selected.relative_url,
                        "reason": "redirect_destination_refused"
                        if (
                            location is not None
                            or selected.relative_url in redacted_query_redirects
                        )
                        else "redirect_location_missing",
                    }
                )
                redirect_chain = []
                redirect_terminal = True
                facts = None
            if facts is None:
                if not redirect_terminal:
                    skipped_resources.append(
                        {
                            "relative_url": selected.relative_url,
                            "reason": "unsupported_response_type",
                        }
                    )
                decision = api_domain.decide_general(
                    general_case,
                    catalog=catalog,
                    available_capabilities=(api_domain.CAPABILITY,),
                    at=datetime.now(UTC),
                    continue_verification=multifamily,
                    prioritize_navigation=login_navigation,
                    excluded_relative_urls=excluded_resources(),
                )
                case_decisions.append(
                    {
                        "reason": decision.reason,
                        "action_id": decision.resource.action_id
                        if decision.resource
                        else None,
                        "guidance": decision.guidance,
                    }
                )
                status.update(
                    reason=decision.reason,
                    next_actions=[next_action(decision)],
                )
                if decision.resource is None:
                    break
                selected = intent.request("resource", decision.resource.relative_url)
                depth = decision.resource.depth
                continue
            persist_source(facts)
            if count != 1 or not verify_source(facts):
                raise ValueError("unauthenticated_investigation_source")
            expired_query_fallback = _expired_query_fallback(
                pending_expired_query_source,
                facts.status_code,
                facts.request.relative_url,
                selected.relative_url,
                rediscovery_path,
            )
            if expired_query_fallback is not None:
                status["evidence_refs"] = sorted(
                    {*status["evidence_refs"], *facts.evidence_refs}
                )
                rediscovery_path = expired_query_fallback.relative_url
                rediscovery_source_surface = expired_query_fallback
                rediscovery_depth = expired_query_fallback.depth
                rediscovery_parented = False
                pending_expired_query_source = None
                selected = intent.request("resource", rediscovery_path)
                depth = rediscovery_depth
                continue
            if (
                web_invocation is not None
                and config.get("login_bootstrap", {}).get("enabled") is True
                and facts.content_type in {"text/html", "application/xhtml+xml"}
                and facts.response_id in transient_content
            ):
                web_invocation.service.conversations.observe_login_form(
                    web_invocation,
                    facts.request.child_run_id,
                    digest(snapshot.json(facts.request.child_run_id, "source.json")),
                    transient_content[facts.response_id].reveal_to_host(),
                    selected.relative_url,
                    facts.status_code,
                )
                binding = getattr(web_invocation, "conversation_binding", None)
                form = (
                    web_invocation.service.conversations.login_forms.get(binding[0])
                    if binding
                    else None
                )
                if form and form.get("discovery_run") == run_id:
                    status.update(reason="login_form_observed")
                    observed_login_resources.add(selected.relative_url)
                    if not redirect_chain and not credentials_available:
                        status.update(
                            next_actions=[
                                "A supported login form was observed. Confirm Test Access for this Case to continue the same bounded discovery with the authenticated session."
                            ]
                        )
                        general_checkpoint(pending=False)
                        break
            if redirect_chain:
                redirect_resources.append(
                    {
                        "relative_url": selected.relative_url,
                        "status_code": facts.status_code,
                        "destination": None,
                        "outcome": "captured",
                        "evidence_refs": list(facts.evidence_refs),
                    }
                )
                skipped_resources.extend(
                    {
                        "relative_url": item,
                        "reason": "redirect_followed",
                    }
                    for item in (*redirect_chain, selected.relative_url)
                )
                redirect_chain = []
                if (
                    selected.relative_url in observed_login_resources
                    and not credentials_available
                ):
                    status.update(
                        reason="login_form_observed",
                        next_actions=[
                            "A supported login form was observed. Confirm Test Access for this Case to continue the same bounded discovery with the authenticated session."
                        ],
                    )
                    general_checkpoint(pending=False)
                    break
                decision = api_domain.decide_general(
                    general_case,
                    catalog=catalog,
                    available_capabilities=(api_domain.CAPABILITY,),
                    at=datetime.now(UTC),
                    continue_verification=multifamily,
                    prioritize_navigation=login_navigation,
                    excluded_relative_urls=excluded_resources(),
                )
                case_decisions.append(
                    {
                        "reason": decision.reason,
                        "action_id": decision.resource.action_id
                        if decision.resource
                        else None,
                        "guidance": decision.guidance,
                    }
                )
                status.update(
                    reason=decision.reason,
                    next_actions=[next_action(decision)],
                    evidence_refs=sorted(
                        {
                            *status["evidence_refs"],
                            *facts.evidence_refs,
                        }
                    ),
                )
                if decision.resource is None:
                    break
                selected = intent.request("resource", decision.resource.relative_url)
                depth = decision.resource.depth
                continue
            content = transient_content[facts.response_id]
            identity_link_urls = set()
            owned_account_link_urls = set()
            if (
                multifamily
                and web_invocation is not None
                and single_session_profile is not None
                and single_session_profile.get("kind") == "single_session"
                and session_credential_present
                and facts.status_code == 200
            ):
                from beeagent_module.integrations.beescan.access_discovery import (
                    diagnostic_relative_url,
                    observe,
                    safe_link,
                )

                profile = single_session_profile
                query_source = transient_query_sources.get(selected.relative_url)
                observed_path = (
                    query_source.reveal_to_host()
                    if query_source is not None
                    else selected.relative_url
                )
                parser_diagnostic = {}
                identity, objects, _ = observe(
                    content.reveal_to_host(),
                    facts.content_type,
                    current_policy.transport.origin,
                    observed_path,
                    {
                        "account_id": profile["principal_id"],
                        "role": "operator",
                    },
                    diagnostic=parser_diagnostic,
                )
                identity_link_urls = {
                    safe_link(
                        current_policy.transport.origin,
                        observed_path,
                        item["url"],
                    )
                    for item in objects
                    if item.get("relation_kind") == "author_identity"
                }
                identity_link_urls.discard(None)
                owned_account_link_urls = {
                    safe_link(
                        current_policy.transport.origin,
                        observed_path,
                        item["url"],
                    )
                    for item in objects
                    if item.get("relation_kind") == "owned_account_link"
                }
                owned_account_link_urls.discard(None)
                source_ref = (
                    "source-"
                    + hmac.digest(
                        source_key, facts.response_id.encode(), "sha256"
                    ).hex()[:48]
                )
                single_session_sources[source_ref] = {
                    "run_id": facts.request.child_run_id,
                    "evidence_refs": facts.evidence_refs,
                    "source_sha256": digest(
                        snapshot.json(facts.request.child_run_id, "source.json")
                    ),
                }
                for record in objects:
                    if (
                        record.get("relation_kind") == "author_identity"
                        and authenticated_session
                        and len(single_session_identity_links) < 64
                    ):
                        single_session_identity_links.append(
                            {
                                "record": record,
                                "source_ref": source_ref,
                                "response_id": facts.response_id,
                                "source_path": observed_path,
                                "source_run_id": facts.request.child_run_id,
                                "source_sha256": single_session_sources[source_ref][
                                    "source_sha256"
                                ],
                                "evidence_refs": facts.evidence_refs,
                            }
                        )
                identity_confirmed = (
                    identity is not None and len(identity) > 3 and bool(identity[2])
                )
                single_session_identity = single_session_identity or identity_confirmed
                if (
                    identity_confirmed
                    and identity is not None
                    and identity[3] == profile["principal_id"]
                ):
                    authenticated_session = True
                    login_navigation = False
                    status["login_lifecycle"].update(
                        authenticated_session="available",
                        authentication_navigation="not_selected",
                    )
                session_id = (
                    "session-"
                    + hmac.digest(
                        source_key,
                        (run_id + profile["principal_id"]).encode(),
                        "sha256",
                    ).hex()[:48]
                )
                if identity_confirmed and identity is not None:
                    identity_path, identity_selector, _, identity_value = identity
                    if identity_value == profile["principal_id"]:
                        single_session_bindings["identity"] = {
                            "case_id": general_case.case_id,
                            "source_ref": source_ref,
                            "response_id": facts.response_id,
                            "source_run_id": facts.request.child_run_id,
                            "source_sha256": single_session_sources[source_ref][
                                "source_sha256"
                            ],
                            "relative_url": identity_path,
                            "identity_selector": identity_selector,
                        }
                for record in objects:
                    if (
                        len(single_session_foreign_records) >= 64
                        or not record.get("fields")
                        or record.get("visibility") != "private"
                    ):
                        continue
                    locator = safe_link(
                        current_policy.transport.origin,
                        observed_path,
                        record.get("url"),
                    )
                    if locator is None:
                        continue
                    parsed = urlsplit(locator)
                    try:
                        pairs = parse_qsl(
                            parsed.query, strict_parsing=True, keep_blank_values=True
                        )
                    except ValueError:
                        continue
                    if (
                        len(pairs) != 1
                        or pairs[0][1] != str(record.get("id"))
                        or record.get("owner") is None
                    ):
                        continue
                    try:
                        shape = (
                            "shape-"
                            + hmac.digest(
                                source_key,
                                json.dumps(
                                    (
                                        record["type"],
                                        record["object_key"],
                                        record["fields"],
                                    ),
                                    sort_keys=True,
                                ).encode(),
                                "sha256",
                            ).hex()[:48]
                        )
                        if str(record["owner"]) == profile["principal_id"]:
                            if len(single_session_objects) >= 64:
                                continue
                            object_ref = (
                                "object-"
                                + hmac.digest(
                                    source_key, str(record["id"]).encode(), "sha256"
                                ).hex()[:48]
                            )
                            if object_ref in single_session_bindings:
                                continue
                            endpoint, (name, _) = parsed.path, pairs[0]
                            single_session_objects.append(
                                DiscoveredObject(
                                    general_case.case_id,
                                    profile["principal_id"],
                                    session_id,
                                    source_ref,
                                    facts.response_id,
                                    object_ref,
                                    endpoint,
                                    shape,
                                    profile["principal_id"],
                                    "private",
                                    True,
                                    True,
                                    (name,),
                                )
                            )
                            own_binding = {
                                "case_id": general_case.case_id,
                                "session_id": session_id,
                                "source_ref": source_ref,
                                "response_id": facts.response_id,
                                "source_run_id": facts.request.child_run_id,
                                "source_sha256": single_session_sources[source_ref][
                                    "source_sha256"
                                ],
                                "evidence_refs": facts.evidence_refs,
                                "relative_url": locator,
                                "endpoint": endpoint,
                                "parameter": name,
                                "object_ref": object_ref,
                                "object_id": record["id"],
                                "owner_id": profile["principal_id"],
                                "object_type": record.get("type"),
                                "object_selector": record.get(
                                    "object_selector", record["object_key"]
                                ),
                                "owner_selector": record["owner_selector"],
                                "private_fields": record["fields"],
                            }
                            single_session_bindings[object_ref] = own_binding
                            observed_login_resources.add(selected.relative_url)
                            identity_binding = single_session_bindings.get("identity")
                            task_candidates = _explicit_task_identifiers(
                                current_task["task"],
                                profile["principal_id"],
                                endpoint,
                                name,
                                current_policy.transport.origin,
                            )
                            username_candidate = (
                                not task_candidates
                                and len(task_target_usernames) == 1
                                and name == "id"
                                and record["id"] == profile["principal_id"]
                                and record.get("type") == "account"
                                and record.get("owner") == profile["principal_id"]
                            )
                            if identity_binding and (
                                len(task_candidates) == 1 or username_candidate
                            ):
                                candidate_value = (
                                    next(iter(task_candidates))
                                    if task_candidates
                                    else next(iter(task_target_usernames))
                                )
                                candidate_ref = (
                                    "candidate-"
                                    + hmac.digest(
                                        source_key,
                                        json.dumps(
                                            (candidate_value, endpoint, name),
                                            sort_keys=True,
                                        ).encode(),
                                        "sha256",
                                    ).hex()[:48]
                                )
                                task_ref = (
                                    "task-"
                                    + hmac.digest(
                                        source_key,
                                        current_task["task"].encode(),
                                        "sha256",
                                    ).hex()[:48]
                                )
                                foreign = ForeignCandidate(
                                    general_case.case_id,
                                    profile["principal_id"],
                                    session_id,
                                    "task",
                                    task_ref,
                                    candidate_ref,
                                    endpoint,
                                    name,
                                )
                                if not any(
                                    type(item) is ForeignCandidate
                                    and item.candidate_ref == candidate_ref
                                    and item.endpoint_path == endpoint
                                    and item.parameter_name == name
                                    for item in single_session_objects
                                ):
                                    single_session_objects.append(foreign)
                                foreign_url = (
                                    endpoint
                                    + "?"
                                    + urlencode([(name, candidate_value)])
                                )
                                single_session_bindings[candidate_ref] = {
                                    **own_binding,
                                    "provenance_kind": "task",
                                    "task_sha256": digest(current_task["task"]),
                                    **(
                                        {
                                            "candidate_resolution": (
                                                "username_from_principal_id"
                                            )
                                        }
                                        if username_candidate
                                        else {}
                                    ),
                                    "identity_source_ref": identity_binding[
                                        "source_ref"
                                    ],
                                    "identity_source_sha256": identity_binding[
                                        "source_sha256"
                                    ],
                                    "own_source_ref": own_binding["source_ref"],
                                    "own_source_sha256": own_binding["source_sha256"],
                                    "own_evidence_refs": own_binding["evidence_refs"],
                                    "authorization_reference": profile[
                                        "authorization_reference"
                                    ],
                                    "verification_authorization_reference": profile[
                                        "verification_authorization_reference"
                                    ],
                                    "source_ref": task_ref,
                                    "relative_url": foreign_url,
                                    "candidate_ref": candidate_ref,
                                    "object_id": candidate_value,
                                    "owner_id": candidate_value,
                                }
                        else:
                            single_session_foreign_records.append(
                                {
                                    "record": record,
                                    "locator": locator,
                                    "source_ref": source_ref,
                                    "response_id": facts.response_id,
                                    "source_run_id": facts.request.child_run_id,
                                    "source_sha256": single_session_sources[source_ref][
                                        "source_sha256"
                                    ],
                                    "evidence_refs": facts.evidence_refs,
                                    "session_id": session_id,
                                    "shape": shape,
                                }
                            )
                    except KeyError, TypeError, ValueError:
                        continue
                for candidate_source in single_session_foreign_records:
                    record = candidate_source["record"]
                    parsed = urlsplit(candidate_source["locator"])
                    pairs = parse_qsl(
                        parsed.query, strict_parsing=True, keep_blank_values=True
                    )
                    if len(pairs) != 1:
                        continue
                    name, candidate_value = pairs[0]
                    candidate_ref = (
                        "candidate-"
                        + hmac.digest(
                            source_key,
                            json.dumps(
                                (candidate_value, parsed.path, name), sort_keys=True
                            ).encode(),
                            "sha256",
                        ).hex()[:48]
                    )
                    for own in single_session_objects:
                        if (
                            type(own) is not DiscoveredObject
                            or own.shape != candidate_source["shape"]
                            or own.relative_url != parsed.path
                            or name not in own.parameter_names
                            or single_session_bindings.get(own.object_ref, {}).get(
                                "object_id"
                            )
                            == record.get("id")
                            or own.source_ref == candidate_source["source_ref"]
                        ):
                            continue
                        if any(
                            type(item) is ForeignCandidate
                            and item.candidate_ref == candidate_ref
                            and item.endpoint_path == parsed.path
                            and item.parameter_name == name
                            and item.provenance_kind == "authenticated_http"
                            for item in single_session_objects
                        ):
                            continue
                        foreign = ForeignCandidate(
                            general_case.case_id,
                            profile["principal_id"],
                            candidate_source["session_id"],
                            "authenticated_http",
                            candidate_source["source_ref"],
                            candidate_ref,
                            parsed.path,
                            name,
                        )
                        single_session_objects[:] = [
                            item
                            for item in single_session_objects
                            if not (
                                type(item) is ForeignCandidate
                                and item.candidate_ref == candidate_ref
                                and item.endpoint_path == parsed.path
                                and item.parameter_name == name
                            )
                        ]
                        single_session_objects.append(foreign)
                        single_session_bindings[candidate_ref] = {
                            "case_id": general_case.case_id,
                            "session_id": candidate_source["session_id"],
                            "provenance_kind": "authenticated_http",
                            "source_ref": candidate_source["source_ref"],
                            "source_run_id": candidate_source["source_run_id"],
                            "source_sha256": candidate_source["source_sha256"],
                            "evidence_refs": candidate_source["evidence_refs"],
                            "response_id": candidate_source["response_id"],
                            "relative_url": candidate_source["locator"],
                            "endpoint": parsed.path,
                            "parameter": name,
                            "candidate_ref": candidate_ref,
                            "object_id": record["id"],
                            "owner_id": record["owner"],
                            "object_selector": record.get(
                                "object_selector", record["object_key"]
                            ),
                            "owner_selector": record["owner_selector"],
                            "private_fields": record["fields"],
                        }
                mapping_ids_by_identity = {}
                identities_by_mapping_id = {}
                for relation in single_session_identity_links:
                    linked = relation["record"]
                    if linked.get("relation_status") != "observed":
                        continue
                    mapping_ids_by_identity.setdefault(
                        linked["owner"].casefold(), set()
                    ).add(linked["id"])
                    identities_by_mapping_id.setdefault(linked["id"], set()).add(
                        linked["owner"].casefold()
                    )
                ambiguous_author_mapping = (
                    bool(
                        (parser_diagnostic.get("author_mapping_diagnostic") or {}).get(
                            "ambiguity"
                        )
                    )
                    or any(
                        relation["record"].get("relation_status") == "ambiguous"
                        for relation in single_session_identity_links
                    )
                    or any(
                        len(values) > 1
                        for values in (
                            *mapping_ids_by_identity.values(),
                            *identities_by_mapping_id.values(),
                        )
                    )
                )
                author_link_status = (
                    "ambiguous"
                    if ambiguous_author_mapping
                    else "observed"
                    if mapping_ids_by_identity
                    else parser_diagnostic.get("author_link_status", "unconfirmed")
                )
                author_candidate_reason_codes = []
                own_account_bindings = [
                    (own, single_session_bindings.get(own.object_ref))
                    for own in single_session_objects
                    if type(own) is DiscoveredObject
                    and single_session_bindings.get(own.object_ref) is not None
                    and single_session_bindings[own.object_ref].get("object_type")
                    == "account"
                    and own.owner_id == profile["principal_id"]
                    and own.visibility == "private"
                    and own.complete
                    and own.identity_verified
                ]
                if ambiguous_author_mapping:
                    author_candidate_reason_codes.append("author_identity_conflict")
                elif (
                    author_link_status in {"observed", "ambiguous"}
                    and not own_account_bindings
                ):
                    author_candidate_reason_codes.append("own_account_binding_missing")
                if (
                    authenticated_session
                    and single_session_bindings.get("identity") is not None
                    and author_link_status == "observed"
                ):
                    for relation in single_session_identity_links:
                        record = relation["record"]
                        owner_identity = record["owner"]
                        candidate_value = record["id"]
                        if record.get("relation_status") != "observed":
                            continue
                        if (
                            owner_identity.casefold()
                            == profile["principal_id"].casefold()
                        ):
                            author_candidate_reason_codes.append(
                                "author_is_current_principal"
                            )
                            continue
                        if (
                            task_target_usernames
                            and owner_identity.casefold() not in task_target_usernames
                        ):
                            author_candidate_reason_codes.append(
                                "author_not_requested_identity"
                            )
                            continue
                        for own in single_session_objects:
                            if type(own) is not DiscoveredObject:
                                continue
                            own_binding = single_session_bindings.get(own.object_ref)
                            if (
                                own_binding is None
                                or own_binding.get("object_type") != "account"
                                or own.owner_id != profile["principal_id"]
                                or own.visibility != "private"
                                or not own.complete
                                or not own.identity_verified
                            ):
                                continue
                            if own_binding.get("object_id") == candidate_value:
                                author_candidate_reason_codes.append(
                                    "candidate_same_as_owned_object"
                                )
                                continue
                            if own.source_ref == relation["source_ref"]:
                                author_candidate_reason_codes.append(
                                    "cross_source_binding_missing"
                                )
                                continue
                            target_identity_covered = True
                            endpoint = own.relative_url
                            name = own.parameter_names[0]
                            foreign_url = (
                                endpoint + "?" + urlencode([(name, candidate_value)])
                            )
                            if not read_only_resource(foreign_url):
                                continue
                            candidate_ref = (
                                "candidate-"
                                + hmac.digest(
                                    source_key,
                                    json.dumps(
                                        (
                                            candidate_value,
                                            endpoint,
                                            name,
                                            owner_identity,
                                        ),
                                        sort_keys=True,
                                    ).encode(),
                                    "sha256",
                                ).hex()[:48]
                            )
                            if any(
                                type(item) is ForeignCandidate
                                and item.candidate_ref == candidate_ref
                                for item in single_session_objects
                            ):
                                continue
                            foreign = ForeignCandidate(
                                general_case.case_id,
                                profile["principal_id"],
                                own.session_id,
                                "authenticated_http",
                                relation["source_ref"],
                                candidate_ref,
                                endpoint,
                                name,
                            )
                            single_session_objects.append(foreign)
                            author_candidate_reason_codes.append(
                                "foreign_candidate_ready"
                            )
                            single_session_bindings[candidate_ref] = {
                                "case_id": general_case.case_id,
                                "session_id": own.session_id,
                                "provenance_kind": "authenticated_http",
                                "correlation_kind": "article_author_identity",
                                "source_ref": relation["source_ref"],
                                "source_run_id": relation["source_run_id"],
                                "source_sha256": relation["source_sha256"],
                                "evidence_refs": relation["evidence_refs"],
                                "response_id": relation["response_id"],
                                "source_path": relation["source_path"],
                                "relative_url": foreign_url,
                                "endpoint": endpoint,
                                "parameter": name,
                                "candidate_ref": candidate_ref,
                                "object_id": candidate_value,
                                "owner_id": owner_identity,
                                "object_type": "account",
                                "object_selector": own_binding["object_selector"],
                                "owner_selector": "p[username]",
                                "identity_selector": record["owner_selector"],
                                "observed_link_url": record["url"],
                                "observed_identifier_parameter": record["object_key"],
                                "private_fields": own_binding["private_fields"],
                            }
                try:
                    query_parameter_names = sorted(
                        {
                            name
                            for name, _ in parse_qsl(
                                urlsplit(observed_path).query,
                                keep_blank_values=True,
                            )
                            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", name)
                        }
                    )[:16]
                except ValueError:
                    query_parameter_names = []
                allowed_candidates = [
                    item
                    for item in single_session_objects
                    if type(item) is ForeignCandidate
                    and (
                        item.provenance_kind != "task"
                        or single_session_bindings.get(item.candidate_ref, {}).get(
                            "candidate_resolution"
                        )
                        == "username_from_principal_id"
                        or any(
                            relation["record"].get("relation_status") == "observed"
                            and str(relation["record"].get("id"))
                            == str(
                                single_session_bindings.get(item.candidate_ref, {}).get(
                                    "object_id"
                                )
                            )
                            for relation in single_session_identity_links
                        )
                        or any(
                            str(candidate_source["record"].get("id"))
                            == str(
                                single_session_bindings.get(item.candidate_ref, {}).get(
                                    "object_id"
                                )
                            )
                            and candidate_source["record"].get("owner")
                            != profile["principal_id"]
                            for candidate_source in single_session_foreign_records
                        )
                    )
                ]
                owned_private_object_count = parser_diagnostic.get(
                    "owned_private_object_count", 0
                )
                status.setdefault("single_session_discovery", [])
                if len(status["single_session_discovery"]) < 64:
                    status["single_session_discovery"].append(
                        {
                            "path": diagnostic_relative_url(observed_path),
                            "query_parameter_names": query_parameter_names,
                            "content_type": facts.content_type,
                            "identity_observed": parser_diagnostic.get(
                                "identity_observed", False
                            ),
                            "identity_matches_principal": parser_diagnostic.get(
                                "identity_matches_principal", False
                            ),
                            "authenticated_session_confirmed": authenticated_session,
                            "private_data_observed": parser_diagnostic.get(
                                "private_data_observed", False
                            ),
                            "private_data_exposure_confirmed": parser_diagnostic.get(
                                "private_data_exposure_confirmed", False
                            ),
                            "container_types": parser_diagnostic.get(
                                "container_types", []
                            ),
                            "username_marker_present": parser_diagnostic.get(
                                "username_marker_present", False
                            ),
                            "private_field_present": parser_diagnostic.get(
                                "private_field_present", False
                            ),
                            "discovered_private_fields": parser_diagnostic.get(
                                "discovered_private_fields", []
                            ),
                            "private_field_owner_matches": parser_diagnostic.get(
                                "private_field_owner_matches", False
                            ),
                            "private_object_count": parser_diagnostic.get(
                                "private_object_count", 0
                            ),
                            "owned_private_object_count": owned_private_object_count,
                            "object_count": sum(
                                item.get("relation_kind")
                                not in {"author_identity", "owned_account_link"}
                                for item in objects
                            ),
                            "allowed_candidate_count": len(allowed_candidates),
                            "author_link_count": parser_diagnostic.get(
                                "author_link_count", 0
                            ),
                            "author_link_status": author_link_status,
                            "author_mapping_diagnostic": parser_diagnostic.get(
                                "author_mapping_diagnostic"
                            ),
                            "author_candidate_reason_codes": list(
                                dict.fromkeys(author_candidate_reason_codes)
                            )[:6],
                            "requests_completed": status["request_count"],
                            "candidate_provenance_kinds": sorted(
                                {item.provenance_kind for item in allowed_candidates}
                            ),
                            "reason_code": (
                                "candidate_observed"
                                if allowed_candidates
                                else "author_mapping_ambiguous"
                                if author_link_status == "ambiguous"
                                else "author_link_unconfirmed"
                                if author_link_status == "unconfirmed"
                                else parser_diagnostic.get("rejection_reason")
                                if not owned_private_object_count
                                else "foreign_candidate_not_observed"
                            ),
                        }
                    )
            transient_content.pop(facts.response_id)
            observed_entries = ()
            if integrated:
                from beescan.domain.assessment_selection import observe_entries

                observed_entries = observe_entries(
                    intent,
                    facts,
                    content,
                    depth=depth,
                    at=datetime.now(UTC),
                )
            surface, answer = api_domain.observe_surface(
                intent,
                facts,
                content,
                depth=depth,
                requested_field=field,
                at=datetime.now(UTC),
            )
            if integrated:
                from beescan.domain.debug_disclosure import SensitiveValue

                from beeagent_module.integrations.beescan.access_discovery import (
                    GetLinks,
                    safe_link,
                )

                observed_links = {
                    value.reveal_to_host()
                    for descriptor, value in observed_entries
                    if descriptor.relation in {"link", "form"}
                }
                identity_resources = {
                    item.relative_url
                    for item in surface.resources
                    if item.relation in {"identity", "author"}
                }
                observed_links.update(identity_resources)
                observed_links.difference_update(identity_link_urls)
                for value in tuple(observed_links):
                    try:
                        query_names = {
                            name.casefold()
                            for name, _ in parse_qsl(
                                urlsplit(value).query,
                                strict_parsing=True,
                                keep_blank_values=True,
                            )
                        }
                    except ValueError:
                        query_names = set()
                    if (
                        query_names.intersection(
                            {"id", "user_id", "account_id", "userid", "sub"}
                        )
                        and value not in owned_account_link_urls | identity_resources
                    ):
                        observed_links.discard(value)
                if facts.content_type in {"text/html", "application/xhtml+xml"}:
                    link_parser = GetLinks()
                    link_parser.feed(content.reveal_to_host())
                    link_parser.close()
                    for raw_link in link_parser.links:
                        link = safe_link(
                            current_policy.transport.origin,
                            selected.relative_url,
                            raw_link,
                        )
                        if link is None:
                            continue
                        if link in identity_link_urls:
                            continue
                        parsed_link = urlsplit(link)
                        if not parsed_link.query:
                            continue
                        try:
                            query_pairs = parse_qsl(
                                parsed_link.query,
                                strict_parsing=True,
                                keep_blank_values=True,
                            )
                        except ValueError:
                            continue
                        if any(
                            name.casefold()
                            in {"id", "user_id", "account_id", "userid", "sub"}
                            for name, _ in query_pairs
                        ):
                            if (
                                link in owned_account_link_urls
                                or link in identity_resources
                            ):
                                observed_links.add(link)
                            continue
                        if (
                            len(query_pairs) == 1
                            and re.fullmatch(
                                r"[A-Za-z0-9_.-]{1,128}", query_pairs[0][1]
                            )
                            and parsed_link.query
                            == urlencode([(query_pairs[0][0], query_pairs[0][1])])
                        ):
                            observed_links.add(link)
                explicit_own_url = None
                if (
                    single_session_identity
                    and web_invocation is not None
                    and single_session_profile is not None
                    and single_session_profile.get("kind") == "single_session"
                    and identity_confirmed
                ):
                    explicit_targets = set()
                    task_url_pattern = re.compile(
                        r"(?<![A-Za-z0-9_./:-])(?:(?P<scheme>https?)://"
                        r"(?P<authority>[^/\s?#]+))?"
                        r"(?P<path>/[A-Za-z0-9_./~-]{1,256})\?"
                        r"(?P<query>[A-Za-z0-9_.~%=&-]{1,512})"
                    )
                    for match in task_url_pattern.finditer(current_task["task"]):
                        if match.group("authority") is not None:
                            task_origin = urlsplit(
                                f"{match.group('scheme')}://{match.group('authority')}"
                            )
                            if (
                                f"{task_origin.scheme}://{task_origin.netloc}"
                                != current_policy.transport.origin
                            ):
                                continue
                        query = match.group("query").removesuffix(".")
                        try:
                            target_pairs = parse_qsl(
                                query,
                                strict_parsing=True,
                                keep_blank_values=True,
                            )
                        except ValueError:
                            continue
                        if (
                            len(target_pairs) != 1
                            or target_pairs[0][0] not in {"id", "user_id", "account_id"}
                            or not re.fullmatch(
                                r"[A-Za-z0-9_.-]{1,128}", target_pairs[0][1]
                            )
                            or target_pairs[0][1]
                            == single_session_profile["principal_id"]
                            or query != urlencode(target_pairs)
                        ):
                            continue
                        explicit_targets.add(
                            (
                                match.group("path"),
                                target_pairs[0][0],
                                target_pairs[0][1],
                            )
                        )
                    if len(explicit_targets) == 1:
                        endpoint, parameter, _ = next(iter(explicit_targets))
                        own_url = (
                            endpoint
                            + "?"
                            + urlencode(
                                [(parameter, single_session_profile["principal_id"])]
                            )
                        )
                        if read_only_resource(own_url):
                            token = (
                                "r"
                                + hmac.digest(
                                    source_key, own_url.encode("ascii"), "sha256"
                                ).hex()[:24]
                            )
                            explicit_own_url = endpoint + "?" + parameter + "=" + token
                            transient_query_sources[explicit_own_url] = SensitiveValue(
                                own_url
                            )
                            observed_links.add(explicit_own_url)
                safe_resources = []
                for item in surface.resources:
                    if "?" not in item.relative_url:
                        safe_resources.append(item)
                        continue
                    if (
                        item.relative_url not in observed_links
                        or not read_only_resource(item.relative_url)
                    ):
                        continue
                    parsed = urlsplit(item.relative_url)
                    pairs = parse_qsl(
                        parsed.query, strict_parsing=True, keep_blank_values=True
                    )
                    token = (
                        "r"
                        + hmac.digest(
                            source_key, item.relative_url.encode("ascii"), "sha256"
                        ).hex()[:24]
                    )
                    alias = (
                        parsed.path
                        + "?"
                        + "&".join(key + "=" + token for key, _ in pairs)
                    )
                    try:
                        if (
                            api_domain.canonical_resource(
                                intent.origin, surface.relative_url, alias
                            )
                            != alias
                        ):
                            continue
                    except ValueError:
                        continue
                    previous = transient_query_sources.get(alias)
                    if (
                        previous is not None
                        and previous.reveal_to_host() != item.relative_url
                    ):
                        raise ValueError("query_source_collision")
                    transient_query_sources[alias] = SensitiveValue(item.relative_url)
                    safe_resources.append(replace(item, relative_url=alias))
                if explicit_own_url is not None:
                    own_resource = next(
                        (
                            item
                            for item in safe_resources
                            if item.relative_url == explicit_own_url
                        ),
                        None,
                    )
                    if own_resource is None:
                        own_resource = api_domain.Resource(
                            explicit_own_url,
                            "link",
                            facts.response_id,
                            facts.evidence_refs,
                            min(depth + 1, 8),
                        )
                        safe_resources.append(own_resource)
                    single_session_preference = own_resource.action_id
                surface = replace(
                    surface,
                    resources=tuple(safe_resources),
                )
                _persist(
                    records[facts.response_id][1],
                    "assessment_observations.json",
                    {
                        "source_sha256": digest(
                            snapshot.json(facts.request.child_run_id, "source.json")
                        ),
                        "entries": [asdict(entry) for entry, _ in observed_entries],
                    },
                )
            if (
                rediscovery_source_surface is not None
                and surface.relative_url == rediscovery_path
            ):
                if rediscovery_parented:
                    transition_surfaces = tuple(
                        item
                        for item in general_case.surfaces
                        if item.relative_url != rediscovery_path
                    )
                    transition_case = replace(
                        general_case, surfaces=transition_surfaces
                    )
                    general_case = api_domain.record_surface(transition_case, surface)
                elif not general_case.surfaces:
                    general_case = api_domain.record_surface(general_case, surface)
                else:
                    general_case = replace(
                        general_case,
                        surfaces=tuple(
                            surface if item.relative_url == rediscovery_path else item
                            for item in general_case.surfaces
                        ),
                    )
                if previous_case is not None:
                    valid_action_ids = {
                        item.action_id for item in general_case.resources
                    }
                    previous_case = {
                        **_replace_general_entry(previous_case, rediscovery_path),
                        "decisions": [
                            item
                            for item in previous_case.get("decisions", [])
                            if item.get("action_id") is None
                            or item.get("action_id") in valid_action_ids
                        ],
                    }
                refreshed_query_urls = {
                    urlsplit(item.relative_url).path
                    for item in surface.resources
                    if "?" in item.relative_url
                }
                if refreshed_query_urls:
                    skipped_resources[:] = [
                        item
                        for item in skipped_resources
                        if not (
                            item.get("reason") == "prior_query_source_expired"
                            and urlsplit(item.get("relative_url", "")).path
                            in refreshed_query_urls
                        )
                    ]
                rediscovery_source_surface = None
            else:
                general_case = api_domain.record_surface(general_case, surface)
            single_session_pair_ready = False
            if (
                multifamily
                and authenticated_session
                and web_invocation is not None
                and web_invocation.profile is not None
                and web_invocation.profile.get("kind") == "single_session"
            ):
                from beescan.capabilities.catalog import (
                    ACCESS_CONTROL_SINGLE_SESSION_GET,
                    EffortMode,
                )
                from beescan.domain.access_discovery import (
                    select_single_session_hypothesis,
                )

                hypothesis, _ = select_single_session_hypothesis(
                    tuple(single_session_objects),
                    case_id=general_case.case_id,
                    expectation="owned_private",
                    expectation_ref=web_invocation.profile["authorization_reference"],
                    effort_mode=EffortMode(web_invocation.mode),
                    available_profiles=(ACCESS_CONTROL_SINGLE_SESSION_GET,),
                )
                single_session_pair_ready = hypothesis is not None
            source = source_manifest[-1]
            general_entries.append(
                {
                    "surface": asdict(surface),
                    "segment_run_id": run_id,
                    "source": {
                        **source,
                        "source_sha256": digest(
                            snapshot.json(source["run_id"], "source.json")
                        ),
                        "marker_sha256": digest(
                            snapshot.json(source["run_id"], "capture_status.json")
                        ),
                    },
                }
            )
            if (
                rediscovery_source_surface is not None
                and surface.relative_url != rediscovery_path
            ):
                selected = intent.request("resource", rediscovery_path)
                depth = rediscovery_depth
                continue
            if single_session_pair_ready:
                general_checkpoint(pending=True)
                break
            if (
                status.get("protected_resource_selection")
                == "signed_source_unavailable"
            ):
                status.update(
                    status="PARTIAL",
                    complete=False,
                    reason="protected_resource_evidence_unavailable",
                )
                general_checkpoint(pending=False)
                break
            if answer is not None:
                sensitive = answer
            if integrated and not multifamily:
                from beescan.capabilities.catalog import (
                    TRAVERSAL_NONRECURSIVE,
                    TRAVERSAL_START_PREFIX,
                    EffortMode,
                )
                from beescan.domain.assessment_selection import decide_assessment

                from beeagent_module.integrations.beescan.dast import (
                    _current,
                    _plain,
                    _restore,
                    execute_dast_investigation,
                )
                from beeagent_module.integrations.beescan.discovery_dast import (
                    SelectedAssessment,
                )

                active_policy = _current(settings, web_invocation=web_invocation)
                active_policy.authorize(
                    web_invocation or local_operator, at=datetime.now(UTC)
                )
                profiles = active_policy.allowed_profiles or (active_policy.profile,)
                ordered_profiles = tuple(
                    p
                    for p in (
                        "traversal-start-prefix-v1",
                        "traversal-nonrecursive-v1",
                        "rule6-v1",
                    )
                    if p in profiles
                )
                selected_assessment = None
                for selected_profile in ordered_profiles:
                    selected_assessment = decide_assessment(
                        general_case,
                        tuple(entry for entry, _ in observed_entries),
                        TransientText(current_task["task"]),
                        catalog=ToolCatalog(
                            (Capability("web.dast", "Governed rule-6 assessment"),),
                            (ToolDefinition("zap", ("web.dast",), "2.17.0"),),
                            (TRAVERSAL_START_PREFIX, TRAVERSAL_NONRECURSIVE),
                        ),
                        available_capabilities=("web.dast",),
                        profile=selected_profile,
                        available_profiles=profiles,
                        mode=(
                            EffortMode(web_invocation.mode)
                            if web_invocation is not None
                            else EffortMode.STANDARD
                        ),
                        at=datetime.now(UTC),
                    )
                    if selected_assessment.action is not None:
                        break
                if selected_assessment is None:
                    raise PermissionError("web_dast_profile_unsupported")
                status["assessment_guidance"] = selected_assessment.guidance
                if selected_assessment.action is not None:
                    action = selected_assessment.action
                    entry = next(
                        value
                        for descriptor, value in observed_entries
                        if descriptor == action.entry
                    )
                    close_egress()
                    authorize()
                    remaining = (
                        config["adaptive"]["max_requests"] - status["request_count"]
                    )
                    seconds = math.floor(current_deadline - time.monotonic())
                    if remaining < 1 or seconds < 10:
                        status.update(reason="request_budget_exhausted", complete=False)
                        break
                    if action.profile in {
                        "traversal-nonrecursive-v1",
                        "traversal-start-prefix-v1",
                    }:
                        from beeagent_module.integrations.beescan.dast_budget import (
                            traversal_budget_plan,
                        )

                        plan = traversal_budget_plan(
                            entry.reveal_to_host(),
                            active_policy.request_budget,
                            remaining,
                            remaining,
                            profile=action.profile,
                        )
                        if not plan["sufficient"]:
                            status.update(
                                reason="request_budget_exhausted",
                                complete=False,
                                verification_budget_plan={
                                    **plan,
                                    "approval_budget": active_policy.request_budget,
                                    "remaining_budget": remaining,
                                },
                            )
                            break
                    assessment_state = {
                        "action": _plain(action),
                        "action_id": action.action_id,
                        "run_id": None,
                        "pending": True,
                        "status": "PARTIAL",
                        "request_count": 0,
                        "source_sha256": digest(
                            snapshot.json(action.entry.source_run_id, "source.json")
                        ),
                    }
                    status["request_count_exact"] = False
                    general_checkpoint(pending=True)
                    observations = snapshot.json(
                        action.entry.source_run_id, "assessment_observations.json"
                    )
                    if _plain(action.entry) not in observations["entries"]:
                        raise ValueError("assessment_source_changed")

                    def candidate_handoff(target):
                        nonlocal candidate_target

                        if type(target) is not str or candidate_target is not None:
                            raise ValueError("invalid_candidate_handoff")
                        candidate_target = target

                    execution_result = execute_dast_investigation(
                        task=current_task,
                        settings=settings,
                        reload_settings=reload_settings,
                        storage_dir=storage_dir,
                        logger=logger,
                        local_operator=local_operator,
                        web_invocation=web_invocation,
                        _assessment=SelectedAssessment(
                            general_case,
                            action,
                            entry,
                            remaining,
                            seconds,
                            authorize,
                        ),
                        _candidate_handoff=candidate_handoff,
                    )
                    child_id = execution_result["run_id"]
                    _, execution, _, report = _restore(snapshot, child_id)
                    assessment_state.update(
                        run_id=child_id,
                        pending=False,
                        status=execution_result["status"],
                        request_count=execution.request_count,
                    )
                    assessment_findings = report.data["findings"]
                    status.update(
                        status=execution_result["status"],
                        complete=execution_result["complete"],
                        reason=execution_result["reason"],
                        reproduction=execution_result.get(
                            "reproduction", "NOT_AVAILABLE"
                        ),
                        assessment=assessment_state,
                        disposition="CANDIDATE" if assessment_findings else None,
                        request_count=status["request_count"] + execution.request_count,
                        request_count_exact=True,
                        evidence_refs=sorted(
                            set(status["evidence_refs"])
                            | set(surface.evidence_refs)
                            | set(report.data["evidence_refs"])
                        ),
                    )
                    break
            if multifamily and single_session_profile is None:
                verification_entries.update(
                    {descriptor: value for descriptor, value in observed_entries}
                )
                if verification_entries and discovery_selected(settings):
                    from beescan.capabilities.catalog import (
                        TRAVERSAL_NONRECURSIVE,
                        TRAVERSAL_START_PREFIX,
                        EffortMode,
                    )
                    from beescan.domain.assessment_selection import decide_assessment

                    from beeagent_module.integrations.beescan.dast import _current
                    from beeagent_module.integrations.beescan.dast_budget import (
                        traversal_budget_plan,
                    )

                    active_policy = _current(settings, web_invocation=web_invocation)
                    preferred_entries = tuple(
                        entry
                        for entry in verification_entries
                        if entry.relation in {"image", "form"}
                    )
                    profiles = active_policy.allowed_profiles or (
                        active_policy.profile,
                    )
                    ordered_profiles = tuple(
                        p
                        for p in (
                            "traversal-start-prefix-v1",
                            "traversal-nonrecursive-v1",
                            "rule6-v1",
                        )
                        if p in profiles
                    )
                    preview = None
                    for selected_profile in ordered_profiles:
                        preview = decide_assessment(
                            general_case,
                            preferred_entries or tuple(verification_entries),
                            TransientText(current_task["task"]),
                            catalog=ToolCatalog(
                                (Capability("web.dast", "Governed rule-6 assessment"),),
                                (ToolDefinition("zap", ("web.dast",), "2.17.0"),),
                                (TRAVERSAL_START_PREFIX, TRAVERSAL_NONRECURSIVE),
                            ),
                            available_capabilities=("web.dast",),
                            profile=selected_profile,
                            available_profiles=profiles,
                            mode=EffortMode(web_invocation.mode)
                            if web_invocation
                            else EffortMode.STANDARD,
                            at=datetime.now(UTC),
                        )
                        if preview.action is not None:
                            break
                    if (
                        preview is not None
                        and preview.action is not None
                        and preview.action.entry.relation in {"image", "form"}
                        and preview.action.profile
                        in {
                            "traversal-nonrecursive-v1",
                            "traversal-start-prefix-v1",
                        }
                    ):
                        remaining = (
                            case_request_budget()
                            - prior_case_metrics.get("request_count", 0)
                            - status["request_count"]
                        )
                        plan = traversal_budget_plan(
                            verification_entries[preview.action.entry].reveal_to_host(),
                            active_policy.request_budget,
                            max(0, remaining),
                            max(0, remaining),
                            profile=preview.action.profile,
                        )
                        if remaining <= plan["required_requests"]:
                            break
            preference = None
            if single_session_preference is not None:
                preference = single_session_preference
            available_resources = [
                item
                for item in general_case.resources
                if item.relative_url
                not in {item.relative_url for item in general_case.surfaces}
                and item.depth <= general_case.max_depth
                and (
                    not (
                        login_navigation
                        or single_session_profile is not None
                        and authenticated_session
                    )
                    or account_resource_score(item) >= 0
                )
            ][:64]
            available = [item.action_id for item in available_resources]
            if multifamily:
                ranked_resources = sorted(
                    (
                        (account_resource_score(item), index, item)
                        for index, item in enumerate(available_resources)
                    ),
                    key=lambda entry: (-entry[0], entry[1]),
                )
                preferred_resource = next(
                    (item for score, _, item in ranked_resources if score > 0), None
                )
                if preferred_resource is not None:
                    preference = preferred_resource.action_id
                elif (
                    web_invocation is not None
                    and web_invocation.profile is not None
                    and web_invocation.profile.get("kind") == "single_session"
                    and single_session_identity
                    and not any(
                        type(item) is ForeignCandidate
                        for item in single_session_objects
                    )
                    and not available_resources
                ):
                    owned_object_observed = any(
                        type(item).__name__ == "DiscoveredObject"
                        for item in single_session_objects
                    )
                    accounting = budget_accounting()
                    budget_hit = (
                        accounting["available_requests"] == 0
                        or accounting["available_steps"] == 0
                    )
                    status.update(
                        status="PARTIAL",
                        complete=False,
                        reason=(
                            "budget_exhausted"
                            if budget_hit
                            else "insufficient_evidence"
                        ),
                        budget_accounting=accounting,
                        next_actions=[
                            (
                                "Continue the remaining authorized resource checks in a new Run with an approved Case budget."
                                if budget_hit
                                else (
                                    "An authenticated session and owned private object were observed, but no related-resource source or foreign private object was found. Provide an evidenced foreign identifier or make an authorized ownership/relationship source available; no identifiers were guessed."
                                    if owned_object_observed
                                    else "An authenticated session was confirmed, but no owned private object, related-resource source, or foreign private object was found. Provide an evidenced object or ownership/relationship source; no identifiers were guessed."
                                )
                            )
                        ],
                    )
                    general_checkpoint(pending=True)
                    break
            if (
                ai_calls == 0
                and preference is None
                and not login_navigation
                and not surface.source_disclosure
                and len(available_resources) > 1
                and len({item.relation for item in available_resources}) == 1
            ):
                assistance_deadline = _optional_assistance_deadline(current_deadline)

                def counted():
                    nonlocal ai_calls
                    ai_calls += 1

                if assistance_deadline is not None:
                    try:
                        assistance = _ai(
                            settings,
                            "general_assistance",
                            {
                                "resource_count": len(general_case.resources),
                                "response_count": len(general_case.surfaces),
                                "source_observed": surface.source_disclosure,
                                "eligible_action_ids": available,
                            },
                            {
                                "type": "object",
                                "additionalProperties": False,
                                "required": [
                                    "recommendation",
                                    "preferred_action_id",
                                ],
                                "properties": {
                                    "recommendation": {
                                        "type": "string",
                                        "enum": [
                                            "continue_bounded_discovery",
                                            "review_evidence",
                                        ],
                                    },
                                    "preferred_action_id": {
                                        "anyOf": [
                                            {"type": "null"},
                                            {
                                                "type": "string",
                                                "enum": available,
                                            },
                                        ]
                                    },
                                },
                            },
                            logger,
                            deadline=assistance_deadline,
                            on_call=counted,
                        )
                        preference = assistance.get("preferred_action_id")
                        status["ai_assistance"] = assistance.get("recommendation")
                    except TimeoutError:
                        status["ai_assistance"] = "deadline_limited"
                    except ValueError, RuntimeError:
                        status["ai_assistance"] = "unavailable"
                else:
                    status["ai_assistance"] = "skipped_deadline_reserve"
            try:
                decision = api_domain.decide_general(
                    general_case,
                    catalog=catalog,
                    available_capabilities=(api_domain.CAPABILITY,),
                    at=datetime.now(UTC),
                    preferred_action_id=preference,
                    continue_verification=multifamily,
                    prioritize_navigation=login_navigation,
                    excluded_relative_urls=excluded_resources(),
                )
            except ValueError:
                status["ai_assistance"] = "rejected"
                decision = api_domain.decide_general(
                    general_case,
                    catalog=catalog,
                    available_capabilities=(api_domain.CAPABILITY,),
                    at=datetime.now(UTC),
                    continue_verification=multifamily,
                    prioritize_navigation=login_navigation,
                    excluded_relative_urls=excluded_resources(),
                )
            decision_reason = (
                "budget_exhausted"
                if single_session_profile is not None
                and decision.reason == "step_budget_exhausted"
                else decision.reason
            )
            case_decisions.append(
                {
                    "reason": decision_reason,
                    "action_id": decision.resource.action_id
                    if decision.resource
                    else None,
                    "guidance": (
                        api_domain.GeneralDecision("budget_exhausted").guidance
                        if decision_reason == "budget_exhausted"
                        else decision.guidance
                    ),
                }
            )
            status.update(
                reason=decision_reason,
                next_actions=[
                    api_domain.GeneralDecision("budget_exhausted").guidance
                    if decision_reason == "budget_exhausted"
                    else next_action(decision)
                ],
                **(
                    {"budget_accounting": budget_accounting()}
                    if decision_reason == "budget_exhausted"
                    else {}
                ),
                evidence_refs=sorted(
                    {
                        ref
                        for item in general_case.surfaces
                        for ref in item.evidence_refs
                    }
                    | (set(status["evidence_refs"]) if multifamily else set())
                ),
            )
            general_checkpoint(pending=True)
            if decision.resource is None:
                if multifamily and pending_expired_query_source is not None:
                    rediscovery_path = pending_expired_query_source.relative_url
                    rediscovery_source_surface = pending_expired_query_source
                    rediscovery_depth = pending_expired_query_source.depth
                    rediscovery_parented = False
                    pending_expired_query_source = None
                    status["protected_resource_selection"] = (
                        "prior_query_source_expired"
                    )
                    selected = intent.request("resource", rediscovery_path)
                    depth = rediscovery_depth
                    continue
                if multifamily:
                    if (
                        web_invocation is not None
                        and web_invocation.profile is not None
                        and web_invocation.profile.get("kind") == "single_session"
                        and not any(
                            type(item) is ForeignCandidate
                            for item in single_session_objects
                        )
                    ):
                        owned_object_observed = any(
                            type(item) is DiscoveredObject
                            for item in single_session_objects
                        )
                        accounting = budget_accounting()
                        budget_hit = (
                            accounting["available_requests"] == 0
                            or accounting["available_steps"] == 0
                        )
                        status.update(
                            status="PARTIAL",
                            complete=False,
                            reason=(
                                "budget_exhausted"
                                if budget_hit
                                else "insufficient_evidence"
                            ),
                            budget_accounting=accounting,
                            next_actions=[
                                (
                                    "Continue the remaining authorized resource checks in a new Run with an approved Case budget."
                                    if budget_hit
                                    else (
                                        "An authenticated session and owned private object were observed, but no related-resource source or foreign private object was found. Provide an evidenced foreign identifier or make an authorized ownership/relationship source available; no identifiers were guessed."
                                        if owned_object_observed
                                        else "An authenticated session was confirmed, but no owned private object, related-resource source, or foreign private object was found. Provide an evidenced object or ownership/relationship source; no identifiers were guessed."
                                    )
                                )
                            ],
                        )
                        general_checkpoint(pending=True)
                    break
                if decision.reason in {
                    "answer_supported",
                    "source_disclosure_supported",
                }:
                    status.update(
                        status="MATCH",
                        complete=True,
                        reason="ok",
                        disposition="CANDIDATE",
                        answer=(
                            "Requested field established from authenticated source; value redacted."
                            if decision.reason == "answer_supported"
                            else "Authenticated source/configuration resource observed."
                        ),
                    )
                break
            selected = intent.request("resource", decision.resource.relative_url)
            depth = decision.resource.depth
        if (
            multifamily
            and status["status"] not in {"REFUSED", "ERROR", "TIMEOUT"}
            and status["reason"] != "login_form_observed"
        ):
            run_verifications(current_task, current_deadline)
        close_egress()
        if web_invocation is not None:
            web_invocation.observe_execution(
                run_id,
                "discovery",
                status["status"]
                if status["status"] in {"REFUSED", "ERROR", "TIMEOUT"}
                else "COMPLETED",
            )
        authorize()
        if multifamily:
            status["stop_reason"] = status["reason"]
            _persist(
                artifacts,
                "egress_lifecycle.json",
                {
                    **session.evidence,
                    "assessment_run_id": run_id,
                },
            )
            if status["status"] not in {"REFUSED", "ERROR", "TIMEOUT"}:
                no_match_complete = (
                    bool(verification_outcomes)
                    and all(item.status == "NO_MATCH" for item in verification_outcomes)
                    and target_identity_covered
                )
                status.update(
                    status=(
                        "CANDIDATE"
                        if assessment_findings
                        else "NO_MATCH"
                        if no_match_complete
                        else "PARTIAL"
                    ),
                    complete=(
                        (
                            bool(assessment_findings)
                            and status["stop_reason"] == "no_eligible_source"
                        )
                        or no_match_complete
                    )
                    and all(
                        outcome.status in {"CANDIDATE", "NO_MATCH"}
                        for outcome in verification_outcomes
                    ),
                    reason="ok" if assessment_findings else status["reason"],
                )
        elif integrated and assessment_state is None:
            status.update(status="PARTIAL", complete=False)
        update_general_summary()
        general_checkpoint(pending=False)

    def update_general_summary():
        if general_case is None:
            return
        if multifamily:
            from beescan.domain.assessment_selection import (
                coverage_summary,
                verification_coverage_data,
            )

            status["coverage_summary"] = coverage_summary(tuple(verification_outcomes))

            status["coverage"] = json.loads(
                json.dumps(verification_coverage_data(tuple(verification_outcomes)))
            )
            status["assessments"] = assessments
            status["access"] = access_children
        unresolved = next(
            (
                item
                for item in general_case.surfaces
                if item.source_disclosure
                and item.status_code == 200
                and not item.answer_supported
                and not item.ambiguous
            ),
            None,
        )
        source_analysis = None
        if (
            unresolved is not None
            and general_case.requested_field is not None
            and status["status"] in {"TIMEOUT", "INCONCLUSIVE"}
        ):
            source_analysis = {
                "relative_url": unresolved.relative_url,
                "status_code": unresolved.status_code,
                "source_disclosure": True,
                "answer_supported": False,
                "reason": "requested_field_not_established",
            }
            status["next_actions"] = [
                "Analyze authenticated source resource "
                + unresolved.relative_url
                + " for database connection credential syntax; the requested field was not established."
            ]
        status.update(
            inspected_resources=[
                {
                    "relative_url": item.relative_url,
                    "status_code": item.status_code,
                    "media_type": item.media_type,
                    "evidence_refs": list(item.evidence_refs),
                    "source_disclosure": item.source_disclosure,
                    "answer_supported": item.answer_supported,
                    "ambiguous": item.ambiguous,
                }
                for item in general_case.surfaces
            ],
            skipped_resources=list(skipped_resources),
            redirect_resources=list(redirect_resources),
            source_analysis=source_analysis,
            decisions=case_decisions,
            limitations=[
                "Only bounded same-origin resources were inspected; absence of disclosure does not establish target safety.",
                "Sensitive values are transient; candidates require independent human verification.",
            ],
        )

    def run_adaptive():
        nonlocal intent, case, case_domain, debug_domain, analysis, sensitive
        nonlocal session, action_start, case_history, ai_calls, ai_profile
        current_task = task
        current_policy = policy
        if current_task is None or current_policy is None:
            raise PermissionError("investigation_not_approved")
        import importlib

        from beescan.capabilities.catalog import Capability, ToolCatalog, ToolDefinition

        from beeagent_module.integrations.beescan.case_state import (
            action_record,
            restored_outcomes,
        )

        case_domain = importlib.import_module("beescan.domain.investigation_case")
        module_file = getattr(case_domain, "__file__", None)
        domain_file = getattr(domain, "__file__", None)

        if (
            not isinstance(module_file, str)
            or not isinstance(domain_file, str)
            or Path(module_file).resolve()
            != Path(domain_file).resolve().with_name("investigation_case.py")
        ):
            raise ImportError("reviewed_it12_revision_unavailable")
        debug_api = _load_debug_domain(domain)
        field = None
        try:
            field = requested_debug_field(current_task["task"])
        except ValueError:
            if "field=" in current_task["task"]:
                raise
        if previous_case and (
            previous_case["requested_field"] != field
            or previous_case["dependency_revision"] != revision
            or previous_case["origin"] != current_policy.transport.origin
            or previous_case["connected_ip"] != current_policy.transport.connected_ip
            or previous_case["pending"]
            or previous_case["terminal"]
            or not previous_case["metrics"]["request_count_exact"]
        ):
            raise PermissionError("case_resume_refused")
        ai_profile = named_ai_profile(settings)

        def ai_attempt():
            nonlocal ai_calls
            ai_calls += 1

        objective = adaptive_objective(
            settings,
            current_task["task"],
            logger,
            deadline=deadline,
            on_call=ai_attempt,
        )
        prior = restored_outcomes(previous_case) if previous_case else ()
        intent = _prepare_intent(domain, current_policy, run_id)
        intent = replace(
            intent,
            mission=replace(
                intent.mission,
                capability_ids=tuple(cap for _, cap in case_domain.FAMILIES),
            ),
        )
        expected_identity = case_domain.investigation_case_identity(
            resume_case_id or run_id, intent, objective, field
        )
        if previous_case and previous_case["identity"] != expected_identity:
            raise PermissionError("case_identity_changed")
        current_policy = authorize(resolve=True)
        session = ManagedEgress(
            current_policy.transport,
            artifacts=artifacts,
            assessment_run_id=run_id,
            seconds=max(
                1,
                math.ceil(
                    started
                    + current_policy.transport.time_budget_seconds
                    - time.monotonic()
                ),
            ),
        )
        session.start()
        facts, _ = capture(intent.discovery, reauthorize=authorize)
        if facts is None:
            raise ValueError("invalid_investigation_capture")

        persist_source(facts)
        if verify_source(facts) is not True:
            raise ValueError("unauthenticated_investigation_source")
        signals = case_domain.discovery_signals(
            intent,
            facts,
            transient_content.pop(facts.response_id),
            at=datetime.now(UTC),
        )
        case = case_domain.InvestigationCase(
            resume_case_id or run_id,
            intent,
            objective,
            field,
            signals,
            outcomes=prior,
            max_steps=min(2, len(prior) + config["adaptive"]["max_steps"]),
        )
        catalog = ToolCatalog(
            tuple(
                Capability(cap, "Governed existing investigation")
                for _, cap in case_domain.FAMILIES
            ),
            (
                ToolDefinition(
                    "host-web-capture",
                    tuple(cap for _, cap in case_domain.FAMILIES),
                    "1",
                ),
            ),
        )
        available = tuple(cap for _, cap in case_domain.FAMILIES)
        while True:
            authorize()
            remaining = (
                config["adaptive"]["max_requests"] - status["capture_launch_count"]
            )
            available = tuple(
                capability
                for family, capability in case_domain.FAMILIES
                if remaining >= (3 if family == domain.TASK else 2)
            )
            decision = case_domain.decide_case(
                case,
                catalog=catalog,
                available_capabilities=available,
                at=datetime.now(UTC),
            )
            case_decisions.append(
                {
                    **asdict(decision),
                    "run_id": run_id,
                    "explanation": decision.explanation,
                }
            )
            status.update(reason=decision.reason, next_actions=[decision.explanation])
            case_checkpoint(pending=True)
            if decision.kind is case_domain.DecisionKind.STOP:
                if decision.reason == "match":
                    status.update(status="MATCH", complete=True)
                elif decision.reason == "evidence_not_equivalent":
                    status.update(status="INCONCLUSIVE", complete=False)
                elif case.outcomes:
                    status.update(
                        status=case.outcomes[-1].status.value.upper(), complete=False
                    )
                else:
                    status.update(status="INCONCLUSIVE", complete=False)
                break
            if (
                decision.task_family,
                decision.capability_id,
            ) not in case_domain.FAMILIES:
                raise PermissionError("unsupported_case_action")
            required_requests = 3 if decision.task_family == domain.TASK else 2
            if (
                status["capture_launch_count"] + required_requests
                > config["adaptive"]["max_requests"]
            ):
                status.update(
                    status="INCONCLUSIVE",
                    reason="request_budget_exhausted",
                    complete=False,
                )
                break
            debug_domain = (
                debug_api if decision.task_family == domain.DEBUG_TASK else None
            )
            intent = _prepare_intent(
                domain,
                policy,
                generate_run_id("case-action"),
                **(
                    {"debug_domain": debug_domain, "requested_field": field}
                    if debug_domain
                    else {}
                ),
            )
            action_start = status["capture_launch_count"]
            source_start = len(source_manifest)
            analysis, _sources, count = collect_investigation(
                intent,
                policy=policy,
                domain=domain,
                capture=capture,
                reload_policy=authorize,
                persist_source=persist_source,
                verify_source=verify_source,
                **(
                    {
                        "debug_domain": debug_domain,
                        "transient_content": transient_content,
                    }
                    if debug_domain
                    else {}
                ),
            )
            if debug_domain:
                analysis, sensitive = analysis
            if count != status["request_count"] - action_start:
                raise ValueError("request_count_unverified")
            updated = case_domain.record_outcome(case, analysis)
            payload, entry = action_record(
                updated.outcomes[-1], source_manifest[source_start:], run_id
            )
            from beeagent_module.integrations.beescan.case_state import digest

            for source in payload["sources"]:
                source["source_sha256"] = digest(
                    snapshot.json(source["run_id"], "source.json")
                )
                source["marker_sha256"] = digest(
                    snapshot.json(source["run_id"], "capture_status.json")
                )
            entry = {**payload, "sha256": digest(payload)}
            _persist(
                artifacts, "case_action_" + decision.task_family + ".json", payload
            )
            case_history.append(entry)
            case = updated
            status.update(
                status=analysis.status.value.upper(),
                complete=False,
                evidence_refs=list(analysis.evidence_refs),
            )
            transient_content.clear()
            case_checkpoint(pending=True)
        close_egress()
        authorize()
        if analysis is not None:
            status["reason"] = (
                "ok" if analysis.status.value == "match" else status["reason"]
            )

    local_selected = task is not None

    def execute_approved_workflow():
        nonlocal ai_profile, analysis, case_artifacts, case_history, case_lock
        nonlocal deadline, debug_domain, domain, explanation, intent, local_context
        nonlocal \
            assessments, \
            access_children, \
            verification_outcomes, \
            assessment_findings
        nonlocal discovery_egress_runs, prior_case_metrics, prior_active_count
        nonlocal \
            policy, \
            previous_case, \
            redirect_evidence_authority, \
            resume_snapshot, \
            revision, \
            sensitive, \
            session, \
            task
        if local_selected or config.get("enabled") is True:
            if resume_case_id is not None and not adaptive:
                raise PermissionError("adaptive_required")
            validate_investigation_settings(settings, require_ai_key=not general)
            if adaptive:
                import fcntl

                from beescan.domain.models import validate_identifier

                from beeagent_module.integrations.beescan.case_state import (
                    load_case,
                )

                if (
                    not local_selected
                    or not general
                    and config.get("adaptive", {}).get("enabled") is not True
                ):
                    raise PermissionError("adaptive_not_approved")
                validate_identifier(resume_case_id or run_id)
                case_artifacts = api(resume_case_id or run_id)
                case_lock = os.open(
                    case_artifacts.artifact_dir(),
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                )
                fcntl.flock(case_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if resume_case_id:
                    previous_case, resume_snapshot = load_case(
                        storage_dir, resume_case_id
                    )
                    if len(previous_case.get("segments", [])) >= 8:
                        raise PermissionError("case_segment_budget_exhausted")
                    resume_snapshot.verify()
                    resume_snapshot.files.pop((resume_case_id, "case.json"))
                    if previous_case["schema_version"] in {4, 7}:
                        from beescan.domain.web_investigation import _identity

                        from beeagent_module.integrations.beescan.dast import (
                            _current,
                            approval_identity,
                        )

                        if previous_case["schema_version"] == 7:
                            from beeagent_module.integrations.beescan.local_cli import (
                                bind_local_run,
                            )

                            if (
                                type(task) is not InvestigationTask
                                or not multifamily
                                or (
                                    previous_case["authority_sha256"]
                                    != _authority_digest(settings)
                                    and not (
                                        web_invocation is not None
                                        and web_invocation.case_id == resume_case_id
                                    )
                                )
                                or task.target.rstrip("/") != previous_case["origin"]
                                or _identity("objective-", task.task)
                                != previous_case["discovery"]["objective_id"]
                            ):
                                raise PermissionError("multifamily_resume_identity")
                            restored_context = web_invocation or bind_local_run(
                                task, local_operator, settings, run_id=resume_case_id
                            )
                            restored_context.verify(restored_context.policy)
                            if (
                                previous_case["metrics"]["request_count_exact"]
                                is not True
                            ):
                                raise PermissionError(
                                    "multifamily_accounting_unverified"
                                )
                            prior_case_metrics = dict(previous_case["metrics"])
                            if previous_case["discovery"]["terminal"]:
                                os.close(case_lock)
                                case_lock = None
                                return {
                                    "case_id": resume_case_id,
                                    "status": previous_case["status"],
                                    "complete": bool(previous_case["findings"]),
                                    "reason": "authenticated_case_reused",
                                    "request_count": 0,
                                    "metrics": previous_case["metrics"],
                                }
                            from beescan.domain.assessment_selection import (
                                VerificationOutcome,
                            )

                            assessments = list(previous_case["assessments"])
                            access_children = list(previous_case["access"])
                            verification_outcomes = [
                                VerificationOutcome(
                                    **{
                                        **item,
                                        "evidence_refs": tuple(item["evidence_refs"]),
                                        "finding_ids": tuple(item["finding_ids"]),
                                    }
                                )
                                for item in previous_case["outcomes"]
                            ]
                            if (
                                web_invocation is not None
                                and web_invocation.profile
                                and web_invocation.profile.get("kind")
                                == "single_session"
                            ):
                                from beescan.domain.access_discovery import (
                                    DiscoveredObject,
                                    ForeignCandidate,
                                )

                                for record in access_children:
                                    if record.get("kind") != "single_session":
                                        continue
                                    source = record.get("source")
                                    if type(source) is not dict:
                                        continue
                                    own = source.get("own")
                                    foreign = source.get("foreign")
                                    if type(own) is dict:
                                        own = dict(own)
                                        own["parameter_names"] = tuple(
                                            own.get("parameter_names", ())
                                        )
                                        restored_own = DiscoveredObject(**own)
                                        if restored_own not in single_session_objects:
                                            single_session_objects.append(restored_own)
                                    if type(foreign) is dict:
                                        restored_foreign = ForeignCandidate(**foreign)
                                        if (
                                            restored_foreign
                                            not in single_session_objects
                                        ):
                                            single_session_objects.append(
                                                restored_foreign
                                            )
                            assessment_findings = list(previous_case["findings"])
                            discovery_egress_runs = list(previous_case["egress_runs"])
                            redirect_evidence_authority = previous_case.get(
                                "authority_sha256"
                            )
                            prior_active_count = sum(
                                item["request_count"]
                                for item in (*assessments, *access_children)
                            )
                            previous_case = previous_case["discovery"]
                        else:
                            active = _current(settings, web_invocation=web_invocation)
                            active.authorize(
                                web_invocation or local_operator, at=datetime.now(UTC)
                            )
                            current_task = task
                            if not isinstance(current_task, InvestigationTask):
                                raise PermissionError("integrated_resume_identity")
                            if (
                                not integrated
                                or previous_case["approval_identity"]
                                != approval_identity(active)
                                or current_task.target.rstrip("/")
                                != previous_case["origin"]
                                or _identity("objective-", current_task.task)
                                != previous_case["discovery"]["objective_id"]
                            ):
                                raise PermissionError("integrated_resume_identity")
                            resume_snapshot.verify()
                            os.close(case_lock)
                            case_lock = None
                            return {
                                "case_id": resume_case_id,
                                "status": previous_case["status"],
                                "complete": previous_case["status"]
                                in {"CANDIDATE", "NO_MATCH"},
                                "reason": "authenticated_case_reused",
                                "request_count": 0,
                                "metrics": previous_case["metrics"],
                            }
                    case_history = list(previous_case["outcomes"])
            if local_selected:
                from beeagent_module.integrations.beescan.local_cli import (
                    bind_local_run,
                )

                if task_path is not None or type(task) is not InvestigationTask:
                    raise PermissionError("local_invocation_refused")
                task = validate_task(asdict(task), config)
                if web_invocation is not None:
                    if not general or task != web_invocation.task:
                        raise PermissionError("web_invocation_refused")
                    local_context = web_invocation
                else:
                    local_context = bind_local_run(
                        task, local_operator, settings, run_id=resume_case_id or run_id
                    )
                policy = local_context.policy
                status["execution_context"] = local_context.provenance()
                if adaptive:
                    status["execution_context"].update(
                        mode="adaptive",
                        effective_request_budget=config["adaptive"]["max_requests"],
                        step_budget=config["adaptive"]["max_steps"],
                    )
                _persist(artifacts, "investigation_status.json", status)
            else:
                if config["approval"] is None:
                    raise PermissionError("investigation_not_approved")
                task = read_task(task_path, config)
                policy = InvestigationPolicy.from_config(config["approval"])
                if (
                    local_operator is not None
                    and config.get("trusted_local_enabled") is True
                ):
                    from beeagent_module.integrations.beescan.local_cli import (
                        _LocalOperator,
                        _LocalRun,
                    )

                    if type(local_operator) is not _LocalOperator:
                        raise PermissionError("local_invocation_refused")
                    local_operator.verify()
                    local_context = _LocalRun(local_operator, policy)
            if not local_selected and task["target"] != policy.transport.origin:
                raise PermissionError("target_not_approved")
            from beescan.domain.models import MAX_SECONDS

            deadline = started + min(
                policy.transport.time_budget_seconds,
                max(
                    0,
                    MAX_SECONDS - prior_case_metrics.get("elapsed_seconds", 0),
                ),
            )
            authorize()
            try:
                domain, revision = _load_domain(
                    local_lab=config.get("local_lab_enabled", False),
                    policy=policy,
                    **({"local_context": local_context} if local_context else {}),
                )
            except ImportError:
                status.update(
                    status="ERROR",
                    reason=(
                        "local_editable_dependency_unavailable"
                        if config.get("local_lab_enabled", False)
                        else "reviewed_it10_revision_unavailable"
                    ),
                    complete=False,
                )
            else:
                dependency_status = (
                    "COMPLETE"
                    if re.fullmatch(r"[0-9a-f]{40}", revision)
                    else "LOCAL_EDITABLE"
                    if revision == "editable:/home/bee/Pro/beescan"
                    and local_context is not None
                    and ip_address(policy.transport.connected_ip).is_global
                    else "LABORATORY_ONLY"
                )
                status.update(
                    integration_status=dependency_status,
                    dependency_revision=revision,
                    reason="execution_incomplete",
                    status="ERROR",
                )
                authorize()
                if general:
                    run_general()
                elif adaptive:
                    run_adaptive()
                else:
                    ai_profile = named_ai_profile(settings)
                    if progress is not None:
                        progress("classification")
                    family = classify_task(
                        settings, task["task"], logger, deadline=deadline
                    )
                    field = None
                    if family == "debug_page_secret_disclosure":
                        status.update(task_family=family, integration_status="PENDING")
                        field = requested_debug_field(task["task"])
                        try:
                            debug_domain = _load_debug_domain(domain)
                        except ImportError:
                            raise ValueError(
                                "reviewed_it11_revision_unavailable"
                            ) from None
                        if "execution_context" in status:
                            status["execution_context"].update(
                                task_family=family, effective_request_budget=2
                            )
                        if dependency_status == "LOCAL_EDITABLE":
                            status["integration_status"] = "LOCAL_EDITABLE"
                        elif config.get("local_lab_enabled", False):
                            status["integration_status"] = "LABORATORY_ONLY"
                        elif re.fullmatch(r"[0-9a-f]{40}", revision):
                            status["integration_status"] = "COMPLETE"
                        else:
                            raise ValueError("reviewed_it11_revision_unavailable")
                    authorize()
                    intent = _prepare_intent(
                        domain,
                        policy,
                        run_id,
                        **(
                            {"debug_domain": debug_domain, "requested_field": field}
                            if debug_domain
                            else {}
                        ),
                    )
                    authorize(resolve=True)
                    session = ManagedEgress(
                        policy.transport,
                        artifacts=artifacts,
                        assessment_run_id=run_id,
                        seconds=max(1, math.ceil(deadline - time.monotonic())),
                    )
                    session.start()
                    authorize(resolve=True)
                    analysis, _sources, count = collect_investigation(
                        intent,
                        policy=policy,
                        domain=domain,
                        capture=capture,
                        reload_policy=authorize,
                        persist_source=persist_source,
                        verify_source=verify_source,
                        **(
                            {
                                "debug_domain": debug_domain,
                                "transient_content": transient_content,
                            }
                            if debug_domain
                            else {}
                        ),
                    )
                    if debug_domain is not None:
                        analysis, sensitive = analysis
                    if analysis is None:
                        raise ValueError("investigation_analysis_unavailable")
                    if (
                        count != status["request_count"]
                        or not status["request_count_exact"]
                    ):
                        raise ValueError("request_count_unverified")
                    close_egress()
                    authorize()
                    normalized = {
                        "status": analysis.status.value,
                        "framework": analysis.framework,
                        "version": analysis.version,
                        "evidence_refs": list(analysis.evidence_refs),
                        "disposition": "candidate"
                        if analysis.candidate is not None
                        else None,
                    }
                    if debug_domain is None:
                        explanation = explain_result(
                            settings, normalized, logger, deadline=deadline
                        )
                    authorize()
                    status.update(
                        status=analysis.status.value.upper(),
                        reason="ok",
                        complete=analysis.status.value in {"match", "no_match"},
                        evidence_refs=list(analysis.evidence_refs),
                    )

    try:
        reused_case = execute_approved_workflow()
        if reused_case is not None:
            return reused_case
    except KeyboardInterrupt:
        status.update(status="INCONCLUSIVE", reason="cancelled", complete=False)
    except TimeoutError as error:
        if web_invocation is not None:
            from beeagent_module.integrations.beescan.web import record_failure

            record_failure(storage_dir, logger, run_id, error, "investigation")
        failure_reason = str(error)
        reason = (
            failure_reason
            if failure_reason
            in {
                "dns_resolution_timeout",
                "assessment_timeout",
                "dast_deadline",
                "discovery_deadline",
                "investigation_deadline",
            }
            else "investigation_deadline"
        )
        status.update(
            status="TIMEOUT",
            reason=reason,
            stop_reason=reason,
            complete=False,
        )
    except PermissionError as error:
        if web_invocation is not None:
            from beeagent_module.integrations.beescan.web import record_failure

            record_failure(storage_dir, logger, run_id, error, "investigation")
        reason = str(error)
        status.update(
            status="REFUSED",
            reason=reason
            if reason
            in {
                "target_excluded",
                "internal_destination_denied",
                "dns_changed",
                "dns_unverified",
            }
            else "authorization_refused",
            complete=False,
        )
    except (OSError, ValueError, RuntimeError, ImportError) as error:
        reason = str(error)
        partial_redirect = general and reason == "redirect_refused" and source_manifest
        if web_invocation is not None and not partial_redirect:
            from beeagent_module.integrations.beescan.web import record_failure

            record_failure(storage_dir, logger, run_id, error, "investigation")
        if partial_redirect:
            status.update(
                status="PARTIAL",
                reason=reason,
                complete=False,
                next_actions=[
                    "A redirect was not followed; inspect authenticated evidence and continue only with an approved exact-origin resource."
                ],
            )
        else:
            safe_reason = (
                reason
                if reason
                in {
                    "unsupported_investigation_task",
                    "invalid_requested_field",
                    "reviewed_it11_revision_unavailable",
                    *RESPONSE_FAILURES,
                }
                else "execution_incomplete"
            )
            status.update(status="ERROR", reason=safe_reason, complete=False)
        if isinstance(error, ResponseLengthExceeded):
            status["response_content_length"] = error.content_length
    finally:
        transient_content.clear()
        if session is not None:
            try:
                close_egress()
            except OSError, ValueError, RuntimeError:
                status.update(
                    status="ERROR", reason="cleanup_unverified", complete=False
                )

    if general_case is not None:
        if multifamily and status["status"] == "INCONCLUSIVE":
            status["status"] = "PARTIAL"
        if multifamily:
            from beescan.domain.assessment_selection import VerificationOutcome

            for family, child_records in (
                ("path_traversal", assessments),
                ("access_control", access_children),
            ):
                for record in child_records:
                    if record["pending"] is True:
                        source = (
                            record["action"]["entry"]
                            if family == "path_traversal"
                            else record["source"]
                        )
                        verification_outcomes.append(
                            VerificationOutcome(
                                family,
                                record["action_id"],
                                status["status"],
                                tuple(source["evidence_refs"]),
                            )
                        )
        if multifamily and session is not None and session.closed:
            _persist(
                artifacts,
                "egress_lifecycle.json",
                {**session.evidence, "assessment_run_id": run_id},
            )
        update_general_summary()
        try:
            general_checkpoint(pending=status["reason"] == "cleanup_unverified")
        except OSError, ValueError, RuntimeError:
            status.update(
                status="ERROR", reason="case_checkpoint_unverified", complete=False
            )

    if adaptive and case is None and general_case is None:
        status.update(
            metrics={
                "request_count": status["request_count"],
                "request_count_exact": status["request_count_exact"],
                "capture_launch_count": status["capture_launch_count"],
                "elapsed_seconds": time.monotonic() - started,
                "ai_calls": ai_calls,
                "tokens": None,
                "cost": None,
                "usage_status": "unavailable",
            },
            next_actions=[
                "Inspect current authority, dependency and evidence before retrying the bounded investigation."
            ],
        )

    def publish():
        nonlocal publication_snapshot
        publication_snapshot = _publish_investigation_result(
            status=status,
            analysis=analysis,
            explanation=explanation,
            ai_profile=ai_profile,
            assessment_findings=assessment_findings,
            local_selected=local_selected,
            artifacts=artifacts,
            general=general,
            policy=policy,
            general_case=general_case,
            integrated=integrated,
            steps=steps,
            storage_dir=storage_dir,
            run_id=run_id,
            source_manifest=source_manifest,
            authorize=authorize,
        )

    try:
        publish()
    except OSError, ValueError, RuntimeError, KeyboardInterrupt:
        status.update(
            status="ERROR",
            reason="artifact_incomplete",
            complete=False,
            evidence_refs=[],
        )
        _persist(artifacts, "investigation_status.json", status)
        publish()
    try:
        if adaptive and case is not None:
            pending = status["reason"] in {"cleanup_unverified", "artifact_incomplete"}
            case_checkpoint(pending=pending)
            if not pending:
                from beeagent_module.integrations.beescan.case_state import load_case

                _, case_snapshot = load_case(storage_dir, case.case_id)
                case_snapshot.verify()
            publish()
            if case_snapshot is not None:
                case_snapshot.verify()
    except OSError, ValueError, RuntimeError, KeyboardInterrupt:
        status.update(
            status="ERROR",
            reason="case_checkpoint_unverified",
            complete=False,
            evidence_refs=[],
        )
        publish()
    finally:
        if case_lock is not None:
            os.close(case_lock)
            case_lock = None
    if (
        general
        and candidate_target is not None
        and status["status"] == "CANDIDATE"
        and status["complete"]
        and status["reason"] == "ok"
    ):
        try:
            from beeagent_module.integrations.beescan.case_state import (
                digest,
                load_case,
            )

            authorize()
            if publication_snapshot is None or general_case is None:
                raise OSError("publication_unverified")
            published = AssessmentSnapshot(storage_dir)
            published.verify()
            receipt = published.json(run_id, "unified_report_receipt.json")
            if receipt != {
                "report_sha256": digest(published.json(run_id, "report.json")),
                "markdown_sha256": hashlib.sha256(
                    published.read(run_id, "report.md")
                ).hexdigest(),
                "status_sha256": digest(
                    published.json(run_id, "investigation_status.json")
                ),
            }:
                raise OSError("receipt_unverified")
            _, verified_case = load_case(storage_dir, general_case.case_id)
            verified_case.verify()
            authorize()
        except OSError, ValueError, RuntimeError, KeyboardInterrupt:
            status.update(
                status="ERROR",
                reason="artifact_incomplete",
                complete=False,
                evidence_refs=[],
            )
            candidate_target = None
            publish()
        else:
            from beescan.domain.debug_disclosure import SensitiveValue

            try:
                current_policy = policy
                if current_policy is None:
                    raise PermissionError("investigation_not_approved")

                presented = sensitive_presenter(
                    SensitiveValue(
                        "GET "
                        + candidate_target
                        + " HTTP/1.1\\r\\nHost: "
                        + urlsplit(current_policy.transport.origin).netloc
                    ),
                    local_context,
                    current_policy,
                )
            except OSError, ValueError, PermissionError, KeyboardInterrupt:
                presented = False
            status["reproduction"] = "TTY_PRESENTED" if presented else "TTY_REQUIRED"
            candidate_target = None
            publish()
    if (
        (debug_domain is not None or general)
        and sensitive is not None
        and status["status"] == "MATCH"
        and status["complete"]
        and status["reason"] == "ok"
        and local_context is not None
    ):
        try:
            authorize()
            if publication_snapshot is None:
                raise OSError("publication_unverified")
            publication_snapshot.verify()
            if adaptive and not general:
                if case_snapshot is None:
                    raise OSError("case_unverified")
                case_snapshot.verify()
            if general:
                if general_case is None:
                    raise OSError("case_unverified")

                from beeagent_module.integrations.beescan.case_state import load_case

                _, verified_case = load_case(storage_dir, general_case.case_id)
                verified_case.verify()
            authorize()
        except OSError, ValueError, RuntimeError, KeyboardInterrupt:
            status.update(
                status="ERROR",
                reason="artifact_incomplete",
                complete=False,
                evidence_refs=[],
            )
            publish()
        else:
            try:
                sensitive_presenter(sensitive, local_context, policy)
            except OSError, ValueError, PermissionError, KeyboardInterrupt:
                pass
    sensitive = None
    logger.info(
        "BeeScan investigation: run_id=%s status=%s reason=%s requests=%s",
        run_id,
        status["status"],
        status["reason"],
        status["request_count"],
    )
    return status
