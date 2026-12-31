"""FastAPI application for the minimal Image Factory web interface."""

from pathlib import Path
import subprocess
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import uvicorn
import yaml

from .runner import JobRunner
from .service import (
    ALLOWED_LOG_TABS,
    build_recipe_from_payload,
    dry_run_plan,
    get_item_detail,
    get_output_image_path,
    host_status,
    list_all_presets,
    list_base_images,
    list_components,
    list_local_files,
    list_previous_ready_outputs,
    list_unified_images,
    detect_windows_media,
    save_ui_preset,
)


UI_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = UI_DIR / "templates"
STATIC_DIR = UI_DIR / "static"


def _is_same_origin(request: Request) -> bool:
    sec_fetch = request.headers.get("sec-fetch-site", "").lower()
    if sec_fetch == "cross-site":
        return False
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        host = request.headers.get("host", "")
        if not parsed.netloc or parsed.netloc.lower() != host.lower():
            return False
    return True


def create_app(project: Path) -> FastAPI:
    project = Path(project).resolve()
    app = FastAPI(title="Image Factory UI", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    runner = JobRunner(project)

    app.state.project = project
    app.state.runner = runner

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def csrf_origin_guard(request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and not _is_same_origin(request):
            return JSONResponse({"error": "Cross-origin request rejected."}, status_code=403)
        return await call_next(request)

    def _base_context(request: Request, active_nav: str) -> dict:
        status = host_status(project)
        images = list_unified_images(project, runner)
        building_count = sum(1 for item in images if item["status"] == "building")
        return {
            "request": request,
            "active_nav": active_nav,
            "host": status,
            "building_count": building_count,
            "images": images,
        }

    # ------------------------------------------------------------------
    # HTML Pages
    # ------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def page_images(request: Request, status: str = "all", q: str = "", history: str = "0"):
        ctx = _base_context(request, "images")
        ctx.update(_dashboard_context(ctx["images"], status=status, q=q, history=history, is_htmx=False))
        return templates.TemplateResponse(request, "images.html", ctx)

    @app.get("/partials/images-table", response_class=HTMLResponse)
    def partial_images_table(request: Request, status: str = "all", q: str = "", history: str = "0"):
        ctx = _base_context(request, "images")
        is_htmx = request.headers.get("hx-request", "").lower() == "true"
        ctx.update(_dashboard_context(ctx["images"], status=status, q=q, history=history, is_htmx=is_htmx))
        return templates.TemplateResponse(request, "partials/images_table.html", ctx)

    @app.get("/images/{item_id:path}", response_class=HTMLResponse)
    def page_detail(request: Request, item_id: str):
        ctx = _base_context(request, "images")
        try:
            item = get_item_detail(project, runner, item_id)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from None
        ctx["item"] = item
        return templates.TemplateResponse(request, "detail.html", ctx)

    @app.get("/create", response_class=HTMLResponse)
    def page_create(request: Request, rebuild: str | None = None):
        ctx = _base_context(request, "create")
        ctx["bootstrap"] = {
            "base_images": list_base_images(project),
            "components": list_components(project),
            "presets": list_all_presets(project),
            "windows_media": detect_windows_media(project),
            "previous_outputs": list_previous_ready_outputs(project),
            "host_ready": ctx["host"]["ready"],
            "host_reason": ctx["host"]["reason"],
            "rebuild": _load_rebuild_seed(project, runner, rebuild) if rebuild else None,
        }
        return templates.TemplateResponse(request, "wizard.html", ctx)

    @app.get("/sources", response_class=HTMLResponse)
    def page_sources(request: Request, tab: str = "base"):
        ctx = _base_context(request, "sources")
        ctx["tab"] = tab if tab in ("base", "local") else "base"
        ctx["base_images"] = [item for item in list_base_images(project) if not item["discovered_local"]]
        ctx["local_files"] = list_local_files(project)
        ctx["downloads"] = runner.download_states()
        return templates.TemplateResponse(request, "sources.html", ctx)

    # ------------------------------------------------------------------
    # JSON APIs & SSE
    # ------------------------------------------------------------------
    @app.get("/api/status")
    def api_status():
        images = list_unified_images(project, runner)
        return {
            "host": host_status(project),
            "building_count": sum(1 for item in images if item["status"] == "building"),
            "total_images": len(images),
        }

    @app.get("/api/images")
    def api_images(status: str = "all", q: str = ""):
        return {"images": _filter_images(list_unified_images(project, runner), status, q)}

    @app.get("/api/bootstrap/wizard")
    def api_wizard_bootstrap():
        host = host_status(project)
        return {
            "base_images": list_base_images(project),
            "components": list_components(project),
            "presets": list_all_presets(project),
            "windows_media": detect_windows_media(project),
            "previous_outputs": list_previous_ready_outputs(project),
            "host_ready": host["ready"],
            "host_reason": host["reason"],
        }

    @app.post("/api/plan")
    async def api_plan(request: Request):
        try:
            payload = await request.json()
            return dry_run_plan(project, payload)
        except (ValueError, OSError, KeyError, RuntimeError, yaml.YAMLError) as error:
            return JSONResponse({"ok": False, "errors": [str(error)]}, status_code=400)

    @app.post("/api/builds")
    async def api_start_build(request: Request):
        try:
            payload = await request.json()
            plan = dry_run_plan(project, payload)
            recipe = build_recipe_from_payload(project, payload)
            adapter = plan["adapter"]
            meta = runner.start_build(
                plan["recipe_yaml"],
                {
                    "name": recipe.name,
                    "version": recipe.version,
                    "adapter": adapter,
                    "os_label": payload.get("os_label") or adapter,
                    "family": "windows" if adapter.startswith("windows-") else "linux",
                    "arch": plan["architecture"],
                    "format": plan["format"],
                    "disk_size_gib": plan["build"]["disk_size_gib"],
                    "components": plan["components"],
                },
            )
            return {"ok": True, "item_id": f"job:{meta['id']}", "redirect": f"/images/job:{meta['id']}"}
        except (ValueError, OSError, KeyError, RuntimeError, yaml.YAMLError, subprocess.SubprocessError) as error:
            return JSONResponse({"ok": False, "errors": [str(error)]}, status_code=400)

    @app.post("/api/items/{item_id:path}/cancel")
    def api_cancel_item(item_id: str):
        try:
            return runner.cancel(item_id)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from None

    @app.post("/api/outputs/{filename}/validate")
    def api_validate_output(filename: str):
        try:
            meta = runner.start_validate(filename)
            return {"ok": True, "item_id": f"job:{meta['id']}", "redirect": f"/images/job:{meta['id']}"}
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from None

    @app.get("/api/outputs/{filename}/download")
    def api_download_output(filename: str):
        try:
            image = get_output_image_path(project, filename)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from None
        return FileResponse(path=str(image), filename=image.name, media_type="application/octet-stream")

    @app.get("/api/items/{item_id:path}/logs/stream")
    async def api_stream_logs(item_id: str, tab: str = Query("build.log")):
        if tab not in ALLOWED_LOG_TABS:
            raise HTTPException(status_code=400, detail="Invalid log tab.")
        try:
            # Eagerly validate item_id before opening SSE stream
            from .service import parse_item_id

            parse_item_id(item_id)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        return StreamingResponse(
            runner.stream_log_sse(item_id, tab=tab),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/presets")
    async def api_save_preset(request: Request):
        try:
            payload = await request.json()
            return save_ui_preset(
                project,
                str(payload.get("adapter") or "ubuntu-autoinstall"),
                str(payload.get("name") or ""),
                payload,
            )
        except (ValueError, OSError, yaml.YAMLError) as error:
            return JSONResponse({"error": str(error)}, status_code=400)

    @app.get("/api/sources")
    def api_sources():
        return {
            "base_images": list_base_images(project),
            "local_files": list_local_files(project),
            "downloads": runner.download_states(),
        }

    @app.post("/api/sources/download")
    async def api_download_source(request: Request):
        try:
            payload = await request.json()
            image_id = str(payload.get("id") or "").strip()
            digest = payload.get("sha256")
            if not image_id:
                raise ValueError("Missing catalog image id.")
            return runner.start_download(image_id, str(digest) if digest else None)
        except (ValueError, OSError, RuntimeError) as error:
            return JSONResponse({"error": str(error)}, status_code=400)

    @app.get("/api/sources/downloads")
    def api_download_states():
        base = {item["id"]: item["installed"] for item in list_base_images(project) if not item["discovered_local"]}
        return {"downloads": runner.download_states(), "installed": base}

    return app


def _dashboard_context(images: list[dict], *, status: str, q: str, history: str, is_htmx: bool) -> dict:
    f_status = status if status in ("all", "building", "ready", "failed") else "all"
    show_history = str(history).lower() in ("1", "true", "yes") or f_status == "failed"
    needle = (q or "").strip().lower()

    active_builds = [item for item in images if item["status"] == "building"]
    all_ready = [item for item in images if item["status"] in ("ready", "unvalidated")]
    if needle:
        ready_images = [
            item
            for item in all_ready
            if needle in item["name"].lower()
            or needle in str(item.get("version", "")).lower()
            or needle in item["os_label"].lower()
            or needle in str(item.get("arch", "")).lower()
            or needle in str(item.get("format", "")).lower()
        ]
    else:
        ready_images = all_ready

    history_images = [item for item in images if item["status"] in ("failed", "cancelled")]
    failed_count = sum(1 for item in history_images if item["status"] == "failed")

    return {
        "filter_status": f_status,
        "filter_q": q,
        "show_history": show_history,
        "is_htmx": is_htmx,
        "active_builds": active_builds,
        "ready_images": ready_images,
        "all_ready_count": len(all_ready),
        "history_images": history_images,
        "history_count": len(history_images),
        "failed_count": failed_count,
        "filtered_images": _filter_images(images, f_status, q),
    }


def _filter_images(images: list[dict], status: str, q: str) -> list[dict]:
    needle = (q or "").strip().lower()
    result = []
    for item in images:
        if status == "building" and item["status"] != "building":
            continue
        if status == "ready" and item["status"] not in ("ready", "unvalidated"):
            continue
        if status == "failed" and item["status"] not in ("failed", "cancelled"):
            continue
        if needle and needle not in item["name"].lower() and needle not in item["os_label"].lower():
            continue
        result.append(item)
    return result


def _load_rebuild_seed(project: Path, runner: JobRunner, item_id: str) -> dict | None:
    try:
        detail = get_item_detail(project, runner, item_id)
        return {
            "id": detail["id"],
            "name": detail["name"],
            "version": detail["version"],
            "adapter": detail["adapter"],
            "family": detail["family"],
            "arch": detail["arch"],
            "format": detail["format"],
            "components": detail.get("components", []),
            "recipe_yaml": detail.get("recipe_yaml", ""),
        }
    except (ValueError, FileNotFoundError, OSError):
        return None


def run_server(project: Path, *, host: str = "127.0.0.1", port: int = 8080) -> None:
    """Run the Image Factory web UI server with uvicorn."""
    app = create_app(project)
    uvicorn.run(app, host=host, port=port, log_level="info")
