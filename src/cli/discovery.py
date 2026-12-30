"""Find eligible input files and completed images."""

from .artifacts import released_image
from .config import (ARTIFACT_DIR, DISK_SUFFIXES, IMAGE_INPUT_DIR, IMAGE_SOURCES_DIR, LEGACY_ARTIFACT_DIR,
                     LINUX_IMAGE_DIR, WINDOWS_RELEASES, normalize_adapter)


def discover(project, folder, suffixes, *, exclude=None):
    top = project / folder
    if top.resolve() != top:
        return []
    excluded = project / exclude if exclude is not None else None
    return [path for path in sorted(top.rglob("*"))
            if (excluded is None or not path.is_relative_to(excluded))
            and path.suffix.lower() in suffixes and path.is_file() and path.resolve() == path]


def local_images(project, *, linux_only=False):
    suffixes = (*DISK_SUFFIXES, ".iso")
    if linux_only:
        return discover(project, LINUX_IMAGE_DIR, suffixes)
    return discover(project, IMAGE_INPUT_DIR, suffixes, exclude=IMAGE_SOURCES_DIR)


def previous_images(project, adapter=None, *, linux_only=False):
    artifacts = project / LEGACY_ARTIFACT_DIR
    flat = sorted(artifacts.glob("*")) if artifacts.resolve() == artifacts else []
    for path in [*flat, *discover(project, ARTIFACT_DIR, DISK_SUFFIXES)]:
        if path.suffix not in DISK_SUFFIXES or not path.is_file() or path.is_symlink():
            continue
        try:
            manifest, _ = released_image(path, require_validated=True)
            recorded = normalize_adapter(manifest["source"]["adapter"])
            if linux_only and recorded in WINDOWS_RELEASES:
                continue
            if adapter is None or recorded == adapter:
                yield path
        except (ValueError, OSError, KeyError):
            continue
