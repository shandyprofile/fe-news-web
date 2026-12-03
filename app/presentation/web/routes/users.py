"""Server-rendered user administration routes."""

from __future__ import annotations

from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.application.identity.manage_users import (
    CannotManageOwnAccount,
    CreateUserCommand,
    InvalidUserRole,
    ManageUsers,
    UpdateUserCommand,
    UserAlreadyExists,
    WeakPassword,
)
from app.application.identity.principal import AuthenticatedPrincipal
from app.presentation.web.dependencies import (
    render_page,
    require_web_admin,
    verify_csrf_token,
)

router = APIRouter(prefix="/user-management", include_in_schema=False)


def _users_uc(request: Request) -> ManageUsers:
    return request.app.state.manage_users


def _redirect_message(path: str, kind: str, message: str) -> RedirectResponse:
    query = urlencode({kind: message})
    return RedirectResponse(url=f"{path}?{query}", status_code=303)


@router.get("/", response_class=HTMLResponse)
def users_index(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    error: str | None = None,
    success: str | None = None,
) -> HTMLResponse:
    """List user accounts for administrators."""
    users = _users_uc(request).list_users()
    return render_page(
        request,
        "users/users.html",
        {
            "title": "User Management",
            "users": users,
            "error": error,
            "success": success,
        },
        principal=principal,
    )


@router.post("/add", response_class=RedirectResponse)
def users_add(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
    username: str = Form(""),
    password: str = Form(""),
    confirm_password: str = Form(""),
    full_name: str = Form(""),
    email: str = Form(""),
    role: str = Form("staff"),
    enabled: str | None = Form(None),
) -> RedirectResponse:
    """Create a user with Argon2id password hashing and policy validation."""
    verify_csrf_token(request, principal, csrf_token)
    if password != confirm_password:
        return _redirect_message("/user-management", "error", "Password confirmation does not match.")

    try:
        _users_uc(request).create_user(
            CreateUserCommand(
                username=username.strip(),
                password=password,
                full_name=full_name.strip() or None,
                email=email.strip() or None,
                role=role or "staff",
                enabled=enabled == "1",
            )
        )
    except (WeakPassword, InvalidUserRole, UserAlreadyExists) as exc:
        return _redirect_message("/user-management", "error", str(exc))

    return _redirect_message("/user-management", "success", "User created successfully")


@router.get("/edit/{user_id}", response_model=None)
def users_edit_form(
    user_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    error: str | None = None,
) -> HTMLResponse | RedirectResponse:
    """Render the edit-user form."""
    user = _users_uc(request).get_user(user_id)
    if user is None:
        return _redirect_message("/user-management", "error", "User not found")
    return render_page(
        request,
        "users/edit.html",
        {"title": "Edit User", "edit_user": user, "error": error},
        principal=principal,
    )


@router.post("/edit/{user_id}", response_class=RedirectResponse)
def users_edit_submit(
    user_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
    username: str = Form(""),
    full_name: str = Form(""),
    email: str = Form(""),
    role: str = Form("staff"),
    password: str = Form(""),
    confirm_password: str = Form(""),
    enabled: str | None = Form(None),
) -> RedirectResponse:
    """Update user profile, role, status, or Argon2id password."""
    verify_csrf_token(request, principal, csrf_token)
    trimmed_password = password.strip()
    trimmed_confirm = confirm_password.strip()
    edit_path = f"/user-management/edit/{user_id}"

    if trimmed_password:
        if trimmed_password != trimmed_confirm:
            return _redirect_message(edit_path, "error", "Password confirmation does not match.")
    elif trimmed_confirm:
        return _redirect_message(edit_path, "error", "Please enter new password before confirming.")

    try:
        updated = _users_uc(request).update_user(
            user_id,
            UpdateUserCommand(
                username=username.strip(),
                password=trimmed_password or None,
                full_name=full_name.strip() or None,
                email=email.strip() or None,
                role=role or "staff",
                enabled=enabled == "1",
                clear_full_name=not full_name.strip(),
                clear_email=not email.strip(),
            ),
        )
    except (WeakPassword, InvalidUserRole, UserAlreadyExists) as exc:
        return _redirect_message(edit_path, "error", str(exc))

    if updated is None:
        return _redirect_message("/user-management", "error", "User not found")
    return _redirect_message("/user-management", "success", "User updated successfully")


@router.post("/toggle/{user_id}", response_class=RedirectResponse)
def users_toggle(
    user_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
) -> RedirectResponse:
    """Enable or disable a user account (blocking self-disable)."""
    verify_csrf_token(request, principal, csrf_token)
    try:
        toggled = _users_uc(request).toggle_user_enabled(
            user_id,
            acting_user_id=principal.user_id,
        )
    except CannotManageOwnAccount as exc:
        return _redirect_message("/user-management", "error", str(exc))
    if toggled is None:
        return _redirect_message("/user-management", "error", "User not found")
    return _redirect_message("/user-management", "success", "User status updated")


@router.post("/delete/{user_id}", response_class=RedirectResponse)
def users_delete(
    user_id: int,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_web_admin)],
    csrf_token: str = Form(""),
) -> RedirectResponse:
    """Delete a user account (blocking self-delete)."""
    verify_csrf_token(request, principal, csrf_token)
    try:
        deleted = _users_uc(request).delete_user(
            user_id,
            acting_user_id=principal.user_id,
        )
    except CannotManageOwnAccount as exc:
        return _redirect_message("/user-management", "error", str(exc))
    if not deleted:
        return _redirect_message("/user-management", "error", "User not found")
    return _redirect_message("/user-management", "success", "User deleted successfully")
