import fcntl
import hmac
import inspect
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from urllib.parse import urljoin, urlsplit

from beeagent_module.integrations.beescan.case_state import digest
from beeagent_module.integrations.beescan.detection import _persist
from beeagent_module.integrations.beescan.policy import (
    ProbePolicy,
    check_target_exclusions,
)
from beeagent_module.integrations.beescan.review_source import (
    AssessmentSnapshot,
    open_child,
    open_directory,
)
from beeagent_module.integrations.beescan.web import (
    PROFILES,
    _read_owned,
    _sign,
    principal,
    require_web_execution_authority,
)

active_session: ContextVar[Callable[[ProbePolicy], tuple[str, str] | None] | None] = (
    ContextVar("beescan_conversation_session", default=None)
)

_CONTEXT = {
    "target",
    "scope",
    "authority",
    "profile",
    "principal",
    "observation",
    "mode",
}
_VERIFICATION_PROFILE_MESSAGES = {
    "no_approved_verification_profile": (
        "IDOR-проверка не запущена: нет действующего single-session профиля для этого Target, оператора и principal. Добавьте утверждённый read-only профиль с отдельной verification authority и бюджетом ровно в 3 GET в конфигурацию BeeScan для разрешённой области.",
        "IDOR verification was not started: no active single-session profile matches this Target, operator, and principal. Add an approved read-only profile with separate verification authority and a 3-GET budget to BeeScan configuration for the authorized scope.",
    ),
    "ambiguous_verification_profile": (
        "IDOR-проверка не запущена: подходят несколько single-session профилей. Оставьте один подходящий профиль или явно выберите профиль в этом Case.",
        "IDOR verification was not started: multiple single-session profiles match. Leave one matching profile or select a profile explicitly in this Case.",
    ),
}
_INLINE_CREDENTIAL = re.compile(
    r"(?i)\b(?:credentials?|login)[ \t]*[:=][ \t]*"
    r"[A-Za-z0-9._-]{1,128}:[^\s]{1,256}"
)
_INLINE_PAIR = re.compile(
    r"(?<![\w:/.-])(?!(?i:username|user[ _-]?name|principal|account(?:[ _-]?id)?|user(?:[ _-]?id)?)[ \t]*:)"
    r"(?=[A-Za-z0-9._-]*[A-Za-z])[A-Za-z0-9._-]{2,128}:"
    r"(?=[^\s:/@]*[A-Za-z])[^\s:/@]{2,256}(?![\w:/.-])"
)
_INLINE_SECRET = re.compile(
    r"(?i)\b(?:(?:password|passwd|пароль)[ \t]+is[ \t]+"
    r"(?!required\b|needed\b|available\b|provided\b|secure\b|form\b)[^\s]{1,4096}|"
    r"(?:password|passwd|пароль|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|"
    r"client[_ -]?secret|authorization|secret|token|cookie|"
    r"session(?:[ _-]?(?:id|token|value))?)[ \t]*[:=][ \t]*"
    r"(?!required\b|needed\b|available\b|provided\b|secure\b|form\b|"
    r"obtained\b|received\b|retrieved\b|unavailable\b|"
    r"not[ \t]+(?:obtained|received|retrieved|available)\b|"
    r"получен\w*\b|доступен\w*\b|извлеч[её]н\w*\b|"
    r"не[ \t]+(?:получен\w*|извлеч[её]н\w*|доступен\w*)\b)[^\s]{1,4096})"
)
_INLINE_BEARER = re.compile(r"(?i)\bbearer[ \t]+[A-Za-z0-9._~+/=-]{8,4096}")
_URL_USERINFO = re.compile(r"(?i)\b(https?://)[^/\s@]+@")
_EVIDENCE_REVIEW = re.compile(
    r"\bcheck(?:\s+the)?\s+finding(?:s)?\b"
    r"|сверь\w*.{0,80}находк\w*.{0,120}доказательств\w*"
    r"|(?:проверь\w*|покаж\w*|просмотр\w*|review|show|check|inspect)"
    r".{0,80}(?:последн\w*|существующ\w*|latest|existing|current)"
    r".{0,80}(?:доказательств\w*|evidence|наблюден\w*|observations)"
    r"|(?:последн\w*|существующ\w*|latest|existing|current)"
    r".{0,80}(?:доказательств\w*|evidence|наблюден\w*|observations)"
    r".{0,80}(?:проверь\w*|покаж\w*|просмотр\w*|review|show|check|inspect)",
    re.IGNORECASE,
)
_SAVED_RESULTS_QUESTION = re.compile(
    r"\b(?:what|which|how|why)\b.{0,120}"
    r"\b(?:results?|findings?|evidence|observations?)\b"
    r"|\b(?:что|какие|какой|как|почему)\b.{0,120}"
    r"(?:результат\w*|находк\w*|доказательств\w*|наблюден\w*)",
    re.IGNORECASE | re.DOTALL,
)


def _case_title(message, locale, target=None):
    words = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", message.casefold())
    if len(words) < 2:
        return None
    text_value = " ".join(words)
    ru = locale == "ru" or (
        locale not in {"en", "ru"} and bool(re.search(r"[а-яё]", text_value))
    )
    categories = (
        (
            (
                "idor",
                "bola",
                "access control",
                "доступ",
                "привилег",
                "privilege escalation",
                "horizontal",
                "горизонт",
            ),
            "Проверка IDOR",
            "IDOR Review",
        ),
        (
            ("auth", "login", "session", "авторизац", "аутентификац", "вход"),
            "Аудит авторизации",
            "Authorization Review",
        ),
        (("api", "endpoint"), "Анализ API", "API Review"),
        (("http", "network", "сеть", "запрос"), "Анализ HTTP", "HTTP Review"),
    )
    for terms, russian, english in categories:
        if any(term in text_value for term in terms):
            return russian if ru else english
    candidate = target
    if type(candidate) is not str:
        match = re.search(r"https?://[^\s<>\"']+", message, re.IGNORECASE)
        candidate = match.group(0).rstrip(".,;)") if match else None
    hostname = None
    if candidate:
        try:
            parsed = urlsplit(candidate)
            if parsed.scheme.lower() in {"http", "https"} and parsed.hostname:
                hostname = parsed.hostname.encode("idna").decode("ascii").lower()
                if ":" in hostname:
                    hostname = f"[{hostname}]"
        except UnicodeError, ValueError:
            hostname = None
    if ru:
        return (
            f"Исследование веб-приложения · {hostname}"
            if hostname
            else "Исследование веб-приложения"
        )
    return f"Web Research · {hostname}" if hostname else "Web Research"


def investigation_guidance(reason, ru):
    messages = {
        "invalid_task_schema": (
            "Формат задачи не поддерживается. Проверьте длину и недопустимые символы.",
            "The task format is unsupported. Check its length and invalid characters.",
        ),
        "authorization_refused": (
            "Разрешение истекло или недействительно. Обновите разрешение перед запуском.",
            "Authorization is expired or invalid. Renew it before running.",
        ),
        "beescan_execution_required": (
            "У оператора нет разрешения на выполнение BeeScan.",
            "The operator lacks BeeScan execution permission.",
        ),
        "dns_unverified": (
            "Не удалось проверить адрес цели. Проверьте DNS и повторите запрос.",
            "The target address could not be verified. Check DNS and retry.",
        ),
        "dns_resolution_timeout": (
            "Не удалось завершить проверку DNS в установленный срок. Выполненные HTTP-запросы сохранены; исследование можно продолжить с новым разрешённым Run",
            "DNS validation could not finish within the allowed time. Completed HTTP requests are preserved; continue the investigation with a newly authorized Run.",
        ),
        "assessment_timeout": (
            "Анализ Evidence превысил временной лимит. Сохранённые HTTP-наблюдения доступны; повторите анализ после проверки текущего Run.",
            "Evidence analysis exceeded its time limit. Saved HTTP observations remain available; review the current Run before retrying analysis.",
        ),
        "test_principal_selection_required": (
            "Для IDOR/BOLA нужен утверждённый профиль Test access: + → Тестовый доступ.",
            "IDOR/BOLA requires an approved Test access profile: + → Test access.",
        ),
        "approved_test_access_unavailable": (
            "BLOCKED: утверждённый Test access для цели и оператора недоступен. Настройте профиль в политике хоста.",
            "BLOCKED: approved Test access for this Target and operator is unavailable. Configure a profile in host policy.",
        ),
        "test_profile_requires_standard_mode": (
            "Для этого профиля выберите стандартный уровень исследования.",
            "Select Standard effort to use this test profile.",
        ),
        "session_capability_unavailable": (
            "Текущая сессия не поддерживает запрошенную проверку. Запустите поддерживаемое Discovery без сессии или настройте утверждённый тестовый доступ.",
            "The current session does not support the requested verification. Run supported Discovery without a session or configure approved test access.",
        ),
        "web_dast_profile_unsupported": (
            "Запрошенная активная проверка не поддерживается для текущей цели или режима. Discovery можно запустить отдельной задачей.",
            "The requested active verification is unsupported for the current Target or mode. Discovery can be run as a separate task.",
        ),
        "active_dast_not_approved": (
            "Запрошенная активная проверка не разрешена текущей политикой. Discovery можно запустить отдельной задачей.",
            "The requested active verification is not approved by current policy. Discovery can be run as a separate task.",
        ),
        "conversation_investigation_active": (
            "Исследование уже выполняется. Дождитесь его завершения перед новой задачей.",
            "An investigation is already running. Wait for it to finish before starting a new task.",
        ),
        "context_authority_changed": (
            "Разрешение для цели изменилось. Сохраните Target заново и повторите задачу.",
            "Target authorization changed. Save the Target again and retry the task.",
        ),
        "web_investigation_not_approved": (
            "Web-исследование не разрешено для текущего оператора или runtime.",
            "Web investigation is not approved for the current operator or runtime.",
        ),
    }
    value = messages.get(reason)
    if value is not None:
        return value[0 if ru else 1]
    return (
        "Исследование не удалось запустить; подробности указаны в коде причины."
        if ru
        else "The investigation could not start; see the reason code."
    )


def text(value, maximum=4096):
    if (
        type(value) is not str
        or not 1 <= len(value.strip()) <= maximum
        or any(ord(c) < 32 and c not in "\n\t" for c in value)
        or "\x7f" in value
    ):
        raise ValueError("invalid_conversation_text")
    return value.strip()


def origin(value):
    value = text(value, 2048)
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("exact_origin_required") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or "\\" in value
        or any(ord(c) < 33 or ord(c) > 126 for c in value)
        or port is not None
        and not 1 <= port <= 65535
    ):
        raise ValueError("exact_origin_required")
    return parsed.scheme + "://" + parsed.netloc.lower()


class Conversations:
    def __init__(self, host):
        self.host = host
        self.secrets = {}
        self.login_forms = {}
        self.active_logins = set()
        self.pending_logins = {}
        self.pending_sends = {}
        self.pending = {}
        self.pending_idor_results = {}
        self.idor_result_lock = threading.Lock()
        self.running = set()
        self.terminal_running = set()
        self.locked_cases = ContextVar("beescan_locked_cases", default=frozenset())

    def stage_idor_result(
        self,
        *,
        case_id,
        parent_run_id,
        run_id,
        finding_id,
        actor,
        principal_id,
        profile_id,
        profile_sha256,
        origin,
        value,
        display_principal=None,
    ):
        from beescan.domain.debug_disclosure import SensitiveValue

        if (
            type(actor) is not dict
            or actor.get("role") not in {"operator", "admin"}
            or type(parent_run_id) is not str
            or type(value) is not str
            or type(run_id) is not str
            or type(finding_id) is not str
        ):
            raise PermissionError("idor_result_binding_refused")
        now = time.monotonic()
        key = (case_id, run_id, finding_id)
        with self.idor_result_lock:
            self.pending_idor_results = {
                key: item
                for key, item in self.pending_idor_results.items()
                if item.get("status") in {"used", "expired"} or item["expires"] > now
            }
            if len(self.pending_idor_results) >= 64:
                self.pending_idor_results.pop(next(iter(self.pending_idor_results)))
            self.pending_idor_results[key] = {
                "operator": actor["user_id"],
                "parent_run_id": parent_run_id,
                "principal": principal_id,
                "profile_id": profile_id,
                "profile_sha256": profile_sha256,
                "origin": origin,
                "display_principal": display_principal,
                "value": SensitiveValue(value),
                "expires": now + 300,
                "claimed": False,
            }

    def _validate_idor_pending(
        self, case_id, run_id, finding_id, actor, state, pending
    ):
        from beeagent_module.integrations.beescan.access_control import select_profile
        from beeagent_module.integrations.beescan.case_state import load_case

        if (
            type(actor) is not dict
            or actor.get("role") not in {"operator", "admin"}
            or pending.get("operator") != actor.get("user_id")
        ):
            raise PermissionError("idor_result_refused")
        if (
            pending.get("status") == "expired"
            or pending.get("expires", 0) <= time.monotonic()
        ):
            raise PermissionError("idor_result_expired")
        if pending.get("status") == "used" or pending.get("claimed"):
            raise PermissionError("idor_result_unavailable")
        self.owned(case_id, actor)
        if state.get("case_id") != case_id or pending.get("parent_run_id") not in {
            item.get("run_id") for item in state["runs"]
        }:
            raise PermissionError("idor_result_parent_mismatch")
        if state["context"].get("profile") != pending.get("profile_id"):
            raise PermissionError("idor_result_profile_mismatch")
        if state["context"].get("principal") != pending.get("principal"):
            raise PermissionError("idor_result_principal_mismatch")
        if state["context"].get("target") != pending.get("origin"):
            raise PermissionError("idor_result_origin_mismatch")
        try:
            child_state, child_snapshot = load_case(self.host.storage, run_id)
        except FileNotFoundError:
            raise PermissionError("idor_result_parent_mismatch") from None
        except PermissionError, ValueError:
            raise PermissionError("idor_result_evidence_mismatch") from None
        if child_state.get("case_id") != run_id or child_state.get(
            "parent_case_id"
        ) != pending.get("parent_run_id"):
            raise PermissionError("idor_result_parent_mismatch")
        if (
            child_state.get("status") != "CANDIDATE"
            or child_state.get("pending") is not False
            or child_state.get("terminal") is not True
        ):
            raise PermissionError("idor_result_candidate_mismatch")
        try:
            result = child_snapshot.json(run_id, "investigation_result.json")
        except FileNotFoundError, PermissionError, ValueError:
            raise PermissionError("idor_result_evidence_mismatch") from None
        references = child_state.get("evidence_refs")
        if (
            type(result) is not dict
            or result.get("status") != "CANDIDATE"
            or not references
            or result.get("evidence_refs") != references
        ):
            raise PermissionError("idor_result_evidence_mismatch")
        findings = result.get("findings")
        finding = next(
            iter(
                item
                for item in findings
                if type(item) is dict and item.get("finding_id") == finding_id
            )
            if type(findings) is list
            else iter(()),
            None,
        )
        if finding is None:
            raise PermissionError("idor_result_finding_mismatch")
        if finding.get("status") != "candidate":
            raise PermissionError("idor_result_candidate_mismatch")
        try:
            profile, credentials = select_profile(
                self.host.reload_settings(),
                pending.get("profile_id"),
                actor,
                pending.get("origin"),
            )
        except (
            OSError,
            PermissionError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
        ):
            raise PermissionError("idor_result_profile_mismatch") from None
        if (
            credentials
            or digest(profile) != pending.get("profile_sha256")
            or profile.get("kind") != "single_session"
        ):
            raise PermissionError("idor_result_profile_mismatch")
        if profile.get("principal_id") != pending.get("principal"):
            raise PermissionError("idor_result_principal_mismatch")
        return pending

    def idor_result_status(self, case_id, run_id, finding_id, actor, state):
        for message in reversed(state["messages"]):
            diagnostic = message.get("diagnostic")
            result = diagnostic.get("idor_result") if type(diagnostic) is dict else None
            if (
                type(result) is dict
                and result.get("run_id") == run_id
                and result.get("finding_id") == finding_id
                and result.get("status") in {"used", "expired"}
            ):
                return result["status"]
        key = (case_id, run_id, finding_id)
        with self.idor_result_lock:
            pending = self.pending_idor_results.get(key)
            if pending is None:
                return "not_obtained"
            actor_id = actor.get("user_id") if type(actor) is dict else None
            if pending.get("operator") != actor_id:
                return "unavailable"
            if pending.get("status") == "used" or pending.get("claimed"):
                return "used"
        if (
            pending.get("status") == "expired"
            or pending.get("expires", 0) <= time.monotonic()
        ):
            return "expired"
        try:
            self._validate_idor_pending(
                case_id, run_id, finding_id, actor, state, pending
            )
        except PermissionError as error:
            if str(error) == "idor_result_expired":
                return "expired"
            if str(error) == "idor_result_unavailable":
                return "used"
            return "unavailable"
        except OSError, RuntimeError, ValueError, KeyError, TypeError:
            return "unavailable"
        with self.idor_result_lock:
            if self.pending_idor_results.get(key) is not pending or pending.get(
                "claimed"
            ):
                return "used"
        return "available"

    def record_idor_result_status(
        self, case_id, run_id, finding_id, status, actor, *, state=None
    ):
        text = {
            "used": (
                "The one-time API key reveal was consumed. If you did not receive or copy it, explicitly approve a new verification."
            ),
            "expired": (
                "The one-time API key reveal expired; the value was not saved. Explicitly approve a new verification before requesting another reveal."
            ),
        }.get(status)
        if text is None:
            raise ValueError("invalid_idor_result_status")
        nonce = "idor-result-" + status + ":" + run_id + ":" + finding_id
        if state is None:
            with self.lock(case_id, actor, wait=True):
                return self.record_idor_result_status(
                    case_id,
                    run_id,
                    finding_id,
                    status,
                    actor,
                    state=self.read(case_id, actor),
                )
        if digest(nonce) not in state["nonces"]:
            self.append(
                state,
                "message",
                {
                    "id": secrets.token_hex(16),
                    "sender": "host",
                    "text": text,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "type": "idor_result_status",
                    "source": run_id,
                    "diagnostic": {
                        "idor_result": {
                            "run_id": run_id,
                            "finding_id": finding_id,
                            "status": status,
                        }
                    },
                },
                nonce,
                actor,
            )

    def reveal_idor_result(self, payload, actor):
        if (
            type(payload) is not dict
            or set(payload) != {"case_id", "run_id", "finding_id"}
            or type(actor) is not dict
            or actor.get("role") not in {"operator", "admin"}
        ):
            raise PermissionError("idor_result_refused")
        case_id, run_id, finding_id = (
            payload["case_id"],
            payload["run_id"],
            payload["finding_id"],
        )
        try:
            self.owned(case_id, actor)
        except OSError, PermissionError, ValueError, KeyError, TypeError:
            raise PermissionError("idor_result_refused") from None
        with self.lock(case_id, actor, wait=True):
            state = self.read(case_id, actor)
            key = (case_id, run_id, finding_id)
            expired_status = any(
                type(message.get("diagnostic")) is dict
                and type(message["diagnostic"].get("idor_result")) is dict
                and message["diagnostic"]["idor_result"].get("run_id") == run_id
                and message["diagnostic"]["idor_result"].get("finding_id") == finding_id
                and message["diagnostic"]["idor_result"].get("status") == "expired"
                for message in state["messages"]
            )
            with self.idor_result_lock:
                pending = self.pending_idor_results.get(key)
                if pending is None:
                    raise PermissionError(
                        "idor_result_expired"
                        if expired_status
                        else "idor_result_unavailable"
                    )
                if pending["operator"] != actor["user_id"]:
                    raise PermissionError("idor_result_refused")
                if pending.get("status") == "expired":
                    raise PermissionError("idor_result_expired")
                if pending.get("claimed"):
                    raise PermissionError("idor_result_unavailable")
                if pending["expires"] <= time.monotonic():
                    pending["status"] = "expired"
                    pending.pop("value", None)
                    try:
                        self.record_idor_result_status(
                            case_id,
                            run_id,
                            finding_id,
                            "expired",
                            actor,
                            state=state,
                        )
                    except (
                        OSError,
                        PermissionError,
                        RuntimeError,
                        ValueError,
                        KeyError,
                        TypeError,
                    ):
                        raise PermissionError(
                            "idor_result_outcome_unavailable"
                        ) from None
                    raise PermissionError("idor_result_expired")

            def refuse_pending(code="idor_result_refused"):
                with self.idor_result_lock:
                    if self.pending_idor_results.get(key) is pending:
                        self.pending_idor_results.pop(key, None)
                raise PermissionError(code)

            try:
                self._validate_idor_pending(
                    case_id, run_id, finding_id, actor, state, pending
                )
            except PermissionError as error:
                if str(error) in {"idor_result_expired", "idor_result_unavailable"}:
                    raise
                if str(error).startswith("idor_result_"):
                    refuse_pending(str(error))
                refuse_pending()
            except OSError, RuntimeError, ValueError, KeyError, TypeError:
                refuse_pending()

            with self.idor_result_lock:
                if self.pending_idor_results.get(key) is not pending:
                    raise PermissionError("idor_result_unavailable")
                if pending.get("status") == "expired":
                    raise PermissionError("idor_result_expired")
                if pending.get("claimed"):
                    raise PermissionError("idor_result_unavailable")
                if pending["expires"] <= time.monotonic():
                    pending["status"] = "expired"
                    pending.pop("value", None)
                    try:
                        self.record_idor_result_status(
                            case_id,
                            run_id,
                            finding_id,
                            "expired",
                            actor,
                            state=state,
                        )
                    except (
                        OSError,
                        PermissionError,
                        RuntimeError,
                        ValueError,
                        KeyError,
                        TypeError,
                    ):
                        raise PermissionError(
                            "idor_result_outcome_unavailable"
                        ) from None
                    raise PermissionError("idor_result_expired")
                value = pending["value"].reveal_to_host()
                try:
                    self.record_idor_result_status(
                        case_id, run_id, finding_id, "used", actor, state=state
                    )
                except (
                    OSError,
                    PermissionError,
                    RuntimeError,
                    ValueError,
                    KeyError,
                    TypeError,
                ):
                    pending["claimed"] = True
                    pending.pop("value", None)
                    pending["status"] = "used"
                    raise PermissionError("idor_result_outcome_unavailable") from None
                pending["claimed"] = True
                pending.pop("value", None)
                pending["status"] = "used"
            from beeui_module.artifacts.redaction import OneTimeDisplay

            return {
                "case_id": case_id,
                "run_id": run_id,
                "finding_id": finding_id,
                "api_key": OneTimeDisplay(value),
            }

    def observe_login_form(
        self, invocation, source, source_sha256, body, path, status_code
    ):
        from beescan.domain.access_control import validate_resource_locator

        from beeagent_module.integrations.beescan.access_discovery import (
            GetLinks,
            observed_login_form_result,
            safe_link,
        )

        settings = self.host.reload_settings()
        if (
            settings["beescan"]["investigation"]
            .get("login_bootstrap", {})
            .get("enabled")
            is not True
        ):
            return
        binding = getattr(invocation, "conversation_binding", None)
        if not binding:
            return
        invocation.verify()
        case_id, context, actor = binding[:3]

        def record(result):
            from beeagent_module.integrations.beescan.dast import _api

            _persist(
                _api(self.host.storage, source, self.host.logger),
                "login_form_observation.json",
                {
                    "case_id": case_id,
                    "discovery_run": invocation.run_id,
                    "source_run_id": source,
                    "source_sha256": source_sha256,
                    "status_code": status_code,
                    "path": path,
                    "operator": actor["user_id"],
                    "result": result,
                },
            )

        self.owned(case_id, actor)
        target = invocation.policy.transport.origin
        if context.get("target") != target:
            raise PermissionError("login_origin_changed")
        forms, result = observed_login_form_result(body)
        if len(forms) != 1:
            record(result)
            return
        form = forms[0]
        raw_action = form["action"]
        if (
            not raw_action.isascii()
            or any(ord(char) < 33 or ord(char) > 126 for char in raw_action)
            or "\\" in raw_action
        ):
            record("invalid_action")
            return
        destination = urlsplit(urljoin(target + path, raw_action))
        if (
            destination.scheme + "://" + destination.netloc != target
            or destination.query
            or destination.fragment
        ):
            record("invalid_action")
            return
        action = destination.path
        try:
            validate_resource_locator(action)
        except ValueError:
            record("invalid_action")
            return
        parser = GetLinks()
        parser.feed(body)
        parser.close()
        observed_paths = []
        for link in parser.links:
            destination = safe_link(target, path, link)
            if destination is None:
                continue
            if destination not in observed_paths:
                observed_paths.append(destination)
        now = time.monotonic()
        self.login_forms = {
            key: value
            for key, value in self.login_forms.items()
            if value["expires"] > now
        }
        if len(self.login_forms) >= 128:
            record("binding_refused")
            return
        self.login_forms[case_id] = {
            "discovery_run": invocation.run_id,
            "operator": actor["user_id"],
            "origin": target,
            "scope": context.get("scope"),
            "authority": context.get("authority"),
            "source": source,
            "source_sha256": source_sha256,
            "body_sha256": form["source_sha256"],
            "status_code": status_code,
            "path": path,
            "action": action,
            "observed_paths": observed_paths,
            "fields": form["fields"],
            "expires": now + 300,
        }
        record("registered")

    def nonce(self, actor, case_id, revision):
        self.owned(case_id, actor)
        token = self.host.nonce(actor)
        signature = _sign(
            self.host.reload_settings(),
            [actor["user_id"], case_id, str(revision), token],
        )
        return token + "." + signature

    def verify_nonce(self, payload, actor):
        token = payload.get("nonce")
        if type(token) is not str or token.count(".") != 3:
            raise PermissionError("conversation_nonce_required")
        token, signature = token.rsplit(".", 1)
        expected = _sign(
            self.host.reload_settings(),
            [actor["user_id"], payload.get("case_id"), payload.get("revision"), token],
        )
        if not hmac.compare_digest(expected, signature):
            raise PermissionError("conversation_nonce_binding_changed")
        self.host._run_id(actor, token)
        return token

    def create(
        self, payload, actor, *, initial_action=None, locale=None, duplicate_target=None
    ):
        expected = ({"nonce"}, {"nonce", "message"}, {"nonce", "message", "mode"})
        if initial_action == "beescan_context":
            expected = ({"nonce", "key", "value"},)
            if payload.get("key") not in {"target", "observation"}:
                raise ValueError("target_context_required")
            if payload["key"] == "target":
                origin(payload.get("value"))
            else:
                text(self.redact(text(payload.get("value"), 2048), actor), 2048)
        elif initial_action == "beescan_attach":
            expected = ({"nonce"},)
        if duplicate_target is not None:
            duplicate_target = origin(duplicate_target)
        if type(payload) is not dict or set(payload) not in expected:
            raise ValueError("invalid_conversation_create")
        if "mode" in payload and (
            type(payload["mode"]) is not str or payload["mode"] not in PROFILES
        ):
            raise ValueError("unsupported_mode")
        settings = self.host.reload_settings()
        owner = principal(settings, actor)
        if actor["role"] not in {"operator", "admin"}:
            raise PermissionError("conversation_operator_required")
        message = (
            text(self.redact(text(payload["message"], 2048), actor), 2048)
            if "message" in payload
            else None
        )
        case_id = "web-chat-" + self.host._run_id(actor, payload["nonce"])[4:]
        self.host.storage.mkdir(mode=0o700, parents=True, exist_ok=True)
        root = open_directory(self.host.storage)
        try:
            try:
                os.mkdir("runs", 0o700, dir_fd=root)
            except FileExistsError:
                pass
            runs = open_child(root, "runs")
        finally:
            os.close(root)
        try:
            os.mkdir(case_id, 0o700, dir_fd=runs)
            case = open_child(runs, case_id, private=True)
            try:
                os.mkdir("module-beescan", 0o700, dir_fd=case)
            finally:
                os.close(case)
            from beeagent_module.integrations.beescan.dast import _api

            api = _api(self.host.storage, case_id, self.host.logger)
            binding = {
                "run_id": case_id,
                "case_id": case_id,
                "principal_id": owner,
                "kind": "conversation",
                "created_at": datetime.now(UTC).isoformat(),
            }
            _persist(
                api,
                "web_owner.json",
                {"binding": binding, "signature": _sign(settings, binding)},
            )
            os.fsync(runs)
        finally:
            os.close(runs)
        auto_title = (
            _case_title(message, locale, duplicate_target)
            if initial_action == "beescan_send" and message
            else None
        )
        with self.lock(case_id, actor):
            state = self.read(case_id, actor)
            if duplicate_target is not None:
                self.append(
                    state,
                    "context",
                    {"target": duplicate_target},
                    self.nonce(actor, case_id, state["revision"]),
                    actor,
                )
            if initial_action is None and message is None:
                self.append(
                    state,
                    "terminal_session",
                    {
                        "session_id": "terminal-" + secrets.token_hex(16),
                        "created_at": datetime.now(UTC).isoformat(),
                    },
                    self.nonce(actor, case_id, state["revision"]),
                    actor,
                )
                state = self.read(case_id, actor)
            if "mode" in payload:
                self.append(
                    state,
                    "context",
                    {**state["context"], "mode": payload["mode"]},
                    payload["nonce"],
                    actor,
                )
            if initial_action == "beescan_context":
                self.context(
                    state, {**payload, "case_id": case_id, "revision": "0"}, actor
                )
            elif message is not None:
                if initial_action == "beescan_send":
                    token = self.nonce(actor, case_id, state["revision"])
                    self.send(
                        state,
                        {
                            "case_id": case_id,
                            "revision": str(state["revision"]),
                            "nonce": token,
                            "message": message,
                            "mode": payload.get("mode", "quick"),
                        },
                        actor,
                        locale=locale,
                    )
                else:
                    self.ask(state, message, payload["nonce"], actor, locale=locale)
        if auto_title:
            self.host.auto_title(case_id, auto_title, actor)
        result = {"case_id": case_id, "run_id": case_id}

        if initial_action == "beescan_send" and message is not None:
            result["accepted_message"] = message

        return result

    @contextmanager
    def lock(self, case_id, actor, *, wait=False):
        self.owned(case_id, actor)
        directory = open_directory(
            self.host.storage / "runs" / case_id / "module-beescan"
        )
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            self.host.ensure_case_not_deleting(case_id)
            token = self.locked_cases.set(self.locked_cases.get() | {case_id})
            try:
                yield
            finally:
                self.locked_cases.reset(token)
        finally:
            os.close(directory)

    def owned(self, case_id, actor):
        if (
            type(case_id) is not str
            or re.fullmatch(r"web-chat-[0-9a-f]{48}", case_id) is None
        ):
            raise ValueError("invalid_conversation_id")
        binding = _read_owned(
            self.host.storage, self.host.reload_settings(), case_id, actor
        )
        if binding.get("kind") != "conversation":
            raise PermissionError("conversation_owner_required")
        return binding

    def read(self, case_id, actor):
        transient = {
            "assessment_source_changed",
            "conversation_head_changed",
            "invalid_owned_asset",
        }
        for attempt in range(3):
            try:
                return self._read(case_id, actor)
            except (PermissionError, ValueError) as failure:
                if str(failure) not in transient:
                    raise
                if attempt == 2:
                    if (
                        str(failure)
                        not in {"conversation_head_changed", "invalid_owned_asset"}
                        or case_id in self.locked_cases.get()
                    ):
                        raise
                    with self.lock(case_id, actor, wait=True):
                        return self._read(case_id, actor)
        raise PermissionError("conversation_head_changed")

    def _read(self, case_id, actor):
        self.owned(case_id, actor)
        state = {
            "case_id": case_id,
            "revision": 0,
            "context_revision": 0,
            "context": {},
            "messages": [],
            "sequence": [],
            "runs": [],
            "nonces": set(),
            "previous": None,
            "attachments": [],
            "attachment_intents": {},
            "terminal_sessions": {},
        }
        directory = open_directory(
            self.host.storage / "runs" / case_id / "module-beescan"
        )
        try:
            names = sorted(
                name
                for name in os.listdir(directory)
                if name.startswith("conversation-")
            )
        finally:
            os.close(directory)
        if len(names) > 10000:
            raise ValueError("conversation_record_limit")
        snapshot = AssessmentSnapshot(self.host.storage)
        settings = self.host.reload_settings()
        for index, name in enumerate(names, 1):
            if name != f"conversation-{index:08d}.json":
                raise PermissionError("conversation_sequence_invalid")
            record = snapshot.json(case_id, name)
            value = record.get("value")
            if (
                type(value) is not dict
                or record.get("signature") != _sign(settings, value)
                or value.get("case_id") != case_id
                or value.get("revision") != index
                or value.get("previous") != state["previous"]
                or value.get("actor") != actor["user_id"]
            ):
                raise PermissionError("conversation_record_changed")
            state["revision"] = index
            state["previous"] = digest(record)
            state["nonces"].add(value["nonce"])
            kind, data = value["kind"], value["data"]
            if kind in {"message", "run"}:
                state["sequence"].append(
                    {"kind": kind, "data": data, "timestamp": value["timestamp"]}
                )
            if kind == "message":
                state["messages"].append(data)
            elif kind == "context":
                state["context"] = data
                state["context_revision"] += 1
            elif kind == "run":
                state["runs"].append(data)
            elif kind == "attachment":
                intent = state["attachment_intents"].get(data["storage_run"])
                if intent is not None:
                    if intent["status"] != "pending":
                        raise PermissionError("attachment_intent_changed")
                    intent["status"] = "complete"
                state["attachments"].append(data)
                state["context_revision"] += 1
            elif kind == "attachment_prepare":
                if (
                    type(data) is not dict
                    or set(data) != {"case_id", "owner", "storage_run", "resource_type"}
                    or data["case_id"] != case_id
                    or data["owner"] != actor["user_id"]
                    or data["resource_type"] != "attachment"
                    or type(data["storage_run"]) is not str
                    or re.fullmatch(r"web-upload-[0-9a-f]{40}", data["storage_run"])
                    is None
                    or data["storage_run"] in state["attachment_intents"]
                ):
                    raise PermissionError("attachment_intent_invalid")
                state["attachment_intents"][data["storage_run"]] = {
                    **data,
                    "status": "pending",
                }
            elif kind in {
                "terminal_session",
                "terminal_started",
                "terminal_finished",
                "terminal_close",
            }:
                from beeagent_module.integrations.beescan.terminal_events import (
                    apply_terminal_event,
                )

                if (
                    kind == "terminal_finished"
                    and data.get("artifact_ref") != f"conversation-{index:08d}.json"
                ):
                    raise PermissionError("terminal_artifact_changed")
                apply_terminal_event(state, kind, data)
            elif kind == "attachment_remove":
                state["context_revision"] += 1
                for item in state["attachments"]:
                    if item["storage_run"] == data["storage_run"]:
                        item["removed"] = True
            else:
                raise ValueError("invalid_conversation_record")
        if names:
            head = snapshot.json(case_id, "conversation_head.json")
            expected = {
                "revision": state["revision"],
                "previous": state["previous"],
                "case_id": case_id,
            }
            if head.get("value") != expected or head.get("signature") != _sign(
                settings, expected
            ):
                raise PermissionError("conversation_head_changed")
        else:
            try:
                snapshot.read(case_id, "conversation_head.json")
            except FileNotFoundError:
                pass
            else:
                raise PermissionError("conversation_records_missing")
        snapshot.verify()
        for session in state["terminal_sessions"].values():
            for execution in session["executions"]:
                if (
                    execution["status"] == "interrupted"
                    and execution["id"] in self.terminal_running
                ):
                    execution["status"] = "running"
        return state

    def append(self, state, kind, data, nonce, actor):
        from beeagent_module.integrations.beescan.dast import _api

        if state["revision"] >= 10000:
            raise ValueError("conversation_record_limit")
        settings = self.host.reload_settings()
        self.host.ensure_case_not_deleting(state["case_id"])
        self.owned(state["case_id"], actor)
        value = {
            "schema_version": 1,
            "case_id": state["case_id"],
            "revision": state["revision"] + 1,
            "previous": state["previous"],
            "timestamp": datetime.now(UTC).isoformat(),
            "actor": actor["user_id"],
            "kind": kind,
            "nonce": digest(nonce),
            "data": data,
        }
        record = {"value": value, "signature": _sign(settings, value)}
        if len(json.dumps(record).encode()) > 65536:
            raise ValueError("conversation_record_limit")
        api = _api(self.host.storage, state["case_id"], self.host.logger)
        name = f"conversation-{value['revision']:08d}.json"
        if (api.artifact_dir() / name).exists():
            raise PermissionError("conversation_revision_conflict")
        _persist(api, name, record)
        checked = AssessmentSnapshot(self.host.storage).json(state["case_id"], name)
        if checked != record:
            raise OSError("conversation_readback_failed")
        head = {
            "revision": state["revision"] + 1,
            "previous": digest(record),
            "case_id": state["case_id"],
        }
        _persist(
            api,
            "conversation_head.json",
            {"value": head, "signature": _sign(settings, head)},
        )
        state["revision"] += 1
        state["previous"] = digest(record)
        state["nonces"].add(digest(nonce))
        if kind == "message":
            state["messages"].append(data)
        elif kind == "context":
            state["context"] = data
            state["context_revision"] += 1
        elif kind == "run":
            state["runs"].append(data)
        if kind in {"message", "run"}:
            state["sequence"].append(
                {"kind": kind, "data": data, "timestamp": value["timestamp"]}
            )
        elif kind in {
            "terminal_session",
            "terminal_started",
            "terminal_finished",
            "terminal_close",
        }:
            from beeagent_module.integrations.beescan.terminal_events import (
                apply_terminal_event,
            )

            apply_terminal_event(state, kind, data)

    def redact(self, value, actor=None):
        redactions = set()
        for binding in list(self.pending_logins.values()):
            if actor is not None and binding.get("operator") == actor["user_id"]:
                redactions.update(binding.get("credentials", ())[1:])
        for binding in list(self.secrets.values()):
            if actor is None or binding["operator"] != actor["user_id"]:
                continue
            redactions.add(binding["value"])
            if binding["kind"] == "cookie":
                redactions.update(
                    pair.partition("=")[2].strip()
                    for pair in binding["value"].split(";")
                )
        for secret in sorted(redactions, key=len, reverse=True):
            if secret:
                value = value.replace(secret, "\ufffc")
        value = value.replace("\ufffc", "[redacted]")
        value = _INLINE_CREDENTIAL.sub("[redacted]", value)
        value = _INLINE_SECRET.sub("[redacted]", value)
        value = _INLINE_BEARER.sub("Bearer [redacted]", value)
        value = _URL_USERINFO.sub(r"\1[redacted]@", value)
        return _INLINE_PAIR.sub("[redacted]", value)

    def ask(self, state, message, nonce, actor, *, locale=None, append_operator=True):
        ru = (
            locale == "ru"
            if locale in {"en", "ru"}
            else bool(re.search("[А-Яа-яЁё]", message))
        )
        if state["revision"] + (2 if append_operator else 1) > 10000:
            raise ValueError("conversation_record_limit")
        if append_operator:
            self.append(
                state,
                "message",
                {
                    "id": secrets.token_hex(16),
                    "sender": "operator",
                    "text": message,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "type": "question",
                    "trust": "untrusted_operator_note",
                    "source": None,
                },
                nonce,
                actor,
            )
        guidance_record = next(
            (
                item.get("diagnostic", {}).get("access_guidance")
                for item in reversed(state["messages"])
                if type(item.get("diagnostic")) is dict
                and type(item.get("diagnostic", {}).get("access_guidance")) is dict
            ),
            None,
        )
        if guidance_record and re.search(
            r"уч[её]тк|аккаунт|credentials|account|"
            r"login|password|парол",
            message,
            re.IGNORECASE,
        ):
            access_needed = (
                guidance_record.get("status") == "access_required_login_form_observed"
            )
            session_unconfirmed = (
                guidance_record.get("status") == "session_principal_unconfirmed"
            )
            own_source_missing = (
                guidance_record.get("status") == "session_confirmed_own_source_absent"
            )
            answer = (
                (
                    "Да. Для проверки закрытых ресурсов учётная запись может "
                    "помочь. Разрешение на тестирование задаётся Scope и Authority "
                    "этого Case; учётные данные его не заменяют. Используйте "
                    "действие «Тестовый доступ». Login POST выполняется только при "
                    "отдельном действующем разрешении."
                    if access_needed
                    else "Вход был выполнен, но полученные данные не подтвердили "
                    "личность principal. Не вводите учётные данные повторно: "
                    "проверьте путь identity и доказательства ограничения "
                    "анонимного доступа."
                    if session_unconfirmed
                    else "Сессия подтверждена, но собственный объект не обнаружен. "
                    "Не вводите учётные данные повторно; продолжение требует "
                    "доказательного собственного объекта."
                    if own_source_missing
                    else "Учётная запись может помочь с закрытыми ресурсами, "
                    "но текущие подтверждённые данные не устанавливают, что она "
                    "необходима. Разрешение на тестирование задаётся Scope и "
                    "Authority этого Case; учётные данные его не заменяют."
                )
                if ru
                else (
                    "Yes. An account may help test protected resources. Testing "
                    "authority comes from this Case's Scope and Authority; "
                    "credentials do not replace it. Use Test Access. A Login POST "
                    "runs only with separate current approval."
                    if access_needed
                    else "Login completed, but the response did not confirm the "
                    "principal. Do not enter credentials again; review the identity "
                    "path and evidence that anonymous access is restricted."
                    if session_unconfirmed
                    else "The session is confirmed, but no own object was found. "
                    "Do not enter credentials again; continuation needs evidence "
                    "of an own object."
                    if own_source_missing
                    else "An account may help with protected resources, but current "
                    "verified evidence does not establish that it is required. "
                    "Testing authority comes from this Case's Scope and Authority; "
                    "credentials do not replace it."
                )
            )
            self.append(
                state,
                "message",
                {
                    "id": secrets.token_hex(16),
                    "sender": "host",
                    "text": answer,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "type": "answer",
                    "source": guidance_record.get("source_run_id"),
                    "diagnostic": {
                        "stage": "access_guidance",
                        **guidance_record,
                    },
                },
                nonce,
                actor,
            )
            return
        try:
            from beeagent_module.integrations.beescan.investigation import _ai, _prompt

            history = []
            size = 0
            for item in reversed(state["messages"]):
                if size >= 6000 or len(history) >= 12:
                    break
                content = self.redact(item["text"], actor)[: 6000 - size]
                history.append({"sender": item["sender"], "text": content})
                size += len(content)
            facts = []
            for run in state["runs"][-3:]:
                try:
                    view = self.host.inspect(run["run_id"], actor)
                except OSError, ValueError, RuntimeError, KeyError, TypeError:
                    continue
                if view.get("evidence_authenticated"):
                    facts.append(
                        {
                            "source_run": view["run_id"],
                            "status": view["status"],
                            "request_count": view["request_count"],
                            "finding_count": len(view["findings"]),
                        }
                    )
            settings = self.host.reload_settings()
            facts = {
                "conversation": list(reversed(history)),
                "approved_case_facts": facts,
                "response_language": "ru" if ru else "en",
            }
            while True:
                try:
                    _prompt(settings, "conversation_ask", facts)
                    break
                except ValueError as error:
                    if str(error) != "investigation_ai_input_limit":
                        raise
                    longest = max(
                        history, key=lambda item: len(json.dumps(item["text"]))
                    )
                    if len(longest["text"]) <= 1:
                        raise
                    longest["text"] = longest["text"][
                        : max(1, len(longest["text"]) // 2)
                    ]
            answer = _ai(
                settings,
                "conversation_ask",
                facts,
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["answer"],
                    "properties": {"answer": {"type": "string"}},
                },
                self.host.logger,
            )
            if type(answer) is not dict or set(answer) != {"answer"}:
                raise ValueError("investigation_ai_invalid_response")
            answer = text(self.redact(text(answer["answer"], 4096), actor), 4096)
            prose = re.sub(r"```[\s\S]*?(?:```|$)|`[^`\n]*`|https?://\S+", "", answer)
            expected, other = (
                ("[А-Яа-яЁё]", "[A-Za-z]") if ru else ("[A-Za-z]", "[А-Яа-яЁё]")
            )
            if not re.search(expected, prose) and len(re.findall(other, prose)) >= 8:
                raise ValueError("investigation_ai_language_mismatch")
            sender, kind = "assistant", "answer"
        except (
            ImportError,
            OSError,
            RuntimeError,
            TimeoutError,
            ValueError,
        ) as failure:
            reason = str(failure)
            if reason in {
                "invalid_investigation_ai_profile",
                "investigation_ai_key_missing",
                "investigation_ai_configuration",
            }:
                category = "configuration"
                answer = (
                    "AI не настроен. Вопрос сохранён; обратитесь к оператору системы."
                    if ru
                    else (
                        "AI is not configured. Your question is saved; "
                        "contact the system operator."
                    )
                )
            elif reason == "investigation_ai_refused":
                category = "refused"
                answer = (
                    "AI-провайдер отклонил запрос. Вопрос сохранён."
                    if ru
                    else "The AI provider refused this request. Your question is saved."
                )
            elif reason == "investigation_ai_language_mismatch":
                category = "language_mismatch"
                answer = (
                    "AI ответил на другом языке. Вопрос сохранён."
                    if ru
                    else "The AI replied in a different language. Your question is saved."
                )
            else:
                category = (
                    "output_limit"
                    if reason == "investigation_ai_output_limit"
                    else "invalid_response"
                    if reason
                    in {
                        "investigation_ai_invalid_response",
                        "invalid_conversation_text",
                    }
                    else "temporary"
                )
                answer = (
                    "Ответ AI временно недоступен. Вопрос сохранён."
                    if ru
                    else (
                        "AI response temporarily unavailable. Your question is saved."
                    )
                )
            self.host.logger.warning("Conversation Ask failed: category=%s", category)
            sender, kind = "host", "unavailable"
        self.append(
            state,
            "message",
            {
                "id": secrets.token_hex(16),
                "sender": sender,
                "text": answer,
                "timestamp": datetime.now(UTC).isoformat(),
                "type": kind,
                "source": "configured_ai" if sender == "assistant" else None,
            },
            nonce,
            actor,
        )

    def review_evidence(self, state, message, nonce, actor, *, locale=None):
        from beeagent_module.integrations.beescan.executions import records_for_run

        ru = locale == "ru" or (
            locale not in {"en", "ru"} and bool(re.search("[А-Яа-яЁё]", message))
        )
        run_id = state["runs"][-1]["run_id"] if state["runs"] else None
        confirmed = []
        resources = []
        forms = []
        status = None
        reason = None
        if run_id:
            child = self.host.inspect(run_id, actor, latest=False)
            status = child.get("status")
            reason = child.get("reason")
            if child.get("evidence_authenticated") is True:
                for record in records_for_run(
                    self.host, state["case_id"], state["runs"][-1], actor
                ):
                    for item in record.get("http_records", [])[:16]:
                        method = item.get("method")
                        path = item.get("path")
                        code = item.get("status_code")
                        if (
                            method in {"GET", "HEAD"}
                            and type(path) is str
                            and path.startswith("/")
                            and type(code) is int
                            and 100 <= code <= 599
                        ):
                            confirmed.append(f"{method} {path} — {code}")
                for item in child.get("observations", [])[:32]:
                    endpoint = item.get("endpoint")
                    if type(endpoint) is str and endpoint.startswith("/"):
                        if item.get("relation") == "form":
                            forms.append(endpoint)
                        else:
                            resources.append(endpoint)
        confirmed = list(dict.fromkeys(confirmed))[:16]
        resources = list(dict.fromkeys(resources))[:16]
        forms = list(dict.fromkeys(forms))[:16]
        reason = (
            reason
            if type(reason) is str and re.fullmatch(r"[a-z_]{1,80}", reason)
            else None
        )
        if ru:
            lines = ["Обзор последних сохранённых доказательств:"]
            lines.append(f"Run: {status or 'нет сохранённых Run'}")
            lines.append(
                "Подтверждённые HTTP-запросы: "
                + ("; ".join(confirmed) if confirmed else "не найдены")
            )
            lines.append(
                "Подтверждённые ресурсы и формы: "
                + (", ".join(resources) if resources else "не установлены")
            )
            lines.append("Формы: " + (", ".join(forms) if forms else "не обнаружены"))
            lines.append("Причина остановки: " + (reason or "не указана"))
            lines.append(
                "Следующее действие: откройте Network для просмотра записей или "
                "отправьте отдельное явное задание для нового исследования."
            )
        else:
            lines = ["Review of the latest saved evidence:"]
            lines.append(f"Run: {status or 'no saved Run'}")
            lines.append(
                "Confirmed HTTP requests: "
                + ("; ".join(confirmed) if confirmed else "none available")
            )
            lines.append(
                "Confirmed resources and forms: "
                + (", ".join(resources) if resources else "not established")
            )
            lines.append("Forms: " + (", ".join(forms) if forms else "none observed"))
            lines.append("Stop reason: " + (reason or "not recorded"))
            lines.append(
                "Next: open Network to inspect saved records, or send a separate "
                "explicit task to start a new investigation."
            )
        self.append(
            state,
            "message",
            {
                "id": secrets.token_hex(16),
                "sender": "host",
                "text": "\n".join(lines),
                "timestamp": datetime.now(UTC).isoformat(),
                "type": "evidence_review",
                "source": run_id,
            },
            nonce,
            actor,
        )

    def execute(self, action, payload, actor, *, locale=None):
        principal(self.host.reload_settings(), actor)
        if actor["role"] not in {"operator", "admin"}:
            raise PermissionError("conversation_operator_required")
        if action == "beescan_idor_result_reveal":
            return self.reveal_idor_result(payload, actor)
        if action == "beescan_conversation_create":
            return self.create(payload, actor, locale=locale)
        if type(payload) is dict and "case_id" not in payload:
            if action in {"beescan_context", "beescan_send"}:
                return self.create(payload, actor, initial_action=action, locale=locale)
            raise ValueError("target_context_required")
        if type(payload) is not dict or not {"case_id", "revision", "nonce"} <= set(
            payload
        ):
            raise ValueError("invalid_conversation_action")
        case_id = payload["case_id"]
        self.verify_nonce(payload, actor)
        auto_title = None
        login_continuation = None
        with self.lock(case_id, actor):
            state = self.read(case_id, actor)
            if (
                str(state["revision"]) != payload["revision"]
                or digest(payload["nonce"]) in state["nonces"]
            ):
                raise PermissionError("conversation_replay_or_conflict")
            if self.host.case_metadata(case_id, actor).get("archived"):
                raise PermissionError("case_archived")
            result_extra = {}
            if action in {
                "beescan_terminal_create",
                "beescan_terminal_execute",
                "beescan_terminal_close",
            }:
                from beeagent_module.integrations.beescan.terminal_events import (
                    terminal_action,
                )

                result_extra = terminal_action(self, state, payload, actor, action)
            elif action == "beescan_send":
                if not state["messages"]:
                    auto_title = _case_title(
                        payload.get("message", ""),
                        locale,
                        state["context"].get("target"),
                    )
                result_extra = self.send(state, payload, actor, locale=locale) or {}
            elif action == "beescan_access":
                continue_access = (
                    payload.get("continue") is True or payload.get("continue") == "true"
                )
                source_run_id = payload.get("source_run_id")
                access_payload = {
                    key: value
                    for key, value in payload.items()
                    if key not in {"continue", "source_run_id"}
                }
                if continue_access:
                    if type(source_run_id) is not str or not state["runs"]:
                        raise PermissionError("access_continuation_source_changed")
                    if payload.get("kind") != "credentials":
                        raise PermissionError(
                            "access_continuation_credentials_required"
                        )
                    latest = state["runs"][-1]
                    if latest["run_id"] != source_run_id:
                        raise PermissionError("access_continuation_source_changed")
                    run_view = self.host.inspect(source_run_id, actor)
                    if run_view.get("status") in {"RUNNING", "QUEUED"}:
                        raise PermissionError("conversation_investigation_active")
                    if not any(
                        item.get("source") == source_run_id
                        and type(item.get("diagnostic")) is dict
                        and type(item["diagnostic"].get("access_guidance")) is dict
                        and item["diagnostic"]["access_guidance"].get("status")
                        == "access_required_login_form_observed"
                        for item in state["messages"]
                    ):
                        raise PermissionError("access_continuation_source_changed")
                    form = self.login_forms.get(case_id)
                    if (
                        not form
                        or form.get("discovery_run") != source_run_id
                        or form.get("operator") != actor["user_id"]
                        or form.get("expires", 0) <= time.monotonic()
                        or form.get("consumed")
                        or (
                            form.get("origin"),
                            form.get("scope"),
                            form.get("authority"),
                        )
                        != tuple(
                            state["context"].get(key)
                            for key in ("target", "scope", "authority")
                        )
                    ):
                        raise PermissionError("login_form_unavailable")
                self.access(state, access_payload, actor, locale=locale)
                if continue_access:
                    pending = self.pending_logins.get(case_id)
                    if not pending or pending.get("operator") != actor["user_id"]:
                        raise PermissionError("login_credentials_unavailable")
                    pending["run_id"] = source_run_id
                    pending["context_revision"] = state["context_revision"]
                    self.append(
                        state,
                        "message",
                        {
                            "id": secrets.token_hex(16),
                            "sender": "host",
                            "text": (
                                "Тестовый доступ сохранён. Выполняется проверка Login."
                                if locale == "ru"
                                else "Test access was saved. Login verification is running."
                            ),
                            "timestamp": datetime.now(UTC).isoformat(),
                            "type": "login_outcome",
                            "source": source_run_id,
                            "diagnostic": {
                                "login_outcome": {
                                    "status": "login_verification_running",
                                    "source_run_id": source_run_id,
                                },
                                "access_guidance": {
                                    "source_run_id": source_run_id,
                                    "status": "login_verification_running",
                                },
                            },
                        },
                        "login-verification-started:" + payload["nonce"],
                        actor,
                    )
                    login_continuation = (
                        case_id,
                        source_run_id,
                        state["context"],
                        actor,
                    )
                    result_extra.update(
                        access_saved=True,
                        continued=False,
                        login_verification_started=True,
                    )
            elif action == "beescan_login":
                self.login(state, payload, actor)
            elif action == "beescan_authorization":
                if set(payload) != {
                    "case_id",
                    "revision",
                    "nonce",
                    "scope",
                    "authority",
                }:
                    raise ValueError("invalid_authorization")
                context = {
                    **state["context"],
                    **{key: text(payload[key], 2048) for key in ("scope", "authority")},
                }
                self.pending_logins.pop(case_id, None)
                for kind in ("bearer", "cookie"):
                    self.secrets.pop(context.pop(kind, None), None)
                self.append(state, "context", context, payload["nonce"], actor)
            elif action == "beescan_ask":
                expected = {"case_id", "revision", "nonce", "message"}
                if set(payload) not in (expected, expected | {"mode"}):
                    raise ValueError("invalid_ask")
                message = text(self.redact(text(payload["message"], 2048), actor), 2048)
                if "mode" in payload:
                    if (
                        type(payload["mode"]) is not str
                        or payload["mode"] not in PROFILES
                    ):
                        raise ValueError("unsupported_mode")
                    if payload["mode"] != state["context"].get("mode"):
                        if state["revision"] + 3 > 10000:
                            raise ValueError("conversation_record_limit")
                        context = {**state["context"], "mode": payload["mode"]}
                        self.append(state, "context", context, payload["nonce"], actor)
                self.ask(
                    state,
                    message,
                    payload["nonce"],
                    actor,
                    locale=locale,
                )
            elif action == "beescan_context":
                self.context(state, payload, actor)
            elif action == "beescan_session":
                self.session(state, payload, actor)
            elif action == "beescan_attachment_remove":
                if set(payload) != {
                    "case_id",
                    "revision",
                    "nonce",
                    "storage_run",
                } or not any(
                    item["storage_run"] == payload["storage_run"]
                    and not item.get("removed")
                    for item in state["attachments"]
                ):
                    raise ValueError("invalid_attachment_reference")
                self.append(
                    state,
                    "attachment_remove",
                    {"storage_run": payload["storage_run"]},
                    payload["nonce"],
                    actor,
                )
            elif action == "beescan_investigate":
                result_extra = (
                    self.investigate(state, payload, actor, locale=locale) or {}
                )
            else:
                raise ValueError("unsupported_conversation_action")
        if login_continuation is not None:
            from types import SimpleNamespace

            case_id, source_run_id, context, actor = login_continuation
            self.continue_login(
                SimpleNamespace(
                    conversation_binding=(case_id, context, actor),
                    run_id=source_run_id,
                )
            )
        if auto_title:
            self.host.auto_title(case_id, auto_title, actor)
        return {"case_id": case_id, "run_id": case_id, **result_extra}

    def context(self, state, payload, actor):
        if set(payload) != {"case_id", "revision", "nonce", "key", "value"}:
            raise ValueError("invalid_context")
        key, value = payload["key"], payload["value"]
        if (
            type(key) is not str
            or key not in _CONTEXT
            and key not in {"bearer", "cookie"}
        ):
            raise ValueError("invalid_context_key")
        context = deepcopy(state["context"])
        if value == "":
            reference = context.pop(key, None)
            if key in {"bearer", "cookie"}:
                self.secrets.pop(reference, None)
        else:
            if key in {"bearer", "cookie"}:
                raise ValueError("protected_secret_input_required")
            value = text(self.redact(text(value, 2048), actor), 2048)
            if key == "target":
                value = origin(value)
            if key == "mode" and value not in PROFILES:
                raise ValueError("unsupported_mode")
            if key == "profile":
                from beeagent_module.integrations.beescan.access_control import (
                    profiles,
                    select_administrative_profile,
                    select_profile,
                )

                settings = self.host.reload_settings()
                selector = (
                    select_administrative_profile
                    if "principals" not in profiles(settings).get(value, {})
                    and profiles(settings).get(value, {}).get("kind")
                    != "single_session"
                    else select_profile
                )
                selector(settings, value, actor, context.get("target"))
            context[key] = value
            if key == "target":
                settings = self.host.reload_settings()
                if "target_policy" in settings["beescan"]:
                    context["scope"] = state["case_id"]
                    context["authority"] = state["case_id"]
                else:
                    from beeagent_module.integrations.beescan.investigation import (
                        InvestigationPolicy,
                    )

                    policy = InvestigationPolicy.from_config(
                        settings["beescan"]["investigation"]["approval"]
                    )
                    context.pop("scope", None)
                    context.pop("authority", None)
                    try:
                        policy.authorize(value, at=datetime.now(UTC))
                    except ValueError, PermissionError:
                        pass
                    else:
                        context["scope"] = policy.transport.scope_id
                        context["authority"] = policy.transport.mission_id
        if key in {"target", "scope", "authority", "principal", "observation"}:
            self.pending_logins.pop(state["case_id"], None)
            for kind in ("bearer", "cookie"):
                self.secrets.pop(context.pop(kind, None), None)
        self.append(state, "context", context, payload["nonce"], actor)

    def login(self, state, payload, actor):
        from beeagent_module.integrations.beescan.login_bootstrap import execute_login

        execute_login(self, state, payload, actor)

    def session(self, state, payload, actor):
        if set(payload) != {"case_id", "revision", "nonce", "kind", "secret"}:
            raise ValueError("invalid_session")
        kind = payload["kind"]
        raw = payload["secret"]
        if type(raw) is not str or any(ord(c) < 32 or ord(c) > 126 for c in raw):
            raise ValueError("invalid_session_value")
        value = text(raw, 4096)
        if value != raw:
            raise ValueError("invalid_session_value")
        context = deepcopy(state["context"])
        if kind not in {"bearer", "cookie"} or not all(
            context.get(k) for k in ("target", "scope", "authority", "principal")
        ):
            raise PermissionError("session_context_required")
        if (
            any(ord(c) < 32 or ord(c) > 126 for c in value)
            or kind == "bearer"
            and " " in value
        ):
            raise ValueError("invalid_session_value")
        if kind == "cookie":
            pairs = value.split(";")
            names = []
            for pair in pairs:
                match = re.fullmatch(
                    r"\s*([A-Za-z0-9_-]{1,80})=([\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{1,2048})\s*",
                    pair,
                )
                if match is None:
                    raise ValueError("invalid_cookie")
                names.append(match[1])
            if len(set(names)) != len(names) or len(names) > 16:
                raise ValueError("duplicate_cookie")
        existing = context.get(kind)
        if (
            existing in self.secrets
            and self.secrets[existing]["expires"] > time.monotonic()
        ):
            raise PermissionError("duplicate_session_binding")
        for reference in list(self.secrets):
            if self.secrets[reference]["expires"] <= time.monotonic():
                self.secrets.pop(reference)
        if len(self.secrets) >= 128:
            raise PermissionError("session_capacity_exceeded")
        reference = secrets.token_hex(24)
        self.secrets[reference] = {
            "value": value,
            "kind": kind,
            "case_id": state["case_id"],
            "operator": actor["user_id"],
            "origin": context["target"],
            "context": digest(
                {
                    key: context[key]
                    for key in ("target", "scope", "authority", "principal", "profile")
                    if key in context
                }
            ),
            "expires": time.monotonic() + 600,
        }
        context[kind] = reference
        try:
            self.append(state, "context", context, payload["nonce"], actor)
        except BaseException:
            self.secrets.pop(reference, None)
            raise

    def access(self, state, payload, actor, *, locale=None):
        required = {
            "case_id",
            "revision",
            "nonce",
            "principal",
            "profile",
            "kind",
            "secret",
            "username",
            "password",
        }
        legacy = required - {"username", "password"}
        if set(payload) != required and set(payload) != legacy:
            raise ValueError("invalid_test_access")
        payload = {"username": "", "password": "", **payload}
        if payload["kind"] not in {"keep", "none", "bearer", "cookie", "credentials"}:
            raise ValueError("invalid_session_kind")
        old_context = state["context"]
        context = deepcopy(old_context)
        if not context.get("target"):
            raise PermissionError("target_context_required")
        for key in ("principal", "profile"):
            value = payload[key]
            if value:
                context[key] = text(self.redact(text(value, 2048), actor), 2048)
            else:
                context.pop(key, None)
        if payload["kind"] == "credentials" and payload["username"]:
            context["principal"] = payload["username"]
        if payload["kind"] in {"none", "bearer", "cookie"}:
            context.pop("access_method", None)
            context.pop("access_expires_at", None)
        from beeagent_module.integrations.beescan.access_control import profiles

        single_session = False
        if context.get("profile"):
            from beeagent_module.integrations.beescan.access_control import (
                select_administrative_profile,
                select_profile,
            )

            settings = self.host.reload_settings()
            metadata = profiles(settings).get(context["profile"], {})
            if (
                "principals" not in metadata
                and metadata.get("kind") != "single_session"
            ):
                profile = select_administrative_profile(
                    settings, context["profile"], actor, context["target"]
                )
            else:
                profile, _ = select_profile(
                    settings, context["profile"], actor, context["target"]
                )
            if (
                profile.get("kind") == "single_session"
                and context.get("principal") != profile["principal_id"]
            ):
                raise PermissionError("single_session_principal_mismatch")
            single_session = metadata.get("kind") == "single_session"
        if (
            payload["kind"] not in {"none", "credentials"}
            and context.get("profile")
            and not single_session
        ):
            raise PermissionError("ambiguous_test_access")
        if payload["kind"] == "none" and payload["secret"]:
            raise ValueError("session_kind_required")
        if payload["kind"] == "keep":
            if payload["secret"] or payload["username"] or payload["password"]:
                raise ValueError("invalid_test_access")
            if not any(
                self.session_available(old_context.get(kind))
                for kind in ("bearer", "cookie")
            ):
                raise PermissionError("test_access_session_unavailable")
            if any(
                context.get(key) != old_context.get(key)
                for key in ("principal", "profile")
            ):
                raise PermissionError("test_access_reauthentication_required")
        else:
            for key in ("bearer", "cookie"):
                context.pop(key, None)
        state["context"] = context
        try:
            if payload["kind"] == "keep":
                self.append(state, "context", context, payload["nonce"], actor)
            elif payload["kind"] == "credentials":
                username, password = payload["username"], payload["password"]
                existing = self.pending_logins.get(state["case_id"])
                reuse_password = not password
                if (
                    not password
                    and existing
                    and existing.get("operator") == actor["user_id"]
                    and existing.get("run_id") is None
                    and existing.get("expires", 0) > time.monotonic()
                    and existing.get("context_revision") == state["context_revision"]
                    and existing.get("principal") == username
                    and existing.get("context")
                    == tuple(
                        context.get(key) for key in ("target", "scope", "authority")
                    )
                ):
                    password = existing["credentials"][1]
                if (
                    type(username) is not str
                    or type(password) is not str
                    or not 1 <= len(username) <= 128
                    or not 1 <= len(password) <= 256
                    or any(
                        ord(char) < 33 or ord(char) > 126
                        for char in username + password
                    )
                    or payload["secret"]
                ):
                    raise ValueError("invalid_login_credentials")
                context["access_method"] = "credentials"
                if not reuse_password:
                    context["access_expires_at"] = (
                        datetime.now(UTC) + timedelta(seconds=300)
                    ).isoformat()
                if reuse_password and existing is None:
                    raise PermissionError("login_credentials_unavailable")
                self.append(state, "context", context, payload["nonce"], actor)
                self.pending_logins[state["case_id"]] = {
                    "operator": actor["user_id"],
                    "context": tuple(
                        context[key] for key in ("target", "scope", "authority")
                    ),
                    "credentials": (username, password),
                    "principal": username,
                    "expires": existing["expires"]
                    if reuse_password and existing is not None
                    else time.monotonic() + 300,
                    "run_id": None,
                    "context_revision": state["context_revision"],
                    "token": secrets.token_hex(16),
                    "locale": locale if locale in {"en", "ru"} else None,
                }
            elif payload["kind"] != "none":
                self.session(
                    state,
                    {
                        key: payload[key]
                        for key in ("case_id", "revision", "nonce", "kind", "secret")
                    },
                    actor,
                )
            else:
                self.append(state, "context", context, payload["nonce"], actor)
        except BaseException:
            state["context"] = old_context
            raise
        if payload["kind"] != "credentials":
            self.pending_logins.pop(state["case_id"], None)
        if payload["kind"] != "keep":
            for key in ("bearer", "cookie"):
                self.secrets.pop(old_context.get(key), None)

    def send(self, state, payload, actor, *, locale=None, accepted=False):
        expected = {"case_id", "revision", "nonce", "message", "mode"}
        if accepted:
            expected.add("source_message_id")
        if set(payload) != expected or payload["mode"] not in PROFILES:
            raise ValueError("invalid_conversation_send")
        message = text(payload["message"], 2048)
        message = text(self.redact(message, actor), 2048)
        if state["revision"] + 4 > 10000:
            raise ValueError("conversation_record_limit")
        if not accepted and payload["mode"] != state["context"].get("mode"):
            binding = self.pending_logins.get(state["case_id"])

            if binding and binding.get("run_id") is None:
                if (
                    binding.get("context_revision") != state["context_revision"]
                    or binding["operator"] != actor["user_id"]
                    or binding["context"]
                    != tuple(
                        state["context"].get(key)
                        for key in ("target", "scope", "authority")
                    )
                ):
                    self.pending_logins.pop(state["case_id"], None)
                    raise PermissionError("login_context_changed")

            self.append(
                state,
                "context",
                {**state["context"], "mode": payload["mode"]},
                payload["nonce"],
                actor,
            )

            if binding and self.pending_logins.get(state["case_id"]) is binding:
                binding["context_revision"] = state["context_revision"]
        context = state["context"]
        ru = (
            locale == "ru"
            if locale in {"en", "ru"}
            else bool(re.search("[А-Яа-яЁё]", message))
        )
        if not accepted:
            message_id = secrets.token_hex(16)
            record = {
                "id": message_id,
                "sender": "operator",
                "text": message,
                "timestamp": datetime.now(UTC).isoformat(),
                "type": "investigation_request",
                "trust": "untrusted_operator_note",
                "source": None,
            }
            self.append(
                state,
                "message",
                record,
                payload["nonce"],
                actor,
            )
            deferred = {
                **payload,
                "message": message,
                "source_message_id": message_id,
            }
            token = secrets.token_hex(16)
            self.pending_sends[state["case_id"]] = {
                "operator": actor["user_id"],
                "token": token,
            }
            try:
                future = self.host.executor.submit(
                    self._complete_send,
                    state["case_id"],
                    deferred,
                    dict(actor),
                    locale,
                    token,
                )
                pending = self.pending_sends.get(state["case_id"])
                if pending and pending["token"] == token:
                    pending["future"] = future
            except BaseException:
                pending = self.pending_sends.get(state["case_id"])
                if pending and pending["token"] == token:
                    self.pending_sends.pop(state["case_id"], None)
                raise
            return {"accepted_message": message}
        if state["runs"] and _SAVED_RESULTS_QUESTION.search(message):
            self.ask(
                state,
                message,
                payload["nonce"],
                actor,
                locale=locale,
                append_operator=False,
            )
            return
        if _EVIDENCE_REVIEW.search(message):
            self.review_evidence(state, message, payload["nonce"], actor, locale=locale)
            return
        runs = []
        for run in state["runs"][-3:]:
            if run["run_id"] in self.running:
                runs.append({"status": "RUNNING"})
                continue
            try:
                status = self.host.inspect(run["run_id"], actor)["status"]
                runs.append({"status": status})
            except OSError, ValueError, RuntimeError, KeyError, TypeError:
                runs.append({"status": "unavailable"})
        history = [
            self.redact(item["text"], actor)[:1000]
            for item in state["messages"]
            if item.get("sender") == "operator"
            and item.get("id") != payload["source_message_id"]
        ][-4:]
        intent = None
        intent_diagnostic = {
            "category": "runtime_dependency_unavailable",
            "reason_code": "runtime_dependency_unavailable",
            "http_status": None,
        }
        try:
            from beeagent_module.integrations.beescan.investigation import (
                _ai,
                _prompt,
            )

            ai_parameters = inspect.signature(_ai).parameters
            ai_supports_diagnostics = "diagnostic_sink" in ai_parameters or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in ai_parameters.values()
            )

            settings = self.host.reload_settings()
            facts = {
                "message": message,
                "target_saved": bool(context.get("target")),
                "scope_present": bool(context.get("scope")),
                "authority_present": bool(context.get("authority")),
                "runs": runs,
                "recent_operator_messages": history,
            }
            while True:
                try:
                    _prompt(settings, "conversation_intent", facts)
                    break
                except ValueError as error:
                    if str(error) != "investigation_ai_input_limit":
                        raise
                    if history:
                        history.pop(0)
                        facts["recent_operator_messages"] = history
                        continue
                    intent_diagnostic.update(
                        category="prompt_validation_failure",
                        reason_code="current_message_exceeds_prompt_budget",
                    )
                    break
            if intent_diagnostic.get("reason_code") != (
                "current_message_exceeds_prompt_budget"
            ):
                result = _ai(
                    settings,
                    "conversation_intent",
                    facts,
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["intent"],
                        "properties": {
                            "intent": {
                                "type": "string",
                                "enum": [
                                    "Ask",
                                    "Investigate",
                                    "Ambiguous/Unsupported",
                                ],
                            }
                        },
                    },
                    self.host.logger,
                    **(
                        {"diagnostic_sink": intent_diagnostic}
                        if ai_supports_diagnostics
                        else {}
                    ),
                )
                if (
                    type(result) is dict
                    and set(result) == {"intent"}
                    and type(result["intent"]) is str
                    and result["intent"]
                    in {"Ask", "Investigate", "Ambiguous/Unsupported"}
                ):
                    intent = result["intent"]
                else:
                    intent_diagnostic.update(
                        category="invalid_json_schema", reason_code="schema_rejected"
                    )
        except ImportError:
            intent_diagnostic.update(
                category="runtime_dependency_unavailable",
                reason_code="runtime_dependency_unavailable",
            )
        except TimeoutError:
            intent_diagnostic.update(category="timeout", reason_code="provider_timeout")
        except OSError:
            intent_diagnostic.update(
                category="http_transport_failure", reason_code="connection_error"
            )
        except RuntimeError, ValueError:
            if intent_diagnostic.get("category") not in {
                "missing_ai_credential",
                "invalid_profile",
                "runtime_dependency_unavailable",
                "prompt_validation_failure",
                "http_transport_failure",
                "provider_refusal",
                "invalid_json_schema",
                "output_limit",
                "timeout",
            }:
                intent_diagnostic.update(
                    category="invalid_json_schema", reason_code="invalid_response"
                )
        if intent == "Ask":
            self.ask(
                state,
                message,
                payload["nonce"],
                actor,
                locale=locale,
                append_operator=False,
            )
            return
        if intent != "Investigate":
            if intent is None:
                diagnostic = intent_diagnostic
                category = diagnostic.get("category", "invalid_json_schema")
                reason_code = diagnostic.get("reason_code", "invalid_response")
                detail = f"{category} / {reason_code}"
                status = diagnostic.get("http_status")
                if type(status) is int:
                    detail += f" (HTTP {status})"
                guidance = (
                    f"Классификация недоступна ({detail}). Сообщение сохранено; исследование не запущено. Проверьте настройки и повторите отправку только после проверки истории."
                    if ru
                    else f"Intent classification is unavailable ({detail}). Your message was saved; no investigation was started. Check settings and review history before sending again."
                )
            else:
                guidance = (
                    "Уточните, требуется ли исследование цели."
                    if ru
                    else "Please clarify whether to investigate the Target."
                )
            self.append(
                state,
                "message",
                {
                    "id": secrets.token_hex(16),
                    "sender": "host",
                    "text": guidance,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "type": "refused",
                    "source": payload.get("source_message_id")
                    if intent is None
                    else None,
                    "diagnostic": {
                        "intent_classification": {
                            "category": intent_diagnostic.get(
                                "category", "unavailable"
                            ),
                            "reason_code": intent_diagnostic.get(
                                "reason_code", "invalid_response"
                            ),
                            "http_status": (
                                intent_diagnostic.get("http_status")
                                if type(intent_diagnostic.get("http_status")) is int
                                else None
                            ),
                        }
                    },
                },
                payload["nonce"],
                actor,
            )
            return
        context = state["context"]
        guidance = None
        reason_code = None
        dispatch_attempted = False
        created_run = None
        if not context.get("target"):
            reason_code = "target_required"
            guidance = (
                "Укажите URL, чтобы привязать задачу к цели."
                if ru
                else "Add the URL to identify the target for this task."
            )
        elif not all(context.get(key) for key in ("scope", "authority")):
            reason_code = "approved_context_required"
            guidance = (
                (
                    "Требуется разрешение текущей политики хоста: "
                    "+ → Разрешение на тестирование."
                )
                if ru
                else (
                    "Current host-policy authorization is "
                    "required: + → Testing authorization."
                )
            )
        else:
            if any(
                key in context and not self.session_available(context[key])
                for key in ("bearer", "cookie")
            ):
                reason_code = "session_expired"
                guidance = (
                    "Введите тестовую сессию повторно: + → Учётные данные / Доступ."
                    if ru
                    else "Re-enter the test session using + → Credentials / Access."
                )
        if guidance is None:
            dispatch_attempted = True
            investigation_stage = {"value": "investigation_validation"}
            try:
                self.investigate(
                    state,
                    {
                        key: payload[key]
                        for key in ("case_id", "revision", "nonce", "mode")
                    }
                    | {"task": message},
                    actor,
                    conversational=True,
                    locale=locale,
                    stage_callback=lambda value: investigation_stage.update(
                        value=value
                    ),
                )
                pending = self.pending_sends.get(state["case_id"])
                if pending and pending.get("operator") == actor["user_id"]:
                    current = self.read(state["case_id"], actor)
                    if current["runs"]:
                        pending["run_id"] = current["runs"][-1]["run_id"]
                return
            except (PermissionError, ValueError, RuntimeError) as failure:
                try:
                    candidate = self.host._run_id(
                        actor, self.verify_nonce(payload, actor)
                    )
                    binding = _read_owned(
                        self.host.storage, self.host.reload_settings(), candidate, actor
                    )
                    if binding.get("parent_case_id") == state["case_id"]:
                        created_run = candidate
                except OSError, PermissionError, ValueError, RuntimeError:
                    pass
                allowed_reasons = {
                    "invalid_task_schema",
                    "invalid_conversation_text",
                    "conversation_investigation_active",
                    "approved_context_required",
                    "context_authority_changed",
                    "web_auth_required",
                    "web_principal_required",
                    "web_principal_changed",
                    "beescan_scope_required",
                    "beescan_execution_required",
                    "web_investigation_not_approved",
                    "investigation_not_approved",
                    "authorization_refused",
                    "target_not_approved",
                    "target_excluded",
                    "internal_destination_denied",
                    "dns_unverified",
                    "dns_resolution_timeout",
                    "dns_changed",
                    "test_principal_selection_required",
                    "approved_test_access_unavailable",
                    "session_capability_unavailable",
                    "test_profile_requires_standard_mode",
                    "web_dast_profile_unsupported",
                    "active_dast_not_approved",
                    "web_execution_unavailable",
                }
                reason_code = (
                    str(failure)
                    if str(failure) in allowed_reasons
                    else "unclassified_failure"
                )
                if investigation_stage["value"] not in {
                    "investigation_validation",
                    "authorization_validation",
                    "child_payload_preparation",
                    "host_start",
                    "case_run_append",
                }:
                    investigation_stage["value"] = "investigation_validation"
                self.host.logger.warning(
                    "Conversation investigation refused: stage=%s exception_class=%s reason_code=%s",
                    investigation_stage["value"],
                    type(failure).__name__,
                    reason_code,
                )
                if str(failure) in {
                    "internal_destination_denied",
                    "target_excluded",
                    "target_not_approved",
                }:
                    guidance = (
                        (
                            "Цель сохранена как данные, но HTTP-проверка "
                            "запрещена текущей политикой хоста."
                        )
                        if ru
                        else (
                            "Target is saved as data, but HTTP investigation "
                            "is prohibited by current host policy."
                        )
                    )
                elif str(failure) in {
                    "test_principal_selection_required",
                    "approved_test_access_unavailable",
                }:
                    guidance = (
                        "Задача сохранена. Для проверки доступа добавьте "
                        "Test access: + → Тестовый доступ."
                        if ru
                        else (
                            "The task is saved. Add Test access to verify "
                            "access: + → Test access."
                        )
                    )
                else:
                    guidance = investigation_guidance(reason_code, ru)
        validation_reasons = {"invalid_task_schema", "invalid_conversation_text"}
        context_reasons = {
            "target_required",
            "approved_context_required",
            "session_expired",
        }
        capability_reasons = {
            "test_principal_selection_required",
            "approved_test_access_unavailable",
            "session_capability_unavailable",
            "web_dast_profile_unsupported",
            "active_dast_not_approved",
        }
        if reason_code in validation_reasons:
            stage = "validation"
        elif reason_code in context_reasons:
            stage = "context"
        elif reason_code in capability_reasons:
            stage = "eligibility"
        elif reason_code in {"web_execution_unavailable", "unclassified_failure"}:
            stage = "dispatch"
        elif reason_code == "conversation_investigation_active":
            stage = "concurrency"
        else:
            stage = "authorization"
        next_action = {
            "target_required": "add_target",
            "approved_context_required": "provide_authorization",
            "session_expired": "renew_test_access",
            "test_principal_selection_required": "select_test_profile",
            "approved_test_access_unavailable": "configure_approved_test_access",
            "conversation_investigation_active": "wait_for_current_run",
            "invalid_task_schema": "correct_task_format",
            "context_authority_changed": "save_target_again",
            "authorization_refused": "renew_authorization",
            "beescan_execution_required": "request_execution_permission",
            "dns_unverified": "check_dns",
        }.get(reason_code or "", "review_reason")
        diagnostic = {
            "stage": stage,
            "reason_code": reason_code,
            "capability": (
                "verification" if reason_code in capability_reasons else "investigation"
            ),
            "execution_started": (
                None if dispatch_attempted and stage != "validation" else False
            ),
            "run_id": created_run,
            "next_action": next_action,
        }
        guidance = f"{guidance} ({reason_code})"
        self.append(
            state,
            "message",
            {
                "id": secrets.token_hex(16),
                "sender": "host",
                "text": guidance,
                "timestamp": datetime.now(UTC).isoformat(),
                "type": "refused",
                "source": None,
                "diagnostic": diagnostic,
            },
            payload["nonce"],
            actor,
        )

    def _complete_send(self, case_id, payload, actor, locale, token):
        stage = "lock"
        try:
            with self.lock(case_id, actor, wait=True):
                stage = "read"
                state = self.read(case_id, actor)
                if self.host.case_metadata(case_id, actor).get("archived"):
                    return
                stage = "send"
                self.send(state, payload, actor, locale=locale, accepted=True)
        except (OSError, PermissionError, RuntimeError, ValueError) as failure:
            self.host.logger.warning(
                "Conversation send continuation unavailable: stage=%s error_type=%s",
                stage,
                type(failure).__name__,
            )
        finally:
            pending = self.pending_sends.get(case_id)
            if pending and pending["token"] == token:
                self.pending_sends.pop(case_id, None)

    def investigate(
        self,
        state,
        payload,
        actor,
        *,
        conversational=False,
        stage_callback=None,
        locale=None,
    ):
        def stage(value):
            if stage_callback is not None:
                stage_callback(value)

        stage("investigation_validation")
        expected = {"case_id", "revision", "nonce", "mode"}
        resume_case_id = None
        if "source_run_id" in payload and not conversational:
            expected.update({"source_run_id", "task"})
        elif "source_message_id" in payload and not conversational:
            expected.add("source_message_id")
        else:
            expected.add("task")
        if not conversational:
            expected.add("confirmation")
        if (
            set(payload) != expected
            or not conversational
            and payload.get("confirmation") != "INVESTIGATE"
        ):
            raise PermissionError("explicit_investigation_required")
        if "source_run_id" in payload:
            view = self.view(state["case_id"], actor)
            retry_action = next(
                (
                    item
                    for item in view["retry_actions"]
                    if item["source_run_id"] == payload["source_run_id"]
                    and item["task"] == payload["task"]
                ),
                None,
            )
            if retry_action is None:
                raise PermissionError("investigation_action_source_changed")
            resume_case_id = retry_action["case_id"]
        source_message = None
        if "source_message_id" in payload:
            source_message = next(
                (
                    item
                    for item in state["messages"]
                    if item.get("id") == payload["source_message_id"]
                    and item.get("sender") == "operator"
                    and item.get("type") == "investigation_request"
                ),
                None,
            )
            if type(payload["source_message_id"]) is not str or source_message is None:
                raise PermissionError("investigation_action_source_changed")
        stage("authorization_validation")
        settings = self.host.reload_settings()
        principal(settings, actor, execute=True)
        if type(payload["mode"]) is not str or payload["mode"] not in PROFILES:
            raise ValueError("unsupported_mode")
        if payload["mode"] != state["context"].get("mode"):
            binding = self.pending_logins.get(state["case_id"])
            if binding and binding.get("run_id") is None:
                if (
                    binding.get("context_revision") != state["context_revision"]
                    or binding["operator"] != actor["user_id"]
                    or binding["context"]
                    != tuple(
                        state["context"].get(key)
                        for key in ("target", "scope", "authority")
                    )
                ):
                    self.pending_logins.pop(state["case_id"], None)
                    raise PermissionError("login_context_changed")
            self.append(
                state,
                "context",
                {**state["context"], "mode": payload["mode"]},
                payload["nonce"],
                actor,
            )
            if binding and self.pending_logins.get(state["case_id"]) is binding:
                binding["context_revision"] = state["context_revision"]
        raw_task = source_message["text"] if source_message else payload["task"]
        continue_existing = (
            conversational
            and re.fullmatch(
                r"(?:continue(?: the investigation)?|продолжи(?: исследование)?|продолжить исследование)[.!]?",
                raw_task.strip(),
                re.IGNORECASE,
            )
            is not None
        )
        if continue_existing:
            resume_case_id = state["case_id"]
            source_message = next(
                (
                    item
                    for item in reversed(state["messages"])
                    if item.get("sender") == "operator"
                    and item.get("type") == "investigation_request"
                ),
                None,
            )
            if source_message is not None:
                raw_task = source_message["text"]
            else:
                previous_run = next(
                    reversed(
                        [
                            item
                            for item in state["runs"]
                            if type(item.get("run_id")) is str
                        ]
                    ),
                    None,
                )
                previous_task = (
                    self.host.inspect(previous_run["run_id"], actor)
                    .get("intake", {})
                    .get("task")
                    if previous_run is not None
                    else None
                )
                if type(previous_task) is not str or not previous_task:
                    raise PermissionError("continuation_source_unavailable")
                raw_task = previous_task
        task = text(
            self.redact(
                text(
                    raw_task,
                    settings["beescan"]["investigation"]["task_chars_max"],
                ),
                actor,
            ),
            settings["beescan"]["investigation"]["task_chars_max"],
        )
        for run in state["runs"]:
            if run["run_id"] in self.running:
                raise PermissionError("conversation_investigation_active")
            try:
                if self.host.inspect(run["run_id"], actor)["status"] in {
                    "QUEUED",
                    "RUNNING",
                }:
                    raise PermissionError("conversation_investigation_active")
            except FileNotFoundError:
                pass
        context = state["context"]
        if not all(context.get(k) for k in ("target", "scope", "authority")):
            raise PermissionError("approved_context_required")
        from beeagent_module.integrations.beescan.investigation import (
            InvestigationPolicy,
        )
        from beeagent_module.integrations.beescan.policy import web_execution_policy

        policy = (
            web_execution_policy(settings, context["target"], state["case_id"])
            if "target_policy" in settings["beescan"]
            else InvestigationPolicy.from_config(
                settings["beescan"]["investigation"]["approval"]
            )
        )
        policy.authorize(context["target"], at=datetime.now(UTC))
        if (
            context["scope"] != policy.transport.scope_id
            or context["authority"] != policy.transport.mission_id
        ):
            raise PermissionError("context_authority_changed")
        sessions = [key for key in ("bearer", "cookie") if key in context]
        if sessions:
            from beeagent_module.integrations.beescan.access_control import profiles
            from beeagent_module.integrations.beescan.dast import is_dast_task

            single_session = (
                bool(context.get("profile"))
                and profiles(settings).get(context["profile"], {}).get("kind")
                == "single_session"
            )
            if (
                len(sessions) != 1
                or (context.get("profile") and not single_session)
                or is_dast_task(task)
            ):
                raise PermissionError("session_capability_unavailable")
            self.credential(state["case_id"], context, actor, policy.transport)

        stage("child_payload_preparation")
        child_payload = {
            "target": context["target"],
            "task": (
                task.replace("\n", " ").replace("\t", " ") if conversational else task
            ),
            "mode": payload["mode"],
            "nonce": self.verify_nonce(payload, actor),
        }
        if context.get("profile"):
            child_payload["test_profile_id"] = context["profile"]
        if not conversational and source_message is None:
            self.append(
                state,
                "message",
                {
                    "id": secrets.token_hex(16),
                    "sender": "operator",
                    "text": task,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "type": "investigation_request",
                    "trust": "untrusted_operator_note",
                    "source": payload.get("source_run_id"),
                },
                payload["nonce"],
                actor,
            )
        planned_id = self.host._run_id(actor, child_payload["nonce"])
        login_binding = self.pending_logins.get(state["case_id"])

        if login_binding and login_binding["run_id"] is None:
            if (
                login_binding.get("context_revision") != state["context_revision"]
                or login_binding["operator"] != actor["user_id"]
                or login_binding["context"]
                != tuple(context.get(key) for key in ("target", "scope", "authority"))
                or login_binding["expires"] <= time.monotonic()
            ):
                self.pending_logins.pop(state["case_id"], None)
                raise PermissionError("login_context_changed")

            login_binding["run_id"] = planned_id
        attachments = deepcopy(
            [item for item in state["attachments"] if not item.get("removed")]
        )
        self.pending[planned_id] = (
            state["case_id"],
            deepcopy(context),
            dict(actor),
            attachments,
            locale if locale in {"en", "ru"} else None,
        )
        try:
            stage("host_start")
            start_action = "beescan_start"
            if resume_case_id is not None:
                child_payload["case_id"] = resume_case_id
                start_action = "beescan_resume"
            result = self.host.start(start_action, child_payload, actor)
            if result.get("status") not in {"QUEUED", "REFUSED"}:
                self.pending.pop(planned_id, None)
                raise RuntimeError("web_execution_unavailable")
            if result["status"] == "REFUSED":
                self.pending.pop(planned_id, None)
                if login_binding and login_binding.get("run_id") == planned_id:
                    login_binding["run_id"] = None
        except BaseException:
            self.pending.pop(planned_id, None)
            if login_binding and login_binding.get("run_id") == planned_id:
                login_binding["run_id"] = None
            raise
        stage("case_run_append")
        self.append(
            state,
            "run",
            {
                "run_id": planned_id,
                "context_revision": state["context_revision"],
                "context": deepcopy(context),
                "attachments": attachments,
                "authority_sha256": digest(settings["beescan"]),
            },
            payload["nonce"],
            actor,
        )
        refusal = result.get("reason")
        if result.get("status") == "REFUSED" and refusal in (
            _VERIFICATION_PROFILE_MESSAGES
        ):
            ru = locale == "ru" or (
                locale not in {"en", "ru"} and bool(re.search(r"[А-Яа-яЁё]", task))
            )
            self.append(
                state,
                "message",
                {
                    "id": secrets.token_hex(16),
                    "sender": "host",
                    "text": _VERIFICATION_PROFILE_MESSAGES[refusal][0 if ru else 1],
                    "timestamp": datetime.now(UTC).isoformat(),
                    "type": "refused",
                    "source": planned_id,
                    "diagnostic": {"reason_code": refusal},
                },
                self.nonce(actor, state["case_id"], state["revision"]),
                actor,
            )
        return result

    def view(
        self,
        case_id,
        actor,
        *,
        offset=None,
        run_offset=None,
        listing=False,
        graph_fingerprint=False,
    ):
        from beeagent_module.integrations.beescan.executions import records_for_run

        state = self.read(case_id, actor)
        if run_offset is None:
            run_offset = max(0, (len(state["runs"]) - 1) // 25 * 25)
        if type(run_offset) is not int or not 0 <= run_offset <= len(state["runs"]):
            raise ValueError("invalid_run_page")
        metadata = self.host.case_metadata(case_id, actor)
        status = "READY"
        pending_send = self.pending_sends.get(case_id)
        pending_future = (
            pending_send.get("future") if pending_send is not None else None
        )
        pending_done = getattr(pending_future, "done", None)
        pending_send_active = pending_send is not None and not (
            callable(pending_done) and pending_done()
        )
        processing = (
            pending_send is not None
            and pending_send_active
            and pending_send.get("operator") == actor["user_id"]
        )
        if processing:
            status = "RUNNING"
        run_views = {}
        graph_sources_verified = True
        if state["runs"]:
            try:
                last_id = state["runs"][-1]["run_id"]
                last_view = self.host.inspect(last_id, actor)
                status = last_view["status"]
                if last_view.get("run_id") == last_id:
                    run_views[last_id] = last_view
            except FileNotFoundError:
                status = "ERROR"
                graph_sources_verified = False
            last_run_id = state["runs"][-1]["run_id"]
            if last_run_id in self.running:
                processing = True
                if status in {"QUEUED", "RUNNING"}:
                    status = "RUNNING"
            if (
                status not in {"QUEUED", "RUNNING"}
                and last_run_id not in self.running
                and not (
                    pending_send_active
                    and pending_send is not None
                    and pending_send.get("operator") == actor["user_id"]
                    and pending_send.get("run_id") != last_run_id
                )
            ):
                processing = False
        login = self.pending_logins.get(case_id)
        if not processing and login and login.get("operator") == actor["user_id"]:
            processing = login.get("continuation_active") is True
            if not processing and isinstance(login.get("run_id"), str):
                try:
                    login_run = self.host.inspect(login["run_id"], actor)
                except OSError, ValueError, RuntimeError, KeyError, TypeError:
                    login_run = None
                processing = bool(
                    login_run and login_run.get("status") in {"QUEUED", "RUNNING"}
                )
            if processing:
                status = "RUNNING"
        summary = {"runs": [], "completed": 0, "active": 0, "findings": []}
        timeline = []
        execution_views = {}
        for run in state["runs"][-25:]:
            try:
                child = run_views.get(run["run_id"])
                if child is None:
                    child = self.host.inspect(run["run_id"], actor, latest=False)
            except OSError, ValueError, RuntimeError, KeyError, TypeError:
                graph_sources_verified = False
                continue
            run_views[run["run_id"]] = child
            if not listing:
                try:
                    run_executions = records_for_run(self.host, case_id, run, actor)
                    execution_views[run["run_id"]] = run_executions
                except OSError, ValueError:
                    graph_sources_verified = False
            active = child["status"] in {"RUNNING", "QUEUED"}
            summary["active"] += int(active)
            summary["completed"] += int(not active)
            item = {
                "run_id": run["run_id"],
                "status": "RUNNING" if active else child["status"],
                "authenticated": child.get("evidence_authenticated") is True,
            }
            if item["authenticated"]:
                for finding in child.get("findings", []):
                    if (
                        type(finding.get("finding_id")) is not str
                        or type(finding.get("title")) is not str
                    ):
                        continue
                    if len(summary["findings"]) < 16 and not any(
                        entry["finding_id"] == finding["finding_id"]
                        for entry in summary["findings"]
                    ):
                        summary["findings"].append(
                            {
                                **finding,
                                "run_id": run["run_id"],
                                "review_disposition": child.get(
                                    "finding_reviews", {}
                                ).get(finding["finding_id"], "candidate"),
                            }
                        )
                item["requests"] = child.get("request_count")
                item["request_count_exact"] = child.get("request_count_exact") is True
                item["elapsed_seconds"] = child.get("metrics", {}).get(
                    "elapsed_seconds"
                )
                item["report_readiness"] = child.get("report_readiness", "unavailable")
                item["findings"] = len(child.get("findings", []))
                coverage_summary = child.get("coverage_summary")
                if type(coverage_summary) is dict:
                    item["coverage_summary"] = coverage_summary
                item["candidates"] = sum(
                    finding.get("status") == "candidate"
                    for finding in child.get("findings", [])
                )
            summary["runs"].append(item)
        if len(summary["runs"]) == len(state["runs"]):
            summary["findings_complete"] = len(summary["findings"]) < 16 and all(
                item["authenticated"] for item in summary["runs"]
            )
            if len(execution_views) == len(state["runs"]) and all(
                execution_views.values()
            ):
                stages = [
                    item
                    for executions in execution_views.values()
                    for item in executions
                    if item["kind"] in {"discovery", "verification"}
                ]
                summary["execution_count"] = len(stages)
                summary["execution_errors"] = sum(
                    item["status"] in {"ERROR", "TIMEOUT", "REFUSED"}
                    for item in stages
                    if item["kind"]
                    in {"discovery", "verification", "investigation", "finalization"}
                )
            exact_request_counts = [
                item["requests"]
                for item in summary["runs"]
                if item.get("request_count_exact") is True
                and type(item.get("requests")) is int
                and item["requests"] >= 0
            ]
            incomplete_request_counts = [
                item["requests"]
                for item in summary["runs"]
                if item.get("request_count_exact") is not True
                and type(item.get("requests")) is int
                and item["requests"] >= 0
            ]
            incomplete_runs = [
                item
                for item in summary["runs"]
                if item.get("request_count_exact") is not True
            ]
            summary["request_count"] = sum(exact_request_counts)
            summary["request_count_confirmed"] = sum(exact_request_counts)
            summary["request_count_exact"] = not incomplete_request_counts and len(
                exact_request_counts
            ) == len(summary["runs"])
            summary["request_count_incomplete"] = sum(incomplete_request_counts)
            summary["request_count_incomplete_exact"] = len(
                incomplete_request_counts
            ) == len(incomplete_runs)
        if listing:
            return {
                "case_id": case_id,
                "run_id": case_id,
                "conversation": True,
                "revision": state["revision"],
                "context": state["context"],
                "summary": summary,
                "status": status,
                "processing": processing,
                "findings": [],
                "archived": metadata.get("archived", False),
                "display_title": self.redact(metadata["title"], actor)
                if metadata.get("title")
                else "Noname",
            }
        from beeagent_module.integrations.beescan.progress import conversation_run

        records = state["sequence"]
        run_records = {
            item["data"]["run_id"]: item for item in records if item["kind"] == "run"
        }
        continuation_records = {}
        for item in records:
            data = item["data"]
            diagnostic = data.get("diagnostic")
            outcome = (
                diagnostic.get("login_outcome") if type(diagnostic) is dict else None
            )
            paired = data.get("type") == "continuation" or (
                data.get("type") == "login_outcome"
                and type(outcome) is dict
                and outcome.get("status")
                in {"login_verification_running", "login_confirmed_continuing"}
            )
            if (
                item["kind"] == "message"
                and paired
                and type(data.get("source")) is str
                and data["source"] in run_records
            ):
                continuation_records.setdefault(data["source"], []).append(item)
        groups = []
        paired_records = {
            id(item) for items in continuation_records.values() for item in items
        }
        for item in records:
            data = item["data"]
            if item["kind"] == "run":
                run_id = data["run_id"]
                notifications = continuation_records.get(run_id, [])
                groups.append(notifications + [item])
            elif id(item) not in paired_records:
                groups.append([item])
        publication_recovery = None
        if state["runs"]:
            latest_run_id = state["runs"][-1]["run_id"]
            latest_run_view = run_views.get(latest_run_id)
            terminal_message_published = any(
                item.get("source") == latest_run_id
                and item.get("type") in {"investigation", "refused"}
                for item in state["messages"]
            )
            if (
                latest_run_view is not None
                and latest_run_view.get("status") not in {"QUEUED", "RUNNING"}
                and latest_run_view.get("evidence_authenticated") is True
                and latest_run_id not in self.running
                and latest_run_id not in self.pending
                and digest("completion:" + latest_run_id) not in state["nonces"]
                and not terminal_message_published
            ):
                publication_recovery = {
                    "kind": "message",
                    "timestamp": run_records[latest_run_id]["timestamp"],
                    "data": {
                        "id": "publication-retry-" + digest(latest_run_id)[:32],
                        "sender": "host",
                        "text": "",
                        "timestamp": run_records[latest_run_id]["timestamp"],
                        "type": "publication_error",
                        "source": latest_run_id,
                        "actions": (
                            [
                                {
                                    "action_id": "beescan_publish_retry",
                                    "label": "Retry result publication",
                                    "disabled": False,
                                    "args": {
                                        "case_id": case_id,
                                        "run_id": latest_run_id,
                                    },
                                    "fields": [],
                                    "canvas_safe": True,
                                }
                            ]
                            if actor["role"] in {"operator", "admin"}
                            else []
                        ),
                    },
                }
                groups.append([publication_recovery])
        pages = []
        page = []
        for group in groups:
            if page and len(page) + len(group) > 8:
                pages.append(page)
                page = []
            page.extend(group)
        if page or not pages:
            pages.append(page)
        message_count = len(records) + (1 if publication_recovery else 0)
        if offset is not None and (
            type(offset) is not int or not 0 <= offset <= message_count
        ):
            raise ValueError("invalid_message_page")
        page_number = len(pages) - 1 if offset is None else offset // 8
        if page_number >= len(pages):
            raise ValueError("invalid_message_page")
        offset = page_number * 8
        page_records = pages[page_number]
        messages = []
        for record in page_records:
            item = record["data"]
            child_id = (
                item["run_id"]
                if record["kind"] == "run"
                else item.get("source")
                if item.get("type") == "investigation"
                else None
            )
            child = None
            if child_id:
                child = run_views.get(child_id)
                if child is None:
                    child = self.host.inspect(child_id, actor, latest=False)
                    run_views[child_id] = child
            if record["kind"] == "run":
                message = {
                    "id": "run-" + item["run_id"],
                    "sender": "host",
                    "text": "",
                    "timestamp": record["timestamp"],
                    "type": "run",
                    "source": item["run_id"],
                }
                try:
                    if child_id not in execution_views:
                        execution_views[child_id] = records_for_run(
                            self.host, case_id, item, actor
                        )
                    message["executions"] = execution_views[child_id]
                except FileNotFoundError:
                    pass
                except PermissionError as error:
                    if str(error) != "execution_receipt_missing":
                        raise
            else:
                message = dict(item)
                if isinstance(message.get("text"), str):
                    message["text"] = self.redact(message["text"], actor)
                pointer = (
                    message.get("diagnostic", {}).get("login_session_artifact")
                    if type(message.get("diagnostic")) is dict
                    else None
                )
                if message.get("type") == "login_outcome" and pointer is not None:
                    message["login_session_diagnostic"] = self.login_session_diagnostic(
                        case_id, actor, state, pointer
                    )
                    message["diagnostic"] = {
                        key: value
                        for key, value in message["diagnostic"].items()
                        if key != "login_session_artifact"
                    }
                actions = message.get("actions")
                if type(actions) is list and len(actions) <= 3:
                    message["actions"] = deepcopy(actions)
                    for action in message["actions"]:
                        if (
                            type(action) is not dict
                            or action.get("action_id") != "beescan_idor_result_reveal"
                        ):
                            continue
                        args = action.get("args")
                        if (
                            type(args) is not dict
                            or set(args)
                            != {
                                "case_id",
                                "run_id",
                                "finding_id",
                            }
                            or args.get("case_id") != case_id
                        ):
                            action["disabled"] = True
                            action["label"] = "API key not obtained"
                            continue
                        result_status = self.idor_result_status(
                            case_id,
                            args["run_id"],
                            args["finding_id"],
                            actor,
                            state,
                        )
                        action["disabled"] = result_status != "available"
                        action["result_state"] = result_status
            if child is not None and message.get("type") not in {
                "continuation",
                "login_outcome",
            }:
                message["investigation"] = conversation_run(
                    child, active=child_id in self.running
                )
                message["investigation"]["objective"] = self.redact(
                    message["investigation"]["objective"], actor
                )
                message["investigation"]["has_conclusion"] = any(
                    entry.get("type") == "investigation"
                    and entry.get("source") == child_id
                    for entry in state["messages"]
                )
            messages.append(message)
        latest_view = (
            run_views.get(state["runs"][-1]["run_id"]) if state["runs"] else None
        )
        latest_run = (
            conversation_run(
                latest_view, active=state["runs"][-1]["run_id"] in self.running
            )
            if latest_view
            else None
        )
        if latest_run:
            latest_run["objective"] = self.redact(latest_run["objective"], actor)
        access_guidance = next(
            (
                item.get("diagnostic", {}).get("access_guidance")
                for item in reversed(state["messages"])
                if type(item.get("diagnostic")) is dict
                and type(item["diagnostic"].get("access_guidance")) is dict
            ),
            None,
        )
        if (
            type(access_guidance) is dict
            and access_guidance.get("status") == "credentials_already_supplied"
        ):
            confirmed_login = next(
                (
                    item.get("diagnostic", {}).get("access_guidance")
                    for item in reversed(state["messages"])
                    if item.get("type") == "login_outcome"
                    and type(item.get("diagnostic")) is dict
                    and type(item["diagnostic"].get("access_guidance")) is dict
                    and item["diagnostic"]["access_guidance"].get("status")
                    == "login_confirmed_continuing"
                ),
                None,
            )
            if type(confirmed_login) is dict and confirmed_login.get(
                "source_run_id"
            ) == access_guidance.get("source_run_id"):
                access_guidance = confirmed_login
        session_states: dict[str, bool | str] = {
            kind: self.session_available(state["context"].get(kind))
            for kind in ("bearer", "cookie")
        }
        unavailable_session = any(
            state["context"].get(kind) and not session_states[kind]
            for kind in ("bearer", "cookie")
        )
        if unavailable_session:
            access_guidance = {
                "source_run_id": (
                    state["runs"][-1]["run_id"] if state["runs"] else None
                ),
                "status": "session_unavailable",
            }
            if state["context"].get("access_method") == "credentials":
                session_states.update(
                    {
                        "credentials": "session_unavailable",
                        "credentials_principal": state["context"].get("principal", ""),
                    }
                )
        timeline = latest_view.get("timeline", []) if latest_view else []
        retry_actions = []
        context = state["context"]
        if (
            latest_view is not None
            and latest_run
            and latest_run["source_available"]
            and status not in {"RUNNING", "QUEUED"}
            and latest_run["target"] == context.get("target")
            and all(context.get(key) for key in ("target", "scope", "authority"))
            and not unavailable_session
            and actor["role"] in {"operator", "admin"}
            and not metadata.get("archived", False)
        ):
            settings = self.host.reload_settings()
            try:
                require_web_execution_authority(settings, actor)
                if "target_policy" in settings["beescan"]:
                    check_target_exclusions(settings, context["target"])
                else:
                    from beeagent_module.integrations.beescan.investigation import (
                        InvestigationPolicy,
                    )

                    policy = InvestigationPolicy.from_config(
                        settings["beescan"]["investigation"].get("approval")
                    )
                    policy.authorize(context["target"], at=datetime.now(UTC))
                    if (
                        context["scope"] != policy.transport.scope_id
                        or context["authority"] != policy.transport.mission_id
                    ):
                        raise PermissionError("context_authority_changed")
            except PermissionError, ValueError:
                pass
            else:
                retry_actions.append(
                    {
                        "source_run_id": latest_run["run_id"],
                        "task": (latest_view.get("intake") or {}).get(
                            "task", "Web investigation"
                        ),
                        "case_id": latest_view.get("case_id", case_id),
                        "revision": str(state["revision"]),
                        "nonce": self.nonce(actor, case_id, state["revision"]),
                        "mode": state["context"].get("mode", "quick"),
                        "confirmation": "INVESTIGATE",
                    }
                )
        graph_version = None
        if graph_fingerprint and graph_sources_verified:
            graph_version = digest(
                {
                    "revision": state["revision"],
                    "runs": state["runs"][-25:],
                    "terminal_sessions": state["terminal_sessions"],
                    "executions": execution_views,
                    "sources": {
                        key: {
                            "authenticated": value.get("evidence_authenticated"),
                            "observations": value.get("observations", []),
                        }
                        for key, value in run_views.items()
                    },
                    "findings": summary["findings"],
                    "findings_complete": summary.get("findings_complete", False),
                }
            )
        return {
            "case_id": case_id,
            "run_id": case_id,
            "conversation": True,
            **({"_graph_version": graph_version} if graph_fingerprint else {}),
            "revision": state["revision"],
            "context_revision": state["context_revision"],
            "context": state["context"],
            "session_states": session_states
            | (
                {
                    "credentials": "credentials_provided",
                    "credentials_principal": pending["principal"],
                }
                if (
                    (pending := self.pending_logins.get(case_id))
                    and pending.get("operator") == actor["user_id"]
                    and pending.get("run_id") is None
                    and pending.get("expires", 0) > time.monotonic()
                    and type(pending.get("principal")) is str
                )
                else {
                    "credentials": (
                        "expired"
                        if state["context"].get("access_expires_at", "")
                        <= datetime.now(UTC).isoformat()
                        else "unavailable"
                    ),
                    "credentials_principal": state["context"].get("principal", ""),
                }
                if state["context"].get("access_method") == "credentials"
                and state["context"].get("principal")
                and not any(key in state["context"] for key in ("bearer", "cookie"))
                else {}
            ),
            "messages": messages,
            "timeline": timeline,
            "latest_investigation": latest_run,
            "access_guidance": access_guidance,
            "next_actions": [],
            "next_action_reason": "case_archived"
            if metadata.get("archived", False)
            else "operator_required"
            if actor["role"] not in {"operator", "admin"}
            else "investigation_active"
            if status in {"RUNNING", "QUEUED"}
            else "test_access_session_unavailable"
            if unavailable_session
            else "no_authenticated_source"
            if not latest_run or not latest_run["source_available"]
            else "target_context_changed"
            if latest_run["target"] != state["context"].get("target")
            else "source_bound_continuation_unavailable",
            "retry_actions": retry_actions,
            "runs": [
                {
                    "run_id": item["run_id"],
                    "context_revision": item["context_revision"],
                    "snapshot_sha256": digest(item),
                }
                for item in state["runs"][run_offset : run_offset + 25]
            ],
            "run_offset": run_offset,
            "run_count": len(state["runs"]),
            "summary": summary,
            "attachments": state["attachments"],
            "message_count": message_count,
            "message_page_count": len(pages),
            "status": status,
            "processing": processing,
            "message_offset": offset,
            "mode": state["context"].get("mode", "quick"),
            "display_title": self.redact(metadata["title"], actor)
            if metadata.get("title")
            else "Noname",
            "intake": None,
            "findings": [],
            "archived": metadata.get("archived", False),
        }

    def login_session_diagnostic(self, case_id, actor, state, pointer):
        from beeagent_module.integrations.beescan.access_discovery import (
            LOGIN_FORM_PARSE_RESULTS,
        )
        from beeagent_module.integrations.beescan.login_bootstrap import (
            _read_login_session_diagnostic,
        )
        from beeagent_module.integrations.beescan.review_source import (
            AssessmentSnapshot,
        )

        def refusal(reason):
            return {"case_id": case_id, "diagnostic_verified": False, "refusal": reason}

        if (
            not isinstance(actor, dict)
            or not actor.get("user_id")
            or actor.get("role") not in {"operator", "admin"}
        ):
            return refusal("authenticated_operator_required")
        if (
            type(pointer) is not dict
            or set(pointer) != {"artifact", "source_run_id", "source_sha256"}
            or type(pointer.get("artifact")) is not str
            or re.fullmatch(r"login-session-[0-9a-f]{32}\.json", pointer["artifact"])
            is None
            or type(pointer.get("source_run_id")) is not str
            or type(pointer.get("source_sha256")) is not str
            or re.fullmatch(r"[0-9a-f]{64}", pointer["source_sha256"]) is None
        ):
            return refusal("invalid_reference")
        source_run_id = pointer["source_run_id"]
        case_run_ids = {item["run_id"] for item in state["runs"]}
        try:
            snapshot = AssessmentSnapshot(self.host.storage)
            source = snapshot.json(source_run_id, "source.json")
            if type(source) is not dict:
                return refusal("invalid_source")
            if source.get("parent_run_id") not in case_run_ids:
                return refusal("foreign_case")
            source_owner = _read_owned(
                self.host.storage,
                self.host.reload_settings(),
                source_run_id,
                actor,
            )
            if (
                source_owner.get("case_id") != source.get("parent_run_id")
                or source_owner.get("parent_case_id") != case_id
            ):
                return refusal("foreign_case")
            if digest(source) != pointer["source_sha256"]:
                return refusal("source_mismatch")
            record = snapshot.json(case_id, pointer["artifact"])
            diagnostic = _read_login_session_diagnostic(
                record,
                self.host.reload_settings(),
                case_id,
                source_run_id,
                pointer["source_sha256"],
            )
        except PermissionError as error:
            refusal_reason = {
                "web_signing_key_unavailable": "signing_key_unavailable",
                "web_ownership_invalid": "source_mismatch",
                "web_ownership_refused": "source_mismatch",
                "login_diagnostic_foreign_case": "foreign_case",
                "login_diagnostic_source_mismatch": "source_mismatch",
            }.get(str(error), "invalid_signature")
            return refusal(refusal_reason)
        except OSError, ValueError, KeyError, TypeError, RuntimeError:
            return refusal("missing_or_invalid_diagnostic")

        fields = {
            "anonymous_status_code": (int, type(None)),
            "anonymous_page_type": (str,),
            "anonymous_redirect_matches_login": (bool,),
            "anonymous_login_form_detected": (bool,),
            "anonymous_login_form_structure_matches": (bool,),
            "anonymous_login_form_action_matches": (bool,),
            "anonymous_identity_confirmed": (bool,),
            "login_post_status_code": (int, type(None)),
            "authenticated_status_code": (int, type(None)),
            "authenticated_body_present": (bool,),
            "authenticated_identity_confirmed": (bool,),
            "request_count_verified": (bool,),
            "reason": (str,),
            "login_source_path": (str, type(None)),
            "identity_path": (str, type(None)),
            "login_redirect_path": (str, type(None)),
        }
        optional_fields = {
            "request_count",
            "anonymous_private_field_detected",
            "anonymous_private_data_exposure_confirmed",
            "login_form_refresh",
        }
        status_fields = {
            "authenticated_session_status": ("CONFIRMED", "UNCONFIRMED"),
            "login_authentication_status": ("CONFIRMED", "UNCONFIRMED"),
            "anonymous_exposure_status": (
                "CONFIRMED",
                "UNCONFIRMED",
                "NOT_OBSERVED",
            ),
            "verification_authority_status": ("AVAILABLE", "UNAVAILABLE"),
            "anonymous_access_restriction": (
                "CONFIRMED",
                "UNVERIFIED",
                "IDENTITY_OBSERVED",
                "AMBIGUOUS",
            ),
            "cleanup_verified": (True, False),
        }
        form_diagnostic = (
            diagnostic.get("anonymous_login_form_diagnostic")
            if type(diagnostic) is dict
            else None
        )
        anonymous_form_parse_result = (
            diagnostic.get("anonymous_login_form_parse_result", "not_recorded")
            if type(diagnostic) is dict
            else None
        )
        if (
            type(diagnostic) is not dict
            or diagnostic.get("case_id") != case_id
            or diagnostic.get("source_run_id") != source_run_id
            or diagnostic.get("source_sha256") != pointer["source_sha256"]
            or not set(fields).issubset(diagnostic)
            or any(type(diagnostic[key]) not in types for key, types in fields.items())
            or "request_count" in diagnostic
            and (
                type(diagnostic["request_count"]) is not int
                or not 0 <= diagnostic["request_count"] <= 256
            )
            or any(
                key in diagnostic and type(diagnostic[key]) is not bool
                for key in (
                    "anonymous_private_field_detected",
                    "anonymous_private_data_exposure_confirmed",
                )
            )
            or "login_form_refresh" in diagnostic
            and (
                type(diagnostic["login_form_refresh"]) is not dict
                or set(diagnostic["login_form_refresh"])
                != {
                    "method",
                    "request_path",
                    "status_code",
                    "cookie_sent",
                    "authentication_sent",
                }
                or diagnostic["login_form_refresh"].get("method") != "GET"
                or type(diagnostic["login_form_refresh"].get("request_path")) is not str
                or not diagnostic["login_form_refresh"]["request_path"].startswith("/")
                or "?" in diagnostic["login_form_refresh"]["request_path"]
                or len(diagnostic["login_form_refresh"]["request_path"]) > 512
                or diagnostic["login_form_refresh"].get("status_code") != 200
                or diagnostic["login_form_refresh"].get("cookie_sent") is not False
                or diagnostic["login_form_refresh"].get("authentication_sent")
                is not False
            )
            or type(anonymous_form_parse_result) is not str
            or anonymous_form_parse_result not in LOGIN_FORM_PARSE_RESULTS
            or diagnostic.get("anonymous_page_type")
            not in {
                "login_challenge",
                "login_redirect",
                "unrecognized_200",
                "unconfirmed",
            }
            or diagnostic.get("reason")
            not in {
                "request_count_unverified",
                "anonymous_access_unconfirmed",
                "anonymous_identity_observed",
                "anonymous_identity_ambiguous",
                "anonymous_private_data_exposed",
                "authenticated_session_unproven",
                "anonymous_response_unconfirmed",
                "anonymous_access_restriction_confirmed",
                "authenticated_status_unconfirmed",
                "authenticated_body_missing",
                "authenticated_principal_unconfirmed",
            }
            or "anonymous_data_status" in diagnostic
            and diagnostic["anonymous_data_status"]
            not in {
                "EXPOSURE_CANDIDATE",
                "IDENTITY_REFLECTED",
                "IDENTITY_VISIBLE",
                "NOT_OBSERVED",
            }
            or "response_comparison" in diagnostic
            and diagnostic["response_comparison"]
            not in {"MATCH", "DIFFERENT", "INCOMPLETE"}
            or any(
                not self._valid_login_http_observation(diagnostic.get(key))
                for key in ("anonymous_request", "authenticated_request")
                if key in diagnostic
            )
            or ("anonymous_request" in diagnostic)
            != ("authenticated_request" in diagnostic)
            or ("response_comparison" in diagnostic)
            != ("anonymous_request" in diagnostic)
            or any(
                key in diagnostic and type(diagnostic[key]) is not bool
                for key in (
                    "anonymous_identity_visible_in_response",
                    "authenticated_session_proven",
                )
            )
            or any(
                key in diagnostic
                for key in (
                    "anonymous_identity_visible_in_response",
                    "authenticated_session_proven",
                    "anonymous_data_status",
                )
            )
            and not all(
                key in diagnostic
                for key in (
                    "anonymous_identity_visible_in_response",
                    "authenticated_session_proven",
                    "anonymous_data_status",
                    "anonymous_request",
                    "authenticated_request",
                    "response_comparison",
                )
            )
            or any(
                key in diagnostic
                and (
                    type(diagnostic[key]) is not type(value)
                    or diagnostic[key] not in values
                )
                for key, values in status_fields.items()
                for value in values[:1]
            )
            or any(
                value is not None
                and (
                    len(value) > 512
                    or not value.startswith("/")
                    or any(ord(char) < 32 for char in value)
                )
                for key in ("login_source_path", "identity_path", "login_redirect_path")
                if (value := diagnostic[key]) is not None
            )
            or any(
                type(diagnostic[key]) is int and not 100 <= diagnostic[key] <= 599
                for key in (
                    "anonymous_status_code",
                    "login_post_status_code",
                    "authenticated_status_code",
                )
            )
            or form_diagnostic is not None
            and not self._valid_login_form_diagnostic(form_diagnostic)
        ):
            return refusal("invalid_schema")
        result = {
            "case_id": case_id,
            "diagnostic_verified": True,
            "source_run_id": source_run_id,
            **{key: diagnostic[key] for key in fields},
            "anonymous_login_form_parse_result": anonymous_form_parse_result,
        }
        result.update(
            {
                key: diagnostic[key]
                for key in {*status_fields, *optional_fields}
                if key in diagnostic
            }
        )
        for key in (
            "anonymous_identity_visible_in_response",
            "authenticated_session_proven",
            "anonymous_data_status",
            "anonymous_request",
            "authenticated_request",
            "response_comparison",
        ):
            if key in diagnostic:
                result[key] = diagnostic[key]
        if form_diagnostic is not None:
            result["anonymous_login_form_diagnostic"] = form_diagnostic
        return result

    @staticmethod
    def _valid_login_http_observation(value):
        required_keys = {
            "status_code",
            "request_path",
            "cookie_sent",
            "identity_marker_sources",
            "expected_principal_matches",
            "login_cue_present",
            "logout_cue_present",
            "identity_visible_in_response",
            "identity_reflected_input",
            "private_data_observed",
            "response_fingerprint",
        }
        optional_keys = {
            "authentication_sent",
            "discovered_private_fields",
            "container_types",
            "private_field_owner_matches",
            "private_field_detected",
            "private_data_exposure_confirmed",
        }
        if (
            type(value) is not dict
            or not required_keys <= set(value)
            or set(value) - required_keys - optional_keys
        ):
            return False
        sources = {
            "data-beescan-principal-id",
            "table[th=username]",
            "p[username]",
            "input[identity-field]",
            "dl[identity-field]",
        }
        sources.update(
            prefix + key
            for prefix in (
                "",
                "identity.",
                "user.",
                "current_user.",
                "data.identity.",
                "data.user.",
                "data.current_user.",
            )
            for key in ("id", "account_id", "userId", "sub")
        )
        status = value["status_code"]
        request_path = value["request_path"]
        fingerprint = value["response_fingerprint"]
        container_types = value.get("container_types", [])
        private_fields = value.get("discovered_private_fields", [])
        return (
            ((type(status) is int and 100 <= status <= 599) or status is None)
            and (
                request_path is None
                or type(request_path) is str
                and request_path.startswith("/")
                and len(request_path) <= 512
                and "?" not in request_path
            )
            and (type(value["cookie_sent"]) is bool or value["cookie_sent"] is None)
            and type(value["identity_marker_sources"]) is list
            and len(value["identity_marker_sources"]) <= 16
            and all(item in sources for item in value["identity_marker_sources"])
            and all(
                type(value[key]) is bool
                for key in (
                    "expected_principal_matches",
                    "login_cue_present",
                    "logout_cue_present",
                    "identity_visible_in_response",
                    "identity_reflected_input",
                    "private_data_observed",
                )
            )
            and (
                fingerprint is None
                or type(fingerprint) is str
                and re.fullmatch(r"[0-9a-f]{64}", fingerprint) is not None
            )
            and (
                "authentication_sent" not in value
                or type(value["authentication_sent"]) is bool
            )
            and (
                "private_field_owner_matches" not in value
                or type(value["private_field_owner_matches"]) is bool
            )
            and (
                "private_field_detected" not in value
                or type(value["private_field_detected"]) is bool
            )
            and (
                "private_data_exposure_confirmed" not in value
                or type(value["private_data_exposure_confirmed"]) is bool
            )
            and (
                type(container_types) is list
                and len(container_types) <= 8
                and all(
                    item in {"div", "main", "section", "article", "aside"}
                    for item in container_types
                )
            )
            and (
                type(private_fields) is list
                and len(private_fields) <= 8
                and all(
                    type(item) is str and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", item)
                    for item in private_fields
                )
            )
        )

    @staticmethod
    def _valid_login_form_diagnostic(value):
        keys = {
            "form_count",
            "form_count_truncated",
            "forms",
        }
        form_keys = {
            "method",
            "method_matches",
            "action_same_origin",
            "action_path_matches",
            "action_query_present",
            "action_fragment_present",
            "field_structure_matches",
            "input_types",
            "unsupported_input_types",
            "invalid_names",
            "disabled_fields",
            "malformed_attributes",
            "password_field_count",
            "username_field_count",
        }
        input_types = {
            "text",
            "email",
            "password",
            "hidden",
            "submit",
            "reset",
            "button",
            "image",
            "checkbox",
            "radio",
            "file",
            "other",
        }
        if (
            type(value) is not dict
            or set(value) != keys
            or type(value["form_count"]) is not int
            or not 0 <= value["form_count"] <= 256
            or type(value["form_count_truncated"]) is not bool
            or type(value["forms"]) is not list
            or len(value["forms"]) > 8
        ):
            return False
        for item in value["forms"]:
            if (
                type(item) is not dict
                or set(item) != form_keys
                or item["method"] not in {"get", "post", "other", "missing"}
                or any(
                    type(item[key]) is not bool
                    for key in (
                        "method_matches",
                        "action_same_origin",
                        "action_path_matches",
                        "action_query_present",
                        "action_fragment_present",
                        "field_structure_matches",
                        "malformed_attributes",
                    )
                )
                or type(item["input_types"]) is not dict
                or len(item["input_types"]) > len(input_types)
                or any(
                    kind not in input_types
                    or type(count) is not int
                    or not 0 <= count <= 2048
                    for kind, count in item["input_types"].items()
                )
                or type(item["unsupported_input_types"]) is not list
                or len(item["unsupported_input_types"]) > len(input_types)
                or any(
                    kind not in input_types for kind in item["unsupported_input_types"]
                )
                or any(
                    type(item[key]) is not int or not 0 <= item[key] <= 2048
                    for key in (
                        "invalid_names",
                        "disabled_fields",
                        "password_field_count",
                        "username_field_count",
                    )
                )
            ):
                return False
        return True

    def execution(self, case_id, run_id, execution_id, actor):
        from beeagent_module.integrations.beescan.executions import records_for_run

        state = self.read(case_id, actor)
        run = next((item for item in state["runs"] if item["run_id"] == run_id), None)
        if run is not None:
            for item in records_for_run(self.host, case_id, run, actor):
                if item["id"] == execution_id:
                    return item
        raise PermissionError("execution_reference_refused")

    def credential(
        self, case_id, context, actor, policy: ProbePolicy
    ) -> tuple[str, str] | None:
        self.owned(case_id, actor)
        kinds = [key for key in ("bearer", "cookie") if key in context]
        if not kinds:
            return None
        if len(kinds) != 1:
            raise PermissionError("ambiguous_session")
        kind = kinds[0]
        binding = self.secrets.get(context[kind])
        expected = {
            key: context[key]
            for key in ("target", "scope", "authority", "principal", "profile")
            if key in context
        }
        if (
            not binding
            or binding["expires"] <= time.monotonic()
            or binding["case_id"] != case_id
            or binding["operator"] != actor["user_id"]
            or binding["origin"] != policy.origin
            or binding["context"] != digest(expected)
            or context["scope"] != policy.scope_id
            or context["authority"] != policy.mission_id
        ):
            raise PermissionError("session_reprovision_required")
        return kind, binding["value"]

    def resolver(
        self, invocation
    ) -> Callable[[ProbePolicy], tuple[str, str] | None] | None:
        binding = self.pending.pop(invocation.run_id, None)
        if binding is None:
            return None
        invocation.conversation_binding = binding
        self.running.add(invocation.run_id)
        case_id, context, actor = binding[:3]
        if not any(kind in context for kind in ("bearer", "cookie")):
            return None

        def resolve(policy):
            invocation.verify()
            return self.credential(case_id, context, actor, policy)

        return resolve

    def upload(self, payload, files, actor):
        from beeagent_module.core.attachment_store import (
            persist_run_attachments,
            read_attachment_blob,
        )
        from beeagent_module.integrations.beescan.conversation_inputs import (
            validate_attachment,
        )

        if (
            type(payload) is not dict
            or set(payload) not in ({"case_id", "revision", "nonce"}, {"nonce"})
            or type(files) is not list
            or not 1 <= len(files) <= 8
        ):
            raise ValueError("invalid_attachment_intake")
        principal(self.host.reload_settings(), actor)
        if actor["role"] not in {"operator", "admin"}:
            raise PermissionError("conversation_operator_required")
        if set(payload) == {"nonce"}:
            for item in files:
                validate_attachment(item, lambda value: self.redact(value, actor))
            created = self.create(payload, actor, initial_action="beescan_attach")
            case_id = created["case_id"]
            payload = {
                "case_id": case_id,
                "revision": "0",
                "nonce": self.nonce(actor, case_id, 0),
            }
        self.verify_nonce(payload, actor)
        with self.lock(payload["case_id"], actor):
            state = self.read(payload["case_id"], actor)
            if (
                str(state["revision"]) != payload["revision"]
                or digest(payload["nonce"]) in state["nonces"]
            ):
                raise PermissionError("conversation_replay_or_conflict")
            if state["revision"] >= 9999:
                raise ValueError("conversation_record_limit")
            count = sum(len(item["items"]) for item in state["attachments"])
            size = sum(item["input_bytes"] for item in state["attachments"])
            incoming = sum(len(item["content"]) for item in files)
            if count + len(files) > 8 or size + incoming > 16 * 1024 * 1024:
                raise ValueError("case_attachment_limit")
            validated = [
                validate_attachment(item, lambda value: self.redact(value, actor))
                for item in files
            ]
            storage_run = "web-upload-" + secrets.token_hex(20)
            self.append(
                state,
                "attachment_prepare",
                {
                    "case_id": state["case_id"],
                    "owner": actor["user_id"],
                    "storage_run": storage_run,
                    "resource_type": "attachment",
                },
                payload["nonce"],
                actor,
            )
            state = self.read(state["case_id"], actor)
            if (
                state["attachment_intents"].get(storage_run, {}).get("status")
                != "pending"
            ):
                raise PermissionError("attachment_intent_unverified")
            descriptor = open_directory(
                self.host.storage / "runs" / state["case_id"] / "module-beescan"
            )
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            directory = open_directory(self.host.storage)
            try:
                try:
                    os.mkdir("attachments", 0o700, dir_fd=directory)
                except FileExistsError:
                    pass
                attachments = open_child(directory, "attachments", private=True)
                try:
                    os.mkdir(storage_run, 0o700, dir_fd=attachments)
                finally:
                    os.close(attachments)
            finally:
                os.close(directory)
            manifest = persist_run_attachments(
                self.host.storage,
                storage_run,
                [{"event_id": "observation", "_raw_attachments": validated}],
                {
                    "storage": {
                        "enabled": True,
                        "file_max": 2097152,
                        "message_max": 16777216,
                        "files_message_max": 8,
                    }
                },
                self.host.logger,
            )
            if manifest["aggregate"]["stored_count"] != len(validated):
                raise OSError("attachment_publication_incomplete")
            for item, expected in zip(manifest["items"], validated, strict=True):
                actual = read_attachment_blob(
                    self.host.storage, storage_run, item["attachment_id"]
                )
                if actual is None or actual[0] != expected["payload"]:
                    raise OSError("attachment_readback_failed")
            self.append(
                state,
                "attachment",
                {
                    "storage_run": storage_run,
                    "input_bytes": incoming,
                    "items": [
                        {
                            k: item[k]
                            for k in (
                                "attachment_id",
                                "filename",
                                "content_type",
                                "size_bytes",
                                "sha256",
                            )
                        }
                        for item in manifest["items"]
                    ],
                    "trust": "untrusted_observation",
                    "ai_visible": False,
                },
                "attachment-complete:" + storage_run,
                actor,
            )
        return {"case_id": state["case_id"], "run_id": state["case_id"]}

    def finish(self, invocation):
        binding = getattr(invocation, "conversation_binding", None)
        if binding is None:
            return
        case_id, _context, actor = binding[:3]
        locale = binding[4] if len(binding) > 4 and binding[4] in {"en", "ru"} else None
        with self.lock(case_id, actor, wait=True):
            state = self.read(case_id, actor)
            nonce = "completion:" + invocation.run_id
            if digest(nonce) in state["nonces"]:
                return
            result = self.host.inspect(invocation.run_id, actor)
            source_link_status = None
            source_link_count = 0
            author_candidate_reason_codes = set()
            budget_accounting = None
            foreign_verification_started = False
            unverified_foreign_candidate = False
            authenticated_session_confirmed = False
            step_budget_exhausted = False
            authenticated_resources_checked = 0
            if result.get("evidence_authenticated") is True:
                try:
                    run_status = AssessmentSnapshot(self.host.storage).json(
                        invocation.run_id, "investigation_status.json"
                    )
                    discovery = run_status.get("single_session_discovery", [])
                    unverified_foreign_candidate = any(
                        type(item) is dict
                        and type(
                            allowed_candidate_count := item.get(
                                "allowed_candidate_count"
                            )
                        )
                        is int
                        and allowed_candidate_count > 0
                        for item in discovery
                    )
                    authenticated_resources_checked = len(discovery)
                    step_budget_exhausted = (
                        any(
                            type(item) is dict
                            and item.get("reason") == "step_budget_exhausted"
                            for item in run_status.get("decisions", [])
                        )
                        or run_status.get("reason") == "budget_exhausted"
                    )
                    budget_accounting = run_status.get("budget_accounting")
                    if type(budget_accounting) is not dict or any(
                        type(budget_accounting.get(key)) is not int
                        for key in (
                            "used_requests",
                            "request_budget",
                            "available_requests",
                            "used_steps",
                            "step_budget",
                            "available_steps",
                        )
                    ):
                        budget_accounting = None
                    known_author_reasons = {
                        "author_is_current_principal",
                        "own_account_binding_missing",
                        "author_identity_conflict",
                        "candidate_same_as_owned_object",
                        "cross_source_binding_missing",
                        "foreign_candidate_ready",
                    }
                    author_candidate_reason_codes.update(
                        code
                        for item in discovery
                        if type(item) is dict
                        for code in item.get("author_candidate_reason_codes", [])
                        if code in known_author_reasons
                    )
                    authenticated_session_confirmed = any(
                        type(item) is dict
                        and item.get("authenticated_session_confirmed") is True
                        for item in discovery
                    )
                    source_link_statuses = [
                        item.get("author_link_status")
                        for item in discovery
                        if type(item) is dict
                        and item.get("author_link_status") in {"observed", "ambiguous"}
                    ]
                    source_link_status = (
                        "ambiguous"
                        if "ambiguous" in source_link_statuses
                        else "observed"
                        if "observed" in source_link_statuses
                        else None
                    )
                    source_link_count = min(
                        64,
                        sum(
                            item.get("author_link_count", 0)
                            for item in discovery
                            if type(item) is dict
                            and type(item.get("author_link_count")) is int
                        ),
                    )
                    foreign_verification_started = any(
                        type(item) is dict
                        and item.get("kind") == "single_session"
                        and type(item.get("run_id")) is str
                        and item.get("request_count", 0) > 0
                        for item in run_status.get("access", [])
                    )
                except OSError, PermissionError, RuntimeError, ValueError, KeyError:
                    pass
            run = next(
                (item for item in state["runs"] if item["run_id"] == invocation.run_id),
                None,
            )
            confirmed_requests = []
            http_evidence_count = 0
            if run is not None and result.get("evidence_authenticated") is True:
                try:
                    from beeagent_module.integrations.beescan.executions import (
                        records_for_run,
                    )

                    for record in records_for_run(self.host, case_id, run, actor):
                        if record.get("kind") != "discovery":
                            continue
                        for request in record.get("http_records", [])[:16]:
                            method = request.get("method")
                            path = request.get("path")
                            status_code = request.get("status_code")
                            if (
                                method in {"GET", "HEAD"}
                                and type(path) is str
                                and path.startswith("/")
                                and type(status_code) is int
                                and 100 <= status_code <= 599
                            ):
                                http_evidence_count += 1
                                safe_path = urlsplit(path).path or "/"
                                confirmed_requests.append(
                                    f"{method} {safe_path} — {status_code}"
                                )
                except OSError, PermissionError, RuntimeError, ValueError:
                    confirmed_requests = []
            confirmed_requests = list(dict.fromkeys(confirmed_requests))[:12]
            observed_resources = []
            observed_forms = []
            if result.get("evidence_authenticated") is True:
                for item in result.get("observations", [])[:32]:
                    endpoint = item.get("endpoint")
                    if type(endpoint) is str and endpoint.startswith("/"):
                        if item.get("relation") == "form":
                            observed_forms.append(endpoint)
                        else:
                            observed_resources.append(endpoint)
            observed_resources = list(dict.fromkeys(observed_resources))[:12]
            observed_forms = list(dict.fromkeys(observed_forms))[:12]
            reason = result.get("reason")
            reason = (
                reason
                if type(reason) is str and re.fullmatch(r"[a-z_]{1,80}", reason)
                else None
            )
            failure = next(
                (
                    item
                    for item in reversed(result.get("timeline", []))
                    if item.get("kind") == "failure"
                ),
                None,
            )
            intake = result.get("intake")
            task = self.redact(
                str(
                    intake.get("task")
                    if type(intake) is dict and intake.get("task")
                    else "Web investigation"
                ),
                actor,
            )[:500]
            ru = (
                locale == "ru"
                if locale in {"en", "ru"}
                else bool(re.search(r"[А-Яа-яЁё]", task))
            )
            stop_reason_messages = {
                "insufficient_evidence": (
                    "Не подтверждены владение приватным объектом и связь с другим разрешённым ресурсом. Нужен ответ, явно связывающий identity с объектом и его owner; идентификаторы не выводились.",
                    "Ownership of a private object and its relation to another authorized resource were not established. A response must explicitly link the identity to the object and its owner; no identifiers were inferred.",
                ),
                "authenticated_principal_unconfirmed": (
                    "Ответ Login не подтвердил выбранного пользователя.",
                    "The Login response did not confirm the selected principal.",
                ),
                "no_eligible_source": (
                    "Не найден разрешённый источник с пригодным наблюдаемым идентификатором. Нужен подтверждённый GET-ресурс и его фактический параметр.",
                    "No authorized source with an observed usable identifier was found. A confirmed GET resource and its actual parameter are required.",
                ),
                "no_approved_verification_profile": (
                    *_VERIFICATION_PROFILE_MESSAGES["no_approved_verification_profile"],
                ),
                "ambiguous_verification_profile": (
                    *_VERIFICATION_PROFILE_MESSAGES["ambiguous_verification_profile"],
                ),
                "step_budget_exhausted": (
                    "Исследование достигло лимита шагов до получения доказательства для проверки. Увеличьте разрешённый бюджет либо предоставьте более прямой источник.",
                    "The investigation reached its step budget before obtaining verification evidence. Increase the authorized budget or provide a more direct source.",
                ),
                "budget_exhausted": (
                    "Достигнут разрешённый бюджет исследования.",
                    "The authorized investigation budget is exhausted.",
                ),
            }
            stop_reason = (
                "Не удалось завершить проверку DNS в установленный срок. Выполненные HTTP-запросы сохранены; исследование можно продолжить с новым разрешённым Run"
                if ru and reason == "dns_resolution_timeout"
                else "DNS validation could not finish within the allowed time. Completed HTTP requests are preserved; continue the investigation with a newly authorized Run."
                if reason == "dns_resolution_timeout"
                else stop_reason_messages[reason][0 if ru else 1]
                if reason in stop_reason_messages
                else reason or ("не указана" if ru else "not recorded")
            )
            form_value = self.login_forms.get(case_id)
            form = form_value if type(form_value) is dict else None
            form_registered = bool(
                form is not None
                and form.get("discovery_run") == invocation.run_id
                and form.get("operator") == actor["user_id"]
                and form.get("expires", 0) > time.monotonic()
                and not form.get("consumed")
                and (form.get("origin"), form.get("scope"), form.get("authority"))
                == tuple(
                    state["context"].get(key)
                    for key in ("target", "scope", "authority")
                )
            )
            login_redirect = any(
                item.get("status_code") in {301, 302, 303, 307, 308}
                and item.get("destination")
                and re.search(
                    r"/(?:login|signin|sign-in)(?:/|$)",
                    item["destination"],
                    re.IGNORECASE,
                )
                for item in result.get("redirect_resources", [])
            )
            settings = self.host.reload_settings()
            login_challenge = False
            if (
                type(form) is dict
                and form_registered
                and form.get("status_code") == 200
            ):
                from beeagent_module.integrations.beescan.login_bootstrap import (
                    select_post_approval,
                )

                try:
                    approval = select_post_approval(
                        settings["beescan"]["investigation"]["login_bootstrap"],
                        case_id,
                        actor,
                        state["context"],
                        form,
                        automatic=True,
                        settings=settings,
                    )
                    form_path = form.get("path")
                    login_challenge = any(
                        type(form_path) is str
                        and (
                            form_path == prefix
                            or form_path.startswith(prefix.rstrip("/") + "/")
                        )
                        for prefix in approval.get("identity_paths", [])
                    )
                except PermissionError, ValueError, KeyError:
                    pass
            challenge_form = form if login_challenge and form is not None else None
            if result.get("reason") == "login_post_approval_required":
                access_status = "login_post_not_approved"
            elif (
                result.get("evidence_authenticated")
                and form_registered
                and (login_redirect or login_challenge)
            ):
                access_status = "access_required_login_form_observed"
            elif result.get("reason") in {
                "authenticated_body_missing",
                "authenticated_principal_unconfirmed",
                "authenticated_status_unconfirmed",
                "login_principal_unconfirmed",
                "login_session_unconfirmed",
            }:
                access_status = "session_principal_unconfirmed"
            elif (
                result.get("reason") == "no_eligible_source"
                and state["context"].get("principal")
                and any(state["context"].get(key) for key in ("cookie", "bearer"))
            ):
                access_status = "session_confirmed_own_source_absent"
            elif state["context"].get("access_method") == "credentials":
                access_status = "credentials_already_supplied"
            elif (
                result.get("evidence_authenticated")
                and result.get("status") == "PARTIAL"
            ):
                access_status = "access_may_help_requirement_unconfirmed"
            elif result.get("evidence_authenticated"):
                access_status = "anonymous_investigation_can_continue"
            else:
                access_status = "insufficient_evidence_for_verification"
            access_guidance = {
                "source_run_id": invocation.run_id,
                "status": access_status,
                "reason": result.get("reason"),
                "request_count": result.get("request_count"),
                "status_codes": sorted(
                    {
                        item["status_code"]
                        for item in result.get("redirect_resources", [])
                        if type(item.get("status_code")) is int
                    }
                    | (
                        {challenge_form["status_code"]}
                        if challenge_form is not None
                        and type(challenge_form.get("status_code")) is int
                        else set()
                    )
                ),
                "login_form_observed": form_registered,
                "anonymous_page_type": (
                    "login_challenge"
                    if login_challenge
                    else "login_redirect"
                    if login_redirect
                    else "unconfirmed"
                ),
                "identity_path": (
                    challenge_form.get("path") if challenge_form is not None else None
                ),
            }
            completion_message_id = secrets.token_hex(16)
            reveal_actions = []
            api_key_status = "not_obtained"
            api_key_reason = "api_key_not_observed"
            if result.get("status") == "CANDIDATE":
                for finding in result.get("findings", []):
                    if type(finding) is not dict:
                        continue
                    with self.idor_result_lock:
                        matches = [
                            (key, value)
                            for key, value in self.pending_idor_results.items()
                            if key[0] == case_id
                            and key[2] == finding.get("finding_id")
                            and value["parent_run_id"] == invocation.run_id
                            and value["operator"] == actor["user_id"]
                        ]
                    if len(matches) != 1:
                        continue
                    key, pending_result = matches[0]
                    result_state = self.idor_result_status(
                        case_id, key[1], finding["finding_id"], actor, state
                    )
                    if result_state == "used":
                        api_key_status, api_key_reason = "used", "one_time_result_used"
                    elif result_state == "expired":
                        api_key_status, api_key_reason = (
                            "expired",
                            "one_time_result_expired",
                        )
                    elif result_state != "available":
                        api_key_status, api_key_reason = (
                            "unavailable",
                            "one_time_result_unavailable",
                        )
                    else:
                        api_key_status, api_key_reason = "available", None
                        display_principal = pending_result.get("display_principal")
                        result_label = None
                        if (
                            type(display_principal) is str
                            and 1 <= len(display_principal) <= 128
                        ):
                            result_label = (
                                "API key пользователя " + display_principal
                                if ru
                                else "API key for user " + display_principal
                            )
                        if result_label:
                            result_label += ":"
                        reveal_actions.append(
                            {
                                "action_id": "beescan_idor_result_reveal",
                                "label": (
                                    "Получить API key один раз"
                                    if ru
                                    else "Reveal API key once"
                                ),
                                "disabled": False,
                                "args": {
                                    "case_id": case_id,
                                    "run_id": key[1],
                                    "finding_id": finding["finding_id"],
                                },
                                "fields": [],
                                "result_field": "api_key",
                                "result_message_id": completion_message_id,
                                "result_principal": display_principal,
                                **(
                                    {"result_label": result_label}
                                    if result_label
                                    else {}
                                ),
                                "canvas_safe": True,
                            }
                        )
            login_diagnostic = None
            for item in reversed(state["messages"]):
                diagnostic = item.get("diagnostic")
                pointer = (
                    diagnostic.get("login_session_artifact")
                    if type(diagnostic) is dict
                    else None
                )
                if pointer is None:
                    continue
                candidate = self.login_session_diagnostic(
                    case_id, actor, state, pointer
                )
                if candidate.get("diagnostic_verified") is True:
                    login_diagnostic = candidate
                    break
            login_confirmed = bool(
                login_diagnostic
                and login_diagnostic.get("login_authentication_status") == "CONFIRMED"
                and login_diagnostic.get("authenticated_session_status") == "CONFIRMED"
                and login_diagnostic.get("authenticated_identity_confirmed") is True
                and login_diagnostic.get("authenticated_body_present") is True
            )
            if step_budget_exhausted and (
                login_confirmed or authenticated_session_confirmed
            ):
                checked = authenticated_resources_checked
                stop_reason = (
                    f"Авторизация подтверждена. Проверено {checked} ресурсов. "
                    "Исследование остановлено по лимиту шагов до завершения проверки аккаунтов. "
                    "Можно продолжить с оставшимися разрешёнными ресурсами в более глубоком режиме."
                    if ru
                    else f"Authentication is confirmed. Checked {checked} resources. "
                    "Research stopped at the step limit before account checks were complete. "
                    "Continue with the remaining authorized resources in a deeper mode."
                )
            evidence_refs = (
                result.get("evidence_refs", [])
                if result.get("evidence_authenticated") is True
                else []
            )
            evidence_refs = [
                ref
                for ref in evidence_refs[:16]
                if type(ref) is str
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", ref)
            ]
            candidate_findings = [
                finding
                for finding in result.get("findings", [])[:16]
                if type(finding) is dict and finding.get("status") == "candidate"
            ]
            finding_summary = (
                "обнаружены признаки нарушения контроля доступа"
                if ru and candidate_findings
                else "a potential access-control issue was found"
                if candidate_findings
                else "не подтверждена"
                if ru
                else "not established"
            )
            verification_status = result.get("status")
            if verification_status not in {
                "CANDIDATE",
                "NO_MATCH",
                "PARTIAL",
                "INCONCLUSIVE",
                "REFUSED",
                "TIMEOUT",
                "ERROR",
                "UNSUPPORTED",
            }:
                verification_status = "UNAVAILABLE"
            if access_status == "session_principal_unconfirmed":
                verification_label = (
                    "Выбранный пользователь не подтверждён в сессии"
                    if ru
                    else "The selected user was not confirmed by the session"
                )
            elif access_status == "session_confirmed_own_source_absent":
                verification_label = (
                    "Сессия подтверждена, но собственный объект не найден"
                    if ru
                    else "The session is confirmed, but the own object was not found"
                )
            else:
                verification_label = verification_status
            request_total = result.get("request_count")
            request_total_exact = result.get("request_count_exact") is True
            api_key_summary = (
                "доступен для защищённой одноразовой выдачи"
                if ru and api_key_status == "available"
                else "available through protected one-time reveal"
                if api_key_status == "available"
                else "истёк; значение не сохранено, нужна новая явно подтверждённая проверка"
                if ru and api_key_status == "expired"
                else "expired; the value was not saved and a new explicitly approved check is required"
                if api_key_status == "expired"
                else "уже использован; значение не хранится"
                if ru and api_key_status == "used"
                else "already used; the value is not stored"
                if api_key_status == "used"
                else "недоступен; текущие проверки полномочий или доказательств не пройдены"
                if ru and api_key_status == "unavailable"
                else "unavailable; current authorization or evidence checks did not pass"
                if api_key_status == "unavailable"
                else "ключ не получен; причина: api_key_not_observed"
                if ru and candidate_findings
                else "key not obtained; reason: api_key_not_observed"
                if candidate_findings
                else "не получен"
                if ru
                else "not obtained"
            )
            authenticated_label = (
                "подтверждена"
                if ru and (login_confirmed or authenticated_session_confirmed)
                else "не подтверждена по сохранённой Login-диагностике"
                if ru
                else "confirmed"
                if login_confirmed or authenticated_session_confirmed
                else "not confirmed by saved Login diagnostics"
            )
            requests_label = (
                "; ".join(confirmed_requests)
                if confirmed_requests
                else "нет подтверждённых HTTP-операций"
                if ru
                else "no confirmed HTTP operations"
            )
            evidence_label = (
                f"сохранено HTTP-запросов: {http_evidence_count}"
                if ru
                else f"HTTP requests saved: {http_evidence_count}"
            )
            if request_total is None:
                total_label = (
                    "число запросов Run не подтверждено"
                    if ru
                    else "Run request total is unverified"
                )
            else:
                total_label = (
                    f"{request_total} ({'подтверждено' if request_total_exact else 'неполный счётчик'})"
                    if ru
                    else f"{request_total} ({'verified' if request_total_exact else 'incomplete count'})"
                )
            established = ", ".join(observed_resources) or (
                "ресурс не установлен" if ru else "no resource established"
            )
            remaining = (
                "независимая проверка ещё требуется; результат предварительный"
                if ru and candidate_findings
                else "independent review is still required; the result is preliminary"
                if candidate_findings
                else stop_reason
            )
            explain_unverified_author_link = bool(
                (
                    source_link_status
                    or author_candidate_reason_codes - {"foreign_candidate_ready"}
                )
                and not foreign_verification_started
            )
            if explain_unverified_author_link:
                if "author_identity_conflict" in author_candidate_reason_codes:
                    remaining = (
                        "Найдены противоречивые ссылки на автора, поэтому чужой аккаунт не выбран. Можно продолжить исследование других публикаций."
                        if ru
                        else "Conflicting author links were found, so no foreign account was selected. Continue by inspecting other publications."
                    )
                elif "author_is_current_principal" in author_candidate_reason_codes:
                    remaining = (
                        "Первая подходящая публикация принадлежит текущему пользователю; BeeScan продолжает проверку других публикаций для поиска чужого аккаунта."
                        if ru
                        else "The first suitable publication belongs to the current user; BeeScan continues through other publications to find a foreign account."
                    )
                elif "own_account_binding_missing" in author_candidate_reason_codes:
                    remaining = (
                        "Найдена ссылка на автора публикации, но подтверждённых данных о собственном приватном аккаунте пока недостаточно. Можно продолжить исследование других публикаций."
                        if ru
                        else "An author link was found, but there is not enough confirmed information about the owned private account yet. Continue by inspecting other publications."
                    )
                else:
                    remaining = (
                        "Найдена ссылка на автора публикации, но данных для проверки чужого аккаунта пока недостаточно. Можно продолжить исследование других публикаций."
                        if ru
                        else "An author link was found, but there is not enough evidence to check another account yet. Continue by inspecting other publications."
                    )
            if unverified_foreign_candidate and not foreign_verification_started:
                remaining = (
                    "Найдены данные другого пользователя, но пока не подтверждено, что это нужный аккаунт. Продолжаю поиск публикаций и ссылок автора."
                    if ru
                    else "Data for another user was found, but it is not yet confirmed as the requested account. Continuing to search publications and author links."
                )
            if (
                result.get("status") == "NO_MATCH"
                and result.get("complete") is not True
            ):
                remaining = (
                    "Проверенный идентификатор не дал доступа к чужим данным. Поиск целевого пользователя не завершён."
                    if ru
                    else "The checked identifier did not grant access to another user's data. The search for the requested user is incomplete."
                )
            if reason == "budget_exhausted" and budget_accounting is not None:
                used = budget_accounting["used_requests"]
                limit = budget_accounting["request_budget"]
                available = budget_accounting["available_requests"]
                budget_message = (
                    f"Бюджет исчерпан: использовано {used} из {limit} запросов; доступно {available}. Следующий шаг: продолжить оставшиеся разрешённые проверки в новом Run с одобренным бюджетом."
                    if ru
                    else f"Budget exhausted: {used} of {limit} requests used; {available} remain. Next: continue the remaining authorized checks in a new Run with an approved budget."
                )
                remaining = f"{remaining} {budget_message}"
            summary_lines = (
                [
                    "Итог исследования",
                    "Аутентификация: " + authenticated_label,
                    "Проверено: " + requests_label,
                    "Статус проверки: " + verification_label,
                    "Данные запросов: " + evidence_label,
                    "Всего запросов Run: " + total_label,
                    "Находка: " + finding_summary,
                    "Статус одноразовой выдачи: " + api_key_summary,
                    "Что установлено: " + established,
                    "Что осталось: " + remaining,
                ]
                if ru
                else [
                    "Investigation result",
                    "Authentication: " + authenticated_label,
                    "Checked: " + requests_label,
                    "Verification status: " + verification_label,
                    "Request records: " + evidence_label,
                    "Total Run requests: " + total_label,
                    "Finding: " + finding_summary,
                    "One-time API key reveal status: " + api_key_summary,
                    "Established: " + established,
                    "Remaining: " + remaining,
                ]
            )
            summary_lines.append(
                f"Продолжить: Case {case_id}, Run {invocation.run_id}"
                if ru
                else f"Continue from Case {case_id}, Run {invocation.run_id}"
            )
            if candidate_findings:
                summary_lines.append(
                    "Статус PortSwigger: CANDIDATE — это не VERIFIED и не означает, что лаборатория решена."
                    if ru
                    else "PortSwigger status: CANDIDATE — this is not VERIFIED and does not mean the lab is solved."
                )
                if api_key_status == "available":
                    summary_lines.append(
                        "Наблюдённый API key доступен только через защищённую одноразовую выдачу."
                        if ru
                        else "The observed API key is available only through the protected one-time reveal."
                    )
                elif api_key_status == "not_obtained":
                    summary_lines.append(
                        "API key целевого пользователя не получен; лаборатория не считается решённой."
                        if ru
                        else "The target user's API key was not obtained; the lab is not considered solved."
                    )
            if login_diagnostic is not None:
                login_attempts = []
                for label, field in (
                    ("Login POST", "login_post_status_code"),
                    ("authenticated GET", "authenticated_status_code"),
                ):
                    code = login_diagnostic.get(field)
                    if type(code) is int:
                        login_attempts.append(f"{label} HTTP {code}")
                if login_attempts:
                    summary_lines.append(
                        ("Login attempts: " if not ru else "Login-попытки: ")
                        + "; ".join(login_attempts)
                    )
            completion_message = {
                "id": completion_message_id,
                "sender": "host",
                "text": "\n".join(summary_lines),
                "timestamp": datetime.now(UTC).isoformat(),
                "type": "investigation",
                "source": invocation.run_id,
                "diagnostic": {
                    "access_guidance": access_guidance,
                    "outcome_details": {
                        "status": result.get("status"),
                        "reason_code": reason,
                        "evidence_authenticated": result.get("evidence_authenticated")
                        is True,
                        "evidence_refs": evidence_refs,
                        "http_evidence_count": http_evidence_count,
                        "request_count": request_total,
                        "request_count_exact": request_total_exact,
                        "api_key_result": {
                            "status": api_key_status,
                            "reason_code": api_key_reason,
                        },
                        "source_link_status": source_link_status,
                        "source_link_count": source_link_count,
                        "author_candidate_reason_codes": sorted(
                            author_candidate_reason_codes
                        ),
                        "budget_accounting": budget_accounting,
                        "authenticated_session_confirmed": authenticated_session_confirmed,
                        "step_budget_exhausted": step_budget_exhausted,
                        "authenticated_resources_checked": authenticated_resources_checked,
                        "foreign_verification_started": foreign_verification_started,
                        "login_authentication_status": (
                            login_diagnostic.get("login_authentication_status")
                            if login_diagnostic
                            else "UNCONFIRMED"
                        ),
                        "login_post_status_code": (
                            login_diagnostic.get("login_post_status_code")
                            if login_diagnostic
                            else None
                        ),
                        "authenticated_status_code": (
                            login_diagnostic.get("authenticated_status_code")
                            if login_diagnostic
                            else None
                        ),
                    },
                },
                **({"actions": reveal_actions} if reveal_actions else {}),
            }
            for attempt in range(3):
                if digest(nonce) in state["nonces"]:
                    break
                try:
                    self.append(state, "message", completion_message, nonce, actor)
                    break
                except PermissionError as error:
                    if str(error) != "conversation_revision_conflict" or attempt == 2:
                        raise
                    state = self.read(case_id, actor)

    def continue_login(self, invocation):
        binding = getattr(invocation, "conversation_binding", None)
        if binding is None:
            return
        case_id, _, actor = binding[:3]
        pending = self.pending_logins.get(case_id)
        if not pending or pending["run_id"] != invocation.run_id:
            return
        with self.lock(case_id, actor, wait=True):
            pending = self.pending_logins.get(case_id)
            if not pending or pending["run_id"] != invocation.run_id:
                return
            state = self.read(case_id, actor)
            context = state["context"]
            form = self.login_forms.get(case_id)
            result = self.host.inspect(invocation.run_id, actor)
            from beeagent_module.integrations.beescan.login_bootstrap import (
                execute_automatic_login,
            )

            try:
                if pending["expires"] <= time.monotonic():
                    raise PermissionError("login_credentials_expired")
                if pending["operator"] != actor["user_id"] or pending[
                    "context"
                ] != tuple(
                    context.get(key) for key in ("target", "scope", "authority")
                ):
                    raise PermissionError("login_context_changed")
                if not form or form.get("discovery_run") != invocation.run_id:
                    raise PermissionError("login_form_unavailable")
                if result.get("status") not in {
                    "PARTIAL",
                    "COMPLETED",
                    "INCONCLUSIVE",
                    "MATCH",
                    "CANDIDATE",
                    "NO_MATCH",
                }:
                    raise PermissionError("login_discovery_incomplete")
                pending["continuation_active"] = True
                self.running.discard(invocation.run_id)
                prior_runs = {item["run_id"] for item in state["runs"]}
                login_diagnostic = execute_automatic_login(
                    self, state, actor, *pending["credentials"]
                )
                self.pending_logins.pop(case_id, None)
                state = self.read(case_id, actor)
                child_runs = [
                    item for item in state["runs"] if item["run_id"] not in prior_runs
                ]
                child_run_id = child_runs[-1]["run_id"] if child_runs else None
                status = (
                    "login_confirmed_continuing"
                    if child_run_id
                    else "login_confirmed_continuation_unavailable"
                )
                self.append(
                    state,
                    "message",
                    {
                        "id": secrets.token_hex(16),
                        "sender": "host",
                        "text": "",
                        "timestamp": datetime.now(UTC).isoformat(),
                        "type": "login_outcome",
                        "source": child_run_id or invocation.run_id,
                        "diagnostic": {
                            "login_outcome": {
                                "status": status,
                                "source_run_id": invocation.run_id,
                                "run_id": child_run_id,
                            },
                            "access_guidance": {
                                "source_run_id": child_run_id or invocation.run_id,
                                "status": status,
                            },
                            **(
                                {"login_session_artifact": login_diagnostic}
                                if type(login_diagnostic) is dict
                                else {}
                            ),
                        },
                    },
                    "login-outcome:" + invocation.run_id,
                    actor,
                )
            except (
                OSError,
                ValueError,
                RuntimeError,
                KeyError,
                TypeError,
                AttributeError,
            ) as failure:
                reasons = {
                    "login_credentials_expired",
                    "login_context_changed",
                    "login_form_unavailable",
                    "login_discovery_incomplete",
                    "login_post_approval_required",
                    "login_post_not_confirmed",
                    "login_post_rejected",
                    "login_form_session_unavailable",
                    "login_principal_unconfirmed",
                    "login_session_unconfirmed",
                    "login_redirect_unapproved",
                    "login_request_budget_exceeded",
                    "login_cleanup_unverified",
                    "login_form_expired",
                }
                reason = (
                    str(failure)
                    if str(failure) in reasons
                    else "login_execution_unavailable"
                )
                retain_pending = (
                    reason == "login_post_approval_required"
                    and pending["expires"] > time.monotonic()
                    and pending["operator"] == actor["user_id"]
                    and pending["context"]
                    == tuple(
                        context.get(key) for key in ("target", "scope", "authority")
                    )
                    and form
                    and not form.get("consumed")
                    and form.get("expires", 0) > time.monotonic()
                )
                if retain_pending:
                    pending["run_id"] = None
                    pending["context_revision"] = state["context_revision"]
                else:
                    self.pending_logins.pop(case_id, None)
                session_reason = getattr(failure, "session_reason", None)
                session_diagnostic = getattr(failure, "session_diagnostic", None)
                if type(session_diagnostic) is not dict or set(session_diagnostic) != {
                    "artifact",
                    "source_run_id",
                    "source_sha256",
                }:
                    session_diagnostic = None
                if session_reason not in {
                    "request_count_unverified",
                    "anonymous_access_unconfirmed",
                    "anonymous_private_data_exposed",
                    "anonymous_identity_observed",
                    "anonymous_identity_ambiguous",
                    "anonymous_response_unconfirmed",
                    "authenticated_session_unproven",
                    "authenticated_status_unconfirmed",
                    "authenticated_body_missing",
                    "authenticated_principal_unconfirmed",
                }:
                    session_reason = None
                guidance = {
                    "login_credentials_expired": (
                        "The supplied credentials expired before Login could use "
                        "them. "
                        "Enter them again only if you want to retry."
                    ),
                    "login_form_session_unavailable": (
                        "Login did not run because its form session expired. Repeat "
                        "Discovery "
                        "to obtain a fresh form; credentials were not submitted."
                    ),
                    "login_post_approval_required": (
                        "Login did not run because current POST approval was "
                        "unavailable. "
                        "Credentials were not submitted; review the separate approval."
                    ),
                    "login_post_rejected": (
                        "The Login POST was rejected by the target. Check the "
                        "response and form before retrying; this alone does not prove "
                        "the password is wrong."
                    ),
                    "login_post_not_confirmed": (
                        "The Login POST outcome could not be confirmed. Review its "
                        "response "
                        "before deciding whether another attempt is appropriate."
                    ),
                    "login_form_unavailable": (
                        "Login did not run because its form is unavailable. Repeat "
                        "Discovery "
                        "with a current supported form; credentials were not "
                        "submitted."
                    ),
                    "login_redirect_unapproved": (
                        "The Login POST completed, but its redirect was not approved. "
                        "Review the allowed identity path; credentials are not being "
                        "requested again."
                    ),
                    "login_principal_unconfirmed": (
                        "The authenticated response did not confirm the selected "
                        "principal. "
                        "Do not enter credentials again; review the identity evidence."
                    ),
                    "login_session_unconfirmed": (
                        "The Login POST completed once, but the authenticated "
                        "session was not confirmed. Do not enter credentials again; "
                        "review the identity "
                        "path and anonymous-access evidence."
                    ),
                }.get(
                    reason,
                    "Login could not continue. Review the reported reason and "
                    "approval.",
                )
                session_guidance = {
                    "request_count_unverified": (
                        "The request count could not be verified."
                    ),
                    "anonymous_access_unconfirmed": (
                        "Anonymous access to the identity page was not proven "
                        "restricted."
                    ),
                    "anonymous_private_data_exposed": (
                        "The identity page exposed private data without Cookie. "
                        "Login remains unconfirmed; this observation does not "
                        "authorize a foreign-account request."
                    ),
                    "anonymous_identity_observed": (
                        "The anonymous response exposed an identity marker; "
                        "continuation was refused."
                    ),
                    "anonymous_identity_ambiguous": (
                        "The anonymous response contained ambiguous identity evidence; "
                        "continuation was refused."
                    ),
                    "anonymous_response_unconfirmed": (
                        "The anonymous response status did not support a safe "
                        "restriction assessment."
                    ),
                    "authenticated_session_unproven": (
                        "The same-path no-Cookie and Cookie comparison did not "
                        "confirm an authenticated session. The signed observations "
                        "were retained; no foreign-account request was sent."
                    ),
                    "authenticated_status_unconfirmed": (
                        "The authenticated identity request did not return an "
                        "accepted status."
                    ),
                    "authenticated_body_missing": (
                        "The authenticated identity response had no usable body."
                    ),
                    "authenticated_principal_unconfirmed": (
                        "The authenticated response did not structurally identify "
                        "the principal."
                    ),
                }.get(session_reason if type(session_reason) is str else "")
                if session_guidance:
                    guidance += " " + session_guidance
                post_status = getattr(failure, "post_status_code", None)
                if type(post_status) is int and 100 <= post_status <= 599:
                    guidance += f" HTTP status: {post_status}."
                post_not_performed = reason in {
                    "login_credentials_expired",
                    "login_context_changed",
                    "login_form_unavailable",
                    "login_discovery_incomplete",
                    "login_post_approval_required",
                    "login_form_session_unavailable",
                    "login_form_expired",
                    "login_identity_source_required",
                    "login_identity_path_unapproved",
                }
                outcome_status = (
                    "login_post_not_performed"
                    if post_not_performed
                    else "login_post_rejected"
                    if reason == "login_post_rejected"
                    else "login_session_unconfirmed"
                    if reason
                    in {"login_session_unconfirmed", "login_principal_unconfirmed"}
                    else "login_post_completed_unconfirmed"
                    if reason == "login_redirect_unapproved"
                    else "login_outcome_unconfirmed"
                )
                self.append(
                    state,
                    "message",
                    {
                        "id": secrets.token_hex(16),
                        "sender": "host",
                        "text": "Automatic login unavailable: "
                        + reason
                        + ". "
                        + guidance,
                        "timestamp": datetime.now(UTC).isoformat(),
                        "type": "login_outcome",
                        "source": invocation.run_id,
                        "diagnostic": {
                            "login_outcome": {
                                "status": outcome_status,
                                "source_run_id": invocation.run_id,
                                "run_id": None,
                                "reason": reason,
                                "session_reason": session_reason,
                                "post_performed": (
                                    False
                                    if post_not_performed
                                    else True
                                    if outcome_status
                                    in {
                                        "login_post_rejected",
                                        "login_session_unconfirmed",
                                        "login_post_completed_unconfirmed",
                                    }
                                    else None
                                ),
                                "post_status_code": post_status,
                            },
                            **(
                                {"login_session_artifact": session_diagnostic}
                                if session_diagnostic
                                else {}
                            ),
                            "access_guidance": {
                                "source_run_id": invocation.run_id,
                                "status": outcome_status,
                                "reason": reason,
                                "session_reason": session_reason,
                                "post_performed": (
                                    False
                                    if post_not_performed
                                    else True
                                    if outcome_status
                                    in {
                                        "login_post_rejected",
                                        "login_session_unconfirmed",
                                        "login_post_completed_unconfirmed",
                                    }
                                    else None
                                ),
                                "post_status_code": post_status,
                            },
                        },
                    },
                    "login-refused:" + invocation.run_id,
                    actor,
                )
            finally:
                pending["continuation_active"] = False

    def session_available(self, reference):
        binding = self.secrets.get(reference)
        return bool(binding and binding["expires"] > time.monotonic())
