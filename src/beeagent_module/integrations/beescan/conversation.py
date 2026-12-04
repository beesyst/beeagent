import fcntl
import hmac
import json
import os
import re
import secrets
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
_INLINE_CREDENTIAL = re.compile(
    r"(?i)\b(?:credentials?|login)[ \t]*[:=][ \t]*"
    r"[A-Za-z0-9._-]{1,128}:[^\s]{1,256}"
)
_INLINE_PAIR = re.compile(
    r"(?<![\w:/.-])(?=[A-Za-z0-9._-]*[A-Za-z])[A-Za-z0-9._-]{2,128}:"
    r"(?=[^\s:/@]*[A-Za-z])[^\s:/@]{2,256}(?![\w:/.-])"
)
_INLINE_SECRET = re.compile(
    r"(?i)\b(?:password|пароль|cookie|session(?:[ _-]?(?:id|token|value))?)[ \t]*[:=][ \t]*"
    r"(?!required\b|needed\b|available\b|provided\b|secure\b|form\b)[^\s]{1,4096}"
)
_INLINE_BEARER = re.compile(r"(?i)\bbearer[ \t]+[A-Za-z0-9._~+/=-]{8,4096}")
_URL_USERINFO = re.compile(r"(?i)\b(https?://)[^/\s@]+@")


def _case_title(message, locale):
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
    return None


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
        "test_principal_selection_required": (
            "Для IDOR/BOLA нужен утверждённый профиль Test access: + → Тестовый доступ.",
            "IDOR/BOLA requires an approved Test access profile: + → Test access.",
        ),
        "approved_test_access_unavailable": (
            "BLOCKED: утверждённый Test access для цели и оператора недоступен. Настройте профиль в политике хоста.",
            "BLOCKED: approved Test access for this Target and operator is unavailable. Configure a profile in host policy.",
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
        self.pending_logins = {}
        self.pending_sends = {}
        self.pending = {}
        self.running = set()
        self.terminal_running = set()
        self.locked_cases = ContextVar("beescan_locked_cases", default=frozenset())

    def observe_login_form(self, invocation, source, source_sha256, body, path):
        from beescan.domain.access_control import validate_resource_locator

        from beeagent_module.integrations.beescan.access_discovery import (
            GetLinks,
            observed_login_form_result,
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
            destination = urlsplit(urljoin(target + path, link))
            if (
                destination.scheme + "://" + destination.netloc != target
                or destination.query
                or destination.fragment
            ):
                continue
            try:
                validate_resource_locator(destination.path)
            except ValueError:
                continue
            if destination.path not in observed_paths:
                observed_paths.append(destination.path)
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
            _case_title(message, locale)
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
        transient = {"conversation_head_changed", "assessment_source_changed"}
        for attempt in range(3):
            try:
                return self._read(case_id, actor)
            except (PermissionError, ValueError) as failure:
                if str(failure) not in transient:
                    raise
                if attempt == 2:
                    if (
                        str(failure) != "conversation_head_changed"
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
                redactions.update(binding.get("credentials", ()))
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
                    "Ответ AI временно недоступен. Вопрос сохранён; попробуйте ещё раз."
                    if ru
                    else (
                        "AI response temporarily unavailable. Your "
                        "question is saved; please retry."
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

    def execute(self, action, payload, actor, *, locale=None):
        principal(self.host.reload_settings(), actor)
        if actor["role"] not in {"operator", "admin"}:
            raise PermissionError("conversation_operator_required")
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
                    auto_title = _case_title(payload.get("message", ""), locale)
                result_extra = self.send(state, payload, actor, locale=locale) or {}
            elif action == "beescan_access":
                self.access(state, payload, actor)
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
                self.investigate(state, payload, actor)
            else:
                raise ValueError("unsupported_conversation_action")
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

    def access(self, state, payload, actor):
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
        if payload["kind"] not in {"none", "bearer", "cookie", "credentials"}:
            raise ValueError("invalid_session_kind")
        context = deepcopy(state["context"])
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
        if payload["kind"] != "credentials":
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
        old_context = state["context"]
        for key in ("bearer", "cookie"):
            context.pop(key, None)
        state["context"] = context
        try:
            if payload["kind"] == "credentials":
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
        for key in ("bearer", "cookie"):
            self.secrets.pop(old_context.get(key), None)

    def send(self, state, payload, actor, *, locale=None, accepted=False):
        expected = {"case_id", "revision", "nonce", "message", "mode"}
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
            deferred = {**payload, "message": message}
            token = secrets.token_hex(16)
            self.pending_sends[state["case_id"]] = {
                "operator": actor["user_id"],
                "token": token,
            }
            try:
                self.host.executor.submit(
                    self._complete_send,
                    state["case_id"],
                    deferred,
                    dict(actor),
                    locale,
                    token,
                )
            except BaseException:
                pending = self.pending_sends.get(state["case_id"])
                if pending and pending["token"] == token:
                    self.pending_sends.pop(state["case_id"], None)
                raise
            return {"accepted_message": message}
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
        ][-4:]
        intent = None
        try:
            from beeagent_module.integrations.beescan.investigation import _ai

            result = _ai(
                self.host.reload_settings(),
                "conversation_intent",
                {
                    "message": message,
                    "target_saved": bool(context.get("target")),
                    "scope_present": bool(context.get("scope")),
                    "authority_present": bool(context.get("authority")),
                    "runs": runs,
                    "recent_operator_messages": history,
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["intent"],
                    "properties": {
                        "intent": {
                            "type": "string",
                            "enum": ["Ask", "Investigate", "Ambiguous/Unsupported"],
                        }
                    },
                },
                self.host.logger,
            )
            if (
                type(result) is dict
                and set(result) == {"intent"}
                and type(result["intent"]) is str
                and result["intent"] in {"Ask", "Investigate", "Ambiguous/Unsupported"}
            ):
                intent = result["intent"]
        except ImportError, OSError, RuntimeError, TimeoutError, ValueError:
            pass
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
                guidance = (
                    "Не удалось классифицировать сообщение. Задача сохранена; повторите запрос."
                    if ru
                    else "Intent classification is unavailable. Your task was saved; please retry."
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
                    "source": None,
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
                )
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
                    "dns_changed",
                    "test_principal_selection_required",
                    "approved_test_access_unavailable",
                    "session_capability_unavailable",
                    "web_dast_profile_unsupported",
                    "active_dast_not_approved",
                    "web_execution_unavailable",
                }
                reason_code = (
                    str(failure)
                    if str(failure) in allowed_reasons
                    else "unclassified_failure"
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

    def investigate(self, state, payload, actor, *, conversational=False):
        expected = {"case_id", "revision", "nonce", "task", "mode"}
        if "source_run_id" in payload and not conversational:
            expected.add("source_run_id")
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
            if not any(
                item["source_run_id"] == payload["source_run_id"]
                and item["task"] == payload["task"]
                for item in view["retry_actions"]
            ):
                raise PermissionError("investigation_action_source_changed")
        settings = self.host.reload_settings()
        principal(settings, actor, execute=True)
        if type(payload["mode"]) is not str or payload["mode"] not in PROFILES:
            raise ValueError("unsupported_mode")
        task = text(
            self.redact(
                text(
                    payload["task"],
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
        if not conversational:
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
        )
        try:
            result = self.host.start("beescan_start", child_payload, actor)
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
        processing = self.pending_sends.get(case_id, {}).get("operator") == actor[
            "user_id"
        ] or (
            (login := self.pending_logins.get(case_id))
            and login.get("operator") == actor["user_id"]
            and login.get("run_id") is not None
        )
        processing = bool(processing)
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
            if state["runs"][-1]["run_id"] in self.running:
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
                    execution_views[run["run_id"]] = records_for_run(
                        self.host, case_id, run, actor
                    )
                except OSError, ValueError:
                    graph_sources_verified = False
            active = run["run_id"] in self.running or child["status"] in {
                "RUNNING",
                "QUEUED",
            }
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
                    item["status"] in {"ERROR", "TIMEOUT", "REFUSED"} for item in stages
                )
            if all(
                item.get("request_count_exact") and type(item.get("requests")) is int
                for item in summary["runs"]
            ):
                summary["request_count"] = sum(
                    item["requests"] for item in summary["runs"]
                )
        if listing:
            return {
                "case_id": case_id,
                "run_id": case_id,
                "conversation": True,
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
        if offset is None:
            offset = max(0, (len(records) - 1) // 8 * 8)
        if type(offset) is not int or not 0 <= offset <= len(records):
            raise ValueError("invalid_message_page")
        messages = []
        for record in records[offset : offset + 8]:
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
            else:
                message = dict(item)
                if isinstance(message.get("text"), str):
                    message["text"] = self.redact(message["text"], actor)
            if child is not None:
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
        timeline = latest_view.get("timeline", []) if latest_view else []
        retry_actions = []
        context = state["context"]
        if (
            latest_run
            and latest_run["source_available"]
            and status not in {"RUNNING", "QUEUED"}
            and latest_run["target"] == context.get("target")
            and all(context.get(key) for key in ("target", "scope", "authority"))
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
                        "task": "Assess web security (fresh full retry)",
                        "case_id": case_id,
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
            "session_states": {
                kind: self.session_available(state["context"].get(kind))
                for kind in ("bearer", "cookie")
            }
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
            "next_actions": [],
            "next_action_reason": "case_archived"
            if metadata.get("archived", False)
            else "operator_required"
            if actor["role"] not in {"operator", "admin"}
            else "investigation_active"
            if status in {"RUNNING", "QUEUED"}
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
            "message_count": len(records),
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
        with self.lock(case_id, actor, wait=True):
            state = self.read(case_id, actor)
            nonce = "completion:" + invocation.run_id
            if digest(nonce) in state["nonces"]:
                return
            result = self.host.inspect(invocation.run_id, actor)
            self.append(
                state,
                "message",
                {
                    "id": secrets.token_hex(16),
                    "sender": "host",
                    "text": "Investigation "
                    + invocation.run_id
                    + ": "
                    + result["status"]
                    + "; requests: "
                    + str(result.get("request_count")),
                    "timestamp": datetime.now(UTC).isoformat(),
                    "type": "investigation",
                    "source": invocation.run_id,
                },
                nonce,
                actor,
            )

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
                execute_automatic_login(self, state, actor, *pending["credentials"])
                self.pending_logins.pop(case_id, None)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError) as failure:
                if (
                    pending["expires"] > time.monotonic()
                    and pending["operator"] == actor["user_id"]
                    and pending["context"]
                    == tuple(
                        context.get(key) for key in ("target", "scope", "authority")
                    )
                    and (not form or not form.get("consumed"))
                ):
                    pending["run_id"] = None
                    pending["context_revision"] = state["context_revision"]
                else:
                    self.pending_logins.pop(case_id, None)
                reasons = {
                    "login_credentials_expired",
                    "login_context_changed",
                    "login_form_unavailable",
                    "login_discovery_incomplete",
                    "login_post_approval_required",
                    "login_post_not_confirmed",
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
                guidance = {
                    "login_post_not_confirmed": "Check Test access credentials and retry.",
                    "login_form_session_unavailable": "Repeat login after a session-bound form is available.",
                    "login_post_approval_required": "Check login approval or use Test access.",
                    "login_form_unavailable": "Repeat discovery with a supported login form.",
                    "login_principal_unconfirmed": "Use Test access with a confirmed principal.",
                    "login_session_unconfirmed": "Use Test access with a confirmed session.",
                }.get(reason, "Check approval or use Test access.")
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
                        "type": "refused",
                        "source": invocation.run_id,
                    },
                    "login-refused:" + invocation.run_id,
                    actor,
                )

    def session_available(self, reference):
        binding = self.secrets.get(reference)
        return bool(binding and binding["expires"] > time.monotonic())
