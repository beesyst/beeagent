import json
import os
import re
import socket
import ssl
import sys
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

RESPONSE_FAILURES = frozenset(
    {
        "incomplete_response_header",
        "invalid_response_status",
        "redirect_refused",
        "unsupported_redirect_status",
        "invalid_response_header",
        "duplicate_response_header",
        "unsupported_response_encoding",
        "invalid_response_length",
        "response_length_exceeds_limit",
        "response_length_missing",
        "unsupported_response_type",
        "response_body_limit",
        "incomplete_response_body",
        "invalid_response_body",
        "response_json_status_404",
    }
)


class ResponseLengthExceeded(ValueError):
    def __init__(self, content_length):
        self.content_length = content_length
        super().__init__("response_length_exceeds_limit")


class LoginFormParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "form":
            if (
                len(values) == len(attrs)
                and (values.get("method") or "").lower() == "post"
                and (
                    values.get("enctype") or "application/x-www-form-urlencoded"
                ).lower()
                == "application/x-www-form-urlencoded"
                and isinstance(values.get("action"), str)
                and values["action"]
            ):
                self.current = {"action": values["action"], "fields": [], "valid": True}
            else:
                self.current = None
        elif tag == "input" and self.current is not None:
            name = values.get("name")
            kind = (values.get("type") or "text").lower()
            if kind == "username":
                kind = "text"
            if kind in {"submit", "reset", "button", "image"}:
                return
            value = values.get("value") or ""
            if (
                len(values) != len(attrs)
                or "disabled" in values
                or not isinstance(name, str)
                or re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name) is None
                or kind not in {"text", "email", "password", "hidden"}
                or len(self.current["fields"]) >= 8
                or len(value) > 2048
                or any(ord(char) < 32 or ord(char) > 126 for char in value)
            ):
                self.current["valid"] = False
            else:
                self.current["fields"].append(
                    (kind, name, value if kind == "hidden" else "")
                )

    def handle_endtag(self, tag):
        if tag != "form" or self.current is None:
            return
        fields = self.current["fields"]
        if (
            self.current["valid"]
            and sum(kind in {"text", "email"} for kind, _, _ in fields) == 1
            and sum(kind == "password" for kind, _, _ in fields) == 1
            and len({name for _, name, _ in fields}) == len(fields)
        ):
            self.forms.append((self.current["action"], fields))
        self.current = None


def _session_form(stream, config, origin):
    path = config["login_source_path"]
    if (
        type(path) is not str
        or type(config.get("origin")) is not str
        or type(config.get("relative_url")) is not str
    ):
        raise ValueError("login_form_session_unavailable")
    request = (
        f"GET {path} HTTP/1.1\r\nHost: {origin.netloc}\r\n"
        "Connection: close\r\nAccept: text/html\r\nUser-Agent: BeeAgent-BS2\r\n\r\n"
    ).encode("ascii")
    stream.sendall(request)
    header = bytearray()
    while not header.endswith(b"\r\n\r\n"):
        char = stream.recv(1)
        if not char or len(header) >= 8192:
            raise ValueError("login_form_session_unavailable")
        header.extend(char)
    lines = header.decode("ascii").split("\r\n")
    status = re.fullmatch(r"HTTP/1\.[01] ([2-5][0-9]{2}) [\x20-\x7e]*", lines[0])
    if status is None or int(status[1]) != 200:
        raise ValueError("login_form_session_unavailable")
    cookies, lengths, types = [], [], []
    for line in lines[1:-2]:
        key, sep, value = line.partition(":")
        if (
            not sep
            or not re.fullmatch(r"[A-Za-z0-9-]+", key)
            or any(ord(char) < 32 or ord(char) > 126 for char in value)
        ):
            raise ValueError("login_form_session_unavailable")
        key = key.lower()
        if key == "set-cookie":
            cookies.append(value.strip())
        elif key == "content-length":
            lengths.append(value.strip())
        elif key == "content-type":
            types.append(value.strip().lower())
        elif key in {"transfer-encoding", "content-encoding"}:
            raise ValueError("login_form_session_unavailable")
    if (
        len(cookies) > 8
        or len(lengths) != 1
        or not lengths[0].isdecimal()
        or not 1 <= int(lengths[0]) <= 73728
        or len(types) != 1
        or not types[0].startswith("text/html")
    ):
        raise ValueError("login_form_session_unavailable")
    body = bytearray()
    while len(body) < int(lengths[0]):
        chunk = stream.recv(int(lengths[0]) - len(body))
        if not chunk:
            raise ValueError("login_form_session_unavailable")
        body.extend(chunk)
    cookie = ""
    if cookies:
        pairs = []
        for item in cookies:
            parts = [piece.strip() for piece in item.split(";")]
            pair = parts[0]
            if not re.fullmatch(
                r"[A-Za-z0-9_-]{1,80}=[A-Za-z0-9_.~+/%=-]{1,2048}", pair
            ):
                raise ValueError("login_form_session_unavailable")
            for attribute in parts[1:]:
                name, _, value = attribute.partition("=")
                if name.lower() == "domain" or name.lower() == "path" and value != "/":
                    raise ValueError("login_form_session_unavailable")
            pairs.append(pair)
        if len({pair.partition("=")[0] for pair in pairs}) != len(pairs):
            raise ValueError("login_form_session_unavailable")
        cookie = "; ".join(pairs)
    parser = LoginFormParser()
    parser.feed(body.decode("utf-8"))
    parser.close()
    if len(parser.forms) != 1:
        raise ValueError("login_form_session_unavailable")
    action, fields = parser.forms[0]
    if type(action) is not str:
        raise ValueError("login_form_session_unavailable")
    destination = urlsplit(urljoin(config["origin"] + path, action))
    if (
        destination.scheme + "://" + destination.netloc != config["origin"]
        or destination.query
        or destination.fragment
        or destination.path != config["relative_url"]
        or tuple((kind, name) for kind, name, _ in fields)
        != tuple(tuple(item) for item in config["login_fields"])
    ):
        raise ValueError("login_form_session_unavailable")
    return cookie, fields, int(status[1])


def normalized_headers(values, *, https):
    nosniff = values.get("x-content-type-options")
    hsts = values.get("strict-transport-security")
    result = {
        "nosniff": "absent"
        if nosniff is None
        else "nosniff"
        if nosniff.lower() == "nosniff"
        else "other",
        "hsts": "absent" if hsts is None else "other",
        "hsts_max_age": None,
        "https": https,
        "complete": True,
    }
    if hsts is not None:
        seen = set()
        for directive in hsts.split(";"):
            directive = directive.strip()
            if not directive:
                continue
            match = re.fullmatch(
                r'([A-Za-z][A-Za-z0-9-]*)(?:\s*=\s*([A-Za-z0-9-]+|"[A-Za-z0-9-]*"))?',
                directive,
            )
            if match is None:
                raise ValueError
            name, value = match.groups()
            name = name.lower()
            if name in seen:
                raise ValueError
            seen.add(name)
            if name == "max-age":
                if value is None:
                    raise ValueError
                value = value.strip('"')
                if not value.isascii() or not value.isdecimal() or len(value) > 19:
                    raise ValueError
                age = int(value)
                if age > 2**63 - 1:
                    raise ValueError
                result.update(hsts="max_age", hsts_max_age=age)
    return result


def capture_login(stream, config, path, origin):
    if config.get("investigation") is not True or config.get("login") is not True:
        raise ValueError("invalid_login_operation")
    if config.get("authenticated") is True:
        raise ValueError("invalid_login_operation")
    with open("/login-body", "rb") as source:
        payload = source.read(4097)
    if not 1 <= len(payload) <= 4096 or any(
        char < 32 or char > 126 for char in payload
    ):
        raise ValueError("invalid_login_body")
    session_cookie, fields = "", None
    login_form_refresh = None
    if config.get("login_session_bound") is True:
        login_source_path = config.get("login_source_path")
        if type(login_source_path) is not str:
            raise ValueError("login_form_session_unavailable")
        with open("/attempt", "r+b", buffering=0) as marker:
            marker.write(b"1")
            os.fsync(marker.fileno())
        session_cookie, fields, refresh_status = _session_form(stream, config, origin)
        login_form_refresh = {
            "method": "GET",
            "request_path": urlsplit(login_source_path).path,
            "status_code": refresh_status,
            "cookie_sent": False,
            "authentication_sent": False,
        }
    try:
        submitted = dict(parse_qsl(payload.decode("ascii"), strict_parsing=True))
    except ValueError:
        raise ValueError("invalid_login_body") from None
    if fields is not None:
        values = []
        for kind, name, value in fields:
            if kind == "hidden":
                values.append((name, value))
            elif name in submitted:
                values.append((name, submitted[name]))
            else:
                raise ValueError("invalid_login_body")
        payload = urlencode(values).encode("ascii")
        stream.close()
        family = socket.AF_INET6 if ":" in config["connected_ip"] else socket.AF_INET
        connection = socket.socket(family, socket.SOCK_STREAM)
        connection.settimeout(config["seconds"])
        connection.connect((config["connected_ip"], config["port"]))
        if origin.scheme == "https":
            stream = ssl.create_default_context().wrap_socket(
                connection, server_hostname=origin.hostname
            )
        else:
            stream = connection
    request = (
        (
            f"POST {path} HTTP/1.1\r\nHost: {origin.netloc}\r\n"
            "Connection: close\r\nAccept: */*\r\nUser-Agent: BeeAgent-BS2\r\n"
            "Content-Type: application/x-www-form-urlencoded\r\n"
        )
        + (f"Cookie: {session_cookie}\r\n" if session_cookie else "")
        + (f"Content-Length: {len(payload)}\r\n\r\n")
    )
    request = request.encode("ascii") + payload
    with open("/attempt", "r+b", buffering=0) as marker:
        marker.write(b"2" if fields is not None else b"1")
        os.fsync(marker.fileno())
    try:
        stream.sendall(request)
        header = bytearray()
        while not header.endswith(b"\r\n\r\n"):
            char = stream.recv(1)
            if not char or len(header) >= 8192:
                raise ValueError("incomplete_response_header")
            header.extend(char)
        lines = header.decode("ascii").split("\r\n")
        status = re.fullmatch(r"HTTP/1\.[01] ([2-5][0-9]{2}) [\x20-\x7e]*", lines[0])
        if status is None:
            raise ValueError("invalid_response_status")
        status_code = int(status[1])
        cookies, locations, lengths = [], [], []
        for line in lines[1:-2]:
            key, sep, value = line.partition(":")
            if (
                not sep
                or not re.fullmatch(r"[A-Za-z0-9-]+", key)
                or any(ord(char) < 32 or ord(char) > 126 for char in value)
            ):
                raise ValueError("invalid_response_header")
            key = key.lower()
            if key == "set-cookie":
                cookies.append(value.strip())
            if key == "location":
                locations.append(value.strip())
            if key == "content-length":
                lengths.append(value.strip())
            if key in {"transfer-encoding", "content-encoding"}:
                raise ValueError("unsupported_response_encoding")
    finally:
        stream.close()
    if status_code not in {200, 302, 303}:
        result = {
            "origin": config["origin"],
            "connected_ip": config["connected_ip"],
            "port": config["port"],
            "method": "POST",
            "relative_url": path,
            "request_count": 1,
            "status_code": status_code,
            "redirect_location": None,
            "complete": True,
        }
        if login_form_refresh is not None:
            result["login_form_refresh"] = login_form_refresh
        return result
    if (
        len(cookies) != 1
        or len(locations) > 1
        or len(lengths) != 1
        or not lengths[0].isdecimal()
        or int(lengths[0]) > 1024
    ):
        raise ValueError("invalid_login_response")
    parts = [piece.strip() for piece in cookies[0].split(";")]
    pair = parts[0]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}=[A-Za-z0-9_.~+/%=-]{1,2048}", pair):
        raise ValueError("invalid_login_cookie")
    for attribute in parts[1:]:
        name, _, value = attribute.partition("=")
        if name.lower() == "domain" or name.lower() == "path" and value != "/":
            raise ValueError("invalid_login_cookie_scope")
    location = locations[0] if locations else None
    if location is not None and type(location) is not str:
        raise ValueError("redirect_refused")
    if location is not None and location.startswith(("http://", "https://")):
        parsed = urlsplit(location)
        if (
            parsed.scheme != origin.scheme
            or parsed.netloc != origin.netloc
            or parsed.fragment
        ):
            raise ValueError("redirect_refused")
        location = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
    if location is not None and (
        not location.startswith("/")
        or location.startswith("//")
        or len(location) > 512
        or any(
            char
            not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./?=&~-"
            for char in location
        )
        or "//" in urlsplit(location).path
        or any(part in {".", ".."} for part in urlsplit(location).path.split("/"))
    ):
        raise ValueError("redirect_refused")
    with open("/login-cookie", "wb") as destination:
        destination.write(pair.encode("ascii"))
        destination.flush()
        os.fsync(destination.fileno())
    result = {
        "origin": config["origin"],
        "connected_ip": config["connected_ip"],
        "port": config["port"],
        "method": "POST",
        "relative_url": path,
        "request_count": 1,
        "status_code": status_code,
        "redirect_location": location,
        "complete": True,
    }
    if login_form_refresh is not None:
        result["login_form_refresh"] = login_form_refresh
    return result


def capture(config):
    investigation = config.get("investigation", False)
    if type(investigation) is not bool:
        raise ValueError
    capture_cookie_presence = config.get("capture_cookie_presence", False)
    if type(capture_cookie_presence) is not bool:
        raise ValueError("invalid_capture_selection")
    exposure = config.get("git_exposure", False)
    if (
        type(exposure) is not bool
        or exposure
        and config.get("http_signals", False)
        or investigation
        and (exposure or config.get("http_signals", False))
    ):
        raise ValueError
    path = "/.git/HEAD" if exposure else "/"
    if investigation:
        path = config["relative_url"]
        if config.get("relative_url_private") is True:
            with open("/relative-url", "rb") as source:
                relative_url_bytes = source.read(513)
            try:
                path = relative_url_bytes.decode("ascii")
            except UnicodeDecodeError:
                raise ValueError from None
        if type(path) is not str:
            raise ValueError
        parsed = urlsplit(path)
        if (
            type(path) is not str
            or not 1 <= len(path) <= 512
            or not path.startswith("/")
            or "//" in parsed.path
            or re.search(r"[^A-Za-z0-9_./?=&~-]", path)
            or any(part in {".", ".."} for part in parsed.path.split("/"))
            or parsed.scheme
            or parsed.netloc
            or parsed.fragment
            or type(config["body_bytes_max"]) is not int
            or not 1024 <= config["body_bytes_max"] <= 73728
        ):
            raise ValueError
    origin_value = config.get("origin")
    if type(origin_value) is not str:
        raise ValueError
    origin = urlsplit(origin_value)
    family = socket.AF_INET6 if ":" in config["connected_ip"] else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as connection:
        connection.settimeout(config["seconds"])
        connection.connect((config["connected_ip"], config["port"]))
        if origin.scheme == "https":
            stream = ssl.create_default_context().wrap_socket(
                connection, server_hostname=origin.hostname
            )
        else:
            stream = connection
        try:
            if config.get("login") is True:
                return 0, capture_login(stream, config, path, origin)
            authentication = ""
            if config.get("authenticated") is True:
                if not investigation:
                    raise ValueError("invalid_authentication_context")
                with open("/authentication", "rb") as credential:
                    value = credential.read(4097)
                kind = config.get("authentication_kind", "bearer")
                if kind not in {"bearer", "cookie"}:
                    raise ValueError("invalid_authentication_context")
                if not 1 <= len(value) <= 4096 or any(
                    c < (32 if kind == "cookie" else 33) or c > 126 for c in value
                ):
                    raise ValueError("invalid_authentication_context")
                authentication = (
                    ("Cookie: " if kind == "cookie" else "Authorization: Bearer ")
                    + value.decode("ascii")
                    + "\r\n"
                )
            request = (
                f"GET {path} HTTP/1.1\r\nHost: {origin.netloc}\r\n"
                "Connection: close\r\nAccept: */*\r\nUser-Agent: BeeAgent-BS2\r\n"
                f"{authentication}\r\n"
            )
            if investigation:
                with open("/attempt", "r+b", buffering=0) as marker:
                    marker.write(b"1")
                    os.fsync(marker.fileno())
            stream.sendall(request.encode("ascii"))
            if investigation:
                result = read_investigation_response(
                    stream,
                    limit=config["body_bytes_max"],
                    general=config.get("general", False),
                )
                if capture_cookie_presence:
                    result["cookie_sent"] = (
                        bool(authentication)
                        and config.get("authentication_kind") == "cookie"
                    )
                    result["authentication_sent"] = bool(authentication)
                result.update(
                    origin=config["origin"],
                    connected_ip=config["connected_ip"],
                    port=config["port"],
                    method="GET",
                    relative_url=path,
                    request_count=1,
                )
                return 0, result
            header = bytearray()
            while not header.endswith(b"\r\n\r\n"):
                chunk = stream.recv(1)
                if not chunk or len(header) >= 8192:
                    raise ValueError
                header.extend(chunk)
            lines = header.decode("ascii").split("\r\n")
            match = re.fullmatch(r"HTTP/1\.[01] ([2-5][0-9]{2}) [\x20-\x7e]*", lines[0])
            if match is None:
                raise ValueError
            status = int(match[1])
            if 300 <= status <= 399:
                return 3, None
            marker = None
            headers = {}
            signals = config.get("http_signals", False)
            seen = set()
            for line in lines[1:-2]:
                name, separator, value = line.partition(":")
                if (
                    not separator
                    or re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+", name) is None
                    or any(ord(c) < 32 or ord(c) > 126 for c in value)
                ):
                    raise ValueError
                name = name.lower()
                if (
                    name in {"x-beescan-marker", "content-length", "transfer-encoding"}
                    or exposure
                    and name in {"content-type", "content-encoding"}
                    or signals
                    and name in {"x-content-type-options", "strict-transport-security"}
                ) and name in seen:
                    raise ValueError
                seen.add(name)
                if exposure and name in {
                    "content-length",
                    "transfer-encoding",
                    "content-encoding",
                    "content-type",
                }:
                    headers[name] = value.strip()
                if signals and name in {
                    "x-content-type-options",
                    "strict-transport-security",
                }:
                    if len(value) > 1024:
                        raise ValueError
                    headers[name] = value.strip()
                if name == "x-beescan-marker" and not exposure:
                    marker = value.strip()
                    if marker not in {"present", "absent"}:
                        raise ValueError
            result = {
                "origin": config["origin"],
                "connected_ip": config["connected_ip"],
                "port": config["port"],
                "method": "GET",
                "request_count": 1,
                "status_code": status,
                "marker_header": marker,
                "complete": True,
            }
            if exposure:
                if TYPE_CHECKING:
                    from beescan.domain import git_head_signature
                else:
                    import git_head_signature

                if "transfer-encoding" in headers or "content-encoding" in headers:
                    raise ValueError
                length = headers.get("content-length")
                if length is None:
                    raise ValueError
                if (
                    re.fullmatch(r"[0-9]{1,4}", length) is None
                    or int(length) > git_head_signature.MAX_HEAD_BYTES
                ):
                    raise ValueError
                length = int(length)
                body = bytearray()
                while True:
                    chunk = stream.recv(
                        git_head_signature.MAX_HEAD_BYTES + 1 - len(body)
                    )
                    if not chunk:
                        break
                    body.extend(chunk)
                    if len(body) > git_head_signature.MAX_HEAD_BYTES:
                        raise ValueError
                if len(body) != length:
                    raise ValueError
                signature = git_head_signature.git_head_signature(bytes(body))
                media = headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if status != 200 or media in {"text/html", "application/xhtml+xml"}:
                    signature = None
                del body
                result.pop("marker_header")
                result.update(path="/.git/HEAD", signature=signature)
            if signals:
                result["header_facts"] = normalized_headers(
                    headers, https=origin.scheme == "https"
                )
            return 0, result
        finally:
            stream.close()


def read_investigation_response(stream, *, limit, general=False):
    if type(general) is not bool:
        raise ValueError("invalid_response_limit")
    if type(limit) is not int or not 1 <= limit <= 73728:
        raise ValueError("invalid_response_limit")
    header = bytearray()
    while not header.endswith(b"\r\n\r\n"):
        chunk = stream.recv(1)
        if not chunk or len(header) >= 8192:
            raise ValueError("incomplete_response_header")
        header.extend(chunk)
    lines = header.decode("ascii").split("\r\n")
    match = re.fullmatch(r"HTTP/1\.[01] ([2-5][0-9]{2}) [\x20-\x7e]*", lines[0])
    if match is None:
        raise ValueError("invalid_response_status")
    status = int(match[1])
    headers = {}
    for line in lines[1:-2]:
        name, separator, value = line.partition(":")
        if (
            not separator
            or re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+", name) is None
            or any(ord(c) < 32 or ord(c) > 126 for c in value)
        ):
            raise ValueError("invalid_response_header")
        name = name.lower()
        if name in {
            "content-length",
            "content-type",
            "transfer-encoding",
            "content-encoding",
            "location",
        }:
            if name in headers:
                raise ValueError("duplicate_response_header")
            headers[name] = value.strip()
    redirect = status in {301, 302, 303, 307, 308}
    if 300 <= status < 400 and not redirect:
        raise ValueError("unsupported_redirect_status")
    if "transfer-encoding" in headers or "content-encoding" in headers:
        raise ValueError("unsupported_response_encoding")
    length = headers.get("content-length", "")
    if "content-length" not in headers:
        raise ValueError("response_length_missing")
    if not length.isdecimal():
        raise ValueError("invalid_response_length")
    normalized_length = length.lstrip("0") or "0"
    content_type = headers.get("content-type", "").lower()
    untyped_error = status == 500 and "content-type" not in headers
    empty_redirect_untyped = (
        redirect and "content-type" not in headers and normalized_length == "0"
    )
    media_pattern = (
        r"(?:text/html|text/plain|application/xhtml\+xml|text/xml|application/xml|application/json|application/javascript|text/javascript)"
        if general
        else r"(?:text/html|text/plain|application/xhtml\+xml)"
    )
    if (
        not empty_redirect_untyped
        and not untyped_error
        and re.fullmatch(
            media_pattern + r"(?:; *charset=(?:utf-8|us-ascii))?",
            content_type,
        )
        is None
    ):
        if general and not untyped_error and not redirect:
            return {
                "status_code": status,
                "skip_reason": "unsupported_response_type",
                "complete": True,
            }
        if (
            status == 404
            and content_type.split(";", 1)[0].strip() == "application/json"
            and not general
        ):
            raise ValueError("response_json_status_404")
        raise ValueError("unsupported_response_type")
    maximum = str(limit)
    if len(normalized_length) > len(maximum) or (
        len(normalized_length) == len(maximum) and normalized_length > maximum
    ):
        raise ResponseLengthExceeded(
            int(normalized_length) if len(normalized_length) <= 19 else limit + 1
        )
    expected_length = int(normalized_length)
    body = bytearray()
    while True:
        chunk = stream.recv(min(4096, limit + 1 - len(body)))
        if not chunk:
            break
        body.extend(chunk)
        if len(body) > limit:
            raise ValueError("response_body_limit")
    if len(body) != expected_length:
        raise ValueError("incomplete_response_body")
    text = body.decode("utf-8")
    if any(ord(c) < 32 and c not in "\r\n\t" or ord(c) == 127 for c in text):
        raise ValueError("invalid_response_body")
    if untyped_error:
        stripped = text.strip(" \r\n\t")
        if not stripped or any(not c.isprintable() and c not in "\r\n\t" for c in text):
            raise ValueError("unsupported_response_type")
        if re.match(
            r"(?:<!doctype html>\s*)?<html(?:\s[^<>]*)?>", stripped, re.IGNORECASE
        ) and stripped.lower().endswith("</html>"):
            content_type = "text/html"
        elif stripped[0].isalpha() and "<" not in text and ">" not in text:
            content_type = "text/plain"
        else:
            raise ValueError("unsupported_response_type")
    result = {
        "status_code": status,
        "content_type": content_type.split(";", 1)[0],
        "body": text,
        "complete": True,
    }
    if redirect:
        result["redirect_location"] = headers.get("location")
    return result


if __name__ == "__main__":
    try:
        sys.path.insert(0, "/")
        code, result = capture(json.loads(sys.argv[1]))
        if result is not None:
            print(json.dumps(result))
    except TimeoutError:
        code = 4
    except (OSError, ValueError, KeyError, TypeError, UnicodeError) as error:
        reason = str(error)
        if reason in RESPONSE_FAILURES:
            failure = {"failure_reason": reason}
            if isinstance(error, ResponseLengthExceeded):
                failure["content_length"] = error.content_length
            print(json.dumps(failure))
        code = 5
    sys.exit(code)
