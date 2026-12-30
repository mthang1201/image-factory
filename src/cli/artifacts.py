"""Workspace ownership, build locking, and artifact records."""

from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timezone
import fcntl
from itertools import count
import json
import os
from pathlib import Path

from .config import ARTIFACT_DIR, DISK_FORMATS, LEGACY_ARTIFACT_DIR, TEMP_DIR


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value):
    pending = path.with_name(f".{path.name}.tmp")
    pending.write_text(json.dumps(value, indent=2) + "\n")
    pending.replace(path)


def directory(path):
    if path.resolve() != path:
        raise ValueError(f"Workspace directory must not use symlinks: {path}")
    path.mkdir(exist_ok=True, parents=True, mode=0o700)
    return path


@contextmanager
def lock(root, *, shared=False):
    current = directory(root / TEMP_DIR) / "build.lock"
    previous = root / "work" / "build.lock"
    operation = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    with ExitStack() as stack:
        for path, mode in ((current, "a"), (previous, "r")):
            if path.resolve() != path:
                raise ValueError(f"Lock must not use a symlink: {path}")
            try:
                handle = stack.enter_context(path.open(mode))
            except FileNotFoundError:
                if path == previous:
                    continue
                raise
            try:
                fcntl.flock(handle, operation)
            except BlockingIOError:
                raise ValueError("Another Image Factory run holds the workspace lock") from None
        yield


@contextmanager
def file_lock(path):
    directory(path.parent)
    if path.exists() and path.resolve() != path:
        raise ValueError(f"Lock must not use a symlink: {path}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def active_leases(work_root, *, exclude=None, cleanup=False):
    leases_dir = work_root / ".leases"
    if not leases_dir.is_dir():
        return []
    if leases_dir.resolve() != leases_dir:
        raise ValueError(f"Workspace directory must not use symlinks: {leases_dir}")
    leases = []
    for entry in sorted(leases_dir.glob("*.json")):
        if entry.stem == exclude:
            continue
        try:
            fd = os.open(entry, os.O_RDWR | os.O_NOFOLLOW)
        except PermissionError:
            try:
                fd = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError:
                continue
        except FileNotFoundError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                with suppress(FileNotFoundError, json.JSONDecodeError, OSError):
                    data = json.loads(entry.read_text())
                    if isinstance(data, dict) and data.get("id") != exclude:
                        leases.append(data)
            else:
                if cleanup:
                    with suppress(FileNotFoundError):
                        entry.unlink()
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return leases


@contextmanager
def reserve_lease(root, work_dir, *, lease_id, cpus, memory_mb, disk_bytes, admit=None):
    work_root = directory(root / TEMP_DIR)
    leases_dir = directory(work_root / ".leases")
    lease_path = leases_dir / f"{lease_id}.json"
    with lock(root, shared=True):
        with file_lock(work_root / "scheduler.lock"):
            leases = active_leases(work_root, exclude=lease_id, cleanup=True)
            if admit is not None:
                admit(leases)
            used_slots = {item.get("slot") for item in leases}
            slot = next(index for index in count() if index not in used_slots)
            record = {
                "id": lease_id,
                "pid": os.getpid(),
                "slot": slot,
                "cpus": cpus,
                "memory_mb": memory_mb,
                "disk_bytes": disk_bytes,
                "work_dir": str(work_dir),
                "started_at": timestamp(),
            }
            fd = os.open(lease_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            handle = os.fdopen(fd, "w")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                handle.write(json.dumps(record, indent=2) + "\n")
                handle.flush()
            except BaseException:
                with suppress(FileNotFoundError):
                    lease_path.unlink()
                handle.close()
                raise
        try:
            yield record
        finally:
            with suppress(FileNotFoundError):
                lease_path.unlink()
            handle.close()


def artifact_name(recipe, finished=None, *, architecture="amd64"):
    date = datetime.fromisoformat(finished).strftime("%Y%m%dT%H%M%SZ") if finished else "<UTC-build-time>"
    name = recipe.name
    if name != recipe.adapter and not name.startswith(f"{recipe.adapter}-"):
        name = f"{recipe.adapter}-{name}"
    if architecture == "arm64":
        name = f"{name}-arm64"
    return f"{name}-v{recipe.version}-{date}.{recipe.output.format}"


def is_flat_artifact(path):
    return (path.parent.parts[-2:] == Path(LEGACY_ARTIFACT_DIR).parts
            or (path.parent.name == ARTIFACT_DIR and (path.parent / ".records" / path.name).is_dir()))


def record_directory(path):
    if is_flat_artifact(path):
        records = path.parent / ".records" / path.name
    else:
        records = path if path.is_dir() else path.parent
    if not records.is_dir() or records.resolve() != records:
        raise ValueError(f"Build records not found for {path}")
    return records


def publish_image(work, image, destination):
    records = directory(destination.parent / ".records") / destination.name
    staged_image = records / image.relative_to(work)
    if any(path.exists() or path.is_symlink() for path in (destination, records)):
        raise FileExistsError(f"Image already exists: {destination}")
    try:
        work.rename(records)
        # Publish the disk last so readers can only find it once its records exist.
        staged_image.rename(destination)
    except (OSError, KeyboardInterrupt):
        if records.exists() and not destination.exists():
            records.rename(work)
        raise


def released_image(path, *, require_validated=False):
    records = record_directory(path)
    manifest = json.loads((records / "manifest.json").read_text())
    status = json.loads((records / "status.json").read_text())
    if status["status"] not in {"succeeded", "unvalidated"}:
        raise ValueError("Output is incomplete")
    if require_validated and (status["status"] != "succeeded" or manifest["validation"] != "passed"):
        raise ValueError("Previous sources must be validated outputs")
    artifact = manifest["artifact"]
    disk_format = artifact["format"]
    filename = artifact["path"]
    suffixes = (".raw", ".img") if disk_format == "raw" else (f".{disk_format}",)
    if is_flat_artifact(path):
        image = path
        valid_names = (image.name,)
    else:
        image = records / filename
        valid_names = tuple(f"image{suffix}" for suffix in suffixes)
    if disk_format not in DISK_FORMATS or filename not in valid_names or image.suffix not in suffixes:
        raise ValueError("Invalid artifact path in manifest")
    if (not path.is_dir() and image != path) or image.resolve() != image or not image.is_file():
        raise ValueError("Invalid artifact path in manifest")
    return manifest, image


def output_path(root, reference):
    path = root / Path(reference)
    legacy_flat = path.parent == root / LEGACY_ARTIFACT_DIR and path.is_file()
    if (not legacy_flat and not path.is_relative_to(root / ARTIFACT_DIR)) or path.resolve(strict=True) != path:
        raise ValueError(f"Choose a completed image under {ARTIFACT_DIR}/")
    return path
