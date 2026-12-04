from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from beeui_module.auth.csrf import validate_csrf_token
from beeui_module.auth.forms import read_account_form
from beeui_module.pages.links import effective_external_prefix
from beeui_module.pages.locale import resolve_localized_text, translate
from beeui_module.pages.router import (
    _build_language_switcher,
    build_layout_context,
    build_navigation,
    build_shell_classes,
    build_theme_context,
    resolve_locale,
)
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool

from beeagent_module.interfaces.ui.bitrix_embed import is_bitrix_principal_user_id


def register_profile_routes(app: FastAPI) -> None:
    from beeagent_module.interfaces.ui.app import (
        _beeagent_navigation_visibility,
        _request_scopes,
    )

    config = app.state.beeagent_beeui_ui_config
    templates = app.state.beeagent_beeui_templates
    storage = app.state.beeagent_web_profiles
    service = app.state.beeui_auth_service
    local_principals = {
        principal["id"]: principal
        for principal in app.state.beeagent_settings["web"]["auth"]["principals"]
    }

    def context_for(request: Request):
        if service.require_login_https and request.url.scheme != "https":
            raise HTTPException(426, "HTTPS required")
        if (
            set(request.query_params) - {"lang"}
            or len(request.query_params.multi_items()) > 1
        ):
            raise HTTPException(400, "Invalid profile query")
        session = service.verify_session(request.cookies.get(service.cookie_name()))
        if session is None:
            raise HTTPException(401, "Authentication required")
        principal = local_principals.get(session.user_id)
        if principal is None and not is_bitrix_principal_user_id(session.user_id):
            raise HTTPException(403, "Access denied")
        return session, principal

    async def render(request, session, principal, *, error=None, status=200):
        prefix = effective_external_prefix(
            request, app.state.beeagent_beeui_route_prefix
        )
        locale = resolve_locale(request, config.locale)
        layout = build_layout_context(config)
        theme = build_theme_context(config)
        try:
            row = (
                await run_in_threadpool(storage.read, session.user_id)
                if principal
                else None
            )
        except OSError, sqlite3.Error:
            raise HTTPException(503, "Profile unavailable") from None
        account = {
            "user_id": session.user_id,
            "username": principal["username"] if principal else "",
            "role": session.role.value,
            "scopes": sorted(_request_scopes(request) or ()),
            "display_name": row["display_name"] if row else "",
            "location": row["location"] if row else "",
            "created_at": datetime.fromtimestamp(row["created_at"], UTC)
            .date()
            .isoformat()
            if row
            else "",
            "has_password": bool(row and row["scheme"] is not None),
            "editable": principal is not None,
        }
        return templates.TemplateResponse(
            request=request,
            name="profile.html",
            status_code=status,
            headers={"Cache-Control": "no-store"},
            context={
                "route_prefix": prefix,
                "locale": locale,
                "translate": translate,
                "page_title": "Профиль" if locale == "ru" else "Profile",
                "app_title": resolve_localized_text(
                    config.app_title, locale, config.locale.default
                ),
                "logo_text": resolve_localized_text(
                    config.logo_text, locale, config.locale.default
                ),
                "layout": layout,
                "theme": theme,
                "shell_classes": build_shell_classes(theme, layout),
                "language_switcher": _build_language_switcher(
                    request, config.locale, prefix
                ),
                "navigation": build_navigation(
                    route_prefix=prefix,
                    navigation=config.navigation,
                    active_path="/profile",
                    locale=locale,
                    default_locale=config.locale.default,
                    request=request,
                    visibility_resolver=_beeagent_navigation_visibility,
                ),
                "account": account,
                "profile_error": error,
            },
        )

    @app.get("/profile", include_in_schema=False)
    async def profile_get(request: Request):
        session, principal = context_for(request)
        return await render(request, session, principal)

    @app.post("/profile", include_in_schema=False)
    @app.post("/profile/password", include_in_schema=False)
    async def profile_post(request: Request):
        session, principal = context_for(request)
        if principal is None:
            raise HTTPException(403, "Access denied")
        prefix = effective_external_prefix(
            request, app.state.beeagent_beeui_route_prefix
        )
        locale = resolve_locale(request, config.locale)
        password_change = request.url.path.endswith("/password")
        try:
            fields = await read_account_form(request)
        except ValueError:
            raise HTTPException(400, "Invalid profile form") from None
        form_csrf = fields.pop("csrf_token", "")
        csrf = request.headers.get("X-CSRF-Token") or form_csrf
        if not validate_csrf_token(csrf, session.csrf_token):
            raise HTTPException(403, "CSRF validation failed")

        response = RedirectResponse(f"{prefix}/profile?lang={locale}", status_code=303)
        response.headers["Cache-Control"] = "no-store"
        try:
            if password_change:
                if set(fields) - {
                    "current_password",
                    "new_password",
                    "confirm_password",
                }:
                    raise HTTPException(400, "Invalid password form")
                new = fields.get("new_password", "")
                if new != fields.get("confirm_password") or not await run_in_threadpool(
                    storage.change_password,
                    session.user_id,
                    principal["username"],
                    session.auth_version,
                    fields.get("current_password", ""),
                    new,
                ):
                    return await render(
                        request, session, principal, error="password", status=400
                    )
                _, cookie = service.create_principal_session(
                    session.user_id, session.role, auth_version=session.auth_version + 1
                )
                service.attach_session_cookie(response, cookie, path=prefix or "/")
            else:
                if set(fields) != {"display_name", "location"}:
                    raise HTTPException(400, "Invalid profile form")
                name = fields["display_name"].strip()
                location = fields["location"].strip()
                if (
                    len(name) > 80
                    or len(location) > 120
                    or any(not char.isprintable() for char in name + location)
                ):
                    return await render(
                        request, session, principal, error="details", status=400
                    )
                await run_in_threadpool(
                    storage.update,
                    session.user_id,
                    session.auth_version,
                    name,
                    location,
                )
        except PermissionError:
            raise HTTPException(403, "Access denied") from None
        except OSError, sqlite3.Error, ValueError:
            raise HTTPException(503, "Profile unavailable") from None
        return response
