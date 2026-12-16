"""Read security-group SIDs from an operator-approved AD domain over LDAPS."""

import asyncio
import logging
import os
import re
import ssl
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from ldap3 import BASE, NONE, SUBTREE, Connection, Server, Tls
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from db.engine import get_session
from db.repositories import WorkspaceConfigRepo

logger = logging.getLogger(__name__)
_PREFIX = "OPENRAG_SHAREPOINT_AD_"
_SETTINGS_SECTION = "sharepoint_onprem_directory"
_WINDOWS_USER = re.compile(r"i:0#\.w\|([^\\]+)\\([^\\]+)", re.IGNORECASE)


def _sid(raw: bytes) -> str:
    if len(raw) < 8 or raw[0] != 1 or not 1 <= raw[1] <= 15 or len(raw) != 8 + raw[1] * 4:
        raise ValueError("Invalid AD SID")
    authority = int.from_bytes(raw[2:8], "big")
    parts = [int.from_bytes(raw[i : i + 4], "little") for i in range(8, len(raw), 4)]
    return "S-1-" + "-".join(map(str, [authority, *parts]))


def _setting(name: str) -> str:
    return os.environ.get(_PREFIX + name, "").strip()


def _approved_profile() -> dict[str, str] | None:
    origin, domain = _setting("ORIGIN"), _setting("DOMAIN")
    approved_origins = os.environ.get("OPENRAG_SHAREPOINT_ALLOWED_ORIGINS", "")
    origins = {
        item.strip().rstrip("/").lower() for item in approved_origins.replace("\n", ",").split(",")
    }
    if origin not in origins or not origin.startswith("https://") or not domain:
        return None
    try:
        url = urlsplit(origin)
        if not url.hostname or url.username or url.password or origin != f"https://{url.netloc}":
            return None
    except ValueError:
        return None
    if not all(map(_setting, ("HOST", "BASE_DN", "BIND_DN", "PASSWORD_FILE"))):
        return None
    return {"origin": origin, "domain": domain}


async def _profile_enabled(session: AsyncSession, profile: dict[str, str]) -> bool:
    saved = await WorkspaceConfigRepo(session).get_section(_SETTINGS_SECTION)
    return saved == {"profile": profile}


async def get_directory_settings(session: AsyncSession) -> dict:
    profile = _approved_profile()
    return {
        "profile": profile,
        "enabled": profile is not None and await _profile_enabled(session, profile),
    }


async def save_directory_settings(
    session: AsyncSession, profile: object, actor_user_id: str | None
) -> dict:
    approved = _approved_profile()
    if profile is not None and (approved is None or profile != approved):
        raise ValueError("Unapproved SharePoint directory profile")
    await WorkspaceConfigRepo(session).upsert(
        _SETTINGS_SECTION, {"profile": profile}, actor_user_id=actor_user_id
    )
    await session.commit()
    return {"profile": approved, "enabled": profile is not None}


def _connection() -> Connection:
    host = _setting("HOST")
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
        raise ValueError("Invalid SharePoint AD hostname")
    password = Path(_setting("PASSWORD_FILE")).read_text(encoding="utf-8").rstrip("\r\n")
    if not password:
        raise ValueError("Empty directory bind password")
    tls = Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=_setting("CA_BUNDLE") or None)
    server = Server(host, port=636, use_ssl=True, tls=tls, connect_timeout=5, get_info=NONE)
    return Connection(
        server,
        user=_setting("BIND_DN"),
        password=password,
        auto_referrals=False,
        auto_range=False,
        raise_exceptions=True,
        receive_timeout=5,
    )


def test_directory_connection() -> bool:
    if _approved_profile() is None:
        return False
    try:
        with _connection() as connection:
            return bool(
                connection.search(
                    _setting("BASE_DN"),
                    "(objectClass=*)",
                    search_scope=BASE,
                    attributes=["1.1"],
                    time_limit=5,
                )
                and len(connection.entries) == 1
            )
    except (LDAPException, OSError, ValueError):
        logger.error("Could not verify SharePoint AD directory connection")
        return False


async def current_user_group_claims(origin: str, login: str | None) -> list[str]:
    profile = _approved_profile()
    if profile is None or profile["origin"] != origin or not login:
        return []
    match = _WINDOWS_USER.fullmatch(login)
    if match is None:
        return []
    domain, account = match.groups()
    if domain.casefold() != profile["domain"].casefold():
        return []

    try:
        async with asynccontextmanager(get_session)() as session:
            if not await _profile_enabled(session, profile):
                return []
    except SQLAlchemyError:
        logger.error("Could not read SharePoint AD directory settings")
        return []
    return await asyncio.to_thread(_read_group_claims, account)


def _read_group_claims(account: str) -> list[str]:
    try:
        with _connection() as connection:
            # Resolve the account named by authenticated SharePoint currentuser,
            # not an OpenRAG email or a username supplied by the connector form.
            user_filter = (
                "(&(objectCategory=person)(objectClass=user)"
                f"(sAMAccountName={escape_filter_chars(account)})"
                "(!(userAccountControl:1.2.840.113556.1.4.803:=2)))"
            )
            connection.search(
                _setting("BASE_DN"),
                user_filter,
                search_scope=SUBTREE,
                attributes=["objectSid"],
                size_limit=2,
                time_limit=5,
            )
            if len(connection.entries) != 1:
                return []
            entry = connection.entries[0]
            user_sids = entry.entry_raw_attributes.get("objectSid", [])
            if len(user_sids) != 1:
                return []
            user_sid = _sid(user_sids[0])
            if not re.fullmatch(r"S-1-5-21-\d+-\d+-\d+-\d+", user_sid):
                return []
            domain_sid = user_sid.rsplit("-", 1)[0]
            # AD computes transitive security-enabled group membership here.
            connection.search(
                entry.entry_dn,
                user_filter,
                search_scope=BASE,
                attributes=["objectSid", "tokenGroups"],
                time_limit=5,
            )
            if len(connection.entries) != 1:
                return []
            result = connection.entries[0].entry_raw_attributes
            if result.get("objectSid") != user_sids or "tokenGroups" not in result:
                return []
            # Built-in SIDs are reused across machines. Foreign domains are
            # outside the configured trust boundary for this farm.
            groups = (_sid(raw) for raw in result["tokenGroups"])
            return [
                f"c:0+.w|{sid.lower()}" for sid in groups if sid.rsplit("-", 1)[0] == domain_sid
            ]
    except (LDAPException, OSError, ValueError):
        # Keep direct and site-group access. Never log bind material or use a
        # previous directory answer after a failed lookup.
        logger.error("Could not resolve SharePoint AD authorization groups")
        return []
