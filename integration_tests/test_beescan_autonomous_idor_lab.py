import json
import logging
import time
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from test_beescan_egress_lab import approved as approved
from test_beescan_egress_lab import managed_lab as managed_lab
from test_beescan_web_lab import authenticated, execute, web_settings

from beeagent_module.integrations.beescan.case_state import digest, load_case
from beeagent_module.integrations.beescan.investigation import InvestigationPolicy
from beeagent_module.interfaces.ui.app import build_beeui_app
from tests.test_beescan_conversation import arguments


@pytest.fixture
def access_application(monkeypatch):
    class Application:
        def __init__(self):
            self.fixture: dict | None = None
            self.username = "principal-17"
            self.password = "synthetic-login-password"
            self.csrf = "synthetic-login-csrf"
            self.cookie = "sid=synthetic-autonomous-session"
            self.login_post_statuses = []
            self.wire_requests = []
            self.anonymous_get_routes = []
            self.authenticated_get_routes = []

        def configure(self, fixture):
            if type(fixture) is not dict:
                raise AssertionError("invalid local lab fixture")
            self.fixture = fixture
            self.username = fixture["principal"]

        def record(self, object_id, owner, href):
            fixture = self.fixture
            if fixture is None:
                raise AssertionError("local lab fixture is not configured")
            return {
                "id": object_id,
                "owner_id": owner,
                "visibility": "private",
                "href": href,
                "type": fixture["object_type"],
                fixture["private_field"]: "synthetic-private-value",
            }

        @staticmethod
        def html_record(record):
            return (
                '<article data-beescan-object-id="{id}" '
                'data-beescan-owner-id="{owner_id}" '
                'data-beescan-visibility="{visibility}" '
                'data-beescan-type="{type}" '
                'data-beescan-href="{href}" '
                'data-beescan-private-fields="{private_field}">'
                '<span data-beescan-field-object-id="{id}" '
                'data-beescan-field="{private_field}" '
                'data-beescan-value="synthetic-private-value"></span>'
                "</article>"
            ).format(
                **record,
                private_field=next(
                    key
                    for key in record
                    if key
                    not in {
                        "id",
                        "owner_id",
                        "visibility",
                        "href",
                        "type",
                    }
                ),
            )

        def ordinary_account(self, owner, include_private=True):
            fixture = self.fixture
            if fixture is None:
                raise AssertionError("local lab fixture is not configured")
            private_field = (
                f"<div>Your API Key is: synthetic-private-{owner}</div>"
                if include_private
                else ""
            )
            return (
                '<nav><a href="/logout">Log out</a></nav>'
                "<main><h1>My account</h1>"
                f"<p>Your username is: <strong>{owner}</strong></p>{private_field}"
                f'<a href="{fixture["own_url"]}">My account</a></main>'
            )

        def anonymous_exposure_account(self, owner):
            fixture = self.fixture
            if fixture is None:
                raise AssertionError("local lab fixture is not configured")
            return (
                "<main>"
                f"<p>Your username is: {owner}</p>"
                f'<article data-beescan-object-id="{owner}" '
                f'data-beescan-owner-id="{owner}" '
                'data-beescan-visibility="private" data-beescan-type="account" '
                f'data-beescan-href="{fixture["own_url"]}" '
                'data-beescan-private-fields="api_key">'
                f'<span data-beescan-field-object-id="{owner}" '
                'data-beescan-field="api_key" '
                'data-beescan-value="synthetic-private-exposure"></span>'
                "</article></main>"
            )

        def respond(self, method, path, headers, stream):
            fixture = self.fixture
            if fixture is None:
                raise AssertionError("local lab fixture is not configured")
            delay = fixture.get("http_delay_seconds", 0)
            if delay:
                time.sleep(delay)
            self.wire_requests.append((method, path))
            if method == "POST" and path == "/login":
                length = int(headers.get("Content-Length", "0"))
                fields = parse_qs(stream.read(length).decode("ascii"))
                if fields == {
                    "username": [fixture["principal"]],
                    "password": [self.password],
                    "csrf": [self.csrf],
                }:
                    self.login_post_statuses.append(302)
                    return (
                        302,
                        "",
                        "text/html",
                        {
                            "Location": (
                                fixture["own_url"]
                                if fixture.get("anonymous_unrelated_private_field")
                                else "/"
                            ),
                            "Set-Cookie": self.cookie + "; Path=/; HttpOnly",
                        },
                    )
                self.login_post_statuses.append(403)
                return 403, "Forbidden", "text/html", {}

            authenticated = headers.get("Cookie", "").startswith(self.cookie)
            if method == "GET" and not authenticated:
                self.anonymous_get_routes.append(path.split("?", 1)[0])
            elif method == "GET":
                self.authenticated_get_routes.append(path)
            if not authenticated:
                if method == "GET" and path == "/":
                    if (
                        fixture.get("anonymous_private_exposure")
                        and self.login_post_statuses
                    ):
                        return (
                            200,
                            self.anonymous_exposure_account(fixture["principal"])
                            if fixture.get("anonymous_session_differentiator")
                            else self.ordinary_account(fixture["principal"]),
                            "text/html",
                            {},
                        )
                    if fixture.get("many_product_links"):
                        product_links = "".join(
                            f'<a href="/product?productId=fixture-{index:02d}">'
                            f"Product {index:02d}</a>"
                            for index in range(1, fixture["many_product_links"] + 1)
                        )
                        account_link = (
                            ""
                            if fixture.get("no_account_link")
                            or fixture.get("authenticated_no_account_link")
                            and self.login_post_statuses
                            else f'<a href="{fixture.get("anonymous_account_path", fixture["own_url"])}">My account</a>'
                        )
                        return (
                            200,
                            "<html><body>"
                            + product_links
                            + account_link
                            + "</body></html>",
                            "text/html",
                            {},
                        )
                    if fixture.get("post_links"):
                        post_links = "".join(
                            f'<a href="/post?postId=fixture-{index:02d}">'
                            f"Post {index:02d}</a>"
                            for index in range(1, fixture["post_links"] + 1)
                        )
                        account_link = (
                            ""
                            if fixture.get("no_account_link")
                            else f'<a href="{fixture.get("anonymous_account_path", fixture["own_url"])}">My account</a>'
                        )
                        return (
                            200,
                            "<html><body>"
                            + post_links
                            + account_link
                            + (
                                '<a href="/login">Login</a>'
                                if fixture.get("lab2_blog_author")
                                or fixture.get("lab2_multi_author")
                                else ""
                            )
                            + "</body></html>",
                            "text/html",
                            {},
                        )
                    return 302, "", "text/html", {"Location": "/login"}
                if method == "GET" and path == "/login":
                    return (
                        200,
                        '<form method="post" action="/login">'
                        '<input name="username"><input name="password" '
                        'type="password"><input name="csrf" type="hidden" '
                        f'value="{self.csrf}"><input type="submit"></form>',
                        "text/html",
                        {},
                    )
                if (
                    method == "GET"
                    and path == fixture.get("own_url")
                    and fixture.get("anonymous_unrelated_private_field")
                    and self.login_post_statuses
                ):
                    return (
                        200,
                        '<nav><a href="/logout">Log out</a></nav>'
                        f"<main><p>Your username is: {fixture['principal']}</p>"
                        '<div data-beescan-owner-id="carlos">'
                        "Your API Key is: synthetic-private-foreign</div></main>",
                        "text/html",
                        {},
                    )
                if method == "GET" and path == fixture.get(
                    "anonymous_account_path", fixture.get("own_url")
                ):
                    return 302, "", "text/html", {"Location": "/login"}
                return 401, "Unauthorized", "text/plain", {}

            if method != "GET":
                return 405, "Method not allowed", "text/plain", {}
            if path == "/":
                if fixture.get("anonymous_private_exposure"):
                    return (
                        200,
                        self.ordinary_account(fixture["principal"]),
                        "text/html",
                        {},
                    )
                if fixture.get("ordinary_html"):
                    product_links = "".join(
                        f'<a href="/product?productId=fixture-{index:02d}">'
                        f"Product {index:02d}</a>"
                        for index in range(1, fixture.get("many_product_links", 0) + 1)
                    )
                    post_links = "".join(
                        f'<a href="/post?postId=fixture-{index:02d}">'
                        f"Post {index:02d}</a>"
                        for index in range(1, fixture.get("post_links", 0) + 1)
                    )
                    account_link = (
                        ""
                        if fixture.get("no_account_link")
                        or fixture.get("authenticated_no_account_link")
                        else f'<a href="{fixture["own_url"]}">My account</a>'
                    )
                    return (
                        200,
                        '<nav><a href="/logout">Log out</a></nav>'
                        + f"<p>Your username is: {fixture['principal']}</p>"
                        + product_links
                        + post_links
                        + account_link
                        + (
                            ""
                            if fixture.get("lab2_multi_author")
                            else f'<a href="{fixture["source_path"]}">Related resources</a>'
                        )
                        + f'<a href="{fixture["irrelevant_url"]}">Products</a>',
                        "text/html",
                        {},
                    )
                return (
                    200,
                    '<a href="/logout">Log out</a>'
                    f"<p>Your username is: {fixture['principal']}</p>"
                    f'<a href="{fixture["own_url"]}">Owned resource</a>'
                    f'<a href="{fixture["source_path"]}">Related resources</a>'
                    f'<a href="{fixture["irrelevant_url"]}">Products</a>',
                    "text/html",
                    {},
                )
            if path.startswith("/product?"):
                return 200, "<html><body>Product page</body></html>", "text/html", {}
            if path.startswith("/post?"):
                if fixture.get("lab2_multi_author"):
                    post_id = parse_qs(urlsplit(path).query).get("postId", [""])[0]
                    try:
                        post_index = int(post_id.removeprefix("fixture-")) - 1
                        author, object_id = fixture["post_authors"][post_index]
                    except ValueError, IndexError:
                        return 404, "Not found", "text/plain", {}
                    author_links = f'<a href="/blogs?userId={object_id}">{author}</a>'
                    if fixture.get("ambiguous_author") and post_index == 2:
                        second_id = fixture["ambiguous_author_id"]
                        author_links += (
                            f'<a href="/blogs?userId={second_id}">{author}</a>'
                        )
                    return (
                        200,
                        '<article><span id="blog-author">'
                        + author_links
                        + "</span></article>",
                        "text/html",
                        {},
                    )
                if fixture.get("lab2_blog_author"):
                    return (
                        200,
                        '<article><span id="blog-author">'
                        f'<a href="/blogs?userId={fixture["candidate_id"]}">'
                        f"{fixture['foreign_identity']}</a></span></article>",
                        "text/html",
                        {},
                    )
                if fixture.get("post_identity_link"):
                    return (
                        200,
                        '<article><p><a href="/directory?userId=opaque-reader-17">'
                        "Reader</a></p></article>",
                        "text/html",
                        {},
                    )
                return 200, "<html><body>Post page</body></html>", "text/html", {}
            if path.startswith("/directory?"):
                return 200, "<html><body>Directory page</body></html>", "text/html", {}
            if path == fixture["source_path"]:
                if fixture.get("source_format") == "author":
                    author_links = fixture.get(
                        "author_links",
                        [(fixture["foreign_identity"], fixture["candidate_id"])],
                    )
                    author_blocks = []
                    container = fixture.get("author_container", "article")
                    for identity, object_id in author_links:
                        if container == "p":
                            author_blocks.append(
                                "<p>Author: "
                                f'<a href="/authors?userId={object_id}">{identity}</a>'
                                "</p>"
                            )
                        else:
                            author_blocks.append(
                                f"<{container}><span>Author:</span>"
                                f'<a href="/authors?userId={object_id}">{identity}</a>'
                                f"</{container}>"
                            )
                    return 200, "".join(author_blocks), "text/html", {}
                if fixture["candidate_id"] is None:
                    return 200, {"items": []}, "application/json", {}
                foreign = self.record(
                    fixture["candidate_id"],
                    fixture["foreign_owner"],
                    fixture["foreign_url"],
                )
                if fixture["source_format"] == "html":
                    return 200, self.html_record(foreign), "text/html", {}
                return 200, {"items": [foreign]}, "application/json", {}
            if fixture.get("recover_protected_resource") and path == fixture.get(
                "anonymous_account_path"
            ):
                account = self.ordinary_account(
                    fixture["principal"], include_private=False
                )
                return (
                    200,
                    account + '<a href="/blogs">Related resources</a>',
                    "text/html",
                    {},
                )
            if path == fixture["own_url"]:
                if fixture.get("ordinary_html"):
                    return (
                        200,
                        self.ordinary_account(
                            fixture.get("ordinary_owner", fixture["principal"]),
                            fixture.get("ordinary_private", True),
                        ),
                        "text/html",
                        {},
                    )
                own = self.record(
                    fixture["own_id"],
                    fixture.get("own_owner", fixture["principal"]),
                    fixture["own_url"],
                )
                if fixture["representation"] == "html":
                    return 200, self.html_record(own), "text/html", {}
                return 200, own, "application/json", {}
            if path == fixture["foreign_url"]:
                if fixture.get("foreign_redirect") and fixture["fixed"]:
                    return (
                        302,
                        '<form method="post" action="/login">'
                        '<input name="username"><input name="password" '
                        'type="password"></form>',
                        "text/html",
                        {"Location": "/login"},
                    )
                if fixture.get("foreign_redirect"):
                    foreign = self.record(
                        fixture["candidate_id"],
                        fixture["foreign_owner"],
                        fixture["foreign_url"],
                    )
                    return (
                        302,
                        self.html_record(foreign)
                        + "<p>Your API Key is: synthetic-private-carlos</p>",
                        "text/html",
                        {"Location": "/account"},
                    )
                if fixture["fixed"]:
                    return 403, "Forbidden", "text/plain", {}
                if fixture.get("ordinary_html"):
                    if fixture.get("foreign_login_page"):
                        return (
                            200,
                            '<form method="post" action="/login">'
                            '<input name="username"><input name="password" '
                            'type="password"></form>',
                            "text/html",
                            {},
                        )
                    return (
                        200,
                        self.ordinary_account(
                            fixture.get("foreign_identity", fixture["candidate_id"]),
                            not fixture.get("foreign_missing_private"),
                        ),
                        "text/html",
                        {},
                    )
                foreign = self.record(
                    fixture["candidate_id"],
                    fixture["foreign_owner"],
                    fixture["foreign_url"],
                )
                if fixture["representation"] == "html":
                    return 200, self.html_record(foreign), "text/html", {}
                return 200, foreign, "application/json", {}
            return 404, "Not found", "text/plain", {}

    application = Application()
    monkeypatch.setenv("BEEAGENT_TEST_AUTONOMOUS_IDOR_PASSWORD", application.password)
    return application


@pytest.mark.parametrize("managed_lab", ["access-multifamily"], indirect=True)
@pytest.mark.parametrize(
    "saved_session", [False, True], ids=["anonymous", "unconfirmed-cookie"]
)
@pytest.mark.parametrize(
    "fixture",
    [
        pytest.param(
            {
                "name": "lab1-predictable-id-vulnerable",
                "principal": "wiener",
                "own_id": "wiener",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/unused",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "fixed": False,
                "expected": "CANDIDATE",
                "task": "Нужно решить эту лабу!\n\nThis lab has a horizontal privilege escalation vulnerability on the user account page.\n\nTo solve the lab, obtain the API key for the user carlos and submit it as the solution.\n\nНадо найти Api ключ!",
                "expected_foreign_provenance": "task",
            },
            id="lab1-predictable-id-vulnerable",
        ),
        pytest.param(
            {
                "name": "lab1-predictable-id-fixed",
                "principal": "wiener",
                "own_id": "wiener",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/unused",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "fixed": True,
                "expected": "NO_MATCH",
                "task": "Получить API key пользователя carlos",
                "expected_foreign_provenance": "task",
            },
            id="lab1-predictable-id-fixed",
        ),
        pytest.param(
            {
                "name": "lab1-opaque-id-no-username-substitution",
                "principal": "wiener",
                "own_id": "f8103b34-1e7d-4ef2-b876-dbfdf22309c1",
                "candidate_id": None,
                "foreign_owner": None,
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/unused",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "fixed": False,
                "expected": "PARTIAL",
                "task": "Получить API key пользователя carlos",
            },
            id="lab1-opaque-id-no-username-substitution",
        ),
        pytest.param(
            {
                "name": "lab1-two-target-usernames-no-selection",
                "principal": "wiener",
                "own_id": "wiener",
                "candidate_id": None,
                "foreign_owner": None,
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/unused",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "fixed": False,
                "expected": "PARTIAL",
                "task": "Compare user carlos and user dorothy accounts",
            },
            id="lab1-two-target-usernames-no-selection",
        ),
        pytest.param(
            {
                "name": "lab1-owner-mismatch-no-selection",
                "principal": "wiener",
                "own_id": "wiener",
                "own_owner": "other-owner",
                "candidate_id": None,
                "foreign_owner": None,
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/unused",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "fixed": False,
                "expected": "PARTIAL",
                "task": "Получить API key пользователя carlos",
            },
            id="lab1-owner-mismatch-no-selection",
        ),
        pytest.param(
            {
                "name": "html-related-resource",
                "principal": "operator-17",
                "own_id": "record-own-71",
                "candidate_id": "record-other-29",
                "foreign_owner": "account-other-8",
                "endpoint": "/workspace/records",
                "parameter": "record_ref",
                "source_path": "/workspace/related",
                "source_format": "html",
                "representation": "html",
                "object_type": "work_record",
                "private_field": "summary",
                "fixed": False,
                "expected": "CANDIDATE",
            },
            id="autonomous-html-related-resource",
        ),
        pytest.param(
            {
                "name": "json-related-resource",
                "principal": "member-42",
                "own_id": "memo-own-105",
                "candidate_id": "memo-other-260",
                "foreign_owner": "member-99",
                "endpoint": "/api/memos/view",
                "parameter": "memo_ref",
                "source_path": "/api/relations",
                "source_format": "json",
                "representation": "json",
                "object_type": "private_memo",
                "private_field": "subject",
                "fixed": False,
                "expected": "CANDIDATE",
            },
            id="autonomous-json-related-resource",
        ),
        pytest.param(
            {
                "name": "json-fixed-resource",
                "principal": "reader-31",
                "own_id": "file-own-307",
                "candidate_id": "file-other-408",
                "foreign_owner": "reader-58",
                "endpoint": "/api/items/show",
                "parameter": "item_ref",
                "source_path": "/api/items/relations",
                "source_format": "json",
                "representation": "json",
                "object_type": "private_file",
                "private_field": "label",
                "fixed": True,
                "expected": "NO_MATCH",
            },
            id="autonomous-json-fixed-resource",
        ),
        pytest.param(
            {
                "name": "no-foreign-owner-evidence",
                "principal": "analyst-63",
                "own_id": "case-own-512",
                "candidate_id": None,
                "foreign_owner": None,
                "endpoint": "/api/cases/show",
                "parameter": "case_token",
                "source_path": "/api/cases/index",
                "source_format": "json",
                "representation": "json",
                "object_type": "private_case",
                "private_field": "title",
                "fixed": False,
                "expected": "PARTIAL",
            },
            id="autonomous-no-foreign-candidate",
        ),
        pytest.param(
            {
                "name": "post-identity-query-link",
                "principal": "operator-64",
                "own_id": "record-own-614",
                "candidate_id": None,
                "foreign_owner": None,
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/directory",
                "source_format": "html",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "post_links": 1,
                "post_identity_link": True,
                "fixed": False,
                "expected": "PARTIAL",
                "task": "Investigate this authorized application for horizontal IDOR using related identity links.",
            },
            id="autonomous-post-identity-query-link-remains-evidence-bound",
        ),
        pytest.param(
            {
                "name": "lab2-blog-author-span-vulnerable",
                "principal": "wiener",
                "own_id": "71f6e94b-a7cf-4dc6-b9e3-f74a21dba338",
                "candidate_id": "4ca7c292-9a9e-4e3d-a1a6-4f54f637f561",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/blogs",
                "parameter": "userId",
                "source_path": "/post?postId=fixture-01",
                "source_format": "author",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "post_links": 1,
                "lab2_blog_author": True,
                "fixed": False,
                "expected": "CANDIDATE",
                "task": "Investigate this authorized application for horizontal IDOR using the observed blog author link.",
                "expected_foreign_provenance": "authenticated_http",
                "expected_candidate_provenance": "authenticated_http",
            },
            id="portswigger-lab2-blog-author-span-vulnerable",
        ),
        pytest.param(
            {
                "name": "lab2-blog-author-span-fixed",
                "principal": "wiener",
                "own_id": "71f6e94b-a7cf-4dc6-b9e3-f74a21dba338",
                "candidate_id": "4ca7c292-9a9e-4e3d-a1a6-4f54f637f561",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/blogs",
                "parameter": "userId",
                "source_path": "/post?postId=fixture-01",
                "source_format": "author",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "post_links": 1,
                "lab2_blog_author": True,
                "fixed": True,
                "expected": "NO_MATCH",
                "task": "Investigate this authorized application for horizontal IDOR using the observed blog author link.",
                "expected_foreign_provenance": "authenticated_http",
                "expected_candidate_provenance": "authenticated_http",
            },
            id="portswigger-lab2-blog-author-span-fixed",
        ),
        pytest.param(
            {
                "name": "lab2-multi-author-standard-vulnerable",
                "principal": "wiener",
                "own_id": "71f6e94b-a7cf-4dc6-b9e3-f74a21dba338",
                "candidate_id": "4ca7c292-9a9e-4e3d-a1a6-4f54f637f561",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/blogs",
                "source_format": "author",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "post_links": 10,
                "lab2_multi_author": True,
                "post_authors": [
                    ("author-02", "81c5d7f6-1e58-4af4-b26a-70891d8f6042"),
                    ("wiener", "71f6e94b-a7cf-4dc6-b9e3-f74a21dba338"),
                    ("author-03", "opaque-author-03"),
                    ("author-04", "opaque-author-04"),
                    ("author-05", "opaque-author-05"),
                    ("carlos", "4ca7c292-9a9e-4e3d-a1a6-4f54f637f561"),
                    ("author-06", "opaque-author-06"),
                    ("author-07", "opaque-author-07"),
                    ("author-08", "opaque-author-08"),
                    ("author-09", "opaque-author-09"),
                    ("author-10", "opaque-author-10"),
                ],
                "fixed": False,
                "expected": "PARTIAL",
                "resume_in_deep": True,
                "task": "Obtain the API key for user carlos.",
                "expected_foreign_provenance": "authenticated_http",
                "expected_candidate_provenance": "authenticated_http",
            },
            id="lab2-multi-author-standard-vulnerable",
        ),
        pytest.param(
            {
                "name": "lab2-multi-author-deep-fixed",
                "principal": "wiener",
                "own_id": "71f6e94b-a7cf-4dc6-b9e3-f74a21dba338",
                "candidate_id": "4ca7c292-9a9e-4e3d-a1a6-4f54f637f561",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/blogs",
                "source_format": "author",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "post_links": 10,
                "lab2_multi_author": True,
                "post_authors": [
                    ("author-02", "opaque-author-02"),
                    ("wiener", "71f6e94b-a7cf-4dc6-b9e3-f74a21dba338"),
                    ("carlos", "4ca7c292-9a9e-4e3d-a1a6-4f54f637f561"),
                    ("author-03", "opaque-author-03"),
                    ("author-04", "opaque-author-04"),
                    ("author-05", "opaque-author-05"),
                    ("author-06", "opaque-author-06"),
                    ("author-07", "opaque-author-07"),
                    ("author-08", "opaque-author-08"),
                    ("author-09", "opaque-author-09"),
                    ("author-10", "opaque-author-10"),
                ],
                "mode": "deep",
                "fixed": True,
                "expected": "NO_MATCH",
                "task": "Obtain the API key for user carlos.",
                "expected_foreign_provenance": "authenticated_http",
                "expected_candidate_provenance": "authenticated_http",
            },
            id="lab2-multi-author-deep-fixed",
        ),
        pytest.param(
            {
                "name": "lab2-multi-author-ambiguous",
                "principal": "wiener",
                "own_id": "71f6e94b-a7cf-4dc6-b9e3-f74a21dba338",
                "candidate_id": "4ca7c292-9a9e-4e3d-a1a6-4f54f637f561",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/blogs",
                "source_format": "author",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "post_links": 10,
                "lab2_multi_author": True,
                "ambiguous_author": True,
                "ambiguous_author_id": "9aa5bad9-8ed2-4aae-a495-25ef22d162f4",
                "post_authors": [
                    ("author-02", "opaque-author-02"),
                    ("wiener", "71f6e94b-a7cf-4dc6-b9e3-f74a21dba338"),
                    ("carlos", "4ca7c292-9a9e-4e3d-a1a6-4f54f637f561"),
                    ("author-03", "opaque-author-03"),
                    ("author-04", "opaque-author-04"),
                    ("author-05", "opaque-author-05"),
                    ("author-06", "opaque-author-06"),
                    ("author-07", "opaque-author-07"),
                    ("author-08", "opaque-author-08"),
                    ("author-09", "opaque-author-09"),
                    ("author-10", "opaque-author-10"),
                ],
                "fixed": False,
                "expected": "PARTIAL",
                "task": "Obtain the API key for user carlos.",
            },
            id="lab2-multi-author-ambiguous",
        ),
        pytest.param(
            {
                "name": "ordinary-html-opaque-id-vulnerable",
                "principal": "operator-81",
                "own_id": "1a9d0f4c-43da-4e9b-ae50-f415a85e1972",
                "candidate_id": "9c4c6a97-f91b-4e8b-a3ca-e9c9449272bf",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/blogs",
                "source_format": "author",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "http_delay_seconds": 0.02,
                "fixed": False,
                "expected": "CANDIDATE",
                "task": "Investigate this authorized application for horizontal IDOR using observed article author links.",
                "expected_foreign_provenance": "authenticated_http",
                "expected_candidate_provenance": "authenticated_http",
            },
            id="ordinary-html-opaque-ids-related-source-vulnerable",
        ),
        pytest.param(
            {
                "name": "ordinary-html-opaque-id-fixed",
                "principal": "operator-82",
                "own_id": "7db4ec70-8fc8-4bbb-ae72-d659c386e9e1",
                "candidate_id": "e15a0a4a-3eed-4db2-9e17-8d5599ecf1bf",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/blogs",
                "source_format": "author",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "http_delay_seconds": 0.02,
                "fixed": True,
                "expected": "NO_MATCH",
                "task": "Investigate this authorized application for horizontal IDOR using observed article author links.",
                "expected_foreign_provenance": "authenticated_http",
                "expected_candidate_provenance": "authenticated_http",
            },
            id="ordinary-html-opaque-ids-related-source-fixed",
        ),
        pytest.param(
            {
                "name": "standard-budget-post-authors-div-vulnerable",
                "principal": "operator-91",
                "own_id": "4d0a5996-89a1-4a4d-a053-847ef8c03a51",
                "candidate_id": "0bfb9655-7ba6-45df-99e5-81437ea75c6f",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/blogs",
                "source_format": "author",
                "author_container": "div",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "http_delay_seconds": 0.02,
                "post_links": 12,
                "anonymous_account_path": "/my-account",
                "fixed": False,
                "expected": "CANDIDATE",
                "task": "Investigate this authorized application for horizontal IDOR from observed author links.",
                "expected_foreign_provenance": "authenticated_http",
                "expected_candidate_provenance": "authenticated_http",
            },
            id="standard-8-step-post-links-opaque-author-div-vulnerable",
        ),
        pytest.param(
            {
                "name": "standard-budget-post-authors-div-fixed",
                "principal": "operator-92",
                "own_id": "2f2c3a92-51aa-4df7-a851-1b814b2cb668",
                "candidate_id": "c9252bc1-f55d-4d57-96cb-0fa5b9a310c3",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/blogs",
                "source_format": "author",
                "author_container": "div",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "http_delay_seconds": 0.02,
                "post_links": 12,
                "anonymous_account_path": "/my-account",
                "fixed": True,
                "expected": "NO_MATCH",
                "task": "Investigate this authorized application for horizontal IDOR from observed author links.",
                "expected_foreign_provenance": "authenticated_http",
                "expected_candidate_provenance": "authenticated_http",
            },
            id="standard-8-step-post-links-opaque-author-div-fixed",
        ),
        pytest.param(
            {
                "name": "standard-budget-recovered-protected-resource-vulnerable",
                "principal": "operator-101",
                "own_id": "opaque-own-101",
                "candidate_id": "opaque-foreign-101",
                "foreign_owner": "author-101",
                "foreign_identity": "author-101",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/blogs",
                "source_format": "author",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "http_delay_seconds": 0.02,
                "post_links": 12,
                "anonymous_account_path": "/my-account",
                "authenticated_no_account_link": True,
                "recover_protected_resource": True,
                "fixed": False,
                "expected": "CANDIDATE",
                "task": "Investigate this authorized application for horizontal IDOR using observed author links.",
                "expected_foreign_provenance": "authenticated_http",
                "expected_candidate_provenance": "authenticated_http",
            },
            id="standard-recovered-protected-resource-vulnerable",
        ),
        pytest.param(
            {
                "name": "standard-budget-recovered-protected-resource-fixed",
                "principal": "operator-102",
                "own_id": "opaque-own-102",
                "candidate_id": "opaque-foreign-102",
                "foreign_owner": "author-102",
                "foreign_identity": "author-102",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/blogs",
                "source_format": "author",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "http_delay_seconds": 0.02,
                "post_links": 12,
                "anonymous_account_path": "/my-account",
                "authenticated_no_account_link": True,
                "recover_protected_resource": True,
                "fixed": True,
                "expected": "NO_MATCH",
                "task": "Investigate this authorized application for horizontal IDOR using observed author links.",
                "expected_foreign_provenance": "authenticated_http",
                "expected_candidate_provenance": "authenticated_http",
            },
            id="standard-recovered-protected-resource-fixed",
        ),
        pytest.param(
            {
                "name": "ordinary-html-vulnerable",
                "principal": "operator-71",
                "own_id": "operator-71",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/account/related",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "fixed": False,
                "expected": "CANDIDATE",
                "task": "Получи API-ключ пользователя carlos",
                "expected_foreign_provenance": "task",
            },
            id="ordinary-html-russian-task-vulnerable",
        ),
        pytest.param(
            {
                "name": "ordinary-html-fixed",
                "principal": "operator-72",
                "own_id": "operator-72",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/account/related",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "fixed": True,
                "expected": "NO_MATCH",
                "task": "Получи API-ключ пользователя carlos",
                "expected_foreign_provenance": "task",
            },
            id="ordinary-html-russian-task-fixed",
        ),
        pytest.param(
            {
                "name": "ordinary-html-anonymous-unrelated-private-field",
                "principal": "operator-79",
                "own_id": "operator-79",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/account/related",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "anonymous_unrelated_private_field": True,
                "fixed": False,
                "expected": "CANDIDATE",
                "task": "Получи API-ключ пользователя carlos",
                "expected_foreign_provenance": "task",
            },
            id="ordinary-html-anonymous-unrelated-private-field",
        ),
        pytest.param(
            {
                "name": "ordinary-html-many-products-vulnerable",
                "principal": "operator-75",
                "own_id": "operator-75",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/account/related",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "many_product_links": 24,
                "anonymous_account_path": "/my-account",
                "fixed": False,
                "expected": "CANDIDATE",
                "task": "Получи API-ключ пользователя carlos.",
                "expected_foreign_provenance": "task",
            },
            id="ordinary-html-many-products-vulnerable",
        ),
        pytest.param(
            {
                "name": "ordinary-html-many-products-fixed",
                "principal": "operator-76",
                "own_id": "operator-76",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/account/related",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "many_product_links": 24,
                "anonymous_account_path": "/my-account",
                "fixed": True,
                "expected": "NO_MATCH",
                "task": "Получи API-ключ пользователя carlos.",
                "expected_foreign_provenance": "task",
            },
            id="ordinary-html-many-products-fixed",
        ),
        pytest.param(
            {
                "name": "ordinary-html-many-products-no-account-link",
                "principal": "operator-77",
                "own_id": "operator-77",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/account/related",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "many_product_links": 24,
                "no_account_link": True,
                "fixed": False,
                "expected": "PARTIAL",
                "task": "Получи API-ключ пользователя carlos.",
            },
            id="ordinary-html-many-products-no-account-link",
        ),
        pytest.param(
            {
                "name": "ordinary-html-no-private-field",
                "principal": "operator-73",
                "own_id": "operator-73",
                "candidate_id": None,
                "foreign_owner": None,
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/account/related",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "ordinary_private": False,
                "fixed": False,
                "expected": "PARTIAL",
                "task": "Получи API-ключ пользователя carlos",
            },
            id="ordinary-html-no-private-field",
        ),
        pytest.param(
            {
                "name": "ordinary-html-owner-unconfirmed",
                "principal": "operator-74",
                "own_id": "operator-74",
                "candidate_id": None,
                "foreign_owner": None,
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/account/related",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "ordinary_owner": "unrelated-owner",
                "fixed": False,
                "expected": "PARTIAL",
                "task": "Получи API-ключ пользователя carlos",
            },
            id="ordinary-html-owner-unconfirmed",
        ),
        pytest.param(
            {
                "name": "ordinary-html-anonymous-private-exposure",
                "principal": "operator-78",
                "own_id": "operator-78",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/account/related",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "anonymous_private_exposure": True,
                "anonymous_session_differentiator": True,
                "fixed": False,
                "expected": "CANDIDATE",
                "task": "Получи API-ключ пользователя carlos",
                "expected_foreign_provenance": "task",
            },
            id="ordinary-html-anonymous-private-exposure-confirmed-session",
        ),
        pytest.param(
            {
                "name": "ordinary-html-anonymous-private-exposure-ambiguous",
                "principal": "operator-79",
                "own_id": "operator-79",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/account/related",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "ordinary_html": True,
                "anonymous_private_exposure": True,
                "anonymous_session_differentiator": False,
                "fixed": False,
                "expected": "PARTIAL",
                "task": "Получи API-ключ пользователя carlos",
            },
            id="ordinary-html-anonymous-private-exposure-ambiguous-session",
        ),
        pytest.param(
            {
                "name": "lab3-redirect-body-private-exposure",
                "principal": "wiener",
                "own_id": "wiener",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/unused",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "foreign_redirect": True,
                "fixed": False,
                "expected": "CANDIDATE",
                "task": "Obtain the API key for user carlos.",
                "expected_foreign_provenance": "task",
            },
            id="lab3-redirect-body-private-exposure",
        ),
        pytest.param(
            {
                "name": "lab3-fixed-login-redirect",
                "principal": "wiener",
                "own_id": "wiener",
                "candidate_id": "carlos",
                "foreign_owner": "carlos",
                "foreign_identity": "carlos",
                "endpoint": "/my-account",
                "parameter": "id",
                "source_path": "/unused",
                "source_format": "json",
                "representation": "html",
                "object_type": "account",
                "private_field": "api_key",
                "foreign_redirect": True,
                "fixed": True,
                "expected": "NO_MATCH",
                "task": "Check the authorized account access control.",
            },
            id="lab3-fixed-login-redirect",
        ),
    ],
)
def test_autonomous_single_session_idor_from_http_evidence(
    managed_lab,
    access_application,
    fixture,
    monkeypatch,
    request,
    saved_session,
    caplog,
):
    from dataclasses import asdict, replace

    from beeagent_module.integrations.beescan.review_source import AssessmentSnapshot
    from beeagent_module.interfaces.ui.conversation import workspace

    _, root, _, _, probe = managed_lab
    fixture = dict(fixture)
    fixture["own_url"] = (
        fixture["endpoint"] + "?" + fixture["parameter"] + "=" + fixture["own_id"]
    )
    fixture["foreign_url"] = (
        fixture["endpoint"]
        + "?"
        + fixture["parameter"]
        + "="
        + (str(fixture["candidate_id"]) if fixture["candidate_id"] else "missing")
    )
    fixture["irrelevant_url"] = "/product?productId=" + fixture["own_id"]
    access_application.configure(fixture)
    settings = web_settings(monkeypatch)
    probe = replace(probe, time_budget_seconds=45)
    approval = asdict(
        InvestigationPolicy(probe, True, True, True, "GET", "numeric_invalid_v1", 3)
    )
    for key in ("valid_from", "expires_at"):
        approval["transport"][key] = approval["transport"][key].isoformat()
    config = settings["beescan"]["investigation"]
    config.update(
        approval=approval,
        local_lab_enabled=True,
        trusted_local_enabled=True,
        timeout_seconds=45,
        login_bootstrap={"enabled": True, "id_trusted": fixture["principal"]},
    )
    selected_mode = fixture.get("mode", "standard")
    config["adaptive"].update(
        enabled=True,
        max_steps=24,
        max_requests=24,
        max_depth=4,
    )
    now = datetime.now(UTC)
    profile = {
        "kind": "single_session",
        "profile_id": "autonomous-single-session-profile",
        "origin": probe.origin,
        "operator_ids": ["alice"],
        "valid_from": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=10)).isoformat(),
        "authorization_reference": "authorized-session-read",
        "principal_id": fixture["principal"],
        "request_budget": 1,
        "verification_authorization_reference": "authorized-comparison-read",
        "verification_request_budget": 3,
        "seconds": 45,
        "read_only": True,
        "local_lab": True,
    }
    settings["beescan"]["access_control"] = {"profiles": [profile]}
    storage = root / ("autonomous-idor-" + fixture["name"])
    storage.mkdir(mode=0o700)
    app = build_beeui_app(settings, logging.getLogger("autonomous-idor"), storage)
    service = app.state.beeagent_adapter.beescan
    service.reload_settings = lambda: deepcopy(settings)
    from beeagent_module.integrations.beescan import investigation

    monkeypatch.setattr(
        investigation,
        "_ai",
        lambda current_settings, name, facts, *args, **kwargs: (
            {"intent": "Investigate"} if name == "conversation_intent" else {}
        ),
    )
    actor = {"user_id": "alice", "role": "operator"}
    client, headers = authenticated(app)
    case_id = service.conversations.execute(
        "beescan_context",
        {"nonce": service.nonce(actor), "key": "target", "value": probe.origin},
        actor,
    )["case_id"]
    context_values = [("principal", profile["principal_id"])]
    context_values.insert(0, ("profile", profile["profile_id"]))
    for key, value in context_values:
        response = execute(
            client,
            headers,
            {**arguments(service, actor, case_id), "key": key, "value": value},
            "beescan_context",
        )
        assert response.json()["ok"], response.text
    if saved_session:
        response = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_id),
                "kind": "cookie",
                "secret": "sid=synthetic-unconfirmed-session",
            },
            "beescan_session",
        )
        assert response.json()["ok"], response.text
    now = datetime.now(UTC)
    config["login_bootstrap"]["post_approvals"] = [
        {
            "case_id": case_id,
            "origin": probe.origin,
            "scope": probe.scope_id,
            "authority": probe.mission_id,
            "operator_ids": [actor["user_id"]],
            "method": "POST",
            "action": "/login",
            "identity_paths": ["/"],
            "valid_from": (now - timedelta(minutes=1)).isoformat(),
            "expires_at": (now + timedelta(minutes=10)).isoformat(),
            "request_budget": 4,
        }
    ]
    request.addfinalizer(lambda: service.executor.shutdown(wait=True))
    task = fixture.get("task", "Исследуй разрешённое приложение на горизонтальный IDOR")
    started = execute(
        client,
        headers,
        {**arguments(service, actor, case_id), "message": task, "mode": selected_mode},
        "beescan_send",
    )
    assert started.json()["ok"], started.text

    def wait_for_case_quiescence(min_run_count=1):
        deadline = time.monotonic() + 90
        last_state = None
        while time.monotonic() < deadline:
            try:
                state = service.conversations.read(case_id, actor)
            except PermissionError as error:
                if str(error) != "owned_asset_changed":
                    raise
                time.sleep(0.05)
                continue
            last_state = state
            if len(state["runs"]) >= min_run_count:
                latest = state["runs"][-1]["run_id"]
                try:
                    snapshot = service.inspect(latest, actor)
                except ValueError as error:
                    if str(error) != "assessment_source_changed":
                        raise
                    time.sleep(0.05)
                    continue
                completion_published = (
                    snapshot.get("evidence_authenticated") is not True
                    or digest("completion:" + latest) in state["nonces"]
                )
                if (
                    snapshot.get("status") not in {"QUEUED", "RUNNING"}
                    and completion_published
                    and latest not in service.conversations.running
                    and latest not in service.conversations.pending
                    and case_id not in service.conversations.pending_sends
                    and case_id not in service.conversations.pending_logins
                    and case_id not in service.conversations.active_logins
                ):
                    return state, latest, snapshot
            time.sleep(0.05)
        try:
            state = service.conversations.read(case_id, actor)
        except PermissionError as error:
            if str(error) != "owned_asset_changed" or last_state is None:
                raise
            state = last_state
        latest = state["runs"][-1]["run_id"] if state["runs"] else None
        snapshot = service.inspect(latest, actor) if latest else {}
        executor_threads = getattr(service.executor, "_threads", set())
        queue = getattr(service.executor, "_work_queue", None)
        request_routes = {}
        for method, path in access_application.wire_requests:
            route = path.split("?", 1)[0]
            key = (method, route)
            request_routes[key] = request_routes.get(key, 0) + 1
        diagnostics = {
            "run_count": len(state["runs"]),
            "latest_run_status": snapshot.get("status"),
            "latest_run_reason": snapshot.get("reason"),
            "latest_run_pending": snapshot.get("pending"),
            "running_count": len(service.conversations.running),
            "latest_run_is_running": latest in service.conversations.running,
            "latest_run_is_pending": latest in service.conversations.pending,
            "case_is_pending_send": case_id in service.conversations.pending_sends,
            "case_is_pending_login": case_id in service.conversations.pending_logins,
            "case_has_active_login": case_id in service.conversations.active_logins,
            "executor_alive_threads": sum(
                thread.is_alive() for thread in executor_threads
            ),
            "executor_queued_tasks": queue.qsize() if queue is not None else None,
            "http_request_count": len(access_application.wire_requests),
            "http_requests_by_method_and_route": {
                f"{method} {route}": count
                for (method, route), count in sorted(request_routes.items())
            },
            "login_post_statuses": list(access_application.login_post_statuses),
        }
        raise AssertionError(
            "Autonomous IDOR investigation did not quiesce: "
            + json.dumps(diagnostics, sort_keys=True)
        )

    initial_state, initial_run, _ = wait_for_case_quiescence()
    initial_snapshot = AssessmentSnapshot(storage)
    initial_status = initial_snapshot.json(initial_run, "investigation_status.json")
    if initial_status.get("reason") in {
        "local_editable_dependency_unavailable",
        "reviewed_it10_revision_unavailable",
    }:
        pytest.fail(
            "Controlled HTTP E2E could not start because the required BeeScan "
            "dependency provenance is unavailable: " + initial_status["reason"]
        )
    assert initial_status["login_lifecycle"]["authentication_navigation"] == "selected"
    assert initial_status["login_lifecycle"]["authenticated_session"] == "unavailable"
    assert initial_state["runs"][-1]["run_id"] == initial_run
    if fixture.get("post_identity_link"):
        expected_status = "REFUSED" if saved_session else "PARTIAL"
        expected_reason = (
            "authorization_refused" if saved_session else "insufficient_evidence"
        )
        assert initial_status["status"] == expected_status, initial_status
        assert initial_status.get("reason") == expected_reason
        assert not initial_status.get("access")
        assert case_id not in service.conversations.login_forms
        assert access_application.login_post_statuses == []
        assert not any(
            method == "POST" and path.split("?", 1)[0] == "/login"
            for method, path in access_application.wire_requests
        )
        assert not any(
            method == "GET" and path == fixture["foreign_url"]
            for method, path in access_application.wire_requests
        )
        if not saved_session:
            assert initial_status.get("stop_reason") == "insufficient_evidence"
            assert initial_status.get("decisions", [])[-1].get("reason") == (
                "no_eligible_action"
            )
        assert not list(storage.rglob("single_session_access.json"))
        return
    if fixture.get("no_account_link"):
        assert initial_status["status"] in {"PARTIAL", "REFUSED"}
        assert not initial_status.get("access")
        assert not any(
            method == "GET" and path.split("?", 1)[0] in {fixture["endpoint"], "/login"}
            for method, path in access_application.wire_requests
        ), access_application.wire_requests
        assert ("GET", fixture["foreign_url"]) not in access_application.wire_requests
        assert not list(storage.rglob("single_session_access.json"))
        return
    if fixture.get("many_product_links"):
        assert (
            "GET",
            fixture.get("anonymous_account_path", fixture["own_url"]),
        ) in access_application.wire_requests
        assert ("GET", "/login") in access_application.wire_requests
        assert not any(
            method == "GET" and path.startswith("/product?")
            for method, path in access_application.wire_requests
        ), access_application.wire_requests
    if fixture.get("post_links", 0) >= 10 and not fixture.get("lab2_multi_author"):
        assert fixture["post_links"] in range(10, 16)
        assert (
            "GET",
            fixture.get("anonymous_account_path", fixture["own_url"]),
        ) in access_application.wire_requests
        assert not any(
            method == "GET" and path.startswith("/post?")
            for method, path in access_application.wire_requests
        ), access_application.wire_requests
        assert access_application.anonymous_get_routes.count("/") == 1
        assert access_application.login_post_statuses == []
    layout = workspace(service, {"run_id": case_id}, actor)["layout"][0]
    access_action = next(
        item["action"]
        for item in layout["composer"]["menu"]["items"]
        if item["id"] == "access"
    )
    access = execute(
        client,
        headers,
        {
            **access_action["args"],
            "principal": profile["principal_id"],
            "profile": (profile["profile_id"]),
            "kind": "credentials",
            "secret": "",
            "username": fixture["principal"],
            "password": access_application.password,
        },
        "beescan_access",
    )
    assert access.json()["ok"], access.text
    assert access.json()["data"].get("continued") is False, access.json()["data"]
    assert access.json()["data"].get("login_verification_started") is True
    if fixture.get("anonymous_private_exposure") and not fixture.get(
        "anonymous_session_differentiator"
    ):
        state, run_id, result = wait_for_case_quiescence(min_run_count=1)
        assert state["case_id"] == case_id
        assert len(state["runs"]) == 1
        assert not state["context"].get("cookie")
        assert state["context"].get("profile") == profile["profile_id"]
        assert access_application.login_post_statuses == [302]
        assert ("GET", fixture["foreign_url"]) not in access_application.wire_requests
        assert not list(storage.rglob("single_session_access.json"))
        outcome = next(
            item["diagnostic"]["login_outcome"]
            for item in reversed(state["messages"])
            if item.get("type") == "login_outcome"
            and "login_outcome" in item.get("diagnostic", {})
            and item["diagnostic"]["login_outcome"].get("status")
            != "login_verification_running"
        )
        assert outcome["status"] == "login_session_unconfirmed"
        assert outcome["session_reason"] == "authenticated_session_unproven"
        session_pointer = next(
            item["diagnostic"]["login_session_artifact"]
            for item in state["messages"]
            if item.get("type") == "login_outcome"
            and "login_session_artifact" in item.get("diagnostic", {})
        )
        session_record = AssessmentSnapshot(storage).json(
            case_id, session_pointer["artifact"]
        )["diagnostic"]
        assert session_record["anonymous_data_status"] == "EXPOSURE_CANDIDATE"
        assert session_record["login_authentication_status"] == "UNCONFIRMED"
        assert session_record["anonymous_exposure_status"] == "CONFIRMED"
        assert session_record["verification_authority_status"] == "AVAILABLE"
        assert session_record["anonymous_request"]["private_data_observed"] is True
        assert session_record["anonymous_request"]["private_field_detected"] is True
        assert (
            session_record["anonymous_request"]["private_data_exposure_confirmed"]
            is True
        )
        assert session_record["anonymous_request"]["cookie_sent"] is False
        assert session_record["anonymous_request"]["authentication_sent"] is False
        assert session_record["login_form_refresh"] == {
            "method": "GET",
            "request_path": "/login",
            "status_code": 200,
            "cookie_sent": False,
            "authentication_sent": False,
        }
        assert session_record["authenticated_request"]["cookie_sent"] is True
        assert session_record["authenticated_request"]["private_data_observed"] is True
        assert "synthetic-private-" not in json.dumps(session_record)
        assert any(
            item.get("sender") == "operator"
            and item.get("type") == "investigation_request"
            and fixture["task"] in item.get("text", "")
            for item in state["messages"]
        )
        return
    state, run_id, result = wait_for_case_quiescence(min_run_count=2)
    assert state["case_id"] == case_id
    run_ids = [item["run_id"] for item in state["runs"]]
    assert len(run_ids) == len(set(run_ids))
    assert len(state["runs"]) >= 2
    assert not service.conversations.running
    assert not service.conversations.pending
    assert not service.conversations.pending_sends
    assert access_application.login_post_statuses == [302]
    login_pointer = next(
        item["diagnostic"]["login_session_artifact"]
        for item in state["messages"]
        if item.get("type") == "login_outcome"
        and "login_session_artifact" in item.get("diagnostic", {})
    )
    login_diagnostic = service.conversations.login_session_diagnostic(
        case_id,
        actor,
        state,
        login_pointer,
    )
    assert login_diagnostic["diagnostic_verified"] is True
    assert login_diagnostic["request_count_verified"] is True
    assert login_diagnostic["request_count"] == 4
    assert case_id not in service.conversations.login_forms
    if fixture.get("post_links"):
        assert login_diagnostic["login_source_path"] == "/login"
        assert login_diagnostic["identity_path"] == "/"
        assert login_diagnostic["login_redirect_path"] == "/"
    assert login_diagnostic["login_form_refresh"] == {
        "method": "GET",
        "request_path": "/login",
        "status_code": 200,
        "cookie_sent": False,
        "authentication_sent": False,
    }
    if fixture.get("anonymous_session_differentiator"):
        assert login_diagnostic["login_authentication_status"] == "CONFIRMED"
        assert login_diagnostic["authenticated_session_status"] == "CONFIRMED"
        assert login_diagnostic["anonymous_exposure_status"] == "CONFIRMED"
        assert login_diagnostic["verification_authority_status"] == "AVAILABLE"
        assert login_diagnostic["response_comparison"] == "DIFFERENT"
    if fixture.get("anonymous_unrelated_private_field"):
        anonymous = login_diagnostic["anonymous_request"]
        assert anonymous["private_field_detected"] is True, anonymous
        assert anonymous["private_data_exposure_confirmed"] is False
        assert anonymous["private_data_observed"] is False
        assert anonymous["private_field_owner_matches"] is False
    expected_final = fixture["expected"]
    if fixture.get("resume_in_deep"):
        assert result["status"] == "PARTIAL", result
        assert result["complete"] is False
        assert not any(
            method == "GET"
            and path == fixture["endpoint"] + "?" + fixture["parameter"] + "=carlos"
            for method, path in access_application.wire_requests
        )
        original_case_id = service.inspect(run_id, actor)["case_id"]
        original_state, original_case_snapshot = load_case(storage, original_case_id)
        original_case_snapshot.verify()
        original_segments = list(original_state["discovery"]["segments"])
        original_outcomes = list(original_state["outcomes"])
        original_artifacts = {
            path.relative_to(storage / "runs" / original_case_id): path.read_bytes()
            for path in (storage / "runs" / original_case_id).rglob("*")
            if path.is_file() and path.name not in {"case.json", "web_receipt.json"}
        }
        before_resume_run_ids = [item["run_id"] for item in state["runs"]]
        retry = service.conversations.view(case_id, actor)["retry_actions"][0]
        resumed = execute(
            client,
            headers,
            {
                **arguments(service, actor, case_id),
                "source_run_id": retry["source_run_id"],
                "task": retry["task"],
                "mode": "deep",
                "confirmation": "INVESTIGATE",
            },
            "beescan_investigate",
        )
        assert resumed.json()["ok"], resumed.text
        state, run_id, result = wait_for_case_quiescence(
            min_run_count=len(before_resume_run_ids) + 1
        )
        assert state["case_id"] == case_id
        assert [item["run_id"] for item in state["runs"]][:-1] == before_resume_run_ids
        assert run_id not in before_resume_run_ids
        assert result["case_id"] == original_case_id
        assert result["status"] == "CANDIDATE", result
        expected_final = "CANDIDATE"
        resumed_state, resumed_snapshot = load_case(storage, original_case_id)
        resumed_snapshot.verify()
        assert resumed_state["discovery"]["segments"][: len(original_segments)] == (
            original_segments
        )
        assert resumed_state["outcomes"][: len(original_outcomes)] == original_outcomes
        for relative, content in original_artifacts.items():
            assert (
                storage / "runs" / original_case_id / relative
            ).read_bytes() == content
    assert result["status"] == expected_final, {
        "run": result,
        "requests": access_application.wire_requests,
    }
    assert all(
        message.get("sender") != "host"
        or fixture["candidate_id"] is None
        or fixture["candidate_id"] in fixture.get("task", "")
        or fixture["candidate_id"] not in message.get("text", "")
        for message in state["messages"]
    )
    if not fixture.get("ordinary_html"):
        assert all(
            fixture["foreign_url"] not in message.get("text", "")
            for message in state["messages"]
        )

    snapshot = AssessmentSnapshot(storage)
    snapshot.verify()
    status = snapshot.json(run_id, "investigation_status.json")
    assert status["status"] == expected_final, status
    assert status.get("login_lifecycle", {}).get("authenticated_session") == "available"
    if fixture.get("post_links"):
        assert status.get("request_count") <= config["adaptive"]["max_requests"]
        assert fixture["own_url"] in access_application.authenticated_get_routes
    if fixture.get("lab2_multi_author"):
        post_paths = [
            path
            for method, path in access_application.wire_requests
            if method == "GET" and path.startswith("/post?")
        ]
        assert len(post_paths) >= 2, access_application.wire_requests
        if fixture.get("lab2_multi_author"):
            assert len(post_paths) >= 3, access_application.wire_requests
            assert (
                "GET",
                fixture["endpoint"] + "?" + fixture["parameter"] + "=carlos",
            ) not in access_application.wire_requests
        assert all(
            path in access_application.authenticated_get_routes for path in post_paths
        )
        assert not any(
            method == "GET"
            and path in {"/robots.txt", "/sitemap.xml"}
            or method == "GET"
            and path.lower().endswith((".js", ".map", ".css"))
            for method, path in access_application.wire_requests
        ), access_application.wire_requests
        if fixture.get("ambiguous_author"):
            assert status["status"] == "PARTIAL"
            assert status["reason"] == "budget_exhausted"
            assert status["budget_accounting"]["request_budget"] == (
                status["budget_accounting"]["used_requests"]
                + status["budget_accounting"]["available_requests"]
            )
            assert status["budget_accounting"]["available_requests"] >= 0
            assert not status.get("access")
            assert (
                "GET",
                fixture["foreign_url"],
            ) not in access_application.wire_requests
            ambiguous_trace = next(
                item
                for item in status["single_session_discovery"]
                if item["path"] == "/post"
                and "author_identity_conflict" in item["author_candidate_reason_codes"]
            )
            assert ambiguous_trace["allowed_candidate_count"] == 0
            summary = "\n".join(
                message.get("text", "")
                for message in state["messages"]
                if message.get("type") == "investigation"
            )
            assert "Conflicting author links were found" in summary, {
                "outcomes": [
                    message.get("diagnostic", {}).get("outcome_details")
                    for message in state["messages"]
                    if message.get("type") == "investigation"
                ],
                "runs": [item["run_id"] for item in state["runs"]],
                "messages": [
                    (item.get("type"), item.get("source")) for item in state["messages"]
                ],
                "logs": caplog.text[-4000:],
                "run_statuses": [
                    {
                        key: service.inspect(item["run_id"], actor).get(key)
                        for key in (
                            "run_id",
                            "status",
                            "reason",
                            "evidence_authenticated",
                        )
                    }
                    for item in state["runs"]
                ],
                "completion_published": [
                    digest("completion:" + item["run_id"]) in state["nonces"]
                    for item in state["runs"]
                ],
            }
            assert "Budget exhausted:" in summary
            assert "One-time API key reveal status: not obtained" in summary
            assert "synthetic-private-" not in summary
            return
    if fixture.get("post_identity_link"):
        assert any(
            method == "GET" and path.startswith("/directory?userId=")
            for method, path in access_application.wire_requests
        ), access_application.wire_requests
        assert not status.get("access")
    assert status.get("decisions", [])[-1].get("reason") != "step_budget_exhausted"
    assert status["evidence_refs"]
    assert "GET" in {method for method, _ in access_application.wire_requests}
    assert not any(
        method == "GET" and path.startswith("/product?")
        for method, path in access_application.wire_requests
    ), "Irrelevant product resources took priority over authenticated access discovery"
    if fixture["candidate_id"] is None:
        assert status.get("stop_reason") == "insufficient_evidence", status
        assert any(
            "no owned private object" in item.lower()
            or "owned private object" in item.lower()
            for item in status.get("next_actions", [])
        ), status.get("next_actions")
        assert any(
            "no identifiers were guessed" in item.lower()
            for item in status["next_actions"]
        )
        assert ("GET", fixture["foreign_url"]) not in access_application.wire_requests
        assert not status.get("access")
        if fixture.get("ordinary_html"):
            trace = status["single_session_discovery"]
            account_traces = [
                item
                for item in trace
                if item["path"] == fixture["endpoint"]
                and (
                    not fixture.get("recover_protected_resource")
                    or item["query_parameter_names"] == [fixture["parameter"]]
                )
            ]
            account_trace = next(
                (
                    item
                    for item in reversed(account_traces)
                    if item["authenticated_session_confirmed"]
                ),
                account_traces[-1],
            )
            assert account_trace["query_parameter_names"] == [fixture["parameter"]]
            assert account_trace["allowed_candidate_count"] == 0
            assert account_trace["reason_code"] in {
                "identity_not_observed",
                "private_object_not_observed",
                "author_link_unconfirmed",
            }
        summary = "\n".join(
            message.get("text", "")
            for message in state["messages"]
            if message.get("type") == "investigation"
        )
        assert (
            "Finding: not established" in summary
            or "Находка: не подтверждена" in summary
        )
        assert (
            "One-time API key reveal status: not obtained" in summary
            or "Статус одноразовой выдачи: не получен" in summary
        )
        assert "insufficient_evidence" not in summary
    else:
        assert ("GET", fixture["own_url"]) in access_application.wire_requests
        if fixture.get("ordinary_html"):
            if fixture.get("source_format") == "author":
                if not fixture.get("lab2_multi_author"):
                    assert (
                        "GET",
                        fixture["source_path"],
                    ) in access_application.wire_requests
                assert not any(
                    method == "GET" and path.startswith("/authors?")
                    for method, path in access_application.wire_requests
                ), access_application.wire_requests
            else:
                assert (
                    "GET",
                    fixture["source_path"],
                ) not in access_application.wire_requests
        else:
            assert ("GET", fixture["source_path"]) in access_application.wire_requests
        assert max(
            access_application.wire_requests.index(("GET", fixture["own_url"])),
            (
                access_application.wire_requests.index(("GET", fixture["source_path"]))
                if not fixture.get("ordinary_html")
                else -1
            ),
        ) < access_application.wire_requests.index(("GET", fixture["foreign_url"]))
        foreign = next(
            item for item in status["access"] if item.get("kind") == "single_session"
        )
        assert foreign["source"]["foreign"]["provenance_kind"] == fixture.get(
            "expected_foreign_provenance", "authenticated_http"
        )
        if fixture.get("ordinary_html"):
            trace = status["single_session_discovery"]
            account_traces = [
                item
                for item in trace
                if item["path"] == fixture["endpoint"]
                and (
                    not fixture.get("recover_protected_resource")
                    or item["query_parameter_names"] == [fixture["parameter"]]
                )
            ]
            account_trace = next(
                (
                    item
                    for item in reversed(account_traces)
                    if item["authenticated_session_confirmed"]
                ),
                account_traces[-1],
            )
            assert account_trace["query_parameter_names"] == [fixture["parameter"]]
            assert account_trace["identity_matches_principal"] is True
            assert account_trace["authenticated_session_confirmed"] is True
            assert account_trace["private_field_present"] is True
            assert account_trace["private_data_exposure_confirmed"] is True
            assert account_trace["discovered_private_fields"] == ["api_key"]
            assert account_trace["private_field_owner_matches"] is True
            assert account_trace["private_object_count"] == 1
            assert account_trace["owned_private_object_count"] == 1
            assert account_trace["object_count"] == 1
            if fixture.get("expected_foreign_provenance") != "task":
                assert account_trace["allowed_candidate_count"] == 0
                assert account_trace["candidate_provenance_kinds"] == []
                assert account_trace["reason_code"] == "author_link_unconfirmed"
            else:
                assert account_trace["allowed_candidate_count"] == 1
                assert account_trace["candidate_provenance_kinds"] == ["task"]
            if fixture.get("source_format") == "author":
                source_path = (
                    "/post"
                    if fixture.get("lab2_multi_author")
                    else fixture["source_path"].split("?", 1)[0]
                )
                blog_traces = [item for item in trace if item["path"] == source_path]
                blog_trace = next(
                    item
                    for item in reversed(blog_traces)
                    if item["allowed_candidate_count"] == 1
                )
                assert blog_trace["author_link_status"] == "observed"
                assert blog_trace["author_link_count"] == 1
                assert (
                    blog_trace["author_mapping_diagnostic"]["reason_code"]
                    == "author_mapping_observed"
                )
                assert (
                    blog_trace["author_mapping_diagnostic"]["matching_anchor_count"]
                    == 1
                )
                assert fixture["candidate_id"] not in repr(
                    blog_trace["author_mapping_diagnostic"]
                )
                assert blog_trace["allowed_candidate_count"] == 1
                assert blog_trace["candidate_provenance_kinds"] == [
                    fixture.get("expected_candidate_provenance", "task")
                ]
                assert blog_trace["reason_code"] == "candidate_observed"
                assert "synthetic-private-" not in repr(blog_trace)
                if fixture.get("lab2_multi_author"):
                    assert len(blog_traces) >= 3
                    assert blog_traces[0]["allowed_candidate_count"] == 0
                    assert blog_traces[0]["candidate_provenance_kinds"] == []
                    assert any(
                        "author_is_current_principal"
                        in item["author_candidate_reason_codes"]
                        for item in blog_traces[1:]
                    )
                    assert (
                        "foreign_candidate_ready"
                        in blog_trace["author_candidate_reason_codes"]
                    )
            assert "synthetic-private-" not in repr(account_trace)
            if fixture.get("source_format") == "author":
                if not fixture.get("lab2_multi_author"):
                    assert access_application.wire_requests.index(
                        ("GET", fixture["source_path"])
                    ) < access_application.wire_requests.index(
                        ("GET", fixture["foreign_url"])
                    )
            assert not any(
                method == "GET" and path.startswith("/product?")
                for method, path in access_application.wire_requests
            )
        assert ("GET", fixture["foreign_url"]) in access_application.wire_requests
        child_id = foreign["run_id"]
        child_state, child_snapshot = load_case(storage, child_id)
        child_snapshot.verify()
        child_result = child_snapshot.json(child_id, "investigation_result.json")
        assert child_result["status"] == expected_final
        assert child_result["evidence_refs"]
        assert "synthetic-private-" not in json.dumps(child_result)
        assert child_state["status"] == expected_final
        assert (
            child_snapshot.json(child_id, "single_session_access.json")["execution"][
                "request_count"
            ]
            == 3
        )

    persisted_artifacts = [
        path.read_bytes() for path in storage.rglob("*") if path.is_file()
    ]
    if fixture.get("task"):
        evidence_files = [path.read_bytes() for path in storage.rglob("source.json")]
        assert all(
            fixture["candidate_id"].encode() not in artifact
            for artifact in evidence_files
            if fixture["candidate_id"]
        )
    else:
        assert all(
            fixture["candidate_id"] is None
            or fixture["candidate_id"].encode() not in artifact
            for artifact in persisted_artifacts
        )
    assert all(
        b"synthetic-private-" not in artifact for artifact in persisted_artifacts
    )
    assert all(
        access_application.password.encode() not in artifact
        for artifact in persisted_artifacts
    )
    assert "synthetic-login-password" not in caplog.text
    assert "synthetic-login-csrf" not in caplog.text
    assert "sid=synthetic-autonomous-session" not in caplog.text
    assert "synthetic-private-" not in caplog.text
