"""Read security-group SIDs from an operator-approved AD domain over LDAPS."""

import logging
import os
import re
import ssl
from pathlib import Path

from ldap3 import BASE, NONE, SUBTREE, Connection, Server, Tls
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars

logger = logging.getLogger(__name__)
_PREFIX = "OPENRAG_SHAREPOINT_AD_"
_WINDOWS_USER = re.compile(r"i:0#\.w\|([^\\]+)\\([^\\]+)", re.IGNORECASE)


def _sid(raw: bytes) -> str:
    if len(raw) < 8 or raw[0] != 1 or not 1 <= raw[1] <= 15 or len(raw) != 8 + raw[1] * 4:
        raise ValueError("Invalid AD SID")
    authority = int.from_bytes(raw[2:8], "big")
    parts = [int.from_bytes(raw[i : i + 4], "little") for i in range(8, len(raw), 4)]
    return "S-1-" + "-".join(map(str, [authority, *parts]))


def current_user_group_claims(origin: str, login: str | None) -> list[str]:
    def setting(name: str) -> str:
        return os.environ.get(_PREFIX + name, "").strip()

    if not origin.startswith("https://") or setting("ORIGIN") != origin or not login:
        return []
    match = _WINDOWS_USER.fullmatch(login)
    if match is None:
        return []
    domain, account = match.groups()
    if domain.casefold() != setting("DOMAIN").casefold():
        return []

    try:
        host, base, bind_dn, password_file = map(
            setting, ("HOST", "BASE_DN", "BIND_DN", "PASSWORD_FILE")
        )
        if not all((host, base, bind_dn, password_file)) or not re.fullmatch(
            r"[a-zA-Z0-9.-]+", host
        ):
            raise ValueError("Incomplete SharePoint AD configuration")
        password = Path(password_file).read_text(encoding="utf-8").rstrip("\r\n")
        if not password:
            raise ValueError("Empty directory bind password")
        tls = Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=setting("CA_BUNDLE") or None)
        server = Server(host, port=636, use_ssl=True, tls=tls, connect_timeout=5, get_info=NONE)
        with Connection(
            server,
            user=bind_dn,
            password=password,
            auto_referrals=False,
            auto_range=False,
            raise_exceptions=True,
            receive_timeout=5,
        ) as connection:
            # Resolve the account named by authenticated SharePoint currentuser,
            # not an OpenRAG email or a username supplied by the connector form.
            user_filter = (
                "(&(objectCategory=person)(objectClass=user)"
                f"(sAMAccountName={escape_filter_chars(account)})"
                "(!(userAccountControl:1.2.840.113556.1.4.803:=2)))"
            )
            connection.search(
                base,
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
