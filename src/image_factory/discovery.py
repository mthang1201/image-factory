"""Find eligible input files and completed images."""

from .artifacts import released_image
from .config import ARTIFACT_DIR, DISK_SUFFIXES


def discover(project, folder, suffixes):
    top = project / folder
    if top.resolve() != top:
        return []
    return [path for path in sorted(top.rglob("*"))
            if path.suffix.lower() in suffixes and path.is_file() and path.resolve() == path]


def local_images(project):
    return discover(project, "inputs/images", (*DISK_SUFFIXES, ".iso"))


def previous_images(project, adapter=None):
    artifacts = project / ARTIFACT_DIR
    flat = sorted(artifacts.glob("*")) if artifacts.resolve() == artifacts else []
    for path in [*flat, *discover(project, "outputs", DISK_SUFFIXES)]:
        if path.suffix not in DISK_SUFFIXES or not path.is_file() or path.is_symlink():
            continue
        try:
            manifest, _ = released_image(path, require_validated=True)
            if adapter is None or manifest["source"]["adapter"] == adapter:
                yield path
        except (ValueError, OSError, KeyError):
            continue
