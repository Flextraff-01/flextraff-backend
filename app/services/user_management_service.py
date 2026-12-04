"""
User, session, junction-access and audit service.

This is the only auth stack in the backend (B6): the old CustomAuthService was
merged into it. One instance is shared by the whole process (A10).

Design notes
------------
* Explicit column lists everywhere (B5). Secret columns (password hash, TOTP
  secrets, recovery codes) are only read on the auth paths that need them and
  never leave this module.
* Access tokens carry the session id (`sid`). Every request checks the session
  is still active, so logout, deactivation and password changes take effect
  immediately (S9, S12).
* Refresh tokens are opaque, stored only as SHA-256 hashes, and rotated on use.
* `last_login` and the session row are written only after full authentication,
  i.e. after 2FA (B18).
"""

import logging
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pyotp

from app import db
from app.core import security
from app.core.permissions import Role, grant_allowed_for_role
from app.services.token_service import TokenType, create_token, decode_token, expires_in_seconds
from config import settings

logger = logging.getLogger(__name__)

USER_FIELDS = (
    "id,username,full_name,email,role,is_active,last_login,created_at,updated_at,"
    "is_2fa_enabled,must_change_password"
)
AUTH_FIELDS = USER_FIELDS + ",password_hash"
TOTP_FIELDS = USER_FIELDS + ",totp_secret,totp_temp_secret,backup_codes,last_totp_ts"
ACCESS_FIELDS = "id,user_id,junction_id,access_level,granted_at,granted_by"
JUNCTION_FIELDS = (
    "id,junction_name,location,description,latitude,longitude,status,min_time,max_time,"
    "base_cycle_time,yellow_light_duration,static_green_time,created_at,updated_at"
)

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,49}$")


class ServiceError(Exception):
    """An error the API layer maps to an HTTP status."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def normalize_username(username: str) -> str:
    return (username or "").strip().lower()


def validate_username(username: str) -> str:
    name = normalize_username(username)
    if not USERNAME_RE.match(name):
        raise ServiceError(
            422,
            "Username must be 3-50 characters: lowercase letters, digits, '.', '_' or '-'",
        )
    return name


def normalize_email(email: Optional[str]) -> Optional[str]:
    if email is None:
        return None
    email = email.strip().lower()
    return email or None  # empty string would collide on the UNIQUE constraint (B16)


def public_user(row: Dict[str, Any]) -> Dict[str, Any]:
    """Strip anything secret from a users row."""
    return {k: v for k, v in row.items() if k in USER_FIELDS.split(",")}


class UserManagementService:
    # =========================================================================
    # USERS
    # =========================================================================

    async def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        res = await db.run(lambda sb: sb.table("users").select(USER_FIELDS).eq("id", user_id).limit(1).execute())
        return res.data[0] if res.data else None

    async def _get_user_with(self, user_id: int, fields: str) -> Optional[Dict[str, Any]]:
        res = await db.run(lambda sb: sb.table("users").select(fields).eq("id", user_id).limit(1).execute())
        return res.data[0] if res.data else None

    async def list_users(
        self, limit: int, offset: int, search: Optional[str] = None,
        sort: str = "created_at", descending: bool = True,
    ) -> Tuple[List[Dict[str, Any]], int]:
        if sort not in {"created_at", "username", "full_name", "role", "last_login"}:
            sort = "created_at"

        def q(sb):
            query = sb.table("users").select(USER_FIELDS, count="exact")
            if search:
                term = search.replace(",", " ").replace("%", "").strip()
                query = query.or_(f"username.ilike.%{term}%,full_name.ilike.%{term}%,email.ilike.%{term}%")
            return query.order(sort, desc=descending).range(offset, offset + limit - 1).execute()

        res = await db.run(q)
        return res.data or [], res.count or 0

    async def count_active_admins(self) -> int:
        res = await db.run(
            lambda sb: sb.table("users").select("id", count="exact")
            .eq("role", "ADMIN").eq("is_active", True).limit(1).execute()
        )
        return res.count or 0

    async def create_user(
        self, username: str, password: str, full_name: str, role: str,
        email: Optional[str] = None, must_change_password: bool = True,
    ) -> Dict[str, Any]:
        username = validate_username(username)
        if Role.parse(role) is None:
            raise ServiceError(422, "Invalid role")
        problem = security.password_problem(password, username)
        if problem:
            raise ServiceError(422, problem)

        row = {
            "username": username,
            "password_hash": await security.hash_password(password),
            "full_name": full_name.strip(),
            "role": Role.parse(role).name,
            "email": normalize_email(email),
            "is_active": True,
            "must_change_password": must_change_password,
        }
        try:
            res = await db.run(lambda sb: sb.table("users").insert(row).execute())
        except db.DatabaseConflict as exc:
            raise ServiceError(409, "A user with this username or email already exists") from exc
        if not res.data:
            raise ServiceError(500, "User was not created")
        logger.info("Created user id=%s role=%s", res.data[0]["id"], row["role"])
        return public_user(res.data[0])

    async def create_user_with_junctions(
        self, actor: Dict[str, Any], *, username: str, password: str, full_name: str,
        role: str, email: Optional[str], junction_ids: List[int], access_level: Optional[str],
    ) -> Dict[str, Any]:
        """Create a user and their junction grants as one unit (F12).

        PostgREST has no multi-statement transactions, so a failed grant rolls
        back by deleting the user that was just created.
        """
        level = access_level or ("OBSERVER" if Role.parse(role) == Role.OBSERVER else "OPERATOR")
        if junction_ids and not grant_allowed_for_role(role, level):
            raise ServiceError(422, f"A {role} user cannot be given {level} access")
        if junction_ids:
            await self._assert_junctions_exist(junction_ids)

        user = await self.create_user(username, password, full_name, role, email)
        try:
            if junction_ids:
                rows = [
                    {"user_id": user["id"], "junction_id": j, "access_level": level, "granted_by": actor["id"]}
                    for j in sorted(set(junction_ids))
                ]
                await db.run(lambda sb: sb.table("user_junctions").insert(rows).execute())
        except Exception as exc:
            await db.run(lambda sb: sb.table("users").delete().eq("id", user["id"]).execute())
            raise ServiceError(500, "Could not assign junctions; the user was not created") from exc

        await self.log_audit(
            actor["id"], "CREATE_USER", f"user_{user['id']}",
            details={"username": user["username"], "role": user["role"], "junction_ids": junction_ids,
                     "access_level": level if junction_ids else None},
        )
        user["junctions"] = await self.get_user_junction_records(user["id"])
        return user

    async def update_user(self, actor: Dict[str, Any], user_id: int, changes: Dict[str, Any]) -> Dict[str, Any]:
        target = await self.get_user(user_id)
        if not target:
            raise ServiceError(404, "User not found")

        update: Dict[str, Any] = {}
        if changes.get("full_name") is not None:
            update["full_name"] = changes["full_name"].strip()
        if "email" in changes and changes["email"] is not None:
            update["email"] = normalize_email(changes["email"])
        if changes.get("role") is not None:
            new_role = Role.parse(changes["role"])
            if new_role is None:
                raise ServiceError(422, "Invalid role")
            update["role"] = new_role.name
        if changes.get("is_active") is not None:
            update["is_active"] = bool(changes["is_active"])

        update = {k: v for k, v in update.items() if target.get(k) != v}
        if not update:
            return target  # nothing changed is not "not found" (A8)

        # Guard rails (B10, F20)
        demoting = target["role"] == "ADMIN" and update.get("role", "ADMIN") != "ADMIN"
        deactivating = target["is_active"] and update.get("is_active") is False
        if user_id == actor["id"] and (demoting or deactivating):
            raise ServiceError(400, "You cannot demote or deactivate your own account")
        if target["role"] == "ADMIN" and target["is_active"] and (demoting or deactivating):
            if await self.count_active_admins() <= 1:
                raise ServiceError(400, "This is the last active admin; promote another admin first")

        if update.get("role") and update["role"] != target["role"]:
            # Grants must stay consistent with the new role (A7)
            if update["role"] == "OBSERVER":
                await db.run(
                    lambda sb: sb.table("user_junctions").update({"access_level": "OBSERVER"})
                    .eq("user_id", user_id).execute()
                )

        try:
            res = await db.run(lambda sb: sb.table("users").update(update).eq("id", user_id).execute())
        except db.DatabaseConflict as exc:
            raise ServiceError(409, "Email already in use") from exc
        if update.get("is_active") is False or "role" in update:
            await self.revoke_all_sessions(user_id)

        await self.log_audit(actor["id"], "UPDATE_USER", f"user_{user_id}", details=update)
        return public_user(res.data[0]) if res.data else await self.get_user(user_id)

    async def admin_set_password(
        self, actor: Dict[str, Any], user_id: int, new_password: str, actor_password: Optional[str],
    ) -> None:
        target = await self.get_user(user_id)
        if not target:
            raise ServiceError(404, "User not found")
        # Resetting another admin's password needs the acting admin's own password (B10)
        if target["role"] == "ADMIN" and target["id"] != actor["id"]:
            if not actor_password or not await self.check_password(actor["id"], actor_password):
                raise ServiceError(403, "Confirm with your own password to reset another admin's password")
        problem = security.password_problem(new_password, target["username"])
        if problem:
            raise ServiceError(422, problem)
        await self._write_password(user_id, new_password, must_change=target["id"] != actor["id"])
        await self.log_audit(actor["id"], "RESET_PASSWORD", f"user_{user_id}")

    async def change_own_password(self, user: Dict[str, Any], current: str, new: str) -> None:
        if not await self.check_password(user["id"], current):
            raise ServiceError(400, "Current password is incorrect")
        if current == new:
            raise ServiceError(422, "New password must differ from the current one")
        problem = security.password_problem(new, user["username"])
        if problem:
            raise ServiceError(422, problem)
        await self._write_password(user["id"], new, must_change=False, keep_session=user.get("token_data", {}).get("sid"))
        await self.log_audit(user["id"], "CHANGE_OWN_PASSWORD", f"user_{user['id']}")

    async def check_password(self, user_id: int, password: str) -> bool:
        row = await self._get_user_with(user_id, AUTH_FIELDS)
        return await security.verify_password(password, row["password_hash"] if row else None)

    async def _write_password(
        self, user_id: int, password: str, must_change: bool, keep_session: Optional[int] = None,
    ) -> None:
        hashed = await security.hash_password(password)
        await db.run(
            lambda sb: sb.table("users")
            .update({"password_hash": hashed, "must_change_password": must_change})
            .eq("id", user_id).execute()
        )
        await self.revoke_all_sessions(user_id, except_session=keep_session)  # S12

    # =========================================================================
    # AUTHENTICATION AND SESSIONS
    # =========================================================================

    async def authenticate(self, username: str, password: str) -> Optional[Dict[str, Any]]:
        """Return the public user on a correct password, else None. Never logs credentials (S1)."""
        name = normalize_username(username)
        res = await db.run(
            lambda sb: sb.table("users").select(AUTH_FIELDS).eq("username", name).eq("is_active", True)
            .limit(1).execute()
        )
        row = res.data[0] if res.data else None
        ok = await security.verify_password(password, row["password_hash"] if row else None)
        if not ok or row is None:
            logger.info("Login failed%s", f" user_id={row['id']}" if row else " (unknown user)")
            return None
        logger.info("Password check OK user_id=%s", row["id"])
        return public_user(row)

    async def create_session(
        self, user: Dict[str, Any], ip_address: Optional[str] = None, user_agent: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Issue tokens after FULL authentication (password + 2FA)."""
        refresh = security.new_opaque_token()
        session_secret = security.new_opaque_token()
        expires = _now() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
        row = {
            "user_id": user["id"],
            "session_token": security.hash_token(session_secret),
            "refresh_token": security.hash_token(refresh),
            "expires_at": _iso(expires),
            "ip_address": ip_address,
            "user_agent": (user_agent or "")[:300] or None,
            "is_active": True,
        }
        res = await db.run(lambda sb: sb.table("user_sessions").insert(row).execute())
        sid = res.data[0]["id"]
        await db.run(
            lambda sb: sb.table("users").update({"last_login": _iso(_now())}).eq("id", user["id"]).execute()
        )
        # Housekeeping for this user only; the global purge runs in the maintenance task
        await db.run(
            lambda sb: sb.table("user_sessions").delete().eq("user_id", user["id"])
            .lt("expires_at", _iso(_now())).execute()
        )
        await self.log_audit(user["id"], "LOGIN", "session", ip_address=ip_address)
        return self._token_response(user, sid, refresh)

    def _token_response(self, user: Dict[str, Any], sid: int, refresh: str) -> Dict[str, Any]:
        access = create_token(TokenType.ACCESS, user["id"], {"sid": sid, "role": user["role"]})
        return {
            "access_token": access,
            "refresh_token": refresh,  # the API layer moves this into an httpOnly cookie
            "token_type": "bearer",
            "expires_in": expires_in_seconds(TokenType.ACCESS),
            "must_change_password": bool(user.get("must_change_password")),
            "user": {
                "id": user["id"],
                "username": user["username"],
                "full_name": user["full_name"],
                "role": user["role"],
                "must_change_password": bool(user.get("must_change_password")),
            },
        }

    async def verify_access_token(self, token: str) -> Optional[Dict[str, Any]]:
        payload = decode_token(token, TokenType.ACCESS)
        if not payload or "sid" not in payload:
            return None
        sid = int(payload["sid"])
        user_id = int(payload["sub"])
        res = await db.run(
            lambda sb: sb.table("user_sessions")
            .select(f"id,is_active,expires_at,user_id,users({USER_FIELDS})")
            .eq("id", sid).eq("user_id", user_id).limit(1).execute()
        )
        if not res.data:
            return None
        session = res.data[0]
        user = session.get("users")
        if not session["is_active"] or not user or not user.get("is_active"):
            return None
        if datetime.fromisoformat(session["expires_at"]) <= _now():
            return None
        user = dict(user)
        user["token_data"] = payload
        return user

    async def refresh_session(self, refresh_token: str) -> Optional[Dict[str, Any]]:
        """Rotate the refresh token and issue a new access token."""
        if not refresh_token:
            return None
        hashed = security.hash_token(refresh_token)
        res = await db.run(
            lambda sb: sb.table("user_sessions")
            .select(f"id,is_active,expires_at,users({USER_FIELDS})")
            .eq("refresh_token", hashed).limit(1).execute()
        )
        if not res.data:
            return None
        session = res.data[0]
        user = session.get("users")
        if (
            not session["is_active"] or not user or not user.get("is_active")
            or datetime.fromisoformat(session["expires_at"]) <= _now()
        ):
            return None
        new_refresh = security.new_opaque_token()
        rotated = await db.run(
            lambda sb: sb.table("user_sessions")
            .update({"refresh_token": security.hash_token(new_refresh), "last_used": _iso(_now())})
            .eq("id", session["id"]).eq("refresh_token", hashed).execute()
        )
        if not rotated.data:
            return None  # lost a race with a concurrent refresh of the same token
        return self._token_response(user, session["id"], new_refresh)

    async def logout(self, user: Dict[str, Any]) -> None:
        sid = user.get("token_data", {}).get("sid")
        if sid is not None:
            await db.run(
                lambda sb: sb.table("user_sessions").update({"is_active": False}).eq("id", sid).execute()
            )
        await self.log_audit(user["id"], "LOGOUT", "session")

    async def revoke_all_sessions(self, user_id: int, except_session: Optional[int] = None) -> None:
        def q(sb):
            query = sb.table("user_sessions").update({"is_active": False}).eq("user_id", user_id)
            if except_session is not None:
                query = query.neq("id", except_session)
            return query.execute()

        await db.run(q)

    async def purge_expired_sessions(self) -> None:
        cutoff = _iso(_now())
        await db.run(lambda sb: sb.table("user_sessions").delete().lt("expires_at", cutoff).execute())
        await db.run(lambda sb: sb.table("user_sessions").delete().eq("is_active", False).execute())

    # =========================================================================
    # TWO-FACTOR (TOTP)
    # =========================================================================

    async def get_user_for_2fa(self, user_id: int) -> Optional[Dict[str, Any]]:
        row = await self._get_user_with(user_id, TOTP_FIELDS)
        if not row or not row.get("is_active"):
            return None
        return row

    async def store_temp_totp_secret(self, user_id: int, secret: str) -> None:
        enc = security.encrypt_secret(secret)
        await db.run(lambda sb: sb.table("users").update({"totp_temp_secret": enc}).eq("id", user_id).execute())

    def temp_secret(self, row: Dict[str, Any]) -> Optional[str]:
        return security.decrypt_secret(row.get("totp_temp_secret"))

    async def verify_totp(self, row: Dict[str, Any], code: str, secret: Optional[str] = None) -> bool:
        """Check a TOTP code and reject reuse of a code already accepted (S10 replay)."""
        secret = secret or security.decrypt_secret(row.get("totp_secret"))
        if not secret or not code:
            return False
        totp = pyotp.TOTP(secret)
        now = time.time()
        for offset in (-1, 0, 1):
            t = now + offset * totp.interval
            if security.constant_time_equals(totp.at(t), code):
                step = int(t // totp.interval)
                last = row.get("last_totp_ts")
                if last is not None and step <= int(last):
                    return False
                res = await db.run(
                    lambda sb, step=step: sb.table("users").update({"last_totp_ts": step}).eq("id", row["id"])
                    .or_(f"last_totp_ts.is.null,last_totp_ts.lt.{step}").execute()
                )
                return bool(res.data)
        return False

    async def enable_totp(self, user_id: int, secret: str) -> List[str]:
        """Activate 2FA and return freshly generated recovery codes (shown once)."""
        codes = security.new_recovery_codes()
        await db.run(
            lambda sb: sb.table("users").update({
                "totp_secret": security.encrypt_secret(secret),
                "totp_temp_secret": None,
                "is_2fa_enabled": True,
                "backup_codes": [security.hash_recovery_code(c) for c in codes],
            }).eq("id", user_id).execute()
        )
        await self.log_audit(user_id, "ENABLE_2FA", f"user_{user_id}")
        return codes

    async def use_recovery_code(self, row: Dict[str, Any], code: str) -> bool:
        hashes = list(row.get("backup_codes") or [])
        candidate = security.hash_recovery_code(code)
        if candidate not in hashes:
            return False
        hashes.remove(candidate)
        res = await db.run(
            lambda sb: sb.table("users").update({"backup_codes": hashes}).eq("id", row["id"])
            .contains("backup_codes", [candidate]).execute()
        )
        if res.data:
            await self.log_audit(row["id"], "USE_RECOVERY_CODE", f"user_{row['id']}",
                                 details={"remaining": len(hashes)})
        return bool(res.data)

    async def disable_totp(self, user_id: int, actor_id: int) -> None:
        await db.run(
            lambda sb: sb.table("users").update({
                "totp_secret": None, "totp_temp_secret": None, "is_2fa_enabled": False,
                "backup_codes": None, "last_totp_ts": None,
            }).eq("id", user_id).execute()
        )
        await self.revoke_all_sessions(user_id)
        action = "DISABLE_2FA" if actor_id == user_id else "ADMIN_RESET_2FA"
        await self.log_audit(actor_id, action, f"user_{user_id}")

    # =========================================================================
    # JUNCTION ACCESS
    # =========================================================================

    async def get_user_junction_records(self, user_id: int) -> List[Dict[str, Any]]:
        res = await db.run(
            lambda sb: sb.table("user_junctions").select(ACCESS_FIELDS).eq("user_id", user_id)
            .order("junction_id").execute()
        )
        return res.data or []

    async def _assert_junctions_exist(self, junction_ids: List[int]) -> None:
        ids = sorted(set(junction_ids))
        res = await db.run(lambda sb: sb.table("traffic_junctions").select("id").in_("id", ids).execute())
        found = {r["id"] for r in res.data or []}
        missing = [j for j in ids if j not in found]
        if missing:
            raise ServiceError(404, f"Junction(s) not found: {missing}")

    async def grant_access(
        self, actor: Dict[str, Any], user_id: int, junction_ids: List[int], access_level: str,
    ) -> List[Dict[str, Any]]:
        target = await self.get_user(user_id)
        if not target:
            raise ServiceError(404, "User not found")
        if not grant_allowed_for_role(target["role"], access_level):
            raise ServiceError(422, f"A {target['role']} user cannot be given {access_level} access")
        await self._assert_junctions_exist(junction_ids)
        rows = [
            {"user_id": user_id, "junction_id": j, "access_level": access_level, "granted_by": actor["id"]}
            for j in sorted(set(junction_ids))
        ]
        res = await db.run(
            lambda sb: sb.table("user_junctions").upsert(rows, on_conflict="user_id,junction_id").execute()
        )
        await self.log_audit(actor["id"], "GRANT_JUNCTION_ACCESS", f"user_{user_id}",
                             details={"junction_ids": junction_ids, "access_level": access_level})
        return res.data or []

    async def revoke_access(self, actor: Dict[str, Any], user_id: int, junction_ids: List[int]) -> List[int]:
        """Return the junction ids whose grant was actually removed (A6)."""
        if not await self.get_user(user_id):
            raise ServiceError(404, "User not found")
        ids = sorted(set(junction_ids))
        res = await db.run(
            lambda sb: sb.table("user_junctions").delete().eq("user_id", user_id).in_("junction_id", ids).execute()
        )
        removed = sorted(r["junction_id"] for r in res.data or [])
        if removed:
            await self.log_audit(actor["id"], "REVOKE_JUNCTION_ACCESS", f"user_{user_id}",
                                 details={"junction_ids": removed})
        return removed

    # =========================================================================
    # JUNCTIONS (admin)
    # =========================================================================

    async def list_junctions(
        self, limit: int, offset: int, search: Optional[str] = None, include_inactive: bool = False,
    ) -> Tuple[List[Dict[str, Any]], int]:
        def q(sb):
            query = sb.table("traffic_junctions").select(JUNCTION_FIELDS, count="exact")
            if not include_inactive:
                query = query.neq("status", "decommissioned")
            if search:
                term = search.replace(",", " ").replace("%", "").strip()
                query = query.or_(f"junction_name.ilike.%{term}%,location.ilike.%{term}%")
            return query.order("id", desc=True).range(offset, offset + limit - 1).execute()

        res = await db.run(q)
        return res.data or [], res.count or 0

    async def get_junction(self, junction_id: int) -> Optional[Dict[str, Any]]:
        res = await db.run(
            lambda sb: sb.table("traffic_junctions").select(JUNCTION_FIELDS).eq("id", junction_id).limit(1).execute()
        )
        return res.data[0] if res.data else None

    async def create_junction(self, actor: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
        row = {k: v for k, v in data.items() if v is not None}
        if "city" in row:
            row["location"] = row.pop("city")
        try:
            res = await db.run(lambda sb: sb.table("traffic_junctions").insert(row).execute())
        except db.DatabaseConflict as exc:
            raise ServiceError(409, "A junction with this name already exists in this location") from exc
        junction = res.data[0]
        await self.log_audit(actor["id"], "CREATE_JUNCTION", f"junction_{junction['id']}",
                             junction_id=junction["id"], details={"junction_name": junction["junction_name"]})
        return junction

    async def update_junction(self, actor: Dict[str, Any], junction_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
        current = await self.get_junction(junction_id)
        if not current:
            raise ServiceError(404, "Junction not found")
        row = dict(data)
        if "city" in row:
            row["location"] = row.pop("city")
        row = {k: v for k, v in row.items() if current.get(k) != v}
        if not row:
            return current
        lo = row.get("min_time", current["min_time"])
        hi = row.get("max_time", current["max_time"])
        if lo is not None and hi is not None and lo > hi:
            raise ServiceError(422, "min_time must not exceed max_time")
        row["updated_at"] = _iso(_now())
        try:
            res = await db.run(lambda sb: sb.table("traffic_junctions").update(row).eq("id", junction_id).execute())
        except db.DatabaseConflict as exc:
            raise ServiceError(409, "A junction with this name already exists in this location") from exc
        await self.log_audit(actor["id"], "UPDATE_JUNCTION", f"junction_{junction_id}",
                             junction_id=junction_id, details={k: v for k, v in row.items() if k != "updated_at"})
        return res.data[0]

    async def decommission_junction(self, actor: Dict[str, Any], junction_id: int) -> None:
        """Soft delete: cycles, readings and logs keep their history (B12)."""
        res = await db.run(
            lambda sb: sb.table("traffic_junctions")
            .update({"status": "decommissioned", "updated_at": _iso(_now())})
            .eq("id", junction_id).neq("status", "decommissioned").execute()
        )
        if not res.data:
            raise ServiceError(404, "Junction not found")
        await self.log_audit(actor["id"], "DECOMMISSION_JUNCTION", f"junction_{junction_id}", junction_id=junction_id)

    # =========================================================================
    # AUDIT
    # =========================================================================

    async def log_audit(
        self, user_id: Optional[int], action: str, resource: str, *,
        junction_id: Optional[int] = None, details: Optional[Dict[str, Any]] = None,
        ip_address: Optional[str] = None,
    ) -> None:
        """Append to user_audit_logs (append-only at the DB level, O10).

        A failed audit write is logged at ERROR so it reaches alerting; the
        user's action itself is not rolled back.
        """
        row = {
            "user_id": user_id, "junction_id": junction_id, "action": action,
            "resource": resource, "details": details, "ip_address": ip_address,
        }
        try:
            await db.run(lambda sb: sb.table("user_audit_logs").insert(row).execute())
        except Exception:
            logger.error("AUDIT WRITE FAILED action=%s resource=%s user_id=%s", action, resource, user_id)


_service: Optional[UserManagementService] = None


def get_user_service() -> UserManagementService:
    """Process-wide singleton, usable as a FastAPI dependency (A10)."""
    global _service
    if _service is None:
        _service = UserManagementService()
    return _service
