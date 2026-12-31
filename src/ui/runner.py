"""Subprocess lifecycle manager for builds, validations, downloads, and SSE log tailing."""

import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import uuid

from cli.artifacts import active_leases, directory, released_image, timestamp, write_json
from cli.config import ARTIFACT_DIR, TEMP_DIR, catalog, release_images

from .service import ALLOWED_LOG_TABS, BUILD_ID_RE, get_output_image_path, parse_item_id


PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)%")


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _find_published_by_build_id(project: Path, build_id: str) -> str | None:
    records_root = project / ARTIFACT_DIR / ".records"
    if not records_root.is_dir():
        return None
    for entry in records_root.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        manifest_path = entry / "manifest.json"
        if not manifest_path.is_file():
            continue
        with suppress(OSError, json.JSONDecodeError):
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if data.get("build_id") == build_id:
                return entry.name
    return None


class JobRunner:
    """Manage background CLI subprocesses for UI-initiated builds, validations, and downloads."""

    def __init__(self, project: Path):
        self.project = Path(project).resolve()
        self.jobs_root = self.project / TEMP_DIR / ".ui-jobs"
        self._lock = threading.Lock()
        self._procs: dict[str, subprocess.Popen] = {}
        self._downloads: dict[str, dict] = {}
        self._jobs_cache: dict[str, dict] = {}
        self._load_existing_jobs()

    def _job_dir(self, job_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{12,40}", job_id):
            raise ValueError("Invalid job identifier.")
        return self.jobs_root / job_id

    def _load_existing_jobs(self) -> None:
        if not self.jobs_root.is_dir():
            return
        for entry in sorted(self.jobs_root.iterdir()):
            meta_file = entry / "meta.json"
            if not meta_file.is_file() or entry.is_symlink():
                continue
            with suppress(OSError, json.JSONDecodeError):
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                if isinstance(meta, dict) and meta.get("id"):
                    self._jobs_cache[meta["id"]] = meta

    def _save_meta(self, job_id: str, meta: dict) -> None:
        job_dir = directory(self._job_dir(job_id))
        write_json(job_dir / "meta.json", meta)

    def _refresh_job(self, job_id: str) -> dict | None:
        with self._lock:
            meta = self._jobs_cache.get(job_id)
            if meta is None:
                return None
            proc = self._procs.get(job_id)
            meta = dict(meta)

        if meta.get("status") == "running":
            # Match PID against active leases to discover tmp/<build-id>/
            work_root = self.project / TEMP_DIR
            if not meta.get("build_id") and work_root.is_dir() and meta.get("pid"):
                with suppress(ValueError, OSError):
                    for lease in active_leases(work_root):
                        if lease.get("pid") == meta["pid"]:
                            meta["build_id"] = lease.get("id")
                            break

            if meta.get("build_id"):
                status_file = work_root / meta["build_id"] / "status.json"
                if status_file.is_file():
                    with suppress(OSError, json.JSONDecodeError):
                        sd = json.loads(status_file.read_text(encoding="utf-8"))
                        if isinstance(sd, dict) and sd.get("status"):
                            meta["stage"] = sd["status"]

            exit_code = proc.poll() if proc is not None else None
            alive = (exit_code is None) if proc is not None else _pid_alive(meta.get("pid"))
            if not alive:
                meta["finished_at"] = meta.get("finished_at") or timestamp()
                if meta.get("cancel_requested"):
                    meta["status"] = "cancelled"
                    meta["stage"] = "cancelled"
                elif meta.get("build_id"):
                    published = _find_published_by_build_id(self.project, meta["build_id"])
                    if published:
                        meta["filename"] = published
                        meta["status"] = "succeeded"
                        meta["stage"] = "succeeded"
                    else:
                        sd_path = work_root / meta["build_id"] / "status.json"
                        err = None
                        st = "failed"
                        if sd_path.is_file():
                            with suppress(OSError, json.JSONDecodeError):
                                sd = json.loads(sd_path.read_text(encoding="utf-8"))
                                err = sd.get("error")
                                if sd.get("status") in ("cancelled", "failed"):
                                    st = sd["status"]
                        meta["status"] = st
                        meta["stage"] = st
                        meta["error"] = err or f"Process exited with code {exit_code}"
                elif exit_code == 0:
                    meta["status"] = "succeeded"
                    meta["stage"] = "succeeded"
                else:
                    meta["status"] = "failed"
                    meta["stage"] = "failed"
                    meta["error"] = self._last_error_line(job_id) or f"Process exited with code {exit_code}"

                with self._lock:
                    self._procs.pop(job_id, None)
                    self._jobs_cache[job_id] = meta
                with suppress(OSError, ValueError):
                    self._save_meta(job_id, meta)
                return meta

            with self._lock:
                self._jobs_cache[job_id] = meta
            with suppress(OSError, ValueError):
                self._save_meta(job_id, meta)
        return meta

    def _last_error_line(self, job_id: str) -> str | None:
        log_path = self._job_dir(job_id) / "launcher.log"
        if not log_path.is_file():
            return None
        with suppress(OSError):
            lines = [ln.strip() for ln in log_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            for line in reversed(lines[-20:]):
                if line.startswith("Error:"):
                    return line.removeprefix("Error:").strip()
            return lines[-1] if lines else None
        return None

    def list_jobs(self) -> list[dict]:
        with self._lock:
            ids = list(self._jobs_cache.keys())
        out = []
        for jid in ids:
            item = self._refresh_job(jid)
            if item is not None:
                out.append(item)
        return out

    def get_job(self, job_id: str) -> dict | None:
        return self._refresh_job(job_id)

    def read_recipe_yaml(self, job_id: str) -> str:
        with suppress(ValueError, OSError):
            meta = self.get_job(job_id)
            if meta and meta.get("build_id"):
                rp = self.project / TEMP_DIR / meta["build_id"] / "recipe.yaml"
                if rp.is_file() and not rp.is_symlink():
                    return rp.read_text(encoding="utf-8", errors="replace")
            local = self._job_dir(job_id) / "recipe.yaml"
            if local.is_file() and not local.is_symlink():
                return local.read_text(encoding="utf-8", errors="replace")
        return ""

    def resolve_log_paths(self, job_id: str) -> dict[str, Path | None]:
        meta = self.get_job(job_id) or {}
        job_dir = self._job_dir(job_id)
        launcher = job_dir / "launcher.log"
        build_log = None
        installer_log = None
        if meta.get("build_id"):
            run_dir = self.project / TEMP_DIR / meta["build_id"]
            if run_dir.is_dir():
                build_log = run_dir / "build.log"
                installer_log = run_dir / "installer.log"
        return {
            "launcher.log": launcher if launcher.exists() else None,
            "build.log": build_log if build_log and build_log.exists() else None,
            "installer.log": installer_log if installer_log and installer_log.exists() else None,
        }

    def start_build(self, recipe_yaml: str, meta_info: dict, *, cmd: list[str] | None = None) -> dict:
        """Launch `image-factory build -f <staged recipe>` in an isolated process group."""
        job_id = uuid.uuid4().hex
        job_dir = directory(self._job_dir(job_id))
        recipe_path = job_dir / "recipe.yaml"
        recipe_path.write_text(recipe_yaml, encoding="utf-8")
        launcher_log = job_dir / "launcher.log"

        command = cmd or [sys.executable, "-m", "cli.main", "build", "-f", str(recipe_path)]
        env = {**os.environ, "IMAGE_FACTORY_ROOT": str(self.project), "PYTHONUNBUFFERED": "1"}
        handle = launcher_log.open("w", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                command,
                cwd=self.project,
                env=env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            handle.close()

        meta = {
            "id": job_id,
            "kind": "build",
            "pid": proc.pid,
            "status": "running",
            "stage": "planned",
            "started_at": timestamp(),
            "finished_at": None,
            "build_id": None,
            "filename": None,
            "error": None,
            "cancel_requested": False,
            **meta_info,
        }
        with self._lock:
            self._procs[job_id] = proc
            self._jobs_cache[job_id] = meta
        self._save_meta(job_id, meta)
        return meta

    def start_validate(self, filename: str, *, cmd: list[str] | None = None) -> dict:
        """Launch `image-factory validate outputs/<filename>` in an isolated process group."""
        image = get_output_image_path(self.project, filename)
        manifest, image = released_image(image, require_validated=False)
        rel = image.relative_to(self.project).as_posix()

        job_id = uuid.uuid4().hex
        job_dir = directory(self._job_dir(job_id))
        launcher_log = job_dir / "launcher.log"
        command = cmd or [sys.executable, "-m", "cli.main", "validate", rel]
        env = {**os.environ, "IMAGE_FACTORY_ROOT": str(self.project), "PYTHONUNBUFFERED": "1"}
        handle = launcher_log.open("w", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                command,
                cwd=self.project,
                env=env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            handle.close()

        source = manifest.get("source", {})
        meta = {
            "id": job_id,
            "kind": "validate",
            "pid": proc.pid,
            "status": "running",
            "stage": "validating",
            "started_at": timestamp(),
            "finished_at": None,
            "build_id": None,
            "filename": image.name,
            "name": f"{image.stem} (validate)",
            "version": "check",
            "adapter": source.get("adapter", "ubuntu-autoinstall"),
            "family": "windows" if str(source.get("adapter", "")).startswith("windows-") else "linux",
            "arch": source.get("architecture", "amd64"),
            "format": manifest.get("artifact", {}).get("format", "qcow2"),
            "error": None,
            "cancel_requested": False,
        }
        with self._lock:
            self._procs[job_id] = proc
            self._jobs_cache[job_id] = meta
        self._save_meta(job_id, meta)
        return meta

    def start_download(self, image_id: str, expected_sha256: str | None = None, *, cmd: list[str] | None = None) -> dict:
        """Start a catalog image download into inputs/images/ and track progress lines."""
        reviewed = catalog(self.project)
        valid_ids = set(reviewed.images.keys()) | {item.identifier for item in release_images(self.project)}
        if image_id not in valid_ids:
            raise ValueError(f"Unknown catalog image {image_id!r}")

        with self._lock:
            existing = self._downloads.get(image_id)
            if existing and existing["status"] == "running":
                return dict(existing)

        command = cmd or [sys.executable, "-m", "cli.main", "download", image_id]
        if cmd is None and expected_sha256:
            command.extend(["--sha256", expected_sha256.strip()])

        env = {**os.environ, "IMAGE_FACTORY_ROOT": str(self.project), "PYTHONUNBUFFERED": "1"}
        proc = subprocess.Popen(
            command,
            cwd=self.project,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        entry = {
            "id": image_id,
            "pid": proc.pid,
            "status": "running",
            "message": "Starting download...",
            "progress_pct": 2,
            "path": None,
            "error": None,
        }
        with self._lock:
            self._downloads[image_id] = entry

        def _watch():
            last_msg = "Starting download..."
            curl_err = None
            try:
                assert proc.stdout is not None
                for raw in iter(proc.stdout.readline, b""):
                    line = raw.decode("utf-8", errors="replace").strip().removeprefix("[image-factory] ")
                    if not line:
                        continue
                    last_msg = line
                    if line.startswith("curl: "):
                        curl_err = line
                    pct_match = PCT_RE.search(line)
                    with self._lock:
                        cur = self._downloads.get(image_id)
                        if cur is not None:
                            cur["message"] = line
                            if pct_match:
                                cur["progress_pct"] = min(99, max(cur["progress_pct"], int(float(pct_match.group(1)))))
                code = proc.wait()
                with self._lock:
                    cur = self._downloads.get(image_id)
                    if cur is not None:
                        if code == 0:
                            cur["status"] = "succeeded"
                            cur["progress_pct"] = 100
                            cur["path"] = last_msg
                            cur["message"] = f"Installed: {last_msg}"
                        else:
                            cur["status"] = "failed"
                            cur["error"] = curl_err or last_msg
                            cur["message"] = cur["error"]
            except Exception as error:
                with self._lock:
                    cur = self._downloads.get(image_id)
                    if cur is not None:
                        cur["status"] = "failed"
                        cur["error"] = str(error)
                        cur["message"] = str(error)

        threading.Thread(target=_watch, daemon=True).start()
        return dict(entry)

    def download_states(self) -> dict[str, dict]:
        with self._lock:
            return {k: dict(v) for k, v in self._downloads.items()}

    def cancel(self, item_id: str) -> dict:
        """Send SIGINT to the process group of a running UI job or CLI lease."""
        kind, ref = parse_item_id(item_id)
        pid = None
        if kind == "job":
            meta = self.get_job(ref)
            if meta is None:
                raise FileNotFoundError(f"Job not found: {ref}")
            if meta["status"] != "running":
                return {"ok": True, "status": meta["status"]}
            pid = meta.get("pid")
            meta["cancel_requested"] = True
            with self._lock:
                self._jobs_cache[ref] = meta
            with suppress(OSError, ValueError):
                self._save_meta(ref, meta)
        elif kind == "run":
            if not BUILD_ID_RE.match(ref):
                raise ValueError("Invalid build identifier.")
            work_root = self.project / TEMP_DIR
            for lease in active_leases(work_root) if work_root.is_dir() else []:
                if lease.get("id") == ref:
                    pid = lease.get("pid")
                    break
            if not pid:
                return {"ok": False, "status": "not_running"}
        else:
            raise ValueError("Only running builds can be cancelled.")

        if pid and _pid_alive(pid):
            try:
                os.killpg(os.getpgid(pid), signal.SIGINT)
            except (ProcessLookupError, PermissionError, OSError):
                with suppress(ProcessLookupError, OSError):
                    os.kill(pid, signal.SIGINT)
        return {"ok": True, "status": "cancelling", "pid": pid}

    def _resolve_stream_target(self, item_id: str, tab: str) -> tuple[Path | None, bool]:
        """Return (log_path, is_active) for SSE streaming."""
        kind, ref = parse_item_id(item_id)
        if kind == "out":
            image = get_output_image_path(self.project, ref)
            records = image.parent / ".records" / image.name
            target = records / tab if records.is_dir() else None
            return (target if target and target.is_file() else None), False
        if kind == "run":
            if not BUILD_ID_RE.match(ref):
                raise ValueError("Invalid build identifier.")
            work_root = self.project / TEMP_DIR
            target = work_root / ref / tab
            alive = any(l.get("id") == ref for l in active_leases(work_root)) if work_root.is_dir() else False
            return target, alive
        meta = self.get_job(ref)
        if meta is None:
            return None, False
        paths = self.resolve_log_paths(ref)
        target = paths.get(tab)
        if target is None and tab == "build.log":
            target = paths.get("launcher.log")
        return target, meta["status"] == "running"

    async def stream_log_sse(self, item_id: str, tab: str = "build.log"):
        """Yield Server-Sent Events lines from the job log file."""
        if tab not in ALLOWED_LOG_TABS:
            raise ValueError("Unsupported log stream.")

        offset = 0
        current_path: Path | None = None
        idle_ticks = 0

        while True:
            target, active = self._resolve_stream_target(item_id, tab)
            if target != current_path and target is not None and target.is_file():
                current_path = target
                offset = 0
                yield f"event: reset\ndata: {json.dumps({'tab': tab})}\n\n"

            emitted = False
            if current_path is not None and current_path.is_file() and not current_path.is_symlink():
                try:
                    size = current_path.stat().st_size
                    if size < offset:
                        offset = 0
                    if size > offset:
                        with current_path.open("rb") as handle:
                            handle.seek(offset)
                            chunk = handle.read(65_536)
                            offset += len(chunk)
                        text = chunk.decode("utf-8", errors="replace")
                        for line in text.splitlines():
                            yield f"data: {json.dumps(line)}\n\n"
                        emitted = True
                        idle_ticks = 0
                except OSError:
                    pass

            if not active and not emitted:
                status_label = "done"
                kind, ref = parse_item_id(item_id)
                if kind == "job":
                    meta = self.get_job(ref)
                    if meta:
                        status_label = meta["status"]
                yield f"event: done\ndata: {json.dumps({'status': status_label})}\n\n"
                return

            if not emitted:
                idle_ticks += 1
                if idle_ticks % 10 == 0:
                    yield ": keepalive\n\n"
            await asyncio.sleep(0.5)
