"""Read-only workspace inspection, recipe building, and dry-run planning for the web UI."""

from contextlib import suppress
from datetime import datetime, timezone
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import threading
from urllib.parse import urlsplit

import yaml

from cli.artifacts import (
    active_leases,
    artifact_name,
    output_path,
    record_directory,
    released_image,
)
from cli.config import (
    ARTIFACT_DIR,
    COMPONENTS_DIR,
    DISK_SUFFIXES,
    HOST_PACKAGES_DIR,
    LEGACY_ARTIFACT_DIR,
    LINUX_IMAGE_DIR,
    MANDATORY,
    PACKAGES_DIR,
    RPM_DISTROS,
    TEMP_DIR,
    WINDOWS_COMPONENTS,
    WINDOWS_IMAGE_DIR,
    WINDOWS_RELEASES,
    Component,
    Recipe,
    UniqueLoader,
    catalog,
    input_path,
    load_yaml,
    local_source_path,
    normalize_adapter,
    presets,
    resolve,
)
from cli.discovery import discover, local_images, previous_images
from cli.engine import catalog_download_path, doctor, original_download_path
from cli.saved_software import SavedSoftware, load_preset, preset_names, save_preset
from cli.validation import sha256


ITEM_ID_RE = re.compile(r"^(job|run|out):([A-Za-z0-9][A-Za-z0-9._-]{0,180})$")
BUILD_ID_RE = re.compile(r"^[a-f0-9]{12,64}$|^(?:job|val)-[a-f0-9]{12,64}$")
ALLOWED_LOG_TABS = ("build.log", "installer.log", "launcher.log")
HIDDEN_BASE_OS_ADAPTERS = frozenset({"windows-server-2012", "windows-server-2012-r2"})
GIB = 1024**3

_SHA_CACHE_LOCK = threading.Lock()
_SHA_CACHE: dict[tuple[str, int, int], str] = {}

ADAPTER_LABELS = {
    "ubuntu-autoinstall": "Ubuntu (autoinstall)",
    "debian-preseed": "Debian (preseed)",
    "rhel-kickstart": "RHEL / Rocky / Alma / CentOS",
    "windows-server-2012": "Windows Server 2012",
    "windows-server-2012-r2": "Windows Server 2012 R2",
    "windows-server-2016": "Windows Server 2016",
    "windows-server-2019": "Windows Server 2019",
    "windows-server-2022": "Windows Server 2022",
    "windows-server-2025": "Windows Server 2025",
}


def cached_sha256(path: Path) -> str:
    """Compute SHA-256 with a small (path, mtime_ns, size) cache to avoid re-hashing unchanged ISOs."""
    stat = path.stat()
    key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    with _SHA_CACHE_LOCK:
        hit = _SHA_CACHE.get(key)
    if hit is not None:
        return hit
    digest = sha256(path)
    with _SHA_CACHE_LOCK:
        if len(_SHA_CACHE) > 64:
            _SHA_CACHE.clear()
        _SHA_CACHE[key] = digest
    return digest


def fmt_bytes(value: int | None) -> str:
    if not value:
        return "—"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    num = float(value)
    idx = 0
    while num >= 1024 and idx < len(units) - 1:
        num /= 1024
        idx += 1
    return f"{num:.1f} {units[idx]}" if num >= 10 else f"{num:.2f} {units[idx]}"


def parse_timestamp(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def format_relative_time(value: str | None) -> str:
    ts = parse_timestamp(value)
    if not ts:
        return ""
    delta = max(0, int(datetime.now(timezone.utc).timestamp() - ts))
    if delta < 60:
        return "Just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    days = delta // 86400
    if days == 1:
        return "Yesterday"
    return f"{days}d ago"


def format_elapsed_time(value: str | None) -> str:
    ts = parse_timestamp(value)
    if not ts:
        return ""
    delta = max(0, int(datetime.now(timezone.utc).timestamp() - ts))
    if delta < 60:
        return f"{delta}s"
    if delta < 3600:
        mins, secs = divmod(delta, 60)
        return f"{mins}m {secs:02d}s"
    hours, rem = divmod(delta, 3600)
    return f"{hours}h {rem // 60:02d}m"


def host_status(project: Path) -> dict:
    """Inspect build host readiness and active lease usage without failing on dev hosts."""
    free_gib = 0
    with suppress(OSError):
        free_gib = int(shutil.disk_usage(project).free // GIB)

    leases = []
    work_root = project / TEMP_DIR
    if work_root.is_dir():
        with suppress(ValueError, OSError):
            leases = active_leases(work_root)

    used_cpus = sum(int(item.get("cpus", 0)) for item in leases)
    used_ram_mb = sum(int(item.get("memory_mb", 0)) for item in leases)

    try:
        info = doctor("amd64")
        accel = str(info.get("accelerator", "kvm")).upper()
        return {
            "ready": True,
            "accelerator": accel.lower(),
            "label": f"{accel} Ready",
            "reason": None,
            "free_gib": free_gib,
            "active_leases": len(leases),
            "used_cpus": used_cpus,
            "used_ram_mb": used_ram_mb,
            "packer": info.get("tools", {}).get("packer"),
        }
    except (ValueError, OSError, RuntimeError) as error:
        return {
            "ready": False,
            "accelerator": None,
            "label": "Dev / Read-Only",
            "reason": str(error),
            "free_gib": free_gib,
            "active_leases": len(leases),
            "used_cpus": used_cpus,
            "used_ram_mb": used_ram_mb,
            "packer": None,
        }


def _infer_local_linux_adapter(name: str) -> str:
    low = name.lower()
    if any(k in low for k in ("centos", "rocky", "almalinux", "alma-", "rhel", "fedora")):
        return "rhel-kickstart"
    if any(k in low for k in ("debian", "ubuntu-16", "ubuntu-18", "ubuntu-20")):
        return "debian-preseed"
    return "ubuntu-autoinstall"


def _infer_local_windows_adapter(name: str) -> str:
    low = name.lower()
    for year, adapter in (
        ("2025", "windows-server-2025"),
        ("2022", "windows-server-2022"),
        ("2019", "windows-server-2019"),
        ("2016", "windows-server-2016"),
        ("2012-r2", "windows-server-2012-r2"),
        ("2012r2", "windows-server-2012-r2"),
        ("2012", "windows-server-2012"),
    ):
        if year in low:
            return adapter
    return "windows-server-2022"


def _is_windows_helper_media(path: Path) -> bool:
    low = path.name.lower()
    return "virtio" in low or "cloudbase" in low or low.endswith(".msi")


def _clean_os_title(identifier: str, entry) -> str:
    title = (entry.title or identifier).strip()
    title = title.replace(" Standard Evaluation", " Eval")
    title = title.replace(" Installer ISO", "")
    title = title.replace(" Cloud Image", "")
    title = title.replace(" Minimal Installer", "")
    title = title.replace(" Installer", "")
    return title


def _os_subtitle(kind: str, arch: str, *, local: bool = False) -> str:
    if local:
        return f"Local {'ISO' if kind == 'iso' else 'Disk'} · {arch}"
    return f"{'Installer ISO' if kind == 'iso' else 'Cloud Disk'} · {arch}"


def _regular_nonempty(path: Path) -> bool:
    try:
        return path.is_file() and not path.is_symlink() and path.resolve() == path and path.stat().st_size > 0
    except OSError:
        return False


def list_base_images(project: Path) -> list[dict]:
    """Return catalog base images reconciled against actual files in inputs/images/."""
    reviewed = catalog(project)
    discovered = list(local_images(project))
    by_rel: dict[str, Path] = {}
    for path in discovered:
        with suppress(ValueError):
            by_rel[path.relative_to(project).as_posix()] = path

    matched_rels: set[str] = set()
    items: list[dict] = []

    for identifier, entry in sorted(reviewed.images.items()):
        if entry.adapter in HIDDEN_BASE_OS_ADAPTERS:
            continue
        family = "windows" if entry.adapter in WINDOWS_RELEASES else "linux"
        expected = catalog_download_path(project, identifier, entry.adapter, entry.kind, entry.url)
        url_name = PurePosixPath(urlsplit(entry.url).path).name
        folder = project / (WINDOWS_IMAGE_DIR if family == "windows" else LINUX_IMAGE_DIR)
        alt_by_name = folder / url_name if url_name else None

        found_path: Path | None = None
        for candidate in (expected, alt_by_name):
            if candidate is not None and _regular_nonempty(candidate):
                found_path = candidate
                break

        installed_rel = None
        size_bytes = entry.download_bytes
        if found_path is not None:
            with suppress(ValueError):
                installed_rel = found_path.relative_to(project).as_posix()
                matched_rels.add(installed_rel)
                size_bytes = found_path.stat().st_size

        items.append({
            "id": identifier,
            "title": _clean_os_title(identifier, entry),
            "subtitle": _os_subtitle(entry.kind, entry.architecture),
            "family": family,
            "adapter": entry.adapter,
            "kind": entry.kind,
            "arch": entry.architecture,
            "bytes": size_bytes,
            "size_label": fmt_bytes(size_bytes),
            "installed": installed_rel is not None,
            "installed_path": installed_rel,
            "discovered_local": False,
            "preview": bool(entry.preview),
        })

    # Surface non-catalog local OS images placed manually in inputs/images/linux|windows/
    for rel, path in sorted(by_rel.items()):
        if rel in matched_rels:
            continue
        is_windows = rel.startswith(f"{WINDOWS_IMAGE_DIR}/")
        is_linux = rel.startswith(f"{LINUX_IMAGE_DIR}/")
        if not (is_windows or is_linux):
            continue
        if is_windows and _is_windows_helper_media(path):
            continue
        suffix = path.suffix.lower()
        kind = "iso" if suffix == ".iso" else "disk"
        adapter = _infer_local_windows_adapter(path.name) if is_windows else _infer_local_linux_adapter(path.name)
        if adapter in HIDDEN_BASE_OS_ADAPTERS:
            continue
        arch = "arm64" if ("arm64" in path.name.lower() or "aarch64" in path.name.lower()) else "amd64"
        size_bytes = path.stat().st_size
        slug_id = "local-" + re.sub(r"[^a-z0-9.-]+", "-", path.name.lower()).strip("-.")[:48]
        items.append({
            "id": slug_id,
            "title": path.name,
            "subtitle": _os_subtitle(kind, arch, local=True),
            "family": "windows" if is_windows else "linux",
            "adapter": adapter,
            "kind": kind,
            "arch": arch,
            "bytes": size_bytes,
            "size_label": fmt_bytes(size_bytes),
            "installed": True,
            "installed_path": rel,
            "discovered_local": True,
            "preview": False,
        })

    items.sort(key=lambda x: (not x["installed"], x["preview"], not x["discovered_local"], x["title"].lower()))
    return items


def list_local_files(project: Path) -> list[dict]:
    """List local media and guest packages present in the workspace."""
    groups: list[dict] = []
    specs = (
        ("Linux Base Media", LINUX_IMAGE_DIR, (*DISK_SUFFIXES, ".iso"), None),
        ("Windows Media & Drivers", WINDOWS_IMAGE_DIR, (*DISK_SUFFIXES, ".iso", ".msi", ".msu"), None),
        ("Guest Local Packages", f"{PACKAGES_DIR}/guest", (".deb", ".rpm", ".msi"), HOST_PACKAGES_DIR),
    )
    for label, folder, suffixes, exclude in specs:
        found = discover(project, folder, suffixes, exclude=exclude)
        for path in found:
            with suppress(OSError, ValueError):
                stat = path.stat()
                groups.append({
                    "group": label,
                    "path": path.relative_to(project).as_posix(),
                    "name": path.name,
                    "size": fmt_bytes(stat.st_size),
                    "bytes": stat.st_size,
                    "format": path.suffix.lstrip(".").upper(),
                })
    return groups


def detect_windows_media(project: Path) -> dict:
    """Detect VirtIO driver ISOs and Cloudbase-Init MSIs present in inputs/images/windows/."""
    isos = discover(project, WINDOWS_IMAGE_DIR, (".iso",))
    msis = discover(project, WINDOWS_IMAGE_DIR, (".msi",))
    virtio = [p.relative_to(project).as_posix() for p in isos if "virtio" in p.name.lower()]
    cloudbase = [p.relative_to(project).as_posix() for p in msis if "cloudbase" in p.name.lower()]
    guest_agents = [p.relative_to(project).as_posix() for p in msis if "agent" in p.name.lower() or "qemu-ga" in p.name.lower()]
    return {
        "ready": bool(virtio and cloudbase),
        "virtio_isos": virtio,
        "cloudbase_msis": cloudbase,
        "guest_agent_msis": guest_agents,
        "default_virtio": virtio[0] if virtio else "",
        "default_cloudbase": cloudbase[0] if cloudbase else "",
    }


def list_components(project: Path) -> list[dict]:
    """Return optional Linux components from src/components/linux/."""
    comps = presets(project / COMPONENTS_DIR / "linux", Component)
    result = []
    for key, comp in sorted(comps.items()):
        if key in MANDATORY:
            continue
        result.append({
            "id": comp.id,
            "title": comp.title or comp.id,
            "desc": comp.description or ", ".join(comp.packages[:4]),
            "adapters": list(comp.supported_adapters),
            "packages": list(comp.packages),
            "rpm_packages": list(comp.rpm_packages) if comp.rpm_packages is not None else None,
        })
    return result


def list_all_presets(project: Path) -> dict[str, dict[str, dict]]:
    """Return saved software presets keyed by adapter -> name -> selection."""
    out: dict[str, dict[str, dict]] = {}
    for adapter in ("ubuntu-autoinstall", "debian-preseed", "rhel-kickstart"):
        adapter_map: dict[str, dict] = {}
        for name in preset_names(project, adapter):
            with suppress(ValueError, OSError, yaml.YAMLError):
                saved = load_preset(project, adapter, name)
                adapter_map[name] = saved.model_dump()
        out[adapter] = adapter_map
    return out


def save_ui_preset(project: Path, adapter: str, name: str, payload: dict) -> dict:
    """Persist a software preset using the shared CLI preset store."""
    if adapter not in ("ubuntu-autoinstall", "debian-preseed", "rhel-kickstart"):
        raise ValueError("Unsupported Linux adapter for software presets.")
    raw_packages = payload.get("packages", [])
    if isinstance(raw_packages, str):
        raw_packages = [p for p in re.split(r"[\s,]+", raw_packages.strip()) if p]
    software = SavedSoftware.model_validate({
        "components": list(payload.get("components", [])),
        "packages": raw_packages,
        "local_packages": list(payload.get("local_packages", [])),
        "package_mode": payload.get("package_mode", "auto"),
        "update_os": bool(payload.get("update_os", False)),
    })
    save_preset(project, adapter, name.strip(), software)
    return {"adapter": adapter, "name": name.strip(), "preset": software.model_dump()}


def _read_json_safe(path: Path) -> dict | None:
    try:
        if path.is_file() and not path.is_symlink():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _read_text_tail(path: Path, max_bytes: int = 128_000) -> str:
    try:
        if not path.is_file() or path.is_symlink():
            return ""
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _stage_to_step(stage: str | None) -> int:
    mapping = {
        "planned": 1,
        "starting": 1,
        "building": 2,
        "converting": 2,
        "validating": 3,
        "succeeded": 4,
        "unvalidated": 4,
        "failed": 2,
        "cancelled": 2,
    }
    return mapping.get((stage or "").lower(), 1)


def _stage_progress(stage: str | None) -> tuple[str, int]:
    mapping = {
        "planned": ("Preparing source media & build workspace", 15),
        "starting": ("Preparing source media & build workspace", 20),
        "building": ("Installing OS & provisioning packages", 50),
        "converting": ("Compacting & converting disk image", 70),
        "validating": ("Validating fresh-boot guest clones", 86),
    }
    return mapping.get((stage or "").lower(), ("Running VM build pipeline", 35))


def _extract_log_tail(paths: list[Path | None], max_lines: int = 4) -> list[str]:
    for candidate in paths:
        if candidate is None:
            continue
        raw = _read_text_tail(candidate, max_bytes=4096)
        if not raw.strip():
            continue
        lines = []
        for ln in raw.splitlines():
            cleaned = ANSI_RE.sub("", ln).strip()
            if cleaned:
                lines.append(cleaned[:160] + ("…" if len(cleaned) > 160 else ""))
        if lines:
            return lines[-max_lines:]
    return []


def _output_item_from_path(project: Path, path: Path) -> dict | None:
    try:
        manifest, image = released_image(path, require_validated=False)
        records = record_directory(image)
        status_doc = _read_json_safe(records / "status.json") or {}
        recipe_path = records / "recipe.yaml"
        recipe_data = {}
        if recipe_path.is_file() and not recipe_path.is_symlink():
            with suppress(Exception):
                recipe_data = load_yaml(recipe_path) or {}
        artifact = manifest.get("artifact", {})
        source = manifest.get("source", {})
        adapter = normalize_adapter(source.get("adapter", "ubuntu-autoinstall"))
        family = "windows" if adapter in WINDOWS_RELEASES else "linux"
        validation = manifest.get("validation", "unvalidated")
        is_ready = status_doc.get("status") == "succeeded" and validation == "passed"
        finished_at = manifest.get("finished_at") or status_doc.get("updated_at")
        name = recipe_data.get("name") or image.stem
        version = recipe_data.get("version") or "1.0.0"
        os_label = ADAPTER_LABELS.get(adapter, adapter)
        if source.get("id"):
            os_label = source["id"]
        return {
            "id": f"out:{image.name}",
            "kind": "output",
            "build_id": manifest.get("build_id"),
            "filename": image.name,
            "name": name,
            "version": version,
            "os_label": os_label,
            "family": family,
            "adapter": adapter,
            "arch": source.get("architecture", "amd64"),
            "format": artifact.get("format", image.suffix.lstrip(".")),
            "status": "ready" if is_ready else "unvalidated",
            "raw_status": status_doc.get("status", "succeeded"),
            "step": 4,
            "size_bytes": artifact.get("size_bytes"),
            "size_label": fmt_bytes(artifact.get("size_bytes")),
            "virtual_gib": int((artifact.get("virtual_size", 0) + GIB - 1) // GIB) if artifact.get("virtual_size") else None,
            "timestamp": finished_at,
            "sort_ts": parse_timestamp(finished_at),
            "time_label": format_relative_time(finished_at),
            "sha256": artifact.get("sha256"),
        }
    except (ValueError, OSError, KeyError):
        return None


def list_previous_ready_outputs(project: Path) -> list[dict]:
    items = []
    for path in previous_images(project, linux_only=True):
        entry = _output_item_from_path(project, path)
        if entry and entry["status"] == "ready":
            items.append({
                "filename": entry["filename"],
                "rel_path": path.relative_to(project).as_posix(),
                "name": entry["name"],
                "version": entry["version"],
                "adapter": entry["adapter"],
                "arch": entry["arch"],
                "os_label": entry["os_label"],
            })
    return items


def list_unified_images(project: Path, runner) -> list[dict]:
    """Return active builds, published outputs, and historical failed/cancelled runs in one unified list."""
    items: list[dict] = []
    seen_build_ids: set[str] = set()
    active_lease_ids: set[str] = set()

    # 1. Tracked UI jobs
    for job in runner.list_jobs():
        if job.get("kind") == "download":
            continue
        build_id = job.get("build_id")
        if job["status"] == "running":
            if build_id:
                active_lease_ids.add(build_id)
                seen_build_ids.add(build_id)
            stage = job.get("stage", "building")
            step_label, progress_pct = _stage_progress(stage)
            log_paths: list[Path | None] = []
            with suppress(Exception):
                resolved = runner.resolve_log_paths(job["id"])
                log_paths = [resolved.get("build.log"), resolved.get("installer.log"), resolved.get("launcher.log")]
            items.append({
                "id": f"job:{job['id']}",
                "kind": "job",
                "build_id": build_id,
                "filename": job.get("filename"),
                "name": job.get("name", "build"),
                "version": job.get("version", "1.0.0"),
                "os_label": job.get("os_label") or ADAPTER_LABELS.get(job.get("adapter", ""), job.get("adapter", "")),
                "family": job.get("family", "linux"),
                "adapter": job.get("adapter", "ubuntu-autoinstall"),
                "arch": job.get("arch", "amd64"),
                "format": job.get("format", "qcow2"),
                "status": "building",
                "raw_status": stage,
                "step": _stage_to_step(stage),
                "step_label": step_label,
                "progress_pct": progress_pct,
                "size_bytes": None,
                "size_label": None,
                "virtual_gib": job.get("disk_size_gib"),
                "timestamp": job.get("started_at"),
                "sort_ts": parse_timestamp(job.get("started_at")) + 10_000_000_000,
                "time_label": format_relative_time(job.get("started_at")),
                "elapsed_label": format_elapsed_time(job.get("started_at")),
                "log_tail": _extract_log_tail(log_paths),
                "error": None,
            })
        elif job["status"] in ("failed", "cancelled"):
            if build_id:
                seen_build_ids.add(build_id)
            items.append({
                "id": f"job:{job['id']}",
                "kind": "job",
                "build_id": build_id,
                "filename": job.get("filename"),
                "name": job.get("name", "build"),
                "version": job.get("version", "1.0.0"),
                "os_label": job.get("os_label") or ADAPTER_LABELS.get(job.get("adapter", ""), job.get("adapter", "")),
                "family": job.get("family", "linux"),
                "adapter": job.get("adapter", "ubuntu-autoinstall"),
                "arch": job.get("arch", "amd64"),
                "format": job.get("format", "qcow2"),
                "status": job["status"],
                "raw_status": job["status"],
                "step": _stage_to_step(job.get("stage", job["status"])),
                "size_bytes": None,
                "size_label": None,
                "virtual_gib": job.get("disk_size_gib"),
                "timestamp": job.get("finished_at") or job.get("started_at"),
                "sort_ts": parse_timestamp(job.get("finished_at") or job.get("started_at")),
                "time_label": format_relative_time(job.get("finished_at") or job.get("started_at")),
                "error": job.get("error"),
            })

    # 2. Active CLI-launched leases not already linked to a UI job
    work_root = project / TEMP_DIR
    if work_root.is_dir():
        with suppress(ValueError, OSError):
            for lease in active_leases(work_root):
                lid = lease.get("id")
                if not lid or lid in seen_build_ids:
                    continue
                active_lease_ids.add(lid)
                seen_build_ids.add(lid)
                run_dir = work_root / lid
                status_doc = _read_json_safe(run_dir / "status.json") or {}
                recipe_data = {}
                rp = run_dir / "recipe.yaml"
                if rp.is_file() and not rp.is_symlink():
                    with suppress(Exception):
                        recipe_data = load_yaml(rp) or {}
                adapter = normalize_adapter(recipe_data.get("adapter", "ubuntu-autoinstall"))
                stage = status_doc.get("status", "building")
                step_label, progress_pct = _stage_progress(stage)
                started_ts = lease.get("started_at") or status_doc.get("started_at")
                items.append({
                    "id": f"run:{lid}",
                    "kind": "run",
                    "build_id": lid,
                    "filename": None,
                    "name": recipe_data.get("name") or lid[:12],
                    "version": recipe_data.get("version") or "1.0.0",
                    "os_label": ADAPTER_LABELS.get(adapter, adapter),
                    "family": "windows" if adapter in WINDOWS_RELEASES else "linux",
                    "adapter": adapter,
                    "arch": recipe_data.get("architecture") or "amd64",
                    "format": (recipe_data.get("output") or {}).get("format", "qcow2"),
                    "status": "building",
                    "raw_status": stage,
                    "step": _stage_to_step(stage),
                    "step_label": step_label,
                    "progress_pct": progress_pct,
                    "size_bytes": None,
                    "size_label": None,
                    "virtual_gib": (recipe_data.get("build") or {}).get("disk_size_gib"),
                    "timestamp": started_ts,
                    "sort_ts": parse_timestamp(started_ts) + 10_000_000_000,
                    "time_label": format_relative_time(started_ts),
                    "elapsed_label": format_elapsed_time(started_ts),
                    "log_tail": _extract_log_tail([run_dir / "build.log", run_dir / "installer.log"]),
                    "error": None,
                })

    # 3. Published outputs in outputs/ and legacy images/artifacts/
    output_dirs = (project / LEGACY_ARTIFACT_DIR, project / ARTIFACT_DIR)
    for folder in output_dirs:
        if not folder.is_dir() or folder.resolve() != folder:
            continue
        for path in sorted(folder.iterdir()):
            if path.suffix not in DISK_SUFFIXES or not path.is_file() or path.is_symlink():
                continue
            item = _output_item_from_path(project, path)
            if item is None:
                continue
            if item.get("build_id"):
                seen_build_ids.add(item["build_id"])
            items.append(item)

    # 4. Failed / cancelled runs staying in tmp/<build-id>/
    if work_root.is_dir() and work_root.resolve() == work_root:
        for entry in sorted(work_root.iterdir()):
            if entry.name.startswith(".") or not entry.is_dir() or entry.is_symlink():
                continue
            if entry.name in seen_build_ids or entry.name in active_lease_ids:
                continue
            status_doc = _read_json_safe(entry / "status.json")
            if not status_doc:
                continue
            st = status_doc.get("status")
            if st not in ("failed", "cancelled"):
                continue
            recipe_data = {}
            rp = entry / "recipe.yaml"
            if rp.is_file() and not rp.is_symlink():
                with suppress(Exception):
                    recipe_data = load_yaml(rp) or {}
            adapter = normalize_adapter(recipe_data.get("adapter", "ubuntu-autoinstall"))
            ts = status_doc.get("updated_at") or status_doc.get("started_at")
            items.append({
                "id": f"run:{entry.name}",
                "kind": "run",
                "build_id": entry.name,
                "filename": None,
                "name": recipe_data.get("name") or entry.name[:12],
                "version": recipe_data.get("version") or "1.0.0",
                "os_label": ADAPTER_LABELS.get(adapter, adapter),
                "family": "windows" if adapter in WINDOWS_RELEASES else "linux",
                "adapter": adapter,
                "arch": recipe_data.get("architecture") or "amd64",
                "format": (recipe_data.get("output") or {}).get("format", "qcow2"),
                "status": st,
                "raw_status": st,
                "step": _stage_to_step(st),
                "size_bytes": None,
                "size_label": None,
                "virtual_gib": (recipe_data.get("build") or {}).get("disk_size_gib"),
                "timestamp": ts,
                "sort_ts": parse_timestamp(ts),
                "time_label": format_relative_time(ts),
                "error": status_doc.get("error"),
            })

    items.sort(key=lambda x: x["sort_ts"], reverse=True)
    return items


def parse_item_id(item_id: str) -> tuple[str, str]:
    match = ITEM_ID_RE.match(item_id or "")
    if not match or ".." in item_id:
        raise ValueError("Invalid item identifier.")
    return match.group(1), match.group(2)


def get_output_image_path(project: Path, filename: str) -> Path:
    """Strictly resolve a published output filename inside outputs/ or legacy images/artifacts/."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename or Path(filename).name != filename:
        raise ValueError("Invalid output filename.")
    for folder in (ARTIFACT_DIR, LEGACY_ARTIFACT_DIR):
        candidate = project / folder / filename
        if candidate.exists() or candidate.is_symlink():
            path = output_path(project, f"{folder}/{filename}")
            _, image = released_image(path, require_validated=False)
            return image
    raise FileNotFoundError(f"Output not found: {filename}")


def get_item_detail(project: Path, runner, item_id: str) -> dict:
    """Return full metadata, logs, packages, validation boots, and recipe YAML for any UI item."""
    kind, ref = parse_item_id(item_id)

    if kind == "out":
        image = get_output_image_path(project, ref)
        manifest, image = released_image(image, require_validated=False)
        records = record_directory(image)
        summary = _output_item_from_path(project, image)
        validation_doc = _read_json_safe(records / "validation.json") or {}
        recipe_yaml = _read_text_tail(records / "recipe.yaml", max_bytes=64_000)
        installed = manifest.get("installed_packages", {})
        packages = [f"{k}={v}" for k, v in sorted(installed.items())]
        boots = []
        raw_boots = validation_doc.get("boots") or validation_doc.get("clones") or []
        if isinstance(raw_boots, list):
            for idx, b in enumerate(raw_boots, 1):
                if isinstance(b, dict):
                    boots.append({
                        "clone": idx,
                        "status": b.get("status", "passed"),
                        "hostname": b.get("hostname", "—"),
                        "instance_id": b.get("instance_id", "—"),
                    })
        return {
            **summary,
            "logs": {
                "build.log": _read_text_tail(records / "build.log"),
                "installer.log": _read_text_tail(records / "installer.log"),
                "launcher.log": "",
            },
            "recipe_yaml": recipe_yaml,
            "packages": packages,
            "components": list((manifest.get("components") or {}).keys()),
            "boots": boots,
            "error": None,
            "validation_detail": validation_doc,
        }

    if kind == "run":
        if not BUILD_ID_RE.match(ref):
            raise ValueError("Invalid build identifier.")
        run_dir = project / TEMP_DIR / ref
        if not run_dir.is_dir() or run_dir.resolve() != run_dir:
            raise FileNotFoundError(f"Run not found: {ref}")
        status_doc = _read_json_safe(run_dir / "status.json") or {}
        validation_doc = _read_json_safe(run_dir / "validation.json") or {}
        recipe_yaml = _read_text_tail(run_dir / "recipe.yaml", max_bytes=64_000)
        recipe_data = {}
        if recipe_yaml:
            with suppress(Exception):
                recipe_data = yaml.load(recipe_yaml, Loader=UniqueLoader) or {}
        adapter = normalize_adapter(recipe_data.get("adapter", "ubuntu-autoinstall"))
        raw_status = status_doc.get("status", "building")
        # Check if lease is still alive
        work_root = project / TEMP_DIR
        is_active = any(l.get("id") == ref for l in active_leases(work_root)) if work_root.is_dir() else False
        if raw_status in ("planned", "building", "converting", "validating") and not is_active:
            ui_status = "failed"
        elif is_active:
            ui_status = "building"
        else:
            ui_status = raw_status if raw_status in ("failed", "cancelled", "succeeded") else "failed"
        return {
            "id": item_id,
            "kind": "run",
            "build_id": ref,
            "filename": None,
            "name": recipe_data.get("name") or ref[:12],
            "version": recipe_data.get("version") or "1.0.0",
            "os_label": ADAPTER_LABELS.get(adapter, adapter),
            "family": "windows" if adapter in WINDOWS_RELEASES else "linux",
            "adapter": adapter,
            "arch": recipe_data.get("architecture") or "amd64",
            "format": (recipe_data.get("output") or {}).get("format", "qcow2"),
            "status": ui_status,
            "raw_status": raw_status,
            "step": _stage_to_step(raw_status),
            "size_bytes": None,
            "size_label": None,
            "virtual_gib": (recipe_data.get("build") or {}).get("disk_size_gib"),
            "timestamp": status_doc.get("updated_at") or status_doc.get("started_at"),
            "time_label": format_relative_time(status_doc.get("updated_at") or status_doc.get("started_at")),
            "sha256": None,
            "logs": {
                "build.log": _read_text_tail(run_dir / "build.log"),
                "installer.log": _read_text_tail(run_dir / "installer.log"),
                "launcher.log": "",
            },
            "recipe_yaml": recipe_yaml,
            "packages": [],
            "components": list((recipe_data.get("customization") or {}).get("components") or []),
            "boots": [],
            "error": status_doc.get("error") or validation_doc.get("reason"),
        }

    # kind == "job"
    job = runner.get_job(ref)
    if job is None:
        raise FileNotFoundError(f"Job not found: {ref}")
    # If job completed and published an output, redirect callers with enriched output details
    if job["status"] == "succeeded" and job.get("filename"):
        with suppress(FileNotFoundError, ValueError):
            out_detail = get_item_detail(project, runner, f"out:{job['filename']}")
            out_detail["job_id"] = ref
            return out_detail

    log_paths = runner.resolve_log_paths(ref)
    build_log_text = _read_text_tail(log_paths["build.log"]) if log_paths.get("build.log") else ""
    launcher_log_text = _read_text_tail(log_paths["launcher.log"]) if log_paths.get("launcher.log") else ""
    installer_log_text = _read_text_tail(log_paths["installer.log"]) if log_paths.get("installer.log") else ""
    if not build_log_text and launcher_log_text:
        build_log_text = launcher_log_text

    status_map = {"running": "building", "succeeded": "ready", "failed": "failed", "cancelled": "cancelled"}
    ui_status = status_map.get(job["status"], "building")
    stage = job.get("stage", "building")
    recipe_yaml = runner.read_recipe_yaml(ref)
    return {
        "id": item_id,
        "kind": "job",
        "build_id": job.get("build_id"),
        "filename": job.get("filename"),
        "name": job.get("name", "build"),
        "version": job.get("version", "1.0.0"),
        "os_label": job.get("os_label") or ADAPTER_LABELS.get(job.get("adapter", ""), job.get("adapter", "")),
        "family": job.get("family", "linux"),
        "adapter": job.get("adapter", "ubuntu-autoinstall"),
        "arch": job.get("arch", "amd64"),
        "format": job.get("format", "qcow2"),
        "status": ui_status,
        "raw_status": stage,
        "step": _stage_to_step(stage if ui_status == "building" else job["status"]),
        "size_bytes": None,
        "size_label": None,
        "virtual_gib": job.get("disk_size_gib"),
        "timestamp": job.get("started_at"),
        "time_label": format_relative_time(job.get("started_at")),
        "sha256": None,
        "logs": {
            "build.log": build_log_text,
            "installer.log": installer_log_text,
            "launcher.log": launcher_log_text,
        },
        "recipe_yaml": recipe_yaml,
        "packages": [],
        "components": list(job.get("components") or []),
        "boots": [],
        "error": job.get("error"),
    }


def _approved_media(project: Path, raw_path: str, digest: str | None, suffixes: tuple[str, ...]) -> dict:
    path = input_path(project, raw_path.strip(), (WINDOWS_IMAGE_DIR, "inputs/windows"), suffixes)
    return {
        "path": path.relative_to(project).as_posix(),
        "sha256": (digest or "").strip() or cached_sha256(path),
    }


def build_recipe_from_payload(project: Path, payload: dict) -> Recipe:
    """Translate wizard JSON payload or raw YAML string into a validated Recipe."""
    if payload.get("yaml_mode"):
        raw_yaml = payload.get("recipe_yaml") or ""
        if not isinstance(raw_yaml, str) or not raw_yaml.strip():
            raise ValueError("Recipe YAML cannot be empty.")
        loaded = yaml.load(raw_yaml, Loader=UniqueLoader)
        if not isinstance(loaded, dict):
            raise ValueError("Recipe YAML must be a mapping.")
        return Recipe.model_validate(loaded)

    adapter = str(payload.get("adapter") or "ubuntu-autoinstall")
    windows = adapter in WINDOWS_RELEASES
    architecture = payload.get("arch") or payload.get("architecture") or "amd64"
    source_mode = payload.get("source_mode") or "catalog"

    if source_mode == "catalog":
        source_id = (payload.get("source_id") or "").strip()
        if not source_id:
            raise ValueError("Select a base OS image.")
        source: dict = {"type": "catalog", "id": source_id}
        if payload.get("source_sha256"):
            source["sha256"] = str(payload["source_sha256"]).strip()
    elif source_mode == "url":
        source = {
            "type": "url",
            "kind": payload.get("source_kind") or "disk",
            "url": (payload.get("url") or "").strip(),
            "sha256": (payload.get("source_sha256") or "").strip(),
        }
        if payload.get("install_repository"):
            source["install_repository"] = str(payload["install_repository"]).strip()
    elif source_mode == "previous":
        prev_ref = (payload.get("previous_path") or "").strip()
        if not prev_ref:
            raise ValueError("Select a validated previous build.")
        source = {"type": "local", "kind": "disk", "path": prev_ref}
    else:
        # local or discovered
        raw_local = (payload.get("local_path") or "").strip()
        if not raw_local:
            raise ValueError("Specify a local image path under inputs/images/.")
        kind = payload.get("source_kind") or ("iso" if raw_local.lower().endswith(".iso") else "disk")
        digest = (payload.get("source_sha256") or "").strip() or None
        resolved_path = local_source_path(project, raw_local, adapter, kind)
        if kind == "iso" and digest is None:
            digest = cached_sha256(resolved_path)
        source = {"type": "local", "kind": kind, "path": resolved_path.relative_to(project).as_posix()}
        if digest:
            source["sha256"] = digest
        if payload.get("install_repository"):
            source["install_repository"] = str(payload["install_repository"]).strip()

    windows_cfg = None
    customization: dict = {}
    if windows:
        virtio_path = (payload.get("win_virtio") or "").strip()
        cb_path = (payload.get("win_cloudbase") or "").strip()
        if not virtio_path or not cb_path:
            raise ValueError("Windows requires VirtIO ISO and Cloudbase-Init MSI paths under inputs/images/windows/.")
        windows_cfg = {
            "edition": payload.get("win_edition") or "ServerStandardEval",
            "image_index": int(payload.get("win_index") or 2),
            "disk_bus": payload.get("win_disk_bus") or "virtio",
            "firmware": payload.get("win_firmware") or "bios",
            "secure_boot": bool(payload.get("win_secure_boot", False)),
            "balloon": bool(payload.get("win_balloon", False)),
            "virtio_iso": _approved_media(project, virtio_path, payload.get("win_virtio_sha256"), (".iso",)),
            "cloudbase_init_msi": _approved_media(project, cb_path, payload.get("win_cloudbase_sha256"), (".msi",)),
        }
        ga_path = (payload.get("win_guest_agent") or "").strip()
        if ga_path:
            windows_cfg["guest_agent_msi"] = _approved_media(project, ga_path, payload.get("win_guest_agent_sha256"), (".msi",))
        kms = (payload.get("win_kms") or "").strip()
        if kms:
            windows_cfg["kms_host"] = kms
    else:
        raw_extra = payload.get("extra_packages", "")
        if isinstance(raw_extra, str):
            extra_packages = [p for p in re.split(r"[\s,]+", raw_extra.strip()) if p]
        else:
            extra_packages = [str(p).strip() for p in raw_extra if str(p).strip()]
        local_packages = list(payload.get("local_packages") or [])
        customization = {
            "components": list(payload.get("components") or []),
            "packages": extra_packages,
            "local_packages": local_packages,
            "package_mode": payload.get("package_mode") or "auto",
            "update_os": bool(payload.get("update_os", False)),
        }

    recipe_dict: dict = {
        "schema_version": 1,
        "name": (payload.get("name") or "").strip(),
        "version": (payload.get("version") or "1.0.0").strip(),
        "source": source,
        "adapter": adapter,
        "architecture": architecture,
        "customization": customization,
        "build": {
            "cpus": int(payload.get("cpus") or 2),
            "memory_mb": int(payload.get("memory_mb") or (4096 if windows else 1536)),
            "disk_size_gib": int(payload.get("disk_size_gib") or (32 if windows else 8)),
        },
        "output": {"format": payload.get("format") or "qcow2"},
        "validation": {"boot_test": bool(payload.get("boot_test", True))},
    }
    if windows_cfg is not None:
        recipe_dict["windows"] = windows_cfg
    return Recipe.model_validate(recipe_dict)


def dry_run_plan(project: Path, payload: dict) -> dict:
    """Validate and resolve a build recipe without downloading or starting a VM."""
    recipe = build_recipe_from_payload(project, payload)
    plan = resolve(project, recipe)
    recipe_yaml = yaml.safe_dump(recipe.model_dump(exclude_none=True, mode="json"), sort_keys=False)
    return {
        "ok": True,
        "output_filename": artifact_name(plan.recipe, architecture=plan.source["architecture"]),
        "adapter": plan.recipe.adapter,
        "architecture": plan.source["architecture"],
        "firmware": plan.source["firmware"],
        "kind": plan.source["kind"],
        "packages": plan.packages,
        "components": list(plan.components.keys()),
        "build": plan.recipe.build.model_dump(),
        "format": plan.recipe.output.format,
        "boot_validation": "required" if plan.recipe.validation.boot_test else "disabled",
        "recipe_yaml": recipe_yaml,
    }
