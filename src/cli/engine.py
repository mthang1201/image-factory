"""Execute the native Packer build and validate its result before release."""

from contextlib import contextmanager, suppress
from functools import partial
import fcntl
import hashlib
from itertools import chain
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from urllib.parse import urlsplit
import uuid

import yaml

from .artifacts import (active_leases, artifact_name, directory, file_lock, output_path,
                        publish_image, released_image, reserve_lease, timestamp, write_json)
from .config import (ARTIFACT_DIR, CACHE_DIR, DISK_SUFFIXES, LEGACY_CACHE_DIR, LINUX_IMAGE_DIR, OUTPUT_DIRS, TEMP_DIR,
                     TEMPLATES_DIR, WINDOWS_IMAGE_DIR, CatalogSource, LocalSource, Resolution, RPM_DISTROS, WINDOWS,
                     WINDOWS_RELEASES, check_url, download_releases, linux_installer, normalize_adapter)
from .progress import heartbeat, report
from .validation import boot, check_disk, disk_info, sha256, validate
from .windows import boot_windows, prepare_windows, windows_cpu


GIB = 1024**3
WINDOWS_DISK_RESERVE = 6 * GIB
WINDOWS_OVERLAY_MIN = GIB
PACKER_PORT_SLOTS = 64


def packer_ports(slot=None):
    if slot is None:
        return {}
    index = slot % PACKER_PORT_SLOTS
    vnc_min = 5900 + index * 16
    host_min = 2222 + index * 32
    http_min = 8000 + index * 32
    return {
        "vnc_port_min": vnc_min,
        "vnc_port_max": vnc_min + 15,
        "host_port_min": host_min,
        "host_port_max": host_min + 31,
        "http_port_min": http_min,
        "http_port_max": http_min + 31,
    }


def allocated_bytes(path):
    if not path.exists():
        return 0
    total = 0
    seen = set()
    for current, _, files in os.walk(path, followlinks=False):
        root_path = Path(current)
        for candidate in (root_path, *(root_path / name for name in files)):
            try:
                stat = candidate.lstat()
            except OSError:
                continue
            key = (stat.st_dev, stat.st_ino)
            if key in seen:
                continue
            seen.add(key)
            blocks = getattr(stat, "st_blocks", None)
            total += blocks * 512 if blocks is not None else stat.st_size
    return total


def process_tree_rss_kib(root_pid):
    proc = Path("/proc")
    if not proc.is_dir():
        return 0
    try:
        page_kib = max(1, os.sysconf("SC_PAGE_SIZE") // 1024)
    except (AttributeError, ValueError, OSError):
        page_kib = 4
    children = {}
    rss_by_pid = {}
    try:
        entries = list(proc.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_text = (entry / "stat").read_text()
            statm_text = (entry / "statm").read_text()
            after_comm = stat_text.rsplit(")", 1)[1].split()
            ppid = int(after_comm[1])
            resident_pages = int(statm_text.split()[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(ppid, []).append(pid)
        rss_by_pid[pid] = resident_pages * page_kib
    if root_pid not in rss_by_pid and root_pid not in children:
        return 0
    total = 0
    stack = [root_pid]
    visited = set()
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        total += rss_by_pid.get(current, 0)
        stack.extend(children.get(current, ()))
    return total


def unallocated_disk_bytes(leases):
    total = 0
    for item in leases:
        reserved = int(item.get("disk_bytes", 0))
        work_dir = item.get("work_dir")
        used = allocated_bytes(Path(work_dir)) if work_dir else 0
        total += max(0, reserved - used)
    return total


def other_reserved_disk(work_root, *, exclude=None):
    return unallocated_disk_bytes(active_leases(work_root, exclude=exclude))


def windows_ovmf(secure_boot):
    code = "OVMF_CODE_4M.ms.fd" if secure_boot else "OVMF_CODE_4M.fd"
    variables = "OVMF_VARS_4M.ms.fd" if secure_boot else "OVMF_VARS_4M.fd"
    defaults = ("OVMF_CODE", "OVMF_VARS")
    paths = [Path(os.environ.get(f"IMAGE_FACTORY_{label}", f"/usr/share/OVMF/{filename}")).resolve()
             for label, filename in zip(defaults, (code, variables))]
    if any(not path.is_file() or any(c in str(path) for c in ",\r\n") for path in paths):
        raise ValueError("Install matching OVMF firmware or set IMAGE_FACTORY_OVMF_CODE and IMAGE_FACTORY_OVMF_VARS")
    return dict(zip(("efi_firmware_code", "efi_firmware_vars"), map(str, paths)))


def doctor(architecture="amd64"):
    if architecture not in {"amd64", "arm64"}:
        raise ValueError("Choose amd64 or arm64")
    arm = architecture == "arm64"
    host_arch = "aarch64" if arm else "x86_64"
    hardware_arch = platform.machine()
    allowed_hosts = {host_arch, "x86_64"} if arm else {host_arch}
    accelerator = "kvm" if hardware_arch == host_arch else "tcg"
    qemu = f"qemu-system-{host_arch}"
    commands = ("packer", qemu, "qemu-img", "genisoimage", "ssh", "ssh-keygen", "curl")
    if platform.system() != "Linux" or hardware_arch not in allowed_hosts:
        requirement = "Linux AArch64 or x86_64" if arm else "Linux x86_64"
        raise ValueError(f"{architecture} builds require {requirement}.")
    if os.geteuid() == 0:
        raise ValueError("Run as the dedicated non-root build account")
    missing = [tool for tool in commands if not shutil.which(tool)]
    if missing:
        raise ValueError(f"Install the missing tools: {', '.join(missing)}")
    if accelerator == "kvm":
        try:
            with open("/dev/kvm", "r+b", buffering=0) as device:
                if fcntl.ioctl(device, 0xAE00) != 12:
                    raise ValueError("Unsupported KVM API")
        except (FileNotFoundError, PermissionError):
            accelerator = "tcg"
        except OSError as error:
            raise ValueError(f"KVM unavailable: {error}") from error
    tools = {tool: subprocess.check_output(
        [tool, "version" if tool == "packer" else "--version"], text=True,
        env={**os.environ, "CHECKPOINT_DISABLE": "1"}
    ).splitlines()[0] for tool in commands[:3]}
    if tools["packer"] != "Packer v1.14.2":
        raise ValueError("Install the pinned Packer version 1.14.2")
    tools["packer-plugin-qemu"] = "1.1.8"
    settings = "IMAGE_FACTORY_ARM_FIRMWARE" if arm else "IMAGE_FACTORY_SEABIOS"
    firmware_name = "AArch64 UEFI" if arm else "SeaBIOS"
    candidates = (Path.home() / "firmware/QEMU_EFI.fd", Path("/usr/share/qemu-efi-aarch64/QEMU_EFI.fd")) if arm else (
        Path.home() / "firmware/bios-256k.bin", Path("/usr/share/seabios/bios-256k.bin"),
    )
    firmware = next((path for path in candidates if path.is_file()), None)
    if explicit := os.environ.get(settings):
        firmware = Path(explicit).resolve()
    if firmware is None or not firmware.is_file():
        raise ValueError(f"Install {firmware_name} or set {settings} to the firmware binary")
    version = None if arm else re.search(
        rb"(?:rel-)?[0-9]+\.[0-9]+\.[0-9]+-(?:debian|ubuntu|release)[a-zA-Z0-9.+_-]*", firmware.read_bytes(),
    )
    tools["firmware"] = {
        "path": str(firmware.resolve()), "sha256": sha256(firmware),
        "version": version.group().decode() if version else f"{firmware_name} (see binary digest)",
    }
    return {"hostname": platform.node(), "tools": tools, "accelerator": accelerator}


def resources(path, cpus, memory_mb, disk_gib, *, required_disk_bytes=None, leases=None, exclude_lease=None):
    cpu_count = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    mem_lines = Path("/proc/meminfo").read_text().splitlines()
    available = int(next(line.split()[1] for line in mem_lines if line.startswith("MemAvailable:")))
    total_mem = next((int(line.split()[1]) for line in mem_lines if line.startswith("MemTotal:")), None)
    if leases is None:
        leases = active_leases(path, exclude=exclude_lease)
    needed_cpus = max(cpus, 2)
    reserved_cpus = sum(max(int(item.get("cpus", 2)), 2) for item in leases)
    needed_mem_kib = max(memory_mb, 1536) * 1024
    host_reserve_kib = 1024 * 1024
    unallocated_mem_kib = 0
    reserved_mem_kib = 0
    for item in leases:
        lease_kib = max(int(item.get("memory_mb", 1536)), 1536) * 1024
        pid = item.get("pid")
        used_kib = process_tree_rss_kib(int(pid)) if pid else 0
        unallocated_mem_kib += max(0, lease_kib - used_kib)
        reserved_mem_kib += lease_kib
    mem_exceeded = (
        needed_mem_kib + host_reserve_kib > available - unallocated_mem_kib
        or (total_mem is not None and reserved_mem_kib + needed_mem_kib + host_reserve_kib > total_mem)
    )
    if reserved_cpus + needed_cpus > cpu_count or mem_exceeded:
        details = f" ({len(leases)} active run(s) holding resources)" if leases else ""
        raise ValueError(f"Insufficient available CPU or RAM for the guest and host reserve{details}")
    if required_disk_bytes is None:
        required_disk_bytes = (disk_gib * 3 + 2) * GIB
    check_free_space(path, required_disk_bytes, reserved=unallocated_disk_bytes(leases))
    return required_disk_bytes


def check_free_space(path, required, *, reserved=0):
    available = max(0, shutil.disk_usage(path).free - reserved)
    if available < required:
        details = f" ({reserved / GIB:.1f} GiB reserved by active runs)" if reserved else ""
        raise ValueError(f"Insufficient free disk in {path}. Need {required / GIB:.1f} GiB, "
                         f"have {available / GIB:.1f} GiB{details}.")


def windows_build_space(root, plan):
    settings = plan.recipe.windows
    files = [settings.cloudbase_init_msi.path,
             *(item.path for item in plan.local_packages)]
    if settings.guest_agent_msi:
        files.append(settings.guest_agent_msi.path)
    # The staged payload and its copy in the seed CD can coexist.
    if "path" in plan.source:
        media_bytes = (root / plan.source["path"]).stat().st_size
    else:
        media_bytes = 2 * plan.source["download_bytes"]
    media_bytes += 2 * sum((root / path).stat().st_size
                           for path in [*files, settings.virtio_iso.path])
    if settings.updates:
        # Packer also copies the staged seed tree while generating its ISO.
        media_bytes += 3 * sum((root / item.path).stat().st_size for item in settings.updates.media)
    return plan.recipe.build.disk_size_gib * GIB + media_bytes + WINDOWS_DISK_RESERVE


@contextmanager
def cancellation():
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def interrupt(signum, frame):
        # Allow Packer and QEMU cleanup to finish after the first cancellation.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise KeyboardInterrupt

    handlers = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def stream(args, log, *, env=None, cwd=None, inventory=None, secret=None):
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="replace",
                          start_new_session=True, env=env, cwd=cwd) as child:
        try:
            for line in child.stdout:
                if secret:
                    line = line.replace(secret, "[REDACTED]")
                print(line, end="", flush=True)
                if log is not None:
                    log.write(line)
                    log.flush()
                if inventory is not None:
                    package = re.fullmatch(
                        r"==> qemu\.(?:linux|noble|windows): IMAGE_FACTORY_PACKAGE ([a-zA-Z0-9+._:\-]+) ([a-zA-Z0-9.+_:~\-]+)",
                        line.strip(),
                    )
                    if package:
                        inventory[package[1]] = package[2]
            status = child.wait()
        except BaseException:
            if child.poll() is None:
                # Packer's launcher forwards SIGTERM to the build before group escalation.
                child.terminate()
                try:
                    remaining, _ = child.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGTERM)
                    try:
                        remaining, _ = child.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        with suppress(ProcessLookupError):
                            os.killpg(child.pid, signal.SIGKILL)
                        remaining, _ = child.communicate()
                if log is not None:
                    log.write(remaining.replace(secret, "[REDACTED]") if secret else remaining)
                    log.flush()
            # Packer may exit before a guest or plugin in its process group.
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            raise
        if status:
            hint = " See build.log." if log is not None else ""
            raise RuntimeError(f"{args[0]} {args[1]} failed with exit status {status}.{hint}")


def download(url, source, max_bytes, total_bytes, log, *, redirects=0, timeout=900):
    mib = 1024**2
    headers = source.with_name(".download-headers")

    def progress(elapsed):
        try:
            received = source.stat().st_size
        except FileNotFoundError:
            received = 0
        total = total_bytes
        if total is None:
            with suppress(FileNotFoundError):
                response = re.split(r"(?m)^HTTP/", headers.read_text(errors="replace"))[-1]
                length = re.search(r"(?im)^Content-Length:[ \t]*([0-9]+)[ \t]*$", response)
                if length and re.match(r"\S+ 200\b", response):
                    total = int(length[1])
        speed = received / elapsed
        details = f"{received / mib:.1f} MiB received"
        if total:
            details = f"{received / mib:.1f} / {total / mib:.1f} MiB ({min(received / total, 1):.1%})"
        details += f" · {speed / mib:.1f} MiB/s"
        if total and speed:
            details += f" · ETA {max(total - received, 0) / speed:.0f}s"
        return f"Downloading source image · {details} · {elapsed:.0f}s elapsed"

    try:
        with heartbeat("Downloading source image", progress, interval=1):
            stream(["curl", "-q", "--fail", "--silent", "--show-error", "--proto", "=https",
                    "--proto-redir", "=https", "--location", "--max-redirs", str(redirects),
                    "--connect-timeout", "15", "--max-time", str(timeout), "--dump-header", str(headers),
                    "--max-filesize", str(max_bytes), "--output", str(source), "--", url], log)
    finally:
        headers.unlink(missing_ok=True)
    report(f"Download complete · {source.stat().st_size / mib:.1f} MiB")


@contextmanager
def source_cache_lock(root, digest):
    path = directory(root / CACHE_DIR / ".locks") / digest
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            report("Waiting for another download of this base image")
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def original_download_path(root, distribution, version, architecture, image):
    filename = PurePosixPath(image.url.path or "").name
    folder = WINDOWS_IMAGE_DIR if distribution == "windows-server" else LINUX_IMAGE_DIR
    return root / folder / f"{distribution}-{version}-{architecture}-{filename}"


def catalog_download_path(root, identifier, adapter, kind, url):
    suffix = PurePosixPath(urlsplit(url).path).suffix.lower()
    suffix = ".iso" if kind == "iso" else suffix if suffix in DISK_SUFFIXES else ".img"
    folder = WINDOWS_IMAGE_DIR if adapter in WINDOWS_RELEASES else LINUX_IMAGE_DIR
    return root / folder / f"{identifier}{suffix}"


def cached_source(path, digest, max_bytes):
    if not path.is_file() or path.resolve() != path:
        return False
    size = path.stat().st_size
    return size > 0 and (max_bytes is None or size <= max_bytes) and sha256(path) == digest


def catalog_cache_paths(root, kind, digest, url):
    for path, release in download_releases(root):
        entries = release.iso if kind == "iso" else release.cloud
        for architecture, image in entries.items():
            if image.sha256 == digest or str(image.url) == url:
                yield original_download_path(root, path.parent.name, path.stem, architecture, image)
                filename = PurePosixPath(image.url.path or "").name
                for folder in (CACHE_DIR, LEGACY_CACHE_DIR):
                    yield root / folder / path.parent.name / path.stem / architecture / filename


def find_cached_base(root, destination, kind, digest, url, max_bytes):
    report("Checking the base image cache")
    suffix = ".iso" if kind == "iso" else ".img"
    current_cache = root / CACHE_DIR / f"{digest}{suffix}"
    previous_cache = root / LEGACY_CACHE_DIR / f"{digest}{suffix}"
    candidates = chain(dict.fromkeys((destination, current_cache, previous_cache)),
                       catalog_cache_paths(root, kind, digest, url))
    return next((path for path in candidates if cached_source(path, digest, max_bytes)), None)


def cache_base(url, source, cached, digest, max_bytes, total_bytes, log, *, redirects, timeout=900):
    download(url, source, max_bytes, total_bytes, log, redirects=redirects, timeout=timeout)
    report("Checking the downloaded image against its SHA-256 checksum")
    if not 0 < source.stat().st_size <= max_bytes:
        raise ValueError("The downloaded image is empty or exceeds the size limit")
    if sha256(source) != digest:
        raise ValueError("Source SHA-256 mismatch. Verify the approved source and digest.")
    source.replace(cached)


def download_base(root, identifier, entry, digest):
    destination = catalog_download_path(root, identifier, entry.adapter, entry.kind, entry.url)
    directory(destination.parent)
    staging = directory(root / CACHE_DIR)
    with cancellation(), source_cache_lock(root, digest):
        base = find_cached_base(root, destination, entry.kind, digest, entry.url,
                                entry.download_bytes)
        if base is not None and base.parent == destination.parent:
            report("Using verified cached source image")
            return base
        available = shutil.disk_usage(destination.parent).free
        if not available or (entry.download_bytes and entry.download_bytes > available):
            raise ValueError("Not enough free space to download this image")
        with tempfile.TemporaryDirectory(dir=staging) as temporary:
            source = Path(temporary) / destination.name
            if base is None:
                cache_base(entry.url, source, destination, digest, entry.download_bytes or available,
                           entry.download_bytes, None, redirects=5, timeout=3600)
            else:
                report("Using verified cached source image")
                shutil.copyfile(base, source)
                if not cached_source(source, digest, available):
                    raise ValueError("Cached source checksum mismatch")
                source.replace(destination)
    return destination


def check_optical_media(source):
    with source.open("rb") as media:
        media.seek(16 * 2048)
        descriptors = media.read(32 * 2048)
    identifiers = {descriptors[offset + 1:offset + 6] for offset in range(0, len(descriptors), 2048)}
    if b"CD001" not in identifiers and not (
        b"BEA01" in identifiers and identifiers.intersection({b"NSR02", b"NSR03"})
    ):
        raise ValueError("Installation media must be an ISO 9660 or UDF optical image")


def _rock_ridge_name(record, name_len):
    offset = 33 + name_len + (0 if name_len % 2 else 1)
    chunks = []
    while offset + 4 <= len(record):
        entry_len = record[offset + 2]
        if entry_len < 4 or offset + entry_len > len(record):
            break
        if record[offset:offset + 2] == b"NM" and entry_len >= 5 and (record[offset + 4] & 0x06) == 0:
            chunks.append(record[offset + 5:offset + entry_len])
        offset += entry_len
    return b"".join(chunks).decode("utf-8", errors="ignore") if chunks else ""


def _iso9660_root_record(media):
    media.seek(16 * 2048)
    for _ in range(32):
        descriptor = media.read(2048)
        if len(descriptor) < 2048:
            break
        if descriptor[1:6] != b"CD001":
            continue
        if descriptor[0] == 1:
            return descriptor[156:190]
        if descriptor[0] == 255:
            break
    return None


def _iso9660_find_entry(media, path, *, expect_dir=False):
    parts = [part.casefold() for part in path.strip("/").split("/") if part]
    if not parts:
        return None
    root_record = _iso9660_root_record(media)
    if root_record is None or len(root_record) < 34:
        return None
    extent = int.from_bytes(root_record[2:6], "little")
    length = int.from_bytes(root_record[10:14], "little")
    for index, target in enumerate(parts):
        want_dir = True if index < len(parts) - 1 else expect_dir
        media.seek(extent * 2048)
        data = media.read(min(length, 4 * 1024 * 1024))
        pos = 0
        found = None
        while pos < len(data):
            rec_len = data[pos]
            if rec_len == 0:
                next_sector = ((pos // 2048) + 1) * 2048
                if next_sector >= len(data):
                    break
                pos = next_sector
                continue
            if rec_len < 34 or pos + rec_len > len(data):
                break
            flags = data[pos + 25]
            name_len = data[pos + 32]
            if 33 + name_len <= rec_len:
                raw_name = data[pos + 33:pos + 33 + name_len]
                name = raw_name.decode("ascii", errors="ignore").split(";", 1)[0].rstrip(".").casefold()
                rr_name = _rock_ridge_name(data[pos:pos + rec_len], name_len).casefold()
                entry_is_dir = bool(flags & 2)
                if (name == target or rr_name == target) and entry_is_dir == want_dir:
                    found = (
                        int.from_bytes(data[pos + 2:pos + 6], "little"),
                        int.from_bytes(data[pos + 10:pos + 14], "little"),
                    )
                    break
            pos += rec_len
        if found is None:
            return None
        extent, length = found
    return extent, length


def _iso9660_has_path(media, path, *, expect_dir=False):
    return _iso9660_find_entry(media, path, expect_dir=expect_dir) is not None


def _iso9660_read_text(media, path, *, max_bytes=65536):
    entry = _iso9660_find_entry(media, path, expect_dir=False)
    if entry is None:
        return None
    extent, length = entry
    media.seek(extent * 2048)
    return media.read(min(length, max_bytes)).decode("utf-8", errors="replace").strip()


def detect_iso_bios_bootloader(source):
    """Detect whether an ISO boots BIOS via ISOLINUX (with or without gfxboot) or GRUB2."""
    try:
        with Path(source).open("rb") as media:
            if _iso9660_has_path(media, "/isolinux/isolinux.bin"):
                if _iso9660_has_path(media, "/isolinux/bootlogo"):
                    return "isolinux-gfxboot"
                return "isolinux"
            if _iso9660_has_path(media, "/boot/grub2/grub.cfg") or _iso9660_has_path(media, "/boot/grub/grub.cfg"):
                return "grub"
    except OSError:
        pass
    return "isolinux"


def iso_has_minimal_autoinstall_source(source):
    """Return True if an ISO 9660 image provides /casper/install-sources.yaml for minimal autoinstall."""
    try:
        with Path(source).open("rb") as media:
            return _iso9660_has_path(media, "/casper/install-sources.yaml")
    except OSError:
        return False


def validate_iso_installer(source, installer):
    """Fail fast when a Linux ISO is incompatible with the selected unattended installer."""
    if installer not in {"preseed", "autoinstall"}:
        return
    try:
        with Path(source).open("rb") as media:
            if _iso9660_root_record(media) is None:
                return
            has_casper = _iso9660_has_path(media, "/casper/vmlinuz")
            if installer == "preseed":
                di_kernels = (
                    "/install/vmlinuz",
                    "/install.amd/vmlinuz",
                    "/install.a64/vmlinuz",
                    "/linux",
                )
                if has_casper and not any(_iso9660_has_path(media, path) for path in di_kernels):
                    raise ValueError(
                        "This ISO is a live-server image (/casper/vmlinuz without a Debian Installer kernel) "
                        "and does not support debian-preseed. Use mini.iso or a legacy server ISO for "
                        "debian-preseed, or use ubuntu-autoinstall for Ubuntu 20.04+ live-server ISOs."
                    )
            elif installer == "autoinstall":
                if not has_casper:
                    raise ValueError(
                        "This ISO does not contain /casper/vmlinuz required by ubuntu-autoinstall. "
                        "Use an Ubuntu 20.04+ live-server ISO, or use debian-preseed for Debian or legacy Ubuntu ISOs."
                    )
                disk_info = _iso9660_read_text(media, "/.disk/info") or ""
                match = re.search(r"\bUbuntu(?:-Server)?\s+(16\.04|18\.04)(?:\.\d+)?\b", disk_info, re.IGNORECASE)
                if match:
                    version = match.group(1)
                    raise ValueError(
                        f"Ubuntu {version} live-server does not support Subiquity autoinstall "
                        "(autoinstall requires Ubuntu 20.04+). Use mini.iso or a legacy server ISO with debian-preseed."
                    )
    except OSError:
        return


def iso_has_install_repository(source):
    """Return True if an ISO 9660 image contains an embedded RPM installation repository."""
    repo_dirs = (
        "/BaseOS/repodata",
        "/Minimal/repodata",
        "/repodata",
        "/BaseOS/Packages",
        "/Minimal/Packages",
        "/Packages",
    )
    try:
        with Path(source).open("rb") as media:
            if _iso9660_root_record(media) is None:
                return True
            return any(_iso9660_has_path(media, path, expect_dir=True) for path in repo_dirs)
    except OSError:
        return True


def download_original(root, distribution, version, architecture, image, total_bytes=None):
    url = str(image.url)
    check_url(url, {image.url.host})
    destination = original_download_path(root, distribution, version, architecture, image)
    suffix = destination.suffix.lower()
    if suffix not in (*DISK_SUFFIXES, ".iso"):
        raise ValueError("The catalog URL must name an ISO or disk image")
    directory(destination.parent)
    staging = directory(root / CACHE_DIR)
    checksums = {name: digest for name in ("sha256", "sha512")
                 if (digest := getattr(image, name, None))}

    def matches(path, limit=None):
        if not checksums or not path.is_file() or path.resolve() != path:
            return False
        size = path.stat().st_size
        if not size or (limit is not None and size > limit):
            return False
        for algorithm, digest in checksums.items():
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, algorithm).hexdigest() != digest:
                    return False
        return True

    digest = checksums.get("sha256") or checksums.get("sha512") or hashlib.sha256(url.encode()).hexdigest()
    guard = source_cache_lock(root, digest)
    with cancellation(), guard, tempfile.TemporaryDirectory(dir=staging) as temporary:
        report("Checking the base image cache")
        if matches(destination):
            report("Using verified cached source image")
            return destination
        source = Path(temporary) / destination.name
        available = shutil.disk_usage(destination.parent).free
        if available == 0 or (total_bytes and total_bytes > available):
            raise ValueError("Not enough free space to download this image")
        build_suffix = ".iso" if suffix == ".iso" else ".img"
        previous = root / LEGACY_CACHE_DIR / distribution / version / architecture / PurePosixPath(image.url.path).name
        candidates = [previous]
        if image.sha256:
            candidates.extend(root / folder / f"{image.sha256}{build_suffix}"
                              for folder in (CACHE_DIR, LEGACY_CACHE_DIR))
            for _, release in download_releases(root):
                candidates.extend(
                    catalog_download_path(root, identifier, entry.adapter, entry.kind, entry.url)
                    for identifier, entry in release.build_images.items()
                    if entry.sha256 == image.sha256 and entry.architecture == architecture
                )
        cached = next((path for path in candidates if matches(path, available)), None)
        if cached is not None:
            report("Using verified cached source image")
            shutil.copyfile(cached, source)
            if not matches(source, available):
                raise ValueError("Cached source checksum mismatch")
            source.replace(destination)
            return destination
        download(url, source, available, total_bytes, None, redirects=5 if checksums else 0, timeout=3600)
        if source.stat().st_size == 0:
            raise ValueError("The download is empty")
        if checksums:
            report("Verifying the original image checksum")
            if not matches(source, available):
                raise ValueError("Source checksum mismatch. Check the catalog URL and digest.")
        else:
            check_optical_media(source)
        source.replace(destination)
    return destination


def acquire(root, plan, scratch, log):
    suffix = ".iso" if plan.source["kind"] == "iso" else ".img"
    source = scratch / f"source{suffix}"
    expected = plan.source.get("sha256")
    original = None
    max_bytes = (plan.recipe.build.disk_size_gib + 1) * GIB
    max_bytes = min(max_bytes, plan.source.get("download_bytes", max_bytes))
    if isinstance(plan.recipe.source, LocalSource):
        original = root / plan.source["path"]
        if any(original.is_relative_to(root / folder) for folder in OUTPUT_DIRS):
            manifest, _ = released_image(output_path(root, original), require_validated=True)
            recorded = manifest["artifact"]["sha256"]
            if expected and expected != recorded:
                raise ValueError("Recipe checksum conflicts with the previous output manifest")
            expected = recorded
        if original.stat().st_size > max_bytes:
            raise ValueError("Source file exceeds the selected disk size budget")
        report("Copying local source image into the build workspace")
        subprocess.run(["cp", "--sparse=always", "--reflink=auto", "--no-dereference", "--", original, source],
                       check=True)
    else:
        if isinstance(plan.recipe.source, CatalogSource):
            cached = catalog_download_path(root, plan.recipe.source.id, plan.recipe.adapter,
                                           plan.source["kind"], plan.source["url"])
            directory(cached.parent)
        else:
            cached = root / CACHE_DIR / f"{expected}{suffix}"
        with source_cache_lock(root, expected):
            base = find_cached_base(root, cached, plan.source["kind"], expected, plan.source["url"], max_bytes)
            if base is None:
                redirects = 5 if isinstance(plan.recipe.source, CatalogSource) else 0
                cache_base(plan.source["url"], source, cached, expected, max_bytes,
                           plan.source.get("download_bytes"), log, redirects=redirects)
                base = cached
            else:
                report("Using verified cached source image")
            report("Copying base image into the build workspace")
            shutil.copyfile(base, source)
    if source.is_symlink():
        raise ValueError("Source changed to a symlink during acquisition")
    report("Checking the staged source image")
    digest = sha256(source)
    if expected and digest != expected:
        raise ValueError("Source SHA-256 mismatch. Verify the approved source and digest.")
    if plan.source["kind"] == "iso":
        check_optical_media(source)
        plan.source.update(format="iso", sha256=digest)
        return source, original
    expected_format = plan.source.get("format")
    if plan.recipe.resolved:
        expected_format = plan.recipe.resolved.source_format
    info = check_disk(disk_info(source), expected_format)
    plan.source.update(format=info["format"], sha256=digest)
    if info["virtual-size"] > plan.recipe.build.disk_size_gib * GIB:
        raise ValueError("Requested disk size would shrink the source. Increase disk_size_gib.")
    return source, original


def prepare_inputs(root, plan, scratch):
    inputs = directory(scratch / "inputs")
    (inputs / "packages").write_text("\n".join(plan.packages) + "\n")
    if plan.recipe.customization.update_os:
        (inputs / "update").touch()
    if plan.recipe.customization.local_packages_on_demand:
        (inputs / "on-demand").touch()
    if plan.recipe.customization.package_mode != "auto":
        (inputs / "package-mode").write_text(f"{plan.recipe.customization.package_mode}\n")
    suffix = "rpm" if plan.recipe.adapter in RPM_DISTROS else "deb"
    for index, package in enumerate(plan.local_packages):
        staged = inputs / f"package-{index}.{suffix}"
        shutil.copyfile(root / package.path, staged, follow_symlinks=False)
        if staged.is_symlink():
            raise ValueError(f"Local package changed to a symlink: {package.path}")
        digest = sha256(staged)
        if package.sha256 and package.sha256 != digest:
            raise ValueError(f"Local package checksum changed: {package.path}")
        package.sha256 = digest
    return inputs


def template_directory(root, adapter, kind):
    templates = root / TEMPLATES_DIR
    if adapter in WINDOWS_RELEASES:
        return templates / "windows" / "iso"
    return templates / "linux" / kind


def packer_image(root, plan, work, scratch, source, guest_vars, log, inventory, firmware, *, slot=None):
    template = template_directory(root, plan.recipe.adapter, plan.source["kind"])
    output = plan.recipe.output
    packer_format = output.disk_format if output.disk_format in {"raw", "qcow2"} else "qcow2"
    variables = {
        "source_image": str(source), "source_sha256": plan.source["sha256"],
        "work_dir": str(work), "firmware": firmware, **guest_vars,
        "output_format": packer_format, **plan.recipe.build.model_dump(),
        **packer_ports(slot),
    }
    var_file = scratch / "build.pkrvars.json"
    write_json(var_file, variables)
    if plan.recipe.adapter not in WINDOWS_RELEASES:
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "image-factory",
                        "-f", work / "build_key"], check=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PACKER_LOG", "PKR_VAR_"))}
    # Linux plugin sockets need a short path even in deeply nested checkouts.
    scratch_fd = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd_path = Path(f"/proc/{os.getpid()}/fd/{scratch_fd}")
        env.update(CHECKPOINT_DISABLE="1", TMPDIR=str(fd_path if fd_path.is_dir() else scratch),
                   PACKER_CACHE_DIR=str(directory(scratch / "packer-cache")))
        with file_lock(directory(root / TEMP_DIR) / "packer-init.lock"):
            stream(["packer", "init", str(template)], log, env=env, cwd=scratch)
        for command in ("validate", "build"):
            color = ["-color=false"] if command == "build" else []
            stream(["packer", command, *color, f"-var-file={var_file}", str(template)],
                   log, env=env, cwd=scratch, inventory=inventory, secret=guest_vars.get("winrm_password"))
    finally:
        os.close(scratch_fd)
    manifest = json.loads((work / "packer-manifest.json").read_text())
    files = [Path(entry["name"]).resolve() for build in manifest["builds"] for entry in build["files"]]
    disk = work / "disk" / f"image.{packer_format}"
    if files != [disk] or disk.is_symlink() or not disk.is_file():
        raise ValueError("Packer manifest did not identify the expected standalone image")
    if not inventory:
        raise ValueError("Provisioning did not record the verified guest packages")
    extension = output.format if output.disk_format == packer_format else packer_format
    image = work / f"image.{extension}"
    disk.rename(image)
    shutil.rmtree(work / "disk")
    return image


def export_disk(image, disk_format, size, log, *, reserve=GIB, reserved=0):
    check_disk(disk_info(image), "qcow2", size)
    mapping = json.loads(subprocess.check_output(["qemu-img", "map", "--output=json", "-f", "qcow2", image]))
    # Round each written range up to the target allocation unit.
    unit = 1024**2 if disk_format == "vdi" else 64 * 1024
    allocated = 0
    for span in mapping:
        if not span["zero"]:
            first_block = span["start"] // unit
            end_block = (span["start"] + span["length"] + unit - 1) // unit
            allocated += (end_block - first_block) * unit
    check_free_space(image.parent, min(allocated, size) + reserve, reserved=reserved)
    converted = image.with_suffix(f".{disk_format}")
    options = ["-o", "subformat=monolithicSparse"] if disk_format == "vmdk" else []
    stream(["qemu-img", "convert", "-f", "qcow2", "-O", disk_format, *options, str(image), str(converted)], log)
    stream(["qemu-img", "compare", "-q", "-f", "qcow2", "-F", disk_format, str(image), str(converted)], log)
    image.unlink()
    return converted


def verify_artifact(root, image, disk_format, size, *, installed, scratch, firmware,
                    boot_test=True, expected_digest=None, windows=None, adapter=None, architecture="amd64",
                    accelerator="kvm", work_root=None, lease_id=None, slot=None):
    options = {}
    if windows is not None:
        reserved_fn = (lambda: other_reserved_disk(work_root, exclude=lease_id)) if work_root else (lambda: 0)
        check_free_space(scratch, WINDOWS_OVERLAY_MIN + WINDOWS_DISK_RESERVE, reserved=reserved_fn())
        options = {
            "boot_guest": partial(boot_windows, template=template_directory(root, WINDOWS, "iso"),
                                  settings=windows, disk_reserve=WINDOWS_DISK_RESERVE,
                                  overlay_min=WINDOWS_OVERLAY_MIN, accelerator=accelerator,
                                  reserved_disk=reserved_fn),
            "identity_fields": ("instance_id", "hostname", "machine_sid"),
        }
    elif adapter:
        canonical = normalize_adapter(adapter)
        family = "dnf" if canonical in RPM_DISTROS else "apt"
        options["boot_guest"] = partial(boot, family=family, architecture=architecture,
                                        accelerator=accelerator, slot=slot)
    return validate(image, disk_format, size, boot_test=boot_test, scratch=scratch,
                    firmware=firmware, expected_digest=expected_digest,
                    packages=[f"{key}={value}" for key, value in installed.items()], **options)


def run_build(root, plan):
    report("Checking the build host")
    architecture = plan.source.get("architecture", "amd64")
    host = doctor(architecture) if architecture == "arm64" else doctor()
    accelerator = host.get("accelerator", "kvm")
    if accelerator == "tcg":
        report(f"Using QEMU software emulation (TCG) for {architecture}")
    recipe = plan.recipe
    disk_format = recipe.output.disk_format
    disk_size = recipe.build.disk_size_gib * GIB
    firmware = host["tools"]["firmware"]["path"]
    template = template_directory(root, recipe.adapter, plan.source["kind"])
    windows = None
    if recipe.windows:
        windows = {"edition": recipe.windows.edition, "cpus": recipe.build.cpus,
                   "memory_mb": recipe.build.memory_mb, "build_number": WINDOWS_RELEASES[recipe.adapter][0],
                   "disk_bus": recipe.windows.disk_bus, "balloon": recipe.windows.balloon,
                   "firmware": recipe.windows.firmware, "secure_boot": recipe.windows.secure_boot,
                   "disk_size_gib": recipe.build.disk_size_gib, "guest_checks": True}
        if recipe.windows.firmware == "uefi":
            windows.update(windows_ovmf(recipe.windows.secure_boot))
            for key in ("efi_firmware_code", "efi_firmware_vars"):
                host["tools"][key] = {"path": windows[key], "sha256": sha256(Path(windows[key]))}
        if recipe.windows.updates:
            windows["updates"] = recipe.windows.updates.model_dump(include={"os_revision", "dotnet_package"})
    if any(character in str(root) for character in ",\r\n"):
        raise ValueError("Project path must not contain commas or line breaks")
    output = directory(root / ARTIFACT_DIR)
    records = directory(output / ".records")
    work_root = directory(root / TEMP_DIR)
    if any(path.stat().st_dev != work_root.stat().st_dev for path in (output, records)):
        raise ValueError(f"{TEMP_DIR}/ and {ARTIFACT_DIR}/ must share a filesystem")
    required_disk = windows_build_space(root, plan) if windows else (recipe.build.disk_size_gib * 3 + 2) * GIB
    build_id = uuid.uuid4().hex
    work = work_root / build_id

    def admit(leases):
        resources(work_root, recipe.build.cpus, recipe.build.memory_mb,
                  recipe.build.disk_size_gib, required_disk_bytes=required_disk, leases=leases)

    with cancellation(), reserve_lease(
        root, work, lease_id=build_id, cpus=recipe.build.cpus,
        memory_mb=recipe.build.memory_mb, disk_bytes=required_disk, admit=admit,
    ) as lease:
        slot = lease["slot"]
        work.mkdir(mode=0o700)
        started = timestamp()
        status = {"build_id": build_id, "started_at": started}

        def update(stage, **details):
            write_json(work / "status.json", {**status, "status": stage,
                                             "updated_at": timestamp(), **details})

        update("planned")
        try:
            with tempfile.TemporaryDirectory(dir=work) as temporary, (work / "build.log").open("w") as log:
                scratch = Path(temporary)
                update("building")
                report(f"Preparing build for {recipe.name} {recipe.version}")
                source, original = acquire(root, plan, scratch, log)
                report("Preparing guest configuration and packages")
                if windows:
                    guest_vars = prepare_windows(root, template, scratch, plan)
                    guest_vars.update(accelerator=accelerator,
                                      cpu_model=windows_cpu(accelerator, windows["build_number"]))
                    if windows["firmware"] == "uefi":
                        guest_vars.update(firmware="", secure_boot=windows["secure_boot"],
                                          efi_firmware_code=windows["efi_firmware_code"],
                                          efi_firmware_vars=windows["efi_firmware_vars"])
                else:
                    rpm = recipe.adapter in RPM_DISTROS
                    family = "dnf" if rpm else "apt"
                    guest_vars = {
                        "inputs_dir": str(prepare_inputs(root, plan, scratch)),
                        "guest_family": family,
                        "architecture": architecture,
                        "accelerator": accelerator,
                    }
                    if plan.source["kind"] == "iso":
                        installer = linux_installer(recipe.adapter)
                        install_repository = plan.source.get("install_repository", "")
                        validate_iso_installer(source, installer)
                        guest_vars.update(
                            installer=installer,
                            install_repository=install_repository,
                            bios_bootloader=detect_iso_bios_bootloader(source),
                        )
                        if installer == "kickstart":
                            if not install_repository and not iso_has_install_repository(source):
                                raise ValueError(
                                    "Kickstart ISO has no embedded package repository (looks like a boot/netinstall ISO). "
                                    "Use a minimal/DVD ISO or specify --install-repository (source.install_repository)."
                                )
                        elif installer == "autoinstall":
                            guest_vars["autoinstall_minimal_source"] = iso_has_minimal_autoinstall_source(source)
                    else:
                        guest_vars["package_manager"] = family
                recipe.source.sha256 = plan.source["sha256"]
                if isinstance(recipe.source, LocalSource):
                    recipe.source.path = plan.source["path"]
                recipe.customization.local_packages = plan.local_packages
                recipe.resolved = Resolution(
                    source_format=plan.source["format"], source_sha256=plan.source["sha256"],
                    architecture=architecture, firmware=plan.source.get("firmware", "bios"),
                    components=plan.components, packages=plan.packages,
                )
                (work / "recipe.yaml").write_text(yaml.safe_dump(
                    recipe.model_dump(exclude_none=True, mode="json"), sort_keys=False))
                inventory = {}
                try:
                    with heartbeat("Starting Packer · build logs follow",
                                   lambda elapsed: f"Packer is running · {elapsed:.0f}s elapsed", interval=30):
                        image = packer_image(root, plan, work, scratch, source, guest_vars, log, inventory,
                                             firmware, slot=slot)
                finally:
                    for file in ("build_key", "build_key.pub"):
                        (work / file).unlink(missing_ok=True)
                if original and sha256(original) != plan.source["sha256"]:
                    raise ValueError("Original local source changed during the build")
            if disk_format in {"vdi", "vmdk"}:
                update("converting")
                report(f"Exporting and comparing {disk_format.upper()} disk")
                with (work / "build.log").open("a") as log:
                    reserve = WINDOWS_DISK_RESERVE if windows else GIB
                    reserved = other_reserved_disk(work_root, exclude=build_id)
                    image = export_disk(image, disk_format, disk_size, log, reserve=reserve, reserved=reserved)
            update("validating")
            result = verify_artifact(
                root, image, disk_format, disk_size,
                boot_test=recipe.validation.boot_test, installed=inventory,
                scratch=work, firmware=firmware, windows=windows, adapter=recipe.adapter, architecture=architecture,
                accelerator=accelerator, work_root=work_root, lease_id=build_id, slot=slot,
            )
            template_files = [file for file in sorted(template.rglob("*")) if file.is_file()]
            template_base = template.parent
            if plan.source["kind"] == "iso" and not windows:
                disk_template = template_directory(root, recipe.adapter, "disk")
                template_base = disk_template.parent
                template_files.extend(disk_template / file for file in (
                    "provision.sh", "provision-rpm.sh", "finalize.sh", "user-data.pkrtpl", "defaults/packages",
                ))
            template_digests = {str(file.relative_to(template_base)): sha256(file)
                                for file in template_files}
            recipe_digest = sha256(work / "recipe.yaml")
            image_size = image.stat().st_size
            with file_lock(work_root / "publish.lock"):
                finished = timestamp()
                destination = output / artifact_name(recipe, finished, architecture=architecture)
                if any(path.exists() or path.is_symlink() for path in (destination, records / destination.name)):
                    destination = destination.with_stem(f"{destination.stem}-{build_id[:8]}")
                write_json(work / "manifest.json", {
                    "schema_version": 1, "build_id": build_id, "started_at": started,
                    "finished_at": finished, "host": host,
                    "disk_model": windows["disk_bus"] if windows else "virtio",
                    "nic_model": "virtio-net", "recipe_sha256": recipe_digest,
                    "template_files": template_digests,
                    "source": plan.source, "components": plan.components, "installed_packages": inventory,
                    **({"windows": windows} if windows else {}),
                    "validation": result["status"],
                    "artifact": {"path": destination.name, "format": disk_format,
                                 "size_bytes": image_size,
                                 "virtual_size": disk_size,
                                 "sha256": result["sha256"]},
                })
                write_json(work / "validation.json", result)
                (work / "checksum.sha256").write_text(f"{result['sha256']}  {destination.name}\n")
                report("Saving the image and build records")
                update("succeeded" if result["status"] == "passed" else "unvalidated")
                publish_image(work, image, destination)
        except (Exception, KeyboardInterrupt) as error:
            if work.exists():
                for suffix in DISK_SUFFIXES:
                    (work / f"image{suffix}").unlink(missing_ok=True)
                if (work / "disk").exists():
                    shutil.rmtree(work / "disk")
                stage = "cancelled" if isinstance(error, KeyboardInterrupt) else "failed"
                reason = str(error) or "Build interrupted"
                write_json(work / "validation.json", {"status": stage, "reason": reason})
                update(stage, error=reason)
                print(f"Build records: {work}", flush=True)
            raise
    return destination, result
