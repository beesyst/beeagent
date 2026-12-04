from datetime import datetime
from urllib.parse import urlencode

from beeagent_module.integrations.beescan.case_state import digest
from beeagent_module.integrations.beescan.progress import _REASONS, _identifier
from beeagent_module.interfaces.ui.conversation import (
    case_href,
    execution_card,
    history_actions,
    results_href,
    status_label,
)
from beeagent_module.interfaces.ui.conversation import (
    workspace as conversation_workspace,
)
from beeagent_module.interfaces.ui.read_model import _format_date_display


def _execution_log(record, case_id, run_id):
    status = record.get("event_status", record["status"])
    timestamp = (
        record.get("observed_at") or record.get("ended_at") or record.get("started_at")
    )
    if not isinstance(timestamp, str):
        return None
    try:
        moment = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if moment.utcoffset() is None:
        return None

    if status in {"QUEUED", "RUNNING", "COMPLETED"}:
        level = "INFO"
    elif status in {"PARTIAL", "REFUSED", "TIMEOUT"}:
        level = "WARNING"
    elif status == "ERROR":
        level = "ERROR"
    else:
        return None
    message = f"{status} · Case {case_id} · Run {run_id} · Execution {record['run_id']}"
    if _identifier(record.get("action_id")):
        message += f" · Action {record['action_id']}"
    if record.get("reason") in _REASONS:
        message += " · " + record["reason"]
    if type(record.get("duration_ms")) is int:
        message += f" · {record['duration_ms']} ms"
    card = execution_card(record, case_id, run_id, False)
    return {
        "inspector_href": card["execution"]["inspector_href"],
        "inspector_id": card["id"],
        "timestamp": moment.isoformat(),
        "level": level,
        "source": card["name"],
        "message": message,
        "copy": True,
    }


def _observation_time(value, locale):
    if not isinstance(value, str):
        return "—"
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return "—"
    if moment.utcoffset() is None:
        return "—"
    if locale == "ru":
        return moment.strftime("%d.%m.%Y %H:%M UTC")
    return moment.strftime("%Y-%m-%d %H:%M UTC")


def _graph(host, view, actor, locale, findings, *, include_terminal=False):
    from beeagent_module.integrations.beescan.executions import records_for_run

    ru = locale == "ru"
    case_id = view["case_id"]
    state = host.conversations.read(case_id, actor)
    if state["revision"] != view["revision"]:
        raise ValueError("web_status_changed")
    runs = state["runs"]
    root_id = None
    nodes = []
    edges = []
    incomplete = len(runs) > 25
    run_groups = {}
    entries = []
    audit_rows = []

    def attach(parent, node, relationship):
        nonlocal incomplete
        if len(nodes) >= 150:
            incomplete = True
            return False
        nodes.append(node)
        if parent:
            edges.append(
                {
                    "id": "contains:" + node["id"],
                    "source": parent,
                    "target": node["id"],
                    "label": relationship,
                }
            )
        return True

    if state["context"].get("target"):
        attach(
            root_id,
            {
                "id": "target:" + digest([case_id, state["context"]["target"]]),
                "kind": "observation",
                "label": "Цель сохранена" if ru else "Target bound",
            },
            "Контекст кейса" if ru else "Case context",
        )
    for message in state["messages"][-50:]:
        if (
            message.get("sender") == "operator"
            and message.get("type") == "investigation_request"
        ):
            attach(
                root_id,
                {
                    "id": "task:" + digest([case_id, message["id"]]),
                    "kind": "action",
                    "label": "Задача принята" if ru else "Task accepted",
                },
                "Задача кейса" if ru else "Case task",
            )
        diagnostic = message.get("diagnostic")
        if type(diagnostic) is dict and diagnostic.get("stage") == "authorization":
            attach(
                root_id,
                {
                    "id": "preflight:" + digest([case_id, message["id"]]),
                    "kind": "action",
                    "label": (
                        "Проверка разрешения: " if ru else "Authority preflight: "
                    )
                    + str(diagnostic.get("reason_code", "unavailable"))[:100],
                },
                "Проверка разрешения" if ru else "Authority preflight",
            )

    for run in runs[-25:]:
        run_id = run["run_id"]
        try:
            executions = records_for_run(host, case_id, run, actor)
        except FileNotFoundError:
            incomplete = True
            continue
        group = "run:" + run_id
        href = case_href(case_id, locale)
        if not attach(
            root_id,
            {
                "id": group,
                "kind": "group",
                "label": "Запуск" if ru else "Run",
                "href": href,
            },
            "Запуск кейса" if ru else "Case run",
        ):
            break
        run_groups[run_id] = group
        incomplete |= not executions
        execution_nodes = {}
        for record in executions:
            log = _execution_log(record, case_id, run_id)
            if log is not None:
                entries.append(log)
            card = execution_card(record, case_id, run_id, ru)
            node_id = f"execution:{run_id}:{card['id']}"
            if not attach(
                group,
                {
                    "id": node_id,
                    "kind": "execution",
                    "label": card["name"],
                    "status": card["status"],
                    "outcome": card["execution"]["outcome"] or None,
                    "inspector_id": card["id"],
                    "inspector_href": card["execution"]["inspector_href"],
                },
                "Исполнение запуска" if ru else "Run execution",
            ):
                break
            execution_nodes[record["run_id"]] = node_id
            if _identifier(record.get("action_id")):
                attach(
                    node_id,
                    {
                        "id": "action:" + digest([node_id, record["action_id"]]),
                        "kind": "action",
                        "label": record["action_id"],
                    },
                    "Записанное действие" if ru else "Recorded action",
                )
            if artifact := record.get("artifact"):
                attach(
                    node_id,
                    {
                        "id": "evidence:" + digest([node_id, artifact]),
                        "kind": "evidence",
                        "label": ("Шаги исследования" if ru else "Investigation steps")
                        if artifact == "investigation_steps.json"
                        else artifact,
                        "href": href,
                    },
                    "Артефакт исполнения" if ru else "Execution artifact",
                )

        if any(record.get("artifact") for record in executions):
            child = host.inspect(run_id, actor, latest=False)
            if child.get("evidence_authenticated") is not True:
                raise PermissionError("execution_source_not_authenticated")
            for index, observation in enumerate(child["observations"]):
                parent = execution_nodes.get(observation["run_id"])
                if parent is None:
                    incomplete = True
                    continue
                if not attach(
                    parent,
                    {
                        "id": "observation:" + digest([parent, index]),
                        "kind": "observation",
                        "label": "Записанное наблюдение"
                        if ru
                        else "Recorded observation",
                        "outcome": status_label(observation["status"], ru),
                    },
                    "Наблюдение исполнения" if ru else "Execution observation",
                ):
                    break
            coverage = child.get("coverage", {})
            stop_reason = child.get("stop_reason")
            audit_rows.append(
                {
                    "run": run_id,
                    "discovery": sum(
                        record["kind"] == "discovery" for record in executions
                    ),
                    "observations": len(child["observations"]),
                    "decisions": child.get("recorded_decisions"),
                    "coverage": (
                        ("С проверками: " if ru else "With checks: ")
                        + f"{sum(bool(checks) for checks in coverage.values())}/{len(coverage)}"
                    )
                    if coverage
                    else None,
                    "stop_reason": stop_reason if stop_reason in _REASONS else None,
                    "partial_verifications": [
                        record
                        for record in executions
                        if record.get("fallback_budget_exhausted")
                    ],
                    "verification_budget_plan": child.get("verification_budget_plan"),
                }
            )

    summary = view["summary"]
    incomplete |= not summary.get("findings_complete", False)
    for finding in findings:
        run_id = finding["run_id"]
        if run_id not in run_groups:
            incomplete = True
            continue
        if not attach(
            run_groups[run_id],
            {
                "id": "finding:" + digest([run_id, finding["finding_id"]]),
                "kind": "finding",
                "label": finding["title"][:160],
                "href": case_href(case_id, locale),
            },
            "Запись находки" if ru else "Finding record",
        ):
            break
    entries.sort(
        key=lambda item: datetime.fromisoformat(item["timestamp"]), reverse=True
    )
    return (
        {
            "kind": "investigation_graph",
            "title": "Граф исследования" if ru else "Investigation Canvas",
            "canvas_key": digest([actor["user_id"], case_id]),
            "state": "incomplete" if incomplete else "ready",
            "nodes": nodes,
            "edges": edges,
        },
        {
            "kind": "technical_logs",
            "state": "incomplete"
            if len(entries) > 64
            else "ready"
            if entries
            else "unavailable",
            "entries": entries[:64],
        },
        audit_rows,
    )


def workspace_research(host, case_id, actor, locale, query, *, embedded=False):
    import re
    from urllib.parse import urlencode, urlsplit

    from beeagent_module.integrations.beescan.executions import records_for_run

    ru = locale == "ru"
    tab = query["tab"]
    if not case_id:
        rows = host.history(actor)[:25]
        if tab == "nodes" and not rows:
            return {
                "layout": [
                    {
                        "type": "investigation_graph",
                        "width": 12,
                        "title": "Граф исследования" if ru else "Investigation Canvas",
                        "state": "ready",
                    }
                ]
            }
        return {
            "layout": [
                {
                    "type": "quick_links",
                    "width": 12,
                    "title": "Выберите кейс" if ru else "Select a Case",
                    "items": [
                        {
                            "label": row.get("display_title", row["case_id"]),
                            "href": "/beescan?"
                            + urlencode(
                                {"tab": tab, "lang": locale, "run_id": row["case_id"]}
                            ),
                        }
                        for row in rows
                    ],
                }
            ]
        }
    if tab == "terminal" and case_id.startswith("web-chat-"):
        state = host.conversations.read(case_id, actor)
        selected = query.get("terminal_session", "")
        sessions = list(state["terminal_sessions"].values())
        if selected and selected not in state["terminal_sessions"]:
            raise PermissionError("terminal_session_not_found")
        open_sessions = [session for session in sessions if not session["closed"]]
        if selected and state["terminal_sessions"][selected]["closed"]:
            selected = ""
        if not selected and open_sessions:
            selected = open_sessions[-1]["id"]
        rows = []
        for index, session in enumerate(sessions, 1):
            if session["closed"]:
                continue
            rows.append(
                {
                    "id": session["id"],
                    "label": f"Shell {index}",
                    "closed": session["closed"],
                    "href": "/beescan?"
                    + urlencode(
                        {
                            "panel" if embedded else "tab": "terminal",
                            "run_id": case_id,
                            "lang": locale,
                            "terminal_session": session["id"],
                        }
                    ),
                }
            )
        history = []
        if selected:
            for execution in state["terminal_sessions"][selected]["executions"][-32:]:
                inspector_id = "execution-" + execution["id"]
                history.append(
                    {
                        **execution,
                        "inspector_id": inspector_id,
                        "inspector_href": "/api/beescan/execution?"
                        + urlencode(
                            {
                                "case_id": case_id,
                                "run_id": case_id,
                                "execution_id": inspector_id,
                                "lang": locale,
                            }
                        ),
                    }
                )
        return {
            "layout": [
                {
                    "type": "managed_terminal",
                    "width": 12,
                    "tabs": rows,
                    "selected": selected,
                    "history": history,
                    "actions": {
                        "create": "beescan_terminal_create",
                        "execute": "beescan_terminal_execute",
                        "close": "beescan_terminal_close",
                    },
                    "context": {
                        "case_id": case_id,
                        "revision": str(state["revision"]),
                        "nonce": host.conversations.nonce(
                            actor, case_id, state["revision"]
                        ),
                    },
                }
            ]
        }

    if tab == "network" and case_id.startswith("web-chat-"):
        state = host.conversations.read(case_id, actor)
        view = {"revision": state["revision"], "context": state["context"]}
    else:
        view = host.inspect_case(case_id, actor)
        if not view.get("conversation"):
            return {
                "layout": [
                    {
                        "type": "state_grid",
                        "width": 12,
                        "title": "Данные недоступны" if ru else "Data unavailable",
                        "items": [{"label": "Case", "value": "Unavailable"}],
                    }
                ]
            }
        if tab == "nodes":
            graph, _, _ = _graph(
                host,
                view,
                actor,
                locale,
                view["summary"]["findings"],
                include_terminal=True,
            )
            return {"layout": [{**graph, "type": graph["kind"], "width": 12}]}
        state = host.conversations.read(case_id, actor)

    if state["revision"] != view["revision"]:
        raise ValueError("web_status_changed")
    unavailable = "Недоступно" if ru else "Unavailable"
    status_filter = query.get("http_status", "")
    tool_filter = query.get("tool", "")
    method_filter = query.get("method", "")
    run_filter = query.get("execution_run", "")
    search = query.get("q", "")
    exchange_filter = query.get("exchange", "")
    execution_filter = query.get("execution_id", "")
    network_route = {
        "panel" if embedded else "tab": "network",
        "run_id": case_id,
        "lang": locale,
    }
    if (
        status_filter
        and re.fullmatch(r"[1-5][0-9]{2}", status_filter) is None
        or tool_filter not in {"", "ZAP", "Discovery"}
        or method_filter
        not in {
            "",
            "unavailable",
            "GET",
            "HEAD",
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
            "OPTIONS",
        }
        or run_filter
        and not _identifier(run_filter)
        or execution_filter
        and not _identifier(execution_filter)
        or exchange_filter
        and re.fullmatch(r"[0-9a-f]{64}", exchange_filter) is None
        or len(search) > 128
    ):
        raise ValueError("invalid_network_filter")
    rows = []
    details = None
    statuses = set()
    target = view.get("context", {}).get("target", "")
    host_name = urlsplit(target).hostname or "" if isinstance(target, str) else ""
    for run in state["runs"][-25:]:
        if len(rows) >= 200:
            break
        for record in records_for_run(host, case_id, run, actor):
            if len(rows) >= 200:
                break
            card = execution_card(record, case_id, run["run_id"], ru)
            for exchange in record.get("http_records", []):
                statuses.add(exchange["status_code"])
                searchable = " ".join(
                    (
                        host_name,
                        exchange.get("path", ""),
                        exchange.get("method", ""),
                        card["name"],
                        "Discovery" if record["kind"] == "discovery" else card["name"],
                        str(exchange["status_code"]),
                        record["run_id"],
                        run["run_id"],
                        exchange["request_sha256"],
                    )
                ).casefold()
                if (
                    status_filter
                    and str(exchange["status_code"]) != status_filter
                    or tool_filter
                    and ("Discovery" if record["kind"] == "discovery" else card["name"])
                    != tool_filter
                    or run_filter
                    and run["run_id"] != run_filter
                    or method_filter
                    and exchange.get("method", "unavailable") != method_filter
                    or search
                    and search.casefold() not in searchable
                ):
                    continue
                href = "/beescan?" + urlencode(
                    {
                        **network_route,
                        "execution_run": run["run_id"],
                        "execution_id": record["id"],
                        "exchange": exchange["request_sha256"],
                    }
                )
                rows.append(
                    {
                        "time": _observation_time(exchange.get("observed_at"), locale),
                        "tool": card["name"],
                        "method": exchange.get("method", unavailable),
                        "path": exchange.get("path", unavailable),
                        "status": str(exchange["status_code"]),
                        "duration": str(exchange["duration_ms"]) + " ms"
                        if exchange.get("duration_ms") is not None
                        else "—",
                        "execution": record["run_id"][:16],
                        "evidence": exchange["request_sha256"][:12],
                        "details": {
                            "label": "Подробнее" if ru else "Details",
                            "href": href,
                        },
                    }
                )
                if (
                    exchange_filter == exchange["request_sha256"]
                    and run_filter == run["run_id"]
                    and (not execution_filter or execution_filter == record["id"])
                ):
                    details = (exchange, card, run, record)
                if len(rows) >= 200:
                    break
    description = (
        "Показаны только подтверждённые наблюдения; тела запросов и ответов недоступны. — означает, что время не сохранено."
        if ru
        else "Only authenticated observations are shown; request and response bodies are unavailable. — means timing was not recorded."
    )
    if not rows:
        description += (
            " По выбранным фильтрам наблюдений нет."
            if ru
            else " No observations match these filters."
        )
    layout = [
        {
            "type": "data_table",
            "width": 12,
            "id": "beescan-network",
            "title": "HTTP-наблюдения" if ru else "HTTP observations",
            "description": description,
            "toolbar": {
                "hidden": network_route,
                "fields": [
                    {
                        "name": "q",
                        "type": "text",
                        "label": "Поиск" if ru else "Search",
                        "value": search,
                    },
                    {
                        "name": "http_status",
                        "type": "select",
                        "label": "Код HTTP" if ru else "HTTP Status",
                        "placeholder": "Код HTTP" if ru else "HTTP Status",
                        "value": status_filter,
                        "options": [
                            {"value": str(code), "label": str(code)}
                            for code in sorted(statuses)
                        ],
                    },
                    {
                        "name": "tool",
                        "type": "select",
                        "label": "Инструмент" if ru else "Tool",
                        "placeholder": "Инструмент" if ru else "Tool",
                        "value": tool_filter,
                        "options": [
                            {"value": "ZAP", "label": "ZAP"},
                            {"value": "Discovery", "label": "Discovery"},
                        ],
                    },
                    {
                        "name": "method",
                        "type": "select",
                        "label": "Метод" if ru else "Method",
                        "placeholder": "Метод" if ru else "Method",
                        "value": method_filter,
                        "options": [{"value": "unavailable", "label": unavailable}]
                        + [
                            {"value": method, "label": method}
                            for method in (
                                "GET",
                                "HEAD",
                                "POST",
                                "PUT",
                                "PATCH",
                                "DELETE",
                                "OPTIONS",
                            )
                        ],
                    },
                    {
                        "name": "execution_run",
                        "type": "select",
                        "label": "Запуск" if ru else "Run",
                        "placeholder": "Запуск" if ru else "Run",
                        "value": run_filter,
                        "options": [
                            {"value": item["run_id"], "label": item["run_id"][:16]}
                            for item in state["runs"][-25:]
                        ],
                    },
                ],
                "apply": {"label": "Применить" if ru else "Apply", "href": "/beescan"},
            },
            "columns": [
                {
                    "key": key,
                    "label": label,
                    "cell": "link" if key == "details" else "text",
                }
                for key, label in (
                    ("time", "Время" if ru else "Time"),
                    ("tool", "Инструмент" if ru else "Tool"),
                    ("method", "Метод" if ru else "Method"),
                    ("path", "Хост / путь" if ru else "Host / Path"),
                    ("status", "Код HTTP" if ru else "HTTP Status"),
                    ("duration", "Длительность" if ru else "Duration"),
                    ("execution", "Исполнение" if ru else "Execution"),
                    ("evidence", "Доказательство" if ru else "Evidence"),
                    ("details", "Подробнее" if ru else "Details"),
                )
            ],
            "rows": rows,
        }
    ]
    if exchange_filter:
        if details is None:
            raise PermissionError("network_observation_not_found")
        exchange, card, run, record = details
        layout.append(
            {
                "type": "http_evidence",
                "width": 12,
                "id": "beescan-http-evidence",
                "title": "HTTP evidence",
                "tabs": [
                    {
                        "id": "request",
                        "label": "Request",
                        "items": [
                            {
                                "label": "Method",
                                "value": exchange.get("method", unavailable),
                            },
                            {
                                "label": "Path",
                                "value": exchange.get("path", unavailable),
                            },
                            {"label": "Host", "value": host_name or unavailable},
                            {
                                "label": "Request reference",
                                "value": exchange["request_sha256"],
                            },
                            {"label": "Headers", "value": unavailable},
                            {"label": "Body", "value": unavailable},
                        ],
                    },
                    {
                        "id": "response",
                        "label": "Response",
                        "items": [
                            {
                                "label": "HTTP Status",
                                "value": str(exchange["status_code"]),
                            },
                            {
                                "label": "Duration",
                                "value": str(exchange["duration_ms"]) + " ms"
                                if exchange.get("duration_ms") is not None
                                else unavailable,
                            },
                            {"label": "Headers", "value": unavailable},
                            {"label": "Body", "value": unavailable},
                        ],
                    },
                    {
                        "id": "evidence",
                        "label": "Evidence",
                        "items": [
                            {"label": "Tool", "value": card["name"]},
                            {
                                "label": "Time",
                                "value": _observation_time(
                                    exchange.get("observed_at"), locale
                                ),
                            },
                            {"label": "Run", "value": run["run_id"]},
                            {"label": "Execution", "value": record["run_id"]},
                        ],
                    },
                ],
            }
        )
        layout.append(
            {
                "type": "quick_links",
                "width": 12,
                "title": "Related views",
                "items": [
                    {
                        "label": "Граф" if ru else "Canvas",
                        "href": "/beescan?"
                        + urlencode(
                            {
                                **({} if embedded else {"tab": "nodes"}),
                                "run_id": case_id,
                                "lang": locale,
                            }
                        ),
                    },
                    {
                        "label": "Инспектор исполнения"
                        if ru
                        else "Execution Inspector",
                        "href": card["execution"]["inspector_href"],
                        "inspector_id": card["id"],
                    },
                ],
            }
        )
    return {"layout": layout}


def _case_overview(view, case_id, locale):
    ru = locale == "ru"
    conversation = view.get("conversation")
    context = view["context"] if conversation else (view.get("intake") or {})
    summary = view.get("summary", {})
    requests = (summary if conversation else view).get("request_count")
    unavailable = "Недоступно" if ru else "Unavailable"
    overview = {
        "kind": "key_value",
        "title": "Обзор" if ru else "Overview",
        "items": [
            {"label": label, "value": value}
            for label, value in (
                ("Кейс" if ru else "Case", case_id),
                (
                    "Цель" if ru else "Target",
                    context.get("target") or view.get("owner_target") or unavailable,
                ),
                ("Область" if ru else "Scope", context.get("scope", unavailable)),
                (
                    "Разрешение" if ru else "Authority",
                    context.get("authority", unavailable),
                ),
                (
                    "Дата" if ru else "Date",
                    _format_date_display(view["created_at"], locale),
                ),
                ("Статус" if ru else "Status", status_label(view["status"], ru)),
                (
                    "HTTP-запросы" if ru else "HTTP requests",
                    requests if requests is not None else unavailable,
                ),
            )
        ],
    }
    overview["items"][0].update(
        display=("Кейс " if ru else "Case ") + case_id[-8:], copy=True
    )
    return overview


def _workspace_overview(view, case_id, locale):
    ru = locale == "ru"
    summary = view.get("summary", {})
    unavailable = "Недоступно" if ru else "Unavailable"
    findings = summary.get("findings", [])
    complete = summary.get("findings_complete") is True
    runs = summary.get("runs")
    runs_available = isinstance(runs, list)
    if not runs_available:
        runs = []
    dispositions = {
        item["finding_id"]: item.get("review_disposition")
        or view.get("finding_reviews", {}).get(item["finding_id"], "candidate")
        for item in findings
        if type(item) is dict and isinstance(item.get("finding_id"), str)
    }
    values = [
        ("Status", status_label(view["status"], ru)),
        ("HTTP requests", summary.get("request_count")),
        ("Runs", len(runs) if runs_available else unavailable),
        ("Executions", summary.get("execution_count")),
        (
            "Partial runs",
            sum(item.get("status") == "PARTIAL" for item in runs)
            if runs_available
            else unavailable,
        ),
        ("Failed operations", summary.get("execution_errors")),
    ]
    if complete:
        values.extend(
            [
                ("High", sum(item.get("severity") == "high" for item in findings)),
                ("Medium", sum(item.get("severity") == "medium" for item in findings)),
                ("Low", sum(item.get("severity") == "low" for item in findings)),
                (
                    "Candidates",
                    sum(value == "candidate" for value in dispositions.values()),
                ),
                (
                    "Verified",
                    sum(value == "verified" for value in dispositions.values()),
                ),
            ]
        )
    else:
        values.extend(
            [
                ("High", unavailable),
                ("Medium", unavailable),
                ("Low", unavailable),
                ("Candidates", unavailable),
                ("Verified", unavailable),
            ]
        )
    labels = {
        "Status": "Статус",
        "HTTP requests": "HTTP-запросы",
        "Runs": "Запуски",
        "Executions": "Исполнения",
        "Partial runs": "Частичные запуски",
        "Failed operations": "Ошибки исполнения",
        "High": "Высокий",
        "Medium": "Средний",
        "Low": "Низкий",
        "Candidates": "Кандидаты",
        "Verified": "Подтверждённые",
    }
    return {
        "type": "state_grid",
        "title": "Обзор" if ru else "Overview",
        "header_link": {
            "label": "Детали кейса" if ru else "Case details",
            "href": case_href(case_id, locale),
            "icon": "external-link",
        },
        "items": [
            {
                "label": labels[label] if ru else label,
                "value": value if value is not None else unavailable,
            }
            for label, value in values
        ],
    }


def _case_findings(view, case_id, locale, severity=None):
    summary = view.get("summary", {})
    authenticated = view.get("evidence_authenticated") is True
    conversation = view.get("conversation")
    unavailable = "Недоступно" if locale == "ru" else "Unavailable"
    if conversation:
        findings = summary["findings"]
        complete_findings = summary.get("findings_complete", False)
    else:
        findings = view["findings"] if authenticated else []
        complete_findings = authenticated
    visible_findings = []
    finding_links = []
    for finding in findings:
        disposition = finding.get("review_disposition") or view.get(
            "finding_reviews", {}
        ).get(finding["finding_id"], "candidate")
        if severity and (
            finding.get("severity") != severity or disposition != "verified"
        ):
            continue
        visible_findings.append(finding)
        finding_links.append(
            {
                "label": f"{finding['title']} · {finding.get('severity', unavailable)} · {disposition}",
                "href": case_href(case_id, locale),
            }
        )
    return visible_findings, finding_links, complete_findings


def _canvas_chat(host, case_id, actor, locale, query):
    href = "/beescan?" + urlencode({"lang": locale})

    chat_query = {"lang": locale}
    if case_id:
        chat_query["run_id"] = case_id
    if "message_page" in query:
        chat_query["message_page"] = query["message_page"]

    chat = conversation_workspace(host, chat_query, actor, history_limit=0)["layout"][0]
    composer = chat["composer"]

    def canvas_action(action):
        if action is None:
            return None

        navigate = action.get("navigate")
        if navigate is None:
            return action

        return {
            **action,
            "navigate": {**navigate, "href": href},
        }

    menu = composer.get("menu")
    if menu:
        menu = {
            **menu,
            "items": [
                {
                    **item,
                    "action": canvas_action(item["action"]),
                }
                if isinstance(item, dict)
                else item
                for item in menu["items"]
            ],
        }

    chips = [
        {
            **chip,
            "edit": canvas_action(chip.get("edit")),
            "remove": canvas_action(chip.get("remove")),
        }
        for chip in composer.get("chips", [])
    ]

    chat.update(
        new_href=href,
        history=[],
        search=None,
        context=None,
        messages=[{**message, "actions": []} for message in chat["messages"]],
        composer={
            **composer,
            "action_id": "beescan_send",
            "fields": [
                {
                    **field,
                    "value": "standard",
                }
                if field["name"] == "mode" and not case_id
                else field
                for field in composer["fields"]
                if field["name"] in {"message", "mode"}
            ],
            "menu": menu,
            "chips": chips,
            "primary": None,
            "navigate": (None if case_id else {**composer["navigate"], "href": href}),
            **(
                {
                    "sync_href": "/api/beescan/status?"
                    + urlencode(
                        {"run_id": case_id, "lang": locale, "canvas": "controls"}
                    )
                }
                if case_id
                else {}
            ),
        },
    )
    if chat["refresh"]:
        chat["refresh"]["href"] += "&canvas=graph"

    return chat


def canvas_workspace(host, case_id, actor, locale, query):
    for attempt in range(3):
        try:
            return _canvas_workspace(host, case_id, actor, locale, query)
        except ValueError as exc:
            if str(exc) != "web_status_changed" or attempt == 2:
                raise


def canvas_case_items(host, actor, locale, case_id, cursor=None, search=""):
    ru = locale == "ru"
    workspace_href = "/beescan?" + urlencode({"run_id": case_id, "lang": locale})
    new_href = "/beescan?" + urlencode({"lang": locale})
    items = []
    rows, next_cursor = host.history_page(actor, cursor=cursor, search=search)
    for row in rows:
        try:
            rename = history_actions(
                host, row, actor, workspace_href, new_href, case_id, ru
            )[0]
            deletion = None
            if (
                row["case_id"].startswith("web-chat-")
                and not rename["disabled"]
                and row["status"] not in {"QUEUED", "RUNNING"}
            ):
                deletion = canvas_delete_action(row, rename, ru)
            items.append(
                {
                    "id": row["case_id"],
                    "title": row.get("display_title", row["case_id"]),
                    "href": "/beescan?"
                    + urlencode({"run_id": row["case_id"], "lang": locale}),
                    "active": row["case_id"] == case_id,
                    "rename": rename,
                    "delete": deletion,
                }
            )
        except OSError, ValueError, TypeError, KeyError:
            continue
    return {"items": items, "next_cursor": next_cursor}


def canvas_delete_action(row, rename, ru):
    return {
        "action_id": "beescan_delete",
        "label": "Удалить" if ru else "Delete",
        "modal_title": "Удалить кейс?" if ru else "Delete Case?",
        "confirm_label": "Удалить" if ru else "Delete",
        "confirmation": (
            f"Удалить „{row['display_title']}“? Это действие нельзя отменить."
            if ru
            else f"Delete “{row['display_title']}”? This action cannot be undone."
        ),
        "args": {**rename["args"], "confirmation": "DELETE"},
        "fields": [],
    }


def _canvas_workspace(host, case_id, actor, locale, query):
    ru = locale == "ru"
    active = query.get("panel")
    unreadable = "Недоступно" if ru else "Unavailable"
    select_case = "Noname"
    graph = {
        "type": "investigation_graph",
        "title": "Граф исследования" if ru else "Investigation Canvas",
        "state": "ready",
    }
    overview = [
        {
            "type": "state_grid",
            "title": select_case,
            "items": [],
        }
    ]
    network = overview
    results = overview
    graph_tools = overview
    terminal = overview
    supports_chat = False
    view = None
    if case_id:
        view = host.inspect_case(case_id, actor)
        findings, finding_links, complete = _case_findings(view, case_id, locale)
        overview = [
            _workspace_overview(view, case_id, locale),
            {
                "type": "quick_links",
                "title": "Кейс" if ru else "Case",
                "items": [
                    {
                        "label": view["display_title"],
                        "href": case_href(case_id, locale),
                    }
                ],
            },
        ]
        try:
            terminal = workspace_research(
                host,
                case_id,
                actor,
                locale,
                {
                    "tab": "terminal",
                    **(
                        {"terminal_session": query["terminal_session"]}
                        if query.get("terminal_session")
                        else {}
                    ),
                },
                embedded=True,
            )["layout"]
        except FileNotFoundError, PermissionError:
            if query.get("terminal_session"):
                raise
            terminal = [{"type": "state_grid", "title": unreadable, "items": []}]
        if view.get("conversation"):
            supports_chat = True
            network = [
                {
                    "type": "data_table",
                    "width": 12,
                    "id": "beescan-network",
                    "title": "HTTP-наблюдения" if ru else "HTTP observations",
                    "description": (
                        "Наблюдения будут загружены при открытии панели."
                        if ru
                        else "Observations load when the panel opens."
                    ),
                    "toolbar": {},
                    "columns": [
                        {
                            "key": key,
                            "label": label,
                            "cell": "link" if key == "details" else "text",
                        }
                        for key, label in (
                            ("time", "Время" if ru else "Time"),
                            ("tool", "Инструмент" if ru else "Tool"),
                            ("method", "Метод" if ru else "Method"),
                            ("path", "Хост / путь" if ru else "Host / Path"),
                            ("status", "Код HTTP" if ru else "HTTP Status"),
                            ("duration", "Длительность" if ru else "Duration"),
                            ("execution", "Исполнение" if ru else "Execution"),
                            ("evidence", "Доказательство" if ru else "Evidence"),
                            ("details", "Подробнее" if ru else "Details"),
                        )
                    ],
                    "rows": [],
                }
            ]
            projection, _, _ = _graph(host, view, actor, locale, findings)
            graph.update(projection)
            graph_tools = [
                {
                    "type": "graph_navigation",
                    "title": "Инструменты графа" if ru else "Graph tools",
                    "nodes": projection["nodes"],
                    "edges": projection["edges"],
                }
            ]
            if active == "network":
                try:
                    network = workspace_research(
                        host,
                        case_id,
                        actor,
                        locale,
                        {**query, "tab": "network"},
                        embedded=True,
                    )["layout"]
                except FileNotFoundError:
                    if query.get("exchange"):
                        raise
                    network = [{"type": "state_grid", "title": unreadable, "items": []}]
        else:
            graph["state"] = "unavailable"
            network = [{"type": "state_grid", "title": unreadable, "items": []}]
        results = [
            {
                "type": "quick_links",
                "title": "Находки" if ru else "Findings",
                "items": finding_links
                or [
                    {
                        "label": ("Нет находок" if ru else "No findings")
                        if complete
                        else unreadable,
                    }
                ],
            },
            {
                "type": "quick_links",
                "title": "Доказательства и отчёт" if ru else "Evidence and report",
                "items": [
                    {
                        "label": "Открыть сохранённый кейс"
                        if ru
                        else "Open saved Case",
                        "href": case_href(case_id, locale),
                    }
                ],
            },
        ]
    current_row = view
    workspace_href = (
        "/beescan?" + urlencode({"run_id": case_id, "lang": locale})
        if case_id
        else "/beescan?" + urlencode({"lang": locale})
    )

    def delete_action(row):
        if not row["case_id"].startswith("web-chat-"):
            return None
        rename = history_actions(
            host,
            row,
            actor,
            workspace_href,
            "/beescan?" + urlencode({"lang": locale}),
            case_id,
            ru,
        )[0]
        if rename["disabled"] or row["status"] in {"QUEUED", "RUNNING"}:
            return None
        return canvas_delete_action(row, rename, ru)

    case_selector = {
        "title": current_row.get("display_title", "Noname")
        if current_row
        else select_case,
        "identity": "",
        "new_href": "/beescan?" + urlencode({"lang": locale}),
        "list_href": "/api/beescan/cases",
        "status_href": "/api/beescan/status",
        "new_action": {
            "action_id": "beescan_conversation_create",
            "args": {"nonce": host.nonce(actor)},
        }
        if actor["role"] in {"operator", "admin"}
        else None,
        "rename": None,
        "items": [],
    }
    if current_row:
        case_selector["delete"] = delete_action(current_row)
        case_selector["rename"] = history_actions(
            host,
            current_row,
            actor,
            workspace_href,
            "/beescan?" + urlencode({"lang": locale}),
            case_id,
            ru,
        )[0]
        if case_id.startswith("web-chat-") and not case_selector["rename"]["disabled"]:
            case_selector["duplicate"] = {
                "action_id": "beescan_duplicate",
                "label": "Дублировать" if ru else "Duplicate",
                "confirmation": (
                    "Скопировать название и цель? Доступ, история и доказательства не переносятся."
                    if ru
                    else "Copy the title and target? Access, history and evidence stay in the original Case."
                ),
                "args": {
                    **case_selector["rename"]["args"],
                    "confirmation": "DUPLICATE",
                },
                "fields": [],
                "navigate": {
                    "href": case_selector["new_href"],
                    "param": "run_id",
                    "result_key": "case_id",
                },
            }
    panels = (
        (
            "tools",
            "Инструменты графа" if ru else "Graph tools",
            "git-fork",
            graph_tools,
        ),
        ("overview", "Обзор" if ru else "Overview", "layout-dashboard", overview),
        ("network", "Сеть" if ru else "Network", "network", network),
        ("results", "Результаты" if ru else "Results", "report", results),
        ("terminal", "Терминал" if ru else "Terminal", "terminal-2", terminal),
    )
    return {
        "layout": [
            {
                "type": "canvas_workspace",
                "width": 12,
                "case_id": case_id,
                "case_selector": case_selector,
                "canvas": graph,
                "active_panel": active,
                **(
                    {"chat": _canvas_chat(host, case_id, actor, locale, query)}
                    if supports_chat
                    else {
                        "chat_notice": (
                            "В этом сохранённом кейсе нет диалога."
                            if ru
                            else "This saved Case has no conversation."
                        ),
                    }
                ),
                "panels": [
                    {"id": key, "label": label, "icon": icon, "children": children}
                    for key, label, icon, children in panels
                ],
            }
        ]
    }


def case_detail(host, case_id, actor, locale, severity, tab="overview"):
    ru = locale == "ru"
    view = host.inspect_case(case_id, actor)
    conversation = view.get("conversation")
    summary = view.get("summary", {})
    unavailable = "Недоступно" if ru else "Unavailable"
    overview = _case_overview(view, case_id, locale)
    visible_findings, finding_links, complete_findings = _case_findings(
        view, case_id, locale, severity
    )
    if conversation:
        graph, logs, audit_rows = _graph(host, view, actor, locale, visible_findings)
    else:
        graph = {
            "kind": "investigation_graph",
            "title": "Граф исследования" if ru else "Investigation Canvas",
            "state": "unavailable",
        }
        logs = {"kind": "technical_logs", "state": "unavailable"}
        audit_rows = []
    navigation = {
        "kind": "links",
        "title": "Разделы кейса" if ru else "Case views",
        "items": [
            {
                "label": "Обзор" if ru else "Overview",
                "href": case_href(case_id, locale, severity),
            },
            *[
                {
                    "label": label,
                    "href": "/beescan?"
                    + urlencode({"tab": tab_name, "run_id": case_id, "lang": locale}),
                }
                for tab_name, label in (
                    ("nodes", "Ноды" if ru else "Nodes"),
                    ("terminal", "Терминал" if ru else "Terminal"),
                    ("network", "Network"),
                )
            ],
        ],
    }
    audit = {
        "kind": "table" if audit_rows else "text",
        "title": "Разведка и покрытие" if ru else "Discovery and coverage",
        "columns": [
            {"key": key, "label": label}
            for key, label in (
                ("run", "Запуск" if ru else "Run"),
                ("discovery", "Исполнения разведки" if ru else "Discovery executions"),
                ("observations", "Наблюдения" if ru else "Observations"),
                ("decisions", "Записанные решения" if ru else "Recorded decisions"),
                ("coverage", "Покрытие" if ru else "Coverage"),
                ("stop_reason", "Причина остановки" if ru else "Stop reason"),
            )
        ],
        "rows": [
            {
                key: value if value is not None else unavailable
                for key, value in row.items()
            }
            for row in audit_rows
        ],
        "body": unavailable,
    }
    finding_title = "Находки" if ru else "Findings"
    if severity:
        finding_title += f" · {severity.title()}"
    evidence_links = [
        {"label": item["run_id"], "href": case_href(case_id, locale)}
        for item in summary.get("runs", [])
    ]
    if not evidence_links:
        evidence_links.append(
            {
                "label": "Результаты" if ru else "Results",
                "href": results_href(view["run_id"], locale),
            }
        )

    reason = view.get("reason") if view.get("reason") in _REASONS else None
    diagnostics = {
        "kind": "key_value",
        "title": "Диагностика" if ru else "Diagnostics",
        "items": [
            {
                "label": "Код диагностики" if ru else "Diagnostic code",
                "value": reason or unavailable,
            },
            {
                "label": "Результат" if ru else "Outcome",
                "value": (
                    (
                        "Ответы на контрольные запросы неоднозначны."
                        if ru
                        else "The control responses were ambiguous."
                    )
                    if reason == "verification_controls_ambiguous"
                    else status_label(view["status"], ru)
                ),
            },
        ],
    }

    for row in audit_rows:
        plan = row.get("verification_budget_plan")
        if plan and not plan["sufficient"]:
            diagnostics["items"].append(
                {
                    "label": "Бюджет проверки" if ru else "Verification budget",
                    "value": (
                        ("Необходимо " if ru else "Required ")
                        + str(plan["required_requests"])
                        + (", доступно " if ru else ", available ")
                        + str(plan["effective_requests"])
                    ),
                }
            )
            if "approval_budget" in plan:
                approval_limited = plan["approval_budget"] < plan["remaining_budget"]
                investigation_limited = (
                    plan["remaining_budget"] < plan["approval_budget"]
                )
                diagnostics["items"].append(
                    {
                        "label": "Источник ограничения" if ru else "Limiting budget",
                        "value": (
                            (
                                ("Разрешение ZAP" if ru else "ZAP approval")
                                if approval_limited
                                else (
                                    "Остаток Investigation"
                                    if ru
                                    else "Remaining investigation budget"
                                )
                                if investigation_limited
                                else (
                                    "Разрешение ZAP и остаток Investigation"
                                    if ru
                                    else "ZAP approval and remaining investigation budget"
                                )
                            )
                            + f": {plan['effective_requests']}. "
                            + (
                                (
                                    "Измените разрешённый бюджет ZAP."
                                    if ru
                                    else "Adjust the authorized ZAP budget."
                                )
                                if approval_limited
                                else (
                                    "Выберите Deep или измените общий разрешённый бюджет."
                                    if ru
                                    else "Choose Deep or adjust the authorized overall budget."
                                )
                                if investigation_limited
                                else (
                                    "Измените оба разрешённых бюджета."
                                    if ru
                                    else "Adjust both authorized budgets."
                                )
                            )
                        ),
                    }
                )
        for record in row.get("partial_verifications", []):
            diagnostics["items"].extend(
                [
                    {
                        "label": "Профиль" if ru else "Profile",
                        "value": record["profile"],
                    },
                    {
                        "label": "Обоснование профиля" if ru else "Profile selection",
                        "value": (
                            "Выбран наблюдаемый параметр; соответствие технике лаборатории не установлено."
                            if ru
                            else "An observed parameter was selected; technique suitability is not established."
                        ),
                    },
                    {
                        "label": "Критерий подтверждения"
                        if ru
                        else "Positive criterion",
                        "value": (
                            "Положительный oracle при корректных отрицательных controls."
                            if ru
                            else "A positive oracle with valid negative controls."
                        ),
                    },
                    {
                        "label": "Endpoint",
                        "value": record.get("endpoint_path") or unavailable,
                    },
                    {
                        "label": "Параметры" if ru else "Parameters",
                        "value": ", ".join(record.get("parameter_names", []))
                        or unavailable,
                    },
                    {
                        "label": "Причина неполной проверки"
                        if ru
                        else "Partial verification reason",
                        "value": (
                            "Бюджет запросов исчерпан до дополнительной серии контрольных запросов."
                            if ru
                            else "The request budget was exhausted before additional control requests."
                        ),
                    },
                    {
                        "label": "Следующий шаг" if ru else "Next step",
                        "value": (
                            "Повторить проверку только с действующим разрешением и достаточным бюджетом."
                            if ru
                            else "Retry verification only with valid authorization and a sufficient budget."
                        ),
                    },
                ]
            )

    from beeagent_module.interfaces.ui.beescan import review_workspace

    review_blocks = []
    if not severity and conversation:
        for item in summary.get("runs", [])[-25:]:
            if item.get("authenticated") and item.get("status") == "CANDIDATE":
                child = host.inspect(item["run_id"], actor)
                review_blocks.extend(review_workspace(host, child, actor, locale))
    elif not severity:
        review_blocks = review_workspace(host, view, actor, locale)
    return {
        "page_id": case_id,
        "title": (("Кейс " if ru else "Case ") + case_id[-8:])
        if view["display_title"] == case_id
        else view["display_title"],
        "back_href": "/beescan?tab=results",
        "layout": review_blocks if tab != "nodes" else [],
        "sections": [graph, navigation]
        if tab == "nodes"
        else [
            overview,
            audit,
            diagnostics,
            {
                "kind": "links" if finding_links else "text",
                "title": finding_title,
                "items": finding_links,
                "body": ("Нет находок" if ru else "No findings")
                if complete_findings
                else unavailable,
            },
            {
                "kind": "links",
                "title": "Доказательства, проверка и отчёт"
                if ru
                else "Evidence, Review and Report",
                "items": [
                    {
                        "label": "Граф исследования" if ru else "Investigation Canvas",
                        "href": case_href(case_id, locale, severity, tab="nodes"),
                    },
                    *evidence_links,
                ]
                if conversation
                else evidence_links,
            },
            logs,
        ],
    }
