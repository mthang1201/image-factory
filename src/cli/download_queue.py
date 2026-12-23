"""Run cache downloads concurrently and display each active transfer."""

import asyncio
from contextlib import suppress
from pathlib import Path
import signal
import subprocess
import sys

from rich.live import Live
from rich.table import Table
from rich.text import Text
import yaml

from .config import CatalogSource, catalog, catalog_source_digest, check_url, lookup, release_images
from .engine import download_base, download_original


def download_image(project, identifier, digest=None):
    reviewed = catalog(project)
    if "/" in identifier:
        media = next((item for item in release_images(project) if item.identifier == identifier), None)
        if media is None:
            raise ValueError(f"Unknown download {identifier!r}")
        total = next((entry.download_bytes for entry in reviewed.images.values()
                      if (entry.kind, entry.architecture, entry.url, entry.sha256) == media.source_key), None)
        return download_original(project, media.distribution, media.version, media.architecture, media.image, total)

    source = CatalogSource(type="catalog", id=identifier, sha256=digest)
    entry = lookup(reviewed.images, source.id, "image")
    checksum = catalog_source_digest(entry, source)
    check_url(entry.url, reviewed.allowed_https_hosts)
    return download_base(project, source.id, entry, checksum)


def download_child():
    project, identifier, digest = sys.argv[1:]
    project = Path(project)
    try:
        path = download_image(project, identifier, digest or None)
    except KeyboardInterrupt:
        sys.exit(130)
    except (ValueError, OSError, RuntimeError, KeyError, subprocess.SubprocessError, yaml.YAMLError) as error:
        sys.exit(f"Error: {error}")
    print(path.relative_to(project))


async def download_queue(project, selection):
    active = {}
    results = {}
    stopping = asyncio.Event()
    slots = asyncio.Semaphore(3)
    loop = asyncio.get_running_loop()

    def stop():
        stopping.set()
        for child, _ in active.values():
            with suppress(ProcessLookupError):
                child.terminate()

    def draw():
        waiting = len(selection) - len(results) - len(active)
        title = f"Downloads · {len(results)}/{len(selection)} finished · {waiting} queued"
        if stopping.is_set():
            title += " · Cancelling"
        table = Table(title=title, caption="Ctrl+C Cancel", expand=True)
        table.add_column("Image", style="cyan")
        table.add_column("Progress", ratio=2)
        for identifier, (_, status) in active.items():
            table.add_row(identifier, Text(status))
        live.update(table, refresh=True)

    async def transfer(identifier, digest):
        async with slots:
            if stopping.is_set():
                results[identifier] = False, "Cancelled"
                return
            try:
                child = await asyncio.create_subprocess_exec(
                    sys.executable, "-c",
                    "from cli.download_queue import download_child; download_child()",
                    str(project), identifier, digest or "",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as error:
                results[identifier] = False, str(error)
                draw()
                return

            active[identifier] = child, "Checking cache"
            if stopping.is_set():
                stop()
            draw()
            status = "Download did not return a cache path"
            curl_error = None
            cache_hit = False
            while line := await child.stdout.readline():
                message = line.decode(errors="replace").strip().removeprefix("[image-factory] ")
                if not message:
                    continue
                if message.startswith("curl: "):
                    curl_error = message
                if message == "Using verified cached source image":
                    cache_hit = True
                status = message
                active[identifier] = child, status
                draw()
            code = await child.wait()
            del active[identifier]
            if code:
                status = "Cancelled" if stopping.is_set() else (curl_error or status)
            elif cache_hit:
                status += " (already cached)"
            results[identifier] = code == 0, status
            draw()

    with Live(auto_refresh=False, transient=True) as live:
        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        for sig in handlers:
            loop.add_signal_handler(sig, stop)
        try:
            draw()
            await asyncio.gather(*(transfer(identifier, digest) for identifier, digest in selection.items()))
        finally:
            if active:
                children = [child for child, _ in active.values()]
                stop()
                await asyncio.gather(*(child.wait() for child in children))
            for sig, handler in handlers.items():
                loop.remove_signal_handler(sig)
                signal.signal(sig, handler)
    return results
