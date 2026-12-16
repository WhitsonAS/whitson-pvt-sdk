import os
import select
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial

from pydantic import BaseModel, ConfigDict

from whitson_pvt_sdk.cli._output import note, styled
from whitson_pvt_sdk.login import BrowserOpened, DeviceCode, NoBrowser

if sys.platform == "win32":
    import msvcrt

_CHECK_SECONDS = 0.05


class OpenOnEnter(BaseModel):
    model_config = ConfigDict(frozen=True)

    open_browser: Callable[[str], BrowserOpened | NoBrowser]


class NoOffer(BaseModel):
    model_config = ConfigDict(frozen=True)


BrowserOffer = OpenOnEnter | NoOffer


@contextmanager
def offering(
    offer: BrowserOffer, show: Callable[[str], None]
) -> Iterator[Callable[[DeviceCode], None]]:
    stop = threading.Event()
    watchers: list[threading.Thread] = []
    spin = partial(show, "Waiting for the code to be confirmed")

    def offer_link(code: DeviceCode) -> None:
        match offer:
            case NoOffer():
                spin()
            case OpenOnEnter(open_browser=open_browser):
                note(
                    styled(
                        "Press Enter to open the link in your browser, or open it on any device.",
                        "muted",
                    )
                )
                note("")
                link = code.verification_uri_complete or code.verification_uri
                watcher = threading.Thread(
                    target=_open_on_enter,
                    args=(link, open_browser, stop, spin),
                    name="wpvt-enter",
                    daemon=True,
                )
                watcher.start()
                watchers.append(watcher)

    try:
        yield offer_link
    finally:
        stop.set()
        for watcher in watchers:
            watcher.join()


def _open_on_enter(
    link: str,
    open_browser: Callable[[str], BrowserOpened | NoBrowser],
    stop: threading.Event,
    spin: Callable[[], None],
) -> None:
    if not _enter_pressed(stop):
        return
    match open_browser(link):
        case BrowserOpened():
            pass
        case NoBrowser(reason=reason):
            note(styled(f"{reason}; open the link on any device.", "warning"))
    if not stop.is_set():
        spin()


def _enter_pressed(stop: threading.Event) -> bool:
    # Never a blocking read: a read still pending when the login ends would take the next line
    # typed at the shell. Each check waits at most _CHECK_SECONDS, so the login ends that soon,
    # and nothing is read once the login has ended.
    if sys.platform == "win32":
        while not stop.is_set():
            while msvcrt.kbhit():
                if msvcrt.getwch() in "\r\n":
                    return True
            stop.wait(_CHECK_SECONDS)
        return False
    while not stop.is_set():
        ready, _, _ = select.select([sys.stdin], [], [], _CHECK_SECONDS)
        if ready and not stop.is_set():
            return bool(os.read(sys.stdin.fileno(), 1024))
    return False
