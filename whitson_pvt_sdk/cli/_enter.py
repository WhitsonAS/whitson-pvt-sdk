import os
import select
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import assert_never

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
    offer: BrowserOffer, then: Callable[[], None]
) -> Iterator[Callable[[DeviceCode], None]]:
    stop = threading.Event()
    watchers: list[threading.Thread] = []

    def offer_link(code: DeviceCode) -> None:
        match offer:
            case NoOffer():
                then()
            case OpenOnEnter(open_browser=open_browser):
                note(
                    styled(
                        "Press Enter to open the link in your browser, or open it on any device.",
                        "muted",
                    )
                )
                note("")

                def open_on_enter() -> None:
                    if not _enter_pressed(stop):
                        return
                    opened: BrowserOpened | NoBrowser = open_browser(code.link)
                    match opened:
                        case BrowserOpened():
                            pass
                        case NoBrowser(reason=reason):
                            note(styled(f"{reason}; open the link on any device.", "warning"))
                        case _:
                            assert_never(opened)
                    if not stop.is_set():
                        then()

                watcher = threading.Thread(target=open_on_enter, name="wpvt-enter", daemon=True)
                watcher.start()
                watchers.append(watcher)
            case _:
                assert_never(offer)

    try:
        yield offer_link
    finally:
        stop.set()
        for watcher in watchers:
            watcher.join()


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
