import re
from dataclasses import dataclass
from typing import Optional, Set

from fastapi import Header, HTTPException

VALID_ROLES: Set[str] = {
    "DEMO_VISITOR",
    "REQUESTER",
    "APPROVER",
    "ADMIN",
    "AUDITOR",
    "SERVICE_AGENT",
}

ROLE_PERMISSIONS = {
    "DEMO_VISITOR": {
        "workspace:read",
        "procure:create",
        "order:decide",
        "invoice:audit",
        "treasury:write",
        "policy:write",
        "box:probe",
        "box:import",
        "archive:retry",
    },
    "REQUESTER": {
        "workspace:read",
        "procure:create",
        "invoice:audit",
    },
    "APPROVER": {
        "workspace:read",
        "procure:create",
        "order:decide",
        "invoice:audit",
    },
    "ADMIN": {
        "workspace:read",
        "procure:create",
        "order:decide",
        "invoice:audit",
        "treasury:write",
        "policy:write",
        "box:probe",
        "box:import",
        "archive:retry",
    },
    "AUDITOR": {
        "workspace:read",
    },
    "SERVICE_AGENT": {
        "workspace:read",
        "procure:create",
        "invoice:audit",
    },
}


@dataclass(frozen=True)
class ActorContext:
    workspace_id: str
    role: str
    actor_id: str
    is_demo_workspace: bool


def _sanitize_workspace_id(ws: Optional[str]) -> str:
    if not ws or not ws.strip():
        return "demo"
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]", "", ws.strip())[:48]
    return cleaned or "demo"


def get_actor_context(
    x_workspace_id: Optional[str] = Header(default="demo", alias="X-Workspace-Id"),
    x_actor_role: Optional[str] = Header(default=None, alias="X-Actor-Role"),
    x_actor_id: Optional[str] = Header(default=None, alias="X-Actor-Id"),
) -> ActorContext:
    ws = _sanitize_workspace_id(x_workspace_id)
    is_demo = ws == "demo" or ws.startswith("demo-")

    if x_actor_role is None or not x_actor_role.strip():
        # Public unauthenticated access is strictly scoped to isolated demo workspace as DEMO_VISITOR;
        # non-demo workspaces require explicit authenticated role.
        if not is_demo:
            raise HTTPException(
                status_code=401,
                detail={
                    "code": "UNAUTHENTICATED",
                    "message": "Authentication role header (X-Actor-Role) is required for non-demo workspaces.",
                    "retryable": False,
                },
            )
        role = "DEMO_VISITOR"
    else:
        role = x_actor_role.strip().upper()
        if role not in VALID_ROLES:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "INVALID_ROLE",
                    "message": f"Role '{role}' is not permitted.",
                    "retryable": False,
                },
            )
        # DEMO_VISITOR cannot access non-demo private workspaces
        if role == "DEMO_VISITOR" and not is_demo:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "FORBIDDEN_WORKSPACE",
                    "message": "DEMO_VISITOR cannot access non-demo private workspaces.",
                    "retryable": False,
                },
            )

    actor_id = (x_actor_id or f"{role.lower()}@{ws}")[:80]
    return ActorContext(workspace_id=ws, role=role, actor_id=actor_id, is_demo_workspace=is_demo)


def require_permission(actor: ActorContext, permission: str) -> None:
    allowed = ROLE_PERMISSIONS.get(actor.role, set())
    if permission not in allowed:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "FORBIDDEN_ROLE_PERMISSION",
                "message": f"Role '{actor.role}' lacks required permission '{permission}'.",
                "retryable": False,
            },
        )
