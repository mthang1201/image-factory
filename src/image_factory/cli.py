"""Operator commands for planning, building, and validating VM images."""

from functools import wraps
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Annotated

import typer
import yaml

from .artifacts import artifact_name, lock, output_path, record_directory, released_image
from .config import (ARTIFACT_DIR, DISK_SUFFIXES, IMAGE_SETTINGS, Component, Profile, Recipe,
                     catalog, download_releases, load_yaml, presets, resolve)
from .engine import (GIB, WINDOWS_DISK_RESERVE, WINDOWS_OVERLAY_MIN, cancellation,
                     doctor as check_host, resources, run_build, verify_artifact)
from .validation import check_disk, disk_info
from .discovery import local_images, previous_images
from .wizard import guided


app = typer.Typer(invoke_without_command=True, no_args_is_help=False,
                  pretty_exceptions_enable=False, help=__doc__)
show = typer.Typer(no_args_is_help=True)
app.add_typer(show, name="list", help="List starting images, download links, recipe profiles, and add-ons.")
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


def emit(value):
    typer.echo(json.dumps(value, indent=2))


@app.command()
@command
def doctor(architecture: Annotated[str, typer.Option(help="amd64 or arm64")] = "amd64"):
    """Check QEMU acceleration, prerequisites, and resources for a default build."""
    host = check_host(architecture)
    resources(root(), 2, 1536, 8)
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


@show.command()
@command
def profiles():
    """List profiles accepted by YAML recipes."""
    emit([value.model_dump(exclude_none=True) for value in presets(root() / "profiles", Profile).values()])


@show.command()
@command
def components():
    """List approved components for each adapter."""
    emit([value.model_dump(exclude_none=True) for family in ("linux", "windows") for value in
          presets(root() / "components" / family, Component).values()])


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


@app.command()
@command
def build(file: Annotated[Path | None, typer.Option("-f", "--file",
    help="Path to a YAML build recipe.")] = None):
    """Set up a Linux image interactively or build from a YAML recipe."""
    project = root(file)
    if file is not None:
        execute_plan(project, resolve(project, read_recipe(file)))
        return
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError("Use --file with a YAML build recipe in a script or CI job")
    interactive_build(project)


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
    with cancellation(), lock(project):
        windows = manifest.get("windows")
        runtime = windows or {"cpus": 2, "memory_mb": 1536}
        requirements = {"required_disk_bytes": WINDOWS_OVERLAY_MIN + WINDOWS_DISK_RESERVE} if windows else {}
        resources(project / "work", runtime["cpus"], runtime["memory_mb"],
                  (artifact["virtual_size"] + GIB - 1) // GIB, **requirements)
        emit(verify_artifact(
            project, image, artifact["format"], artifact["virtual_size"],
            installed=manifest["installed_packages"], expected_digest=artifact["sha256"],
            scratch=project / "work", firmware=host["tools"]["firmware"]["path"], windows=windows,
            adapter=manifest["source"]["adapter"], architecture=architecture, accelerator=host["accelerator"],
        ))
