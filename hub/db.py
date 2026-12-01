import argon2
import base64
import bisect
from contextlib import contextmanager
from datetime import datetime as DateTime, timedelta as TimeDelta, timezone as TimeZone
import dns.exception
import dns.query
import dns.rcode
import dns.tsig
import dns.update
import enum
import fastapi
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlalchemy
import sqlalchemy.engine
import sqlite3
from sqlmodel import (
    Field,
    Session,
    SQLModel,
    select,
    update,
    delete,
    JSON,
    Column,
    Relationship,
    func,
)
import subprocess
import tempfile
import threading
from typing import Any
import urllib.parse
import hub.login_key as lk
import hub.net as net
from pydantic import ConfigDict
import hub.config as conf
import hub.util as util

Berror = util.Berror
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)  # will be throttled by handler log level (file, console)
hub_id = 1  # Intf.id of BitBurrow hub interface; also Base.id of the hub row
engine = None


@sqlalchemy.event.listens_for(sqlalchemy.engine.Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    """Set 'PRAGMA foreign_keys=ON' for, e.g. LoginSession.account"""
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute('PRAGMA foreign_keys=ON')
        cursor.close()


class CredentialsError(Exception):
    pass


def set_unique_value(session, rec, attr, retry, valuef):
    """Loop until a unique value is found or retries exceeded. Relies on SQLModel 'unique' rules."""
    warn_at = int(retry * 0.9)
    for attempt in range(retry):  # find a unique value
        setattr(rec, attr, valuef(attempt))
        try:
            session.add(rec)
            session.commit()
        except sqlalchemy.exc.IntegrityError as e:
            session.rollback()
            if isinstance(e.orig, sqlite3.IntegrityError) and str(e.orig).startswith(
                'NOT NULL constraint failed'
            ):
                raise Berror(f"B23097 setattr {attr} {getattr(rec, attr)}: {e}") from e
            if attempt > warn_at:
                logger.warning(f"B97484 duplicate {attr} {getattr(rec, attr)} (try {attempt}): {e}")
            continue
        else:
            break
    else:
        raise Berror(f"B08611 duplicate {attr} {getattr(rec, attr)} after {retry} attempts")


###
### DB table Account - an administrative login, invite code, manager, or user
###


class AccountKind(enum.Enum):
    ADMIN = 900  # can create, edit, and delete invite codes; can edit and delete managers and users
    INVITE = 700  # can create managers (that's all)
    MANAGER = 400  # can set up, edit, and delete bases and clients
    USER = 200  # can set up, edit, and delete clients for a specific intf_id on one base
    NONE = 0  # not valid

    def __str__(self):
        str_map = {
            900: "admin account",
            700: "invite code",
            400: "manager account",
            200: "user account",
            0: "none",
        }
        try:
            return str_map[self.value]
        except:
            pass
        return f"kind_{self.value}"

    def token_name(self):
        str_map = {
            900: "admin login key",
            700: "invite code",
            400: "login key",
            200: "user login key",
            0: "disabled account",
        }
        try:
            return str_map[self.value]
        except:
            pass
        return f"kind_{self.value}"


admin_or_manager = {AccountKind.ADMIN, AccountKind.MANAGER}
invite = {AccountKind.INVITE}
admin_manager_or_invite = {AccountKind.ADMIN, AccountKind.MANAGER, AccountKind.INVITE}
lkocc_string = '__login_key_or_invite_code__'


class Account(SQLModel, table=True):
    id: int | None = Field(primary_key=True, default=None)
    login: str = Field(index=True, unique=True)  # 'login' field is used like a username
    key_hash: str = ''  # Argon2 hash of key (used like a hashed password)
    clients_max: int = 7
    created_at: DateTime = Field(
        sa_column=Column(sqlalchemy.DateTime(timezone=True)),
        default_factory=lambda: DateTime.now(TimeZone.utc),
    )
    valid_until: DateTime = Field(
        sa_column=Column(sqlalchemy.DateTime(timezone=True)),
        default=DateTime(1970, 1, 1, tzinfo=TimeZone.utc),  # Unix epoch
    )
    kind: AccountKind = AccountKind.NONE
    parent_id: int | None = Field(foreign_key='account.id', default=None)  # this account's creator
    intf_id: int | None = Field(foreign_key='intf.id', default=None)  # used only if kind == USER
    email: str = ''  # optional, allow login key reset
    comment: str = ""
    login_sessions: list['LoginSession'] = Relationship(back_populates='account')
    bases: list['Base'] = Relationship(back_populates='account')


def account_count(account_kind=AccountKind.NONE):
    with Session(engine) as session:
        if account_kind == AccountKind.NONE:
            return session.query(Account).count()
        return session.query(Account).filter(Account.kind == account_kind).count()


def new_account(kind: AccountKind, valid_for=TimeDelta(days=10950), parent_id: int | None = None):
    """Create a new account and return its login key."""
    account = Account()
    key = lk.generate_login_key(lk.key_len)
    hasher = argon2.PasswordHasher()
    account.key_hash = hasher.hash(key)
    if kind == AccountKind.ADMIN:
        account.clients_max = 0  # admins cannot create VPN clients
    account.kind = kind
    account.valid_until = DateTime.now(TimeZone.utc) + valid_for
    account.parent_id = parent_id
    with Session(engine) as session:
        new_login = lambda _: lk.generate_login_key(lk.login_len)
        set_unique_value(session, account, 'login', retry=50, valuef=new_login)
        login_key = account.login + key
    logger.info(f"Created new {kind.token_name()} {login_key}")
    return login_key


def update_account(
    login: str = None,  # look up account by login
    key: str = None,
    kind: AccountKind | None = None,
    valid_for: TimeDelta | None = None,
) -> int:
    """Update specified account fields. Return the account id."""
    with Session(engine) as session:
        statement = select(Account).where(Account.login == login_portion(login))
        account = session.exec(statement).one_or_none()
        if not account:
            raise CredentialsError(f"B33092 cannot find account {login_portion(login)}")
        if key != None:
            hasher = argon2.PasswordHasher()
            account.key_hash = hasher.hash(key)
        if kind != None:
            account.kind = kind
        if valid_for != None:
            account.valid_until = DateTime.now(TimeZone.utc) + valid_for
        session.add(account)
        session.commit()
        return account.id


def login_portion(login_key):
    return login_key[0 : lk.login_len]


def key_portion(login_key):
    return login_key[lk.login_len :]


def validate_login_key(login_key, allowed_kinds=None) -> int:
    """Verify the login key. Return the account.id or raise CredentialsError.

    Use style_login_key_error_message() on the CredentialsError string for user display."""
    if len(login_key) > lk.login_key_len:
        raise CredentialsError(f"B64292 {lkocc_string} is too long")
    if len(login_key) < lk.login_key_len:
        if len(login_key) == 0:
            raise CredentialsError(f"B15910 a {lkocc_string} is required")
        raise CredentialsError(f"B77665 {lkocc_string} is not long enough")
    if not set(lk.base28_digits).issuperset(login_key):
        raise CredentialsError(f"B51850 {lkocc_string} contains invalid characters")
    with Session(engine) as session:
        statement = select(Account).where(Account.login == login_portion(login_key))
        account = session.exec(statement).one_or_none()
        if account is None:
            # attempt near constant-time key checking whether login exsists or not
            # https://chatgpt.com/share/68812be3-5f14-800d-ba89-55d5914881d9
            key_hash_to_test = '$argon2id$v=19$m=65536,t=3,p=4$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
        else:
            key_hash_to_test = account.key_hash
        key = key_portion(login_key)
        hasher = argon2.PasswordHasher()
        try:
            hasher.verify(key_hash_to_test, key)
        except argon2.exceptions.VerifyMismatchError:
            raise CredentialsError(f"B54441 not a valid {lkocc_string}")
        if hasher.check_needs_rehash(key_hash_to_test):
            account.key_hash = hasher.hash(key)  # FIXME: untested
            session.add(account)
            session.commit()
            logger.info("B74657 rehashed {login_key}")
        if account.valid_until.replace(tzinfo=TimeZone.utc) < DateTime.now(TimeZone.utc):
            raise CredentialsError(f"B18952 this {lkocc_string} is expired")
        if allowed_kinds is not None:
            if account.kind not in allowed_kinds:
                if account.kind in admin_or_manager and allowed_kinds == invite:
                    raise CredentialsError(
                        "B10052 you entered a login key, not a invite code; choose 'Log in'"
                        " from the ≡ menu and enter this again"
                    )
                elif account.kind in invite and allowed_kinds == admin_or_manager:
                    raise CredentialsError(
                        "B20900 you entered a invite code; please enter a login key"
                        " or choose the 'create a new login key' link above"
                    )
                elif account.kind == AccountKind.NONE:
                    raise CredentialsError("B20592 account not yet valid")
                else:
                    raise CredentialsError("B96593 invalid account kind")
        # FIXME: verify pubkey limit
        return account.id


def style_login_key_error_message(err: str, allowed_kinds):  # make CredentialError user-friendly
    if berror_code_parts := re.match(r'(B[0-9]{5}) (.*)', err):
        err = berror_code_parts.group(2)  # remove Berror code
        # alternate:  err = f"{berror_code_parts.group(2)} (error {berror_code_parts.group(1)})"
    if AccountKind.INVITE in allowed_kinds:
        kind_string = AccountKind.token_name(AccountKind.INVITE)
    else:
        kind_string = AccountKind.token_name(AccountKind.MANAGER)  # login key
    replaced = err.replace(lkocc_string, kind_string)
    return replaced[:1].upper() + replaced[1:]  # capitalize first letter


def get_account_by_token(token: str | None, ls_kind, log_out=False) -> tuple[int, int, AccountKind]:
    """Validate a client token.

    Optionally invalidate the login session. Return the LoginSession.id
    and the account.id and the associated account.kind. Raises CredentialsError
    if validation fails."""
    if not token:
        raise CredentialsError(f"B73962 missing token")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with Session(engine) as session:
        login_session = session.exec(
            select(LoginSession).where(
                LoginSession.token_hash == token_hash,
                LoginSession.kind == ls_kind,
            )
        ).one_or_none()
        if not login_session:
            raise CredentialsError(f"B05076 login session not found")
        now = DateTime.now(TimeZone.utc)
        if login_session.valid_until.replace(tzinfo=TimeZone.utc) < now:
            raise CredentialsError(f"B90836 login session no longer valid")
        login_session.last_activity = now
        if log_out:
            login_session.valid_until = now
        session.add(login_session)
        session.commit()
        return login_session.id, login_session.account_id, login_session.account.kind


###
### DB table LoginSession - user log-in sessions
###


class LoginSessionKind(enum.Enum):
    TRASH = 0  # not valid; scheduled for deletion
    DISABLED = 10  # not yet valid
    COOKIE = 20  # stored in user's web browser
    BASE_OTT = 30  # used as one-time-token to bootstrap a base router (adopt6c)


class LoginSession(SQLModel, table=True):
    id: int | None = Field(primary_key=True, default=None)
    account_id: int = Field(foreign_key='account.id')
    kind: LoginSessionKind = LoginSessionKind.DISABLED
    token_hash: str = Field(index=True, unique=True)
    created_at: DateTime = Field(
        sa_column=Column(sqlalchemy.DateTime(timezone=True)),
        default_factory=lambda: DateTime.now(TimeZone.utc),
    )
    last_activity: DateTime = Field(
        sa_column=Column(sqlalchemy.DateTime(timezone=True)),
        default_factory=lambda: DateTime.now(TimeZone.utc),
    )
    valid_until: DateTime = Field(
        sa_column=Column(sqlalchemy.DateTime(timezone=True), index=True),
        default_factory=lambda: DateTime.now(TimeZone.utc) + TimeDelta(days=1),
    )
    account: Account | None = Relationship(back_populates='login_sessions')
    ip: str = ''
    user_agent: str = ''


def new_login_session(
    aid: int, valid_for: TimeDelta, metadata: fastapi.Request | None = None
) -> tuple[str, int]:
    """Create a new session and return its token and ID.

    Returns the new token and the new LoginSession.id. For a web session,
    metadata=request. For a base router one-time token, metadata=None."""
    ls = LoginSession()
    ls.account_id = aid
    token = secrets.token_urlsafe(32)  # 256-bit random token
    ls.token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    ls.valid_until = DateTime.now(TimeZone.utc) + valid_for
    if metadata is not None:  # http login session
        ls.kind = LoginSessionKind.COOKIE
        ls.ip = metadata.client.host if metadata.client else '(unknown)'
        ls.user_agent = metadata.headers.get('User-Agent', '')
    else:  # one-time token
        ls.kind = LoginSessionKind.BASE_OTT
        ls.ip = ''
        ls.user_agent = 'OTT'
    with Session(engine) as session:
        session.add(ls)
        session.commit()
        session.refresh(ls)
    return token, ls.id


def log_out(lsid: int) -> None:
    """Log out (invalidate) the given login session."""
    with Session(engine) as session:
        ls: LoginSession = session.exec(select(LoginSession).where(LoginSession.id == lsid)).first()
        if ls:
            ls.kind = LoginSessionKind.TRASH
            now = DateTime.now(TimeZone.utc)
            ls.valid_until = now  # not strictly necessary because we set ls.kind to TRASH
            session.add(ls)
            session.commit()
        else:
            logger.warning(f"B22609 LoginSession {lsid} has gone AWOL")


def get_login_session_by_id(lsid: int) -> LoginSession | None:
    with Session(engine) as session:
        return session.get(LoginSession, lsid)


def iter_get_login_session_by_account_id(aid: int | None):
    """Yield each login_session for account aid."""
    with Session(engine) as session:
        if aid is None:
            statement = select(LoginSession)
        else:
            statement = select(LoginSession).where(LoginSession.account_id == aid)
        for row in session.exec(statement):
            yield row


###
### DB table Base - VPN base router or computer
###


class TestLevel(enum.StrEnum):  # values are in string compare order
    FAILED = '0'  # code contains a bug
    UNTESTED = 'a'
    PARSES = 'c'  # is valid Lua code
    CAN_PING = 'e'  # successful api.ping() call
    CAN_UPDATE = 'g'  # successul software download → install → api.ping()


class Platform(enum.StrEnum):
    INIT = 'init'  # Linux SysVinit init system (e.g. OpenWrt)
    SYSTEMD = 'sysd'  # Linux systemd (e.g. Debian)
    WINDOWS = 'wind'  # Microsoft Windows 10, 11, etc.
    MACOS = 'macs'  # macOS


any_platform = (Platform.INIT, Platform.SYSTEMD, Platform.WINDOWS, Platform.MACOS)
default_xver = '0000000-aaaa'
oldest_compatible_base_epoch = 31  # first base epoch requesting '/<cver>/base/tree.json'
update_timeout = TimeDelta(minutes=20)


class DoorType(enum.Enum):  # method selected for in-bound UDP
    UPNP = 10  # open an inbound port via UPnP
    MANUAL = 20  # user will set up port forwarding
    DIRECT = 30  # port forwarding not needed
    NONE = 40  # in-bound UDP not used


class Base(SQLModel, table=True):
    id: int | None = Field(primary_key=True, default=None)
    account_id: int | None = Field(index=True, foreign_key='account.id')  # base admin--manager
    name: str = ''  # e.g. "Base SPW" but user can modify
    # for bases, subd is the left-most label of FQDN, e.g. y99g in y99g.vxm.example.org
    subd: str = Field(index=True, unique=True, default='')
    last_endpoint: str | None = None  # most recent public IP
    last_handshake: int | None = None  # seconds past Unix epoch
    min_test_level: TestLevel = TestLevel.CAN_UPDATE  # let the canary testers try updates first
    long_poll_safe: int = 25  # known-to-work time; 25 ≤ n ≤ 90; see tag_long_poll_min_time
    long_poll_probe: int | None = None  # probe seconds; None means not probing; 25 ≤ n ≤ 90
    long_polls: int = 0  # count of succesful pings (safe or probe)
    ott_id: int | None = Field(foreign_key='loginsession.id', default=None)  # one-time token
    auth_pubkey: str = ''  # pubkey for API auth after initial auth via ott_id
    account: Account | None = Relationship(back_populates='bases')
    file_xver: str = default_xver  # last confirmed base release version
    platform: Platform | None = None
    setup_ui_path: str = ''  # path of last-active step in 'setup-adopt.yaml'; '' means root
    door_way: DoorType = DoorType.NONE  # for base router interface $(ip route show default)
    upnp_igd_url: str = 'untried'  # UPnP control URL or r'^(untried|unavailable|failed)$'
    upnp_igd_date: DateTime = Field(  # date of last UPnP discovery attempt
        sa_column=Column(sqlalchemy.DateTime(timezone=True)),
        default=DateTime(1970, 1, 1, tzinfo=TimeZone.utc),  # Unix epoch
    )
    comment: str = ""

    def adopt_state(self) -> str:
        """Return an approximate adoption state.

        Key adopt steps:
        * adopt0c base created
        * adopt1* automatic via phone app; see ui/setup-adopt.yaml
        * adopt2* manual via router web ui; see ui/setup-adopt.yaml
        * adopt5a OTT created
        * adopt5c shell code copied by user
        * adopt5k OTT written to /tmp
        * adopt5l "adopt5p.sh" downloaded
        * adopt5p "adopt5p.sh" launched
        * adopt5s "base.lua" downloaded
        * adopt5w "base.lua" launched
        * adopt6c OTT verified; auth_pubkey from base router accepted
        * adopt6e OTT invalidated on hub
        """
        if self.auth_pubkey == '':
            if self.ott_id is None:
                return "adopt0c"  # base exists in DB
            else:
                return "adopt5a"  # OTT has been created
        else:
            if self.ott_id is not None:
                return "adopt6c"  # OTT verified; auth_pubkey accepted
            else:
                return "adopt6e"  # OTT cleared


def set_setup_ui_path(base_id: int, path: str) -> None:
    with Session(engine) as session:
        session.exec(update(Base).where(Base.id == base_id).values(setup_ui_path=path))
        session.commit()


def clamp_wait_seconds(wait_seconds: int | None) -> int:
    if wait_seconds is None or wait_seconds < 25:  # see tag_long_poll_min_time
        return 25
    return min(90, wait_seconds)


def record_long_poll_clean(base: Base) -> None:
    """Record a full long-poll response that did not time out."""
    if base.long_poll_probe is not None:  # currently probing
        base.long_polls += 1
        if base.long_polls >= 5:  # when probe is successful 5 times, consider it okay
            base.long_poll_safe = clamp_wait_seconds(base.long_poll_probe)
            base.long_poll_probe = None  # no longer probing
            base.long_polls = 0
            intro = f"B04375 base {base.subd}"
            logger.debug(f"{intro} long-poll safe timeout promoted to {base.long_poll_safe}s")
    else:  # not currently probing
        base.long_polls += 1
        if base.long_poll_safe >= 90:  # don't attempt probing longer than 90 seconds
            return
        if base.long_polls >= 10:  # after 10 clean pings at the 'safe' timeout, begin probing
            base.long_poll_probe = clamp_wait_seconds(base.long_poll_safe + 5)
            base.long_polls = 0
            logger.debug(f"B96805 base {base.subd} long-poll probing {base.long_poll_probe}s")


def record_long_poll_timeout(subd: str) -> None:
    """Record a client-reported long-poll timeout for one base."""
    with base_by_subd(subd) as base:
        if base.long_poll_probe is not None:  # currently probing
            intro = f"B12689 base {base.subd} long-poll {base.long_poll_probe}s probe failed;"
            logger.debug(f"{intro} keeping {base.long_poll_safe}s safe timeout")
            base.long_poll_probe = None
            base.long_polls = 0
        else:  # not currently probing
            base.long_poll_safe = clamp_wait_seconds(base.long_poll_safe - 5)
            base.long_polls = 0
            intro = f"B36477 base {base.subd}"
            logger.info(f"{intro} reduced long-poll safe timeout to {base.long_poll_safe}s")


def ott_filename(subd: str) -> str:  # a random-ish 8 characters that is unique to this base
    fingerprint = f'{subd}/{conf.base_url()}'
    hash = hashlib.md5(fingerprint.encode('utf-8')).digest()
    return base64.urlsafe_b64encode(hash).decode()[0:8]


def canary_list(platform: Platform) -> list[str]:
    with Session(engine) as session:
        bases = session.exec(select(Base)).all()
    return [
        base.subd
        for base in bases
        if base.min_test_level.value < TestLevel.CAN_UPDATE.value and base.platform == platform
    ]


###
### DB table Intf - WireGuard network interface on a BitBurrow base or client
###

wgif_prefix = 'wgbb'


class IntfMethod(enum.Enum):  # method used to configure Wireguard
    NONE = 0  # disabled
    LOCAL = 10  # subprocess.run() commands with `sudo` directly on the machine running Python
    BASH = 20  # create a list of Bash shell commmands
    UCI = 30  # create a list of `uci` commands for OpenWrt
    CONF = 40  # create a WireGuard conf file


class Intf(SQLModel, table=True):
    id: int | None = Field(primary_key=True, default=None)
    base_id: int = Field(index=True, foreign_key='base.id')  # base this intf is on
    name: str = ''  # e.g. wgbby99g80 if subd is y99g
    ipv4_base: str = ''  # ipaddress.ip_network() but without a prefix length
    ipv6_base: str = ''
    host_id: int = 0  # host offset for both IPv4 and IPv6; 1 for muti-peer; if host_id is greater
    # ... than 2**host_bits, IPv4 is broken
    host_bits: int = 0  # IPv4 network size in bits (32 - subnet_prefix); always 16 for IPv6
    allowed_ipv4_subnet: int = 32  # our allowed IPs, i.e. AllowedIPs in Peer section of our peer
    allowed_ipv6_subnet: int = 128
    # 'base_intf_id' is our peer (server) on single-peer interfaces; otherwise None
    base_intf_id: int | None = Field(index=True, foreign_key='intf.id', default=None)
    wg_privkey: str | None = None
    wg_pubkey: str | None = None
    backend_port: int | None = None
    # use JSON because lists are not yet supported: https://github.com/tiangolo/sqlmodel/issues/178
    frontend_ports: list[int] = Field(sa_column=Column(JSON), default_factory=list)  # on public IP
    # 'other' is a dict of all other config options, official and custom
    keepalive: int | None = None
    other: dict[str, Any] = Field(sa_column=Column(JSON), default_factory=dict)
    last_endpoint: str | None = None
    last_handshake: int | None = None  # seconds past Unix epoch
    comment: str = ""
    default_method: IntfMethod = IntfMethod.NONE
    model_config = ConfigDict(arbitrary_types_allowed=True)  # for Column(JSON)

    def ipv4(self) -> str:  # e.g. 192.168.1.101
        return str(ipaddress.ip_address(self.ipv4_base) + self.host_id)

    def ipv4cidr(self) -> str:  # e.g. 192.168.1.101/24
        return f'{self.ipv4()}/{32-self.host_bits}'

    def ipv6(self) -> str:
        return str(ipaddress.ip_address(self.ipv6_base) + self.host_id)

    def ipv6cidr(self) -> str:
        return f'{self.ipv6()}/{128-16}'

    def ipv4allowed(self) -> str:
        return f'{self.ipv4()}/{self.allowed_ipv4_subnet}'

    def ipv6allowed(self) -> str:
        return f'{self.ipv6()}/{self.allowed_ipv6_subnet}'


def new_intf(base_id: int, base_intf_id=None, base_is_hub: bool = False) -> int:
    """Create a new intf and return its id. For clients, set base_intf_id."""
    intf = Intf(base_id=base_id)
    with Session(engine) as session:
        base: Base = session.exec(select(Base).where(Base.id == base_id)).one_or_none()
        if not base:
            raise Berror(f"B48159 cannot find base {base_id}")
        if base_intf_id:  # single-peer, i.e. new 'client': copy network details from base_intf
            assert base_is_hub == False
            statement = select(Intf).where(Intf.id == base_intf_id)
            base_intf = session.exec(statement).one_or_none()
            intf.ipv4_base = base_intf.ipv4_base
            intf.ipv6_base = base_intf.ipv6_base
            intf.host_bits = base_intf.host_bits
            intf.allowed_ipv4_subnet = 32  # for now, don't allow client-to-client
            intf.allowed_ipv6_subnet = 128
        else:  # multi-peer
            random40 = f'{(h := secrets.token_hex(5))[:2]}:{h[2:6]}:{h[6:]}'  # 40 random bits
            # reserved IP addresses docs: https://en.wikipedia.org/wiki/Reserved_IP_addresses
            if base_is_hub:  # this Intf is very first one, used for the base connections to the hub
                intf.host_bits = 16  # base→hub connections are all /16
                # bits of address: 12 RFC 1918 + 4 hub_bloc + 16 host_id
                intf.ipv4_base = str(
                    ipaddress.ip_address('172.16.0.0')  # will never conflict with 10. used on bases
                    + conf.get('backend.hub_bloc') * 2**16
                )
                # bits of address: 8 RFC 4193 + 40 random + 60 zeros + 4 hub_bloc + 16 host_id
                intf.ipv6_base = str(
                    ipaddress.ip_address(f'fc{random40}::0')  # will never conflict with fdxx::
                    + conf.get('backend.hub_bloc') * 2**16
                )
            else:
                intf.host_bits = conf.get('backend.host_bits')  # default 12
                # bits of address (host_bits==12): 8 RFC 1918 + 12 random + 12 host_id
                # bits of address (host_bits==14): 8 RFC 1918 + 10 random + 14 host_id
                intf.ipv4_base = str(
                    ipaddress.ip_address('10.0.0.0')
                    + secrets.randbelow(2 ** (32 - 8 - intf.host_bits)) * 2**intf.host_bits
                )
                # bits of address: 8 RFC 4193 + 40 random + 64 zeros + 16 host_id
                intf.ipv6_base = str(ipaddress.ip_address(f'fd{random40}::0'))
            intf.allowed_ipv4_subnet = 0
            intf.allowed_ipv6_subnet = 0
        intf.base_intf_id = base_intf_id
        if base_is_hub:
            intf.wg_privkey = net.sudo_wg(['genkey'])  # all managed bases generate own privkey
            intf.wg_pubkey = net.sudo_wg(['pubkey'], input=intf.wg_privkey)
            # on the hub, use ports from config file
            intf.backend_port = conf.get('backend.wg_port')
            intf.frontend_ports = [conf.get('frontend.wg_port')]
            intf.default_method = IntfMethod.LOCAL
        else:
            if not base_intf_id:  # in-bound port needed only on multi-peer interfaces
                intf.backend_port = 123
                intf.frontend_ports = [123]
            intf.default_method = IntfMethod.UCI
        if intf.base_intf_id == hub_id:  # a managed router
            intf.keepalive = 25  # so hub can track IP and initiate a connection to router
        session.add(intf)
        session.flush()  # assign intf.id before using it
        intf.name = f'{wgif_prefix}{base.subd}{intf.id}'  # unique name on the base
        host_id_min = 39  # reserved 0..38
        host_id_limit = 2**intf.host_bits - 1
        if base_intf_id:  # single-peer, i.e. new 'client'
            statement = select(Intf.host_id).where(
                Intf.host_id >= host_id_min,
                Intf.host_id < host_id_limit,
                Intf.base_intf_id == base_intf_id,
            )

            def first_free(_):
                used = set(session.exec(statement))
                free = min(set(range(host_id_min, host_id_limit)) - used, default=None)
                if free is None:
                    raise Berror(f"B95195 no free IPs in range [{host_id_min}, {host_id_limit})")
                return free

            # find an unused host_id in the network
            set_unique_value(session, intf, 'host_id', retry=25, valuef=first_free)
        else:  # multi-peer
            intf.host_id = hub_id
            session.add(intf)
            session.commit()
        return intf.id


###
### DB table BaseTask - queued item for a Base to do
###


class BaseTaskStatus(enum.Enum):
    QUEUED = 20  # new, waiting
    ASSIGNED = 40  # given to a base to do
    DONE = 60  # task complete, but an update still needs a matching ping if update_deadline is set
    FAILED = 80


class BaseTask(SQLModel, table=True):
    __table_args__ = (
        sqlalchemy.Index(  # only one task per base can have a not-None update_deadline
            'ix_base_task_pending_update',
            'base_id',
            unique=True,
            sqlite_where=sqlalchemy.text('update_deadline IS NOT NULL'),
        ),
    )
    id: int | None = Field(primary_key=True, default=None)
    base_id: int = Field(index=True, foreign_key='base.id')
    status: BaseTaskStatus = Field(default=BaseTaskStatus.QUEUED)
    priority: int = Field(default=0)  # range -9 (lowest) to 9 (highest)
    position: int  # larger for newer tasks; multiple workers can cause dups
    method: str  # e.g. 'update', 'no_op'
    args: dict[str, Any] = Field(sa_column=Column(JSON), default_factory=dict)
    created_at: DateTime = Field(
        sa_column=Column(sqlalchemy.DateTime(timezone=True)),
        default_factory=lambda: DateTime.now(TimeZone.utc),
    )
    assigned_at: DateTime | None = Field(
        sa_column=Column(sqlalchemy.DateTime(timezone=True)),
        default=None,
    )
    finished_at: DateTime | None = Field(
        sa_column=Column(sqlalchemy.DateTime(timezone=True)),
        default=None,
    )
    update_deadline: DateTime | None = Field(  # 'not None' until the update attempt is settled
        sa_column=Column(sqlalchemy.DateTime(timezone=True)),
        default=None,
    )


def get_task(task_id):
    with Session(engine) as session:
        return session.get(BaseTask, task_id)


def requeue_stale_tasks(session: Session, base_id: int, now: DateTime) -> None:
    statement = (
        sqlalchemy.update(BaseTask)
        .where(
            BaseTask.base_id == base_id,
            BaseTask.status == BaseTaskStatus.ASSIGNED,
            BaseTask.method.not_in(('rce', 'update')),  # updates expire instead
            BaseTask.assigned_at < now - TimeDelta(seconds=600),
        )
        .values(status=BaseTaskStatus.QUEUED, assigned_at=None)
        .returning(BaseTask.id)
    )
    task_ids = session.execute(statement).scalars().all()
    if len(task_ids) == 1:
        logger.warning(f"B14627 requeued stale task {task_ids[0]}, {base_id=}")
    elif task_ids:
        logger.warning(f"B14628 requeued {len(task_ids)} stale tasks, {base_id=}")


def next_queued_task_statement(base_id: int, now: DateTime):
    pending = (
        select(BaseTask.id)
        .where(BaseTask.base_id == base_id, BaseTask.update_deadline > now)
        .subquery()
    )
    awaiting_other_update = select(pending.c.id).where(pending.c.id != BaseTask.id).exists()
    return (
        select(BaseTask)
        .where(
            BaseTask.base_id == base_id,
            BaseTask.status == BaseTaskStatus.QUEUED,
            (BaseTask.method != 'update') | ~awaiting_other_update,
        )
        .order_by(BaseTask.priority.desc(), BaseTask.position, BaseTask.id)
        .limit(1)
    )


def update_task_is_eligible(session: Session, base: Base, target_xver: str | None) -> bool:
    """Recheck the pinned release against the installed release and current test levels."""
    if not isinstance(target_xver, str) or len(target_xver) != len(default_xver):
        return False
    target_cver = target_xver[:7]
    if target_cver < base.file_xver[:7]:
        return False
    statement = select(BasedVer).where(
        BasedVer.cver == target_cver,
        BasedVer.epoch >= oldest_compatible_base_epoch,
        BasedVer.epoch <= update_max_epoch(base),
    )
    release = session.exec(statement).one_or_none()
    platforms = (base.platform,) if base.platform else any_platform
    return release is not None and any(release.test_level(p) != TestLevel.FAILED for p in platforms)


def next_task(base_id: int, unstale: bool = True) -> BaseTask | None:
    """Assign the next eligible task, keeping one update confirmation open per base."""
    with Session(engine, expire_on_commit=False) as session:
        if not unstale:
            # idle long polls can skip acquiring SQLite's write lock
            probe = next_queued_task_statement(base_id, DateTime.now(TimeZone.utc))
            if session.exec(probe.with_only_columns(BaseTask.id)).first() is None:
                return None
            session.rollback()
        session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        now = DateTime.now(TimeZone.utc)
        expire_updates(session, now, base_id=base_id)
        if unstale:
            requeue_stale_tasks(session, base_id, now)
        statement = next_queued_task_statement(base_id, now)
        while (task := session.exec(statement).first()) is not None:
            if task.method != 'update':
                break
            base = session.get(Base, base_id)
            target_xver = (task.args or {}).get('target_xver')
            if not update_task_is_eligible(session, base, target_xver):
                task.status = BaseTaskStatus.FAILED
            elif target_xver == base.file_xver:
                task.status = BaseTaskStatus.DONE  # the base already reported this exact release
            else:
                if task.update_deadline is None:
                    task.update_deadline = now + update_timeout
                break
            task.finished_at = now
        if task is not None:
            task.status = BaseTaskStatus.ASSIGNED
            task.assigned_at = now
        session.commit()
        return task


def enqueue_task(
    base_id: int,
    method: str,
    args: dict[str, Any] | None = None,
    priority: int = 0,
    dedupe: int = 0,
    #     0 → no_dedup
    #     3 → dedup if method and args match
    #     7 → dedup if method matches (args can be different)
) -> int:
    """Add a task to the bottom of a base's queue. Note dedupe is best-effort (race-prone)."""
    task_args = args or dict()
    if priority < -9 or priority > 9:
        raise Berror(f"B25273 invalid priority {priority}")
    with Session(engine) as session:
        if method == 'update' and not task_args.get('target_xver'):
            base = session.get(Base, base_id)
            if base is None:
                raise Berror(f"B80405 cannot queue update for missing base {base_id}")
            bv = newest_approved_ver(base, session, is_new_install=False)
            if bv is None:
                raise Berror(f"B95159 no base version approved ({base.min_test_level=})")
            task_args = dict(task_args, target_xver=bv.xver())
        if dedupe > 0:
            statement = (
                select(BaseTask)
                .where(BaseTask.base_id == base_id)
                .where(BaseTask.method == method)
                .where(
                    BaseTask.status.in_(
                        [
                            BaseTaskStatus.QUEUED,
                            BaseTaskStatus.ASSIGNED,
                        ],
                    )
                    | BaseTask.update_deadline.is_not(None),
                )
            )
            if dedupe <= 3:  # args must match
                statement = statement.where(BaseTask.args == task_args)
            statement = statement.order_by(
                BaseTask.priority.desc(),
                BaseTask.position.asc(),
                BaseTask.id.asc(),
            ).limit(1)
            existing_task = session.exec(statement).first()
            if existing_task is not None:
                return existing_task.id
        position_statement = select(func.max(BaseTask.position)).where(
            BaseTask.base_id == base_id,
        )
        max_position = session.exec(position_statement).one()  # max() always returns 1 value
        task = BaseTask(
            base_id=base_id,
            status=BaseTaskStatus.QUEUED,
            priority=priority,
            position=0 if max_position is None else max_position + 1,
            method=method,
            args=task_args,
            created_at=DateTime.now(TimeZone.utc),
        )
        session.add(task)
        session.commit()
        return task.id


def get_base_task_status(task_id: int, base_id: int) -> BaseTaskStatus | None:
    with Session(engine) as session:
        task = session.get(BaseTask, task_id)
        if task is None or task.base_id != base_id:
            return None
        return task.status


def finish_task(
    session: Session,
    task: BaseTask,
    status: BaseTaskStatus,
    prior_statuses: tuple[BaseTaskStatus, ...],
) -> bool:
    """Apply one validated task completion using the caller's session."""
    now = DateTime.now(TimeZone.utc)
    if task.method == 'update' and task.assigned_at is not None:
        if task.update_deadline is None:
            # acknowledge saved reports so the base can clear them after confirmation or expiry
            return False
        if task.update_deadline.replace(tzinfo=TimeZone.utc) <= now:
            expire_updates(session, now, base_id=task.base_id)
            session.commit()
            return False
        if status == BaseTaskStatus.FAILED and task.status in prior_statuses:
            fail_update(session, task, now)
            session.commit()
            return True
    if task.status == status:
        logger.info(f"B30309 accepting already-recorded result for task {task.id}")
        return False
    statement = (
        sqlalchemy.update(BaseTask)
        .where(BaseTask.id == task.id)
        .where(BaseTask.base_id == task.base_id)
        .where(BaseTask.method == task.method)
        .where(BaseTask.status.in_(prior_statuses))
        .values(
            status=status,
            finished_at=now,
        )
    )
    result = session.exec(statement)
    if result.rowcount != 1:
        session.rollback()
        raise Berror(f"B92551 task {task.id} was not assigned")
    session.commit()
    return True


def mark_task_status(
    task_id: int,
    status: BaseTaskStatus,
    base_id: int | None = None,
) -> None:
    """Mark an assigned task as done or failed. Accept identical retries."""
    if status not in (BaseTaskStatus.DONE, BaseTaskStatus.FAILED):
        raise Berror(f"B14766 invalid task status {status}")
    with Session(engine) as session:
        session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        task = session.get(BaseTask, task_id)
        if task is None or (base_id is not None and task.base_id != base_id):
            raise Berror(f"B92552 task {task_id} was not assigned")
        finish_task(session, task, status, (BaseTaskStatus.ASSIGNED,))


def finish_task_result(
    task_id: int,
    status: BaseTaskStatus,
    *,
    base_id: int,
    method: str,
) -> bool:
    """Validate and finish a reported task result; return true iff newly finished."""
    if status not in (BaseTaskStatus.DONE, BaseTaskStatus.FAILED):
        raise Berror(f"B14767 invalid task status {status}")
    with Session(engine) as session:
        if method == 'update':
            session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        task = session.get(BaseTask, task_id)
        if task is None or task.base_id != base_id or task.method != method:
            raise Berror(f"B92553 task {task_id} was not assigned")
        prior_statuses = (BaseTaskStatus.ASSIGNED,)
        if method == 'update' and task.assigned_at is not None:
            # a restarted base can report an update requeued by the old hub
            prior_statuses += (BaseTaskStatus.QUEUED, BaseTaskStatus.FAILED)
        elif method == 'discover_upnp' and status == BaseTaskStatus.DONE:
            prior_statuses += (BaseTaskStatus.FAILED,)
        return finish_task(session, task, status, prior_statuses)


###
### UPnP
###


def get_upnp_discovery_task(base_id: int) -> BaseTask | None:
    """Return the latest UPnP query, including a queued or unfinished one."""
    with Session(engine) as session:
        statement = (
            select(BaseTask)
            .where(BaseTask.base_id == base_id, BaseTask.method == 'discover_upnp')
            .order_by(BaseTask.id.desc())
            .limit(1)
        )
        return session.exec(statement).first()


def set_upnp_igd_result(base_id: int, upnp_igd_url: str) -> None:
    """Store a completed UPnP discovery result and its completion time."""
    with Session(engine) as session:
        base = session.get(Base, base_id)
        if base is None:
            raise Berror(f"B60562 base {base_id} not found")
        base.upnp_igd_url = upnp_igd_url
        base.upnp_igd_date = DateTime.now(TimeZone.utc)
        session.add(base)
        session.commit()


def timeout_upnp_discovery(task_id: int, base_id: int) -> bool:
    """Fail an unfinished UPnP discovery task. Return true iff it was unfinished."""
    now = DateTime.now(TimeZone.utc)
    with Session(engine) as session:
        task = session.get(BaseTask, task_id)
        if task is None or task.base_id != base_id or task.method != 'discover_upnp':
            raise Berror(f"B60563 invalid UPnP discovery task {task_id}")
        statement = (
            sqlalchemy.update(BaseTask)
            .where(BaseTask.id == task_id)
            .where(BaseTask.base_id == base_id)
            .where(
                BaseTask.status.in_(
                    [BaseTaskStatus.QUEUED, BaseTaskStatus.ASSIGNED],
                ),
            )
            .values(status=BaseTaskStatus.FAILED, finished_at=now)
        )
        result = session.exec(statement)
        if result.rowcount != 1:
            session.rollback()
            return False
        newer_query = select(BaseTask.id).where(  # two discovery tasks can coexist
            BaseTask.base_id == base_id, BaseTask.method == 'discover_upnp', BaseTask.id > task_id
        )
        session.exec(
            update(Base)
            .where(Base.id == base_id, ~newer_query.exists())
            .values(upnp_igd_url='failed', upnp_igd_date=now)
        )
        session.commit()
        return True


###
### DB table Telemetry - health data for bases
###


class Telemetry(SQLModel, table=True):
    __table_args__ = (sqlalchemy.Index('ix_telemetry_base_created_at', 'base_id', 'created_at'),)
    id: int | None = Field(primary_key=True, default=None)
    base_id: int = Field(foreign_key='base.id')  # indexing via ix_telemetry_base_created_at
    created_at: DateTime = Field(
        sa_column=Column(sqlalchemy.DateTime(timezone=True)),
        default_factory=lambda: DateTime.now(TimeZone.utc),
    )
    ip: str = ''
    uptime: int | None = None  # seconds; see: man proc_uptime
    idle: int | None = None  # aggretate idle seconds across all CPUs
    load_01m: int | None = None  #  1-minute load average × 1000, i.e. 420 → 0.42
    load_05m: int | None = None  #  5-minute load average × 1000; see: man proc_loadavg
    load_15m: int | None = None  # 15-minute load average × 1000
    mem_total: int | None = None  # KiB (1024 bytes); see: man proc_meminfo
    mem_avail: int | None = None  # KiB (1024 bytes)
    mem_free: int | None = None  # KiB (1024 bytes)
    net_rx: int | None = None  # bytes; may be 32-bit and wrap; see: man proc_net
    net_tx: int | None = None  # bytes
    def_route_if: str | None = None
    def_route_gateway: str | None = None
    def_route_rx: int | None = None  # bytes
    def_route_tx: int | None = None  # bytes
    os_id: str | None = None  # 'ID' in: man os-release
    os_version_id: str | None = None  # 'VERSION_ID' in: man os-release


def get_ping_data_range(base_id: int, now: DateTime) -> tuple[DateTime, DateTime]:
    """Return UTC 10-minute bounds; no telemetry gives an empty range at the end."""
    now = now.replace(tzinfo=now.tzinfo or TimeZone.utc).astimezone(TimeZone.utc)
    data_range_end = now.replace(minute=now.minute // 10 * 10, second=0, microsecond=0)
    with Session(engine) as session:
        first_ping = session.exec(
            select(func.min(Telemetry.created_at)).where(Telemetry.base_id == base_id)
        ).one()
    if first_ping is None:
        return data_range_end, data_range_end
    first_ping = first_ping.replace(tzinfo=TimeZone.utc)
    data_range_begin = first_ping.replace(
        minute=first_ping.minute // 10 * 10, second=0, microsecond=0
    )
    if data_range_begin < first_ping:
        data_range_begin += TimeDelta(minutes=10)
    return data_range_begin, data_range_end  # both rounded in to avoid partial 10-minute slots


def get_ping_slots(base_id: int, start: DateTime, end: DateTime) -> list[DateTime]:
    """Return sorted, distinct starts of completed 10-minute slots containing a ping."""
    start = start.replace(tzinfo=start.tzinfo or TimeZone.utc).astimezone(TimeZone.utc)
    end = end.replace(tzinfo=end.tzinfo or TimeZone.utc).astimezone(TimeZone.utc)
    slot = TimeDelta(minutes=10)
    end = start + ((end - start) // slot) * slot
    if end <= start:
        return []
    with Session(engine) as session:
        statement = select(Telemetry.created_at).where(
            Telemetry.base_id == base_id,
            Telemetry.created_at >= start,
            Telemetry.created_at < end,
        )
        # stream only timestamps; SQLite returns the stored UTC times without tzinfo
        return sorted(
            {
                start + ((stamp.replace(tzinfo=TimeZone.utc) - start) // slot) * slot
                for stamp in session.exec(statement).yield_per(1000)
            }
        )


def uptime_permille(
    base_id: int,
    start: DateTime,
    end: DateTime,
    slots: list[DateTime] | None = None,
) -> int:
    """Return 0–1000 for completed 10-minute slots with a successful ping in [start, end).
    Times should be on exact 10-minute boundaries."""
    start = start.replace(tzinfo=start.tzinfo or TimeZone.utc).astimezone(TimeZone.utc)
    end = end.replace(tzinfo=end.tzinfo or TimeZone.utc).astimezone(TimeZone.utc)
    slot = TimeDelta(minutes=10)
    count = (end - start) // slot
    if count <= 0:
        return 0
    end = start + count * slot
    if slots is None:
        slots = get_ping_slots(base_id, start, end)
    successful = bisect.bisect_left(slots, end) - bisect.bisect_left(slots, start)
    return successful * 1000 // count


class UptimeHistory:
    """A bounded UTC snapshot, with one history query shared by all sampled intervals."""

    def __init__(self, base_id: int, now: DateTime):
        self.base_id = base_id
        self.begin, self.end = get_ping_data_range(base_id, now)
        self.slots: list[DateTime] = list()
        self.loaded_start: DateTime | None = None

    def sample(self, start: DateTime, end: DateTime) -> tuple[int, int] | None:
        """Return (permille, data_points), or None if no full clock-aligned slots fit."""
        start = start.replace(tzinfo=start.tzinfo or TimeZone.utc).astimezone(TimeZone.utc)
        end = end.replace(tzinfo=end.tzinfo or TimeZone.utc).astimezone(TimeZone.utc)
        start, end = max(start, self.begin), min(end, self.end)
        slot = TimeDelta(minutes=10)
        # keep only whole slots, including when a caller requests an unaligned interval
        remainder = (start - self.begin) % slot
        if remainder:
            start += slot - remainder
        data_points = (end - start) // slot
        if data_points <= 0:
            return None
        if self.loaded_start is None or start < self.loaded_start:
            self.slots = get_ping_slots(self.base_id, start, self.end)
            self.loaded_start = start
        return uptime_permille(self.base_id, start, end, slots=self.slots), data_points


def parse_float_int(value: str, scale: int = 1) -> int | None:
    try:
        return int(round(float(value) * scale))
    except (TypeError, ValueError, OverflowError):
        return None


def parse_proc_uptime(text: object) -> tuple[int | None, int | None]:
    if not isinstance(text, str) or len(fields := text.split()) < 2:
        return None, None
    return parse_float_int(fields[0]), parse_float_int(fields[1])


def parse_proc_loadavg(text: object) -> tuple[int | None, int | None, int | None]:
    if not isinstance(text, str) or len(fields := text.split()) < 3:
        return None, None, None
    return tuple(parse_float_int(value, 1000) for value in fields[:3])


def parse_proc_meminfo(text: object) -> dict[str, int]:
    values = dict()
    if isinstance(text, str):
        for line in text.splitlines():
            fields = line.split()
            try:
                values[fields[0].rstrip(':')] = int(fields[1])
            except (IndexError, ValueError):
                pass
    return values


def parse_proc_net_dev(text: object) -> dict[str, dict[str, int]]:
    values = dict()
    if isinstance(text, str):
        for line in text.splitlines():
            if ':' not in line:
                continue
            iface, data = line.split(':', 1)
            fields = data.split()
            try:
                values[iface.strip()] = {'rx': int(fields[0]), 'tx': int(fields[8])}
            except (IndexError, ValueError):
                pass
    return values


def parse_route_ipv4(value: str) -> str | None:
    if not re.fullmatch(r'[0-9A-Fa-f]{8}', value):
        return None
    return '.'.join(str(int(value[i : i + 2], 16)) for i in range(6, -1, -2))


def parse_proc_net_route(text: object) -> dict[str, str | None]:
    best = None
    if isinstance(text, str):
        for line in text.splitlines()[1:]:
            fields = line.split()
            if len(fields) < 8:
                continue
            iface, destination, gateway, flags, _, _, metric, mask = fields[:8]
            try:
                metric = int(metric)
                flags = int(flags, 16)
            except ValueError:
                continue
            if (
                destination == '00000000'
                and mask == '00000000'
                and flags & 0x1
                and (best is None or metric < best['metric'])
            ):
                best = {
                    'iface': iface,
                    'gateway': parse_route_ipv4(gateway),
                    'metric': metric,
                }
    return dict() if best is None else {'iface': best['iface'], 'gateway': best['gateway']}


def unquote_os_release_value(value: str) -> str:
    result = list()
    escaped = False
    for char in value:
        if escaped:
            result.extend((char,) if char in ('"', "'", '\\', '$', '`') else ('\\', char))
            escaped = False
        elif char == '\\':
            escaped = True
        else:
            result.append(char)
    if escaped:
        result.append('\\')
    return ''.join(result)


def parse_os_release(text: object) -> dict[str, str]:
    values = dict()
    if not isinstance(text, str):
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = (part.strip() for part in line.split('=', 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = unquote_os_release_value(value[1:-1])
        values[key] = value
    return values


###
### DB table BasedVer - metadata and test status of a base daemon release
###


class BasedVer(SQLModel, table=True):
    __table_args__ = (
        # https://www.sqlite.org/foreignkeys.html#fk_composite
        sqlalchemy.ForeignKeyConstraint(['blob_id', 'cver'], ['blob.id', 'blob.version']),
    )
    blob_id: int = Field(nullable=False)
    id: int | None = Field(primary_key=True, default=None)
    cver: str = Field(index=True, unique=True, default='')  # 7-char date; see net.b36datetime()
    epoch: int = 0  # a base update must never skip an epoch; needed for 'bridge' versions
    # test_level_x must match class Platform() values
    test_level_init: TestLevel = TestLevel.UNTESTED  # where base.platform == Platform.INIT
    test_level_sysd: TestLevel = TestLevel.UNTESTED  # where base.platform == Platform.SYSTEMD
    test_level_wind: TestLevel = TestLevel.UNTESTED  # where base.platform == Platform.WINDOWS
    test_level_macs: TestLevel = TestLevel.UNTESTED  # where base.platform == Platform.MACOS
    used_total: int = 0
    used_fails: int = 0

    def test_level(self, platform: Platform) -> TestLevel:
        return getattr(self, f'test_level_{platform.value}')

    def xver(self):  # e.g. 0tf4ijm-geac
        if len(self.cver) != 7:
            raise Berror(f"B49018 bad cver {self.cver}")
        test_levels = ''.join(self.test_level(p).value for p in Platform)
        return f'{self.cver}-{test_levels}'

    def pver(self, platform: Platform):  # e.g. 0tf4ijm-.e.. (to string-compare versions)
        test_levels = ''.join(self.test_level(p).value if p == platform else '.' for p in Platform)
        return f'{self.cver}-{test_levels}'


def update_base_cver() -> None:
    """Import a base release and its immutable files in one transaction."""
    try:
        with open(os.path.join(util.project_root_path, 'base/tree.json'), 'rb') as f:
            content = f.read()
        tree = json.loads(content)
        paths = util.tree_paths(tree)
        cver = paths['tree.json']['cver']
        if not paths.get('base.lua', {}).get('sha256sum'):
            raise Berror(f"B80417 invalid tree for base release {cver}")
        new_epoch = tree.get('epoch')  # maintained by the programmer
        if type(new_epoch) is not int:
            raise Berror(f"B99640 invalid epoch value {new_epoch!r} in 'base/tree.json'")
        with Session(engine) as session:
            session.connection().exec_driver_sql('BEGIN IMMEDIATE')
            existing = session.exec(select(BasedVer).where(BasedVer.cver == cver)).one_or_none()
            if existing is not None:
                if session.get(Blob, existing.blob_id).content == content:
                    return  # same cver, same content
                # can happen via 2 commits within the same second or out-of-sync clocks
                raise Berror(f"B80416 conflicting commits for 'base/tree.json' cver {cver}")
            newest = session.exec(select(BasedVer).order_by(BasedVer.cver.desc()).limit(1)).first()
            if newest is not None:
                if newest.cver > cver:
                    e = f"B15828 ignoring base version {cver} because newer {newest.cver} exists"
                    raise Berror(e)
                newest_epoch = newest.epoch
                in_v = f" ignoring base version {cver}"
                if new_epoch < newest_epoch:
                    raise Berror(f"B68956 epoch {new_epoch} < existing epoch {newest_epoch};{in_v}")
                if new_epoch > newest_epoch + 1:
                    raise Berror(f"B43609 epoch {new_epoch} > next epoch {newest_epoch+1};{in_v}")
            blob_id = set_blob('base/tree.json', content, cver, psession=session)
            for name, entry in paths.items():
                if 'sha256sum' in entry:
                    path = 'base/' + name
                    with open(os.path.join(util.project_root_path, path), 'rb') as f:
                        data = f.read()
                    if hashlib.sha256(data).hexdigest() != entry['sha256sum']:
                        raise Berror(f"B80420 source hash mismatch: {path}")
                    set_blob(path, data, entry.get('cver', cver), psession=session)
            session.add(BasedVer(cver=cver, blob_id=blob_id, epoch=new_epoch))
            session.commit()
            logger.info(f"B96927 indexed new base version {cver} (epoch {new_epoch})")
    except Berror as e:
        logger.error(str(e))
    except (OSError, ValueError, KeyError) as e:
        logger.error(f"B57645 cannot index base release: {e}")


def check_base_test_levels() -> None:
    """Log errors if no base version is tested. Normally run 5 minutes after startup."""
    with Session(engine) as session:
        statement = select(BasedVer).order_by(BasedVer.cver.desc()).limit(1)
        bv: BasedVer = session.exec(statement).one_or_none()  # *latest* version
        if bv is None:
            logger.error(f"B53565 cannot find a base version")  # should never happen
            return
        for p in Platform:
            if session.exec(select(Base.id).where(Base.platform == p).limit(1)).first() is None:
                continue  # don't warn about platforms for which there are no base routers
            if bv.test_level(p).value < TestLevel.CAN_UPDATE.value:
                canaries = canary_list(p)
                error_msg = f"cver {bv.cver} testing on platform {p.value} failed"
                n = len(canaries)
                if n == 0:
                    logger.warning(
                        f"B15159 {error_msg} because there are no canary testers; add via: "
                        + '''bbadmin sqlite3 .config/bitburrow/data.sqlite'''
                        + ''' "UPDATE base SET min_test_level = 'UNTESTED' '''
                        + '''WHERE subd IS 'y99g';"'''
                    )
                else:
                    pl = "tester" if n == 1 else "testers"
                    logger.warning(f"B97013 {error_msg} ({n} canary {pl}: {",".join(canaries)})")


def update_max_epoch(base: Base):
    """Returns a SQLAlchemy expression to find the largest allowed epoch for the given base."""
    return (
        select(BasedVer.epoch + 1)
        .where(BasedVer.cver == base.file_xver[:7], BasedVer.epoch >= oldest_compatible_base_epoch)
        .scalar_subquery()
    )


def newest_approved_ver(
    base: Base,
    session: Session,
    is_new_install: bool,
) -> BasedVer | None:
    """Return the newest approved release the base can install."""
    statement = select(BasedVer).order_by(BasedVer.cver.desc())
    statement = statement.where(BasedVer.epoch >= oldest_compatible_base_epoch)
    if not is_new_install:
        statement = statement.where(BasedVer.epoch <= update_max_epoch(base))
    bvs = session.exec(statement).all()
    if base.platform:
        for bv in bvs:
            if bv.test_level(base.platform).value >= base.min_test_level.value:
                return bv
    else:  # unknown platform, e.g. new bases: approved if *any* platform is tested
        # ChatGPT thinks should require INIT and SYSTEMD approval, but not all hubs have these
        for bv in bvs:
            if any(bv.test_level(p).value >= base.min_test_level.value for p in any_platform):
                return bv
    return None


def fail_update(session: Session, task: BaseTask, now: DateTime) -> None:
    """Settle an open update attempt and account for its failure once."""
    task.update_deadline = None
    task.status = BaseTaskStatus.FAILED
    task.finished_at = now
    target_cver = task.args['target_xver'][:7]
    bv = session.exec(select(BasedVer).where(BasedVer.cver == target_cver)).one_or_none()
    if bv is None:
        return
    bv.used_total += 1
    bv.used_fails += 1
    if bv.used_fails >= 7 and bv.used_fails * 2 >= bv.used_total:
        logger.error(f"B21382 base {bv.cver} failed {bv.used_fails} of {bv.used_total} attempts")
        for platform in Platform:
            setattr(bv, f'test_level_{platform.value}', TestLevel.FAILED)
        statement = (
            sqlalchemy.update(BaseTask)
            .where(
                BaseTask.status == BaseTaskStatus.QUEUED,
                BaseTask.method == 'update',
                BaseTask.update_deadline.is_(None),
                BaseTask.args['target_xver'].as_string().startswith(bv.cver + '-'),
            )
            .values(status=BaseTaskStatus.FAILED, finished_at=now)
        )
        session.exec(statement)


def expire_updates(session: Session, now: DateTime, *, base_id: int | None = None) -> None:
    """Fail overdue confirmations within the caller's write transaction."""
    statement = select(BaseTask, Base.subd).join(Base).where(BaseTask.update_deadline <= now)
    if base_id is not None:
        statement = statement.where(BaseTask.base_id == base_id)
    for task, subd in session.exec(statement).all():
        target_xver = task.args['target_xver']
        logger.info(f"B10537 base {subd} failed to update to {target_xver} before the deadline")
        fail_update(session, task, now)


def get_adopt5l_version(subd: str) -> tuple[str, dict]:
    """Return the approved release xver, tree.json data."""
    with Session(engine) as session:
        base = session.exec(select(Base).where(Base.subd == subd)).one_or_none()
        if base is None:
            raise Berror(f"B41474 cannot find subd {subd}")
        bv: BasedVer | None = newest_approved_ver(base, session, is_new_install=True)
        if bv is None:
            raise Berror("B80426 no approved base version for installation")
        return bv.xver(), json.loads(session.get(Blob, bv.blob_id).content)


def process_ping(base_id: int, ip: str, telem_data: dict, subd: str) -> None:
    """Record telemetry, confirm the active update if reported, and schedule eligible updates."""
    uptime, idle = parse_proc_uptime(telem_data.get('proc_uptime'))
    load_01m, load_05m, load_15m = parse_proc_loadavg(telem_data.get('proc_loadavg'))
    meminfo = parse_proc_meminfo(telem_data.get('proc_meminfo'))
    net_dev = parse_proc_net_dev(telem_data.get('proc_net_dev'))
    route = parse_proc_net_route(telem_data.get('proc_net_route'))
    os_release = parse_os_release(telem_data.get('etc_os_release'))
    def_route_if = route.get('iface')
    def_route_stats = net_dev.get(def_route_if, dict()) if def_route_if else dict()
    enqueue_update_xver = None
    with Session(engine) as session:
        session.connection().exec_driver_sql('BEGIN IMMEDIATE')  # Sqlite transaction
        base: Base = session.get(Base, base_id)
        if base is None:
            raise Berror(f"B56665 cannot find base {base_id}")
        now = DateTime.now(TimeZone.utc)
        expire_updates(session, now)
        ## 1. store telemetry; as of 2026-05-19, adds around 99 KB per base per day to DB size
        telemetry = Telemetry(
            base_id=base.id,
            created_at=now,
            ip=ip,
            uptime=uptime,
            idle=idle,
            load_01m=load_01m,
            load_05m=load_05m,
            load_15m=load_15m,
            mem_total=meminfo.get('MemTotal'),
            mem_avail=meminfo.get('MemAvailable'),
            mem_free=meminfo.get('MemFree'),
            net_rx=sum(v['rx'] for k, v in net_dev.items() if k != 'lo'),
            net_tx=sum(v['tx'] for k, v in net_dev.items() if k != 'lo'),
            def_route_if=def_route_if,
            def_route_gateway=route.get('gateway'),
            def_route_rx=def_route_stats.get('rx'),
            def_route_tx=def_route_stats.get('tx'),
            os_id=os_release.get('ID', 'unknown'),
            os_version_id=os_release.get('VERSION_ID'),
        )
        session.add(telemetry)  # don't session.commit() here (would end transaction)
        ## 2. set base.platform if needed
        try:
            platform = Platform(telem_data.get('platform'))
        except (TypeError, ValueError):
            if telemetry.os_id.lower().startswith('openwrt'):
                platform = Platform.INIT
            else:
                platform = Platform.SYSTEMD
            e = f"B42419 cannot read platform; using '{platform}' from os_id"  # bug in base.lua
            logger.warning(util.front_berror_code(e, subd, ip))
        if base.platform != platform:
            if base.platform is not None:
                e = f"B14954 platform changed from {base.platform} to {platform}"
                logger.warning(util.front_berror_code(e, subd, ip))
            base.platform = platform
        ## 3. process file_xver provided by the base router
        statement = select(BaseTask).where(
            BaseTask.base_id == base_id, BaseTask.update_deadline.is_not(None)
        )
        pending_update = session.exec(statement).one_or_none()
        target_xver = pending_update.args['target_xver'] if pending_update is not None else None
        ping_xver = telem_data.get('file_xver')  # file_xver reported by base router
        if not isinstance(ping_xver, str) or len(ping_xver) != len(default_xver):
            e = f"B89068 invalid file_xver: {ping_xver}"
            logger.warning(util.front_berror_code(e, subd, ip))
            ping_xver = default_xver
        elif ping_xver != base.file_xver:
            if ping_xver > base.file_xver:
                e = f"B00672 updated from {base.file_xver} to {ping_xver}"
                logger.info(util.front_berror_code(e, subd, ip))
            else:
                e = f"B05553 unintended backport from {base.file_xver} to {ping_xver}"
                logger.warning(util.front_berror_code(e, subd, ip))
            base.file_xver = ping_xver
            if target_xver and ping_xver != target_xver:
                e = f"B97229 expected update to {target_xver} but reports {ping_xver}"
                logger.warning(util.front_berror_code(e, subd, ip))
        statement = select(BasedVer).where(BasedVer.cver == ping_xver[:7])
        commit_bv = session.exec(statement).one_or_none()
        confirmed_update = pending_update is not None and ping_xver == target_xver
        if confirmed_update:
            pending_update.update_deadline = None
            if pending_update.status != BaseTaskStatus.DONE:
                pending_update.status = BaseTaskStatus.DONE
                pending_update.finished_at = now
            if commit_bv is not None:
                commit_bv.used_total += 1
        ping_tl = ping_xver[8 + any_platform.index(platform)]
        ## 4. promote base version if appropriate
        promote_to = None
        # for testing, reinstall the same release: prior → new-a, new-a → new-e, new-e → new-g
        if confirmed_update and ping_tl == TestLevel.CAN_PING.value:
            promote_to = TestLevel.CAN_UPDATE
        elif ping_tl < TestLevel.CAN_PING.value:  # ping-after-update from prior commit
            promote_to = TestLevel.CAN_PING
        if commit_bv is not None:
            commit_level = commit_bv.test_level(platform)
            if promote_to:
                before = commit_bv.pver(platform)  # e.g. 0tf4ijm-.e..
                if commit_level == TestLevel.FAILED:
                    e = f"B98413 base {before} is marked as failed; not promoting"
                    logger.warning(util.front_berror_code(e, subd, ip))
                elif promote_to.value > commit_level.value:
                    setattr(commit_bv, f'test_level_{platform.value}', promote_to)
                    after = commit_bv.pver(platform)
                    session.add(commit_bv)  # don't session.commit() here (would end transaction)
                    e = f"B39596 promoted base {before} to test level {after[8:]}"
                    logger.info(util.front_berror_code(e, subd, ip))
        else:  # unknown version
            e = f"B12284 unknown version base {ping_xver}"
            logger.warning(util.front_berror_code(e, subd, ip))
        ## 5. enqueue base update if ready
        approved_bv = newest_approved_ver(base, session, is_new_install=False)
        if approved_bv is None:
            e = f"B74409 no approved base version available on {platform}"
            logger.debug(util.front_berror_code(e, subd, ip))
        else:
            test_levels = ''.join(
                ping_xver[i + 8] if p == platform else '.' for i, p in enumerate(Platform)
            )
            # ping_pver is file version from base router, but with '.' for irrelevant platforms
            ping_pver = f'{ping_xver[0:7]}-{test_levels}'
            approved_pver = approved_bv.pver(platform)
            if ping_pver > approved_pver:  # string-compare, e.g. '0tf4ijm-.e..'
                e = f"B16354 unapproved version {ping_pver} > {approved_pver}"
                logger.warning(util.front_berror_code(e, subd, ip))
            elif ping_pver < approved_pver:
                enqueue_update_xver = approved_bv.xver()
        session.commit()
    # enqueue_task() opens another session, so release our transaction first
    if enqueue_update_xver:
        task_id = enqueue_task(
            base_id=base_id,
            method='update',
            args={'target_xver': enqueue_update_xver},
            priority=5,
            dedupe=3,
        )
        e = f"B90867 launched task {task_id} update from base {ping_pver}"
        logger.debug(util.front_berror_code(e, subd, ip))


###
### DB table Blob - store certain binary data
###


class Blob(SQLModel, table=True):
    __table_args__ = (
        sqlalchemy.UniqueConstraint('path', 'version', name='uq_file_path_version'),
        sqlalchemy.UniqueConstraint('id', 'version', name='uq_blob_id_version'),
    )
    id: int | None = Field(primary_key=True, default=None)
    path: str = Field(index=True, default='')
    version: str = Field(index=True, default='')
    content: bytes = b''


def get_blob(path: str, version: str | None = None) -> bytes | None:
    with Session(engine) as session:
        statement = select(Blob).where(Blob.path == path)
        if version is None:  # note--version must be string-sortable
            statement = statement.order_by(Blob.version.desc()).limit(1)
        else:
            statement = statement.where(Blob.version == version)
        blob = session.exec(statement).first()
        return blob.content if blob is not None else None


def set_blob(
    path: str,
    content: bytes,
    version: str | None = None,  # 'None' will use the current time as a version number
    psession: Session | None = None,
) -> int:
    """Store a blob and return its ID. A supplied session owns the commit."""
    version = version or net.b36datetime()
    session = Session(engine) if psession is None else psession
    try:
        blob = session.exec(select(Blob).where(Blob.path == path, Blob.version == version)).first()
        if blob is not None:
            if blob.content == content:
                return blob.id
            raise Berror(f"B80427 immutable blob already exists: {path} {version}")
        blob = Blob(path=path, version=version, content=content)
        session.add(blob)
        session.flush()
        blob_id = blob.id
        if psession is None:
            session.commit()
        return blob_id
    except sqlalchemy.exc.IntegrityError as e:
        raise Berror(f"B75375 blob {path} version {version} already exists") from e
    finally:
        if psession is None:
            session.close()


###
### helper methods
###


def update_wg_show():
    now = DateTime.now(TimeZone.utc)
    last = getattr(update_wg_show, "last_update", None)  # FIXME: is this thread-safe?
    if last and now < last + TimeDelta(minutes=2):  # no need to update yet
        return
    update_wg_show.last_update = now
    with Session(engine) as session:
        hub_intf = session.get(Intf, hub_id)
        if hub_intf is None:  # WireGuard is not yet configured
            return
        lines = net.sudo_wg(['show', hub_intf.name, 'dump'])
        for line in lines.splitlines()[1:]:
            elements = line.split('\t')
            intf = session.exec(select(Intf).where(Intf.wg_pubkey == elements[0])).one_or_none()
            if intf:
                endpoint = elements[2]
                last_handshake = int(elements[4])
                # once in a blue moon, endpoint is '(none)' but last_handshake is 0, so check both
                if endpoint != '(none)' and last_handshake > 10:  # have valid 'latest handshake'
                    addr = urllib.parse.urlsplit(f'//{endpoint}').hostname  # strip port (IPv6-safe)
                    intf.last_endpoint = addr
                    intf.last_handshake = last_handshake
                    session.add(intf)
                    session.commit()
            else:
                logger.warning(f"B87408 peer {elements[0]} not in intf table")


def get_conf(intf_id) -> tuple:
    """Return config details for one WireGuard interface on one base (a .conf file of data)."""
    interface = dict()
    peers = list()
    # WireGuard config file docs: https://git.zx2c4.com/wireguard-tools/about/src/man/wg-quick.8
    with Session(engine) as session:
        intf: Intf = session.exec(
            select(Intf).where(Intf.id == intf_id)
        ).one()  # may raise NoResultFound
        if intf.backend_port:
            interface['ListenPort'] = str(intf.backend_port)
        interface['PrivateKey'] = intf.wg_privkey
        if intf.base_intf_id:  # single-peer
            interface['Address'] = f'{intf.ipv4allowed()},{intf.ipv6allowed()}'
        else:
            interface['Address'] = f'{intf.ipv4cidr()},{intf.ipv6cidr()}'
        if intf.other.get('DNS', None):
            interface['DNS'] = intf.other['DNS']
        interface['FwMark'] = str(intf.id + 24274090)
        interface['Table'] = str(intf.id + 83726675)
        interface['Name'] = intf.name  # non-standard conf
        if intf.base_intf_id:  # single-peer
            base = session.exec(select(Intf).where(Intf.id == intf.base_intf_id)).one()
            p = dict()
            p['PublicKey'] = base.wg_pubkey
            aip4 = ipaddress.ip_network(f"{base.ipv4()}/{intf.allowed_ipv4_subnet}", strict=False)
            aip6 = ipaddress.ip_network(f"{base.ipv6()}/{intf.allowed_ipv6_subnet}", strict=False)
            # p['PresharedKey'] = ...
            endpoint_ip = str(conf.get('frontend.ips')[0])
            if ':' in endpoint_ip and not endpoint_ip.startswith('['):
                endpoint_ip = f'[{endpoint_ip}]'
            p['Endpoint'] = f'{endpoint_ip}:{base.frontend_ports[0]}'
            if intf.keepalive:
                p['PersistentKeepalive'] = intf.keepalive
            p['AllowedIPs'] = f'{aip4},{aip6}'
            peers.append(p)
        else:  # for multi-peer, loop through them
            statement = select(Intf).where(Intf.base_intf_id == intf.id)
            for peer in session.exec(statement):
                if peer.wg_pubkey is None:  # a WireGuard connection is optional
                    logger.debug(f"B15160 no wg_pubvkey for Intf {peer.id}")
                    continue
                p = dict()
                p['PublicKey'] = peer.wg_pubkey
                p['AllowedIPs'] = f'{peer.ipv4allowed()},{peer.ipv6allowed()}'
                # Endpoint not needed on multi-peer end
                peers.append(p)
    return (interface, peers)


def get_conf_activate_peer(intf_id) -> tuple:
    """Return config details to update base (intf_id's peer) for connecting to intf_id."""
    interface = dict()
    peers = list()
    with Session(engine) as session:
        intf: Intf = session.exec(select(Intf).where(Intf.id == intf_id)).one()
        assert intf.base_intf_id is not None
        base = session.exec(select(Intf).where(Intf.id == intf.base_intf_id)).one()
        interface['Name'] = base.name
        p = dict()
        p['PublicKey'] = intf.wg_pubkey
        p['AllowedIPs'] = f'{intf.ipv4allowed()},{intf.ipv6allowed()}'
        # Endpoint not needed on multi-peer end
        peers.append(p)
    return (interface, peers)


def methodize(conf: tuple[dict, list[dict]], platform: str) -> str:
    method = IntfMethod.NONE
    i, peers = conf  # interface, peers
    out = list()
    wgif = i['Name']

    def output(cmd):  # add to 'out' after line-wrapping long lines
        line_prefix = ''
        next_prefix = '#   ' if cmd[0] == '#' else '    '  # full-line comments
        while cmd:  # line-wrap lines over 76 characters where possible
            m = re.match(r'(.{5,76})(?=\s|$)', cmd)
            if not m:
                m = re.match(r'(.+?)(?=\s|$)', cmd)
            cpart = m.group(1)
            cmd = cmd[len(cpart) :].lstrip()
            out.append(f'{line_prefix}{cpart}{" \\" if cmd else ""}')
            line_prefix = next_prefix

    def do(cmd: str):
        if method == IntfMethod.LOCAL:
            cmds = cmd.split(' ')
            if cmds[0] == 'sysctl':
                net.sudo_sysctl(cmds[1:])
            elif cmds[0] == 'ip':
                net.sudo_ip(cmds[1:])
            elif cmds[0] == 'wg':
                net.sudo_wg(cmds[1:])
            elif cmds[0] == 'iptables':
                net.sudo_iptables(cmds[1:])
            elif cmds[0] == '#':
                pass
            else:
                assert False, f"B79592 unknown command {cmds[0]}"
        else:
            n = 4  # replace '!FILE!...' args with a temp file (4 is arbitrary)
            for m in re.finditer(r' !FILE!([^\s]+)(?=\s|$)', cmd):
                output(f'''TMPKEY{n}="$(mktemp)"''')
                output(f'''trap 'rm -f "$TMPKEY{n}"' EXIT''')  # for security, clean-up
                output(f'''printf '%s' {m.group(1)} >"$TMPKEY{n}"''')
                cmd = cmd.replace(m.group(0), f''' "$TMPKEY{n}"''')
                n += 1
            output(cmd)

    def apply_conf():
        if method == IntfMethod.CONF:
            out.append('[Interface]')
            for k, v in i.items():
                out.append(f'{k} = {v}')
            for p in peers:
                out.append('')
                out.append('[Peer]')
                for k, v in p.items():
                    out.append(f'{k} = {v}')
        elif method == IntfMethod.LOCAL or method == IntfMethod.BASH:
            # configure WireGuard interface; see `systemctl status wg-quick@wg0.service`
            # do(f'sudo apt install -y wireguard')
            if addresses := i.get('Address', None):  # missing when activating peers
                do(f'sysctl net.ipv4.ip_forward=1')
                do(f'sysctl net.ipv6.conf.all.forwarding=1')
                addr = addresses.split(',')
                assert len(addr) == 2
                do(f'ip link add dev {wgif} type wireguard')
                do(f'ip link set mtu 1420 up dev {wgif}')
                do(f'ip -4 address add dev {wgif} {addr[0]}')
                do(f'ip -6 address add dev {wgif} {addr[1]}')
                do(f'wg set {wgif} private-key !FILE!{i['PrivateKey']}')
                if listen_port := i.get('ListenPort', None):
                    do(f'wg set {wgif} listen-port {listen_port}')
                # do('''LAN_DEV=$(ip route show default |head -1 |awk '{print $5}')''')
                # do(f'iptables -A FORWARD -i {wgif} -j ACCEPT')
                # do('iptables -t nat -A POSTROUTING -o $LAN_DEV -j MASQUERADE')
            if postup := i.get('PostUp', None):
                for cmd in re.findall(r'[^;\s][^;]*', postup):  # split at semicolons
                    # replace each '%i' with wgif
                    do(re.sub(r'( )%i(?=\s|$)', lambda m: m.group(1) + wgif, cmd))
            for p in peers:  # configured peers
                # docs: https://www.man7.org/linux/man-pages/man8/wg.8.html
                peer_cmd = f'wg set {wgif} peer {p['PublicKey']}'
                # be careful about spacing for these '+=' items: 1 space at start, 0 at end
                if preshared_key := p.get('PresharedKey', None):
                    peer_cmd += f' preshared-key !FILE!{preshared_key}'
                if endpoint := p.get('Endpoint', None):
                    peer_cmd += f' endpoint {endpoint}'
                if persistent_keepalive := p.get('PersistentKeepalive', None):
                    peer_cmd += f' persistent-keepalive {persistent_keepalive}'
                if allowed_ips := p.get('AllowedIPs', None):
                    peer_cmd += f' allowed-ips {allowed_ips}'
                do(peer_cmd)
            if addresses:  # when not just activating peers
                do(f'ip link set up dev {wgif}')
        elif method == IntfMethod.UCI:
            # do(f'opkg update')  # don't do if `wg` is already installed
            # do(f'opkg install wireguard-tools')
            if addresses := i.get('Address', None):  # missing when activating peers
                addr = addresses.split(',')
                assert len(addr) == 2
                do(f'uci set network.{wgif}=interface')
                do(f'uci set network.{wgif}.proto=wireguard')
                do(f'uci set network.{wgif}.private_key={i['PrivateKey']}')
                do(f'uci add_list network.{wgif}.addresses="{addr[0]}"')
                do(f'uci add_list network.{wgif}.addresses="{addr[1]}"')
                if listen_port := i.get('ListenPort', None):
                    do(f'uci set network.{wgif}.listen_port={listen_port}')
            for p in peers:  # configured peers
                do(f'PEER_ID="$(uci add network wireguard_{wgif})"')
                do(f'uci set network.$PEER_ID.public_key={p['PublicKey']}')
                do(f'uci add_list network.$PEER_ID.allowed_ips={p['AllowedIPs']}')
                if endpoint := p.get('Endpoint', None):
                    host, port = endpoint.rsplit(':', 1)
                    do(f'uci set network.$PEER_ID.endpoint_host={host}')
                    do(f'uci set network.$PEER_ID.endpoint_port={port}')
                if preshared_key := p.get('PresharedKey', None):
                    do(f'uci set network.$PEER_ID.preshared_key={preshared_key}')
                if persistent_keepalive := p.get('PersistentKeepalive', None):
                    do(f'uci set network.$PEER_ID.persistent_keepalive={persistent_keepalive}')
            # do('uci commit network')  # no need to write to permanent storage
            do('/etc/init.d/network reload')
            # DISCONNECT:
            # uci delete network.wgbb1
            # for s in $(uci show network |grep "=wireguard_wgbb1" |cut -d. -f2 |cut -d= -f1); do uci delete network.$s; done
            # /etc/init.d/network reload
        else:
            raise Berror(f"B10323 unknown IntfMethod {method}")

    platform_l = platform.split('.')
    platform_l1 = '.'.join(platform_l[0:1])
    platform_l2 = '.'.join(platform_l[0:2])
    if platform_l2 == 'local.linux':
        method = IntfMethod.LOCAL
        apply_conf()
        if i.get('Address'):  # interface-wide rules do not belong in peer activation
            do(f'''iptables --append FORWARD --in-interface {wgif} --jump ACCEPT''')
            do(
                '''iptables --table nat --append POSTROUTING --out-interface'''
                + f''' {net.default_route_interface()} --jump MASQUERADE'''
            )
    elif platform_l2 == 'linux.openwrt':
        for line in util.fix_lan_overlap_shell_code().splitlines():
            do(line)
        # FIXME: IPv6 is disabled by default on some OpenWrt routers, resulting in
        # `RTNETLINK answers: Permission denied` even as root. A possible
        # fix is:
        #     sysctl -w net.ipv6.conf.all.disable_ipv6=0
        #     sysctl -w net.ipv6.conf.default.disable_ipv6=0
        #     sysctl -w net.ipv6.conf.wgbb1.disable_ipv6=0
        method = IntfMethod.BASH
        apply_conf()
        for p in peers:
            for ip_net in p['AllowedIPs'].split(','):
                do(f"""ip route add {ip_net} dev {wgif}""")
        do(f"""# DISCONNECT: ip link del dev {wgif}""")
    elif platform_l1 == 'linux':
        method = IntfMethod.BASH
        # from https://www.wireguard.com/netns/#improved-rule-based-routing
        fwmark = i['FwMark']
        table = i['Table']
        do(f'''wg set {wgif} fwmark {fwmark}''')
        do(f''' ip route add default dev {wgif} table {table}''')
        do(f''' ip rule add not fwmark {fwmark} table {table}''')
        do(f''' ip rule add table main suppress_prefixlength 0''')
        do(
            f'''# DISCONNECT: ip rule del table main suppress_prefixlength 0;'''
            + f''' ip link del dev {wgif}'''
        )
    lines = '\n'.join(out) + '\n'
    if platform.endswith('.gzb'):
        return '\n'.join(util.gzbify(lines)) + '\n'
    else:
        return lines


def hub_intf_exists(session):
    return session.exec(select(Intf).where(Intf.id == hub_id)).first() is not None


def new_base_subd(session, base: Base) -> None:
    # a domain name that begins with a digit is legal but occasionally problematic;
    # up to 439,040 base routers; Linux probably can't handle nearly that many anyhow
    subd = lambda _: (lk.generate_login_key_letters(1) + lk.generate_login_key(3)).lower()
    set_unique_value(session, base, 'subd', retry=200, valuef=subd)


def create_hub_if_missing(session):
    """Don't call before needed in case conf.get('frontend.wg_port') is changed."""
    if not hub_intf_exists(session):
        # create the hub Base
        hub_base = Base(account_id=None, name="BitBurrow hub")
        new_base_subd(session, hub_base)
        session.add(hub_base)
        session.commit()
        assert hub_base.id == hub_id, f"B12466 unexpected {hub_base.id=}"
        # create the hub Intf
        hub_intf_id = new_intf(hub_base.id, base_is_hub=True)
        assert hub_intf_id == hub_id, f"B49296 unexpected {hub_intf_id=}"
        # launch WireGuard server (will be done at at startup from here on)
        hub_conf = get_conf(intf_id=hub_id)
        methodize(hub_conf, 'local.linux')


def new_base(account_id, is_base: bool, name: str) -> str:
    """Create a new base and return its subd."""
    with Session(engine) as session:
        if is_base:
            create_hub_if_missing(session)  # in case this is the first base router
        base = Base(account_id=account_id)
        new_base_subd(session, base)
        session.add(base)
        session.flush()  # make base.id available
        if (
            base.id != hub_id
            and session.exec(select(Base.id).where(Base.id != hub_id, Base.id != base.id)).first()
            is None
        ):  # the *first* base must be a canary tester; see also berror code 15159
            base.min_test_level = TestLevel.UNTESTED
        base.name = name
        session.commit()  # save the name and test level before new_intf() opens another session
        if is_base:  # create an Intf for a WireGuard connection between the new base and the hub
            hub_peer_id = new_intf(base_id=base.id, base_intf_id=hub_id)
            logger.info(f"B16979 base {base.subd} completed adopt0c (Base {base.id} created)")
        else:
            logger.debug(f"B04560 base {base.id} created")
        return base.subd


def get_base_by_ott_id(lsid: int) -> Base:
    with Session(engine) as session:
        try:
            return session.exec(select(Base).where(Base.ott_id == lsid)).one()
        except sqlalchemy.exc.NoResultFound:
            raise Berror(f"B65142 base for OTT {lsid} not found")
        except sqlalchemy.exc.MultipleResultsFound:
            raise Berror(f"B05298 multiple bases found for OTT {lsid}")


@contextmanager
def base_by_subd(subd: str, account_id: int | None = None):
    """Yield a base and commit changes. With account_id, enforce setup access."""
    # 'expire_on_commit=False' keeps fields loaded
    with Session(engine, expire_on_commit=False) as session:
        statement = select(Base).where(Base.subd == subd)
        if account_id is not None:
            account = session.exec(select(Account).where(Account.id == account_id)).one()
            statement = statement.where(Base.id != hub_id)  # the hub is not a setup target
            if account.kind != AccountKind.ADMIN:
                statement = statement.where(Base.account_id == account_id)
        try:
            base = session.exec(statement).one_or_none()
        except sqlalchemy.exc.MultipleResultsFound:
            raise Berror(f"B53274 multiple bases found for subd {subd}")
        if base is None and account_id is None:
            raise Berror(f"B59719 base for subd {subd} not found")
        try:
            yield base
            session.commit()
        except Exception:
            session.rollback()
            raise


def iter_get_base_by_account_id(aid: int | None):
    """Yield each base for account aid."""
    with Session(engine) as session:
        if aid is None:
            statement = select(Base).where(Base.id != hub_id)  # don't show the hub row
        else:
            statement = select(Base).where(Base.account_id == aid)
        for base in session.exec(statement):
            yield base


def update_base_dns(subd: str, ip: str) -> None:
    """Replace the A or AAAA RRset for a base's current address."""
    domain = conf.get('frontend.domain')
    fqdn = f'{subd}.{domain}.'
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        raise Berror(f"B98125 invalid IP address for DNS update: {ip}") from None
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id is not None:
            raise Berror(f"B98126 cannot publish a scoped IPv6 address: {ip}")
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped  # socket peers may use IPv4-mapped IPv6 notation
    kind = 'A' if address.version == 4 else 'AAAA'
    try:
        key = dns.tsig.Key('bitburrow-ddns', conf.get('backend.tsig_key'), dns.tsig.HMAC_SHA256)
    except (TypeError, ValueError, dns.exception.DNSException):
        raise Berror("B48181 invalid backend.tsig_key")
    try:
        update = dns.update.Update(f'{domain}.', keyring=key)
        update.replace(fqdn, 60, kind, str(address))
        response = dns.query.tcp(update, '127.0.0.1', timeout=5)
    except (OSError, EOFError, NotImplementedError, dns.exception.DNSException) as e:
        raise Berror(f"B82060 DNS update failed for {fqdn}: {e}") from None
    if not response.had_tsig:  # older dnspython may accept unsigned replies to signed requests
        raise Berror(f"B41683 DNS update failed for {fqdn}: missing TSIG signature")
    if (rcode := response.rcode()) != dns.rcode.NOERROR:
        raise Berror(f"B54466 DNS update failed for {fqdn}: {dns.rcode.to_text(rcode)}")


def update_base_endpoint(base_id: int, ip: str) -> None:
    with Session(engine) as session:
        base: Base = session.get(Base, base_id)
        if base is None:
            raise Berror(f"B98129 cannot update endpoint for deleted base {base_id}")
        update_base_dns(base.subd, ip)
        previous_ip, subd = base.last_endpoint, base.subd
        base.last_endpoint = ip  # failures leave the old value, so the next ping retries
        session.add(base)
        session.commit()
        logger.info(f"B98128 base {subd} IP changed from {previous_ip} to {ip}")


def delete_base(id: int) -> None:
    with Session(engine) as session:
        base: Base = session.get(Base, id)
        if base is None:
            logger.error(f"B54609 cannot find base {id} in delete_base()")
            return
        ott_id = base.ott_id
        intf_ids = session.exec(select(Intf.id).where(Intf.base_id == id)).all()
        session.exec(delete(Telemetry).where(Telemetry.base_id == id))
        session.exec(delete(BaseTask).where(BaseTask.base_id == id))
        if intf_ids:
            session.exec(update(Account).where(Account.intf_id.in_(intf_ids)).values(intf_id=None))
            session.exec(
                update(Intf)
                .where(Intf.base_intf_id.in_(intf_ids))
                .values(base_intf_id=None)  # clear 'pointer' to peer Intf we're about to delete
            )
            session.exec(delete(Intf).where(Intf.base_id == id))
        logger.info(f"B74506 deleting Base {base.subd} (id {id})")
        session.delete(base)
        if ott_id is not None:
            ott = session.get(LoginSession, ott_id)
            if ott is not None and ott.kind == LoginSessionKind.BASE_OTT:
                session.delete(ott)
        session.commit()


def get_adopt5c_code(
    base_id, api_path: str, action: str, ip: str = "(unknown)"
) -> tuple[str, int | None]:
    """Return startup code and its OTT ID, or a status message and None."""
    if not hasattr(get_adopt5c_code, 'cache'):
        get_adopt5c_code.cache = dict()
        get_adopt5c_code.cache_lock = threading.Lock()
    now = DateTime.now(TimeZone.utc)
    # return the code and its OTT ID together while this lock prevents regeneration
    with get_adopt5c_code.cache_lock:
        for cached_base_id, (expires_at, _) in list(get_adopt5c_code.cache.items()):
            if expires_at <= now:
                del get_adopt5c_code.cache[cached_base_id]
        with Session(engine) as session:
            base: Base = session.exec(select(Base).where(Base.id == base_id)).one_or_none()
            if not base:
                raise Berror(f"B24371 cannot find base {base_id}")

            def create_new_ott():
                server_token_timedelta = TimeDelta(
                    minutes=45
                )  # max time for base router to call API
                # if changing max time above, search: tag_ott_valid_for
                token, lsid = new_login_session(base.account_id, server_token_timedelta)
                base.ott_id = lsid
                session.commit()
                logger.info(
                    f"B87566 base {base.subd} completed adopt5a from {ip} (OTT {lsid} created)"
                )
                # note: if token[0] or token[22] is '-', echo still just echos, i.e. it
                # doesn't complain about an invalid option :-)
                value = util.adopt5c_shell_code(
                    token,
                    ott_filename(base.subd),
                    conf.base_url() + api_path.format(subd=base.subd),
                )
                cache_ttl = TimeDelta(
                    hours=1
                )  # cache expires after 60 minutes and is purged on access
                get_adopt5c_code.cache[base_id] = (now + cache_ttl, value)
                return value, lsid

            if action == 'regenerate':  # create a new OTT no matter what
                get_adopt5c_code.cache.pop(base_id, None)
                if base.ott_id is not None:  # invalidate former OTT
                    log_out(base.ott_id)
                    base.ott_id = None
                return create_new_ott()
            ls: LoginSession | None = None
            if base.ott_id is not None:  # base has OTT id
                ls = session.exec(
                    select(LoginSession).where(LoginSession.id == base.ott_id)
                ).one_or_none()
                if not ls:
                    logger.warning(f"B82963 base {base_id} OTT id seems to not exist")
                    if action == 'issue' or action == 'regenerate':
                        base.ott_id = None
                        session.commit()
                    # else 'view', meaning we must leave a dangling OTT reference untouched
                else:  # OTT exists
                    if ls.valid_until.replace(tzinfo=TimeZone.utc) <= now:
                        if base.adopt_state() >= 'adopt6c':
                            # e.g. a regenerated OTT that has expired
                            return "(code has already been processed)", None
                        else:
                            return "(code has expired)", None
                    # valid OTT exists
                    assert ls.kind == LoginSessionKind.BASE_OTT
                    cached = get_adopt5c_code.cache.get(base_id)
                    if cached is None:
                        logger.warning(f"B21159 base {base.subd} cached OTT lost; hub restarted?")
                        return "(unable to display)", None
                    else:
                        expires_at, value = cached  # expires_at was checked above
                        return value, ls.id
            # no OTT
            if base.adopt_state() >= 'adopt6c':  # OTT does not exist, but base is adopted
                return "(code has been used and accepted)", None
            if action == 'issue' or action == 'regenerate':
                return create_new_ott()
            else:
                return "(unable to display)", None


def store_adopt6c_pubkey(base_id, auth_pubkey: str):
    with Session(engine) as session:
        try:
            base: Base = session.exec(select(Base).where(Base.id == base_id)).one()
        except sqlalchemy.exc.NoResultFound:
            raise Berror(f"B49534 base {base_id} not found")
        base.auth_pubkey = auth_pubkey
        session.add(base)
        session.commit()


def store_wg_pubkey(base_id, wg_pubkey: str) -> tuple[dict, list[dict]]:
    """Activate the base's hub peer and return get_conf() for its local interface."""
    try:
        key = base64.b64decode(wg_pubkey, validate=True)
    except (ValueError, TypeError):
        raise Berror("B63891 invalid WireGuard public key") from None
    if len(key) != 32 or not any(key) or base64.b64encode(key).decode() != wg_pubkey:
        raise Berror("B63892 invalid WireGuard public key")
    with Session(engine) as session:
        try:
            base: Base = session.exec(select(Base).where(Base.id == base_id)).one()
        except sqlalchemy.exc.NoResultFound:
            raise Berror(f"B99176 base {base_id} not found")
        statement = select(Intf).where(Intf.base_id == base.id, Intf.base_intf_id == hub_id)
        try:
            intf: Intf = session.exec(statement).one()
        except sqlalchemy.exc.NoResultFound:
            raise Berror(f"B92660 wgbb{base.subd}1 not found")
        except sqlalchemy.exc.MultipleResultsFound:
            raise Berror(f"B59694 multiple wgbb{base.subd}1 found")
        if intf.wg_pubkey and intf.wg_pubkey != wg_pubkey:
            hub_intf = session.get(Intf, intf.base_intf_id)
            net.sudo_wg(['set', hub_intf.name, 'peer', intf.wg_pubkey, 'remove'])  # removed old key
        intf.wg_pubkey = wg_pubkey
        session.add(intf)
        session.commit()
        hub_peer_conf = get_conf_activate_peer(intf.id)
        methodize(hub_peer_conf, 'local.linux')  # runs 'wg set wgbby99g1 peer ... allowed-ips ...'
        return get_conf(intf.id)


def hub_peer_id(base_id) -> int | None:
    """Return the id of the intf on the base which connects to the hub, or None if unmanaged."""
    with Session(engine) as session:
        try:
            intf = session.exec(
                select(Intf).where(
                    Intf.base_id == base_id,
                    Intf.base_intf_id == hub_id,
                )
            ).one()
            return intf.id
        except (sqlalchemy.exc.NoResultFound, sqlalchemy.exc.MultipleResultsFound):
            return None


def on_startup() -> None:
    """Create the WireGuard interface to listen for base routers."""
    delete_our_wgif(isShutdown=False)
    try:
        hub_conf = get_conf(intf_id=hub_id)
        methodize(hub_conf, 'local.linux')
    except sqlalchemy.exc.NoResultFound:
        logger.debug(f"B09363 hub Intf does not yet exist")  # see create_hub_if_missing()


def delete_our_wgif(isShutdown):  # clean up wg network interfaces
    for s in re.split(r'(?:^|\n)interface:\s*', net.sudo_wg()):
        if s == '' or s == '\n':
            continue
        if_name = re.match(r'\S+', s).group(0)
        if if_name.startswith(wgif_prefix):  # if it was ours, it's safe to delete
            if isShutdown:
                logger.debug(f"Removing wg interface {if_name}")
            else:
                logger.warning(f"Removing abandoned wg interface {if_name}")
            net.sudo_ip(['link', 'del', 'dev', if_name])


def on_shutdown():
    net.sudo_undo_iptables()
    delete_our_wgif(isShutdown=True)


def simplify(obj):
    """Return a serializable version of a SQLModel class or structure containing a class.

    Example usage: json.dumps(simplify(data_structure))
    """
    if isinstance(obj, SQLModel):
        return simplify(obj.model_dump())
    if isinstance(obj, list):
        return [simplify(item) for item in obj]
    if isinstance(obj, dict):
        return {k: simplify(v) for k, v in obj.items()}
    return obj
