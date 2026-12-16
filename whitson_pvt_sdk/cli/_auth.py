import os
import sys
import webbrowser
from functools import partial
from typing import Annotated, Literal, assert_never, get_args

import typer
from pydantic import BaseModel, ConfigDict, computed_field

from whitson_pvt_sdk._store import KEYRING_SERVICE, keyring_names
from whitson_pvt_sdk.auth import (
    TOKEN_ENV_VAR,
    URL_ENV_VAR,
    FromArgument,
    FromEnvironment,
    FromStore,
    ResolvedCredential,
    resolve_base_url,
    resolve_credential,
)
from whitson_pvt_sdk.cli._enter import BrowserOffer, NoOffer, OpenOnEnter, offering
from whitson_pvt_sdk.cli._output import (
    JsonOption,
    Role,
    Styled,
    emit,
    joined,
    line,
    linked,
    marked,
    note,
    reporting,
    styled,
    waiting,
)
from whitson_pvt_sdk.credentials import Credential
from whitson_pvt_sdk.errors import AuthError, ConfigurationError, LoginError
from whitson_pvt_sdk.http import HTTPTransport
from whitson_pvt_sdk.login import (
    READ_SCOPES,
    AllScopes,
    BrowserLogin,
    BrowserOpened,
    BrowserStarted,
    ChosenScopes,
    CodeInstead,
    Confirmation,
    DeviceCode,
    DeviceLogin,
    LoggedOut,
    LoginDenied,
    LoginMethod,
    LoginTimedOut,
    NewLogin,
    NoBrowser,
    Notice,
    ScopeChoice,
    login,
    logout,
    logout_all,
)
from whitson_pvt_sdk.shared.models import (
    ApiTokenIdentity,
    Identity,
    LegacyClientIdentity,
    UserTokenIdentity,
)
from whitson_pvt_sdk.v2.resources import Me

auth_app = typer.Typer(
    help="Log in to a whitson PVT deployment, check the login and log out.",
    no_args_is_help=True,
)

UrlOption = Annotated[
    str | None,
    typer.Option(
        "--url",
        help="Deployment URL, such as https://example.pvt.whitson.com. "
        "Defaults to WHITSON_PVT_URL, then the default login.",
    ),
]


class LoginReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str
    identity: Identity
    granted: list[str]
    not_granted: list[str]


class CredentialReport(BaseModel):
    source: Literal["argument", "environment", "store"]

    @computed_field
    @property
    def kind(self) -> Literal["api_token", "stored_login"]:
        match self.source:
            case "store":
                return "stored_login"
            case "argument" | "environment":
                return "api_token"


class StatusReport(BaseModel):
    url: str
    credential: CredentialReport
    identity: Identity


class LogoutReport(BaseModel):
    removed: list[LoggedOut]


@auth_app.command("login")
def login_command(
    url: UrlOption = None,
    device: Annotated[
        bool,
        typer.Option(
            "--device",
            help="Log in with a code confirmed in a browser on any device. At a terminal, "
            "without --json and where a browser can be opened here, pressing Enter opens the "
            "link in this machine's browser. Used without this option too when no browser can "
            "be opened here or no terminal is attached.",
        ),
    ] = False,
    email: Annotated[
        str | None,
        typer.Option(
            "--email",
            help="Keep the login only if it is for this account; otherwise discard it, revoke "
            "it and store nothing.",
        ),
    ] = None,
    trust_host: Annotated[
        bool,
        typer.Option(
            "--trust-host",
            help="Log in to the --url host although it is not a whitson PVT deployment "
            "(*.pvt.whitson.com) or this machine. Only for a host you know and trust.",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            help="Answer yes to the question asked before the first login to a --trust-host "
            "deployment, or to a localhost one that names a login server other than whitson's, "
            "and after its login server changed. Required there without a terminal. It never "
            "answers a question about access to another service: that needs a terminal.",
        ),
    ] = False,
    scope: Annotated[
        list[str] | None,
        typer.Option(
            "--scope",
            help=f'Request at most this scope; repeat for more. "{READ_SCOPES}" stands for every '
            "*:read scope. Without it, every scope the deployment offers is requested. The page "
            "that opens after you sign in, where you choose what wpvt can do, offers what you "
            "requested and your role allows, with write access off until you turn it on; the "
            "login gets only what you allow on that page. offline_access is always requested.",
        ),
    ] = None,
    json_output: JsonOption = False,
) -> None:
    """Log in through the browser (or with a code) and make this login the default."""
    with reporting(json_output=json_output):
        if trust_host and url is None:
            raise ConfigurationError("--trust-host applies only to a URL given with --url.")
        target = resolve_base_url(url).url
        interactive = sys.stdin.isatty() and sys.stderr.isatty()
        scopes: ScopeChoice = ChosenScopes(names=frozenset(scope)) if scope else AllScopes()

        def confirm(confirmation: Confirmation) -> bool:
            note(confirmation.describe())
            foreign = confirmation.foreign_audience is not None
            if yes and foreign:
                raise ConfigurationError(
                    "--yes does not accept access to another service. Run the login again "
                    "without --yes, in a terminal, and answer the question yourself."
                )
            if not (yes or interactive):
                raise ConfigurationError(
                    "Confirming access to another service needs a terminal; run the login in one."
                    if foreign
                    else "Confirming a login needs a terminal. Check the hosts above and pass "
                    "--yes to continue."
                )
            accepted = yes or typer.confirm("Continue?", default=False, err=True)
            if not json_output:
                note("")
            return accepted

        offer: BrowserOffer = NoOffer()
        if device:
            method: LoginMethod = DeviceLogin()
            if interactive and not json_output and _no_display() is None:
                offer = OpenOnEnter(open_browser=_open_browser)
        elif interactive:
            method = BrowserLogin(open_browser=_open_browser)
        else:
            note(
                "No terminal is attached, so logging in with a code: pass the link and code "
                "below to the person who logs in."
            )
            method = DeviceLogin()

        with (
            waiting(json_output=json_output) as wait,
            offering(offer, partial(wait, "Waiting for the code to be confirmed")) as offer_link,
        ):

            def show(notice: Notice) -> None:
                match notice:
                    case DeviceCode():
                        if json_output:
                            note(notice.model_dump_json())
                        else:
                            _show_code(notice)
                        offer_link(notice)
                    case BrowserStarted():
                        note(linked(notice.message))
                        wait("Waiting for you to sign in in the browser")
                    case CodeInstead():
                        # Before the note, which redraws the running spinner below it.
                        wait("Requesting a code")
                        note(linked(notice.message))
                    case _:
                        assert_never(notice)

            outcome = login(
                target,
                method,
                output=show,
                verify=partial(_login_report, email=None if email is None else email.strip()),
                scopes=scopes,
                confirm=confirm,
                trust_host=trust_host,
            )
        match outcome:
            case LoginReport() as report:
                pass
            case LoginDenied(reason=str() as reason) if reason.strip(" ."):
                raise LoginError(
                    f"The login was denied: {reason.strip().rstrip('.')}. Nothing was stored."
                )
            case LoginDenied():
                raise LoginError("The login was denied. Nothing was stored.")
            case LoginTimedOut(seconds=seconds):
                raise LoginError(
                    f"The login timed out after {seconds} s; nothing was stored. Run "
                    "`wpvt auth login` again and finish signing in, including the page where you "
                    "choose what wpvt can do, within that time. If the browser showed an error "
                    f"instead, ask the administrator of {target}."
                )
        if TOKEN_ENV_VAR in os.environ:
            note(
                f"{TOKEN_ENV_VAR} is set: commands given a URL (--url or {URL_ENV_VAR}) use it "
                "instead of this login, and commands without one refuse to run. Unset it to use "
                "the login."
            )
        emit(
            report,
            joined(
                [
                    line(
                        "Logged in to ",
                        styled(report.url, "link"),
                        f" as {_who(report.identity)}. This login is now the default.",
                    ),
                    *_granted(report),
                ]
            ),
            json_output=json_output,
        )


@auth_app.command("status")
def status_command(url: UrlOption = None, json_output: JsonOption = False) -> None:
    """Show the deployment, the credential in use and who it belongs to."""
    with reporting(json_output=json_output):
        resolved = resolve_credential(url, token=None)
        target = resolved.url
        credential = CredentialReport(source=resolved.source)
        identity = _identity(resolved.credential, target, resolved)
        emit(
            StatusReport(url=target, credential=credential, identity=identity),
            joined(
                [
                    line(styled("Deployment:", "label"), " ", styled(target, "link")),
                    line(styled("Credential:", "label"), f" {_describe(credential)}"),
                    line(styled("Identity:", "label"), f"   {_who(identity)}"),
                    *_access(identity),
                ]
            ),
            json_output=json_output,
        )


@auth_app.command("logout")
def logout_command(
    url: UrlOption = None,
    all_logins: Annotated[bool, typer.Option("--all", help="Remove every stored login.")] = False,
    json_output: JsonOption = False,
) -> None:
    """Remove the stored login and revoke its refresh token where the server allows it."""
    with reporting(json_output=json_output):
        if all_logins and url is not None:
            raise ConfigurationError("Pass either --url or --all, not both.")
        if all_logins:
            removed = logout_all()
        else:
            result = logout(resolve_base_url(url).url)
            removed = [] if result is None else [result]
        lines = [
            line(
                "Logged out of ",
                styled(item.url, "link"),
                f"; {_revocation(item)}.{_keyring_cleanup(item)}",
            )
            for item in removed
        ]
        emit(
            LogoutReport(removed=removed),
            joined(lines) if lines else "No stored login to remove.",
            json_output=json_output,
        )


def _no_display() -> NoBrowser | None:
    environ = os.environ
    if not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY") or environ.get("BROWSER")):
        if environ.get("SSH_CONNECTION") or environ.get("SSH_TTY"):
            return NoBrowser(reason="This SSH session has no display")
        if sys.platform not in ("win32", "darwin"):
            return NoBrowser(reason="There is no display (DISPLAY and WAYLAND_DISPLAY are unset)")
    return None


def _open_browser(url: str) -> BrowserOpened | NoBrowser:
    unavailable = _no_display()
    if unavailable is not None:
        return unavailable
    # A browser started on Linux inherits descriptors 1 and 2 and logs to the terminal through them.
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()
    saved: list[tuple[int, int]] = []
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        for descriptor in (1, 2):
            try:
                saved.append((descriptor, os.dup(descriptor)))
            except OSError:
                continue
            os.dup2(devnull, descriptor)
        opened = webbrowser.open(url)
    except (webbrowser.Error, OSError) as exc:
        return NoBrowser(reason=f"No browser could be started ({exc})")
    finally:
        for descriptor, copy in saved:
            os.dup2(copy, descriptor)
            os.close(copy)
        os.close(devnull)
    return BrowserOpened() if opened else NoBrowser(reason="No browser could be started")


def _login_report(new: NewLogin, *, email: str | None) -> LoginReport:
    identity = _identity(new.credential, new.url, None)
    match identity:
        case ApiTokenIdentity() | UserTokenIdentity():
            granted = [scope for scope in new.granted if scope in identity.scopes]
            account = (identity.email or "").strip().casefold()
        case LegacyClientIdentity():
            granted = list(new.granted)
            account = None
    if email is not None and account != email.casefold():
        raise LoginError(
            f"Signed in as {_who(identity)}, not {email} as --email expects. The login was "
            f"discarded and nothing was stored; log in again with the account {email}."
        )
    return LoginReport(
        url=new.url,
        identity=identity,
        granted=granted,
        not_granted=[scope for scope in new.requested if scope not in granted],
    )


def _granted(report: LoginReport) -> list[Styled]:
    granted = _grouped(report.granted, "success")
    lines = [
        line(),
        *(
            [styled("Granted access:", "label"), *granted]
            if granted
            else [line(styled("Granted access:", "label"), " none")]
        ),
    ]
    if report.not_granted:
        lines += [
            line(),
            styled(
                "Not granted (not allowed during sign-in, or not allowed by your role):", "warning"
            ),
            *_grouped(report.not_granted, "warning"),
        ]
    if any(_kind(scope)[0] == "Write" for scope in report.not_granted):
        lines += [
            line(),
            styled(
                "To get write access, run `wpvt auth login` again and allow it on the page that "
                "opens after you sign in, where you choose what wpvt can do; it is offered only "
                "when your role allows it. If no such page opened, this deployment does not offer "
                "write access to wpvt; ask its administrator.",
                "muted",
            ),
        ]
    return lines


def _show_code(code: DeviceCode) -> None:
    note(
        marked(code.message, {code.link: "link", code.user_code: "emphasis", code.expiry: "muted"})
    )
    note("")
    note(line("  ", styled(code.user_code, "emphasis")))
    note("")


_Group = Literal["Read", "Calculate", "Feedback", "Write", "Other"]


def _kind(scope: str) -> tuple[_Group, str]:
    resource, _, action = scope.partition(":")
    match (resource, action):
        case ("", _):
            return "Other", scope
        case ("feedback", "write"):
            return "Feedback", resource
        case (_, "read"):
            return "Read", resource
        case (_, "run"):
            return "Calculate", resource
        case (_, "write"):
            return "Write", resource
        case _:
            return "Other", scope


def _grouped(scopes: list[str], role: Role) -> list[Styled]:
    groups: dict[_Group, list[str]] = {}
    for scope in scopes:
        group, name = _kind(scope)
        groups.setdefault(group, []).append(name)
    return [
        line("  ", styled(f"{group:<10}", "label"), " ", styled(", ".join(groups[group]), role))
        for group in get_args(_Group)
        if group in groups
    ]


def _identity(
    credential: Credential, base_url: str, resolved: ResolvedCredential | None
) -> Identity:
    transport = HTTPTransport(credential, base_url)
    try:
        return Me(transport).get()
    except AuthError as exc:
        match resolved:
            case None:
                rejected, next_step = "the new login", ""
            case FromStore() if exc.server_message is None:
                rejected, next_step = "the credential", f" Run `wpvt auth login --url {base_url}`."
            case FromStore():
                rejected, next_step = "the credential", ""
            case FromEnvironment() | FromArgument():
                rejected, next_step = "the credential", f" Check the token in {TOKEN_ENV_VAR}."
        raise AuthError(
            f"{base_url} rejected {rejected}: {exc.message.rstrip('.')}.{next_step}",
            exc.status_code,
            request_id=exc.request_id,
        ) from exc
    finally:
        transport.close()


def _who(identity: Identity) -> str:
    match identity:
        case ApiTokenIdentity():
            return f'{_person(identity)}, API token "{identity.token_name}"'
        case UserTokenIdentity():
            return _person(identity)
        case LegacyClientIdentity():
            return f"legacy client {identity.client_subject or '(unknown)'}, full access"


def _person(identity: ApiTokenIdentity | UserTokenIdentity) -> str:
    email = f" <{identity.email}>" if identity.email else ""
    return f"{identity.name or f'user {identity.user_id}'}{email} (role: {identity.role})"


def _access(identity: Identity) -> list[Styled]:
    match identity:
        case ApiTokenIdentity() | UserTokenIdentity():
            grouped = _grouped(identity.scopes, "success")
            return (
                [styled("Access:", "label"), *grouped]
                if grouped
                else [line(styled("Access:", "label"), "     none")]
            )
        case LegacyClientIdentity():
            return [line(styled("Access:", "label"), "     all (legacy client)")]


def _describe(credential: CredentialReport) -> str:
    match credential.source:
        case "store":
            return "stored login (wpvt auth login)"
        case "environment":
            return f"API token from {TOKEN_ENV_VAR}"
        case "argument":
            return "API token argument"


def _revocation(item: LoggedOut) -> str:
    match item.revocation:
        case "revoked":
            return "the refresh token was revoked"
        case "not_offered":
            return (
                "the authorization server offers no revocation, so the refresh token stays "
                "valid until it expires"
            )
        case "failed":
            return "revoking the refresh token failed, so it stays valid until it expires"
        case "skipped":
            return "its tokens could not be read, so nothing was revoked"


def _keyring_cleanup(item: LoggedOut) -> str:
    match item.keyring:
        case "not_used" | "deleted":
            return ""
        case "not_deleted":
            access_name, refresh_name = keyring_names(item.url)
            return (
                " Its tokens could not be deleted from the OS keyring; remove the entries "
                f'"{access_name}" and "{refresh_name}" of the service "{KEYRING_SERVICE}" with '
                "your keyring tool."
            )
