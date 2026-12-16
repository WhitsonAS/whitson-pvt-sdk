import json
import os
import re
import select
import subprocess
import sys
import threading
import time
import webbrowser
from functools import partial
from urllib.parse import urlsplit

import httpx2
import pytest
import typer.testing
from typer.testing import CliRunner

from tests.conftest import (
    DEVICE_ENDPOINT,
    DISCOVERY,
    ISSUER,
    PROVIDER,
    ROLE_NOT_CONFIRMED,
    TOKEN_ENDPOINT,
    active_login,
    auth_config,
    form,
    open_page,
    query_params,
)
from whitson_pvt_sdk.cli._app import app
from whitson_pvt_sdk.cli._auth import _open_browser
from whitson_pvt_sdk.login import BrowserLogin, BrowserOpened, NoBrowser

REVOKE = f"{ISSUER}oauth/revoke"
IDENTITY = {
    "kind": "user_token",
    "user_id": 7,
    "name": "Ada Lovelace",
    "email": "ada@example.com",
    "role": "project_editor",
    "scopes": ["read:data"],
    "client_id": "cli-client",
}
API_TOKEN_IDENTITY = {
    "kind": "api_token",
    "user_id": 7,
    "name": None,
    "email": "ada@example.com",
    "role": "reader",
    "scopes": ["read:data"],
    "token_id": 12,
    "token_name": "nightly export",
}
LEGACY_IDENTITY = {"kind": "legacy_client", "client_subject": "abc@clients", "full_access": True}
ME = {**IDENTITY, "added_later": {"ignored": True}}
SECRETS = ("stored-access", "stored-refresh", "env-token")

runner = CliRunner()


def _no_secrets(result) -> None:
    for secret in SECRETS:
        assert secret not in result.stdout
        assert secret not in result.stderr


@pytest.mark.parametrize(
    ("use_env_token", "credential", "identity"),
    [
        (False, {"kind": "stored_login", "source": "store"}, IDENTITY),
        (True, {"kind": "api_token", "source": "environment"}, API_TOKEN_IDENTITY),
        (True, {"kind": "api_token", "source": "environment"}, LEGACY_IDENTITY),
    ],
    ids=["stored-login", "env-token", "legacy-client"],
)
def test_status_reports_the_credential_and_identity(
    base_url, httpx2_mock, monkeypatch, store_login, use_env_token, credential, identity
):
    store_login(base_url, access="stored-access", refresh="stored-refresh")
    if use_env_token:
        monkeypatch.setenv("WHITSON_PVT_TOKEN", "env-token")
        monkeypatch.setenv("WHITSON_PVT_URL", base_url)
    httpx2_mock.add_response(
        url=f"{base_url}/external/v2/me",
        json={**identity, "added_later": {"ignored": True}},
        is_reusable=True,
    )

    result = runner.invoke(app, ["auth", "status", "--json"])

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == {
        "url": base_url,
        "credential": credential,
        "identity": identity,
    }
    _no_secrets(result)

    text = runner.invoke(app, ["auth", "status"])
    assert text.exit_code == 0
    _no_secrets(text)


@pytest.mark.parametrize(
    ("setup", "exit_code", "kind", "message", "absent"),
    [
        ("nothing", 2, "configuration", "wpvt auth login --url", None),
        ("invalid-login", 3, "authentication", "no longer valid", None),
        (
            "refused-login",
            3,
            "authentication",
            f"rejected the credential: {ROLE_NOT_CONFIRMED}.",
            "wpvt auth login",
        ),
        ("refused-login-without-reason", 3, "authentication", "wpvt auth login --url", None),
        ("rejected-token", 3, "authentication", "Check the token in WHITSON_PVT_TOKEN", None),
        ("unreachable", 4, "network", "Request failed", None),
    ],
)
@pytest.mark.usefixtures("no_retry_sleep")
def test_status_failures_have_distinct_exit_codes(
    base_url, httpx2_mock, monkeypatch, store, store_login, setup, exit_code, kind, message, absent
):
    monkeypatch.setenv("WHITSON_PVT_URL", base_url)
    me = f"{base_url}/external/v2/me"
    match setup:
        case "invalid-login":
            store_login(base_url, access="stored-access", refresh="stored-refresh")
            with store.transaction() as transaction:
                transaction.mark_invalid(base_url, "the refresh token was revoked")
        case "refused-login" | "refused-login-without-reason":
            store_login(base_url, access="stored-access", refresh="stored-refresh")
            httpx2_mock.add_response(
                method="POST",
                url=TOKEN_ENDPOINT,
                json={"access_token": "renewed-access", "token_type": "Bearer", "expires_in": 3600},
            )
            refusal = {"message": ROLE_NOT_CONFIRMED} if setup == "refused-login" else None
            httpx2_mock.add_response(url=me, status_code=401, json=refusal, is_reusable=True)
        case "rejected-token":
            monkeypatch.setenv("WHITSON_PVT_TOKEN", "env-token")
            httpx2_mock.add_response(url=me, status_code=401, json={"message": "Invalid token"})
        case "unreachable":
            monkeypatch.setenv("WHITSON_PVT_TOKEN", "env-token")
            httpx2_mock.add_exception(httpx2.ConnectError("refused"), url=me, is_reusable=True)

    result = runner.invoke(app, ["auth", "status", "--json"])

    assert result.exit_code == exit_code
    assert result.stdout == ""
    error = json.loads(result.stderr)
    assert error["error"] == kind
    assert message in error["message"]
    assert absent is None or absent not in error["message"]
    _no_secrets(result)


ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
EXPIRY = re.compile(r"\d\d:\d\d UTC")
LINKS = re.compile(r"\x1b\]8;[^;]*;([^\x07\x1b]+)\x1b\\(.*?)\x1b\]8;;")


def _shown(result) -> tuple[str, str]:
    def plain(text: str) -> str:
        return EXPIRY.sub("HH:MM UTC", ESCAPE.sub("", text))

    return plain(result.stdout), plain(result.stderr)


def _scenario(name, base_url, httpx2_mock, monkeypatch, store_login) -> list[str]:
    match name:
        case "login" | "denied" | "timed-out":
            refusal = {"denied": DENIED, "timed-out": EXPIRED}.get(name)
            _device_login_server(
                base_url, httpx2_mock, monkeypatch, OFFERED_SCOPES, NARROWED, refusal=refusal
            )
            if refusal is None:
                granted = ["regions:read", "samples:read", "calculations:run"]
                httpx2_mock.add_response(
                    url=f"{base_url}/external/v2/me", json={**ME, "scopes": granted}
                )
            return ["auth", "login", "--url", base_url, "--device"]
        case "status":
            store_login(base_url, access="stored-access", refresh="stored-refresh")
            httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)
            return ["auth", "status"]
        case _:
            return ["auth", "status"]


@pytest.mark.usefixtures("no_display")
@pytest.mark.parametrize("name", ["login", "denied", "timed-out", "status", "error"])
def test_colour_only_on_a_terminal_and_never_changes_the_text(
    base_url, httpx2_mock, monkeypatch, request, store, store_login, name
):
    plain = runner.invoke(app, _scenario(name, base_url, httpx2_mock, monkeypatch, store_login))
    monkeypatch.setenv("FORCE_COLOR", "1")
    coloured = runner.invoke(app, _scenario(name, base_url, httpx2_mock, monkeypatch, store_login))
    monkeypatch.delenv("FORCE_COLOR")
    request.getfixturevalue("terminal")
    no_colour = runner.invoke(app, _scenario(name, base_url, httpx2_mock, monkeypatch, store_login))

    assert plain.exit_code == coloured.exit_code == no_colour.exit_code
    assert "\x1b" not in plain.stdout + plain.stderr
    assert "\x1b" not in no_colour.stdout + no_colour.stderr
    assert "\x1b[" in coloured.stdout + coloured.stderr
    assert _shown(coloured) == _shown(plain) == _shown(no_colour)
    assert "Waiting for" not in plain.stderr + coloured.stderr + no_colour.stderr
    for result in (plain, coloured, no_colour):
        _no_secrets(result)
    links = LINKS.findall(coloured.stdout + coloured.stderr)
    assert {target for target, _ in links} <= {base_url, f"{ISSUER}activate?user_code=WXYZ-1234"}
    assert all(ESCAPE.sub("", shown) == target for target, shown in links)


@pytest.mark.parametrize(
    "argv", [["auth", "status", "--json"], ["auth", "login", "--device", "--json"]]
)
def test_json_output_is_the_same_with_colour_forced(
    base_url, httpx2_mock, monkeypatch, store, store_login, argv
):
    def run():
        if argv[1] == "status":
            store_login(base_url, access="stored-access", refresh="stored-refresh")
            httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)
        else:
            _device_login_server(base_url, httpx2_mock, monkeypatch)
            httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)
        return runner.invoke(app, [*argv, "--url", base_url])

    plain = run()
    monkeypatch.setenv("FORCE_COLOR", "1")
    coloured = run()

    assert coloured.exit_code == plain.exit_code == 0, coloured.stderr
    assert coloured.stdout == plain.stdout
    assert "\x1b" not in coloured.stdout + coloured.stderr
    _no_secrets(coloured)


HOSTILE_NAME = "[red]x[/red] [link=https://evil.example]y[/link]"
HOSTILE_SCOPE = "[blue]s[/blue]:read"


@pytest.mark.parametrize("denied", [False, True], ids=["logged-in", "denied"])
def test_server_text_is_never_read_as_markup(base_url, httpx2_mock, monkeypatch, store, denied):
    monkeypatch.setenv("FORCE_COLOR", "1")
    reason = (
        "[bold]You cancelled[/bold] [link=https://evil.example]here[/link], "
        "sign in at https://evil.example/login"
    )
    refusal = (
        {"status_code": 403, "json": {"error": "access_denied", "error_description": reason}}
        if denied
        else None
    )
    _device_login_server(
        base_url, httpx2_mock, monkeypatch, ["regions:read", HOSTILE_SCOPE], refusal=refusal
    )
    if not denied:
        httpx2_mock.add_response(
            url=f"{base_url}/external/v2/me",
            json={**ME, "name": HOSTILE_NAME, "scopes": ["regions:read", HOSTILE_SCOPE]},
        )

    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device"])

    stdout, stderr = _shown(result)
    if denied:
        assert (
            stderr.splitlines()[-1] == f"Error: The login was denied: {reason}. Nothing was stored."
        )
    else:
        assert f"as {HOSTILE_NAME} <ada@example.com>" in stdout
        assert "  Read       regions, [blue]s[/blue]" in stdout.splitlines()
    links = LINKS.findall(result.stdout + result.stderr)
    assert all(ESCAPE.sub("", shown) == target for target, shown in links)
    assert not any("evil.example" in target for target, _ in links)
    assert not re.search(r"\x1b\]8;[^\x1b]*evil", result.stdout + result.stderr)


def test_logout_removes_the_login_and_revokes_its_refresh_token(
    base_url, httpx2_mock, store, store_login
):
    other = "https://other.pvt.whitson.com"
    store_login(other, refresh="other-refresh")
    store_login(base_url, access="stored-access", refresh="stored-refresh")
    httpx2_mock.add_response(
        url=DISCOVERY,
        json={**PROVIDER, "revocation_endpoint": REVOKE},
    )
    httpx2_mock.add_response(method="POST", url=REVOKE)

    result = runner.invoke(app, ["auth", "logout", "--json"])

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == {
        "removed": [{"url": base_url, "revocation": "revoked", "keyring": "not_used"}]
    }
    assert form(httpx2_mock.get_requests(url=REVOKE)[0]) == {
        "token": "stored-refresh",
        "token_type_hint": "refresh_token",
        "client_id": "cli-client",
    }
    assert store.get(base_url) is None
    assert store.get(other) is not None
    assert store.default_url() is None
    _no_secrets(result)


def test_logout_all_without_revocation_removes_every_login(httpx2_mock, store, store_login):
    urls = ["https://a.pvt.whitson.com", "https://b.pvt.whitson.com"]
    for url in urls:
        store_login(url)
    httpx2_mock.add_response(
        url=DISCOVERY,
        json=PROVIDER,
        is_reusable=True,
    )

    result = runner.invoke(app, ["auth", "logout", "--all", "--json"])

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == {
        "removed": [
            {"url": url, "revocation": "not_offered", "keyring": "not_used"} for url in urls
        ]
    }
    assert all(store.get(url) is None for url in urls)


OTHER_LOGIN_SERVER = {"issuer": "https://login.example.com/"}
OTHER_DEPLOYMENT = {"audience": "https://prod.pvt.whitson.com/mcp"}


@pytest.mark.parametrize(
    ("url", "config", "options", "message"),
    [
        ("https://pvt.example.org", OTHER_LOGIN_SERVER, ["--trust-host"], "--yes"),
        ("http://localhost:4000", OTHER_LOGIN_SERVER, [], "--yes"),
        ("http://localhost:4000", OTHER_DEPLOYMENT, [], "prod.pvt.whitson.com/mcp"),
        ("http://localhost:4000", OTHER_DEPLOYMENT, ["--yes"], "without --yes"),
        (
            "https://pvt.example.org",
            OTHER_DEPLOYMENT,
            ["--trust-host", "--yes"],
            "without --yes",
        ),
    ],
    ids=[
        "trust-host-without-yes",
        "localhost-without-yes",
        "localhost-other-audience-without-yes",
        "localhost-other-audience-yes",
        "trust-host-other-audience-yes",
    ],
)
def test_login_to_another_login_server_asks_or_is_refused(
    httpx2_mock, store, url, config, options, message
):
    httpx2_mock.add_response(
        url=f"{url}/external/v2/auth/config",
        json={**auth_config(), "audience": f"{url}/mcp", **config},
    )

    result = runner.invoke(app, ["auth", "login", "--url", url, "--device", "--json", *options])

    assert result.exit_code == 2
    assert message in result.stderr
    assert "message" in json.loads(result.stderr.splitlines()[-1])
    assert [str(r.url) for r in httpx2_mock.get_requests()] == [f"{url}/external/v2/auth/config"]
    assert store.get(url) is None


def test_trust_host_does_not_apply_to_a_url_from_the_environment(httpx2_mock, monkeypatch):
    monkeypatch.setenv("WHITSON_PVT_URL", "https://pvt.example.org")

    result = runner.invoke(app, ["auth", "login", "--trust-host", "--yes", "--json"])

    assert result.exit_code == 2
    assert "--url" in json.loads(result.stderr.splitlines()[-1])["message"]
    assert httpx2_mock.get_requests() == []


OFFERED_SCOPES = ["regions:read", "regions:write", "samples:read", "calculations:run"]


def _device_login_server(
    base_url,
    httpx2_mock,
    monkeypatch,
    scopes=("read:data",),
    issued: str | None = None,
    provider=PROVIDER,
    refusal: dict | None = None,
    complete_link: bool = True,
    pending_first: bool = False,
) -> None:
    monkeypatch.setattr("whitson_pvt_sdk.login.time.sleep", lambda _: None)
    httpx2_mock.add_response(
        url=f"{base_url}/external/v2/auth/config", json=auth_config(scopes=scopes)
    )
    httpx2_mock.add_response(url=DISCOVERY, json=provider)
    httpx2_mock.add_response(
        method="POST",
        url=DEVICE_ENDPOINT,
        json={
            "device_code": "device-secret",
            "user_code": "WXYZ-1234",
            "verification_uri": f"{ISSUER}activate",
            **(
                {"verification_uri_complete": f"{ISSUER}activate?user_code=WXYZ-1234"}
                if complete_link
                else {}
            ),
            "expires_in": 600,
        },
    )
    if pending_first:
        httpx2_mock.add_response(
            method="POST",
            url=TOKEN_ENDPOINT,
            status_code=403,
            json={"error": "authorization_pending"},
        )
    if refusal is not None:
        httpx2_mock.add_response(method="POST", url=TOKEN_ENDPOINT, **refusal)
        return
    httpx2_mock.add_response(
        method="POST",
        url=TOKEN_ENDPOINT,
        json={
            "access_token": "stored-access",
            "refresh_token": "stored-refresh",
            "token_type": "Bearer",
            "expires_in": 3600,
            **({} if issued is None else {"scope": issued}),
        },
    )


RELAY = (
    f"Open {ISSUER}activate?user_code=WXYZ-1234 and confirm the code WXYZ-1234 to log in. "
    "The code expires in 10 minutes, at "
)


@pytest.mark.parametrize("json_output", [False, True], ids=["text", "json"])
def test_login_without_a_terminal_prints_a_code_prompt_a_person_can_be_sent(
    base_url, httpx2_mock, monkeypatch, store, json_output
):
    _device_login_server(base_url, httpx2_mock, monkeypatch)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)

    output = ["--json"] if json_output else []
    result = runner.invoke(app, ["auth", "login", "--url", base_url, *output])

    assert result.exit_code == 0, result.stderr
    lines = result.stderr.splitlines()
    assert lines[0].startswith("No terminal is attached, so logging in with a code")
    if json_output:
        prompt = json.loads(lines[1])
        assert {key: prompt[key] for key in ("kind", "user_code", "expires_in")} == {
            "kind": "device_code",
            "user_code": "WXYZ-1234",
            "expires_in": 600,
        }
        assert prompt["verification_uri_complete"] == f"{ISSUER}activate?user_code=WXYZ-1234"
        assert prompt["message"].startswith(RELAY)
    else:
        assert lines[1].startswith(RELAY)
    assert store.default_url() == base_url
    _no_secrets(result)


REVOCABLE = {**PROVIDER, "revocation_endpoint": REVOKE}


@pytest.mark.parametrize(
    ("email", "identity", "who"),
    [
        ("grace@example.com", ME, "Ada Lovelace <ada@example.com> (role: project_editor)"),
        ("ada@example.com", {**ME, "email": None}, "Ada Lovelace (role: project_editor)"),
        ("ada@example.com", LEGACY_IDENTITY, "legacy client abc@clients, full access"),
    ],
    ids=["other-account", "no-email", "legacy-client"],
)
def test_login_for_another_account_than_email_is_revoked_and_not_stored(
    base_url, httpx2_mock, monkeypatch, store, store_login, email, identity, who
):
    previous = "https://other.pvt.whitson.com"
    store_login(previous)
    _device_login_server(base_url, httpx2_mock, monkeypatch, provider=REVOCABLE)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=identity)
    httpx2_mock.add_response(method="POST", url=REVOKE)

    result = runner.invoke(
        app, ["auth", "login", "--url", base_url, "--device", "--email", email, "--json"]
    )

    assert result.exit_code == 3
    assert json.loads(result.stderr.splitlines()[-1])["message"].startswith(
        f"Signed in as {who}, not {email} as --email expects. The login was discarded"
    )
    assert form(httpx2_mock.get_requests(url=REVOKE)[0]) == {
        "token": "stored-refresh",
        "token_type_hint": "refresh_token",
        "client_id": "cli-client",
    }
    assert store.get(base_url) is None
    assert store.default_url() == previous
    _no_secrets(result)


def test_login_for_the_account_named_by_email_is_stored(base_url, httpx2_mock, monkeypatch, store):
    _device_login_server(base_url, httpx2_mock, monkeypatch, provider=REVOCABLE)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)

    result = runner.invoke(
        app, ["auth", "login", "--url", base_url, "--device", "--email", " ADA@Example.com "]
    )

    assert result.exit_code == 0, result.stderr
    assert httpx2_mock.get_requests(url=REVOKE) == []
    assert active_login(store, base_url).refresh_token.get_secret_value() == "stored-refresh"
    assert store.default_url() == base_url


@pytest.mark.parametrize(
    ("env_token", "token_note"), [(None, False), ("", True)], ids=["token-unset", "token-empty"]
)
def test_device_login_makes_the_login_the_default_and_prints_who(
    base_url, httpx2_mock, monkeypatch, store, env_token, token_note
):
    if env_token is not None:
        monkeypatch.setenv("WHITSON_PVT_TOKEN", env_token)
    _device_login_server(base_url, httpx2_mock, monkeypatch)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)

    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device", "--json"])

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == {
        "url": base_url,
        "identity": IDENTITY,
        "granted": ["read:data"],
        "not_granted": [],
    }
    assert "WXYZ-1234" in result.stderr
    assert [
        r.headers["Authorization"]
        for r in httpx2_mock.get_requests(url=f"{base_url}/external/v2/me")
    ] == ["Bearer stored-access"]
    assert store.default_url() == base_url
    assert ("WHITSON_PVT_TOKEN is set" in result.stderr) is token_note
    _no_secrets(result)


@pytest.mark.parametrize(
    ("me", "exit_code", "message"),
    [
        (
            {"status_code": 403, "json": {"message": "No access to this deployment"}},
            3,
            "No access to this deployment",
        ),
        ({"json": {"kind": "unknown"}}, 4, "kind"),
    ],
    ids=["no-access", "unexpected-identity"],
)
def test_login_whose_identity_check_fails_keeps_the_previous_default(
    base_url, httpx2_mock, monkeypatch, store, store_login, me, exit_code, message
):
    previous = "https://other.pvt.whitson.com"
    store_login(previous)
    _device_login_server(base_url, httpx2_mock, monkeypatch)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", **me)

    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device", "--json"])

    assert result.exit_code == exit_code
    assert result.stdout == ""
    assert message in json.loads(result.stderr.splitlines()[-1])["message"]
    assert store.get(base_url) is None
    assert store.default_url() == previous
    _no_secrets(result)


def test_login_rejected_by_the_deployment_reports_its_reason_and_leaves_the_old_login(
    base_url, httpx2_mock, monkeypatch, store, store_login
):
    store_login(base_url, access="old-access", refresh="old-refresh", client_id="old-client")
    with store.transaction() as transaction:
        transaction.mark_invalid(base_url, "the authorization server refused to renew it")
    before = store.get(base_url)
    _device_login_server(base_url, httpx2_mock, monkeypatch)
    me = f"{base_url}/external/v2/me"
    httpx2_mock.add_response(
        url=me, status_code=401, json={"message": "This account has no whitsonPVT user here."}
    )

    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device", "--json"])

    assert result.exit_code == 3
    assert json.loads(result.stderr.splitlines()[-1])["message"] == (
        f"{base_url} rejected the new login: This account has no whitsonPVT user here."
    )
    assert [request.headers["Authorization"] for request in httpx2_mock.get_requests(url=me)] == [
        "Bearer stored-access"
    ]
    assert all(
        form(request)["grant_type"] != "refresh_token"
        for request in httpx2_mock.get_requests(url=TOKEN_ENDPOINT)
    )
    assert store.get(base_url) == before
    _no_secrets(result)


@pytest.mark.parametrize(
    ("options", "requested"),
    [
        ([], "regions:read regions:write samples:read calculations:run offline_access"),
        (["--scope", "samples:read"], "samples:read offline_access"),
        (
            ["--scope", "calculations:run", "--scope", "read"],
            "regions:read samples:read calculations:run offline_access",
        ),
    ],
    ids=["all-by-default", "one", "read-shorthand-and-one"],
)
def test_login_requests_the_chosen_scopes_and_offline_access(
    base_url, httpx2_mock, monkeypatch, store, options, requested
):
    _device_login_server(base_url, httpx2_mock, monkeypatch, OFFERED_SCOPES)
    granted = requested.removesuffix(" offline_access").split()
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json={**ME, "scopes": granted})

    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device", *options])

    assert result.exit_code == 0, result.stderr
    assert form(httpx2_mock.get_requests(url=DEVICE_ENDPOINT)[0])["scope"] == requested
    assert "Not granted" not in result.stdout
    assert active_login(store, base_url).refresh_token.get_secret_value() == "stored-refresh"


@pytest.mark.parametrize(
    ("offered", "options", "message"),
    [
        (
            OFFERED_SCOPES,
            ["--scope", "samples:read", "--scope", "samples:write"],
            "does not offer the scope samples:write. Choose from regions:read, regions:write, "
            "samples:read, calculations:run, or read for every *:read scope.",
        ),
        (OFFERED_SCOPES, ["--scope", "offline_access"], "does not offer the scope offline_access"),
        (["calculations:run"], ["--scope", "read"], "offers no *:read scope"),
    ],
    ids=["unknown", "offline-access", "read-with-none-offered"],
)
def test_login_refuses_scopes_the_deployment_does_not_offer_before_signing_in(
    base_url, httpx2_mock, store, offered, options, message
):
    config_url = f"{base_url}/external/v2/auth/config"
    httpx2_mock.add_response(url=config_url, json=auth_config(scopes=offered))

    result = runner.invoke(
        app, ["auth", "login", "--url", base_url, "--device", "--json", *options]
    )

    assert result.exit_code == 2
    assert message in json.loads(result.stderr.splitlines()[-1])["message"]
    assert [str(r.url) for r in httpx2_mock.get_requests()] == [config_url]
    assert store.get(base_url) is None


NARROWED = "regions:read samples:read calculations:run offline_access"
NOT_GRANTED = "Not granted (not allowed during sign-in, or not allowed by your role):"
WRITE_HINT = (
    "To get write access, run `wpvt auth login` again and allow it on the page that opens after "
    "you sign in, where you choose what wpvt can do; it is offered only when your role allows it. "
    "If no such page opened, this deployment does not offer write access to wpvt; ask its "
    "administrator."
)


@pytest.mark.parametrize("json_output", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(
    ("options", "issued", "allowed", "not_granted", "lines"),
    [
        (
            [],
            " ".join([*OFFERED_SCOPES, "offline_access"]),
            OFFERED_SCOPES,
            [],
            [
                "",
                "Granted access:",
                "  Read       regions, samples",
                "  Calculate  calculations",
                "  Write      regions",
            ],
        ),
        (
            [],
            NARROWED,
            ["regions:read", "samples:read", "calculations:run"],
            ["regions:write"],
            [
                "",
                "Granted access:",
                "  Read       regions, samples",
                "  Calculate  calculations",
                "",
                NOT_GRANTED,
                "  Write      regions",
                "",
                WRITE_HINT,
            ],
        ),
        (
            [],
            None,
            ["regions:read", "samples:read", "calculations:run"],
            ["regions:write"],
            [
                "",
                "Granted access:",
                "  Read       regions, samples",
                "  Calculate  calculations",
                "",
                NOT_GRANTED,
                "  Write      regions",
                "",
                WRITE_HINT,
            ],
        ),
        (
            ["--scope", "read", "--scope", "calculations:run"],
            "regions:read offline_access",
            ["regions:read", "calculations:run"],
            ["samples:read", "calculations:run"],
            [
                "",
                "Granted access:",
                "  Read       regions",
                "",
                NOT_GRANTED,
                "  Read       samples",
                "  Calculate  calculations",
            ],
        ),
        (
            ["--scope", "regions:write"],
            "offline_access",
            [],
            ["regions:write"],
            ["", "Granted access: none", "", NOT_GRANTED, "  Write      regions", "", WRITE_HINT],
        ),
    ],
    ids=["all-granted", "no-data-writes", "role-without-scope-field", "subset-narrowed", "none"],
)
def test_login_reports_the_granted_access_and_what_was_not_granted(
    base_url,
    httpx2_mock,
    monkeypatch,
    store,
    json_output,
    options,
    issued,
    allowed,
    not_granted,
    lines,
):
    _device_login_server(base_url, httpx2_mock, monkeypatch, OFFERED_SCOPES, issued)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json={**ME, "scopes": allowed})

    output = ["--json"] if json_output else []
    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device", *options, *output])

    assert result.exit_code == 0, result.stderr
    if json_output:
        report = json.loads(result.stdout)
        assert (report["granted"], report["not_granted"]) == (
            [scope for scope in allowed if scope not in not_granted],
            not_granted,
        )
    else:
        assert result.stdout.splitlines()[1:] == lines
    assert store.default_url() == base_url
    _no_secrets(result)


UNUSUAL_SCOPES = ["regions:read", "feedback:write", "reports:export", ":read", "admin"]


@pytest.mark.parametrize(
    ("allowed", "lines"),
    [
        (
            UNUSUAL_SCOPES,
            [
                "",
                "Granted access:",
                "  Read       regions",
                "  Feedback   feedback",
                "  Other      reports:export, :read, admin",
            ],
        ),
        (
            ["regions:read", "reports:export", ":read", "admin"],
            [
                "",
                "Granted access:",
                "  Read       regions",
                "  Other      reports:export, :read, admin",
                "",
                NOT_GRANTED,
                "  Feedback   feedback",
            ],
        ),
    ],
    ids=["feedback-granted", "feedback-not-granted"],
)
def test_login_groups_feedback_apart_from_writes_and_other_scopes_by_full_name(
    base_url, httpx2_mock, monkeypatch, allowed, lines
):
    _device_login_server(base_url, httpx2_mock, monkeypatch, UNUSUAL_SCOPES)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json={**ME, "scopes": allowed})

    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device"])

    assert result.exit_code == 0, result.stderr
    assert result.stdout.splitlines()[1:] == lines


@pytest.mark.parametrize("json_output", [False, True], ids=["text", "json"])
def test_status_after_a_login_without_data_writes_shows_only_the_granted_access(
    base_url, httpx2_mock, monkeypatch, store, json_output
):
    granted = ["regions:read", "samples:read", "calculations:run"]
    _device_login_server(base_url, httpx2_mock, monkeypatch, OFFERED_SCOPES, NARROWED)
    httpx2_mock.add_response(
        url=f"{base_url}/external/v2/me", json={**ME, "scopes": granted}, is_reusable=True
    )
    assert runner.invoke(app, ["auth", "login", "--url", base_url, "--device"]).exit_code == 0

    output = ["--json"] if json_output else []
    result = runner.invoke(app, ["auth", "status", *output])

    assert result.exit_code == 0, result.stderr
    if json_output:
        assert json.loads(result.stdout)["identity"]["scopes"] == granted
    else:
        assert result.stdout.splitlines()[3:] == [
            "Access:",
            "  Read       regions, samples",
            "  Calculate  calculations",
        ]
    _no_secrets(result)


DENIED = {
    "status_code": 403,
    "json": {"error": "access_denied", "error_description": "You cancelled the sign-in."},
}
EXPIRED = {"status_code": 400, "json": {"error": "expired_token"}}


@pytest.mark.parametrize(
    ("refusal", "message"),
    [
        (DENIED, "The login was denied: You cancelled the sign-in. Nothing was stored."),
        (
            {"status_code": 403, "json": {"error": "access_denied"}},
            "The login was denied. Nothing was stored.",
        ),
        (
            EXPIRED,
            "The login timed out after 600 s; nothing was stored. Run `wpvt auth login` again "
            "and finish signing in, including the page where you choose what wpvt can do, within "
            "that time. If the browser showed an error instead, ask the administrator of "
            "https://dev.pvt.whitson.com.",
        ),
    ],
    ids=["cancelled", "denied-without-reason", "timed-out"],
)
def test_a_device_login_not_finished_on_the_page_fails_and_stores_nothing(
    base_url, httpx2_mock, monkeypatch, store, store_login, refusal, message
):
    previous = "https://other.pvt.whitson.com"
    store_login(previous)
    _device_login_server(base_url, httpx2_mock, monkeypatch, refusal=refusal)

    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device", "--json"])

    assert result.exit_code == 3
    assert result.stdout == ""
    assert json.loads(result.stderr.splitlines()[-1]) == {
        "error": "authentication",
        "message": message,
    }
    assert httpx2_mock.get_requests(url=f"{base_url}/external/v2/me") == []
    assert store.get(base_url) is None
    assert store.default_url() == previous
    _no_secrets(result)


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.setattr(typer.testing._NamedTextIOWrapper, "isatty", lambda _: True)
    monkeypatch.setenv("NO_COLOR", "1")


@pytest.fixture
def no_display(monkeypatch):
    for variable in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER", "SSH_CONNECTION", "SSH_TTY"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize("cancelled", [False, True], ids=["signed-in", "cancelled"])
def test_browser_login_at_a_terminal_signs_in_at_once_with_every_scope(
    base_url, httpx2_mock, monkeypatch, store, cancelled
):
    httpx2_mock.add_response(
        url=f"{base_url}/external/v2/auth/config", json=auth_config(scopes=OFFERED_SCOPES)
    )
    httpx2_mock.add_response(url=DISCOVERY, json=PROVIDER)
    if not cancelled:
        httpx2_mock.add_response(
            method="POST",
            url=TOKEN_ENDPOINT,
            json={
                "access_token": "stored-access",
                "refresh_token": "stored-refresh",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": NARROWED,
            },
        )
        httpx2_mock.add_response(
            url=f"{base_url}/external/v2/me",
            json={**ME, "scopes": ["regions:read", "samples:read", "calculations:run"]},
        )
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr("whitson_pvt_sdk.cli._auth.BrowserLogin", partial(BrowserLogin, timeout=5))
    starts: list[tuple[int, str | None]] = []
    visits: list[threading.Thread] = []

    def sign_in(start_url: str) -> None:
        start = open_page(start_url)
        starts.append((start.status, start.location))
        authorize = query_params(start.location or "")
        answer = (
            "error=access_denied&error_description=You%20cancelled%20the%20sign-in."
            if cancelled
            else "code=the-code"
        )
        open_page(f"{authorize['redirect_uri']}?{answer}&state={authorize['state']}")

    def open_browser(url: str) -> bool:
        visits.append(threading.Thread(target=sign_in, args=(url,)))
        visits[-1].start()
        return True

    monkeypatch.setattr(webbrowser, "open", open_browser)

    result = runner.invoke(app, ["auth", "login", "--url", base_url])
    for visit in visits:
        visit.join()

    [(status, location)] = starts
    assert status == 302
    assert query_params(location or "")["scope"] == " ".join([*OFFERED_SCOPES, "offline_access"])
    if cancelled:
        assert result.exit_code == 3
        assert result.stderr.splitlines()[-1] == (
            "Error: The login was denied: You cancelled the sign-in. Nothing was stored."
        )
        assert store.get(base_url) is None
    else:
        assert result.exit_code == 0, result.stderr
        assert result.stdout.splitlines()[-4:-2] == [NOT_GRANTED, "  Write      regions"]
        assert store.default_url() == base_url
    _no_secrets(result)


OFFER = "Press Enter to open the link in your browser, or open it on any device."


class Keyboard:
    def __init__(self, typed: bytes) -> None:
        self.read, self._write = os.pipe()
        os.write(self._write, typed)
        self._closing = threading.Timer(5, self.close)
        self._closing.start()

    def type(self, typed: bytes) -> None:
        os.write(self._write, typed)

    def close(self) -> None:
        self._closing.cancel()
        if self._write >= 0:
            os.close(self._write)
            self._write = -1

    def left_unread(self) -> bytes:
        self.close()
        unread = b""
        while chunk := os.read(self.read, 1024):
            unread += chunk
        return unread


@pytest.fixture
def keyboard(monkeypatch):
    if sys.platform == "win32":
        pytest.skip("Windows reads the Enter key from the console, not stdin")
    keyboards: list[Keyboard] = []

    def typing(typed: bytes = b"") -> Keyboard:
        keyboards.append(Keyboard(typed))
        monkeypatch.setattr(
            typer.testing._NamedTextIOWrapper, "fileno", lambda _: keyboards[-1].read
        )
        return keyboards[-1]

    yield typing
    for board in keyboards:
        board.close()
        os.close(board.read)


def _recorded_polls(monkeypatch, before_first: threading.Event | None = None) -> list[float]:
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if before_first is not None and len(sleeps) == 1:
            before_first.wait(5)
            for reader in _enter_readers():
                reader.join(2)

    monkeypatch.setattr("whitson_pvt_sdk.login.time.sleep", sleep)
    return sleeps


def _enter_readers() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == "wpvt-enter"]


@pytest.mark.usefixtures("no_display")
@pytest.mark.parametrize(
    ("display", "typed", "spinner"),
    [(False, b"", True), (True, b"\n", True), (True, b"", False)],
    ids=["no-offer", "offer-taken", "offer-pending"],
)
def test_a_terminal_shows_a_spinner_while_the_code_waits_unless_enter_is_still_offered(
    base_url, httpx2_mock, monkeypatch, store, keyboard, display, typed, spinner
):
    monkeypatch.setattr(typer.testing._NamedTextIOWrapper, "isatty", lambda _: True)
    _device_login_server(base_url, httpx2_mock, monkeypatch, pending_first=True)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)
    browser_called = threading.Event()
    if display:
        monkeypatch.setenv("DISPLAY", ":0")
        monkeypatch.setattr(webbrowser, "open", lambda _: browser_called.set() or True)
    _recorded_polls(monkeypatch, browser_called if typed else None)
    keyboard(typed)

    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device"])

    assert result.exit_code == 0, result.stderr
    assert (OFFER in result.stderr) == display
    assert ("Waiting for the code to be confirmed" in result.stderr) == spinner
    if display and spinner:
        assert result.stderr.index(OFFER) < result.stderr.index("Waiting for the code")
    assert "\x1b[" in result.stdout


def test_no_spinner_starts_after_the_login_has_ended(
    base_url, httpx2_mock, monkeypatch, store, keyboard
):
    monkeypatch.setattr(typer.testing._NamedTextIOWrapper, "isatty", lambda _: True)
    _device_login_server(base_url, httpx2_mock, monkeypatch)
    identity_checked = threading.Event()

    def me(request: httpx2.Request) -> httpx2.Response:
        identity_checked.set()
        return httpx2.Response(200, json=ME)

    def open_once_the_login_has_ended(url: str) -> bool:
        identity_checked.wait(5)
        threading.Event().wait(0.5)
        return True

    httpx2_mock.add_callback(me, url=f"{base_url}/external/v2/me")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(webbrowser, "open", open_once_the_login_has_ended)
    keyboard(b"\n")

    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device"])

    assert result.exit_code == 0, result.stderr
    assert identity_checked.is_set()
    assert OFFER in result.stderr
    assert "Waiting for the code" not in result.stderr


@pytest.mark.usefixtures("no_display")
@pytest.mark.parametrize("display", [True, False], ids=["start-link-not-opened", "no-display"])
def test_the_spinner_never_says_browser_once_the_login_switched_to_a_code(
    base_url, httpx2_mock, monkeypatch, store, display
):
    monkeypatch.setattr(typer.testing._NamedTextIOWrapper, "isatty", lambda _: True)
    if display:
        monkeypatch.setenv("DISPLAY", ":0")
        monkeypatch.setattr(webbrowser, "open", lambda _: True)
    clock = iter([1000.0])
    monkeypatch.setattr("whitson_pvt_sdk.login.time.monotonic", lambda: next(clock, 2000.0))
    monkeypatch.setattr("whitson_pvt_sdk.login.time.sleep", lambda _: None)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/auth/config", json=auth_config())
    httpx2_mock.add_response(url=DISCOVERY, json=PROVIDER)

    def slow_device_authorization(request: httpx2.Request) -> httpx2.Response:
        threading.Event().wait(0.3)
        return httpx2.Response(
            200,
            json={
                "device_code": "device-secret",
                "user_code": "WXYZ-1234",
                "verification_uri": f"{ISSUER}activate",
                "expires_in": 600,
            },
        )

    httpx2_mock.add_callback(slow_device_authorization, method="POST", url=DEVICE_ENDPOINT)
    httpx2_mock.add_response(
        method="POST",
        url=TOKEN_ENDPOINT,
        json={
            "access_token": "stored-access",
            "refresh_token": "stored-refresh",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
    )
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)

    result = runner.invoke(app, ["auth", "login", "--url", base_url])

    assert result.exit_code == 0, result.stderr
    before, after = result.stderr.split("so logging in with a code instead.")
    assert ("Waiting for you to sign in in the browser" in before) == display
    assert "in the browser" not in after
    assert "Requesting a code" in after
    assert "Waiting for the code to be confirmed" in after
    assert OFFER not in result.stderr


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize(
    ("typed", "complete_link", "options", "opened_link"),
    [
        (b"\n", True, [], f"{ISSUER}activate?user_code=WXYZ-1234"),
        (b"\n", False, [], f"{ISSUER}activate"),
        (b"\n", True, ["--yes"], f"{ISSUER}activate?user_code=WXYZ-1234"),
        (b"", True, [], None),
    ],
    ids=["enter", "enter-without-complete-link", "enter-with-yes", "never-pressed"],
)
def test_device_login_at_a_terminal_opens_the_link_when_enter_is_pressed(
    base_url, httpx2_mock, monkeypatch, store, keyboard, typed, complete_link, options, opened_link
):
    _device_login_server(
        base_url, httpx2_mock, monkeypatch, complete_link=complete_link, pending_first=True
    )
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)
    opened: list[str] = []
    browser_called = threading.Event()
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(
        webbrowser, "open", lambda url: opened.append(url) or browser_called.set() or True
    )
    sleeps = _recorded_polls(monkeypatch, browser_called if opened_link else None)
    keyboard(typed)

    started = time.monotonic()
    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device", *options])
    elapsed = time.monotonic() - started

    assert result.exit_code == 0, result.stderr
    lines = result.stderr.splitlines()
    assert lines[0].startswith("Open ")
    assert lines[1:6] == ["", "  WXYZ-1234", "", OFFER, ""]
    assert opened == ([] if opened_link is None else [opened_link])
    assert sleeps == [5, 5]
    assert elapsed < 2
    assert _enter_readers() == []
    assert store.default_url() == base_url
    _no_secrets(result)


@pytest.mark.usefixtures("terminal")
def test_enter_opens_the_link_once_however_many_lines_are_typed(
    base_url, httpx2_mock, monkeypatch, store, keyboard
):
    _device_login_server(base_url, httpx2_mock, monkeypatch, pending_first=True)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)
    keys = keyboard(b"\n")
    opened: list[str] = []
    browser_called = threading.Event()

    def open_once_typed_again(url: str) -> bool:
        opened.append(url)
        keys.type(b"\n")
        browser_called.set()
        return True

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(webbrowser, "open", open_once_typed_again)
    _recorded_polls(monkeypatch, browser_called)

    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device"])

    assert result.exit_code == 0, result.stderr
    assert opened == [f"{ISSUER}activate?user_code=WXYZ-1234"]
    assert keys.left_unread() == b"\n"


@pytest.mark.usefixtures("terminal")
def test_a_browser_that_cannot_be_opened_on_enter_leaves_the_device_login_running(
    base_url, httpx2_mock, monkeypatch, store, keyboard
):
    _device_login_server(base_url, httpx2_mock, monkeypatch, pending_first=True)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)
    tried = threading.Event()

    def fail(url: str) -> bool:
        tried.set()
        raise OSError("no browser here")

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(webbrowser, "open", fail)
    sleeps = _recorded_polls(monkeypatch, tried)

    keyboard(b"\n")
    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device"])

    assert result.exit_code == 0, result.stderr
    assert result.stderr.splitlines()[4:7] == [
        OFFER,
        "",
        "No browser could be started (no browser here); open the link on any device.",
    ]
    assert sleeps == [5, 5]
    assert store.default_url() == base_url


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize(
    ("refusal", "message"),
    [
        (DENIED, "Error: The login was denied: You cancelled the sign-in. Nothing was stored."),
        (EXPIRED, "Error: The login timed out after 600 s; nothing was stored."),
        (None, "Error: https://dev.pvt.whitson.com rejected the new login: Token revoked."),
    ],
    ids=["denied", "expired", "identity-check-failed"],
)
def test_a_device_login_waiting_for_enter_ends_on_denial_expiry_and_errors_as_before(
    base_url, httpx2_mock, monkeypatch, store, keyboard, refusal, message
):
    opened: list[str] = []
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    _device_login_server(base_url, httpx2_mock, monkeypatch, refusal=refusal)
    if refusal is None:
        httpx2_mock.add_response(
            url=f"{base_url}/external/v2/me", status_code=401, json={"message": "Token revoked"}
        )
    sleeps = _recorded_polls(monkeypatch)
    keyboard()

    started = time.monotonic()
    result = runner.invoke(app, ["auth", "login", "--url", base_url, "--device"])

    assert time.monotonic() - started < 2
    assert result.exit_code == 3
    assert OFFER in result.stderr.splitlines()
    assert result.stderr.splitlines()[-1].startswith(message)
    assert opened == []
    assert sleeps == [5]
    assert store.get(base_url) is None
    assert _enter_readers() == []


@pytest.mark.parametrize(
    ("at_terminal", "options"),
    [
        (False, ["--device"]),
        (True, ["--device", "--json"]),
        (True, []),
    ],
    ids=["piped-stdin", "json", "browser-route-fallback"],
)
def test_no_enter_offer_without_a_person_at_a_terminal_asking_for_a_code(
    base_url, httpx2_mock, monkeypatch, request, store, keyboard, at_terminal, options
):
    if at_terminal:
        request.getfixturevalue("terminal")
    _device_login_server(base_url, httpx2_mock, monkeypatch)
    httpx2_mock.add_response(url=f"{base_url}/external/v2/me", json=ME)
    opened: list[str] = []
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or False)
    keys = keyboard(b"typed-ahead\n")

    result = runner.invoke(app, ["auth", "login", "--url", base_url, *options])

    assert result.exit_code == 0, result.stderr
    assert "Press Enter" not in result.stderr
    assert keys.left_unread() == b"typed-ahead\n"
    if not options:
        assert "No browser could be started, so logging in with a code instead." in result.stderr
        assert [urlsplit(url).path for url in opened] == ["/start"]
    else:
        assert opened == []
    assert store.default_url() == base_url


SPINNING_CHILD = """
from whitson_pvt_sdk.cli._output import note, waiting
with waiting(json_output=False) as show:
    show("Waiting A")
    note("a note while waiting")
    show("Waiting B")
"""
INTERRUPTED_CHILD = """
from whitson_pvt_sdk.cli._output import waiting
try:
    with waiting(json_output=False) as show:
        show("Waiting A")
        raise KeyboardInterrupt
except KeyboardInterrupt:
    pass
"""
DEVICE_CODE_CHILD = f"""
import sys, threading
from datetime import UTC, datetime
from whitson_pvt_sdk.cli._enter import NoOffer, OpenOnEnter, offering
from whitson_pvt_sdk.cli._output import waiting
from whitson_pvt_sdk.login import BrowserOpened, DeviceCode

opened = threading.Event()
offer = (
    OpenOnEnter(open_browser=lambda _: opened.set() or BrowserOpened())
    if sys.argv[1] == "offer"
    else NoOffer()
)
code = DeviceCode(
    verification_uri="{ISSUER}activate",
    verification_uri_complete=None,
    user_code="WXYZ-1234",
    expires_in=600,
    expires_at=datetime.now(UTC),
)
with waiting(json_output=False) as show:
    with offering(offer, lambda: show("Waiting for the code to be confirmed")) as offer_link:
        offer_link(code)
        opened.wait(10 if sys.argv[1] == "offer" else 0)
        for reader in threading.enumerate():
            if reader.name == "wpvt-enter":
                reader.join(10)
"""


def _screen(output: bytes) -> list[str]:
    text = re.sub(r"\x1b\[[0-9;]*m|\x1b\[\?25[hl]", "", output.decode())
    rows, row, column = [""], 0, 0
    for token in re.findall(r"\x1b\[2K|\x1b\[1A|\x1b\[[0-9;]*[A-Za-z]|.", text, re.DOTALL):
        match token:
            case "\x1b[2K":
                rows[row], column = "", 0
            case "\x1b[1A":
                row = max(0, row - 1)
            case "\r":
                column = 0
            case "\n":
                row, column = row + 1, 0
                rows.extend([""] * (row + 1 - len(rows)))
            case _ if token.startswith("\x1b"):
                raise AssertionError(f"unexpected control sequence {token!r}")
            case _:
                current = rows[row].ljust(column)
                rows[row] = current[:column] + token + current[column + 1 :]
                column += 1
    return rows


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
@pytest.mark.parametrize(
    ("child", "press_enter", "drawn", "screen"),
    [
        ([SPINNING_CHILD], False, "Waiting A", ["a note while waiting"]),
        ([INTERRUPTED_CHILD], False, "Waiting A", []),
        ([DEVICE_CODE_CHILD, "offer"], True, "Waiting for the code", [OFFER]),
        ([DEVICE_CODE_CHILD, "none"], False, "Waiting for the code", []),
    ],
    ids=["note-while-spinning", "interrupted", "offer-taken-with-enter", "no-offer"],
)
def test_the_spinner_leaves_only_notes_on_the_terminal(child, press_enter, drawn, screen):
    import pty

    terminal, child_end = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", *child],
        stdin=child_end,
        stdout=subprocess.PIPE,
        stderr=child_end,
        env={**os.environ, "TERM": "xterm"},
    )
    os.close(child_end)
    output = b""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if select.select([terminal], [], [], 0.2)[0]:
            try:
                chunk = os.read(terminal, 65536)
            except OSError:
                break
            if not chunk:
                break
            output += chunk
            if press_enter and OFFER.encode() in output:
                os.write(terminal, b"\n")
                press_enter = False
        elif process.poll() is not None:
            break
    os.close(terminal)
    stdout, _ = process.communicate(timeout=20)

    assert process.returncode == 0
    assert stdout == b""
    assert drawn.encode() in output
    assert output.rfind(b"\x1b[?25h") > output.rfind(b"\x1b[?25l") >= 0
    assert [row for row in _screen(output) if row] == screen


TERMINAL_TITLE = "\x1b]0;x\x07\x9b31m\x9c"


@pytest.mark.parametrize(
    ("argv", "route", "response"),
    [
        (
            ["regions", "list"],
            "regions",
            {
                "json": {
                    "regions": [{"id": 1, "name": f"North {TERMINAL_TITLE}"}],
                    "pagination": {"next_cursor": f"c{TERMINAL_TITLE}", "prev_cursor": None},
                }
            },
        ),
        (["auth", "status"], "me", {"json": {**IDENTITY, "name": f"Ada {TERMINAL_TITLE}"}}),
        (
            ["regions", "list"],
            "regions",
            {"status_code": 400, "json": {"message": f"Bad {TERMINAL_TITLE}"}},
        ),
    ],
    ids=["list-and-cursor", "me", "server-error"],
)
@pytest.mark.parametrize("colour", [False, True], ids=["plain", "colour"])
def test_server_text_cannot_send_control_sequences_to_the_terminal(
    base_url, httpx2_mock, monkeypatch, argv, route, response, colour
):
    if colour:
        monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("WHITSON_PVT_URL", base_url)
    monkeypatch.setenv("WHITSON_PVT_TOKEN", "env-token")
    httpx2_mock.add_response(url=f"{base_url}/external/v2/{route}", **response)

    result = runner.invoke(app, argv)

    output = result.stdout + result.stderr
    assert colour or "\x1b" not in output
    assert not any(raw in output for raw in ("\x1b]0;", "\x07", "\x9b", "\x9c"))
    assert "\\x1b]0;x\\x07\\x9b31m\\x9c" in output


@pytest.mark.parametrize(
    ("missing", "argv", "extra"),
    [("typer", ["wpvt", "--version"], "cli"), ("fastmcp", ["wpvt", "mcp"], "mcp")],
    ids=["cli", "mcp"],
)
def test_wpvt_without_an_extra_prints_the_install_command(missing, argv, extra):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys; sys.modules[{missing!r}] = None; "
            f"sys.argv = {argv!r}; "
            "from whitson_pvt_sdk.cli import main; main()",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert f'pip install "whitson-pvt-sdk[{extra}]"' in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("environment", "reason"),
    [
        ({}, "There is no display (DISPLAY and WAYLAND_DISPLAY are unset)"),
        ({"SSH_CONNECTION": "10.0.0.2 50000 10.0.0.1 22"}, "This SSH session has no display"),
    ],
    ids=["no-display", "ssh"],
)
@pytest.mark.usefixtures("no_display")
def test_no_browser_is_started_without_a_display(monkeypatch, environment, reason):
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    started: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url: started.append(url) or True)

    assert _open_browser("http://127.0.0.1:52817/start?n=x") == NoBrowser(reason=reason)
    assert started == []


@pytest.mark.skipif(
    sys.platform in ("win32", "darwin"),
    reason="a shell script stands in for the browser, and macOS would fall back to a real one",
)
@pytest.mark.parametrize(("exit_code", "opened"), [(0, True), (1, False)], ids=["opens", "fails"])
def test_the_browser_writes_nothing_to_the_terminal(
    tmp_path, monkeypatch, capfd, exit_code, opened
):
    browser = tmp_path / "browser"
    visited = tmp_path / "visited"
    browser.write_text(
        f'#!/bin/sh\necho "$1" > {visited}\necho browser log\necho browser error >&2\n'
        f"exit {exit_code}\n"
    )
    browser.chmod(0o755)
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "TERM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BROWSER", str(browser))
    monkeypatch.setattr(webbrowser, "_tryorder", None)
    monkeypatch.setattr(webbrowser, "_browsers", {})

    result = _open_browser("http://127.0.0.1:52817/start?n=x")
    print("after")  # noqa: T201 - proves the terminal's stdout is restored after the call

    assert isinstance(result, BrowserOpened) is opened
    assert visited.read_text() == "http://127.0.0.1:52817/start?n=x\n"
    assert capfd.readouterr() == ("after\n", "")
