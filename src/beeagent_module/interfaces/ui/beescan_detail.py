import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit

from beeagent_module.integrations.beescan.case_state import digest, load_case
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


def _graph_relation(relation, ru):
    labels = {
        "link": ("links_to", "Ссылка на" if ru else "Links to"),
        "identity": ("links_to", "Идентичность" if ru else "Identity"),
        "author": ("links_to", "Автор" if ru else "Author"),
        "authentication": (
            "authentication",
            "Аутентификация" if ru else "Authentication",
        ),
        "resource": ("resource", "Ресурс" if ru else "Resource"),
        "comment": ("comment", "Комментарий" if ru else "Comment"),
        "metadata": ("metadata", "Метаданные" if ru else "Metadata"),
        "form": ("form", "Форма" if ru else "Form"),
        "robots": ("robots", "Robots"),
        "sitemap": ("sitemap", "Карта сайта" if ru else "Sitemap"),
        "standard": (
            "resource",
            "Стандартный ресурс" if ru else "Standard resource",
        ),
        "backup": ("resource", "Резервный ресурс" if ru else "Backup resource"),
    }
    return labels.get(relation)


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
        "run_id": run_id,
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
    nodes = []
    edges = []
    incomplete = False
    entries = []
    audit_rows = []

    entity_ids = {}
    entity_evidence = {}
    source_views = {}
    resource_evidence = {}
    resource_nodes_by_path = {}
    resource_nodes_by_response = {}
    resource_origins = {}
    edge_by_key = {}
    node_limit = 4096
    resource_exact_urls = set()
    graph_resource_urls = set()
    static_resource_urls = set()
    resource_group_ids = set()
    resource_observation_count = 0

    def resource_identity(origin, relative_url):
        parsed = urlsplit(relative_url)
        query_pairs = tuple(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
        parameter_names = tuple(sorted({name for name, _ in query_pairs}))
        path = parsed.path or "/"
        identity = [origin, path, query_pairs]
        safe_path = re.sub(
            r"(?i)(?<![a-z0-9])(?:[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{24,})(?![a-z0-9])",
            "{id}",
            path,
        )
        label = safe_path + (
            " · ?" + ", ".join(parameter_names) if parameter_names else ""
        )
        return identity, label, path

    def add_edge(source, target, relation, label, evidence_refs, *, secondary=False):
        nonlocal incomplete
        key = (source, target, relation, label)
        valid_refs = {
            ref for ref in evidence_refs if isinstance(ref, str) and _identifier(ref)
        }
        if len(valid_refs) != len(evidence_refs):
            incomplete = True
        edge = edge_by_key.get(key)
        if edge is None:
            if len(edges) >= 300:
                incomplete = True
                return
            edge = {
                "id": "relation:" + digest([case_id, *key]),
                "source": source,
                "target": target,
                "relation": relation,
                "label": label,
                "secondary": secondary,
                "evidence_refs": [],
                "evidence_count": 0,
                "evidence_count_truncated": False,
            }
            edge_by_key[key] = edge
            edges.append(edge)
        refs = set(edge["evidence_refs"])
        refs.update(valid_refs)
        edge["evidence_count"] = min(len(refs), 128)
        edge["evidence_count_truncated"] = len(refs) > 128
        edge["evidence_refs"] = sorted(refs)[:128]

    def static_resource(path):
        return path.lower().endswith(
            (
                ".avif",
                ".bmp",
                ".css",
                ".eot",
                ".gif",
                ".ico",
                ".jpeg",
                ".jpg",
                ".js",
                ".map",
                ".png",
                ".svg",
                ".ttf",
                ".webp",
                ".woff",
                ".woff2",
            )
        )

    def graph_resource(path, relation=None):
        parsed = urlsplit(path)
        normalized = parsed.path.casefold()
        if (
            normalized in {"/robots.txt", "/sitemap.xml"}
            or normalized.startswith("/sitemap-")
            and normalized.endswith((".xml", ".xml.gz"))
        ):
            return False
        if relation in {
            "authentication",
            "author",
            "backup",
            "comment",
            "form",
            "identity",
            "metadata",
        }:
            return True
        if parsed.path == "/":
            return True
        path_parts = {
            part
            for segment in normalized.strip("/").replace("_", "-").split("/")
            for part in segment.split("-")
        }
        if path_parts.intersection(
            {
                "account",
                "admin",
                "api",
                "auth",
                "login",
                "profile",
                "security",
                "session",
                "user",
            }
        ):
            return True
        try:
            parameters = {
                name.casefold()
                for name, _ in parse_qsl(
                    parsed.query,
                    keep_blank_values=True,
                    strict_parsing=True,
                )
            }
        except ValueError:
            return False
        return bool(
            parameters.intersection(
                {
                    "account",
                    "account_id",
                    "id",
                    "owner",
                    "owner_id",
                    "author",
                    "author_id",
                    "authorid",
                    "post",
                    "post_id",
                    "postid",
                    "sub",
                    "user",
                    "user_id",
                    "userid",
                }
            )
        )

    def add_entity(
        identity,
        entity_type,
        label,
        evidence_refs,
        href,
        *,
        resource_state=None,
        presentation_group_key=None,
        presentation_group_label=None,
    ):
        nonlocal incomplete
        node_id = "entity:" + digest([case_id, entity_type, identity])
        if node_id not in entity_ids:
            if len(nodes) >= node_limit:
                incomplete = True
                return None
            entity_ids[node_id] = len(nodes)
            entity_evidence[node_id] = set()
            nodes.append(
                {
                    "id": node_id,
                    "kind": "entity",
                    "entity_type": entity_type,
                    "label": label[:160],
                    "evidence_count": 0,
                    "href": href,
                }
            )
        refs = entity_evidence[node_id]
        valid_refs = [ref for ref in evidence_refs if isinstance(ref, str)]
        if len(valid_refs) != len(evidence_refs):
            incomplete = True
        refs.update(valid_refs)
        nodes[entity_ids[node_id]]["evidence_count"] = min(len(refs), 128)
        nodes[entity_ids[node_id]]["evidence_count_truncated"] = len(refs) > 128
        node = nodes[entity_ids[node_id]]
        if entity_type == "resource" and resource_state in {
            "discovered-only",
            "HTTP-observed",
        }:
            current_state = node.get("resource_state")
            if current_state != "HTTP-observed" or resource_state == "HTTP-observed":
                node["resource_state"] = resource_state
            if presentation_group_key and presentation_group_label:
                node["presentation_group_key"] = presentation_group_key
                node["presentation_group_label"] = presentation_group_label[:120]
        return node_id

    entity_sources = []
    if view.get("evidence_authenticated") is True:
        entity_sources.append((view.get("run_id", case_id), view))
    elif view.get("conversation"):
        for run in runs[-25:]:
            try:
                child = host.inspect(run["run_id"], actor, latest=False)
            except OSError, ValueError, RuntimeError, KeyError, TypeError:
                incomplete = True
                continue
            if (
                child.get("evidence_authenticated") is True
                and (
                    view.get("conversation") is True or child.get("case_id") == case_id
                )
                and child.get("run_id") == run["run_id"]
            ):
                source_views[run["run_id"]] = child
                entity_sources.append((run["run_id"], child))
            else:
                incomplete = True
    for source_run_id, child in entity_sources:
        if child.get("evidence_authenticated") is True:
            source_views[source_run_id] = child

    if entity_sources and hasattr(host, "storage"):
        for source_run_id, _ in entity_sources:
            try:
                case_data, _ = load_case(host.storage, source_run_id)
            except FileNotFoundError, ValueError:
                incomplete = True
                continue
            resource_origins[source_run_id] = case_data.get("origin")
            schema_version = case_data.get("schema_version")
            if schema_version == 2:
                case_entries = case_data.get("entries", [])
            elif schema_version in {4, 7}:
                discovery = case_data.get("discovery")
                case_entries = (
                    discovery.get("entries") if type(discovery) is dict else None
                )
                if type(case_entries) is not list:
                    incomplete = True
                    continue
            else:
                continue
            href = case_href(case_id, locale) + "&tab=network"
            responses = {}
            resources = []
            source_resources = resource_evidence.setdefault(source_run_id, {})
            origin = urlsplit(case_data["origin"])
            evidence_refs = [
                ref
                for entry in case_entries
                for ref in entry["surface"]["evidence_refs"]
            ]
            if evidence_refs and origin.hostname:
                host_name = origin.hostname
                service_label = origin.scheme + "://" + origin.netloc
                host_node = add_entity(
                    [case_data["origin"], host_name],
                    "host",
                    host_name,
                    evidence_refs,
                    href,
                )
                service_node = add_entity(
                    [case_data["origin"]],
                    "service",
                    service_label,
                    evidence_refs,
                    href,
                )
            else:
                host_node = service_node = None
                incomplete = True
            if host_node and service_node:
                add_edge(
                    host_node,
                    service_node,
                    "service",
                    "Service",
                    evidence_refs,
                )
            for entry in case_entries:
                surface = entry["surface"]
                relative_url = surface["relative_url"]
                resource_observation_count += 1
                resource_exact_urls.add((case_data["origin"], relative_url))
                identity, label, path = resource_identity(
                    case_data["origin"], relative_url
                )
                if static_resource(path):
                    static_resource_urls.add((case_data["origin"], relative_url))
                    responses[surface["response_id"]] = None
                    resources.extend(surface["resources"])
                    continue
                if not graph_resource(relative_url):
                    responses[surface["response_id"]] = None
                    resources.extend(surface["resources"])
                    continue
                graph_resource_urls.add((case_data["origin"], relative_url))
                resource_group_ids.add(
                    digest([case_id, "resource-path", case_data["origin"], path])
                )
                surface_node = add_entity(
                    identity,
                    "resource",
                    label,
                    surface["evidence_refs"],
                    href,
                    resource_state="HTTP-observed",
                    presentation_group_key=digest(
                        [case_id, "resource-path", case_data["origin"], path]
                    ),
                    presentation_group_label=re.sub(
                        r"(?i)(?<![a-z0-9])(?:[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{24,})(?![a-z0-9])",
                        "{id}",
                        path,
                    ),
                )
                surface_refs = set(surface["evidence_refs"])
                responses[surface["response_id"]] = {
                    "node": surface_node,
                    "evidence_refs": surface_refs,
                }
                if surface_node is not None:
                    resource_nodes_by_response[
                        (source_run_id, surface["response_id"])
                    ] = surface_node
                    source_resources.setdefault(surface_node, set()).update(
                        surface["evidence_refs"]
                    )
                    resource_nodes_by_path.setdefault(
                        (case_data["origin"], path), set()
                    ).add(surface_node)
                    if service_node is not None:
                        add_edge(
                            service_node,
                            surface_node,
                            "resource",
                            "Ресурс" if ru else "Resource",
                            surface["evidence_refs"],
                            secondary=True,
                        )
                resources.extend(surface["resources"])
            for resource in resources:
                relation_label = _graph_relation(resource.get("relation"), ru)
                if relation_label is None:
                    incomplete = True
                    continue
                authenticated_refs = source_views[source_run_id].get("evidence_refs")
                source_record = responses.get(resource["source_response_id"])
                source = (
                    source_record.get("node") if type(source_record) is dict else None
                )
                relative_url = resource["relative_url"]
                resource_observation_count += 1
                resource_exact_urls.add((case_data["origin"], relative_url))
                identity, label, path = resource_identity(
                    case_data["origin"], relative_url
                )
                if static_resource(path):
                    static_resource_urls.add((case_data["origin"], relative_url))
                    continue
                if not graph_resource(relative_url, resource["relation"]):
                    continue
                graph_resource_urls.add((case_data["origin"], relative_url))
                resource_group_ids.add(
                    digest([case_id, "resource-path", case_data["origin"], path])
                )
                resource_refs = resource.get("evidence_refs")
                if (
                    source is None
                    or type(resource_refs) is not list
                    or not resource_refs
                    or any(not isinstance(ref, str) for ref in resource_refs)
                    or type(authenticated_refs) is not list
                    or not set(resource_refs).issubset(authenticated_refs)
                ):
                    incomplete = True
                    continue
                if resource.get("relation") == "identity":
                    incomplete = True
                target = add_entity(
                    identity,
                    "resource",
                    label,
                    resource_refs,
                    href,
                    resource_state="discovered-only",
                    presentation_group_key=digest(
                        [case_id, "resource-path", case_data["origin"], path]
                    ),
                    presentation_group_label=re.sub(
                        r"(?i)(?<![a-z0-9])(?:[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{24,})(?![a-z0-9])",
                        "{id}",
                        path,
                    ),
                )
                if target is None or source == target:
                    continue
                source_resources.setdefault(target, set()).update(resource_refs)
                resource_nodes_by_path.setdefault(
                    (case_data["origin"], path), set()
                ).add(target)
                relation, label = relation_label
                add_edge(
                    source,
                    target,
                    relation,
                    label,
                    resource_refs,
                    secondary=relation
                    not in {"links_to", "authentication", "resource", "form"},
                )

    allowed_dispositions = {"candidate", "verified", "rejected", "inconclusive"}
    run_ids = {run["run_id"] for run in runs}
    finding_sources = {}
    if type(findings) is list and len(findings) > 128:
        incomplete = True
    for finding in findings[:128] if type(findings) is list else []:
        if type(finding) is not dict:
            incomplete = True
            continue
        finding_id = finding.get("finding_id")
        source_run_id = finding.get("run_id") or (
            view.get("run_id") if view.get("evidence_authenticated") is True else None
        )
        if not _identifier(finding_id) or not _identifier(source_run_id):
            incomplete = True
            continue
        if view.get("conversation") and source_run_id not in run_ids:
            incomplete = True
            continue
        child = source_views.get(source_run_id)
        if child is None:
            try:
                child = host.inspect(source_run_id, actor, latest=False)
            except OSError, ValueError, RuntimeError, KeyError, TypeError:
                incomplete = True
                continue
        if (
            child.get("evidence_authenticated") is not True
            or (
                view.get("conversation") is not True and child.get("case_id") != case_id
            )
            or child.get("run_id") != source_run_id
        ):
            incomplete = True
            continue
        child_findings = child.get("findings")
        if type(child_findings) is not list:
            incomplete = True
            continue
        source_finding = next(
            (
                item
                for item in child_findings
                if type(item) is dict and item.get("finding_id") == finding_id
            ),
            None,
        )
        if (
            source_finding is None
            or source_finding.get("status") != "candidate"
            or type(source_finding.get("title")) is not str
            or source_finding.get("severity") is not None
            and source_finding.get("severity") not in {"high", "medium", "low"}
            or finding.get("severity") != source_finding.get("severity")
        ):
            incomplete = True
            continue
        source_refs = child.get("evidence_refs")
        finding_refs = finding.get("evidence_refs", source_refs)
        if (
            type(source_refs) is not list
            or not source_refs
            or any(not _identifier(ref) for ref in source_refs)
            or type(finding_refs) is not list
            or not finding_refs
            or any(not _identifier(ref) for ref in finding_refs)
            or set(finding_refs) - set(source_refs)
        ):
            incomplete = True
            continue
        try:
            snapshot = None
            source_status = {}
            authenticated_status = None
            if any(ref.startswith("sse-") for ref in finding_refs):
                from beeagent_module.integrations.beescan.review_source import (
                    AssessmentSnapshot,
                )

                snapshot = AssessmentSnapshot(host.storage)
                source_status = snapshot.json(
                    source_run_id, "investigation_status.json"
                )
                authenticated_status = host.inspect(source_run_id, actor, latest=False)
            access_records = source_status.get("access", [])
            if (
                source_status.get("run_id") != source_run_id
                or source_status.get("status") != child.get("status")
                or source_status.get("evidence_refs") != source_refs
                or type(access_records) is not list
                or snapshot is not None
                and (
                    type(authenticated_status) is not dict
                    or authenticated_status.get("evidence_authenticated") is not True
                    or authenticated_status.get("status") != child.get("status")
                    or authenticated_status.get("evidence_refs") != source_refs
                )
            ):
                access_records = []
            for access in access_records:
                if type(access) is not dict:
                    continue
                refs = access.get("evidence_refs") if type(access) is dict else None
                source = access.get("source") if type(access) is dict else None
                own = source.get("own") if type(source) is dict else None
                foreign = source.get("foreign") if type(source) is dict else None
                own_response_id = own.get("response_id") if type(own) is dict else None
                own_source_ref = own.get("source_ref") if type(own) is dict else None
                foreign_provenance_ref = (
                    foreign.get("provenance_ref") if type(foreign) is dict else None
                )
                if (
                    access.get("kind") != "single_session"
                    or access.get("pending") is not False
                    or access.get("reason") != "owner_only_foreign_disclosure"
                    or type(refs) is not list
                    or not refs
                    or len(refs) != len(set(refs))
                    or set(refs) - set(finding_refs)
                    or type(own) is not dict
                    or type(foreign) is not dict
                    or own.get("case_id") != source_run_id
                    or foreign.get("case_id") != source_run_id
                    or not _identifier(own_response_id)
                    or not _identifier(own_source_ref)
                    or foreign.get("provenance_kind") != "authenticated_http"
                    or not _identifier(foreign_provenance_ref)
                ):
                    continue
                access_run_id = access.get("run_id")
                if not _identifier(access_run_id):
                    continue
                from beeagent_module.integrations.beescan.access_control import (
                    load_single_session_case,
                )

                access_state, access_snapshot = load_case(host.storage, access_run_id)
                access_state, access_snapshot = load_single_session_case(
                    access_state, access_snapshot, access_run_id
                )
                access_record = access_snapshot.json(
                    access_run_id, "single_session_access.json"
                )
                access_result = access_snapshot.json(
                    access_run_id, "investigation_result.json"
                )
                intent = access_record.get("intent")
                source_digests = access_record.get("source_sha256")
                if (
                    access_state.get("parent_case_id") != source_run_id
                    or access_state.get("status") != "CANDIDATE"
                    or access_state.get("reason") != access.get("reason")
                    or access_state.get("evidence_refs") != refs
                    or source_digests != access.get("source_digests")
                    or type(intent) is not dict
                    or intent.get("case_id") != source_run_id
                    or intent.get("own_path")
                    != urlsplit(own.get("relative_url", "")).path
                    or intent.get("foreign_path") != foreign.get("endpoint_path")
                    or intent.get("principal_id") != own.get("principal_id")
                    or own.get("principal_id") != foreign.get("principal_id")
                    or own.get("session_id") != foreign.get("session_id")
                    or access_result.get("status") != "CANDIDATE"
                    or access_result.get("evidence_refs") != refs
                    or not any(
                        type(item) is dict
                        and item.get("finding_id") == finding_id
                        and item.get("status") == "candidate"
                        for item in access_result.get("findings", [])
                    )
                ):
                    continue
                access_snapshot.verify()
                own_path = urlsplit(own.get("relative_url", "")).path
                foreign_path = urlsplit(foreign.get("endpoint_path", "")).path
                origin = resource_origins.get(source_run_id)
                resource_node = resource_nodes_by_response.get(
                    (source_run_id, own_response_id)
                )
                if (
                    type(origin) is not str
                    or not own_path.startswith("/")
                    or own_path != foreign_path
                    or resource_node
                    not in resource_nodes_by_path.get((origin, own_path), set())
                ):
                    continue
                entity_evidence[resource_node].update(refs)
                resource_index = entity_ids[resource_node]
                resource_refs = entity_evidence[resource_node]
                nodes[resource_index]["evidence_count"] = min(len(resource_refs), 128)
                nodes[resource_index]["evidence_count_truncated"] = (
                    len(resource_refs) > 128
                )
                resource_evidence.setdefault(source_run_id, {}).setdefault(
                    resource_node, set()
                ).update(refs)
            if snapshot is not None:
                snapshot.verify()
        except OSError, ValueError, RuntimeError, KeyError, TypeError:
            incomplete = True
        reviews = child.get("finding_reviews", {})
        if type(reviews) is not dict:
            incomplete = True
            continue
        disposition = reviews.get(finding_id, "candidate")
        if (
            type(disposition) is not str
            or disposition not in allowed_dispositions
            or finding.get("review_disposition", disposition) != disposition
        ):
            incomplete = True
            continue
        previous = finding_sources.get(finding_id)
        if previous is None:
            finding_sources[finding_id] = {
                "source_run_id": source_run_id,
                "title": source_finding.get("title", "Finding"),
                "severity": source_finding.get("severity"),
                "disposition": disposition,
                "evidence_refs": set(finding_refs),
                "evidence_by_run": {source_run_id: set(finding_refs)},
            }
        elif previous["disposition"] != disposition or previous[
            "severity"
        ] != source_finding.get("severity"):
            previous["invalid"] = True
            incomplete = True
        else:
            previous["evidence_refs"].update(finding_refs)
            previous["evidence_by_run"].setdefault(source_run_id, set()).update(
                finding.get("evidence_refs", [])
            )

    for finding_id, finding in finding_sources.items():
        if finding.get("invalid"):
            continue
        finding_node = add_entity(
            finding_id,
            "finding",
            finding["title"],
            finding["evidence_refs"],
            case_href(case_id, locale) + "&tab=results",
        )
        if finding_node is not None:
            finding_data = nodes[entity_ids[finding_node]]
            finding_data["status"] = finding["disposition"]
            if finding["severity"] is not None:
                finding_data["severity"] = finding["severity"]
            finding_data["finding_id"] = finding_id
            source_run_id = next(iter(finding["evidence_by_run"]))
            inspector_id = "execution-" + source_run_id
            nodes[entity_ids[finding_node]]["inspector_id"] = inspector_id
            nodes[entity_ids[finding_node]]["inspector_href"] = (
                "/api/beescan/execution?"
                + urlencode(
                    {
                        "case_id": case_id,
                        "run_id": source_run_id,
                        "execution_id": "execution-" + source_run_id,
                        "lang": locale,
                    }
                )
            )
            linked = False
            for source_run_id, finding_refs in finding["evidence_by_run"].items():
                for resource_node, refs in resource_evidence.get(
                    source_run_id, {}
                ).items():
                    if not finding_refs.intersection(refs):
                        continue
                    add_edge(
                        resource_node,
                        finding_node,
                        "supports",
                        "Подтверждает" if ru else "Supports",
                        finding_refs.intersection(refs),
                        secondary=True,
                    )
                    linked = True
            nodes[entity_ids[finding_node]]["provenance_note"] = (
                "Кандидат контроля доступа; связь подтверждена подписанными HTTP-данными и общими Evidence refs. Изучите Evidence; новую проверку подтвердите явно."
                if ru and linked
                else "Potential access-control issue. Linked by signed own/foreign HTTP evidence and shared response refs. Inspect Evidence; explicitly approve any new check."
                if linked
                else "Кандидат контроля доступа; связь с ресурсом не подтверждена. Изучите Evidence; новую проверку подтвердите явно."
                if ru
                else "Potential access-control issue; resource link unconfirmed. Inspect signed Evidence; explicitly approve any new check."
            )
    for run in runs[-25:]:
        run_id = run["run_id"]
        try:
            executions = records_for_run(host, case_id, run, actor)
        except FileNotFoundError:
            incomplete = True
            continue
        incomplete |= not executions
        for record in executions:
            log = _execution_log(record, case_id, run_id)
            if log is not None:
                entries.append(log)
                if record.get("event_status", record["status"]) == "ERROR":
                    nodes.append(
                        {
                            "id": "execution-status:"
                            + digest([case_id, run_id, record["run_id"]]),
                            "kind": "execution",
                            "label": "Ошибка исполнения · ERROR"
                            if ru
                            else "Run failed · ERROR",
                            "status": "error",
                            "inspector_href": log["inspector_href"],
                            "inspector_id": log["inspector_id"],
                        }
                    )

        if any(record.get("artifact") for record in executions):
            child = host.inspect(run_id, actor, latest=False)
            if child.get("evidence_authenticated") is not True:
                raise PermissionError("execution_source_not_authenticated")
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
    if runs:
        incomplete |= not summary.get("findings_complete", False)
    entries.sort(
        key=lambda item: datetime.fromisoformat(item["timestamp"]), reverse=True
    )
    priority = {"verified": 0, "candidate": 1, "inconclusive": 2, "rejected": 3}
    nodes.sort(
        key=lambda node: (
            0
            if node["kind"] == "execution"
            else priority.get(node.get("status"), 4)
            if node.get("entity_type") == "finding"
            else 5
            if node.get("entity_type") in {"host", "service", "domain"}
            else 6,
            node.get("entity_type", "execution"),
            node["label"].casefold(),
            node["id"],
        )
    )
    total_nodes = len(nodes)
    nodes = nodes[:25]
    visible_node_ids = {node["id"] for node in nodes}
    edges = [
        edge
        for edge in edges
        if edge["source"] in visible_node_ids and edge["target"] in visible_node_ids
    ]
    edges.sort(key=lambda edge: (edge.get("secondary", False), edge["id"]))
    visible_resources = sum(node.get("entity_type") == "resource" for node in nodes)
    visible_findings = sum(node.get("entity_type") == "finding" for node in nodes)
    non_static_resource_count = len(graph_resource_urls - static_resource_urls)
    resource_group_count = len(resource_group_ids)
    grouped_resource_count = max(0, non_static_resource_count - resource_group_count)
    resource_href = case_href(case_id, locale) + "&tab=network"
    return (
        {
            "kind": "investigation_graph",
            "title": "Граф исследования" if ru else "Investigation Canvas",
            "canvas_key": digest([actor["user_id"], case_id]),
            "state": "incomplete" if incomplete else "ready",
            "nodes": nodes,
            "edges": edges,
            "counts": {
                "node_count": total_nodes,
                "visible_node_count": len(nodes),
                "resource_observation_count": resource_observation_count,
                "resource_group_count": resource_group_count,
                "visible_resource_count": visible_resources,
                "static_resource_count": len(static_resource_urls),
                "grouped_resource_count": grouped_resource_count,
                "hidden_resource_count": max(
                    0, resource_group_count - visible_resources
                ),
                "finding_count": sum(
                    not finding.get("invalid") for finding in finding_sources.values()
                ),
                "visible_finding_count": visible_findings,
                "observation_count": len(resource_exact_urls),
                "resource_href": resource_href,
            },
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
        view = host.conversations.view(case_id, actor, listing=True)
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
        or tool_filter not in {"", "ZAP", "Discovery", "IDOR verifier"}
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
    if (execution_filter and not exchange_filter) or (
        exchange_filter and not (run_filter and execution_filter)
    ):
        raise PermissionError("network_observation_not_found")
    rows = []
    network_record_counts = {}
    details = None
    unverified_capture_href = None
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
            if record.get("http_capture_saved_unverified") is True:
                unverified_capture_href = card["execution"]["inspector_href"]
            exchanges = record.get("http_records", [])
            network_record_counts[run["run_id"]] = network_record_counts.get(
                run["run_id"], 0
            ) + len(exchanges)
            for exchange in exchanges:
                statuses.add(exchange["status_code"])
                exchange_id = exchange.get("request_sha256")
                evidence_ref = exchange.get("evidence_ref")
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
                        exchange_id if type(exchange_id) is str else "",
                        evidence_ref if type(evidence_ref) is str else "",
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
                row = {
                    "time": _observation_time(exchange.get("observed_at"), locale),
                    "tool": card["name"],
                    "method": exchange.get("method", unavailable),
                    "path": exchange.get("path", unavailable),
                    "status": str(exchange["status_code"]),
                    "duration": str(exchange["duration_ms"]) + " ms"
                    if exchange.get("duration_ms") is not None
                    else "—",
                    "execution": record["run_id"][:16],
                    "evidence": evidence_ref
                    if type(evidence_ref) is str
                    else exchange_id[:12]
                    if type(exchange_id) is str
                    else unavailable,
                }
                if type(exchange_id) is str and re.fullmatch(
                    r"[0-9a-f]{64}", exchange_id
                ):
                    row["details"] = {
                        "label": "Подробнее" if ru else "Details",
                        "href": "/beescan?"
                        + urlencode(
                            {
                                **network_route,
                                "execution_run": run["run_id"],
                                "execution_id": record["id"],
                                "exchange": exchange_id,
                            }
                        ),
                    }
                elif type(evidence_ref) is str:
                    row["details"] = {
                        "label": "Инспектор" if ru else "Inspector",
                        "href": card["execution"]["inspector_href"],
                    }
                rows.append(row)
                if (
                    exchange_filter == exchange_id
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
    layout = []
    if unverified_capture_href:
        layout.extend(
            [
                {
                    "type": "state_grid",
                    "width": 12,
                    "title": "Разведка" if ru else "Discovery",
                    "items": [
                        {
                            "label": "Состояние Evidence" if ru else "Evidence state",
                            "value": (
                                "Сохранены данные HTTP capture; окончательная проверка Evidence не завершена"
                                if ru
                                else "Saved HTTP capture data; final Evidence validation is incomplete."
                            ),
                        }
                    ],
                },
                {
                    "type": "quick_links",
                    "width": 12,
                    "title": "Run finalization" if not ru else "Финализация Run",
                    "items": [
                        {
                            "label": "Инспектор исполнения"
                            if ru
                            else "Execution Inspector",
                            "href": unverified_capture_href,
                        }
                    ],
                },
            ]
        )
    layout.append(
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
                            {
                                "value": "IDOR verifier",
                                "label": "IDOR verifier",
                            },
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
    )
    request_summary = view.get("summary", {})
    total_requests = request_summary.get(
        "request_count_confirmed", request_summary.get("request_count")
    )
    request_accuracy = (
        ("Полная" if ru else "Exact")
        if request_summary.get("request_count_exact") is True
        else ("Частичная" if ru else "Partial")
    )
    layout.append(
        {
            "type": "state_grid",
            "width": 12,
            "id": "beescan-request-accounting",
            "title": "Учёт запросов" if ru else "Request accounting",
            "description": (
                "Сумма учитывает только Run с подтверждённым счётчиком. Отдельно "
                "показаны неполные Run и сохранённые аутентифицированные HTTP-наблюдения."
                if ru
                else "The confirmed subtotal includes only Runs with exact counters. "
                "Incomplete Runs and authenticated saved HTTP observations are shown separately."
            ),
            "items": [
                {
                    "label": "Подтверждённая сумма запросов Run"
                    if ru
                    else "Confirmed Run request subtotal",
                    "value": str(total_requests)
                    if type(total_requests) is int
                    else "Недоступно"
                    if ru
                    else "Accuracy unverified",
                },
                {
                    "label": "Точность общего счётчика Run"
                    if ru
                    else "Overall Run count accuracy",
                    "value": request_accuracy,
                },
                {
                    "label": "Неполный счётчик запросов"
                    if ru
                    else "Incomplete request count",
                    "value": str(request_summary.get("request_count_incomplete", 0))
                    if request_summary.get("request_count_incomplete_exact") is True
                    else "Неизвестно"
                    if ru
                    else "Unknown",
                },
                {
                    "label": "Аутентифицированные HTTP-наблюдения Network"
                    if ru
                    else "Authenticated HTTP observations in Network",
                    "value": str(sum(network_record_counts.values())),
                },
            ],
        }
    )
    login_attempt_rows = []
    login_counts = []
    unlisted_login_attempt_count = 0
    for message in state["messages"][-100:]:
        diagnostic_pointer = (message.get("diagnostic") or {}).get(
            "login_session_artifact"
        )
        if message.get("type") != "login_outcome" or diagnostic_pointer is None:
            continue
        try:
            diagnostic = host.conversations.login_session_diagnostic(
                case_id, actor, state, diagnostic_pointer
            )
        except OSError, PermissionError, ValueError, KeyError, TypeError:
            continue
        if (
            type(diagnostic) is not dict
            or diagnostic.get("diagnostic_verified") is not True
        ):
            continue
        rows_before_diagnostic = len(login_attempt_rows)
        source_run = diagnostic.get("source_run_id")
        run_label = source_run[:16] if type(source_run) is str else unavailable
        if (
            diagnostic.get("request_count_verified") is True
            and type(diagnostic.get("request_count")) is int
        ):
            login_counts.append(diagnostic["request_count"])
        refresh = diagnostic.get("login_form_refresh")
        if (
            type(refresh) is dict
            and refresh.get("method") == "GET"
            and type(refresh.get("request_path")) is str
            and refresh["request_path"].startswith("/")
            and "?" not in refresh["request_path"]
            and "#" not in refresh["request_path"]
            and refresh.get("status_code") == 200
            and refresh.get("cookie_sent") is False
            and refresh.get("authentication_sent") is False
        ):
            login_attempt_rows.append(
                {
                    "attempt": "Login form refresh"
                    if not ru
                    else "Обновление формы Login",
                    "method": "GET",
                    "path": refresh["request_path"],
                    "status": "200",
                    "source_run": run_label,
                    "evidence": diagnostic_pointer.get("artifact", unavailable),
                }
            )
        post_path = diagnostic.get("login_source_path")
        post_status = diagnostic.get("login_post_status_code")
        if (
            type(post_path) is str
            and post_path.startswith("/")
            and "?" not in post_path
            and "#" not in post_path
            and type(post_status) is int
            and 100 <= post_status <= 599
        ):
            login_attempt_rows.append(
                {
                    "attempt": "Login submission" if not ru else "Отправка Login",
                    "method": "POST",
                    "path": post_path,
                    "status": str(post_status),
                    "source_run": run_label,
                    "evidence": diagnostic_pointer.get("artifact", unavailable),
                }
            )
        observation = diagnostic.get("anonymous_request")
        path = observation.get("request_path") if type(observation) is dict else None
        status_code = (
            observation.get("status_code") if type(observation) is dict else None
        )
        if (
            type(path) is str
            and path.startswith("/")
            and "?" not in path
            and "#" not in path
            and type(status_code) is int
            and 100 <= status_code <= 599
        ):
            login_attempt_rows.append(
                {
                    "attempt": "Anonymous identity check"
                    if not ru
                    else "Анонимная проверка identity",
                    "method": "GET",
                    "path": path,
                    "status": str(status_code),
                    "source_run": run_label,
                    "evidence": diagnostic_pointer.get("artifact", unavailable),
                }
            )
        observation = diagnostic.get("authenticated_request")
        path = observation.get("request_path") if type(observation) is dict else None
        status_code = (
            observation.get("status_code") if type(observation) is dict else None
        )
        if (
            type(path) is str
            and path.startswith("/")
            and "?" not in path
            and "#" not in path
            and type(status_code) is int
            and 100 <= status_code <= 599
        ):
            login_attempt_rows.append(
                {
                    "attempt": "Authenticated identity check"
                    if not ru
                    else "Аутентифицированная проверка identity",
                    "method": "GET",
                    "path": path,
                    "status": str(status_code),
                    "source_run": run_label,
                    "evidence": diagnostic_pointer.get("artifact", unavailable),
                }
            )
        if (
            diagnostic.get("request_count_verified") is True
            and type(diagnostic.get("request_count")) is int
        ):
            unlisted_login_attempt_count += max(
                diagnostic["request_count"]
                - (len(login_attempt_rows) - rows_before_diagnostic),
                0,
            )
    if login_attempt_rows:
        verified_count_text = (
            "; ".join(str(value) for value in login_counts)
            if login_counts
            else unavailable
        )
        details_coverage = (
            f"{len(login_attempt_rows)} попытки имеют сохранённые путь, метод и статус. "
            if ru
            else f"{len(login_attempt_rows)} attempts have saved method, path, and status details. "
        )
        if unlisted_login_attempt_count:
            if ru:
                details_coverage += (
                    f"Ещё {unlisted_login_attempt_count} подтверждённая попытка учтена, "
                    "но её путь и статус не сохранены. "
                    if unlisted_login_attempt_count == 1
                    else f"Ещё {unlisted_login_attempt_count} подтверждённые попытки учтены, "
                    "но их путь и статус не сохранены. "
                )
            else:
                details_coverage += (
                    f"{unlisted_login_attempt_count} additional confirmed attempt is counted, "
                    "but its path and status were not saved. "
                    if unlisted_login_attempt_count == 1
                    else f"{unlisted_login_attempt_count} additional confirmed attempts are counted, "
                    "but their path and status were not saved. "
                )
        layout.append(
            {
                "type": "data_table",
                "width": 12,
                "id": "beescan-login-attempts",
                "title": "Попытки Login" if ru else "Login attempts",
                "description": (
                    "Подписанная диагностика подтверждает число попыток: "
                    + verified_count_text
                    + ". "
                    + details_coverage
                    + "Путь, метод и статус взяты из подписанной Login-диагностики; тело и учётные данные не сохранены здесь. Ответ 302 сам по себе не подтверждает Login."
                    if ru
                    else "The signed diagnostic confirms this attempt count: "
                    + verified_count_text
                    + ". "
                    + details_coverage
                    + "Method, path, and status come from the signed Login diagnostic; request bodies and credentials are not exposed here. HTTP 302 alone does not confirm Login."
                ),
                "columns": [
                    {"key": "attempt", "label": "Попытка" if ru else "Attempt"},
                    {"key": "method", "label": "Метод" if ru else "Method"},
                    {"key": "path", "label": "Путь" if ru else "Path"},
                    {"key": "status", "label": "HTTP"},
                    {
                        "key": "source_run",
                        "label": "Исходный Run" if ru else "Source Run",
                    },
                    {
                        "key": "evidence",
                        "label": "Доказательство" if ru else "Evidence",
                    },
                ],
                "rows": login_attempt_rows[:96],
            }
        )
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
    request_source = summary if conversation else view
    requests = (
        request_source.get("request_count")
        if request_source.get("request_count_exact") is True
        else None
    )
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
                (
                    "Подтверждённая сумма полных Run"
                    if ru
                    else "Confirmed subtotal from complete Runs",
                    request_source.get(
                        "request_count_confirmed", request_source.get("request_count")
                    )
                    if type(
                        request_source.get(
                            "request_count_confirmed",
                            request_source.get("request_count"),
                        )
                    )
                    is int
                    else unavailable,
                ),
                (
                    "Неполный счётчик запросов" if ru else "Incomplete request count",
                    request_source.get("request_count_incomplete", 0)
                    if request_source.get("request_count_incomplete_exact") is True
                    else unavailable,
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
    run_count = view.get("run_count")
    if type(run_count) is not int or run_count < 0:
        run_count = len(runs) if runs_available else unavailable
    runs_complete = runs_available and (
        "run_count" not in view or len(runs) == run_count
    )
    dispositions = {
        item["finding_id"]: item.get("review_disposition")
        or view.get("finding_reviews", {}).get(item["finding_id"], "candidate")
        for item in findings
        if type(item) is dict and isinstance(item.get("finding_id"), str)
    }
    values = [
        ("Status", status_label(view["status"], ru)),
        (
            "Confirmed HTTP requests",
            summary.get("request_count_confirmed", summary.get("request_count")),
        ),
        (
            "Request count accuracy",
            "Exact" if summary.get("request_count_exact") is True else "Partial",
        ),
        (
            "Incomplete Run request count",
            summary.get("request_count_incomplete", 0)
            if summary.get("request_count_incomplete_exact") is True
            else unavailable,
        ),
        ("Runs", run_count),
        ("Executions", summary.get("execution_count")),
        (
            "Partial runs",
            sum(item.get("status") == "PARTIAL" for item in runs)
            if runs_complete
            else unavailable,
        ),
        ("Failed operations", summary.get("execution_errors")),
    ]
    if complete:
        values.extend(
            [
                (
                    "High",
                    sum(
                        item.get("severity") == "high"
                        and dispositions.get(item["finding_id"]) == "verified"
                        for item in findings
                        if type(item) is dict
                        and isinstance(item.get("finding_id"), str)
                    ),
                ),
                (
                    "Medium",
                    sum(
                        item.get("severity") == "medium"
                        and dispositions.get(item["finding_id"]) == "verified"
                        for item in findings
                        if type(item) is dict
                        and isinstance(item.get("finding_id"), str)
                    ),
                ),
                (
                    "Low",
                    sum(
                        item.get("severity") == "low"
                        and dispositions.get(item["finding_id"]) == "verified"
                        for item in findings
                        if type(item) is dict
                        and isinstance(item.get("finding_id"), str)
                    ),
                ),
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
        "Confirmed HTTP requests": "Подтверждённые HTTP-запросы",
        "Request count accuracy": "Точность счётчика запросов",
        "Incomplete Run request count": "Неполный счётчик запросов Run",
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
                "finding_id": finding["finding_id"],
                "label": f"{finding['title']} · {finding.get('severity', unavailable)} · {disposition}",
                "href": case_href(case_id, locale),
            }
        )
    return visible_findings, finding_links, complete_findings


def _finding_links_with_provenance(links, graph):
    nodes = {
        node.get("finding_id"): node
        for node in graph.get("nodes", [])
        if node.get("entity_type") == "finding"
    }
    result = []
    for link in links:
        node = nodes.get(link.get("finding_id"))
        item = {key: value for key, value in link.items() if key != "finding_id"}
        if node:
            if node.get("inspector_href"):
                item["href"] = node["inspector_href"]
            note = node.get("provenance_note")
            if type(note) is str:
                item["label"] += " · " + note
        result.append(item)
    for node in nodes.values():
        node.pop("finding_id", None)
    return result


def _empty_findings_result(view, locale, logs):
    ru = locale == "ru"
    summary = view.get("summary", {})
    runs = summary.get("runs", [])
    latest = runs[-1] if type(runs) is list and runs else {}
    status = latest.get("status") or view.get("status")
    if status == "ERROR":
        run_id = latest.get("run_id")
        inspector = next(
            (
                entry.get("inspector_href")
                for entry in logs.get("entries", [])
                if entry.get("level") == "ERROR"
                and (run_id is None or entry.get("run_id") == run_id)
            ),
            None,
        )
        return [
            {
                "label": (
                    "Проверка не завершена. Подтверждённых находок нет. Ошибка финализации Run"
                    if ru
                    else "Investigation did not complete. No confirmed findings. Run finalization error."
                ),
                **({"href": inspector} if inspector else {}),
            }
        ]
    if status == "NO_MATCH" and summary.get("findings_complete") is not False:
        coverage = latest.get("coverage_summary") or view.get("coverage_summary")
        coverage_text = None
        if type(coverage) is dict:
            rows = [
                f"{family}: {item['status']} ({item['checks']} checks)"
                for family, item in sorted(coverage.items())
                if type(family) is str
                and type(item) is dict
                and item.get("status")
                in {
                    "NO_MATCH",
                    "CANDIDATE",
                    "PARTIAL",
                    "ERROR",
                    "REFUSED",
                    "TIMEOUT",
                    "UNSUPPORTED",
                }
                and type(item.get("checks")) is int
                and 0 <= item["checks"] <= 64
            ]
            coverage_text = "; ".join(rows) if rows else None
        label = (
            "Находок не обнаружено в пределах выполненных проверок"
            if ru
            else "No findings within the checks performed"
        )
        if coverage_text:
            label += (" · Покрытие: " if ru else " · Coverage: ") + coverage_text
        return [{"label": label}]
    return [
        {
            "label": (
                "Подтверждённых находок нет; Evidence недоступно или проверка не завершена"
                if ru
                else "No confirmed findings; evidence is unavailable or the checks did not complete"
            )
        }
    ]


def _canvas_chat(host, case_id, actor, locale, query, *, view_data=None):
    href = "/beescan?" + urlencode({"lang": locale})

    chat_query = {"lang": locale}
    if case_id:
        chat_query["run_id"] = case_id
    if "message_page" in query:
        chat_query["message_page"] = query["message_page"]

    chat = conversation_workspace(
        host, chat_query, actor, history_limit=0, view_data=view_data
    )["layout"][0]
    composer = chat["composer"]
    hint_state = "empty"
    if case_id:
        messages = chat.get("messages", [])
        latest_login = next(
            (item for item in reversed(messages) if item.get("name") == "Login"),
            None,
        )
        login_menu_available = any(
            item.get("id") == "login" and not item.get("action", {}).get("disabled")
            for item in (composer.get("menu") or {}).get("items", [])
            if isinstance(item, dict)
        )
        finding_items = [
            item
            for section in (chat.get("context") or {}).get("sections", [])
            if section.get("id") == "findings"
            for item in section.get("items", [])
            if type(item.get("value")) is str
            and item["value"].isdigit()
            and int(item["value"]) > 0
        ]
        candidate_items = [
            item
            for section in (chat.get("context") or {}).get("sections", [])
            if section.get("id") == "findings"
            for item in section.get("items", [])
            if item.get("id") == "candidates"
            and type(item.get("value")) is str
            and item["value"].isdigit()
            and int(item["value"]) > 0
        ]
        candidate_available = any(
            (
                type(item.get("result")) is dict
                and item["result"].get("outcome")
                in {
                    "Кандидат" if locale == "ru" else "Candidate",
                    "Требуется проверка находки"
                    if locale == "ru"
                    else "Finding needs review",
                }
            )
            or item.get("kind") == "result"
            and item.get("outcome")
            in {
                "Кандидат" if locale == "ru" else "Candidate",
                "Требуется проверка находки"
                if locale == "ru"
                else "Finding needs review",
            }
            or (
                item.get("kind") == "execution"
                and item.get("status")
                in {
                    "CANDIDATE",
                    "Кандидат" if locale == "ru" else "Candidate",
                }
            )
            for item in messages
        ) or bool(candidate_items)
        if latest_login and latest_login.get("status") != (
            "Подтверждён" if locale == "ru" else "Confirmed"
        ):
            hint_state = "login_refused"
        elif login_menu_available:
            hint_state = "login_required"
        elif finding_items or candidate_available:
            hint_state = "finding_available"
        elif chat.get("state") == "PARTIAL":
            hint_state = "partial"
        elif latest_login and latest_login.get("status") == (
            "Подтверждён" if locale == "ru" else "Confirmed"
        ):
            hint_state = "authenticated"
        elif any(
            item.get("kind") in {"execution", "result"}
            or item.get("name") == "Discovery"
            for item in messages
        ):
            hint_state = "discovery"
    hint_labels = {
        "empty": (
            "Начать разведку" if locale == "ru" else "Start Discovery",
            "Провести разведку в утверждённой области этого кейса."
            if locale == "ru"
            else "Run Discovery within this Case's approved Scope.",
        ),
        "discovery": (
            "Проверить разведку" if locale == "ru" else "Review Discovery",
            "Проверьте последние доказательства Discovery этого кейса."
            if locale == "ru"
            else "Review the latest Discovery evidence for this Case.",
        ),
        "login_required": (
            "Проверить требование входа"
            if locale == "ru"
            else "Review Login requirement",
            "Проверьте обнаруженную форму Login и разрешение этого кейса."
            if locale == "ru"
            else "Review the observed Login form and this Case's authorization.",
        ),
        "login_refused": (
            "Проверить отказ Login" if locale == "ru" else "Review Login refusal",
            "Проверьте подписанную диагностику; не повторяйте Login автоматически."
            if locale == "ru"
            else "Review the signed diagnostic; do not repeat Login automatically.",
        ),
        "authenticated": (
            "Продолжить проверку" if locale == "ru" else "Continue assessment",
            "Продолжайте разрешённую проверку по подтверждённым данным сессии."
            if locale == "ru"
            else "Continue the authorized assessment using confirmed session evidence.",
        ),
        "partial": (
            "Проверить неполные данные"
            if locale == "ru"
            else "Review incomplete evidence",
            "Проверьте неполные доказательства и недостающую разрешённую проверку."
            if locale == "ru"
            else "Review incomplete evidence and identify the missing authorized check.",
        ),
        "finding_available": (
            "Проверить находку" if locale == "ru" else "Review finding",
            "Сверьте находку с независимыми доказательствами этого кейса."
            if locale == "ru"
            else "Review the finding against this Case's independent evidence.",
        ),
    }
    hint_label, hint_message = hint_labels[hint_state]
    composer["hint_state"] = hint_state
    composer["hints"] = [
        {"kind": "chat", "label": hint_label, "message": hint_message},
        {
            "kind": "panel",
            "label": ("Показать результаты" if locale == "ru" else "Show Results")
            if hint_state in {"partial", "finding_available", "authenticated"}
            else ("Открыть сеть" if locale == "ru" else "Open Network"),
            "panel": "results"
            if hint_state in {"partial", "finding_available", "authenticated"}
            else "network",
        },
    ]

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
            projection, graph_logs, _ = _graph(host, view, actor, locale, findings)
            finding_links = _finding_links_with_provenance(finding_links, projection)
            if not finding_links:
                finding_links = _empty_findings_result(view, locale, graph_logs)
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
        finding_links = _finding_links_with_provenance(finding_links, graph)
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
    result_items = finding_links or _empty_findings_result(view, locale, logs)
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
                "kind": "links",
                "title": finding_title,
                "items": result_items,
                "body": None,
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
