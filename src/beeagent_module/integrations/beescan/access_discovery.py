import hashlib
import hmac
import re
import time
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from beescan.capabilities.catalog import ACCESS_CONTROL_GET, EffortMode
from beescan.domain.access_control import (
    AccessResult,
    read_only_resource,
    validate_resource_locator,
)
from beescan.domain.access_discovery import (
    AccessHypothesis,
    AuthorMappingDiagnostic,
    DiscoveredObject,
    discovery_result,
    select_hypothesis,
)

from beeagent_module.integrations.beescan.access_control import (
    _plain,
    execute_access,
    restore,
    select_profile,
)
from beeagent_module.integrations.beescan.case_state import digest, save_case
from beeagent_module.integrations.beescan.dast import _api
from beeagent_module.integrations.beescan.detection import _persist
from beeagent_module.integrations.beescan.investigation import _json

EFFORT = {"quick": (2, 2), "standard": (4, 12), "deep": (12, 20)}
IDENTIFIERS = ("id", "account_id", "userId", "sub")
OWNER_FIELDS = ("owner_id", "ownerId", "user_id", "userId")
META_FIELDS = frozenset(
    (
        *IDENTIFIERS,
        *OWNER_FIELDS,
        "owner",
        "role",
        "href",
        "url",
        "links",
        "_links",
        "visibility",
        "type",
        "method",
        "readOnly",
    )
)


def safe_link(origin, current, value):
    if (
        type(value) is not str
        or len(value) > 2048
        or not value.isascii()
        or any(ord(c) < 33 or ord(c) > 126 for c in value)
        or "\\" in value
    ):
        return None
    if any(part in {".", ".."} for part in urlsplit(value).path.split("/")):
        return None
    parsed = urlsplit(urljoin(origin + current, value))
    if parsed.scheme + "://" + parsed.netloc != origin or parsed.fragment:
        return None
    relative = parsed.path + ("?" + parsed.query if parsed.query else "")
    try:
        validate_resource_locator(relative)
    except ValueError:
        return None
    if not read_only_resource(relative):
        return None
    return relative


def diagnostic_relative_url(value):
    parsed = urlsplit(value)
    return parsed.path or "/"


class GetLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.form: tuple[str, list[tuple[str, str]]] | None = None
        self.login_forms = []
        self.login_form_count = 0
        self.invalid_login_form_count = 0
        self.login_form_reasons = set()
        self._login_form = None
        self.login_form_summaries = []
        self._login_summary = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        values = dict(attrs)
        if tag == "form":
            self.login_form_count += 1
            self._login_form = None
            method = values.get("method") or ""
            action = values.get("action")
            enctype = values.get("enctype") or "application/x-www-form-urlencoded"
            normalized_method = method.lower() if isinstance(method, str) else ""
            self._login_summary = {
                "method": normalized_method
                if normalized_method in {"get", "post"}
                else "other"
                if normalized_method
                else "missing",
                "action": action if isinstance(action, str) else "",
                "input_types": {},
                "field_names": [],
                "invalid_names": 0,
                "disabled_fields": 0,
                "malformed_attributes": False,
            }
            if len(values) != len(attrs):
                self._login_summary["malformed_attributes"] = True
            if len(values) != len(attrs):
                self.login_form_reasons.add("form_attributes_invalid")
            elif method.lower() != "post":
                self.login_form_reasons.add("form_method_invalid")
            elif not isinstance(action, str) or not action:
                self.login_form_reasons.add("form_action_invalid")
            elif enctype.lower() != "application/x-www-form-urlencoded":
                self.login_form_reasons.add("form_enctype_invalid")
            if (
                len(self.login_forms) < 8
                and len(values) == len(attrs)
                and method.lower() == "post"
                and isinstance(action, str)
                and action
                and enctype.lower() == "application/x-www-form-urlencoded"
            ):
                self._login_form = {
                    "action": values["action"],
                    "fields": [],
                    "valid": True,
                    "password_count": 0,
                    "reasons": set(),
                }
        elif tag == "input" and self._login_form is not None:
            name, kind = values.get("name"), (values.get("type") or "text").lower()
            if kind == "username":
                kind = "text"
            if kind == "password":
                self._login_form["password_count"] += 1
            if kind in {"submit", "reset", "button", "image"}:
                pass
            elif len(values) != len(attrs):
                self._login_form["valid"] = False
                self._login_form["reasons"].add("input_attributes_invalid")
            elif "disabled" in values:
                self._login_form["valid"] = False
                self._login_form["reasons"].add("input_disabled")
            elif not isinstance(name, str) or not re.fullmatch(
                r"[A-Za-z0-9_.-]{1,128}", name
            ):
                self._login_form["valid"] = False
                self._login_form["reasons"].add("input_name_invalid")
            elif kind not in {"text", "email", "password", "hidden"}:
                self._login_form["valid"] = False
                self._login_form["reasons"].add("input_type_unsupported")
            elif len(self._login_form["fields"]) >= 8:
                self._login_form["valid"] = False
                self._login_form["reasons"].add("input_limit_exceeded")
            else:
                value = values.get("value") or ""
                if len(value) > 2048 or any(ord(c) < 32 or ord(c) > 126 for c in value):
                    self._login_form["valid"] = False
                    self._login_form["reasons"].add("input_value_invalid")
                else:
                    self._login_form["fields"].append(
                        (kind, name, value if kind == "hidden" else "")
                    )
        if tag == "input" and self._login_summary is not None:
            name = values.get("name")
            kind = (values.get("type") or "text").lower()
            if kind == "username":
                kind = "text"
            if kind not in {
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
            }:
                kind = "other"
            counts = self._login_summary["input_types"]
            counts[kind] = counts.get(kind, 0) + 1
            if len(values) != len(attrs):
                self._login_summary["malformed_attributes"] = True
            if "disabled" in values:
                self._login_summary["disabled_fields"] += 1
            if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name):
                self._login_summary["field_names"].append((kind, name))
            elif kind not in {"submit", "reset", "button", "image"}:
                self._login_summary["invalid_names"] += 1
        if len(self.links) >= 32:
            return
        href = values.get("href")
        if tag == "a" and isinstance(href, str) and href:
            self.links.append(href)
        rel = values.get("rel", "")
        if (
            tag == "link"
            and isinstance(href, str)
            and href
            and isinstance(rel, str)
            and not set(rel.lower().split()).intersection(
                {"stylesheet", "icon", "manifest", "preload"}
            )
        ):
            self.links.append(href)
        if tag == "form":
            method = values.get("method", "get")
            action = values.get("action")
            self.form = (
                (action, [])
                if (
                    isinstance(method, str)
                    and method.lower() == "get"
                    and isinstance(action, str)
                    and action
                )
                else None
            )
        name, value = values.get("name"), values.get("value")
        if (
            tag == "input"
            and self.form is not None
            and isinstance(name, str)
            and name
            and isinstance(value, str)
            and len(self.form[1]) < 8
        ):
            self.form[1].append((name, value))

    def handle_endtag(self, tag):
        if tag == "form" and self._login_form is not None:
            form = self._login_form
            fields = form["fields"]
            if form["password_count"]:
                self.login_form_reasons.update(form["reasons"])
            if not form["password_count"]:
                pass
            elif (
                form["valid"]
                and sum(kind in {"text", "email"} for kind, _, _ in fields) == 1
                and sum(kind == "password" for kind, _, _ in fields) == 1
                and len({name for _, name, _ in fields}) == len(fields)
            ):
                self.login_forms.append({"action": form["action"], "fields": fields})
            else:
                self.invalid_login_form_count += 1
                self.login_form_reasons.add("credential_cardinality_invalid")
            self._login_form = None
        if tag == "form" and self._login_summary is not None:
            if len(self.login_form_summaries) < 8:
                self.login_form_summaries.append(self._login_summary)
            self._login_summary = None
        if tag == "form" and self.form is not None:
            action, fields = self.form
            self.links.append(
                action + ("&" if "?" in action else "?") + urlencode(fields)
                if fields
                else action
            )
            self.form = None


class HTMLObservations(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.identities = []
        self.objects = []
        self.fields = set()
        self.inputs = []
        self.definitions = []
        self._definition_label = None
        self._definition_value = None
        self._definition_tag = None
        self.table_rows = []
        self.table_row_ids = []
        self._table_id = None
        self._table_counter = 0
        self._table_row_id = None
        self._table_row = None
        self._table_cell = None
        self._anchor = None
        self.anchor_links = []
        self.authenticated_session_cues = []
        self.paragraphs = []
        self._paragraph = None
        self._paragraph_links = []
        self._paragraph_size = 0
        self.headings = []
        self._heading = None
        self._heading_tag = None
        self._heading_size = 0
        self.containers = []
        self.author_blocks = []
        self._container_stack = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if len(values) != len(attrs):
            if any(name == "data-beescan-owner-id" for name, _ in attrs):
                for container in self._container_stack:
                    container[3] = True
            return
        if tag == "table":
            self._table_counter += 1
            self._table_id = self._table_counter
        elif tag == "p" and self._paragraph is None and len(self.paragraphs) < 64:
            self._paragraph = []
            self._paragraph_links = []
            self._paragraph_size = 0
        elif (
            tag in {"h1", "h2", "h3", "h4", "h5", "h6"}
            and self._heading is None
            and len(self.headings) < 64
        ):
            self._heading = []
            self._heading_tag = tag
            self._heading_size = 0
        if (
            tag in {"div", "main", "section", "article", "aside"}
            and len(self._container_stack) < 16
        ):
            self._container_stack.append([tag, [], set(), False, [], False])
        elif (
            tag == "span"
            and values.get("id") == "blog-author"
            and len(self._container_stack) < 16
        ):
            self._container_stack.append(
                ["span#blog-author", [], set(), False, [], False]
            )
        elif tag == "tr":
            self._table_row = []
            self._table_row_id = self._table_id
        elif tag in {"th", "td"} and self._table_row is not None:
            self._table_cell = [tag, []]
        elif tag == "a" and isinstance(values.get("href"), str):
            self._anchor = [values["href"], []]
        if tag == "input":
            name, value = values.get("name"), values.get("value")
            if (
                isinstance(name, str)
                and isinstance(value, str)
                and values.get("type", "text") in {"text", "hidden"}
                and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name)
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value)
            ):
                self.inputs.append((name, value))
        if {"data-beescan-principal-id", "data-beescan-role"} <= set(values):
            principal_id = values["data-beescan-principal-id"]
            role = values["data-beescan-role"]
            if (
                isinstance(principal_id, str)
                and isinstance(role, str)
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", principal_id)
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", role)
            ):
                self.identities.append((principal_id, role))
        required = {
            "data-beescan-object-id",
            "data-beescan-owner-id",
            "data-beescan-visibility",
            "data-beescan-type",
            "data-beescan-href",
            "data-beescan-private-fields",
        }
        if required <= set(values):
            object_id = values["data-beescan-object-id"]
            owner_id = values["data-beescan-owner-id"]
            visibility = values["data-beescan-visibility"]
            object_type = values["data-beescan-type"]
            href = values["data-beescan-href"]
            fields = values["data-beescan-private-fields"]
            private_fields = tuple(fields.split(",")) if isinstance(fields, str) else ()
            if (
                isinstance(object_id, str)
                and isinstance(owner_id, str)
                and isinstance(visibility, str)
                and isinstance(object_type, str)
                and isinstance(href, str)
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", object_id)
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", owner_id)
                and visibility in {"private", "public"}
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", object_type)
                and 1 <= len(private_fields) <= 8
                and len(set(private_fields)) == len(private_fields)
                and all(
                    re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field)
                    for field in private_fields
                )
            ):
                self.objects.append(
                    (object_id, owner_id, visibility, object_type, href, private_fields)
                )
        if {
            "data-beescan-field-object-id",
            "data-beescan-field",
            "data-beescan-value",
        } <= set(values):
            object_id = values["data-beescan-field-object-id"]
            field = values["data-beescan-field"]
            value = values["data-beescan-value"]
            if (
                isinstance(object_id, str)
                and isinstance(field, str)
                and isinstance(value, str)
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", object_id)
                and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field)
                and 1 <= len(value) <= 256
                and value.isascii()
            ):
                self.fields.add((object_id, field))

        if tag == "dt":
            self._definition_label = []
            self._definition_value = None
            self._definition_tag = "dt"
        elif tag == "dd" and self._definition_label is not None:
            self._definition_value = []
            self._definition_tag = "dd"
        if "data-beescan-owner-id" in values:
            owner_id = values["data-beescan-owner-id"]
            valid_owner_id = isinstance(owner_id, str) and re.fullmatch(
                r"[A-Za-z0-9_.-]{1,128}", owner_id
            )
            for container in self._container_stack:
                if valid_owner_id:
                    container[2].add(owner_id)
                else:
                    container[3] = True

    def handle_data(self, data):
        if self._definition_tag == "dt" and self._definition_label is not None:
            self._definition_label.append(data)
        elif self._definition_tag == "dd" and self._definition_value is not None:
            self._definition_value.append(data)
        if self._paragraph is not None:
            if self._paragraph_size < 512:
                value = data[: 512 - self._paragraph_size]
                self._paragraph.append(value)
                self._paragraph_size += len(value)
        if self._heading is not None and self._heading_size < 512:
            value = data[: 512 - self._heading_size]
            self._heading.append(value)
            self._heading_size += len(value)
        for container in self._container_stack:
            size = sum(len(part) for part in container[1])
            if size < 2048:
                container[1].append(" " + data[: 2047 - size])
        if self._table_cell is not None:
            self._table_cell[1].append(data)
        if self._anchor is not None:
            self._anchor[1].append(data)

    def handle_endtag(self, tag):
        if tag in {"div", "main", "section", "article", "aside", "span"}:
            for index in range(len(self._container_stack) - 1, -1, -1):
                if self._container_stack[index][0] == tag or (
                    tag == "span"
                    and self._container_stack[index][0] == "span#blog-author"
                ):
                    (
                        container_tag,
                        parts,
                        owner_ids,
                        owner_ambiguous,
                        links,
                        child_author_block,
                    ) = self._container_stack.pop(index)
                    text = " ".join("".join(parts).split())
                    usernames = tuple(
                        match.group(1)
                        for match in re.finditer(
                            r"Your username is:\s*([A-Za-z0-9_.-]{1,128})",
                            text,
                            re.IGNORECASE,
                        )
                    )
                    private_fields = set()
                    for match in re.finditer(
                        r"Your ([A-Za-z][A-Za-z0-9 _-]{0,63}) is:\s*(.{1,256}?)(?=\s+Your [A-Za-z]|$)",
                        text,
                        re.IGNORECASE,
                    ):
                        field = re.sub(
                            r"[ -]+", "_", " ".join(match.group(1).split()).lower()
                        )
                        if (
                            match.group(2).strip()
                            and field not in {"username", "user_name", "visibility"}
                            and not re.search(
                                r"password|token|credential|session|auth|csrf",
                                field,
                                re.IGNORECASE,
                            )
                        ):
                            private_fields.add(field)
                    if len(self.containers) < 64:
                        self.containers.append(
                            (
                                container_tag,
                                usernames,
                                tuple(sorted(private_fields)),
                                tuple(sorted(owner_ids)),
                                owner_ambiguous,
                            )
                        )
                    author_cue = container_tag == "span#blog-author" or bool(
                        re.search(r"\b(?:author|by)\s*:?", text, re.IGNORECASE)
                    )
                    if (
                        container_tag
                        in {"article", "div", "section", "span#blog-author"}
                        and not child_author_block
                        and len(self.author_blocks) < 64
                    ):
                        self.author_blocks.append((container_tag, text, tuple(links)))
                    if author_cue and links:
                        for parent in self._container_stack:
                            if parent[0] in {"article", "div", "section"}:
                                parent[5] = True
                    break
        if tag == "p" and self._paragraph is not None:
            text = " ".join("".join(self._paragraph).split())
            self.paragraphs.append(text)
            author_cue = bool(re.search(r"\b(?:author|by)\s*:?", text, re.IGNORECASE))
            if author_cue and self._paragraph_links and len(self.author_blocks) < 64:
                self.author_blocks.append(("p", text, tuple(self._paragraph_links)))
                for parent in self._container_stack:
                    if parent[0] in {"article", "div", "section"}:
                        parent[5] = True
            self._paragraph = None
            self._paragraph_links = []
            self._paragraph_size = 0
        elif tag == self._heading_tag and self._heading is not None:
            self.headings.append((tag, " ".join("".join(self._heading).split())))
            self._heading = None
            self._heading_tag = None
            self._heading_size = 0
        elif tag in {"th", "td"} and self._table_cell is not None:
            cell_tag, parts = self._table_cell
            if self._table_row is not None:
                self._table_row.append((cell_tag, " ".join("".join(parts).split())))
            self._table_cell = None
        elif tag == "tr" and self._table_row is not None:
            if len(self.table_rows) < 64:
                self.table_rows.append(self._table_row)
                self.table_row_ids.append(self._table_row_id)
            self._table_row = None
            self._table_row_id = None
        elif tag == "a" and self._anchor is not None:
            href, parts = self._anchor
            label = " ".join("".join(parts).split()).lower()
            if len(self.anchor_links) < 128:
                self.anchor_links.append((href, label))
            for container in self._container_stack:
                if (
                    container[0] in {"article", "div", "section", "span#blog-author"}
                    and len(container[4]) < 16
                ):
                    container[4].append((href, label))
            if self._paragraph is not None and len(self._paragraph_links) < 16:
                self._paragraph_links.append((href, label))
            route = urlsplit(href).path.lower().rstrip("/").rsplit("/", 1)[-1]
            if (
                route in {"logout", "log-out", "signout", "sign-out"}
                and label in {"log out", "logout", "sign out", "signout"}
                and len(self.authenticated_session_cues) < 8
            ):
                self.authenticated_session_cues.append(href)
            self._anchor = None
        if tag == "dt" and self._definition_tag == "dt":
            self._definition_tag = None
        elif tag == "dd" and self._definition_tag == "dd":
            if (
                self._definition_label is not None
                and self._definition_value is not None
            ):
                label = " ".join("".join(self._definition_label).split()).lower()
                value = " ".join("".join(self._definition_value).split())
                if re.fullmatch(r"[a-z][a-z0-9 _-]{0,63}", label) and re.fullmatch(
                    r"[A-Za-z0-9_.-]{1,128}", value
                ):
                    self.definitions.append((label, value))
            self._definition_label = None
            self._definition_value = None
            self._definition_tag = None
        elif tag == "table":
            self._table_id = None


def observed_login_forms(body):
    if type(body) is not str or len(body.encode("utf-8")) > 73728:
        raise ValueError("invalid_login_source")
    parser = GetLinks()
    parser.feed(body)
    parser.close()
    source_sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return [{**form, "source_sha256": source_sha256} for form in parser.login_forms]


def observed_login_form_result(body):
    if type(body) is not str or len(body.encode("utf-8")) > 73728:
        raise ValueError("invalid_login_source")
    parser = GetLinks()
    parser.feed(body)
    parser.close()
    forms = [
        {**form, "source_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()}
        for form in parser.login_forms
    ]
    if len(forms) == 1:
        return forms, "registered"
    if len(forms) > 1:
        return forms, "ambiguous"
    if not parser.login_form_count:
        return forms, "form_absent"
    for reason in (
        "form_attributes_invalid",
        "form_method_invalid",
        "form_action_invalid",
        "form_enctype_invalid",
        "input_attributes_invalid",
        "input_disabled",
        "input_name_invalid",
        "input_type_unsupported",
        "input_limit_exceeded",
        "input_value_invalid",
        "credential_cardinality_invalid",
    ):
        if reason in parser.login_form_reasons:
            return forms, reason
    return forms, "unsupported_structure"


def observed_login_form_diagnostic(
    body, origin, current, expected_action, expected_fields
):
    if type(body) is not str or len(body.encode("utf-8")) > 73728:
        raise ValueError("invalid_login_source")
    parser = GetLinks()
    parser.feed(body)
    parser.close()
    expected = sorted(
        (kind, name)
        for kind, name, _ in expected_fields
        if kind in {"text", "email", "password"}
    )
    forms = []
    for item in parser.login_form_summaries:
        action = urlsplit(urljoin(origin + current, item["action"]))
        method_matches = item["method"] == "post"
        same_origin = action.scheme + "://" + action.netloc == origin
        path_matches = action.path == expected_action
        counts = item["input_types"]
        actual = sorted(
            (kind, name)
            for kind, name in item["field_names"]
            if kind in {"text", "email", "password"}
        )
        forms.append(
            {
                "method": item["method"],
                "method_matches": method_matches,
                "action_same_origin": same_origin,
                "action_path_matches": path_matches,
                "action_query_present": bool(action.query),
                "action_fragment_present": bool(action.fragment),
                "field_structure_matches": actual == expected,
                "input_types": counts,
                "unsupported_input_types": sorted(
                    kind
                    for kind in counts
                    if kind
                    not in {
                        "text",
                        "email",
                        "password",
                        "hidden",
                        "submit",
                        "reset",
                        "button",
                        "image",
                    }
                ),
                "invalid_names": item["invalid_names"],
                "disabled_fields": item["disabled_fields"],
                "malformed_attributes": item["malformed_attributes"],
                "password_field_count": counts.get("password", 0),
                "username_field_count": counts.get("text", 0) + counts.get("email", 0),
            }
        )
    return {
        "form_count": min(parser.login_form_count, 256),
        "form_count_truncated": parser.login_form_count > 256,
        "forms": forms,
    }


LOGIN_FORM_PARSE_RESULTS = frozenset(
    {
        "not_recorded",
        "not_checked",
        "parse_error",
        "registered",
        "ambiguous",
        "form_absent",
        "form_attributes_invalid",
        "form_method_invalid",
        "form_action_invalid",
        "form_enctype_invalid",
        "input_attributes_invalid",
        "input_disabled",
        "input_name_invalid",
        "input_type_unsupported",
        "input_limit_exceeded",
        "input_value_invalid",
        "credential_cardinality_invalid",
        "unsupported_structure",
    }
)


def observe(
    body,
    media,
    origin,
    path,
    principal,
    *,
    diagnostic=None,
    expected_owner_id=None,
    expected_object_id=None,
):
    links, objects, identity = [], [], None
    author_mappings = []
    unresolved_author_cue = False
    ambiguous_author_mapping = False
    author_structural_ambiguity = False
    author_candidate_name_count = 0
    author_matching_anchor_count = 0
    author_cue_present = False
    author_url_validation = "not_checked"
    author_identifier_validation = "not_checked"
    marker_sources = set()
    expected_principal_matches = False
    logout_cue_present = False
    private_data_observed = False
    private_field_detected = False
    private_data_exposure_confirmed = False
    container_types = []
    container_private_fields = set()
    owner_confirmed_container_fields = set()
    container_observed_private_fields = set()
    paragraph_private_fields = set()
    heading_private_fields = set()
    table_private_fields = set()
    observations = None
    if media in {"text/html", "application/xhtml+xml"}:
        parser = GetLinks()
        parser.feed(body)
        parser.close()
        links = parser.links
        observations = HTMLObservations()
        observations.feed(body)
        observations.close()
        username_table_rows = [
            (row[1][1], table_id)
            for row, table_id in zip(
                observations.table_rows, observations.table_row_ids
            )
            if len(row) == 2
            and row[0][0] == "th"
            and row[0][1].lower() in {"username", "user name"}
            and row[1][0] == "td"
            and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", row[1][1])
        ]
        username_rows = [value for value, _ in username_table_rows]
        paragraph_usernames = [
            match.group(1)
            for paragraph in observations.paragraphs
            if (
                match := re.fullmatch(
                    r"Your username is:\s*([A-Za-z0-9_.-]{1,128})",
                    paragraph,
                    re.IGNORECASE,
                )
            )
        ]
        paragraph_accounts = [
            match.group(1)
            for paragraph in observations.paragraphs
            if (
                match := re.fullmatch(
                    r"Your username is:\s*([A-Za-z0-9_.-]{1,128})",
                    paragraph,
                    re.IGNORECASE,
                )
            )
        ]
        heading_usernames = [
            match.group(1)
            for _, heading in observations.headings
            if (
                match := re.fullmatch(
                    r"Your username is:\s*([A-Za-z0-9_.-]{1,128})",
                    heading,
                    re.IGNORECASE,
                )
            )
        ]
        heading_accounts = heading_usernames
        marker_sources.update(
            {"data-beescan-principal-id" for _ in observations.identities}
        )
        marker_sources.update({"table[th=username]" for _ in username_rows})
        marker_sources.update({"p[username]" for _ in paragraph_usernames})
        marker_sources.update({"heading[username]" for _ in heading_usernames})
        paragraph_private_fields = set()
        for paragraph in observations.paragraphs:
            match = re.fullmatch(
                r"Your ([A-Za-z][A-Za-z0-9 _-]{0,63}) is:\s*(.{1,256})",
                paragraph,
                re.IGNORECASE,
            )
            if match is None:
                continue
            label = " ".join(match.group(1).split()).lower()
            field = re.sub(r"[ -]+", "_", label)
            if (
                match.group(2).strip()
                and field not in {"username", "user_name", "visibility"}
                and not re.search(
                    r"password|token|credential|session|auth|csrf", field, re.IGNORECASE
                )
            ):
                paragraph_private_fields.add(field)
        container_types = sorted({tag for tag, _, _, _, _ in observations.containers})
        container_observed_private_fields = {
            field for _, _, fields, _, _ in observations.containers for field in fields
        }
        for _, usernames, fields, owner_ids, owner_ambiguous in observations.containers:
            if (
                len(usernames) == 1
                and not owner_ambiguous
                and owner_ids in {(), (usernames[0],)}
            ):
                container_private_fields.update(fields)
                if usernames[0] == principal["account_id"]:
                    owner_confirmed_container_fields.update(fields)
        heading_private_fields = set()
        for _, heading in observations.headings:
            match = re.fullmatch(
                r"Your ([A-Za-z][A-Za-z0-9 _-]{0,63}) is:\s*(.{1,256})",
                heading,
                re.IGNORECASE,
            )
            if match is None:
                continue
            label = " ".join(match.group(1).split()).lower()
            field = re.sub(r"[ -]+", "_", label)
            if (
                match.group(2).strip()
                and field not in {"username", "user_name", "visibility"}
                and not re.search(
                    r"password|token|credential|session|auth|csrf", field, re.IGNORECASE
                )
            ):
                heading_private_fields.add(field)
        table_private_fields = set()
        if len({table_id for _, table_id in username_table_rows}) == 1:
            username_table_id = username_table_rows[0][1]
            for row, table_id in zip(
                observations.table_rows, observations.table_row_ids
            ):
                if (
                    table_id != username_table_id
                    or len(row) != 2
                    or row[0][0] != "th"
                    or row[1][0] != "td"
                ):
                    continue
                label = " ".join(row[0][1].split()).lower()
                field = re.sub(r"[ -]+", "_", label)
                if (
                    row[1][1].strip()
                    and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", field)
                    and field not in {"username", "user_name", "visibility"}
                    and not re.search(
                        r"password|token|credential|session|auth|csrf",
                        field,
                        re.IGNORECASE,
                    )
                ):
                    table_private_fields.add(field)
        private_field_detected = bool(
            paragraph_private_fields
            or heading_private_fields
            or table_private_fields
            or any(fields for _, _, fields, _, _ in observations.containers)
        )
        same_origin_session_cue = any(
            (parsed := urlsplit(urljoin(origin + path, href))).scheme
            + "://"
            + parsed.netloc
            == origin
            and parsed.path.lower().rstrip("/").rsplit("/", 1)[-1]
            in {"logout", "log-out", "signout", "sign-out"}
            and not parsed.query
            and not parsed.fragment
            for href in observations.authenticated_session_cues
        )
        logout_cue_present = same_origin_session_cue
        parsed_path = urlsplit(path)
        if (
            same_origin_session_cue
            and parsed_path.path.startswith("/")
            and parsed_path.path == path.split("?", 1)[0]
            and not parsed_path.fragment
            and len(set((*paragraph_accounts, *heading_accounts, *username_rows))) == 1
            and (paragraph_accounts or heading_accounts or username_rows)
            and (
                paragraph_private_fields
                or heading_private_fields
                or table_private_fields
                or container_private_fields
            )
        ):
            try:
                query_pairs = parse_qsl(
                    parsed_path.query,
                    strict_parsing=True,
                    keep_blank_values=True,
                )
            except ValueError:
                query_pairs = []
            if len(query_pairs) == 1:
                parameter, object_id = query_pairs[0]
                object_link_observed = any(
                    safe_link(origin, path, href) == path for href in parser.links
                )
                displayed_identities = {
                    *paragraph_accounts,
                    *heading_accounts,
                    *username_rows,
                }
                expected_owner_bound = (
                    type(expected_owner_id) is str
                    and type(expected_object_id) is str
                    and expected_object_id == object_id
                    and displayed_identities == {expected_owner_id}
                )
                if (
                    parameter.casefold() in {"id", "user_id", "account_id", "userid"}
                    and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", object_id)
                    and parsed_path.query == urlencode([(parameter, object_id)])
                    and len(displayed_identities) == 1
                    and (
                        object_id in displayed_identities
                        or object_link_observed
                        and displayed_identities == {principal["account_id"]}
                        or expected_owner_bound
                    )
                ):
                    objects.append(
                        {
                            "url": path,
                            "object_key": parameter,
                            "object_selector": "query[" + parameter + "]",
                            "id": object_id,
                            "owner": next(iter(displayed_identities)),
                            "owner_selector": (
                                "table[th=username]"
                                if username_rows
                                else "p[username]"
                                if paragraph_accounts
                                else "heading[username]"
                            ),
                            "fields": tuple(
                                sorted(
                                    paragraph_private_fields
                                    | heading_private_fields
                                    | table_private_fields
                                    | container_private_fields
                                )[:8]
                            ),
                            "visibility": "private",
                            "type": "account",
                        }
                    )
        author_cue_present = any(
            re.search(r"\b(?:author|by)\s*:?", value, re.IGNORECASE)
            for value in observations.paragraphs
        )
        for container_tag, article_text, article_links in observations.author_blocks:
            structural_blog_author = container_tag == "span#blog-author"
            author_cue_present = (
                author_cue_present
                or structural_blog_author
                or bool(re.search(r"\b(?:author|by)\s*:?", article_text, re.IGNORECASE))
            )
            author_names = [
                match.group(1)
                for match in re.finditer(
                    r"\b(?:author|by)\s*:?\s*([A-Za-z0-9_.-]{1,128})",
                    article_text,
                    re.IGNORECASE,
                )
            ]
            author_candidate_name_count = min(
                64, author_candidate_name_count + len(author_names)
            )
            if structural_blog_author:
                anchor_names = [
                    label
                    for _, label in article_links
                    if re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", label)
                ]
                author_matching_anchor_count = min(
                    64, author_matching_anchor_count + len(article_links)
                )
                if len(article_links) != 1:
                    author_structural_ambiguity |= len(article_links) > 1
                    unresolved_author_cue = True
                    continue
                if len(anchor_names) != 1 or (
                    author_names
                    and {name.casefold() for name in author_names}
                    != {anchor_names[0].casefold()}
                ):
                    if len(anchor_names) == 1:
                        author_matching_anchor_count = max(
                            0, author_matching_anchor_count - len(article_links)
                        )
                    unresolved_author_cue = True
                    continue
                if not author_names:
                    author_candidate_name_count = min(
                        64, author_candidate_name_count + 1
                    )
                author_names = anchor_names
            if not author_names:
                continue
            if len(set(value.casefold() for value in author_names)) != 1:
                author_structural_ambiguity = True
                unresolved_author_cue = True
                continue
            author_name = author_names[0]
            matching_links = [
                (href, label)
                for href, label in article_links
                if label.casefold() == author_name.casefold()
            ]
            if not structural_blog_author:
                author_matching_anchor_count = min(
                    64, author_matching_anchor_count + len(matching_links)
                )
            if len(matching_links) != 1:
                if len(matching_links) > 1:
                    author_structural_ambiguity = True
                unresolved_author_cue = True
                continue
            href, label = matching_links[0]
            locator = safe_link(origin, path, href)
            if locator is None:
                author_url_validation = "invalid"
                unresolved_author_cue = True
                continue
            if author_url_validation != "invalid":
                author_url_validation = "valid"
            parsed = urlsplit(locator)
            try:
                pairs = parse_qsl(
                    parsed.query,
                    strict_parsing=True,
                    keep_blank_values=True,
                )
            except ValueError:
                pairs = []
            valid_identifier = False
            if len(pairs) == 1:
                if structural_blog_author:
                    valid_identifier = (
                        parsed.path == "/blogs"
                        and pairs[0][0] == "userId"
                        and re.fullmatch(
                            r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}",
                            pairs[0][1],
                        )
                        is not None
                    )
                else:
                    valid_identifier = (
                        pairs[0][0].casefold()
                        in {value.casefold() for value in IDENTIFIERS}
                        and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", pairs[0][1])
                        is not None
                    )
            if (
                len(pairs) != 1
                or not valid_identifier
                or parsed.query != urlencode(pairs)
            ):
                author_identifier_validation = "invalid"
                unresolved_author_cue = True
                continue
            if author_identifier_validation != "invalid":
                author_identifier_validation = "valid"
            author_mappings.append(
                {
                    "url": locator,
                    "object_key": pairs[0][0],
                    "object_selector": f"{container_tag}[author_link]",
                    "id": pairs[0][1],
                    "owner": label,
                    "owner_selector": f"{container_tag}[author_link]",
                    "fields": (),
                    "visibility": "unspecified",
                    "type": "account_identity",
                    "relation_kind": "author_identity",
                }
            )
        identity_values_by_name = {}
        names_by_identity_value = {}
        for item in author_mappings:
            identity_values_by_name.setdefault(item["owner"].casefold(), set()).add(
                item["id"]
            )
            names_by_identity_value.setdefault(item["id"], set()).add(
                item["owner"].casefold()
            )
        for item in author_mappings:
            item["relation_status"] = (
                "ambiguous"
                if len(identity_values_by_name[item["owner"].casefold()]) != 1
                or len(names_by_identity_value[item["id"]]) != 1
                else "observed"
            )
            ambiguous_author_mapping = (
                ambiguous_author_mapping or item["relation_status"] == "ambiguous"
            )
            objects.append(item)
        identity_markers = [
            (item[0], item[1], "data-beescan-principal-id")
            for item in observations.identities
        ]
        identity_markers.extend(
            (value, None, "table[th=username]") for value in username_rows
        )
        identity_markers.extend(
            (value, None, "p[username]") for value in paragraph_usernames
        )
        identity_markers.extend(
            (value, None, "heading[username]") for value in heading_usernames
        )
        identity_values = {item[0] for item in identity_markers}
        if identity_values == {principal["account_id"]} and all(
            role is None or role == principal["role"] for _, role, _ in identity_markers
        ):
            source = next(
                (
                    marker
                    for _, _, marker in identity_markers
                    if marker != "data-beescan-principal-id"
                ),
                "data-beescan-principal-id",
            )
            identity = (
                path,
                source,
                "identity_marker",
                principal["account_id"],
            )
            expected_principal_matches = True
        if identity is not None and identity[3] == principal["account_id"]:
            for href, label in observations.anchor_links:
                if label not in {"my account", "my profile"}:
                    continue
                locator = safe_link(origin, path, href)
                if locator is None or locator == path:
                    continue
                parsed = urlsplit(locator)
                try:
                    pairs = parse_qsl(
                        parsed.query,
                        strict_parsing=True,
                        keep_blank_values=True,
                    )
                except ValueError:
                    continue
                if (
                    len(pairs) != 1
                    or pairs[0][0].casefold()
                    not in {"id", "user_id", "account_id", "userid"}
                    or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", pairs[0][1])
                    or parsed.query != urlencode(pairs)
                ):
                    continue
                objects.append(
                    {
                        "url": locator,
                        "object_key": pairs[0][0],
                        "object_selector": "query[" + pairs[0][0] + "]",
                        "id": pairs[0][1],
                        "owner": principal["account_id"],
                        "owner_selector": identity[1],
                        "fields": (),
                        "visibility": "unspecified",
                        "type": "account_identity",
                        "relation_kind": "owned_account_link",
                        "relation_status": "observed",
                    }
                )
        for (
            object_id,
            owner,
            visibility,
            object_type,
            href,
            fields,
        ) in observations.objects:
            if not all((object_id, field) in observations.fields for field in fields):
                continue
            objects.append(
                {
                    "url": href,
                    "object_key": "id",
                    "object_selector": "data-beescan-object-id",
                    "id": object_id,
                    "owner": owner,
                    "owner_selector": "data-beescan-owner-id",
                    "fields": fields,
                    "visibility": visibility,
                    "type": object_type,
                }
            )
        private_field_detected = private_field_detected or any(
            item.get("visibility") == "private" and bool(item.get("fields"))
            for item in objects
        )
        ordinary = {}
        ambiguous_inputs = set()
        for name, value in observations.inputs:
            if name in ambiguous_inputs:
                continue
            if name in ordinary and ordinary[name] != value:
                ordinary.pop(name, None)
                ambiguous_inputs.add(name)
            elif name not in ordinary:
                ordinary[name] = value
        object_identity_fields = {
            name: value
            for name, value in ordinary.items()
            if name.lower() in {"account", "account_id", "principal", "user_id"}
        }
        identity_fields = {
            name: value
            for name, value in object_identity_fields.items()
            if value == principal["account_id"]
        }
        if len(identity_fields) == 1:
            identity_name = next(iter(identity_fields))
            ordinary_identity = (
                path,
                "input[identity-field]",
                "logout" if same_origin_session_cue else "",
                principal["account_id"],
            )
            if identity is None:
                identity = ordinary_identity
                marker_sources.add(ordinary_identity[1])
                expected_principal_matches = True
            elif identity != ordinary_identity:
                raise ValueError("ambiguous_identity_observation")
        definitions = {}
        ambiguous_definitions = set()
        for label, value in observations.definitions:
            if label in ambiguous_definitions:
                continue
            if label in definitions and definitions[label] != value:
                definitions.pop(label, None)
                ambiguous_definitions.add(label)
            elif label not in definitions:
                definitions[label] = value
        definition_identity_fields = {
            label: value
            for label, value in definitions.items()
            if label in {"account", "account id", "principal", "user id"}
            and value == principal["account_id"]
        }
        if len(definition_identity_fields) == 1:
            definition_label = next(iter(definition_identity_fields))
            definition_identity = (
                path,
                "dl[identity-field]",
                "logout" if same_origin_session_cue else "",
                principal["account_id"],
            )
            if identity is None:
                identity = definition_identity
                marker_sources.add(definition_identity[1])
                expected_principal_matches = True
            elif identity != definition_identity:
                raise ValueError("ambiguous_identity_observation")
        private_fields = tuple(
            name
            for name in ordinary
            if name not in {*identity_fields, "visibility"}
            and not re.search(
                r"password|token|credential|session|auth|csrf", name, re.IGNORECASE
            )
        )
        if (
            len(object_identity_fields) == 1
            and ordinary.get("visibility") == "private"
            and private_fields
        ):
            object_identity_name, declared_object_id = next(
                iter(object_identity_fields.items())
            )
            for raw in parser.links:
                href = safe_link(origin, path, raw)
                if href is None:
                    continue
                parsed = urlsplit(href)
                try:
                    pairs = parse_qsl(
                        parsed.query, keep_blank_values=True, strict_parsing=True
                    )
                except ValueError:
                    continue
                if len(pairs) != 1:
                    continue
                parameter, object_id = pairs[0]
                if (
                    parameter.lower()
                    not in {"account", "account_id", "id", "user", "user_id"}
                    or object_id != declared_object_id
                ):
                    continue
                objects.append(
                    {
                        "url": href,
                        "object_key": parameter,
                        "object_selector": "input[name=" + object_identity_name + "]",
                        "id": object_id,
                        "owner": declared_object_id,
                        "owner_selector": "input[name=" + object_identity_name + "]",
                        "fields": private_fields[:8],
                        "visibility": "private",
                        "type": "account",
                    }
                )
        definition_private_fields = tuple(
            label.replace(" ", "_").replace("-", "_")
            for label in definitions
            if label not in {*definition_identity_fields, "visibility"}
            and not re.search(
                r"password|token|credential|session|auth|csrf", label, re.IGNORECASE
            )
        )
        if (
            len(definition_identity_fields) == 1
            and definitions.get("visibility") == "private"
            and definition_private_fields
        ):
            definition_label, declared_object_id = next(
                iter(definition_identity_fields.items())
            )
            for raw in parser.links:
                href = safe_link(origin, path, raw)
                if href is None:
                    continue
                parsed = urlsplit(href)
                try:
                    pairs = parse_qsl(
                        parsed.query, keep_blank_values=True, strict_parsing=True
                    )
                except ValueError:
                    continue
                if len(pairs) != 1:
                    continue
                parameter, object_id = pairs[0]
                if (
                    parameter.lower()
                    not in {"account", "account_id", "id", "user", "user_id"}
                    or object_id != declared_object_id
                ):
                    continue
                objects.append(
                    {
                        "url": href,
                        "object_key": parameter,
                        "object_selector": "dl[dt=" + definition_label + "]",
                        "id": object_id,
                        "owner": declared_object_id,
                        "owner_selector": "dl[dt=" + definition_label + "]",
                        "fields": definition_private_fields[:8],
                        "visibility": "private",
                        "type": "account",
                    }
                )
    elif media == "application/json":
        data = _json(body)
        if type(data) is dict and type(data.get("paths")) is dict:
            for url, methods in list(data["paths"].items())[:32]:
                if (
                    type(methods) is dict
                    and type(methods.get("get")) is dict
                    and methods["get"].get("x-readOnly") is True
                ):
                    links.append(url)
        visited = 0

        def walk(node, prefix="", depth=0):
            nonlocal expected_principal_matches, identity, visited
            visited += 1
            if visited > 256 or depth > 4 and type(node) in {list, dict}:
                raise ValueError("discovery_structure_limit")
            if type(node) is list:
                if len(node) > 32:
                    raise ValueError("discovery_collection_limit")
                for item in node[:32]:
                    walk(item, prefix, depth + 1)
                return
            if (
                type(node) is not dict
                or node.get("method", "GET") != "GET"
                or node.get("readOnly") is False
            ):
                return
            for key in IDENTIFIERS:
                if (
                    type(node.get(key)) in {str, int}
                    and str(node[key]) == principal["account_id"]
                    and node.get("role") == principal["role"]
                    and prefix
                    in {
                        "",
                        "identity.",
                        "user.",
                        "current_user.",
                        "data.identity.",
                        "data.user.",
                        "data.current_user.",
                    }
                    and not any(name in node for name in (*OWNER_FIELDS, "owner"))
                ):
                    candidate = (path, prefix + key, prefix + "role", node[key])
                    if identity is not None and identity != candidate:
                        raise ValueError("ambiguous_identity_observation")
                    identity = candidate
                    marker_sources.add(prefix + key)
                    expected_principal_matches = True
            href = node.get("href", node.get("url"))
            if type(href) is str:
                links.append(href)
            object_key = next(
                (
                    key
                    for key in ("id", "object_id", "uuid")
                    if type(node.get(key)) in {str, int}
                ),
                None,
            )
            owner = next(
                (
                    node[key]
                    for key in OWNER_FIELDS
                    if type(node.get(key)) in {str, int}
                ),
                None,
            )
            owner_selector = next(
                (key for key in OWNER_FIELDS if type(node.get(key)) in {str, int}),
                None,
            )
            if owner is None and type(node.get("owner")) is dict:
                owner = node["owner"].get("id")
                owner_selector = "owner.id"
            fields = []

            def scalars(value, parent="", level=0):
                if level > 2 or type(value) is not dict:
                    return
                for name, content in sorted(value.items()):
                    if (
                        not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                        or name in META_FIELDS
                        or name == object_key
                    ):
                        continue
                    if re.search(
                        r"password|token|credential|session|auth|csrf|secret_key",
                        name,
                        re.IGNORECASE,
                    ):
                        continue
                    if type(content) in {str, int, float} and (
                        type(content) is not str or 0 < len(content) <= 256
                    ):
                        fields.append(parent + name)
                    elif type(content) is dict:
                        scalars(content, parent + name + ".", level + 1)

            scalars(node)
            if object_key and owner is not None:
                objects.append(
                    {
                        "url": href if type(href) is str else path,
                        "object_key": object_key,
                        "id": node[object_key],
                        "owner": str(owner),
                        "owner_selector": owner_selector,
                        "fields": tuple(fields[:8]),
                        "visibility": node.get("visibility", "unspecified"),
                        "type": str(node.get("type", "object"))[:64],
                    }
                )
            for key, content in node.items():
                if type(key) is str and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                    walk(
                        content,
                        prefix + key + ("[]." if type(content) is list else "."),
                        depth + 1,
                    )

        walk(data)
    if observations is not None:
        priority_links = []
        secondary_links = []
        for href, label in observations.anchor_links:
            locator = safe_link(origin, path, href)
            if locator is None:
                continue
            route = " ".join(urlsplit(locator).path.lower().split("/"))
            if re.search(
                r"(?i)\b(?:accounts?|profiles?|identit(?:y|ies)|users?|authors?)\b",
                label + " " + route,
            ):
                priority_links.append(locator)
            elif re.search(r"(?i)\b(?:related|resource|source|reference)\b", label):
                secondary_links.append(locator)
        priority_links.extend(
            item["url"]
            for item in author_mappings
            if item.get("relation_status") == "observed"
        )
        prioritized = []
        seen_links = set()
        for href in (*priority_links, *secondary_links, *links):
            if href not in seen_links:
                seen_links.add(href)
                prioritized.append(href)
        links = prioritized
    if diagnostic is not None:
        if type(diagnostic) is not dict:
            raise TypeError("invalid_observation_diagnostic")
        private_object_count = sum(
            item.get("visibility") == "private" and bool(item.get("fields"))
            for item in objects
        )
        owned_private_object_count = sum(
            item.get("owner") == principal["account_id"]
            and item.get("visibility") == "private"
            and bool(item.get("fields"))
            for item in objects
        )
        private_field_detected = private_field_detected or any(
            item.get("visibility") == "private" and bool(item.get("fields"))
            for item in objects
        )
        request_path = urlsplit(path)
        try:
            request_query = (
                parse_qsl(
                    request_path.query,
                    strict_parsing=True,
                    keep_blank_values=True,
                )
                if request_path.query
                else []
            )
            request_query_valid = not ("?" in path and not request_path.query)
        except ValueError:
            request_query = []
            request_query_valid = False
        account_query = [
            (name, value)
            for name, value in request_query
            if name.casefold() in {"id", "user_id", "account_id", "userid"}
        ]
        request_owner_matches = request_query_valid and (
            not account_query
            or len(request_query) == 1
            and len(account_query) == 1
            and account_query[0][1] == principal["account_id"]
            and request_path.query == urlencode(account_query)
        )
        query_bound_owned_object = (
            request_query_valid
            and len(request_query) == 1
            and len(account_query) == 1
            and request_path.query == urlencode(account_query)
            and expected_principal_matches
            and any(
                str(item.get("id")) == account_query[0][1]
                and item.get("owner") == principal["account_id"]
                and item.get("visibility") == "private"
                and bool(item.get("fields"))
                for item in objects
            )
        )
        request_owner_matches = request_owner_matches or query_bound_owned_object
        private_data_exposure_confirmed = bool(
            request_owner_matches
            and (
                any(
                    item.get("owner") == principal["account_id"]
                    and item.get("visibility") == "private"
                    and bool(item.get("fields"))
                    for item in objects
                )
                or (
                    expected_principal_matches
                    and logout_cue_present
                    and owner_confirmed_container_fields
                )
            )
        )
        private_data_observed = private_data_exposure_confirmed
        author_structure = None
        if media in {"text/html", "application/xhtml+xml"}:
            author_diagnostic = AuthorMappingDiagnostic(
                cue_present=author_cue_present,
                candidate_name_count=author_candidate_name_count,
                matching_anchor_count=author_matching_anchor_count,
                url_validation=author_url_validation,
                identifier_validation=author_identifier_validation,
                ambiguity=author_structural_ambiguity
                or (ambiguous_author_mapping and bool(author_mappings)),
            )
            author_structure = {
                **asdict(author_diagnostic),
                "reason_code": author_diagnostic.reason_code,
            }
        diagnostic.update(
            identity_observed=identity is not None,
            identity_matches_principal=(
                identity is not None and identity[3] == principal["account_id"]
            ),
            identity_marker_sources=sorted(marker_sources),
            expected_principal_matches=expected_principal_matches,
            logout_cue_present=logout_cue_present,
            identity_visible_in_response=expected_principal_matches,
            private_field_detected=private_field_detected,
            private_data_exposure_confirmed=private_data_exposure_confirmed,
            private_data_observed=private_data_observed,
            container_types=container_types[:8]
            if media in {"text/html", "application/xhtml+xml"}
            else [],
            username_marker_present=bool(marker_sources),
            private_field_present=private_field_detected,
            discovered_private_fields=sorted(
                {
                    *paragraph_private_fields,
                    *heading_private_fields,
                    *table_private_fields,
                    *container_observed_private_fields,
                }
            )[:8],
            private_field_owner_matches=bool(
                request_owner_matches
                and (
                    owner_confirmed_container_fields
                    or any(
                        item.get("owner") == principal["account_id"]
                        and item.get("visibility") == "private"
                        and bool(item.get("fields"))
                        for item in objects
                    )
                )
            ),
            private_object_count=private_object_count,
            owned_private_object_count=owned_private_object_count,
            rejection_reason=(
                "identity_not_observed"
                if identity is None
                else "identity_principal_mismatch"
                if identity[3] != principal["account_id"]
                else "private_object_not_observed"
                if not private_object_count
                else "object_owner_not_confirmed"
                if not owned_private_object_count
                else None
            ),
            author_link_count=min(len(author_mappings), 16),
            author_mapping_diagnostic=author_structure,
            author_link_status=(
                "ambiguous"
                if ambiguous_author_mapping
                else "observed"
                if author_mappings and not unresolved_author_cue
                else "unconfirmed"
            ),
        )
    return (
        identity,
        objects[:32],
        [
            link
            for raw in links[:64]
            if (link := safe_link(origin, path, raw)) is not None
        ],
    )


def execute_discovery(
    service,
    invocation,
    *,
    execution_case_id=None,
    action_id=None,
    request_limit=None,
    deadline_limit=None,
    continue_after_match=False,
    step_budget=None,
    source_path="/",
    excluded_paths=(),
    excluded_owner_paths=(),
):
    from beeagent_module.integrations.beescan.detection_runner import (
        run_detection_provider,
    )
    from beeagent_module.integrations.beescan.egress import ManagedEgress
    from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot
    from beeagent_module.integrations.beescan.web import _key

    profile, credentials = select_profile(
        invocation.settings,
        invocation.profile_id,
        invocation.actor,
        invocation.task.target,
    )
    from beeagent_module.integrations.beescan.investigation import _load_domain

    _load_domain(
        local_lab=profile["local_lab"],
        policy=invocation.policy,
        local_context=invocation,
    )
    config = invocation.settings["beescan"]["investigation"]
    validate_resource_locator(source_path)
    if not read_only_resource(source_path):
        raise PermissionError("discovery_source_refused")
    for paths in (excluded_paths, excluded_owner_paths):
        if type(paths) is not tuple or len(paths) > 256:
            raise ValueError("invalid_discovery_history")
        for path in paths:
            validate_resource_locator(path)
    discovery_limit, total_limit = EFFORT[invocation.mode]
    step_limit = min(
        config["adaptive"]["max_steps"],
        {"quick": 2, "standard": 8, "deep": 16}[invocation.mode],
    )
    if step_budget is not None:
        if type(step_budget) is not int or step_budget < 1:
            raise PermissionError("discovery_step_budget_exhausted")
        step_limit = min(step_limit, step_budget)
    total_limit = min(
        total_limit, profile["request_budget"], config["adaptive"]["max_requests"]
    )
    if request_limit is not None:
        if type(request_limit) is not int or request_limit < 1:
            raise PermissionError("discovery_budget_exhausted")
        total_limit = min(total_limit, request_limit)
    discovery_limit = min(
        discovery_limit, profile["discovery_budget"], total_limit, step_limit
    )
    case_id, transport = (
        execution_case_id or invocation.case_id,
        invocation.policy.transport,
    )
    api, key = _api(service.storage, case_id, service.logger), _key(invocation.settings)
    if execution_case_id is not None:
        invocation.bind(api, case_id)
    started = time.monotonic()
    seconds = min(profile["seconds"], config["timeout_seconds"])
    deadline = started + seconds
    if deadline_limit is not None:
        deadline = min(deadline, deadline_limit)
        seconds = max(1, int(deadline - started))
    bindings = [hmac.digest(key, c.encode(), "sha256").hex() for c in credentials]
    sessions = [
        "session-" + hmac.digest(key, (case_id + b).encode(), "sha256").hex()[:48]
        for b in bindings
    ]
    queue, visited, observations, objects, details, identities, steps = (
        [(0, "/"), (1, "/")],
        set(),
        [],
        [],
        {},
        {},
        [],
    )
    if source_path != "/":
        queue.extend(((0, source_path), (1, source_path)))
    count, exact, failure = 0, True, None
    failure_stage = None
    results, comparisons, decisions = [], [], []
    session = ManagedEgress(
        transport, artifacts=api, assessment_run_id=case_id, seconds=seconds
    )

    def authorize():
        invocation.verify()
        current, values = select_profile(
            service.reload_settings(),
            invocation.profile_id,
            invocation.actor,
            invocation.task.target,
        )
        if current != profile or values != credentials:
            raise PermissionError("discovery_authority_changed")
        if time.monotonic() >= deadline:
            raise TimeoutError("discovery_deadline")
        invocation.verify(resolve=True)

    def progress():
        _persist(
            api,
            "investigation_status.json",
            {
                "run_id": case_id,
                "case_id": case_id,
                "status": "RUNNING",
                "reason": "authenticated_discovery",
                "complete": False,
                "request_count": count,
                "request_count_exact": exact,
            },
        )
        _persist(api, "investigation_steps.json", steps)

    try:
        failure_stage = "authorize"
        authorize()
        failure_stage = "egress_start"
        session.start()
        if action_id is not None or execution_case_id is None:
            invocation.observe_execution(
                case_id,
                "verification",
                "RUNNING",
                action_id=action_id,
                profile=invocation.profile_id,
            )
        while queue and count < discovery_limit:
            preferred = next(
                (n for n, entry in enumerate(queue) if entry[0] == count % 2), 0
            )
            index, path = queue.pop(preferred)
            if (index, path) in visited:
                continue
            visited.add((index, path))
            authorize()
            attempted = False
            exact = False
            progress()

            def on_attempt(value):
                nonlocal count, exact, attempted
                attempted = value
                count += int(value is True)
                exact = value is not None
                progress()

            failure_stage = "capture"
            raw = run_detection_provider(
                transport,
                investigation={
                    "relative_url": path,
                    "body_bytes_max": config["body_bytes_max"],
                    "general": True,
                },
                authentication=credentials[index],
                reauthorize=authorize,
                deadline=deadline,
                on_attempt=on_attempt,
            )
            failure_stage = "capture_authorize"
            authorize()
            capture = _json(raw)
            if (
                attempted is not True
                or capture.get("complete") is not True
                or capture.get("origin") != profile["origin"]
                or capture.get("connected_ip") != transport.connected_ip
                or capture.get("port") != transport.port
                or capture.get("relative_url") != path
                or capture.get("method") != "GET"
                or capture.get("request_count") != 1
            ):
                raise ValueError("invalid_discovery_capture")
            if capture.get("status_code") in {401, 403}:
                raise PermissionError("discovery_identity_refused")
            identity, records, links = (
                observe(
                    capture.get("body", ""),
                    capture.get("content_type"),
                    profile["origin"],
                    path,
                    profile["principals"][index],
                )
                if capture.get("status_code") == 200
                else (None, [], [])
            )
            if identity:
                if index in identities and identities[index][3] != identity[3]:
                    raise ValueError("contradictory_identity_source")
                identities.setdefault(index, identity)
            ref = "acd-" + digest([case_id, index, count])[:48]
            response_id = "acr-" + digest([case_id, ref])[:48]
            observations.append(
                {
                    "source_ref": ref,
                    "case_id": case_id,
                    "principal_id": profile["principals"][index]["principal_id"],
                    "session_id": sessions[index],
                    "response_id": response_id,
                    "response_sha256": hmac.digest(key, raw, "sha256").hex(),
                    "request_sha256": hmac.digest(key, path.encode(), "sha256").hex(),
                    "captured_at": datetime.now(UTC).isoformat(),
                    "complete": "body" in capture and "skip_reason" not in capture,
                    "relative_url": diagnostic_relative_url(path),
                    "status_code": capture.get("status_code"),
                    "content_type": str(capture.get("content_type") or "")[:128],
                    "skip_reason": str(capture.get("skip_reason") or "")[:80],
                }
            )
            blocked_links = set()
            for record in records:
                if profile["expectation"] == "administrative_restricted" and (
                    record["type"] != profile["restricted_resource_type"]
                    or record["visibility"] != "private"
                ):
                    continue
                url = safe_link(profile["origin"], path, record["url"])
                if url is None:
                    continue
                principal = profile["principals"][index]
                if record["owner"] != principal["account_id"]:
                    blocked_links.add(url)
                owner_id = (
                    principal["principal_id"]
                    if record["owner"] == principal["account_id"]
                    else None
                )
                object_ref = (
                    "obj-"
                    + hmac.digest(key, str(record["id"]).encode(), "sha256").hex()[:48]
                )
                shape = (
                    "shape-"
                    + digest([record["type"], record["object_key"], record["fields"]])[
                        :48
                    ]
                )
                fact = DiscoveredObject(
                    case_id,
                    principal["principal_id"],
                    sessions[index],
                    ref,
                    response_id,
                    object_ref,
                    url.split("?", 1)[0],
                    shape,
                    owner_id,
                    record["visibility"]
                    if record["visibility"] in {"public", "private", "unspecified"}
                    else "unknown",
                    False,
                    observations[-1]["complete"] and bool(record["fields"]),
                    tuple(name for name, _ in validate_resource_locator(url)[1]),
                )
                entry = (fact.principal_id, fact.relative_url, fact.object_ref)
                if entry not in details:
                    objects.append(fact)
                    details[entry] = {**record, "url": url, "index": index}
            for link in links:
                if (
                    link not in blocked_links
                    and link.split("?", 1)[0] not in excluded_paths
                    and link.split("?", 1)[0] not in excluded_owner_paths
                    and (index, link) not in visited
                    and (index, link) not in queue
                    and len(queue) < 64
                ):
                    queue.append((index, link))
            steps.append(
                {
                    "step": "identity" if identity else "discovery",
                    "status": "authenticated" if identity else "captured",
                    "request_count": 1,
                }
            )
            progress()
        objects = [
            replace(
                item,
                identity_verified=any(
                    p["principal_id"] == item.principal_id and i in identities
                    for i, p in enumerate(profile["principals"])
                ),
            )
            for item in objects
        ]
    except PermissionError:
        failure = "REFUSED"
    except TimeoutError:
        failure = "TIMEOUT"
    except KeyboardInterrupt:
        failure = "REFUSED"
    except OSError, ValueError, TypeError:
        failure = "ERROR"
    finally:
        try:
            session.close()
        except OSError, ValueError, RuntimeError:
            failure = "ERROR"
    snapshot = AssessmentSnapshot(service.storage)
    cleanup = snapshot.json(case_id, "egress_lifecycle.json")
    _persist(api, "discovery_cleanup.json", cleanup)
    if not (
        cleanup.get("state") == "closed"
        and cleanup.get("cleanup_verified") is True
        and cleanup.get("enforcement_verified") is True
        and cleanup.get("assessment_run_id") == case_id
    ):
        failure = "ERROR"
    discovery_count = count
    _persist(
        api,
        "discovery_evidence.json",
        {"observations": observations, "objects": [asdict(o) for o in objects]},
    )
    reason = (
        "authenticated_identity_missing"
        if len(identities) != 2
        else "eligible_owned_resource_missing"
    )
    attempted_hypotheses = []
    while (
        not failure
        and len(identities) == 2
        and count + 8 <= total_limit
        and len(observations) + len(comparisons) < step_limit
    ):
        hypothesis, reason = select_hypothesis(
            tuple(
                item
                for item in objects
                if item.principal_id != profile["principals"][0]["principal_id"]
                or item.relative_url not in excluded_owner_paths
            ),
            case_id=case_id,
            expectation=profile["expectation"],
            expectation_ref=profile.get(
                "restriction_reference", profile["authorization_reference"]
            ),
            attempted=tuple(attempted_hypotheses),
            effort_mode=EffortMode(invocation.mode),
            available_profiles=(ACCESS_CONTROL_GET,),
            principal_ids=tuple(p["principal_id"] for p in profile["principals"]),
        )
        if hypothesis is None:
            break
        attempted_hypotheses.append(hypothesis.identity)
        a, b = (
            details[(o.principal_id, o.relative_url, o.object_ref)]
            for o in (hypothesis.owner, hypothesis.baseline)
        )
        derived = deepcopy(profile)
        derived.pop("discovery")
        derived["principals"] = []
        for detail in (a, b):
            index = detail["index"]
            identity_path, identity_field, role_field, observed_account = identities[
                index
            ]
            derived["principals"].append(
                {
                    **profile["principals"][index],
                    "account_id": observed_account,
                    "identity_path": identity_path,
                    "identity_field": identity_field,
                    "role_field": role_field,
                    "baseline_path": detail["url"],
                    "object_field": detail["object_key"],
                    "object_id": detail["id"],
                }
            )
        derived["relationship"] = (
            "administrative"
            if hypothesis.expectation == "administrative_restricted"
            else "horizontal"
            if derived["principals"][0]["role"] == derived["principals"][1]["role"]
            else "vertical"
        )
        derived["resource"] = {
            "resource_id": hypothesis.identity,
            "path": a["url"],
            "owner_id": hypothesis.owner.principal_id,
            "object_field": a["object_key"],
            "object_id": a["id"],
            "private_fields": list(a["fields"]),
            "expected_access": [True, hypothesis.public],
            "public": hypothesis.public,
        }
        name = "access-comparison-" + str(len(comparisons)) + ".json"
        steps.append(
            {"step": "hypothesis", "status": "authenticated", "request_count": 0}
        )
        outcome = execute_access(
            service,
            invocation,
            discovered_profile=derived,
            record_name=name,
            finalize=False,
            deadline_limit=deadline,
            progress_base=count,
            progress_steps=steps,
            execution_case_id=case_id,
        )
        cleanup = AssessmentSnapshot(service.storage).json(
            case_id, "egress_lifecycle.json"
        )
        _persist(api, name.replace("comparison", "cleanup"), cleanup)
        count += outcome["execution"].request_count
        exact = exact and outcome["execution"].request_count_exact
        results.append(outcome["result"])
        comparisons.append(name)
        decisions.append(asdict(hypothesis))
        steps.extend(outcome["steps"])
        if results[-1].status in {"REFUSED", "ERROR", "TIMEOUT"} or (
            not continue_after_match and results[-1].status == "CANDIDATE"
        ):
            break
    unresolved = any(o.owner_id is None or o.visibility == "unknown" for o in objects)
    remaining, _ = select_hypothesis(
        tuple(
            item
            for item in objects
            if item.principal_id != profile["principals"][0]["principal_id"]
            or item.relative_url not in excluded_owner_paths
        ),
        case_id=case_id,
        expectation=profile["expectation"],
        expectation_ref=profile.get(
            "restriction_reference", profile["authorization_reference"]
        ),
        attempted=tuple(attempted_hypotheses),
        effort_mode=EffortMode(invocation.mode),
        available_profiles=(ACCESS_CONTROL_GET,),
        principal_ids=tuple(p["principal_id"] for p in profile["principals"]),
    )
    result = (
        AccessResult(
            failure,
            "authenticated_discovery_" + (failure_stage or "unknown") + "_failed",
        )
        if failure
        else discovery_result(
            tuple(results),
            exhausted=not queue and remaining is None,
            unresolved=unresolved,
        )
    )
    if not results and not failure:
        result = AccessResult(
            "PARTIAL",
            "authorization_expectation_required"
            if profile["expectation"] == "unknown"
            else "verification_budget_insufficient"
            if len(identities) == 2 and remaining
            else reason,
        )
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
        "schema_version": 6,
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
        "comparisons": comparisons,
        "hypotheses": decisions,
        "expectation": profile["expectation"],
        "authorization_reference": profile.get(
            "restriction_reference", profile["authorization_reference"]
        ),
        "frontier_exhausted": not queue and remaining is None,
        "unresolved": unresolved,
        "failure": failure,
        "failure_stage": failure_stage,
        "discovery_request_count": discovery_count,
        "discovery_source": source_path,
        "excluded_owner_paths": list(excluded_owner_paths),
        "budgets": {
            "max_requests": total_limit,
            "discovery_requests": discovery_limit,
            "max_seconds": seconds,
            "max_steps": step_limit,
        },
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
            "evidence_refs": [o["source_ref"] for o in observations],
        },
    )
    _persist(api, "report.json", _plain(result))
    from beeagent_module.integrations.beescan.assessment import _write_report

    _write_report(
        api,
        "report.md",
        "# Access investigation\n\n" + result.status + "\n\n" + result.reason + "\n",
    )
    save_case(api, state)
    if action_id is not None or execution_case_id is None:
        invocation.observe_execution(
            case_id,
            "verification",
            "COMPLETED"
            if result.status in {"CANDIDATE", "NO_MATCH"}
            else result.status,
        )
    credentials.clear()
    details.clear()
    return {"case_id": case_id, "status": result.status}


def load_discovery_case(state, snapshot, case_id):
    if (
        state.get("case_id") != case_id
        or state.get("segments") != [case_id]
        or state.get("pending") is not False
        or state.get("terminal") is not True
        or type(state.get("comparisons")) is not list
        or len(state["comparisons"]) > 8
        or len(state["hypotheses"]) != len(state["comparisons"])
    ):
        raise ValueError("invalid_discovery_checkpoint")
    data = snapshot.json(case_id, "discovery_evidence.json")

    def object_record(raw):
        return DiscoveredObject(
            **{**raw, "parameter_names": tuple(raw["parameter_names"])}
        )

    objects = tuple(object_record(o) for o in data["objects"])
    if len(objects) > 64 or any(o.case_id != case_id for o in objects):
        raise ValueError("foreign_discovery_object")
    sources = {o["source_ref"]: o for o in data["observations"]}
    if len(sources) != len(data["observations"]) or len(sources) > 16:
        raise ValueError("invalid_discovery_sources")
    for obj in objects:
        source = sources[obj.source_ref]
        if (
            source["case_id"],
            source["principal_id"],
            source["session_id"],
            source["response_id"],
        ) != (case_id, obj.principal_id, obj.session_id, obj.response_id):
            raise ValueError("discovery_source_substitution")
    discovery_count = state["discovery_request_count"]
    budgets = state["budgets"]
    if (
        type(discovery_count) is not int
        or not len(sources) <= discovery_count <= len(sources) + 1
        or not discovery_count
        <= budgets["discovery_requests"]
        <= budgets["max_requests"]
        <= 64
    ):
        raise ValueError("invalid_discovery_accounting")
    outcomes, count = [], discovery_count
    cleanup = snapshot.json(case_id, "discovery_cleanup.json")
    if (
        cleanup.get("cleanup_verified") is not True
        or cleanup.get("enforcement_verified") is not True
    ):
        if state["status"] in {"CANDIDATE", "NO_MATCH"}:
            raise ValueError("discovery_cleanup_unverified")
    for index, name in enumerate(state["comparisons"]):
        if name != "access-comparison-" + str(index) + ".json":
            raise ValueError("invalid_comparison_reference")
        intent, execution = restore(snapshot.json(case_id, name))
        hypothesis = AccessHypothesis(
            **{
                **state["hypotheses"][index],
                "owner": object_record(state["hypotheses"][index]["owner"]),
                "baseline": object_record(state["hypotheses"][index]["baseline"]),
            }
        )
        if (
            hypothesis.owner not in objects
            or hypothesis.baseline not in objects
            or intent.parent_run_id != case_id
            or intent.resource_id != hypothesis.identity
            or intent.endpoint_path != hypothesis.owner.relative_url
            or intent.owner_id != hypothesis.owner.principal_id
            or intent.public != hypothesis.public
            or hypothesis.expectation != state["expectation"]
            or hypothesis.expectation_ref != state["authorization_reference"]
        ):
            raise ValueError("discovery_hypothesis_substitution")
        for evidence in execution.evidence:
            stored = snapshot.json(case_id, evidence.evidence_ref + ".json")
            expected = _plain(evidence)
            expected.pop("artifact_sha256")
            if stored != expected or digest(stored) != evidence.artifact_sha256:
                raise ValueError("access_control_evidence_changed")
        lifecycle = snapshot.json(case_id, name.replace("comparison", "cleanup"))
        if execution.cleanup_verified != (
            lifecycle.get("cleanup_verified") is True
            and lifecycle.get("enforcement_verified") is True
            and lifecycle.get("state") == "closed"
        ):
            raise ValueError("comparison_cleanup_changed")
        from beescan.domain.access_control import evaluate_access

        outcomes.append(evaluate_access(intent, execution))
        count += execution.request_count
    result = snapshot.json(case_id, "investigation_result.json")
    expected = discovery_result(
        tuple(outcomes),
        exhausted=state["frontier_exhausted"],
        unresolved=state["unresolved"],
    )
    if outcomes and not state["failure"] and result != _plain(expected):
        raise ValueError("discovery_result_changed")
    status = snapshot.json(case_id, "investigation_status.json")
    if (
        result["status"] != state["status"]
        or result["reason"] != state["reason"]
        or status["status"] != state["status"]
        or status["request_count"] != state["metrics"]["request_count"]
        or status["request_count"] != count
        or count > budgets["max_requests"]
    ):
        raise ValueError("discovery_accounting_changed")
    snapshot.verify()
    return state, snapshot
