import fcntl
import hashlib
import json
import os
import stat
import tempfile
import time
from pathlib import Path

from beeagent_module.integrations.beescan.capture_worker import (
    RESPONSE_FAILURES,
    ResponseLengthExceeded,
)
from beeagent_module.integrations.beescan.detection_policy import TEMPLATE_SHA256
from beeagent_module.integrations.beescan.http_runner import (
    _open_namespace,
    _provider_snapshot,
    bounded_process,
    validate_firewall,
)
from beeagent_module.integrations.beescan.probe import _unique_object


def read_regular(path, *, limit, dir_fd=None, owner_uid=None):
    descriptor = os.open(
        path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd
    )
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_mode & 0o022
            or info.st_size > limit
        ):
            raise PermissionError("invalid_asset")
        if owner_uid is not None and (
            info.st_uid != owner_uid
            or info.st_mode & 0o077
            or info.st_nlink != 1
            or not info.st_mode & 0o400
        ):
            raise PermissionError("invalid_owned_asset")
        data = stream.read(limit + 1)
        if owner_uid is not None and any(
            getattr(os.fstat(stream.fileno()), field) != getattr(info, field)
            for field in (
                "st_dev",
                "st_ino",
                "st_size",
                "st_mode",
                "st_uid",
                "st_gid",
                "st_nlink",
                "st_mtime_ns",
                "st_ctime_ns",
            )
        ):
            raise PermissionError("owned_asset_changed")
        if len(data) > limit:
            raise PermissionError("invalid_asset")
        return data


def snapshot_template(policy, directory):
    try:
        data = read_regular(policy.template_path, limit=4096)
    except OSError:
        raise PermissionError("template_integrity") from None
    if (
        hashlib.sha256(data).hexdigest() != TEMPLATE_SHA256
        or policy.template_sha256 != TEMPLATE_SHA256
    ):
        raise PermissionError("template_integrity")
    snapshot = directory / "template.yaml"
    snapshot.write_bytes(data)
    snapshot.chmod(0o444)
    return snapshot


def safe_response(capture):
    marker = capture["marker_header"]
    header = "" if marker is None else f"X-Beescan-Marker: {marker}\r\n"
    return f"HTTP/1.1 {capture['status_code']} Captured\r\n{header}X-Beescan-Completion: complete\r\nContent-Length: 0\r\n\r\n"


def parse_capture(raw, policy, *, http_signals=False):
    if type(http_signals) is not bool:
        raise ValueError("invalid_signal_selection")
    if type(raw) is not bytes or not 1 <= len(raw) <= 4096:
        raise ValueError("invalid_capture")
    try:
        data = json.loads(raw, object_pairs_hook=_unique_object)
        fields = {
            "origin",
            "connected_ip",
            "port",
            "method",
            "request_count",
            "status_code",
            "marker_header",
            "complete",
        }
        if http_signals:
            fields.add("header_facts")
        if type(data) is not dict or set(data) != fields:
            raise ValueError
        expected = {
            "origin": policy.origin,
            "connected_ip": policy.connected_ip,
            "port": policy.port,
            "method": "GET",
            "request_count": 1,
            "complete": True,
        }
        if any(
            type(data[key]) is not type(value) or data[key] != value
            for key, value in expected.items()
        ):
            raise ValueError
        if (
            type(data["status_code"]) is not int
            or not 200 <= data["status_code"] <= 599
            or 300 <= data["status_code"] <= 399
        ):
            raise ValueError
        if data["marker_header"] is not None and (
            type(data["marker_header"]) is not str
            or data["marker_header"] not in {"present", "absent"}
        ):
            raise ValueError
        if http_signals:
            facts = data["header_facts"]
            if type(facts) is not dict or set(facts) != {
                "nosniff",
                "hsts",
                "hsts_max_age",
                "https",
                "complete",
            }:
                raise ValueError
            if (
                type(facts["nosniff"]) is not str
                or facts["nosniff"] not in {"absent", "nosniff", "other"}
                or type(facts["hsts"]) is not str
                or facts["hsts"] not in {"absent", "max_age", "other"}
                or type(facts["https"]) is not bool
                or facts["https"] != policy.origin.startswith("https:")
                or facts["complete"] is not True
            ):
                raise ValueError
            age = facts["hsts_max_age"]
            if facts["hsts"] == "max_age":
                if type(age) is not int or not 0 <= age <= 2**63 - 1:
                    raise ValueError
            elif age is not None:
                raise ValueError
        return data
    except ValueError, TypeError, KeyError, RecursionError, UnicodeError:
        raise ValueError("invalid_capture") from None


def nuclei_arguments():
    return [
        "/provider",
        "-passive",
        "-u",
        "/input.txt",
        "-t",
        "/template.yaml",
        "-jsonl",
        "-silent",
        "-no-color",
        "-duc",
        "-ni",
        "-auth=false",
        "-no-stdin",
        "-omit-raw",
        "-omit-template",
        "-c",
        "1",
        "-bs",
        "1",
        "-retries",
        "0",
        "-dr",
        "-nh",
        "-dc",
    ]


def _sandbox(policy):
    command = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--cap-drop",
        "ALL",
        "--uid",
        "0",
        "--gid",
        "0",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "GOMEMLIMIT",
        f"{policy.memory_mb // 2}MiB",
        "--setenv",
        "GOMAXPROCS",
        "2",
        "--tmpfs",
        "/tmp",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--chdir",
        "/tmp",
    ]
    for source in ("PUBLIC", "GITHUB", "GITLAB", "AWS", "AZURE"):
        command += ["--setenv", f"DISABLE_NUCLEI_TEMPLATES_{source}_DOWNLOAD", "true"]
    return command


def run_detection_provider(
    policy,
    *,
    reauthorize,
    http_signals=False,
    git_exposure=False,
    investigation=None,
    on_attempt=None,
    deadline=None,
    authentication=None,
    allow_session_denied=False,
    authentication_kind="bearer",
    login_grant=None,
    on_login_status=None,
    use_active_session=True,
    capture_cookie_presence=False,
):
    if authentication_kind not in {"bearer", "cookie"}:
        raise ValueError("invalid_authentication_context")
    if login_grant is not None:
        from beeagent_module.integrations.beescan.login_bootstrap import LoginGrant

        if (
            not isinstance(login_grant, LoginGrant)
            or investigation is None
            or authentication is not None
            or http_signals
            or git_exposure
            or investigation.get("relative_url") != login_grant.action
        ):
            raise PermissionError("login_grant_required")
        if on_login_status is not None and not callable(on_login_status):
            raise ValueError("invalid_login_status_callback")
        login_grant.verify(policy)
    from beeagent_module.integrations.beescan.conversation import active_session

    session = active_session.get()
    if type(use_active_session) is not bool:
        raise ValueError("invalid_authentication_context")
    if use_active_session and session is not None and investigation is not None:
        if login_grant is not None:
            raise PermissionError("login_session_ambiguous")
        if authentication is not None:
            raise PermissionError("ambiguous_authentication_context")
        selected = session(policy)
        if selected is not None:
            authentication_kind, authentication = selected
    if authentication is not None and (
        investigation is None
        or type(authentication) is not str
        or not 1 <= len(authentication) <= 4096
        or any(
            ord(c) < (32 if authentication_kind == "cookie" else 33) or ord(c) > 126
            for c in authentication
        )
    ):
        raise ValueError("invalid_authentication_context")
    if (
        type(capture_cookie_presence) is not bool
        or type(git_exposure) is not bool
        or type(allow_session_denied) is not bool
        or (git_exposure and http_signals)
    ):
        raise ValueError("invalid_capture_selection")
    if investigation is not None and (
        git_exposure
        or http_signals
        or not callable(on_attempt)
        or type(investigation) is not dict
        or set(investigation) - {"general"} != {"relative_url", "body_bytes_max"}
        or "general" in investigation
        and investigation["general"] is not True
        or type(investigation["body_bytes_max"]) is not int
        or not 1024 <= investigation["body_bytes_max"] <= 73728
    ):
        raise ValueError("invalid_capture_selection")
    deadline = min(
        deadline if deadline is not None else float("inf"),
        time.monotonic() + policy.time_budget_seconds,
    )

    def run(argv, *, limit, pass_fds=(), stderr=False):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timeout")
        return bounded_process(
            ["/usr/bin/prlimit", "--nproc=4096", "--", *argv],
            seconds=remaining,
            limit=limit,
            memory_mb=policy.memory_mb,
            pass_fds=pass_fds,
            capture_stderr=stderr,
        )

    for executable in (
        "/usr/bin/nsenter",
        "/usr/bin/bwrap",
        "/usr/sbin/nft",
        "/usr/bin/prlimit",
        "/usr/bin/python3",
    ):
        try:
            info = Path(executable).stat()
        except OSError:
            raise PermissionError("isolation_unavailable") from None
        if (
            info.st_uid != 0
            or info.st_mode & 0o022
            or not os.access(executable, os.X_OK)
        ):
            raise PermissionError("isolation_unavailable")
    user_fd = _open_namespace(policy.user_namespace, 0x10000000, policy.operator_uid)
    net_fd = None
    auth_fd = None
    post_fd = None
    path_fd = None
    try:
        net_fd = _open_namespace(
            policy.network_namespace, 0x40000000, policy.operator_uid
        )
        owner_fd = fcntl.ioctl(net_fd, 0xB701)
        try:
            if os.fstat(owner_fd).st_ino != os.fstat(user_fd).st_ino:
                raise PermissionError("isolation_unavailable")
        finally:
            os.close(owner_fd)
        prefix = [
            "/usr/bin/nsenter",
            "--preserve-credentials",
            f"--user=/proc/self/fd/{user_fd}",
            f"--net=/proc/self/fd/{net_fd}",
            "--",
        ]
        descriptors = (user_fd, net_fd)
        code, rules = run(
            [*prefix, "/usr/sbin/nft", "-j", "list", "ruleset"],
            limit=65536,
            pass_fds=descriptors,
        )
        if code:
            raise PermissionError("egress_unverified")
        validate_firewall(rules, policy)
        with tempfile.TemporaryDirectory(prefix="bee-detect-") as temporary:
            directory = Path(temporary)
            offline: list[str] = []
            if not git_exposure and investigation is None:
                binary = _provider_snapshot(
                    policy, directory, limit_bytes=192 * 1024 * 1024
                )
                template = snapshot_template(policy, directory)
                offline = [
                    *_sandbox(policy),
                    "--ro-bind",
                    str(binary),
                    "/provider",
                    "--ro-bind",
                    str(template),
                    "/template.yaml",
                ]
                code, version = run(
                    [
                        *offline,
                        "--",
                        "/provider",
                        "-version",
                        "-duc",
                        "-auth=false",
                        "-no-color",
                    ],
                    limit=4096,
                    stderr=True,
                )
                if code:
                    raise PermissionError("isolation_unavailable")
                if b"Nuclei Engine Version: v3.11.1\n" not in version:
                    raise PermissionError("provider_version_unverified")
            worker = directory / "capture.py"
            worker.write_bytes(
                Path(__file__).with_name("capture_worker.py").read_bytes()
            )
            worker.chmod(0o444)
            capture_sandbox = _sandbox(policy)
            capture_sandbox += [
                "--share-net",
                "--ro-bind",
                "/usr",
                "/usr",
                "--ro-bind",
                "/lib",
                "/lib",
                "--ro-bind",
                "/lib64",
                "/lib64",
                "--ro-bind",
                str(worker),
                "/capture.py",
            ]
            if Path("/etc/ssl/certs").is_dir():
                capture_sandbox += ["--ro-bind", "/etc/ssl/certs", "/etc/ssl/certs"]
            marker = None
            if investigation is not None:
                marker = directory / "attempt"
                marker.write_bytes(b"0")
                marker.chmod(0o600)
                capture_sandbox += ["--bind", str(marker), "/attempt"]
            if authentication is not None:
                auth_fd = os.memfd_create(
                    "beescan-auth", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING
                )
                os.write(auth_fd, authentication.encode("ascii"))
                os.lseek(auth_fd, 0, os.SEEK_SET)
                fcntl.fcntl(
                    auth_fd,
                    fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_WRITE
                    | fcntl.F_SEAL_GROW
                    | fcntl.F_SEAL_SHRINK
                    | fcntl.F_SEAL_SEAL,
                )
                capture_sandbox += [
                    "--perms",
                    "0400",
                    "--ro-bind-data",
                    str(auth_fd),
                    "/authentication",
                ]
                descriptors += (auth_fd,)
            cookie_path = None
            if login_grant is not None:
                post_fd = os.memfd_create(
                    "beescan-login", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING
                )
                os.write(post_fd, login_grant.body)
                os.lseek(post_fd, 0, os.SEEK_SET)
                fcntl.fcntl(
                    post_fd,
                    fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_WRITE
                    | fcntl.F_SEAL_GROW
                    | fcntl.F_SEAL_SHRINK
                    | fcntl.F_SEAL_SEAL,
                )
                cookie_path = directory / "login-cookie"
                cookie_path.write_bytes(b"")
                cookie_path.chmod(0o600)
                capture_sandbox += [
                    "--perms",
                    "0400",
                    "--ro-bind-data",
                    str(post_fd),
                    "/login-body",
                    "--bind",
                    str(cookie_path),
                    "/login-cookie",
                ]
                descriptors += (post_fd,)
            if git_exposure:
                from beescan.domain import git_head_signature

                signature = directory / "git_head_signature.py"
                signature.write_bytes(
                    read_regular(git_head_signature.__file__, limit=8192)
                )
                signature.chmod(0o444)
                capture_sandbox += [
                    "--ro-bind",
                    str(signature),
                    "/git_head_signature.py",
                ]
            reauthorize()
            if login_grant is not None:
                login_grant.consume(policy)
            if use_active_session and session is not None and investigation is not None:
                session(policy)
            from beeagent_module.integrations.beescan.egress import checkpoint

            checkpoint(policy)
            config = {
                "origin": policy.origin,
                "connected_ip": policy.connected_ip,
                "port": policy.port,
                "seconds": max(0.001, deadline - time.monotonic()),
            }
            if http_signals:
                config["http_signals"] = True
            if git_exposure:
                config["git_exposure"] = True
            if investigation is not None:
                config.update(investigation=True, **investigation)
                if capture_cookie_presence:
                    config["capture_cookie_presence"] = True
                if "?" in investigation["relative_url"]:
                    path_fd = os.memfd_create(
                        "beescan-path", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING
                    )
                    os.write(path_fd, investigation["relative_url"].encode("ascii"))
                    os.lseek(path_fd, 0, os.SEEK_SET)
                    fcntl.fcntl(
                        path_fd,
                        fcntl.F_ADD_SEALS,
                        fcntl.F_SEAL_WRITE
                        | fcntl.F_SEAL_GROW
                        | fcntl.F_SEAL_SHRINK
                        | fcntl.F_SEAL_SEAL,
                    )
                    capture_sandbox += [
                        "--perms",
                        "0400",
                        "--ro-bind-data",
                        str(path_fd),
                        "/relative-url",
                    ]
                    descriptors += (path_fd,)
                    config["relative_url"] = "/"
                    config["relative_url_private"] = True
            if authentication is not None:
                config["authenticated"] = True
                config["authentication_kind"] = authentication_kind
            if login_grant is not None:
                config["login"] = True
                config["login_source_path"] = login_grant.source_path
                config["login_fields"] = login_grant.fields
                config["login_session_bound"] = login_grant.session_bound
            try:
                code, raw_capture = run(
                    [
                        *prefix,
                        *capture_sandbox,
                        "--",
                        "/usr/bin/python3",
                        "-I",
                        "-S",
                        "/capture.py",
                        json.dumps(config),
                    ],
                    limit=(investigation["body_bytes_max"] * 6 + 4096)
                    if investigation is not None
                    else 4096,
                    pass_fds=descriptors,
                )
            finally:
                if marker is not None:
                    attempt = None
                    try:
                        raw = read_regular(marker, limit=1, owner_uid=os.getuid())
                        if raw in {b"0", b"1", b"2"}:
                            attempt = int(raw)
                    except OSError:
                        pass
                    finally:
                        if not callable(on_attempt):
                            raise ValueError("invalid_capture_selection")
                        if attempt is not None:
                            for _ in range(attempt):
                                on_attempt(True)
                    if attempt is None:
                        raise ValueError("request_count_unverified")
            if code == 3:
                raise PermissionError("redirect_refused")
            if code == 4:
                raise TimeoutError("timeout")
            if code:
                if investigation is not None and code == 5:
                    try:
                        failure = json.loads(
                            raw_capture, object_pairs_hook=_unique_object
                        )
                    except ValueError, UnicodeError:
                        failure = None
                    if (
                        type(failure) is dict
                        and set(failure) == {"failure_reason"}
                        and type(failure["failure_reason"]) is str
                        and failure["failure_reason"] in RESPONSE_FAILURES
                    ):
                        raise ValueError(failure["failure_reason"])
                    if (
                        type(failure) is dict
                        and set(failure) == {"failure_reason", "content_length"}
                        and failure["failure_reason"] == "response_length_exceeds_limit"
                        and type(failure["content_length"]) is int
                        and 0 <= failure["content_length"] <= 999999
                    ):
                        raise ResponseLengthExceeded(failure["content_length"])
                raise ValueError("capture_failed")
            if authentication is not None and investigation is not None:
                response = json.loads(raw_capture, object_pairs_hook=_unique_object)
                if (
                    response.get("status_code") in {401, 403}
                    and not allow_session_denied
                ):
                    raise PermissionError("target_session_refused")
                disclosed = [authentication]
                if authentication_kind == "cookie":
                    disclosed.extend(
                        pair.partition("=")[2].strip()
                        for pair in authentication.split(";")
                    )
                if any(
                    value and value in response.get("body", "") for value in disclosed
                ):
                    raise PermissionError("target_session_disclosed")
            if login_grant is not None:
                if cookie_path is None:
                    raise PermissionError("login_capture_invalid")
                response = json.loads(raw_capture, object_pairs_hook=_unique_object)
                if (
                    response.get("method") != "POST"
                    or response.get("relative_url") != login_grant.action
                    or response.get("request_count") != 1
                    or response.get("origin") != policy.origin
                    or response.get("connected_ip") != policy.connected_ip
                ):
                    raise PermissionError("login_capture_invalid")
                status = response.get("status_code")
                if type(status) is not int or not 100 <= status <= 599:
                    raise PermissionError("login_capture_invalid")
                if on_login_status is not None:
                    on_login_status(status)
                cookie = read_regular(
                    cookie_path, limit=4096, owner_uid=os.getuid()
                ).decode("ascii")
                if not cookie or "\r" in cookie or "\n" in cookie:
                    raise PermissionError("login_cookie_invalid")
                return raw_capture, cookie
            if git_exposure or investigation is not None:
                return raw_capture
            capture = parse_capture(raw_capture, policy, http_signals=http_signals)
            input_file = directory / "input.txt"
            input_file.write_text(safe_response(capture), encoding="ascii")
            input_file.chmod(0o444)
            reauthorize()
            checkpoint(policy)
            code, output = run(
                [
                    *offline,
                    "--ro-bind",
                    str(input_file),
                    "/input.txt",
                    "--",
                    *nuclei_arguments(),
                ],
                limit=policy.output_bytes,
            )
            if code:
                raise ValueError("provider_failed")
            return output, capture
    finally:
        if path_fd is not None:
            os.close(path_fd)
        if post_fd is not None:
            os.close(post_fd)
        if auth_fd is not None:
            os.close(auth_fd)
        try:
            if net_fd is not None:
                os.close(net_fd)
        finally:
            os.close(user_fd)
