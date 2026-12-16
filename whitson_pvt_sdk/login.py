import base64
import hashlib
import hmac
import logging
import math
import secrets
import socketserver
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import cache
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Literal, TypeVar, assert_never
from urllib.parse import parse_qs, urlsplit

import httpx2
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, computed_field

from whitson_pvt_sdk._login_page import Outcome, Page, Redirect, login_answer
from whitson_pvt_sdk._oauth import (
    AuthConfig,
    DeviceAuthorization,
    OAuthError,
    ProviderMetadata,
    TokenResponse,
    discover,
    fetch_auth_config,
    oauth_client,
    post_oauth,
    revoke_refresh_token,
)
from whitson_pvt_sdk._store import CredentialStore, KeyringCleanup, RemovedLogin
from whitson_pvt_sdk._trust import (
    AudienceChanged,
    Confirmation,
    FirstUse,
    IssuerChanged,
    Proceed,
    host_trust,
    login_decision,
)
from whitson_pvt_sdk.credentials import ApiToken, StoredLogin, host_name, same_origin
from whitson_pvt_sdk.errors import ConfigurationError, LoginError, SDKError

__all__ = [
    "CALLBACK_PORTS",
    "READ_SCOPES",
    "AllScopes",
    "AudienceChanged",
    "BrowserLogin",
    "BrowserOpened",
    "BrowserStarted",
    "ChosenScopes",
    "CodeInstead",
    "Confirmation",
    "DeviceCode",
    "DeviceLogin",
    "FirstUse",
    "IssuerChanged",
    "LoggedOut",
    "LoginDenied",
    "LoginMethod",
    "LoginTimedOut",
    "NewLogin",
    "NoBrowser",
    "Notice",
    "ScopeChoice",
    "login",
    "logout",
    "logout_all",
]

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

READ_SCOPES = "read"

# Each must be registered as http://127.0.0.1:<port>/callback on the Auth0 command-line application.
CALLBACK_PORTS = (52817, 54631, 57493, 61287)

_Verified = TypeVar("_Verified")

_logger = logging.getLogger(__name__)


class BrowserOpened(BaseModel):
    model_config = ConfigDict(frozen=True)


class NoBrowser(BaseModel):
    model_config = ConfigDict(frozen=True)

    reason: str


class BrowserLogin(BaseModel):
    model_config = ConfigDict(frozen=True)

    open_browser: Callable[[str], BrowserOpened | NoBrowser]
    timeout: float = Field(default=900.0, gt=0)
    start_timeout: float = Field(default=60.0, gt=0)


class DeviceLogin(BaseModel):
    model_config = ConfigDict(frozen=True)


LoginMethod = BrowserLogin | DeviceLogin


class DeviceCode(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["device_code"] = "device_code"
    verification_uri: str
    verification_uri_complete: str | None
    user_code: str
    expires_in: int
    expires_at: AwareDatetime

    @property
    def link(self) -> str:
        return self.verification_uri_complete or self.verification_uri

    @property
    def expiry(self) -> str:
        minutes = math.ceil(self.expires_in / 60)
        return (
            f"The code expires in {minutes} minute{'s' if minutes != 1 else ''}, "
            f"at {self.expires_at:%H:%M} UTC."
        )

    @computed_field
    @property
    def message(self) -> str:
        action = "confirm" if self.verification_uri_complete else "enter"
        return f"Open {self.link} and {action} the code {self.user_code} to log in. {self.expiry}"


class BrowserStarted(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["browser_started"] = "browser_started"
    start_url: str

    @computed_field
    @property
    def message(self) -> str:
        return f"Opened a browser to log in. If it did not open, visit:\n{self.start_url}"


class CodeInstead(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["code_instead"] = "code_instead"
    reason: str

    @computed_field
    @property
    def message(self) -> str:
        return f"{self.reason}, so logging in with a code instead."


Notice = BrowserStarted | CodeInstead | DeviceCode


class AllScopes(BaseModel):
    model_config = ConfigDict(frozen=True)


class ChosenScopes(BaseModel):
    model_config = ConfigDict(frozen=True)

    names: frozenset[str] = Field(min_length=1)


ScopeChoice = AllScopes | ChosenScopes


Revocation = Literal["revoked", "not_offered", "failed", "skipped"]


class NewLogin(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str
    credential: ApiToken
    requested: tuple[str, ...]
    granted: tuple[str, ...]


class LoginDenied(BaseModel):
    model_config = ConfigDict(frozen=True)

    reason: str | None


class LoginTimedOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    seconds: int


class LoggedOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str
    revocation: Revocation
    keyring: KeyringCleanup


def login(
    base_url: str,
    method: LoginMethod,
    *,
    output: Callable[[Notice], None],
    verify: Callable[[NewLogin], _Verified],
    scopes: ScopeChoice = AllScopes(),
    confirm: Callable[[Confirmation], bool] | None = None,
    trust_host: bool = False,
) -> _Verified | LoginDenied | LoginTimedOut:
    trusted = host_trust(base_url, trust_host=trust_host)
    url = trusted.url
    with oauth_client() as http:
        config = fetch_auth_config(http, url)
        decision = login_decision(
            trusted,
            config.issuer,
            config.audience,
            CredentialStore.from_environment().remembered(url),
        )
        requested = _requested_scopes(scopes, config, url)
        match decision:
            case Proceed():
                pass
            case FirstUse() | IssuerChanged() | AudienceChanged() as confirmation:
                if confirm is None:
                    raise ConfigurationError(
                        f"{confirmation.describe()} Pass confirm= to login() to ask the user."
                    )
                if not confirm(confirmation):
                    raise LoginError(f"The login to {url} was cancelled; nothing was stored.")
        provider = discover(http, config.issuer)
        match _sign_in(http, config, provider, requested, method, output):
            case LoginDenied() | LoginTimedOut() as unfinished:
                return unfinished
            case TokenResponse() as token:
                pass
        if token.refresh_token is None:
            raise LoginError(
                f"{config.issuer} returned no refresh token; the login cannot be kept. "
                "Ask the deployment's administrator to allow offline access for the CLI."
            )
        stored = StoredLogin(
            base_url=url,
            issuer=config.issuer,
            client_id=config.client_id,
            audience=config.audience,
            token_endpoint=provider.token_endpoint,
            access_token=token.access_token,
            refresh_token=token.refresh_token,
            expires_at=token.expires_at(),
        )
        try:
            verified = verify(
                NewLogin(
                    url=url,
                    credential=ApiToken(token=token.access_token),
                    requested=requested,
                    granted=token.granted(requested),
                )
            )
        except Exception:
            if _revocation(http, lambda _: provider, stored) != "revoked":
                _logger.warning(
                    "The refresh token of the login that was not kept could not be revoked; "
                    "it stays valid until it expires."
                )
            raise
    with CredentialStore.from_environment().transaction() as transaction:
        transaction.put(stored)
        transaction.set_default(stored.base_url)
    return verified


def logout(base_url: str) -> LoggedOut | None:
    with CredentialStore.from_environment().transaction() as transaction:
        removed = transaction.remove(base_url)
    return None if removed is None else _revoke([removed])[0]


def logout_all() -> list[LoggedOut]:
    with CredentialStore.from_environment().transaction() as transaction:
        removed = [transaction.remove(url) for url in transaction.urls()]
    return _revoke([entry for entry in removed if entry is not None])


def _requested_scopes(choice: ScopeChoice, config: AuthConfig, url: str) -> tuple[str, ...]:
    match choice:
        case AllScopes():
            return config.scopes
        case ChosenScopes(names=names):
            offered = config.scopes
            choices = f"Choose from {', '.join(offered)}, or {READ_SCOPES} for every *:read scope."
            unknown = sorted(names - {READ_SCOPES, *offered})
            if unknown:
                raise ConfigurationError(
                    f"{url} does not offer the scope {', '.join(unknown)}. {choices}"
                )
            requested = tuple(
                scope
                for scope in offered
                if scope in names or (READ_SCOPES in names and scope.endswith(":read"))
            )
            if not requested:
                raise ConfigurationError(f"{url} offers no *:read scope. {choices}")
            return requested


def _scope_parameter(scopes: tuple[str, ...]) -> str:
    return " ".join([*scopes, "offline_access"])


_SignedIn = TokenResponse | LoginDenied | LoginTimedOut


def _sign_in(
    http: httpx2.Client,
    config: AuthConfig,
    provider: ProviderMetadata,
    requested: tuple[str, ...],
    method: LoginMethod,
    output: Callable[[Notice], None],
) -> _SignedIn:
    match method:
        case DeviceLogin():
            return _device_flow(http, config, provider, requested, output)
        case BrowserLogin():
            match _browser_flow(http, config, provider, requested, method, output):
                case NoBrowser(reason=reason):
                    output(CodeInstead(reason=reason))
                    return _device_flow(http, config, provider, requested, output)
                case TokenResponse() | LoginDenied() | LoginTimedOut() as signed_in:
                    return signed_in


class _AwaitingStart(BaseModel):
    model_config = ConfigDict(frozen=True)


class _Started(BaseModel):
    model_config = ConfigDict(frozen=True)


class _CodeReceived(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: SecretStr


class _AuthorizationRefused(BaseModel):
    model_config = ConfigDict(frozen=True)

    error: OAuthError


class _StartedTwice(BaseModel):
    model_config = ConfigDict(frozen=True)


class _StateMismatch(BaseModel):
    model_config = ConfigDict(frozen=True)


_Listening = _AwaitingStart | _Started
_Finished = _CodeReceived | LoginDenied | _AuthorizationRefused | _StartedTwice


def _browser_flow(
    http: httpx2.Client,
    config: AuthConfig,
    provider: ProviderMetadata,
    requested: tuple[str, ...],
    method: BrowserLogin,
    output: Callable[[Notice], None],
) -> _SignedIn | NoBrowser:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    authorize = _Authorize(
        config=config,
        endpoint=provider.authorization_endpoint,
        scopes=requested,
        state=secrets.token_urlsafe(32),
        challenge=challenge.decode().rstrip("="),
    )
    with _callback_server(authorize) as server:
        match method.open_browser(server.start_url):
            case NoBrowser() as unavailable:
                return unavailable
            case BrowserOpened():
                output(BrowserStarted(start_url=server.start_url))
        outcome = server.wait(method)
    match outcome:
        case _CodeReceived(code=code):
            exchanged = post_oauth(
                http,
                provider.token_endpoint,
                {
                    "grant_type": "authorization_code",
                    "client_id": config.client_id,
                    "code": code.get_secret_value(),
                    "code_verifier": verifier,
                    "redirect_uri": server.redirect_uri,
                },
                TokenResponse,
            )
            match exchanged:
                case TokenResponse() as token:
                    return token
                case OAuthError() as error:
                    raise _refused(error)
        case _AuthorizationRefused(error=error):
            raise _refused(error)
        case _StartedTwice():
            raise LoginError(
                "The login link was opened more than once, so another program on this machine "
                "may have used it first; the login was stopped. Log in again."
            )
        case LoginDenied() | LoginTimedOut() | NoBrowser() as unfinished:
            return unfinished


def _refused(error: OAuthError) -> LoginError:
    return LoginError(f"The login was refused: {error.describe()}.")


class _Authorize(BaseModel):
    model_config = ConfigDict(frozen=True)

    config: AuthConfig
    endpoint: str
    scopes: tuple[str, ...]
    state: str
    challenge: str

    def url(self, redirect_uri: str) -> str:
        params = {
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": redirect_uri,
            "scope": _scope_parameter(self.scopes),
            "audience": self.config.audience,
            "state": self.state,
            "code_challenge": self.challenge,
            "code_challenge_method": "S256",
        }
        if self.config.connection is not None:
            params["connection"] = self.config.connection
        return str(httpx2.URL(self.endpoint).copy_merge_params(params))


def _callback_server(authorize: _Authorize) -> "_CallbackServer":
    failure: OSError | None = None
    for port in CALLBACK_PORTS:
        try:
            return _CallbackServer(port, authorize)
        except OSError as exc:
            failure = exc
    raise LoginError(
        "Could not listen for the browser login on 127.0.0.1 port "
        f"{', '.join(map(str, CALLBACK_PORTS))} ({failure.strerror if failure else 'no port'}). "
        "Stop the program using one of these ports and log in again, or log in with --device."
    )


class _CallbackServer(HTTPServer):
    # SO_REUSEADDR on Windows would let this bind over another program's listener on the port.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, port: int, authorize: _Authorize) -> None:
        super().__init__(("127.0.0.1", port), _CallbackHandler)
        origin = f"http://127.0.0.1:{self.server_address[1]}"
        nonce = secrets.token_urlsafe(32)
        self.expected_nonce = nonce
        self.redirect_uri = f"{origin}/callback"
        self.start_url = f"{origin}/start?n={nonce}"
        self.expected_state = authorize.state
        self.authorize_url = authorize.url(self.redirect_uri)
        self.result_url = authorize.config.login_result_url
        self.phase: _Listening | _Finished = _AwaitingStart()

    def handle_error(self, request: object, client_address: object) -> None:
        # The default prints a traceback to the user's terminal, as for a browser that hung up.
        return

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]

    def wait(self, method: BrowserLogin) -> _Finished | LoginTimedOut | NoBrowser:
        opened = time.monotonic()
        deadline = opened + method.timeout
        start_deadline = opened + method.start_timeout
        while True:
            now = time.monotonic()
            match self.phase:
                case _AwaitingStart() if now >= start_deadline:
                    return NoBrowser(
                        reason=f"The browser did not open the login link within "
                        f"{method.start_timeout:.0f} s"
                    )
                case _AwaitingStart():
                    until = min(deadline, start_deadline)
                case _Started():
                    until = deadline
                case (
                    _CodeReceived() | LoginDenied() | _AuthorizationRefused() | _StartedTwice()
                ) as finished:
                    return finished
            if now >= deadline:
                return LoginTimedOut(seconds=math.ceil(method.timeout))
            self.timeout = until - now
            self.handle_request()


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _CallbackServer
    timeout = 10

    def do_GET(self) -> None:
        target = urlsplit(self.path)
        query = parse_qs(target.query)
        match (target.path, self.server.phase):
            case ("/start", _AwaitingStart()) if self._nonce_matches(query):
                self.server.phase = _Started()
                self._redirect(self.server.authorize_url)
            case ("/start", _Started()) if self._nonce_matches(query):
                self.server.phase = _StartedTwice()
                self._answer("link_used")
            case ("/callback", _Started()):
                self._callback(query)
            case _:
                self._answer("not_found")

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.close_connection = True
        self._answer("not_found")

    def log_message(self, format: str, *args: object) -> None:
        return

    def _nonce_matches(self, query: dict[str, list[str]]) -> bool:
        return _matches(_single(query, "n"), self.server.expected_nonce)

    def _callback(self, query: dict[str, list[str]]) -> None:
        match _parse_callback(query, self.server.expected_state):
            case _StateMismatch():
                self._answer("other_login")
            case SecretStr() as code:
                self.server.phase = _CodeReceived(code=code)
                self._answer("logged_in")
            case OAuthError(error="access_denied", error_description=reason):
                self.server.phase = LoginDenied(reason=reason)
                self._answer("login_cancelled")
            case OAuthError() as error:
                self.server.phase = _AuthorizationRefused(error=error)
                self._answer("login_failed")

    def _redirect(self, location: str) -> None:
        self._start(302, length=0)
        self.send_header("Location", location)
        self.end_headers()

    def _answer(self, outcome: Outcome) -> None:
        match answer := login_answer(outcome, self.server.result_url):
            case Redirect(location=location):
                self._redirect(location)
            case Page() as page:
                self._start(page.status, length=len(page.body))
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Security-Policy", page.content_security_policy)
                self.end_headers()
                self.wfile.write(page.body)
            case _:
                assert_never(answer)

    def _start(self, status: int, *, length: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")


def _parse_callback(
    query: dict[str, list[str]], expected_state: str
) -> SecretStr | OAuthError | _StateMismatch:
    if not _matches(_single(query, "state"), expected_state):
        return _StateMismatch()
    error = _single(query, "error")
    if error is not None:
        return OAuthError(error=error, error_description=_single(query, "error_description"))
    code = _single(query, "code")
    if not code:
        return OAuthError(error="invalid_request")
    return SecretStr(code)


def _matches(given: str | None, expected: str) -> bool:
    # compare_digest refuses non-ASCII str, which a percent-encoded query can carry.
    return given is not None and hmac.compare_digest(given.encode(), expected.encode())


def _single(query: dict[str, list[str]], name: str) -> str | None:
    values = query.get(name)
    return values[0] if values is not None and len(values) == 1 else None


_SLOW_DOWN_SECONDS = 5


def _device_flow(
    http: httpx2.Client,
    config: AuthConfig,
    provider: ProviderMetadata,
    requested: tuple[str, ...],
    output: Callable[[Notice], None],
) -> _SignedIn:
    endpoint = provider.device_authorization_endpoint
    if endpoint is None:
        raise LoginError(f"{config.issuer} does not offer device login; log in with a browser.")
    authorization = post_oauth(
        http,
        endpoint,
        {
            "client_id": config.client_id,
            "scope": _scope_parameter(requested),
            "audience": config.audience,
        },
        DeviceAuthorization,
    )
    if isinstance(authorization, OAuthError):
        raise LoginError(f"Device login could not start: {authorization.describe()}.")
    for page in (authorization.verification_uri, authorization.verification_uri_complete):
        if page is not None and not same_origin(page, config.issuer):
            raise LoginError(
                f"{endpoint} asks you to enter the code at {host_name(page)}, not at the "
                f"login server {host_name(config.issuer)}; refusing to log in."
            )
    output(
        DeviceCode(
            verification_uri=authorization.verification_uri,
            verification_uri_complete=authorization.verification_uri_complete,
            user_code=authorization.user_code,
            expires_in=authorization.expires_in,
            expires_at=datetime.now(UTC) + timedelta(seconds=authorization.expires_in),
        )
    )
    expired = LoginTimedOut(seconds=authorization.expires_in)
    deadline = time.monotonic() + authorization.expires_in
    interval = authorization.interval
    form = {
        "grant_type": DEVICE_GRANT,
        "device_code": authorization.device_code.get_secret_value(),
        "client_id": config.client_id,
    }
    while True:
        time.sleep(interval)
        match post_oauth(http, provider.token_endpoint, form, TokenResponse):
            case TokenResponse() as token:
                return token
            case OAuthError(error="authorization_pending" | "slow_down") if (
                time.monotonic() >= deadline
            ):
                return expired
            case OAuthError(error="authorization_pending"):
                continue
            case OAuthError(error="slow_down"):
                interval += _SLOW_DOWN_SECONDS
            case OAuthError(error="access_denied", error_description=reason):
                return LoginDenied(reason=reason)
            case OAuthError(error="expired_token"):
                return expired
            case OAuthError() as error:
                raise LoginError(f"The device login failed: {error.describe()}.")


def _revoke(removed: list[RemovedLogin]) -> list[LoggedOut]:
    with oauth_client() as http:
        provider = cache(lambda issuer: discover(http, issuer))
        return [
            LoggedOut(
                url=entry.base_url,
                revocation=_revocation(http, provider, entry.login),
                keyring=entry.keyring,
            )
            for entry in removed
        ]


def _revocation(
    http: httpx2.Client,
    provider: Callable[[str], ProviderMetadata],
    stored: StoredLogin | None,
) -> Revocation:
    if stored is None:
        return "skipped"
    try:
        endpoint = provider(stored.issuer).revocation_endpoint
        if endpoint is None:
            return "not_offered"
        revoked = revoke_refresh_token(http, endpoint, stored)
    except SDKError:
        return "failed"
    return "revoked" if revoked else "failed"
