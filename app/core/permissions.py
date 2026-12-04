"""
Roles and junction-level permissions (S7, S8, B7, A7).

Permission matrix
-----------------
                         ADMIN   OPERATOR (OPERATOR grant)   OPERATOR (OBSERVER grant) / OBSERVER
read junction data        all     assigned                    assigned
change signal controls    all     assigned                    -
enable/disable scanners   all     assigned                    -
junction CRUD, users      yes     -                           -

A user's effective level on a junction is the lower of their role and the
access level of the grant, so an OBSERVER user can never act as OPERATOR even
if a grant says so. Grants are read from the database on every check, so a
revoked grant takes effect immediately rather than when the token expires.
"""

from enum import IntEnum
from typing import List, Optional

from app import db


class Role(IntEnum):
    OBSERVER = 1
    OPERATOR = 2
    ADMIN = 3

    @classmethod
    def parse(cls, value: Optional[str]) -> Optional["Role"]:
        try:
            return cls[str(value).strip().upper()]
        except KeyError:
            return None


ROLE_NAMES = [r.name for r in Role]
ACCESS_LEVELS = [Role.OPERATOR.name, Role.OBSERVER.name]


def role_of(user: dict) -> Optional[Role]:
    return Role.parse(user.get("role"))


def is_admin(user: dict) -> bool:
    return role_of(user) == Role.ADMIN


def has_role(user: dict, minimum: Role) -> bool:
    role = role_of(user)
    return role is not None and role >= minimum


def grant_allowed_for_role(user_role: Optional[str], access_level: str) -> bool:
    """An access level may never exceed the user's role (A7)."""
    role = Role.parse(user_role)
    level = Role.parse(access_level)
    if role is None or level is None or level == Role.ADMIN:
        return False
    if role == Role.ADMIN:
        return False  # admins already see everything; a grant would be misleading
    return level <= role


async def effective_level(user: dict, junction_id: int) -> Optional[Role]:
    """The user's effective permission on one junction, or None for no access."""
    role = role_of(user)
    if role is None:
        return None
    if role == Role.ADMIN:
        return Role.ADMIN
    rows = await db.run(
        lambda sb: sb.table("user_junctions")
        .select("access_level")
        .eq("user_id", user["id"])
        .eq("junction_id", junction_id)
        .limit(1)
        .execute()
    )
    if not rows.data:
        return None
    level = Role.parse(rows.data[0]["access_level"])
    return min(level, role) if level is not None else None


async def accessible_junction_ids(user: dict) -> Optional[List[int]]:
    """Junction ids the user may read, or None meaning all (admins)."""
    if is_admin(user):
        return None
    rows = await db.run(
        lambda sb: sb.table("user_junctions").select("junction_id").eq("user_id", user["id"]).execute()
    )
    return [r["junction_id"] for r in (rows.data or [])]
