import logging
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from functools import cache
from typing import Annotated, Literal, TextIO

import typer
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from rich.console import Console
from rich.live import Live
from rich.spinner import Spinner
from rich.style import Style
from rich.text import Text

from whitson_pvt_sdk.cli import ExitCode
from whitson_pvt_sdk.errors import (
    AuthError,
    ConfigurationError,
    LoginError,
    NoResponseError,
    RequestRefusedError,
    ResponseError,
    SDKError,
)

JsonOption = Annotated[bool, typer.Option("--json", help="Print one JSON document on stdout.")]

ErrorKind = Literal["configuration", "authentication", "network", "server", "refused", "error"]


class FileReport(BaseModel):
    path: str


class ErrorReport(BaseModel):
    error: ErrorKind
    message: str


class ResponseErrorReport(ErrorReport):
    status: int
    request_id: str | None


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_URL = re.compile(r"https?://[^\s`'\"<>\[\]]*[^\s`'\"<>\[\].,;:)]")

Styled = Text

Role = Literal["success", "warning", "error", "label", "emphasis", "muted", "link"]

_ROLES: dict[Role, Style] = {
    "success": Style(color="green"),
    "warning": Style(color="yellow"),
    "error": Style(color="red", bold=True),
    "label": Style(bold=True),
    "emphasis": Style(color="cyan", bold=True),
    "muted": Style(dim=True),
    "link": Style(color="blue", underline=True),
}


def _printable(text: str) -> str:
    return _CONTROL.sub(lambda match: f"\\x{ord(match.group()):02x}", text)


def styled(text: str, role: Role) -> Text:
    shown = _printable(text)
    style = _ROLES[role] + Style(link=shown) if role == "link" else _ROLES[role]
    return Text(shown, style=style)


def line(*parts: str | Text) -> Text:
    return Text.assemble(
        *(Text(_printable(part)) if isinstance(part, str) else part for part in parts)
    )


def joined(lines: Iterable[Text]) -> Text:
    return Text("\n").join(lines)


def marked(text: str, marks: dict[str, Role]) -> Text:
    marked_text = Text(_printable(text))
    taken: list[range] = []
    for part, role in marks.items():
        shown = _printable(part)
        if not shown:
            continue
        for found in re.finditer(re.escape(shown), marked_text.plain):
            span = range(found.start(), found.end())
            if not any(span.start < other.stop and other.start < span.stop for other in taken):
                taken.append(span)
                marked_text.stylize(styled(part, role).style, span.start, span.stop)
    return marked_text


def linked(text: str) -> Text:
    return marked(text, dict.fromkeys(_URL.findall(text), "link"))


def note(message: str | Text) -> None:
    _write(message, err=True)


def emit(report: BaseModel, text: str | Text, *, json_output: bool) -> None:
    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        _write(text, err=False)


def _console(*, err: bool) -> Console:
    stream = sys.stderr if err else sys.stdout
    # While the spinner runs, sys.stderr is Rich's proxy: notes must go to the Console that owns
    # the spinner, so that they print above it instead of into its line.
    return _console_on(getattr(stream, "rich_proxied_file", stream))


@cache
def _console_on(stream: TextIO) -> Console:
    return Console(
        file=stream,
        color_system=None if os.environ.get("NO_COLOR") else "auto",
        highlight=False,
        markup=False,
        emoji=False,
        soft_wrap=True,
    )


def _write(message: str | Text, *, err: bool) -> None:
    text = line(message)
    console = _console(err=err)
    if console.color_system is None:
        typer.echo(text.plain, err=err)
    else:
        console.print(text)


@contextmanager
def waiting(*, json_output: bool) -> Iterator[Callable[[str], None]]:
    console = _console(err=True)
    if json_output or console.color_system is None or not console.file.isatty():
        yield lambda _: None
        return
    spinner = Spinner("line")
    live = Live(
        spinner, console=console, transient=True, refresh_per_second=12.5, redirect_stdout=False
    )

    def show(activity: str) -> None:
        spinner.update(text=activity)
        live.start(refresh=True)

    try:
        yield show
    finally:
        live.stop()


def emit_data(data: BaseModel) -> None:
    typer.echo(data.model_dump_json(indent=2))


class _NoteHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        note(self.format(record))


_SDK_LOGGER = logging.getLogger("whitson_pvt_sdk")


@contextmanager
def reporting(*, json_output: bool) -> Iterator[None]:
    # Without a handler, Python's last-resort handler would print SDK warnings unescaped, and
    # with --json they would break the one JSON document on stderr.
    log_handler = logging.NullHandler() if json_output else _NoteHandler()
    _SDK_LOGGER.addHandler(log_handler)
    try:
        yield
    except (SDKError, PydanticValidationError) as exc:
        report = _report(exc)
        if json_output:
            typer.echo(report.model_dump_json(), err=True)
        else:
            note(line(styled("Error:", "error"), f" {report.message}"))
        raise typer.Exit(_exit_code(report.error)) from None
    finally:
        _SDK_LOGGER.removeHandler(log_handler)


def _report(exc: SDKError | PydanticValidationError) -> ErrorReport:
    match exc:
        case ConfigurationError():
            return ErrorReport(error="configuration", message=exc.message)
        case LoginError():
            return ErrorReport(error="authentication", message=exc.message)
        case NoResponseError():
            return ErrorReport(error="network", message=exc.message)
        case AuthError():
            return _response_report("authentication", exc)
        case RequestRefusedError():
            return _response_report("refused", exc)
        case ResponseError():
            return _response_report("server", exc)
        case SDKError():
            return ErrorReport(error="error", message=exc.message)
        case PydanticValidationError():
            return ErrorReport(error="server", message=f"Unexpected response from the API: {exc}")


def _exit_code(kind: ErrorKind) -> ExitCode:
    match kind:
        case "configuration":
            return ExitCode.USAGE
        case "authentication":
            return ExitCode.AUTHENTICATION
        case "network" | "server":
            return ExitCode.SERVER
        case "refused":
            return ExitCode.REFUSED
        case "error":
            return ExitCode.ERROR


def _response_report(kind: ErrorKind, exc: ResponseError) -> ResponseErrorReport:
    return ResponseErrorReport(
        error=kind, message=exc.message, status=exc.status_code, request_id=exc.request_id
    )
