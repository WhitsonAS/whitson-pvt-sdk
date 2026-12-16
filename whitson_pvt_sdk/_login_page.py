from typing import Literal
from urllib.parse import urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict

Outcome = Literal[
    "logged_in", "login_cancelled", "login_failed", "link_used", "other_login", "not_found"
]

_CONTENT_SECURITY_POLICY = "default-src 'none'; style-src 'unsafe-inline'"


class Page(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: int
    body: bytes
    content_security_policy: str = _CONTENT_SECURITY_POLICY


class Redirect(BaseModel):
    model_config = ConfigDict(frozen=True)

    location: str


class _Text(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: int
    heading: str
    line: str


_TEXTS: dict[Outcome, _Text] = {
    "logged_in": _Text(
        status=200,
        heading="Logged in",
        line="You are logged in to whitsonPVT. You can close this window and return to the "
        "terminal.",
    ),
    "login_cancelled": _Text(
        status=400,
        heading="Login cancelled",
        line="The whitsonPVT login was cancelled or denied, and nothing was stored. Return to the "
        "terminal for details.",
    ),
    "login_failed": _Text(
        status=400,
        heading="Login failed",
        line="The whitsonPVT login did not complete. Return to the terminal for details.",
    ),
    "link_used": _Text(
        status=400,
        heading="Link already used",
        line="This login link was already used. Return to the terminal.",
    ),
    "other_login": _Text(
        status=400,
        heading="Unexpected login",
        line="This is not the login this terminal is waiting for.",
    ),
    "not_found": _Text(
        status=404,
        heading="Not found",
        line="There is nothing at this address.",
    ),
}

_STYLE = """
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;flex-direction:column;background:#fff;
color:rgba(0,0,0,.87);font-family:Roboto,"Segoe UI","Helvetica Neue",Arial,sans-serif;
font-size:1rem;line-height:1.5}
main{width:100%;max-width:624px;margin:auto;padding:48px 12px}
@media (max-width:600px),(max-height:480px){body{display:block}main{padding:16px 12px}}
section{padding:24px;background:#fff;border:1px solid rgba(0,0,0,.12);border-radius:4px}
.logo{display:inline-block;margin-bottom:16px;font-size:1.5rem}
.logo span{color:#003366}
.logo sup{font-size:60%;color:#0070c0}
h1{margin:0 0 16px;font-size:1.5rem;font-weight:400;line-height:1.333;letter-spacing:normal}
p{margin:0 0 8px;color:rgba(0,0,0,.6);letter-spacing:.03125em}
"""


def login_answer(outcome: Outcome, result_url: str | None) -> Page | Redirect:
    match outcome:
        case "logged_in":
            result = "logged_in"
        case "login_cancelled":
            result = "cancelled"
        case "login_failed":
            result = "failed"
        case "link_used" | "other_login" | "not_found":
            return _page(outcome)
    if result_url is None:
        return _page(outcome)
    query = urlencode({"result": result})
    return Redirect(location=urlunsplit(urlsplit(result_url)._replace(query=query, fragment="")))


def _page(outcome: Outcome) -> Page:
    text = _TEXTS[outcome]
    return Page(
        status=text.status,
        body=(
            '<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="color-scheme" content="light">'
            f"<title>{text.heading} - whitsonPVT</title><style>{_STYLE}</style>"
            '<main><section><b class="logo"><span>whitson</span><sup>PVT</sup></b>'
            f"<h1>{text.heading}</h1><p>{text.line}</p></section></main></html>"
        ).encode(),
    )
