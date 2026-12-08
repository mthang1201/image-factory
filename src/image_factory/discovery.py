"""Find eligible input files and completed images."""

from .artifacts import released_image
from .config import DISK_SUFFIXES


def discover(project, folder, suffixes):
    top = project / folder
    if top.resolve() != top:
        return []
    return [path for path in sorted(top.rglob("*"))
            if path.suffix.lower() in suffixes and path.is_file() and path.resolve() == path]


def local_images(project):
    return discover(project, "inputs/images", (*DISK_SUFFIXES, ".iso"))


def previous_images(project, adapter=None):
    for path in discover(project, "outputs", DISK_SUFFIXES):
        try:
            manifest, image = released_image(path.parent)
            if (path == image and manifest["validation"] == "passed"
                    and (adapter is None or manifest["source"]["adapter"] == adapter)):
                yield path
        except (ValueError, OSError, KeyError):
            continue
