"""Store interactive software selections for reuse in the workspace."""

from pathlib import Path
from tempfile import NamedTemporaryFile
import os

from pydantic import Field, TypeAdapter
import yaml

from .artifacts import directory
from .config import Customization, Slug, TEMP_DIR, load_yaml


class SavedSoftware(Customization):
    local_packages: list[str] = Field(default_factory=list)


def preset_directory(project, adapter):
    return project / "software-presets" / adapter


def preset_names(project, adapter):
    folder = preset_directory(project, adapter)
    if folder.resolve() != folder:
        return []
    return [path.stem for path in sorted(folder.glob("*.yaml")) if path.is_file() and not path.is_symlink()]


def preset_file(project, adapter, name):
    TypeAdapter(Slug).validate_python(name)
    return preset_directory(project, adapter) / f"{name}.yaml"


def load_preset(project, adapter, name):
    path = preset_file(project, adapter, name)
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"Could not find a regular preset file for {name!r}.")
    return SavedSoftware.model_validate(load_yaml(path))


def save_preset(project, adapter, name, software):
    path = preset_file(project, adapter, name)
    directory(path.parent)
    scratch = directory(project / TEMP_DIR)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=scratch, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            yaml.safe_dump(software.model_dump(exclude_defaults=True), pending, sort_keys=False)
            pending.close()
            os.link(temporary, path)
        except FileExistsError:
            raise ValueError(f"A preset named {name!r} already exists. Choose a different name.") from None
        finally:
            temporary.unlink(missing_ok=True)
