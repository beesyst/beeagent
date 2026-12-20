import re
import time
from copy import deepcopy
from urllib.parse import urlencode

from beeagent_module.integrations.beescan.web import principal

_CONTEXT_LABELS = {
    "target": ("Цель", "Target"),
    "scope": ("Область", "Scope"),
    "authority": ("Разрешение", "Authority reference"),
    "principal": ("Тестовый участник", "Test principal"),
    "observation": ("Наблюдение", "Observation"),
    "mode": ("Уровень", "Effort"),
    "profile": ("Профиль", "Profile"),
    "bearer": ("Bearer", "Bearer"),
    "cookie": ("Cookie", "Cookie"),
}


_STATUS_LABELS = {
    "READY": ("Не запускалось", "Not started"),
    "QUEUED": ("В очереди", "Queued"),
    "RUNNING": ("Выполняется", "Running"),
    "COMPLETED": ("Завершено", "Completed"),
    "PARTIAL": ("Частично", "Partial"),
    "INCONCLUSIVE": ("Недостаточно данных", "Inconclusive"),
    "CANDIDATE": ("Кандидат", "Candidate"),
    "MATCH": ("Совпадение", "Match"),
    "NO_MATCH": ("Совпадений нет", "No match"),
    "ERROR": ("Ошибка", "Error"),
    "REFUSED": ("Отклонено", "Refused"),
    "TIMEOUT": ("Истекло время", "Timed out"),
    "UNAVAILABLE": ("Недоступно", "Unavailable"),
}
_STATUS_TONES = {
    "RUNNING": "blue",
    "COMPLETED": "green",
    "MATCH": "green",
    "NO_MATCH": "secondary",
    "PARTIAL": "yellow",
    "CANDIDATE": "yellow",
    "INCONCLUSIVE": "yellow",
    "TIMEOUT": "yellow",
    "REFUSED": "red",
    "ERROR": "red",
}


def status_label(status, ru):
    return _STATUS_LABELS.get(status, _STATUS_LABELS["UNAVAILABLE"])[0 if ru else 1]


def results_href(run_id, locale):
    return "/beescan/cases/" + run_id + "?" + urlencode({"lang": locale})


def case_href(case_id, locale, severity=None, *, tab=None):
    query = {"lang": locale}
    if severity:
        query["severity"] = severity
    if tab:
        query["tab"] = tab
    return "/beescan/cases/" + case_id + "?" + urlencode(query)


def observation_text(item):
    lines = [
        item["endpoint"] + " | " + ", ".join(item["parameters"]),
        item["profile"] + ": " + item["status"] + " / " + item["reason"],
        "Source: " + ", ".join(item["references"]),
        "Evidence: " + item["run_id"] + " / " + item["evidence_ref"],
    ]
    for control in item["controls"]:
        if "index" in control:
            lines.append(
                str(control["index"])
                + " "
                + control["role"]
                + " / "
                + control["technique"]
                + ": HTTP "
                + str(control["status_code"])
                + "; oracle="
                + str(control["oracle"])
            )
        else:
            lines.append(
                control["slot"]
                + ": "
                + ", ".join(
                    key + "=" + str(value)
                    for key, value in control.items()
                    if key not in {"slot", "evidence_ref"}
                )
            )
    if item.get("missing_control_indexes"):
        lines.append("Incomplete controls: " + str(item["missing_control_indexes"]))
    return "\n".join(lines)


def execution_name(item, ru):
    names = {
        "discovery": "Разведка" if ru else "Discovery",
        "investigation": "Исследование" if ru else "Investigation",
        "verification": "Проверка" if ru else "Verification",
        "finalization": "Исследование" if ru else "Investigation",
    }
    name = names[item["kind"]]
    if item["kind"] == "verification" and item.get("provider"):
        name = (
            "IDOR verifier"
            if item["provider"] == "idor_verifier"
            else item["provider"].upper()
            if item["provider"] == "zap"
            else item["provider"]
        )
    return name


def execution_card(item, case_id, segment_id, ru):
    metrics = []
    for key, label in (
        ("checks", "Проверки" if ru else "Checks"),
        ("requests", "HTTP-запросы" if ru else "HTTP requests"),
    ):
        if key == "requests":
            count = item.get(key)
            verified = item.get("request_count_verified") is True
            value = (
                f"{count} · {'подтверждено' if ru else 'verified'}"
                if type(count) is int and verified
                else f"{count} · {'точность не подтверждена' if ru else 'accuracy unverified'}"
                if type(count) is int
                else "Точность не подтверждена"
                if ru
                else "Accuracy unverified"
            )
            metrics.append({"label": label, "value": value})
        elif item.get(key) is not None:
            metrics.append({"label": label, "value": str(item[key])})
    progress = None
    if item["status"] in {"QUEUED", "RUNNING"}:
        if item.get("checks_total") and 0 <= item["checks"] <= item["checks_total"]:
            progress = {"completed": item["checks"], "total": item["checks_total"]}
        else:
            progress = {"completed": None, "total": None}
    outcome = item.get("outcome")
    tone_status = (
        outcome if item["status"] == "COMPLETED" and outcome else item["status"]
    )
    return {
        "kind": "execution",
        "id": item["id"],
        "sender": "host",
        "name": execution_name(item, ru),
        "text": "",
        "status": status_label(item["status"], ru),
        "timestamp": item.get("started_at", ""),
        "execution": {
            "outcome": status_label(item["outcome"], ru) if item.get("outcome") else "",
            "tone": _STATUS_TONES.get(tone_status, "secondary"),
            "duration_ms": item.get("duration_ms"),
            "progress": progress,
            "metrics": metrics,
            "inspector_href": "/api/beescan/execution?"
            + urlencode(
                {
                    "case_id": case_id,
                    "run_id": segment_id,
                    "execution_id": item["id"],
                    "lang": "ru" if ru else "en",
                }
            ),
        },
    }


def execution_inspector(item, case_id, segment_id, ru):
    sections = {}
    unavailable = "Недоступно" if ru else "Unavailable"

    def add(section, label, value, **extra):
        if value is not None:
            sections.setdefault(section, []).append(
                {"label": label, "value": str(value), **extra}
            )

    add("overview", "Статус" if ru else "Status", status_label(item["status"], ru))
    tool = execution_name(item, ru)
    add("overview", "Инструмент" if ru else "Tool", tool)
    add(
        "overview",
        "Результат проверки" if ru else "Verification outcome",
        status_label(item["outcome"], ru) if item.get("outcome") else None,
    )
    add(
        "overview",
        "Длительность, с" if ru else "Duration, s",
        f"{item['duration_ms'] / 1000:.2f}".replace(".", "," if ru else ".")
        if item.get("duration_ms") is not None
        else unavailable,
    )
    for key, label in (
        ("started_at", "Начало" if ru else "Started"),
        ("ended_at", "Окончание" if ru else "Ended"),
        ("observed_at", "Запись жизненного цикла" if ru else "Lifecycle record"),
    ):
        if item.get(key):
            value = item[key]
            if key == "observed_at":
                if value == item.get("started_at"):
                    continue
                label += " · " + status_label(item["event_status"], ru)
            add("events", label, value, format="timestamp")
    if not any(item.get(key) for key in ("started_at", "ended_at", "observed_at")):
        add("events", "Время исполнения" if ru else "Execution timestamps", unavailable)
    for step in item.get("steps", []):
        add(
            "events",
            "Захват HTTP" if ru else "HTTP capture",
            step["phase"] + " · " + step["status"],
        )
    add(
        "technical",
        "Код диагностики хоста" if ru else "Host diagnostic code",
        item.get("reason"),
    )
    add(
        "technical",
        "Этап сетевого посредника" if ru else "Network mediator phase",
        item.get("mediator_phase"),
    )
    add(
        "technical",
        "Категория сетевой ошибки" if ru else "Network error category",
        item.get("mediator_error"),
    )
    for key, label in (
        ("requests", "HTTP-запросы" if ru else "HTTP requests"),
        ("checks", "Выполненные проверки" if ru else "Completed checks"),
        ("checks_total", "Всего проверок" if ru else "Total checks"),
    ):
        add("checks", label, item.get(key))
    for code, count in sorted(item.get("response_counts", {}).items()):
        add("checks", f"HTTP {code}", count)
    for key, label in (
        ("provider", "Провайдер" if ru else "Provider"),
        ("provider_version", "Версия провайдера" if ru else "Provider version"),
        ("profile", "Профиль" if ru else "Profile"),
        (
            "request_budget",
            ("Лимит запросов исследования" if ru else "Investigation request budget")
            if item["kind"] == "discovery"
            else ("Лимит запросов" if ru else "Request budget"),
        ),
        ("artifact", "Подписанный артефакт" if ru else "Authenticated artifact"),
        ("artifact_sha256", "SHA-256 артефакта" if ru else "Artifact SHA-256"),
    ):
        add("technical", label, item.get(key))
    if item.get("endpoint_path"):
        add("technical", "Endpoint", item["endpoint_path"])
    if item.get("parameter_names"):
        add(
            "technical",
            "Параметры" if ru else "Parameters",
            ", ".join(item["parameter_names"]),
        )
    if item.get("profile") in {
        "traversal-nonrecursive-v1",
        "traversal-start-prefix-v1",
    }:
        add(
            "technical",
            "Обоснование профиля" if ru else "Profile selection",
            "Проверка выбрана для наблюдаемого параметра; соответствие технике лаборатории не установлено."
            if ru
            else "The verification was selected for an observed parameter; technique suitability is not established.",
        )
        add(
            "checks",
            "Критерий подтверждения" if ru else "Positive criterion",
            "Положительный oracle в проверочном ответе при корректных отрицательных controls."
            if ru
            else "A positive oracle in a comparison response with valid negative controls.",
        )
    if item.get("fallback_budget_exhausted"):
        add(
            "technical",
            "Причина неполной проверки" if ru else "Partial verification reason",
            "Бюджет запросов исчерпан до дополнительной серии контрольных запросов."
            if ru
            else "The request budget was exhausted before additional control requests.",
        )
        add(
            "technical",
            "Следующий шаг" if ru else "Next step",
            "Повторить проверку только с действующим разрешением и достаточным бюджетом."
            if ru
            else "Retry verification only with valid authorization and a sufficient budget.",
        )
    cleanup = item.get("cleanup")
    if cleanup is not None:
        add(
            "technical",
            "Очистка подтверждена" if ru else "Cleanup verified",
            ("Да" if cleanup else "Нет") if ru else ("Yes" if cleanup else "No"),
        )
    for label, value in (
        ("Кейс" if ru else "Case", case_id),
        ("Запуск исследования" if ru else "Investigation run", segment_id),
        ("Исполнение" if ru else "Execution run", item["run_id"]),
        ("Действие" if ru else "Action", item.get("action_id")),
        ("Исходный запуск" if ru else "Source run", item.get("source_run_id")),
    ):
        add("connections", label, value, copy=True)
    for ref in item.get("evidence_refs", []):
        add("connections", "Доказательство" if ru else "Evidence", ref, copy=True)
    if item.get("http_records"):
        add(
            "connections",
            "HTTP-наблюдения" if ru else "HTTP observations",
            "Network",
            href="/beescan?"
            + urlencode(
                {
                    "tab": "network",
                    "run_id": case_id,
                    "execution_run": segment_id,
                    "lang": "ru" if ru else "en",
                }
            ),
        )
    if item.get("artifact"):
        add(
            "connections",
            "Связанные результаты" if ru else "Related results",
            "Review / Report",
            href=case_href(case_id, "ru" if ru else "en"),
        )
    result = {"id": item["id"], "sections": sections}
    if item.get("controls"):
        roles = {
            "baseline": "Базовый" if ru else "Baseline",
            "negative": "Отрицательный" if ru else "Negative control",
            "comparison": "Сравнение" if ru else "Comparison",
        }
        result["checks_table"] = {
            "columns": [
                "№",
                "Тип" if ru else "Type",
                "HTTP",
                "Сигнал" if ru else "Oracle",
            ],
            "rows": [
                [
                    str(index),
                    roles.get(control.get("role"), unavailable),
                    str(control["status_code"]),
                    ("Есть" if ru else "Positive")
                    if control["oracle"]
                    else ("Нет" if ru else "Negative"),
                ]
                for index, control in enumerate(item["controls"], 1)
            ],
        }
    return result


def presentation(view, locale="en", actor_role="viewer"):
    ru = locale == "ru"
    context = []
    severity = []
    latest = view.get("latest_investigation")
    target = view["context"].get("target")
    summary = view["summary"]
    unavailable = "Недоступно" if ru else "Unavailable"
    results = case_href(view["case_id"], locale) if latest else None
    latest_source = latest.get("run_id") if type(latest) is dict else None
    latest_authenticated = type(latest) is dict and latest.get("authenticated") is True

    def metric(identity, label, value, href=None):
        item = {"id": identity, "label": label, "value": str(value), "detail": ""}
        if href:
            item["href"] = href
        context.append(item)

    if target:
        metric("target", "Цель" if ru else "Target", target, results)
    if latest:
        metric(
            "status",
            "Статус кейса" if ru else "Case status",
            status_label(view["status"], ru),
            results,
        )
        for key, label in (
            ("execution_count", "Исполнения" if ru else "Executions"),
            ("request_count", "HTTP-запросы" if ru else "HTTP requests"),
            ("execution_errors", "Ошибки исполнения" if ru else "Execution errors"),
        ):
            value = summary.get(key)
            if key != "request_count" or value is not None:
                metric(key, label, value if value is not None else unavailable, results)
        findings = summary.get("findings", [])
        if latest_authenticated and summary.get("findings_complete"):
            verified = sum(
                item.get("review_disposition") == "verified" for item in findings
            )
            candidates = sum(
                item.get("review_disposition") in (None, "candidate")
                for item in findings
            )
            metric(
                "candidates", "Кандидаты" if ru else "Candidates", candidates, results
            )
            metric(
                "verified",
                "Подтверждённые" if ru else "Verified findings",
                verified,
                results,
            )
            for level, tone in (("high", "red"), ("medium", "yellow"), ("low", "blue")):
                matching = [item for item in findings if item.get("severity") == level]
                entry = {
                    "id": level,
                    "label": level.title(),
                    "value": str(len(matching)),
                    "detail": "",
                    "tone": tone,
                }
                entry["href"] = (
                    results_href(view["case_id"], locale)
                    + "&"
                    + urlencode({"severity": level})
                )
                severity.append(entry)
        else:
            metric("findings", "Находки" if ru else "Findings", unavailable, results)
        if view["status"] in {"QUEUED", "RUNNING"} and not latest_authenticated:
            metric(
                "authentication",
                "Аутентификация" if ru else "Authentication",
                "Вход ещё не подтверждён." if ru else "not yet authenticated",
                results,
            )
        reasons = {
            "case_archived": ("Кейс в архиве.", "The case is archived."),
            "operator_required": (
                "Требуется роль оператора.",
                "An operator role is required.",
            ),
            "investigation_active": (
                "Дождитесь завершения текущего исследования.",
                "Wait for the current investigation to finish.",
            ),
            "no_authenticated_source": (
                "Для продолжения нет подтверждённого источника.",
                "Continuing requires an authenticated source.",
            ),
            "target_context_changed": (
                "Цель изменилась. Продолжение недоступно.",
                "The target changed. Continuing is unavailable.",
            ),
            "source_bound_continuation_unavailable": (
                "Продолжение с сохранёнными доказательствами недоступно.",
                "Resuming with saved evidence is unavailable.",
            ),
        }
        reason_code = view.get("next_action_reason")
        reason = reasons.get(reason_code)
        if reason:
            metric(
                "next", "Следующий шаг" if ru else "Next step", reason[0 if ru else 1]
            )
    messages = []
    for message in view["messages"]:
        if message.get("executions"):
            messages.extend(
                execution_card(item, view["case_id"], message["source"], ru)
                for item in message["executions"]
            )
        if message.get("investigation"):
            run = message["investigation"]
            is_latest_investigation = (
                latest_source is None or message.get("source") == latest_source
            )
            diagnostic = message.get("diagnostic")
            guidance = (
                diagnostic.get("access_guidance") if type(diagnostic) is dict else None
            )
            access_guidance_only = (
                type(guidance) is dict
                and guidance.get("status") == "access_required_login_form_observed"
            )
            terminal = run["status"] not in {"QUEUED", "RUNNING"}
            run_authenticated = run.get("authenticated") is True
            active_execution = any(
                item.get("status") in {"QUEUED", "RUNNING"}
                for item in message.get("executions", [])
            )
            if message.get("type") == "run" and (
                run.get("has_conclusion") or not terminal or active_execution
            ):
                continue
            outcome = (
                (
                    "Несанкционированный доступ не подтверждён"
                    if ru
                    else "Unauthorized access was not confirmed"
                )
                if terminal and run_authenticated and run["status"] == "NO_MATCH"
                else {
                    "verified": (
                        "Есть подтверждённая находка",
                        "Contains a verified finding",
                    ),
                    "candidate": ("Требуется проверка находки", "Finding needs review"),
                    "not_established": (
                        "Недостаточно доказательств для подтверждения уязвимости",
                        "Insufficient evidence to verify the vulnerability",
                    ),
                }[run["vulnerability"]][0 if ru else 1]
                if terminal and run_authenticated
                else ""
            )
            if is_latest_investigation and not access_guidance_only:
                messages.append(
                    {
                        "kind": "result",
                        "id": "result-" + message["source"],
                        "sender": "host",
                        "name": "Результат этапа" if ru else "Stage result",
                        "status": status_label(run["status"], ru),
                        "text": "",
                        "timestamp": message["timestamp"],
                        "result": {
                            "tone": _STATUS_TONES.get(run["status"], "secondary"),
                            "outcome": outcome,
                            "href": case_href(view["case_id"], locale),
                        },
                    }
                )
            summary_message = None
            if (
                is_latest_investigation
                and not access_guidance_only
                and type(message.get("text")) is str
                and message["text"].strip()
            ):
                summary_message = {
                    "id": message.get("id")
                    or "investigation-summary-" + message["source"],
                    "sender": message.get("sender", "host"),
                    "name": "Итог исследования" if ru else "Investigation summary",
                    "status": "",
                    "text": message["text"],
                    "timestamp": message.get("timestamp", ""),
                }
                actions = message.get("actions")
                if (
                    summary_message["sender"] == "host"
                    and actor_role in {"operator", "admin"}
                    and type(actions) is list
                    and len(actions) <= 3
                    and all(
                        type(action) is dict
                        and type(action.get("action_id")) is str
                        and re.fullmatch(
                            r"[A-Za-z][A-Za-z0-9_-]{0,63}", action["action_id"]
                        )
                        and type(action.get("label")) is str
                        and len(action["label"]) <= 256
                        and type(action.get("disabled")) is bool
                        and type(action.get("args")) is dict
                        and len(action["args"]) <= 10
                        and all(
                            type(key) is str
                            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", key)
                            and type(value) is str
                            and len(value) <= 4096
                            for key, value in action["args"].items()
                        )
                        and action.get("fields") == []
                        and action.get("result_field") == "api_key"
                        and action.get("canvas_safe") is True
                        for action in actions
                    )
                ):
                    summary_message["actions"] = deepcopy(actions)
                    for action in summary_message["actions"]:
                        if action.get("action_id") != "beescan_idor_result_reveal":
                            continue
                        result_state = action.pop("result_state", "not_obtained")
                        labels = {
                            "available": (
                                "Получить API key один раз",
                                "Reveal API key once",
                            ),
                            "expired": (
                                "API key не сохранён · срок выдачи истёк; подтвердите новую проверку",
                                "API key not saved · reveal expired; approve a new verification",
                            ),
                            "used": (
                                "Одноразовая выдача API key использована",
                                "One-time API key reveal used",
                            ),
                            "not_obtained": (
                                "API key не получен · явно подтвердите новую проверку",
                                "API key not obtained · explicitly approve a new verification",
                            ),
                            "unavailable": (
                                "API key недоступен · повторите чтение сохранённого кейса",
                                "API key unavailable · retry reading the saved Case",
                            ),
                        }
                        if result_state not in labels:
                            result_state = "not_obtained"
                        action["disabled"] = result_state != "available"
                        action["label"] = labels[result_state][0 if ru else 1]
                        summary_prefix = (
                            "Статус одноразовой выдачи: "
                            if ru
                            else "One-time API key reveal status: "
                        )
                        previous_prefixes = (
                            "Статус одноразовой выдачи: ",
                            "One-time API key reveal status: ",
                        )
                        for previous_prefix in previous_prefixes:
                            if previous_prefix in summary_message["text"]:
                                summary_message["text"] = re.sub(
                                    r"(?m)^" + re.escape(previous_prefix) + r".*$",
                                    summary_prefix
                                    + labels[result_state][0 if ru else 1],
                                    summary_message["text"],
                                )
                                break
            guidance_is_historical = (
                terminal
                and isinstance(guidance, dict)
                and guidance.get("source_run_id") == message["source"]
                and guidance.get("status")
                in {
                    "access_required_login_form_observed",
                    "session_principal_unconfirmed",
                    "session_confirmed_own_source_absent",
                }
            )
            guidance_is_current = guidance_is_historical and guidance == view.get(
                "access_guidance"
            )
            if guidance_is_historical and isinstance(guidance, dict):
                guidance_text = {
                    "access_required_login_form_observed": (
                        "Анонимное исследование завершено. Найдена форма входа. "
                        "Для продолжения добавьте разрешённую учётную запись через "
                        "«Тестовый доступ»."
                        if ru
                        else "Anonymous discovery is complete. A Login form was found. "
                        "Add an authorized account with Test Access to continue."
                    ),
                    "session_principal_unconfirmed": (
                        "Личность или ограничение анонимного доступа не подтверждены. "
                        "Проверьте доказательства входа; пароль не вводите повторно."
                        if ru
                        else "The principal or anonymous access restriction was not "
                        "confirmed. Review Login evidence; do not re-enter credentials."
                    ),
                    "session_confirmed_own_source_absent": (
                        "Сессия подтверждена, но собственный объект не найден. "
                        "Для продолжения нужны доказательства владения объектом."
                        if ru
                        else "The session is confirmed, but no owned object was found. "
                        "Continuation requires ownership evidence."
                    ),
                }[guidance["status"]]
                if summary_message is None:
                    summary_message = {
                        "id": message.get("id")
                        or "access-guidance-" + message["source"],
                        "sender": "host",
                        "name": "Итог исследования" if ru else "Investigation summary",
                        "status": "",
                        "text": "",
                        "timestamp": message.get("timestamp", ""),
                    }
                if summary_message["text"]:
                    summary_message["text"] += "\n\n" + guidance_text
                else:
                    summary_message["text"] = guidance_text
                if (
                    guidance_is_current
                    and guidance["status"] == "access_required_login_form_observed"
                ):
                    summary_message["menu_action"] = "access"
            if (
                is_latest_investigation
                and not access_guidance_only
                and terminal
                and run_authenticated
                and run["status"] == "NO_MATCH"
            ):
                if summary_message is None:
                    summary_message = {
                        "id": "no-match-next-step-" + message["source"],
                        "sender": "host",
                        "name": "Следующий шаг" if ru else "Next step",
                        "status": "",
                        "text": "",
                        "timestamp": message.get("timestamp", ""),
                    }
                next_step = (
                    "Если проверялся не тот объект, добавьте разрешённый источник с идентификатором владельца и повторите сравнительную проверку."
                    if ru
                    else "If this was not the intended object, add an authorized source that identifies its owner and repeat the comparative check."
                )
                summary_message["text"] = (
                    summary_message["text"] + "\n\n" + next_step
                    if summary_message["text"]
                    else next_step
                )
            if summary_message is not None:
                messages.append(summary_message)
        elif message.get("type") == "login_outcome":
            diagnostic = message.get("diagnostic")
            outcome = (
                diagnostic.get("login_outcome") if type(diagnostic) is dict else None
            )
            if type(outcome) is dict:
                status = outcome.get("status")
                reason = outcome.get("reason")
                session_reason = outcome.get("session_reason")
                status = status if type(status) is str else ""
                reason = reason if type(reason) is str else ""
                session_reason = session_reason if type(session_reason) is str else ""
                if status in {
                    "login_verification_running",
                    "login_confirmed_continuing",
                }:
                    continue
                text = {
                    "login_post_not_performed": (
                        {
                            "login_post_approval_required": (
                                "Login POST не отправлен: нет действующего разрешения. "
                                "Учётные данные не отправлялись."
                            ),
                            "login_credentials_expired": (
                                "Срок действия учётных данных истёк до входа. Для нового "
                                "разрешённого Login потребуется повторный ввод."
                            ),
                            "login_form_session_unavailable": (
                                "Сессия формы Login истекла до отправки. Повторите "
                                "разведку; учётные данные не отправлялись."
                            ),
                            "login_form_expired": (
                                "Форма Login устарела. Повторите разведку и подтвердите "
                                "новую привязку формы."
                            ),
                        }.get(
                            reason,
                            "Login POST не выполнялся. Проверьте форму и разрешение.",
                        )
                        if ru
                        else {
                            "login_post_approval_required": (
                                "Login POST was not sent because current approval is "
                                "missing. Credentials were not submitted."
                            ),
                            "login_credentials_expired": (
                                "Credentials expired before Login. A new authorized "
                                "attempt requires new operator input."
                            ),
                            "login_form_session_unavailable": (
                                "The Login form session expired before submission. "
                                "Repeat discovery; credentials were not submitted."
                            ),
                            "login_form_expired": (
                                "The Login form expired. Repeat discovery and confirm "
                                "the new form binding."
                            ),
                        }.get(
                            reason,
                            "Login POST was not performed. Review the form and approval.",
                        )
                    ),
                    "login_post_rejected": (
                        "Login POST отклонён. Проверьте ответ и форму; это не "
                        "доказывает, что пароль неверен."
                        if ru
                        else "The Login POST was rejected. Review the response and form; "
                        "this alone does not prove the password is wrong."
                    ),
                    "login_session_unconfirmed": (
                        "Учётные данные использованы. Сессия не подтверждена. "
                        "Не вводите пароль повторно; проверьте безопасную диагностику Login."
                        if ru
                        else "Credentials were used. The session is not confirmed. "
                        "Do not enter credentials again; review the safe Login diagnostic."
                    ),
                    "login_post_completed_unconfirmed": (
                        "Login POST выполнен, но разрешённое продолжение не подтверждено. "
                        "Не повторяйте вход автоматически."
                        if ru
                        else "The Login POST completed, but authorized continuation "
                        "was not confirmed. Do not retry Login automatically."
                    ),
                    "login_outcome_unconfirmed": (
                        "Результат Login не подтверждён. Не повторяйте POST автоматически; "
                        "проверьте подписанную диагностику."
                        if ru
                        else "The Login outcome was not confirmed. Do not repeat the POST "
                        "automatically; review the signed diagnostic."
                    ),
                    "login_verification_running": (
                        "Проверка Login выполняется. Аутентифицированное исследование "
                        "ещё не началось."
                        if ru
                        else "Login verification is running. Authenticated research has "
                        "not started."
                    ),
                    "login_confirmed_continuing": (
                        "Login подтверждён, исследование продолжено в связанном Run."
                        if ru
                        else "Login was confirmed; authenticated research continued in the linked Run."
                    ),
                    "login_confirmed_continuation_unavailable": (
                        "Login подтверждён, но исследование не запущено. Проверьте "
                        "разрешение и привязку Case."
                        if ru
                        else "Login was confirmed, but research did not start. Review "
                        "the Case authorization and binding."
                    ),
                }.get(
                    status,
                    "Результат Login недоступен."
                    if ru
                    else "Login outcome unavailable.",
                )
                if (
                    status == "login_session_unconfirmed"
                    and session_reason == "anonymous_private_data_exposed"
                ):
                    text = (
                        "Вход не подтверждён: при проверке без Cookie обнаружены "
                        "признаки приватных данных. Проверка чужого аккаунта не выполнялась"
                        if ru
                        else "Login was not confirmed: private-data indicators were found "
                        "in the check without Cookie. No foreign-account check was performed."
                    )
                if (
                    status == "login_post_rejected"
                    and type(outcome.get("post_status_code")) is int
                ):
                    text += (
                        f" HTTP {outcome['post_status_code']}."
                        if not ru
                        else f" HTTP {outcome['post_status_code']}."
                    )
                elif (
                    status == "login_session_unconfirmed"
                    and session_reason
                    and session_reason != "anonymous_private_data_exposed"
                ):
                    text += " " + {
                        "anonymous_access_unconfirmed": (
                            "Анонимное ограничение не подтверждено."
                            if ru
                            else "Anonymous access restriction was not confirmed."
                        ),
                        "anonymous_private_data_exposed": (
                            "Анонимный ответ содержит признаки приватных данных; Login-сессия не подтверждена. Это наблюдение не разрешает запрос к чужому аккаунту."
                            if ru
                            else "The anonymous response contains private-data indicators; the Login session is unproven. This observation does not authorize a foreign-account request."
                        ),
                        "anonymous_identity_observed": (
                            "Ожидаемый identity marker виден анонимно; cookie-bound Login-сессия не подтверждена."
                            if ru
                            else "The expected identity marker is visible anonymously; the cookie-bound Login session is unproven."
                        ),
                        "authenticated_session_unproven": (
                            "Не подтверждена привязка identity к отправленному Cookie."
                            if ru
                            else "Identity was not proven to be bound to the sent Cookie."
                        ),
                        "authenticated_principal_unconfirmed": (
                            "Principal не подтверждён ответом identity."
                            if ru
                            else "The identity response did not confirm the principal."
                        ),
                    }.get(session_reason, "")
                item = {
                    key: message[key]
                    for key in ("id", "sender", "timestamp")
                    if key in message
                }
                item.update(
                    name="Вход" if ru else "Login",
                    status=(
                        (
                            "Подтверждён"
                            if status == "login_confirmed_continuing"
                            else "Не подтверждён"
                        )
                        if ru
                        else (
                            "Confirmed"
                            if status == "login_confirmed_continuing"
                            else "Unconfirmed"
                        )
                    ),
                    text=text,
                )
                session_diagnostic = message.get("login_session_diagnostic")
                if (
                    type(session_diagnostic) is dict
                    and session_diagnostic.get("diagnostic_verified") is True
                    and session_diagnostic.get("login_authentication_status")
                    == "CONFIRMED"
                    and session_diagnostic.get("authenticated_session_status")
                    == "CONFIRMED"
                    and session_diagnostic.get("authenticated_identity_confirmed")
                    is True
                    and session_diagnostic.get("authenticated_body_present") is True
                ):
                    login_lines = ["Login подтверждён" if ru else "Login confirmed"]
                    principal = view["context"].get("principal")
                    if type(principal) is str and principal:
                        login_lines.append(
                            ("Участник: " if ru else "Participant: ") + principal
                        )
                    post_code = session_diagnostic.get("login_post_status_code")
                    post_path = session_diagnostic.get("login_source_path")
                    if type(post_code) is int and type(post_path) is str:
                        login_lines.append(f"POST {post_path}: HTTP {post_code}")
                    authenticated_request = session_diagnostic.get(
                        "authenticated_request"
                    )
                    if type(authenticated_request) is dict:
                        get_code = authenticated_request.get("status_code")
                        get_path = authenticated_request.get("request_path")
                        if type(get_code) is int and type(get_path) is str:
                            login_lines.append(f"GET {get_path}: HTTP {get_code}")
                    login_lines.append(
                        "Сессия: подтверждена" if ru else "Session: confirmed"
                    )
                    if outcome.get("status") == "login_confirmed_continuing":
                        login_lines.append(
                            "Следующий этап: проверка контроля доступа"
                            if ru
                            else "Next step: access-control verification"
                        )
                    item["text"] = "\n".join(login_lines)
                if (
                    type(session_diagnostic) is dict
                    and session_diagnostic.get("diagnostic_verified") is True
                ):
                    labels = {
                        "case_id": "Case" if not ru else "Кейс",
                        "request_count": "Verified HTTP attempts"
                        if not ru
                        else "Подтверждённые HTTP-запросы",
                        "source_run_id": "Source Run" if not ru else "Исходный Run",
                        "login_source_path": "Login source path"
                        if not ru
                        else "Путь формы Login",
                        "identity_path": "Identity path" if not ru else "Путь identity",
                        "login_redirect_path": "Login redirect path"
                        if not ru
                        else "Путь перенаправления Login",
                        "anonymous_status_code": "Anonymous status"
                        if not ru
                        else "Статус анонимного запроса",
                        "anonymous_page_type": "Anonymous page type"
                        if not ru
                        else "Тип анонимной страницы",
                        "anonymous_redirect_matches_login": "Anonymous redirect matches Login"
                        if not ru
                        else "Анонимное перенаправление ведёт к Login",
                        "anonymous_login_form_detected": "Anonymous Login form detected"
                        if not ru
                        else "Обнаружена анонимная форма Login",
                        "anonymous_login_form_parse_result": "Anonymous Login form parser result"
                        if not ru
                        else "Результат разбора анонимной формы Login",
                        "anonymous_login_form_structure_matches": "Login form structure matches"
                        if not ru
                        else "Структура формы Login совпадает",
                        "anonymous_login_form_action_matches": "Login form action matches"
                        if not ru
                        else "Действие формы Login совпадает",
                        "anonymous_identity_confirmed": "Anonymous identity marker matched"
                        if not ru
                        else "Анонимный identity marker совпал",
                        "anonymous_identity_visible_in_response": "Anonymous identity visible in response"
                        if not ru
                        else "Анонимная личность видна в ответе",
                        "authenticated_session_proven": "Cookie-bound session proven"
                        if not ru
                        else "Cookie-сессия подтверждена",
                        "login_authentication_status": "Login authentication status"
                        if not ru
                        else "Статус аутентификации Login",
                        "verification_authority_status": "Verification authority"
                        if not ru
                        else "Разрешение на проверку",
                        "anonymous_data_status": "Anonymous data classification"
                        if not ru
                        else "Классификация анонимных данных",
                        "anonymous_exposure_status": "Anonymous exposure status"
                        if not ru
                        else "Статус анонимного доступа к данным",
                        "anonymous_private_field_detected": "Anonymous private field detected"
                        if not ru
                        else "В анонимном ответе обнаружено приватное поле",
                        "anonymous_private_data_exposure_confirmed": "Anonymous private exposure confirmed"
                        if not ru
                        else "Подтверждена анонимная утечка приватных данных",
                        "response_comparison": "Anonymous/authenticated response comparison"
                        if not ru
                        else "Сравнение анонимного и аутентифицированного ответов",
                        "login_post_status_code": "Login POST status"
                        if not ru
                        else "Статус Login POST",
                        "authenticated_status_code": "Authenticated status"
                        if not ru
                        else "Статус аутентифицированного запроса",
                        "authenticated_body_present": "Authenticated body present"
                        if not ru
                        else "Ответ аутентифицированного запроса получен",
                        "authenticated_identity_confirmed": "Authenticated identity confirmed"
                        if not ru
                        else "Аутентифицированная личность подтверждена",
                        "request_count_verified": "Request count verified"
                        if not ru
                        else "Число запросов подтверждено",
                        "authenticated_session_status": "Login identity status"
                        if not ru
                        else "Статус личности Login",
                        "anonymous_access_restriction": "Anonymous restriction status"
                        if not ru
                        else "Статус анонимного ограничения",
                        "cleanup_verified": "Cleanup verified"
                        if not ru
                        else "Очистка подтверждена",
                        "reason": "Reason" if not ru else "Причина",
                    }
                    detail_groups = (
                        (
                            "Login and identity" if not ru else "Login и личность",
                            (
                                "case_id",
                                "request_count",
                                "source_run_id",
                                "login_source_path",
                                "identity_path",
                                "login_redirect_path",
                                "login_post_status_code",
                                "authenticated_status_code",
                                "authenticated_body_present",
                                "authenticated_identity_confirmed",
                                "authenticated_session_proven",
                                "authenticated_session_status",
                                "login_authentication_status",
                            ),
                        ),
                        (
                            "Anonymous access comparison"
                            if not ru
                            else "Сравнение анонимного доступа",
                            (
                                "anonymous_status_code",
                                "anonymous_page_type",
                                "anonymous_redirect_matches_login",
                                "anonymous_login_form_detected",
                                "anonymous_login_form_parse_result",
                                "anonymous_login_form_structure_matches",
                                "anonymous_login_form_action_matches",
                                "anonymous_identity_confirmed",
                                "anonymous_identity_visible_in_response",
                                "anonymous_data_status",
                                "anonymous_exposure_status",
                                "anonymous_private_field_detected",
                                "anonymous_private_data_exposure_confirmed",
                                "anonymous_access_restriction",
                                "response_comparison",
                            ),
                        ),
                        (
                            "Evidence and cleanup"
                            if not ru
                            else "Доказательства и очистка",
                            (
                                "request_count_verified",
                                "cleanup_verified",
                                "reason",
                                "verification_authority_status",
                            ),
                        ),
                    )
                    details = []
                    for title, keys in detail_groups:
                        rows = [
                            f"{labels[key]}: {session_diagnostic[key]}"
                            for key in keys
                            if key in session_diagnostic
                        ]
                        if rows:
                            if details:
                                details.append("")
                            details.append(title)
                            details.extend(rows)
                    for request_key, label in (
                        (
                            "anonymous_request",
                            "Anonymous GET" if not ru else "Анонимный GET",
                        ),
                        (
                            "authenticated_request",
                            "Authenticated GET"
                            if not ru
                            else "Аутентифицированный GET",
                        ),
                    ):
                        request = session_diagnostic.get(request_key)
                        if type(request) is dict:
                            if details:
                                details.append("")
                            details.append(label)
                            details.extend(
                                f"  {key}: {request[key]}"
                                for key in (
                                    "status_code",
                                    "request_path",
                                    "cookie_sent",
                                    "authentication_sent",
                                    "identity_marker_sources",
                                    "expected_principal_matches",
                                    "login_cue_present",
                                    "logout_cue_present",
                                    "identity_visible_in_response",
                                    "identity_reflected_input",
                                    "private_field_detected",
                                    "private_data_exposure_confirmed",
                                    "private_data_observed",
                                    "discovered_private_fields",
                                    "container_types",
                                    "private_field_owner_matches",
                                    "response_fingerprint",
                                )
                                if key in request
                            )
                    refresh = session_diagnostic.get("login_form_refresh")
                    if type(refresh) is dict:
                        details.append(
                            (
                                "Login form refresh"
                                if not ru
                                else "Обновление формы Login"
                            )
                            + ": GET "
                            + str(refresh.get("request_path", "unavailable"))
                            + ", status="
                            + str(refresh.get("status_code", "unavailable"))
                            + ", cookie_sent="
                            + str(refresh.get("cookie_sent"))
                        )
                    form_diagnostic = session_diagnostic.get(
                        "anonymous_login_form_diagnostic"
                    )
                    if type(form_diagnostic) is dict:
                        for index, form in enumerate(form_diagnostic["forms"], 1):
                            counts = (
                                ", ".join(
                                    f"{key}={value}"
                                    for key, value in sorted(
                                        form["input_types"].items()
                                    )
                                )
                                or "none"
                            )
                            unsupported = (
                                ", ".join(form["unsupported_input_types"]) or "none"
                            )
                            details.append(
                                f"Anonymous form {index}: method={form['method']}; "
                                f"method_matches={form['method_matches']}; "
                                f"action_same_origin={form['action_same_origin']}; "
                                f"action_path_matches={form['action_path_matches']}; "
                                f"action_query_present={form['action_query_present']}; "
                                f"field_structure_matches={form['field_structure_matches']}; "
                                f"input_types={counts}; unsupported_input_types={unsupported}; "
                                f"invalid_names={form['invalid_names']}; "
                                f"disabled_fields={form['disabled_fields']}"
                            )
                    item["details_label"] = "Details" if not ru else "Подробности"
                    item["details"] = "\n".join(details)
                    item["details_open"] = False
                elif (
                    type(session_diagnostic) is dict
                    and session_diagnostic.get("diagnostic_verified") is False
                ):
                    refusals = {
                        "authenticated_operator_required": (
                            "An authenticated operator is required to view the Login diagnostic.",
                            "Для просмотра диагностики Login требуется аутентифицированный оператор.",
                        ),
                        "invalid_reference": (
                            "The Login diagnostic reference is invalid.",
                            "Ссылка на диагностику Login недействительна.",
                        ),
                        "foreign_case": (
                            "The diagnostic source does not belong to this Case.",
                            "Источник диагностики не относится к этому кейсу.",
                        ),
                        "source_mismatch": (
                            "The diagnostic source no longer matches this Case.",
                            "Источник диагностики больше не соответствует этому кейсу.",
                        ),
                        "invalid_source": (
                            "The diagnostic source is unavailable or invalid.",
                            "Источник диагностики недоступен или недействителен.",
                        ),
                        "signing_key_unavailable": (
                            "The diagnostic cannot be verified because signing configuration is unavailable.",
                            "Не удалось проверить диагностику: конфигурация подписи недоступна.",
                        ),
                        "invalid_signature": (
                            "The Login diagnostic signature is invalid.",
                            "Подпись диагностики Login недействительна.",
                        ),
                        "missing_or_invalid_diagnostic": (
                            "The signed Login diagnostic is unavailable or invalid.",
                            "Подписанная диагностика Login недоступна или недействительна.",
                        ),
                        "invalid_schema": (
                            "The Login diagnostic does not match the supported format.",
                            "Формат диагностики Login не поддерживается.",
                        ),
                    }
                    refusal_code = session_diagnostic.get("refusal")
                    refusal = refusals.get(
                        refusal_code if type(refusal_code) is str else ""
                    )
                    item["details_label"] = (
                        "Details unavailable" if not ru else "Подробности недоступны"
                    )
                    item["details"] = (
                        refusal[0 if not ru else 1]
                        if refusal
                        else (
                            "The Login diagnostic could not be verified."
                            if not ru
                            else "Не удалось проверить диагностику Login."
                        )
                    )
                messages.append(item)
        elif message.get("type") == "idor_result_status":
            diagnostic = message.get("diagnostic")
            result = diagnostic.get("idor_result") if type(diagnostic) is dict else None
            if (
                type(result) is dict
                and result.get("status") in {"used", "expired"}
                and type(result.get("run_id")) is str
                and type(result.get("finding_id")) is str
            ):
                messages.append(
                    {
                        "id": message["id"],
                        "sender": "host",
                        "name": "Итог находки" if ru else "Finding result",
                        "status": (
                            "Одноразовая выдача"
                            if result["status"] == "used"
                            else "Истекла"
                            if ru
                            else "One-time reveal"
                            if result["status"] == "used"
                            else "Expired"
                        ),
                        "text": (
                            "Одноразовая выдача API key использована. Если значение не удалось получить или скопировать, явно подтвердите новую проверку."
                            if result["status"] == "used" and ru
                            else "Одноразовая выдача API key истекла. Значение не сохранено; явно подтвердите новую проверку перед запросом новой выдачи."
                            if ru
                            else "The one-time API key reveal was consumed. If you did not receive or copy it, explicitly approve a new verification."
                            if result["status"] == "used"
                            else "The one-time API key reveal expired. The value was not saved; explicitly approve a new verification before requesting another reveal."
                        ),
                        "timestamp": message.get("timestamp", ""),
                    }
                )
        elif not message.get("executions"):
            item = {key: message[key] for key in ("id", "sender", "text", "timestamp")}
            if message.get("type") == "publication_error":
                item["text"] = (
                    "Не удалось опубликовать результат Run. Подписанные данные сохранены; повторная публикация не отправляет новые запросы к цели."
                    if ru
                    else "The Run result could not be published. Signed evidence is available; retrying publication sends no new target requests."
                )
            actions = message.get("actions")
            if (
                message["sender"] == "host"
                and actor_role in {"operator", "admin"}
                and type(actions) is list
                and len(actions) <= 3
                and all(
                    type(action) is dict
                    and type(action.get("action_id")) is str
                    and re.fullmatch(
                        r"[A-Za-z][A-Za-z0-9_-]{0,63}", action["action_id"]
                    )
                    and type(action.get("label")) is str
                    and len(action["label"]) <= 256
                    and type(action.get("disabled")) is bool
                    and type(action.get("args")) is dict
                    and len(action["args"]) <= 10
                    and all(
                        type(key) is str
                        and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", key)
                        and type(value) is str
                        and len(value) <= 4096
                        for key, value in action["args"].items()
                    )
                    and type(action.get("fields")) is list
                    and len(action["fields"]) == 0
                    and (
                        "result_field" not in action
                        or action["result_field"] == "api_key"
                    )
                    and ("canvas_safe" not in action or action["canvas_safe"] is True)
                    for action in actions
                )
            ):
                item["actions"] = deepcopy(actions)
                for action in item["actions"]:
                    if (
                        type(action) is not dict
                        or action.get("action_id") != "beescan_idor_result_reveal"
                    ):
                        continue
                    result_state = action.pop("result_state", "not_obtained")
                    labels = {
                        "available": (
                            "Получить API key один раз",
                            "Reveal API key once",
                        ),
                        "expired": (
                            "API key не сохранён · срок выдачи истёк; подтвердите новую проверку",
                            "API key not saved · reveal expired; approve a new verification",
                        ),
                        "used": (
                            "Одноразовая выдача API key использована",
                            "One-time API key reveal used",
                        ),
                        "not_obtained": (
                            "API key не получен · явно подтвердите новую проверку",
                            "API key not obtained · explicitly approve a new verification",
                        ),
                        "unavailable": (
                            "API key недоступен · повторите чтение сохранённого кейса",
                            "API key unavailable · retry reading the saved Case",
                        ),
                    }
                    if result_state not in labels:
                        result_state = "not_obtained"
                    action["disabled"] = result_state != "available"
                    action["label"] = labels[result_state][0 if ru else 1]
                if message.get("type") == "publication_error" and item["actions"]:
                    item["actions"][0]["label"] = (
                        "Повторить публикацию результата"
                        if ru
                        else "Retry result publication"
                    )
            diagnostic = message.get("diagnostic")
            if message["sender"] == "host" and isinstance(diagnostic, dict):
                reason = diagnostic.get("reason_code")
                if isinstance(reason, str):
                    item["text"] = item["text"].removesuffix(f" ({reason})")
                    action = {
                        "target_required": "target" if not target else None,
                        "approved_context_required": "authorization"
                        if not all(
                            view["context"].get(key) for key in ("scope", "authority")
                        )
                        else None,
                        "session_expired": "access"
                        if not any(view.get("session_states", {}).values())
                        else None,
                    }.get(reason)
                    if action:
                        item["menu_action"] = action
            messages.append(item | {"name": "", "status": ""})
    current = view["message_offset"] // 8
    last_page = (
        view.get("message_page_count", max(1, (view["message_count"] + 7) // 8)) - 1
    )
    links = []
    for number, label in (
        (0, "К началу" if ru else "First messages"),
        (current - 1, "Раньше" if ru else "Earlier"),
        (current + 1, "Далее" if ru else "Later"),
        (last_page, "Последние" if ru else "Latest"),
    ):
        if 0 <= number <= last_page and number != current:
            params = {"run_id": view["case_id"], "lang": locale}
            if number != last_page:
                params["message_page"] = number
            href = "/beescan?" + urlencode(params)
            if not any(item["href"] == href for item in links):
                links.append({"label": label, "href": href})
    return {
        "state": status_label(view["status"], ru)
        if view["status"] == "READY"
        else view["status"],
        "messages": messages,
        "message_count": view["message_count"],
        "message_pagination": {
            "label": "История сообщений" if ru else "Message history",
            "load_label": "Загрузить ранние сообщения"
            if ru
            else "Load earlier messages",
            "status": (
                f"Страница {current + 1} из {last_page + 1}"
                if ru
                else f"Page {current + 1} of {last_page + 1}"
            ),
            "links": links,
        }
        if links
        else None,
        "values": [],
        "complete": (
            view["status"] not in {"QUEUED", "RUNNING"}
            and view.get("processing") is not True
        ),
        "context": {
            "title": "Сводка" if ru else "Summary",
            "sections": [{"id": "case", "title": "", "items": context}]
            + (
                [
                    {
                        "id": "findings",
                        "title": "Находки" if ru else "Findings",
                        "inline": True,
                        "items": severity,
                    }
                ]
                if severity
                else []
            ),
        }
        if context
        else None,
    }


def history_actions(host, row, actor, selected_href, new_href, selected_id, ru):
    args = {
        "case_id": row["case_id"],
        "nonce": host.management_nonce(row["case_id"], actor),
    }
    try:
        principal(host.reload_settings(), actor, execute=True)
    except PermissionError:
        disabled = True
    else:
        disabled = False
    return [
        {
            "action_id": "beescan_rename",
            "label": "Переименовать" if ru else "Rename",
            "disabled": disabled,
            "args": args,
            "fields": [
                {
                    "name": "title",
                    "label": "Название" if ru else "Title",
                    "type": "text",
                    "value": row["display_title"][:160],
                    "max_length": 160,
                    "required": True,
                }
            ],
            "redirect": selected_href,
        },
        {
            "action_id": "beescan_archive",
            "label": "Удалить из списка" if ru else "Remove from list",
            "disabled": disabled or row["status"] in {"QUEUED", "RUNNING"},
            "args": {**args, "confirmation": "ARCHIVE"},
            "confirmation": (
                "Убрать кейс из истории? Подписанные доказательства сохранятся."
            )
            if ru
            else "Remove this Case from history? Signed evidence will be preserved.",
            "fields": [],
            "redirect": new_href if row["case_id"] == selected_id else selected_href,
        },
    ]


def workspace(host, query, actor, *, history_limit=None, view_data=None):
    if set(query) - {
        "run_id",
        "lang",
        "q",
        "tab",
        "page",
        "message_page",
        "run_page",
        "status",
        "sort",
    }:
        raise ValueError("invalid_conversation_query")
    if query.get("tab", "investigation") not in {"investigation", "results"}:
        raise ValueError("invalid_conversation_tab")
    if query.get("sort", "recent") not in {"recent", "title"}:
        raise ValueError("invalid_conversation_sort")
    settings = host.reload_settings()
    principal(settings, actor)
    can_ask = actor["role"] in {"operator", "admin"}
    ru = query.get("lang") == "ru"
    locale = "ru" if ru else "en"
    field_labels = {key: pair[0 if ru else 1] for key, pair in _CONTEXT_LABELS.items()}
    case_id = query.get("run_id")
    message_page = query.get("message_page")
    if message_page is not None and (
        not message_page.isdecimal() or len(message_page) > 6
    ):
        raise ValueError("invalid_message_page")
    run_page = query.get("run_page")
    if run_page is not None and (not run_page.isdecimal() or len(run_page) > 6):
        raise ValueError("invalid_run_page")
    if view_data is not None and (
        not case_id
        or type(view_data) is not dict
        or view_data.get("case_id") != case_id
        or view_data.get("conversation") is not True
    ):
        raise ValueError("invalid_conversation_view")
    view = view_data or (
        host.conversations.view(
            case_id,
            actor,
            offset=int(message_page) * 8 if message_page is not None else None,
            run_offset=int(run_page) * 25 if run_page is not None else None,
        )
        if case_id
        else None
    )
    records = [] if history_limit == 0 else host.history(actor, limit=history_limit)
    search = query.get("q", "")
    if type(search) is not str or len(search) > 128:
        raise ValueError("invalid_conversation_search")
    records = [
        row for row in records if search.casefold() in row["display_title"].casefold()
    ]
    if query.get("sort") == "title":
        records.sort(key=lambda row: row["display_title"].casefold())
    status = query.get("status", "")
    if status not in {
        "",
        "READY",
        "QUEUED",
        "RUNNING",
        "CANDIDATE",
        "MATCH",
        "NO_MATCH",
        "PARTIAL",
        "ERROR",
        "REFUSED",
        "TIMEOUT",
        "INCONCLUSIVE",
    }:
        raise ValueError("invalid_conversation_status")
    if status:
        records = [row for row in records if row["status"] == status]
    page = query.get("page", "1")
    if not page.isdecimal() or not 1 <= int(page) <= 10000:
        raise ValueError("invalid_history_page")
    total = len(records)
    records = records[(int(page) - 1) * 23 : int(page) * 23]
    href = "/beescan?" + urlencode({"lang": locale, "tab": "investigation"})
    selected_href = href + "&" + urlencode({"run_id": case_id}) if case_id else href
    args = {"nonce": host.nonce(actor)}
    if view:
        args.update(case_id=case_id, revision=str(view["revision"]))
        args["nonce"] = host.conversations.nonce(actor, case_id, view["revision"])
    navigate = {"href": href, "param": "run_id", "result_key": "case_id"}

    def field(name, label, kind="text", value="", options=None, required=True):
        result = {
            "name": name,
            "label": label,
            "type": kind,
            "value": value,
            "max_length": 2048,
            "required": required,
        }
        if options:
            result["options"] = [
                {"value": key, "label": label} for key, label in options
            ]
        return result

    def action(identity, label, fields=None, extra=None, description=None):
        result = {
            "action_id": identity,
            "label": label,
            "disabled": not can_ask,
            "args": {**args, **(extra or {})},
            "fields": fields or [],
            "navigate": navigate,
        }
        if description:
            result["description"] = description
        return result

    beescan_settings = settings.get("beescan", {})
    context = view["context"] if view else {}
    session_states = view["session_states"] if view is not None else {}
    access_guidance_value = (view or {}).get("access_guidance")
    access_guidance = (
        access_guidance_value if type(access_guidance_value) is dict else {}
    )
    access_status = access_guidance.get("status")
    access_status = access_status if type(access_status) is str else ""
    from beeagent_module.integrations.beescan.access_control import (
        profiles as access_profiles,
    )

    profile_catalog = access_profiles(settings)
    profiles = [
        (profile_id, profile_id)
        for profile_id, profile in profile_catalog.items()
        if actor["user_id"] in profile.get("operator_ids", [])
    ]
    active_session = bool(session_states.get("bearer") or session_states.get("cookie"))
    session_options = [
        ("none", "Удалить сессию" if ru else "Remove session"),
        ("bearer", "Заменить на Bearer" if ru else "Replace with Bearer"),
        ("cookie", "Заменить на Cookie" if ru else "Replace with Cookie"),
        ("credentials", "Логин и пароль" if ru else "Login and password"),
    ]
    if active_session:
        session_options.insert(
            0,
            ("keep", "Оставить текущую сессию" if ru else "Keep current session"),
        )
    access_fields = [
        field(
            "principal",
            field_labels["principal"],
            value=session_states.get(
                "credentials_principal", context.get("principal", "")
            ),
            required=False,
        ),
        field(
            "profile",
            field_labels["profile"],
            "select",
            context.get("profile", "")
            if context.get("profile") in {item[0] for item in profiles}
            else "",
            [
                (
                    "",
                    "Автоматически" if ru else "Automatic",
                ),
                *profiles,
            ],
            required=False,
        ),
        field(
            "kind",
            "Способ авторизации" if ru else "Authorization method",
            "select",
            "keep"
            if active_session
            else "credentials"
            if access_guidance.get("status") == "session_unavailable"
            and context.get("access_method") == "credentials"
            else "credentials"
            if session_states.get("credentials") == "credentials_provided"
            else "none",
            session_options,
        ),
        {
            **field(
                "secret",
                "Значение сессии" if ru else "Session value",
                "secret",
                required=False,
            ),
            "visible_when": {"kind": ["bearer", "cookie"]},
        },
        {
            **field(
                "username",
                "Имя пользователя" if ru else "Username",
                value=session_states.get("credentials_principal", ""),
                required=False,
            ),
            "visible_when": {"kind": ["credentials"]},
        },
        {
            **field(
                "password",
                "Пароль" if ru else "Password",
                "secret",
                required=False,
            ),
            "visible_when": {"kind": ["credentials"]},
        },
    ]
    menu = [
        {
            "id": "target",
            "label": "URL",
            "kind": "form",
            "action": action(
                "beescan_context",
                "Сохранить URL" if ru else "Save URL",
                [
                    field(
                        "value",
                        field_labels["target"],
                        "url",
                        context.get("target", ""),
                    )
                ],
                {"key": "target"},
            ),
        },
        {
            "id": "access",
            "label": (
                {
                    "access_required_login_form_observed": "Тестовый доступ",
                    "login_post_not_performed": "Вход не отправлен",
                    "login_post_rejected": "Вход отклонён",
                    "login_session_unconfirmed": "Сессия не подтверждена",
                    "login_post_completed_unconfirmed": "Продолжение не подтверждено",
                    "login_outcome_unconfirmed": "Результат входа не подтверждён",
                    "login_verification_running": "Проверка Login",
                    "login_confirmed_continuing": "Вход подтверждён · исследование",
                    "login_confirmed_continuation_unavailable": "Вход подтверждён · нет запуска",
                    "session_unavailable": "Сессия недоступна · войдите повторно",
                    "session_principal_unconfirmed": "Сессия не подтверждена",
                    "session_confirmed_own_source_absent": "Сессия подтверждена · объект не найден",
                }.get(access_status, "Тестовый доступ")
                if ru
                else {
                    "access_required_login_form_observed": "Test Access",
                    "login_post_not_performed": "Login not sent",
                    "login_post_rejected": "Login rejected",
                    "login_session_unconfirmed": "Session unconfirmed",
                    "login_post_completed_unconfirmed": "Continuation unconfirmed",
                    "login_outcome_unconfirmed": "Login outcome unconfirmed",
                    "login_verification_running": "Login check in progress",
                    "login_confirmed_continuing": "Login confirmed · research",
                    "login_confirmed_continuation_unavailable": "Login confirmed · not started",
                    "session_unavailable": "Session unavailable · sign in again",
                    "session_principal_unconfirmed": "Session unconfirmed",
                    "session_confirmed_own_source_absent": "Session confirmed · no object",
                }.get(access_status, "Test Access")
            ),
            "kind": "form",
            "action": action(
                "beescan_access",
                "Сохранить доступ" if ru else "Save access",
                access_fields,
            ),
        },
        {
            "id": "attachments",
            "label": "Добавить файл" if ru else "Add file",
            "kind": "file",
            "action": action("beescan_attach", "Загрузить" if ru else "Upload"),
        },
    ]
    form = host.conversations.login_forms.get(case_id) if view else None
    if (
        access_status
        in {
            "login_verification_running",
            "login_confirmed_continuing",
            "login_confirmed_continuation_unavailable",
        }
        or access_status == "login_session_unconfirmed"
        and not (
            form
            and not form.get("consumed")
            and form.get("expires", 0) > time.monotonic()
        )
    ):
        for access_field in access_fields:
            if access_field.get("name") == "kind":
                access_field["options"] = [
                    option
                    for option in access_field["options"]
                    if option["value"] != "credentials"
                ]
                if access_field.get("value") == "credentials":
                    access_field["value"] = "none"
    login_allowed = False
    continuation_allowed = False
    if (
        can_ask
        and view
        and not view.get("archived")
        and view["status"] not in {"RUNNING", "QUEUED"}
        and beescan_settings.get("investigation", {})
        .get("login_bootstrap", {})
        .get("enabled")
        is True
        and form
        and not form.get("consumed")
        and form["expires"] > time.monotonic()
        and form["operator"] == actor["user_id"]
        and all(context.get(key) for key in ("target", "scope", "authority"))
        and (form["origin"], form["scope"], form["authority"])
        == (context["target"], context["scope"], context["authority"])
        and (
            not any(key in context for key in ("bearer", "cookie"))
            or access_guidance.get("status") == "access_required_login_form_observed"
        )
    ):
        from beeagent_module.integrations.beescan.web import (
            require_web_execution_authority,
        )

        try:
            from datetime import UTC, datetime
            from ipaddress import ip_address

            from beeagent_module.integrations.beescan.investigation import (
                InvestigationPolicy,
            )
            from beeagent_module.integrations.beescan.policy import web_execution_policy

            require_web_execution_authority(settings, actor)
            principal(settings, actor, execute=True)
            config = beescan_settings["investigation"]
            policy = (
                web_execution_policy(settings, context["target"], case_id)
                if "target_policy" in beescan_settings
                else InvestigationPolicy.from_config(config["approval"])
            )
            policy.authorize(context["target"], at=datetime.now(UTC))
            private_lab = (
                config.get("local_lab_enabled") is True
                and policy.transport.allow_private_lab
                and not ip_address(policy.transport.connected_ip).is_global
            )
            if not private_lab:
                if not ip_address(policy.transport.connected_ip).is_global:
                    raise PermissionError("login_controlled_lab_only")
                if not context["target"].startswith("https://"):
                    raise PermissionError("login_https_required")
            from beeagent_module.integrations.beescan.login_bootstrap import (
                select_post_approval,
            )

            policy_matches = (
                (context["scope"], context["authority"])
                == (policy.transport.scope_id, policy.transport.mission_id)
                and config.get("adaptive", {}).get("enabled") is True
                and config["adaptive"]["max_requests"] >= 3
            )
            try:
                select_post_approval(
                    config["login_bootstrap"],
                    case_id,
                    actor,
                    context,
                    form,
                    settings=settings,
                )
            except PermissionError:
                pass
            else:
                login_allowed = policy_matches
            if access_guidance.get("status") == "access_required_login_form_observed":
                try:
                    select_post_approval(
                        config["login_bootstrap"],
                        case_id,
                        actor,
                        context,
                        form,
                        automatic=True,
                        settings=settings,
                    )
                except PermissionError:
                    pass
                else:
                    continuation_allowed = policy_matches
        except PermissionError, ValueError, KeyError:
            pass
    if continuation_allowed:
        access_action = next(item for item in menu if item["id"] == "access")["action"]
        access_action["label"] = "Сохранить и продолжить" if ru else "Save and continue"
        access_action["fields"] = [
            field(
                "principal",
                "Тестовый участник" if ru else "Test participant",
                value=session_states.get("credentials_principal", ""),
                required=False,
            ),
            field(
                "username",
                "Логин" if ru else "Login",
                value=session_states.get("credentials_principal", ""),
                required=True,
            ),
            field("password", "Пароль" if ru else "Password", "secret"),
        ]
        access_action["args"].update(
            {
                "continue": "true",
                "source_run_id": access_guidance["source_run_id"],
                "kind": "credentials",
                "profile": "",
                "secret": "",
            }
        )
    if login_allowed and not continuation_allowed:
        menu.append(
            {
                "id": "login",
                "label": "Вход" if ru else "Login",
                "kind": "form",
                "action": action(
                    "beescan_login",
                    "Войти" if ru else "Login",
                    [
                        field("username", "Имя пользователя" if ru else "Username"),
                        field("password", "Пароль" if ru else "Password", "secret"),
                        field("principal", "Тестовый участник" if ru else "Principal"),
                        field(
                            "identity_path",
                            "Путь identity (необязательно)"
                            if ru
                            else "Identity path (optional)",
                            required=False,
                        ),
                        field("confirmation", "Введите LOGIN" if ru else "Enter LOGIN"),
                    ],
                ),
            }
        )
    if "target_policy" not in beescan_settings and not context.get("scope"):
        menu.insert(
            1,
            {
                "id": "authorization",
                "label": "Разрешение на тестирование"
                if ru
                else "Testing authorization",
                "kind": "form",
                "action": action(
                    "beescan_authorization",
                    "Сохранить разрешение" if ru else "Save authorization",
                    [
                        field("scope", field_labels["scope"]),
                        field("authority", field_labels["authority"]),
                    ],
                ),
            },
        )
    chips = [
        {
            "id": key,
            "label": field_labels[key]
            + ": "
            + (
                (
                    ("Готово" if ru else "Ready")
                    if session_states.get(key)
                    else ("Введите повторно" if ru else "Re-enter")
                )
                if key in {"bearer", "cookie"}
                else value[:100]
            ),
            "remove": action(
                "beescan_context",
                ("Удалить " if ru else "Remove ") + field_labels[key],
                extra={"key": key, "value": ""},
            ),
            "edit": (
                next(item["action"] for item in menu if item["id"] == "access")
                if key in {"profile", "principal", "bearer", "cookie"}
                else action(
                    "beescan_context",
                    ("Изменить " if ru else "Edit ") + field_labels[key],
                    [
                        field(
                            "value",
                            field_labels[key],
                            "url" if key == "target" else "textarea",
                            value=value,
                        )
                    ],
                    {"key": key},
                )
            ),
        }
        for key, value in context.items()
        if key in field_labels
        and key not in {"mode", "scope", "authority"}
        and not (
            key == "principal"
            and session_states.get("credentials")
            and value in {session_states.get("credentials_principal"), "Credentials"}
        )
    ]
    if session_states.get("credentials"):
        principal_name = session_states["credentials_principal"][:100]
        credential_status = session_states["credentials"]
        outcome_labels = {
            "login_post_not_performed": "Вход не отправлен" if ru else "Login not sent",
            "login_post_rejected": "Вход отклонён" if ru else "Login rejected",
            "login_session_unconfirmed": "Учётные данные использованы. Сессия не подтверждена"
            if ru
            else "Credentials used. Session unconfirmed",
            "login_post_completed_unconfirmed": "Продолжение не подтверждено"
            if ru
            else "Continuation unconfirmed",
            "login_outcome_unconfirmed": "Результат входа не подтверждён"
            if ru
            else "Login outcome unconfirmed",
            "login_verification_running": "Проверка Login"
            if ru
            else "Login verification in progress",
            "login_confirmed_continuing": "Вход подтверждён"
            if ru
            else "Login confirmed",
            "login_confirmed_continuation_unavailable": "Вход подтверждён · запуск недоступен"
            if ru
            else "Login confirmed · continuation unavailable",
            "session_unavailable": "Временная сессия утрачена. Войдите повторно в этом кейсе."
            if ru
            else "Temporary session unavailable. Sign in again in this Case.",
            "session_principal_unconfirmed": "Principal не подтверждён"
            if ru
            else "Principal unconfirmed",
            "session_confirmed_own_source_absent": "Собственный объект не найден"
            if ru
            else "Own object not found",
        }
        outcome_label = outcome_labels.get(access_status)
        state_label = (
            outcome_label
            if outcome_label
            else ("Ожидает входа" if ru else "Login pending")
            if credential_status == "credentials_provided"
            else ("Истёк" if ru else "Expired")
            if credential_status == "expired"
            else ("Истёк" if ru else "Expired")
        )
        chips.append(
            {
                "id": "credentials",
                "label": ("Доступ: " if ru else "Access: ")
                + principal_name
                + " · Credentials · "
                + state_label,
                "remove": action(
                    "beescan_access",
                    "Удалить доступ" if ru else "Remove access",
                    extra={
                        "principal": "",
                        "profile": "",
                        "kind": "none",
                        "secret": "",
                    },
                ),
                "edit": next(item["action"] for item in menu if item["id"] == "access"),
            }
        )
    if view:
        chips.extend(
            {
                "id": item["storage_run"],
                "label": ("Файлы: " if ru else "Files: ") + str(len(item["items"])),
                "remove": action(
                    "beescan_attachment_remove",
                    "Удалить файлы" if ru else "Remove files",
                    extra={"storage_run": item["storage_run"]},
                ),
            }
            for item in view["attachments"]
            if not item.get("removed")
        )
    normalized = presentation(view, locale, actor["role"]) if view else None
    mode = context.get("mode", "quick")
    mode_options = ["quick", "standard", "deep"]
    if context.get("profile"):
        from beeagent_module.integrations.beescan.access_control import profiles

        selected_profile = profiles(settings).get(context["profile"], {})
        if selected_profile.get("kind") == "single_session":
            mode = "standard"
            mode_options.remove("quick")
    mode_field = field(
        "mode",
        "Уровень" if ru else "Effort",
        "select",
        mode,
        [(option, option.title()) for option in mode_options],
    )
    target_notice = ""
    if context.get("target"):
        from ipaddress import ip_address
        from urllib.parse import urlsplit

        from beeagent_module.integrations.beescan.policy import (
            check_target_exclusions,
            public_destination,
        )

        hostname = urlsplit(context["target"]).hostname
        restricted = hostname == "localhost" or hostname.endswith(
            (".local", ".localhost", ".internal", ".home.arpa")
        )
        try:
            restricted = restricted or not public_destination(str(ip_address(hostname)))
        except ValueError:
            pass
        if "target_policy" in beescan_settings:
            try:
                check_target_exclusions(settings, context["target"])
            except PermissionError:
                restricted = True
        if (
            restricted
            and beescan_settings.get("investigation", {}).get("local_lab_enabled")
            is True
        ):
            approval = beescan_settings.get("investigation", {}).get("approval") or {}
            if approval.get("transport", {}).get("origin") == context["target"]:
                restricted = False
        if restricted:
            target_notice = (
                "Цель сохранена как данные; HTTP-проверка запрещена политикой хоста."
                if ru
                else (
                    "Target saved as data; HTTP investigation is "
                    "prohibited by host policy."
                )
            )
    mode_field["widget"] = "dropdown"
    layout = [
        {
            "type": "chat_workspace",
            "id": "beescan",
            "width": 12,
            "title": view["display_title"]
            if view
            else ("Новый кейс" if ru else "New Case"),
            "state": status_label("READY", ru)
            if not view or view["status"] == "READY"
            else view["status"],
            "new_href": href,
            "labels": {
                "history": "Кейсы" if ru else "Cases",
                "new": "Новый кейс" if ru else "New Case",
                "search": "Поиск" if ru else "Search",
                "failed": "Действие отклонено. Обновите страницу и повторите."
                if ru
                else "Action refused. Refresh and retry.",
                "read_failed": (
                    "Сохранённый Case пока не удалось прочитать. Действие не отправлялось."
                    if ru
                    else "The saved Case could not be read yet. No action was sent."
                ),
                "pending": "Ожидание" if ru else "Pending",
                "result_failed": "Не удалось загрузить результат в окне."
                if ru
                else "The result could not be loaded in this window.",
                "open_full_page": "Открыть полную страницу" if ru else "Open full page",
                "conversation": "Диалог" if ru else "Conversation",
                "context": "Сводка" if ru else "Summary",
                "close": "Закрыть" if ru else "Close",
            },
            "errors": {
                "case_updating": (
                    "Состояние Case изменилось во время загрузки. Управление обновится из сохранённого Case; если это сообщение останется, перезагрузите Case."
                    if ru
                    else "The saved Case changed while this view was loading. Controls will refresh from the saved Case; reload the Case if this message remains."
                ),
                "revision_conflict": (
                    "The Case changed before this action was saved. Controls were refreshed; review your draft before retrying."
                    if not ru
                    else "Состояние Case изменилось до сохранения действия. Управление обновлено; проверьте черновик перед повтором."
                ),
                "login_post_approval_required": (
                    (
                        "Login POST was not sent because current approval is "
                        "unavailable; "
                        "credentials were not submitted."
                    )
                    if not ru
                    else (
                        "Login POST не отправлен: действующее разрешение недоступно; "
                        "учётные данные не отправлялись."
                    )
                ),
                "login_post_rejected": (
                    (
                        "The target rejected the Login POST. Review the response and "
                        "form before retrying."
                    )
                    if not ru
                    else (
                        "Целевой сервер отклонил Login POST. Перед повтором "
                        "проверьте ответ и форму."
                    )
                ),
                "login_session_unconfirmed": (
                    (
                        "Login was submitted once, but the authenticated session was "
                        "not confirmed. Do not enter credentials again; review "
                        "identity "
                        "and anonymous-access evidence."
                    )
                    if not ru
                    else (
                        "Login отправлен один раз, но сессия не подтверждена. Не "
                        "вводите учётные данные повторно; проверьте identity и "
                        "доказательства анонимного доступа."
                    )
                ),
                "login_credentials_expired": (
                    (
                        "The supplied credentials expired before use. Enter them "
                        "again "
                        "only if you choose to retry."
                    )
                    if not ru
                    else (
                        "Срок действия предоставленных учётных данных истёк до "
                        "использования. Повторно вводите их только при новом запуске."
                    )
                ),
                "login_approval_required": (
                    "Требуется действующее разрешение на POST для этого Case и формы."
                    if ru
                    else "An active POST approval is required for this Case and form."
                ),
                "login_identity_source_required": (
                    "Нужен разрешённый наблюдённый путь identity. Обновите разрешение и повторите Discovery."
                    if ru
                    else "An approved observed identity path is required. Update approval and repeat Discovery."
                ),
                "login_principal_unconfirmed": (
                    "Личность не подтверждена. Проверьте principal и разрешённый источник identity."
                    if ru
                    else "Identity was not confirmed. Check the principal and approved identity source."
                ),
                "login_redirect_unapproved": (
                    "Переход после входа не разрешён. Обновите разрешённые пути и повторите Discovery."
                    if ru
                    else "The login redirect is not approved. Update approved paths and repeat Discovery."
                ),
                "login_not_confirmed": (
                    "Вход не подтверждён. Проверьте данные доступа и повторите Discovery."
                    if ru
                    else "Login was not confirmed. Check the supplied details and repeat Discovery."
                ),
                "input_not_saved": (
                    "Не указывайте учётные данные в сообщении. «Тестовый доступ» принимает существующую сессию Bearer или Cookie. Вход с именем и паролем доступен только для разрешённого поддерживаемого сценария."
                    if ru
                    else "Do not put sign-in details in the message. Test access accepts an existing Bearer or Cookie session. Username and password Login requires an approved, supported login flow."
                ),
                "invalid_target": (
                    "Укажите HTTP(S) origin без пути, параметров или данных доступа."
                )
                if ru
                else "Enter an HTTP(S) origin without a path, query or credentials.",
                "case_conflict": (
                    "Кейс изменён. Закройте форму и обновите страницу перед повтором."
                )
                if ru
                else "The Case changed. Close this form and refresh before retrying.",
                "action_expired": "Срок действия формы истёк. Обновите страницу."
                if ru
                else "This form expired. Refresh the page.",
                "context_required": (
                    "Сначала добавьте цель и разрешённый контекст через +."
                )
                if ru
                else "First add a Target and approved context using +.",
                "target_execution_denied": (
                    "Цель сохранена как данные. HTTP-проверка "
                    "запрещена текущей политикой хоста."
                )
                if ru
                else (
                    "Target saved as data. HTTP investigation is "
                    "prohibited by current host policy."
                ),
            },
            "empty_message": "Задайте вопрос об информационной безопасности."
            if ru
            else "Ask a security question.",
            "search": {
                "href": "/beescan",
                "name": "q",
                "value": search,
                "hidden": {"lang": locale, "tab": "investigation"},
            },
            "history": [
                {
                    "id": row["case_id"],
                    "title": row["display_title"][:256],
                    "href": href + "&" + urlencode({"run_id": row["case_id"]}),
                    "active": row["case_id"] == case_id,
                    "status": status_label(row["status"], ru)
                    if row["status"] == "READY"
                    else row["status"],
                    "actions": history_actions(
                        host, row, actor, selected_href, href, case_id, ru
                    ),
                }
                for row in records
            ],
            "messages": normalized["messages"] if normalized else [],
            "message_count": normalized["message_count"] if normalized else 0,
            "message_pagination": (
                normalized["message_pagination"] if normalized else None
            ),
            "context": normalized["context"] if normalized else None,
            "message_style": "conversation",
            "composer": {
                "variant": "compact",
                "sensitive": False,
                "redact_pending": True,
                "submit_on_enter": True,
                "action_id": "beescan_send",
                "label": "Отправить" if ru else "Send",
                "disabled": not can_ask,
                "args": args,
                "fields": [
                    field("message", "Сообщение" if ru else "Message", "textarea"),
                    mode_field,
                ],
                "menu": {
                    "label": "Добавить контекст" if ru else "Add context",
                    "items": menu,
                },
                "chips": chips,
                "navigate": navigate,
                "hint": target_notice
                or (
                    (
                        "Исследование недоступно; вопросы доступны."
                        if ru
                        else "Investigation unavailable; Ask remains available."
                    )
                    if beescan_settings.get("investigation", {}).get("enabled")
                    is not True
                    else ""
                ),
            },
            "refresh": {
                "href": "/api/beescan/status?"
                + urlencode(
                    {
                        "run_id": case_id,
                        **(
                            {"message_page": view["message_offset"] // 8}
                            if message_page is not None
                            else {}
                        ),
                        "lang": locale,
                    }
                ),
                "interval_ms": 3000,
                "max_attempts": 300,
            }
            if view
            and presentation(view, locale, actor["role"])["complete"] is not True
            else None,
        }
    ]
    if int(page) > 1:
        layout[0]["history"].insert(
            0,
            {
                "id": "history-previous",
                "title": "Предыдущие кейсы" if ru else "Earlier Cases",
                "href": href + "&" + urlencode({"page": int(page) - 1, "q": search}),
                "active": False,
                "status": "",
                "actions": [],
            },
        )
    if int(page) * 23 < total:
        layout[0]["history"].append(
            {
                "id": "history-next",
                "title": "Следующие кейсы" if ru else "More Cases",
                "href": href + "&" + urlencode({"page": int(page) + 1, "q": search}),
                "active": False,
                "status": "",
                "actions": [],
            }
        )
    return {"layout": layout}
