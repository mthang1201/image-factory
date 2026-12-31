"""Operator commands for planning, building, and validating VM images."""

from functools import wraps
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Annotated
import uuid

from click.core import ParameterSource
import typer
from typer.core import TyperCommand
import yaml

from .artifacts import artifact_name, directory, output_path, record_directory, released_image, reserve_lease
from .config import (ARTIFACT_DIR, COMPONENTS_DIR, DISK_SUFFIXES, IMAGE_SETTINGS, TEMP_DIR, WINDOWS_RELEASES,
                     PACKAGES_DIR, RPM_DISTROS, WINDOWS_MEDIA_DIRS, Component, Recipe, Resources,
                     catalog, download_releases, input_path, local_source_path, load_yaml, lookup, presets, resolve)
from .download_queue import download_image
from .engine import (GIB, WINDOWS_DISK_RESERVE, WINDOWS_OVERLAY_MIN, cancellation,
                     doctor as check_host, resources, run_build, verify_artifact)
from .validation import check_disk, disk_info, sha256
from .discovery import discover, local_images, previous_images
from .wizard import guided


app = typer.Typer(invoke_without_command=True, no_args_is_help=False, add_completion=False,
                  pretty_exceptions_enable=False, help=__doc__)
show = typer.Typer(no_args_is_help=True)
app.add_typer(show, name="list", help="List starting images, download links, and software components.")
RecipeFile = Annotated[Path, typer.Option("-f", "--file", help="Path to a YAML build recipe.")]


def command(func):
    @wraps(func)
    def invoke(*args, **kwargs):
        previous = os.umask(0o077)
        try:
            return func(*args, **kwargs)
        except KeyboardInterrupt:
            typer.echo("Cancelled.", err=True)
            raise typer.Exit(130) from None
        except (ValueError, OSError, RuntimeError, KeyError, subprocess.SubprocessError,
                yaml.YAMLError) as error:
            typer.echo(f"Error: {error}", err=True)
            raise typer.Exit(1) from None
        finally:
            os.umask(previous)
    return invoke


def root(recipe: Path | None = None):
    configured = os.environ.get("IMAGE_FACTORY_ROOT")
    if configured:
        project = Path(configured).resolve()
        if not (project / IMAGE_SETTINGS).is_file():
            raise ValueError(f"IMAGE_FACTORY_ROOT has no {IMAGE_SETTINGS}: {project}")
        return project

    working = Path.cwd().resolve()
    candidates = [working, *working.parents]
    if recipe is not None:
        recipe_directory = recipe.resolve().parent
        candidates.extend([recipe_directory, *recipe_directory.parents])
    if sys.prefix != sys.base_prefix:
        candidates.append(Path(sys.prefix).resolve().parent)

    for project in candidates:
        if (project / IMAGE_SETTINGS).is_file():
            return project
    raise ValueError("Image Factory catalog not found. Run from a checkout or set IMAGE_FACTORY_ROOT.")


class PackageListCommand(TyperCommand):
    """Let one --package take several names, separated by spaces or commas."""

    def parse_args(self, ctx, args):
        expanded, listing, awaiting = [], False, False
        for arg in args:
            if arg.startswith("-"):
                if awaiting:
                    expanded.append("--package")
                listing = awaiting = arg == "--package"
                if arg.startswith("--package="):
                    listing, arg = True, arg.removeprefix("--package=")
                elif listing:
                    continue
                else:
                    expanded.append(arg)
                    continue
            elif not listing:
                expanded.append(arg)
                continue
            awaiting = False
            for name in filter(None, arg.split(",")):
                expanded += ["--package", name]
        if awaiting:
            expanded.append("--package")
        return super().parse_args(ctx, expanded)


def emit(value):
    typer.echo(json.dumps(value, indent=2))


@app.command()
@command
def doctor(architecture: Annotated[str, typer.Option(help="amd64 or arm64")] = "amd64"):
    """Check QEMU acceleration, prerequisites, and resources for a default build."""
    host = check_host(architecture)
    resources(directory(root() / TEMP_DIR), 2, 1536, 8)
    emit(host)


@show.command()
@command
def images():
    """List catalog images and candidate files on this worker."""
    project = root()
    reviewed = catalog(project)
    files = []
    for path in [*local_images(project), *previous_images(project)]:
        item = {"path": str(path.relative_to(project)), "bytes": path.stat().st_size}
        if path.suffix.lower() == ".iso":
            item["format"] = "iso"
        elif shutil.which("qemu-img"):
            try:
                item["format"] = check_disk(disk_info(path))["format"]
            except (ValueError, subprocess.SubprocessError):
                item["format"] = "unsupported"
        files.append(item)
    emit({"catalog": {key: entry.model_dump(exclude_none=True) for key, entry in reviewed.images.items()},
          "local": files, "guides": {key: guide.model_dump() for key, guide in reviewed.guides.items()}})


@show.command()
@command
def downloads():
    """List image download links by distribution and release."""
    distributions = {}
    for path, release in download_releases(root()):
        distributions.setdefault(path.parent.name, {})[path.stem] = release.model_dump(mode="json", exclude_none=True)
    emit(distributions)


@app.command()
@command
def download(image_id: Annotated[str, typer.Argument(help="Catalog source ID or distribution/version/kind/architecture.")],
             sha256: Annotated[str | None, typer.Option(help="Approved SHA-256 for a catalog source.")] = None):
    """Download an image into the workspace cache."""
    if "/" in image_id and sha256 is not None:
        raise ValueError("Use a catalog source ID to supply --sha256")
    project = root()
    typer.echo(download_image(project, image_id, sha256).relative_to(project))


@show.command()
@command
def components():
    """List approved components for each adapter."""
    emit([value.model_dump(exclude_none=True) for family in ("linux", "windows") for value in
          presets(root() / COMPONENTS_DIR / family, Component).values()])


def read_recipe(file):
    return Recipe.model_validate(load_yaml(file))


def show_plan(project, plan):
    emit({**plan.document(), "output_directory": str(project / ARTIFACT_DIR),
          "output_filename": artifact_name(plan.recipe, architecture=plan.source["architecture"]),
          "boot_validation": "required" if plan.recipe.validation.boot_test else "disabled"})


@app.command()
@command
def plan(file: RecipeFile):
    """Preview a saved recipe without downloading files or starting a VM."""
    project = root(file)
    show_plan(project, resolve(project, read_recipe(file)))


def execute_plan(project, resolved):
    destination, result = run_build(project, resolved)
    typer.echo(f"{result['status']}: {destination.relative_to(project)}")


@app.callback()
@command
def main(ctx: typer.Context):
    if ctx.invoked_subcommand is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            interactive_build(root())
        else:
            typer.echo(ctx.get_help())


def interactive_build(project):
    resolved = guided(project)
    if resolved is not None:
        execute_plan(project, resolved)


def approved_input(project, file, digest, folders, suffixes):
    path = input_path(project, str(file), folders, suffixes)
    return {"path": path.relative_to(project).as_posix(), "sha256": digest or sha256(path)}


@app.command(cls=PackageListCommand)
@command
def build(
    ctx: typer.Context,
    file: Annotated[Path | None, typer.Option("-f", "--file", help="Use a saved YAML recipe.")] = None,
    source: Annotated[str | None, typer.Option(help="Catalog source ID.")] = None,
    source_file: Annotated[Path | None, typer.Option(help="Local ISO or disk in the workspace.")] = None,
    source_kind: Annotated[str | None, typer.Option(help="Local source kind, iso or disk.")] = None,
    source_sha256: Annotated[str | None, typer.Option(help="Expected source checksum.")] = None,
    install_repository: Annotated[str | None, typer.Option(help="HTTPS installation repository URL for Kickstart netinstall ISOs.")] = None,
    adapter: Annotated[str | None, typer.Option(help="OS adapter. Required for local sources.")] = None,
    architecture: Annotated[str | None, typer.Option(help="Guest architecture, amd64 or arm64.")] = None,
    name: Annotated[str | None, typer.Option(help="Name for the published image.")] = None,
    version: Annotated[str, typer.Option(help="Image version.")] = "1.0.0",
    output_format: Annotated[str, typer.Option("--format", help="Output disk format.")] = "qcow2",
    cpus: Annotated[int | None, typer.Option(help="Build VM vCPUs.")] = None,
    memory_mb: Annotated[int | None, typer.Option(help="Build VM RAM in MiB.")] = None,
    disk_size_gib: Annotated[int | None, typer.Option(help="Output disk capacity in GiB.")] = None,
    component: Annotated[list[str] | None, typer.Option(help="Optional component. Repeat to add several.")] = None,
    package: Annotated[list[str] | None, typer.Option(help="Linux packages, separated by spaces or commas.")] = None,
    package_mode: Annotated[str, typer.Option(help="Linux package mode: auto, online, or offline.")] = "auto",
    edition: Annotated[str | None, typer.Option(help="Windows edition, such as ServerStandardEval.")] = None,
    image_index: Annotated[int | None, typer.Option(help="Windows WIM image index.")] = None,
    virtio_iso: Annotated[Path | None, typer.Option(help="VirtIO ISO under inputs/images/windows/.")] = None,
    virtio_sha256: Annotated[str | None, typer.Option(help="Expected VirtIO checksum.")] = None,
    cloudbase_init: Annotated[Path | None, typer.Option(help="Cloudbase-Init x64 MSI under inputs/images/windows/.")] = None,
    cloudbase_init_sha256: Annotated[str | None, typer.Option(help="Expected Cloudbase-Init checksum.")] = None,
    disk_bus: Annotated[str | None, typer.Option(help="Windows disk bus, virtio or virtio-scsi.")] = None,
    dry_run: Annotated[bool, typer.Option(help="Show the resolved plan without downloading or starting a VM.")] = False,
):
    """Build from command-line options or a saved recipe. With no options, open the TUI."""
    supplied = {key for key in ctx.params if ctx.get_parameter_source(key) == ParameterSource.COMMANDLINE}
    build_options = supplied - {"file", "dry_run"}
    project = root(file)
    if file is not None:
        if build_options:
            raise ValueError("--file cannot be combined with build options")
        recipe = read_recipe(file)
    elif not supplied:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise ValueError("Supply --source, --source-file, or --file to build outside an interactive terminal")
        interactive_build(project)
        return
    else:
        if (source is None) == (source_file is None):
            raise ValueError("Supply exactly one of --source and --source-file")
        if source is not None:
            if source_kind is not None:
                raise ValueError("--source-kind applies only to --source-file")
            if install_repository is not None:
                raise ValueError("--install-repository applies only to --source-file")
            entry = lookup(catalog(project).images, source, "image")
            adapter = adapter or entry.adapter
            kind = entry.kind
            starting_image = {"type": "catalog", "id": source, "sha256": source_sha256}
        else:
            if adapter is None:
                raise ValueError("--source-file requires --adapter")
            kind = source_kind or ("iso" if source_file.suffix.lower() == ".iso" else "disk")
            starting_image = {"type": "local", "kind": kind, "path": str(source_file), "sha256": source_sha256}
            if install_repository is not None:
                starting_image["install_repository"] = install_repository
            if kind == "iso" and source_sha256 is None:
                path = local_source_path(project, str(source_file), adapter, kind)
                starting_image.update(path=path.relative_to(project).as_posix(), sha256=sha256(path))

        windows = None
        windows_options = (edition, image_index, virtio_iso, virtio_sha256, cloudbase_init,
                           cloudbase_init_sha256, disk_bus)
        if adapter in WINDOWS_RELEASES:
            if any(value is None for value in (edition, image_index, virtio_iso, cloudbase_init)):
                raise ValueError("Windows requires --edition, --image-index, --virtio-iso, and --cloudbase-init")
            windows = {
                "edition": edition, "image_index": image_index, "disk_bus": disk_bus or "virtio",
                "virtio_iso": approved_input(project, virtio_iso, virtio_sha256, WINDOWS_MEDIA_DIRS, (".iso",)),
                "cloudbase_init_msi": approved_input(project, cloudbase_init, cloudbase_init_sha256,
                                                     WINDOWS_MEDIA_DIRS, (".msi",)),
            }
        elif any(value is not None for value in windows_options):
            raise ValueError("Windows build options require a Windows Server adapter")

        local_packages = []
        if adapter not in WINDOWS_RELEASES and package_mode != "online" and (
            source_file is not None or package_mode == "offline"
        ):
            suffix = ".rpm" if adapter in RPM_DISTROS else ".deb"
            folder = f"{PACKAGES_DIR}/guest"
            target = f"{folder}/{adapter}-{architecture or 'amd64'}"
            if (project / target).is_dir():
                folder, found = target, discover(project, target, {suffix})
            else:
                # Other subfolders belong to other releases.
                found = [path for path in discover(project, folder, {suffix}) if path.parent == project / folder]
            local_packages = [path.relative_to(project).as_posix() for path in found]
            typer.echo(f"Found {len(local_packages)} local {suffix} files in {folder}/", err=True)

        defaults = Resources()
        recipe = Recipe.model_validate({
            "schema_version": 1, "name": name or adapter, "version": version,
            "source": starting_image, "adapter": adapter, "architecture": architecture,
            "customization": {"components": component or [], "packages": package or [],
                              "local_packages": local_packages,
                              "local_packages_on_demand": bool(local_packages and (package or component)
                                                               and adapter not in RPM_DISTROS),
                              "package_mode": package_mode},
            "output": {"format": output_format}, "windows": windows,
            "build": {
                "cpus": cpus if cpus is not None else defaults.cpus,
                "memory_mb": memory_mb if memory_mb is not None else (
                    4096 if windows else 3072 if kind == "iso" else defaults.memory_mb
                ),
                "disk_size_gib": disk_size_gib if disk_size_gib is not None else (
                    32 if windows else 14 if kind == "iso" else defaults.disk_size_gib
                ),
            },
        })

    resolved = resolve(project, recipe)
    if dry_run:
        show_plan(project, resolved)
    else:
        execute_plan(project, resolved)


@app.command()
@command
def rebuild(file: Path):
    """Build a new image from a saved recipe or a completed image file."""
    project = root(file)
    if file.suffix in DISK_SUFFIXES:
        _, image = released_image(output_path(project, file))
        file = record_directory(image) / "recipe.yaml"
    execute_plan(project, resolve(project, read_recipe(file)))


@app.command()
@command
def validate(output: Path):
    """Verify a completed output and repeat two fresh QEMU boots."""
    project = root(output)
    manifest, image = released_image(output_path(project, output))
    artifact = manifest["artifact"]
    architecture = manifest["source"].get("architecture", "amd64")
    host = check_host(architecture)
    work_root = directory(project / TEMP_DIR)
    windows = manifest.get("windows")
    runtime = windows or {"cpus": 2, "memory_mb": 1536}
    disk_gib = (artifact["virtual_size"] + GIB - 1) // GIB
    required_disk = (WINDOWS_OVERLAY_MIN + WINDOWS_DISK_RESERVE) if windows else (disk_gib * 3 + 2) * GIB
    lease_id = f"validate-{uuid.uuid4().hex}"
    with cancellation(), tempfile.TemporaryDirectory(dir=work_root, prefix=f"{lease_id}-") as scratch_dir:
        scratch = Path(scratch_dir)
        with reserve_lease(
            project, scratch, lease_id=lease_id, cpus=runtime["cpus"],
            memory_mb=runtime["memory_mb"], disk_bytes=required_disk,
            admit=lambda leases: resources(work_root, runtime["cpus"], runtime["memory_mb"],
                                           disk_gib, required_disk_bytes=required_disk, leases=leases),
        ) as lease:
            emit(verify_artifact(
                project, image, artifact["format"], artifact["virtual_size"],
                installed=manifest["installed_packages"], expected_digest=artifact["sha256"],
                scratch=scratch, firmware=host["tools"]["firmware"]["path"], windows=windows,
                adapter=manifest["source"]["adapter"], architecture=architecture,
                accelerator=host["accelerator"], work_root=work_root,
                lease_id=lease_id, slot=lease["slot"],
            ))


@app.command()
@command
def ui(
    host: Annotated[str, typer.Option(help="Bind host address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Bind TCP port.")] = 8080,
):
    """Launch the local Image Factory web interface."""
    from ui.app import run_server

    run_server(root(), host=host, port=port)


if __name__ == "__main__":
    app()
