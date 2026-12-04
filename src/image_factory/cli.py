"""Operator commands for planning, building, and validating VM images."""

from functools import wraps
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Annotated

import questionary
import typer
import yaml

from .artifacts import lock, output_path, released_image
from .config import Component, Profile, Recipe, catalog, load_yaml, presets, resolve
from .engine import (GIB, WINDOWS_DISK_RESERVE, WINDOWS_OVERLAY_MIN, cancellation,
                     doctor as check_host, resources, run_build, verify_artifact)
from .validation import check_disk, disk_info


app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False, help=__doc__)
show = typer.Typer(no_args_is_help=True)
app.add_typer(show, name="list", help="List reviewed profiles, components, and image sources.")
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


def root():
    return Path(os.environ.get("IMAGE_FACTORY_ROOT", ".")).resolve()


def emit(value):
    typer.echo(json.dumps(value, indent=2))


def discover(project, folder, suffixes):
    top = project / folder
    if top.resolve() != top:
        return []
    return [path for path in sorted(top.rglob("*"))
            if path.suffix.lower() in suffixes and path.is_file() and path.resolve() == path]


def local_images(project):
    return discover(project, "inputs/images", {".img", ".qcow2", ".raw", ".iso"})


def previous_images(project, adapter=None):
    for path in discover(project, "outputs", {".qcow2", ".raw"}):
        try:
            manifest, image = released_image(path.parent)
            if (path == image and manifest["validation"] == "passed"
                    and (adapter is None or manifest["source"]["adapter"] == adapter)):
                yield path
        except (ValueError, OSError, KeyError):
            continue


@app.command()
@command
def doctor():
    """Check KVM, prerequisites, and resources for a default build."""
    host = check_host()
    resources(root(), 2, 1536, 8)
    emit(host)


@show.command()
@command
def images():
    """List catalog images and candidate files on this worker."""
    project = root()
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
    emit({"catalog": {key: entry.model_dump() for key, entry in catalog(project).images.items()},
          "local": files})


@show.command()
@command
def profiles():
    """List compatible profiles and package presets."""
    emit([value.model_dump() for value in presets(root() / "profiles", Profile).values()])


@show.command()
@command
def components():
    """List approved components for each adapter."""
    emit([value.model_dump() for family in ("linux", "windows") for value in
          presets(root() / "components" / family, Component).values()])


def read_recipe(file):
    return Recipe.model_validate(load_yaml(file))


def ask(prompt):
    answer = prompt.unsafe_ask()
    if answer is None:
        raise KeyboardInterrupt
    return answer


def guided(project):
    reviewed = catalog(project)
    mode = ask(questionary.select("Source type", choices=[
        "Catalog", "Local file", "HTTPS URL", "Previous validated output"]))
    if mode == "Catalog":
        identifier = ask(questionary.select("Catalog image", choices=list(reviewed.images)))
        source = {"type": "catalog", "id": identifier}
        kind = reviewed.images[identifier].kind
    elif mode == "HTTPS URL":
        kind = ask(questionary.select("Source media", choices=["disk", "iso"]))
        source = {"type": "url", "kind": kind,
                  "url": ask(questionary.text("Direct HTTPS URL")),
                  "sha256": ask(questionary.text("Trusted SHA-256 checksum"))}
    else:
        previous = mode == "Previous validated output"
        choices = [str(path.relative_to(project)) for path in
                   (previous_images(project, "ubuntu-24.04") if previous else local_images(project))]
        if choices:
            if not previous:
                choices.append("Enter path")
            path = ask(questionary.select("Source image", choices=choices))
        elif previous:
            raise ValueError("No previous validated outputs found")
        else:
            path = "Enter path"
        if path == "Enter path":
            path = ask(questionary.text("Image path under inputs/images/"))
        kind = "iso" if Path(path).suffix.lower() == ".iso" else "disk"
        source = {"type": "local", "kind": kind, "path": path}
        if kind == "iso":
            source["sha256"] = ask(questionary.text("Trusted SHA-256 checksum"))

    choices = [item.id for item in presets(project / "profiles", Profile).values()
               if "ubuntu-24.04" in item.supported_adapters]
    profile = ask(questionary.select("Profile", choices=choices,
                                     default="developer"))
    identifiers = list(presets(project / "components/linux", Component))
    selected = ask(questionary.checkbox("Additional components", choices=identifiers)) if identifiers else []
    packages = ask(questionary.text("Additional APT packages (space-separated)")).split()
    found = [str(path.relative_to(project))
             for path in discover(project, "inputs/packages", {".deb"})]
    local = ask(questionary.checkbox("Approved local DEBs", choices=found)) if found else []
    return Recipe.model_validate({
        "schema_version": 1, "source": source, "adapter": "ubuntu-24.04",
        "profile": profile, "customization": {"components": selected, "packages": packages,
                                             "local_packages": local},
        "name": ask(questionary.text("Image name", default="ubuntu-custom")),
        "version": ask(questionary.text("Image version", default="1.0.0")),
        "output": {"format": ask(questionary.select("Output format", choices=["qcow2", "raw"]))},
        "build": {"cpus": int(ask(questionary.text("vCPUs", default="2"))),
                  "memory_mb": int(ask(questionary.text("RAM (MiB)", default="3072" if kind == "iso" else "1536"))),
                  "disk_size_gib": int(ask(questionary.text("Disk size (GiB)", default="14" if kind == "iso" else "8")))},
    })


def show_plan(project, plan):
    emit({**plan.document(), "output_directory": str(
        project / "outputs" / plan.recipe.name / plan.recipe.version / "<build-id>"),
          "boot_validation": "required" if plan.recipe.validation.boot_test else "disabled"})


@app.command()
@command
def plan(file: RecipeFile):
    """Resolve a saved recipe without acquiring or booting the source."""
    project = root()
    show_plan(project, resolve(project, read_recipe(file)))


def build_recipe(project, recipe, interactive=False):
    resolved = resolve(project, recipe)
    if interactive:
        show_plan(project, resolved)
        if not ask(questionary.confirm("Build this image?", default=False)):
            raise KeyboardInterrupt
    destination, result = run_build(project, resolved)
    typer.echo(f"{result['status']}: {destination / ('image.' + recipe.output.format)}")


@app.command()
@command
def build(file: Annotated[Path | None, typer.Option("-f", "--file",
    help="Path to a YAML build recipe.")] = None):
    """Build a saved recipe or start the interactive setup."""
    project = root()
    if file is None and not sys.stdin.isatty():
        raise ValueError("Pass --file with a recipe when running without a terminal")
    recipe = read_recipe(file) if file else guided(project)
    build_recipe(project, recipe, interactive=file is None)


@app.command()
@command
def rebuild(file: Path):
    """Build a new image from a saved recipe."""
    project = root()
    build_recipe(project, read_recipe(file))


@app.command()
@command
def validate(output: Path):
    """Verify a completed output and repeat two fresh KVM boots."""
    project = root()
    manifest, image = released_image(output_path(project, output))
    artifact = manifest["artifact"]
    host = check_host()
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
        ))
