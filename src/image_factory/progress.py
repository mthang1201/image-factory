"""Print build milestones and heartbeat updates to the terminal."""

from contextlib import contextmanager
import sys
from threading import Event, Thread
from time import monotonic


def report(message):
    print(f"[image-factory] {message}", file=sys.stderr, flush=True)


@contextmanager
def heartbeat(message, update, *, interval=10):
    report(message)
    stopped = Event()
    started = monotonic()

    def watch():
        while not stopped.wait(interval):
            report(update(monotonic() - started))

    watcher = Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stopped.set()
        watcher.join()
