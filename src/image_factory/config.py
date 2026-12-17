"""Read and resolve reviewed image build recipes."""

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Annotated, Literal, get_args
from urllib.parse import urlsplit

from pydantic import (
    BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, StrictBool, StrictInt, field_validator, model_validator,
)
import yaml


Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.-]{0,62}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Package = Annotated[str, StringConstraints(
    pattern=r"^[a-z0-9][a-z0-9+.-]*(?::amd64)?(?:=[a-zA-Z0-9][a-zA-Z0-9.+:~\-]*)?$"
)]
Adapter = Literal[
    "ubuntu-16.04", "ubuntu-18.04", "ubuntu-20.04", "ubuntu-22.04", "ubuntu-24.04",
    "ubuntu-25.10", "ubuntu-26.04", "ubuntu-26.10",
    "debian-12", "debian-13", "debian-14",
    "centos-stream-9", "centos-stream-10",
    "almalinux-8", "almalinux-9", "almalinux-10",
    "rocky-linux-8", "rocky-linux-9", "rocky-linux-10",
    "windows-server-2012", "windows-server-2012-r2", "windows-server-2016", "windows-server-2019",
    "windows-server-2022", "windows-server-2025",
]
DiskFormat = Literal["qcow2", "raw", "vdi", "vmdk"]
DiskOutput = Literal[DiskFormat, "img"]
DISK_FORMATS = get_args(DiskFormat)
DISK_SUFFIXES = tuple(f".{kind}" for kind in get_args(DiskOutput))
IMAGE_SETTINGS = "images/settings.yaml"
ARTIFACT_DIR = "images/artifacts"
OUTPUT_DIRS = (ARTIFACT_DIR, "outputs")
SourceKind = Literal["disk", "iso"]
SourceFormat = Literal[DiskFormat, "iso"]
Architecture = Literal["amd64", "arm64"]
Firmware = Literal["bios", "uefi"]
MANDATORY = ["cloud-init", "qemu-guest-agent"]
WINDOWS = "windows-server-2022"
WINDOWS_RELEASES = {
    "windows-server-2012": ("9200", "2k12"),
    "windows-server-2012-r2": ("9600", "2k12r2"),
    "windows-server-2016": ("14393", "2k16"),
    "windows-server-2019": ("17763", "2k19"),
    WINDOWS: ("20348", "2k22"),
    "windows-server-2025": ("26100", "2k25"),
}
RPM_DISTROS = {adapter: adapter.split("-")[0] for adapter in get_args(Adapter)
               if adapter.startswith(("centos-", "rocky-", "almalinux-"))}
LEGACY_UBUNTU = {"ubuntu-16.04", "ubuntu-18.04", "ubuntu-20.04"}
WINDOWS_COMPONENTS = ["virtio", "cloudbase-init", "qemu-guest-agent"]


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        pairs = self.construct_pairs(node, deep=deep)
        result = {}
        for key, value in pairs:
            if not isinstance(key, str) or key in result:
                raise ValueError(f"Invalid or duplicate YAML key: {key!r}")
            result[key] = value
        return result


def load_yaml(path):
    return yaml.load(path.read_text(), Loader=UniqueLoader)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class CatalogSource(StrictModel):
    type: Literal["catalog"]
    id: Slug
    sha256: Digest | None = None


class LocalSource(StrictModel):
    type: Literal["local"]
    path: str
    kind: SourceKind
    sha256: Digest | None = None


class URLSource(StrictModel):
    type: Literal["url"]
    url: str
    kind: SourceKind
    sha256: Digest


class LocalPackage(StrictModel):
    path: str
    sha256: Digest | None = None


class ApprovedFile(StrictModel):
    path: str
    sha256: Digest


class WindowsUpdates(StrictModel):
    os: ApprovedFile
    checkpoints: list[ApprovedFile] = Field(default_factory=list)
    dotnet: ApprovedFile
    os_revision: StrictInt = Field(ge=1)
    dotnet_package: Annotated[str, StringConstraints(
        pattern=r"^[a-zA-Z0-9_.~-]+$", max_length=256,
    )]

    @property
    def media(self):
        return [self.os, *self.checkpoints, self.dotnet]


class WindowsOptions(StrictModel):
    image_index: StrictInt = Field(ge=1, le=64)
    edition: Literal["ServerStandard", "ServerStandardEval", "ServerDatacenter", "ServerDatacenterEval"]
    virtio_iso: ApprovedFile
    cloudbase_init_msi: ApprovedFile
    guest_agent_msi: ApprovedFile | None = None
    disk_bus: Literal["virtio", "virtio-scsi"] = "virtio"
    firmware: Literal["bios", "uefi"] = "bios"
    secure_boot: StrictBool = False
    kms_host: Annotated[str, StringConstraints(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}(:[0-9]{1,5})?$",
    )] | None = None
    balloon: bool = False
    updates: WindowsUpdates | None = None


class Customization(StrictModel):
    components: list[Slug] = Field(default_factory=list)
    packages: list[Package] = Field(default_factory=list)
    local_packages: list[str | LocalPackage] = Field(default_factory=list)
    update_os: StrictBool = False


class Resources(StrictModel):
    cpus: StrictInt = Field(default=2, ge=1, le=64)
    memory_mb: StrictInt = Field(default=1536, ge=1024, le=131072)
    disk_size_gib: StrictInt = Field(default=8, ge=4, le=1024)


class Output(StrictModel):
    format: DiskOutput = "qcow2"

    @property
    def disk_format(self) -> DiskFormat:
        return "raw" if self.format == "img" else self.format


class Validation(StrictModel):
    boot_test: StrictBool = True


class Recipe(StrictModel):
    schema_version: Literal[1]
    name: Slug
    version: Slug
    source: Annotated[CatalogSource | LocalSource | URLSource, Field(discriminator="type")]
    adapter: Adapter
    architecture: Architecture | None = None
    profile: Slug | None = None
    customization: Customization = Field(default_factory=Customization)
    build: Resources = Field(default_factory=Resources)
    output: Output = Field(default_factory=Output)
    validation: Validation = Field(default_factory=Validation)
    windows: WindowsOptions | None = None
    resolved: "Resolution | None" = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Schema version must be the integer 1")
        return value


class Resolution(StrictModel):
    source_format: SourceFormat
    source_sha256: Digest
    architecture: Architecture = "amd64"
    firmware: Firmware = "bios"
    adapter_version: Literal[1] = 1
    components: dict[Slug, StrictInt]
    profile_version: StrictInt | None = None
    packages: list[Package]


class CatalogEntry(StrictModel):
    title: str | None = None
    description: str | None = None
    adapter: Adapter
    kind: SourceKind
    format: SourceFormat
    architecture: Architecture
    firmware: Firmware
    url: str
    sha256: Digest | None = None
    download_bytes: StrictInt | None = Field(default=None, gt=0)
    preview: StrictBool = False
    install_repository: str | None = None

    @model_validator(mode="after")
    def require_build_digest(self):
        if self.sha256 is None and not (self.preview and self.adapter in WINDOWS_RELEASES and self.kind == "iso"):
            raise ValueError("Build sources require a SHA-256 checksum")
        return self


class ImageGuide(StrictModel):
    title: str
    description: str
    url: str


class CatalogSettings(StrictModel):
    allowed_https_hosts: list[str]
    guides: dict[Slug, ImageGuide] = Field(default_factory=dict)


class Catalog(CatalogSettings):
    images: dict[Slug, CatalogEntry]


DownloadArchitecture = Literal["amd64", "arm64"]
SHA512Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{128}$")]


class ImageDownload(StrictModel):
    url: HttpUrl
    sha256: Digest | None = None
    sha512: SHA512Digest | None = None

    @model_validator(mode="after")
    def require_checksum(self):
        if self.sha256 is None and self.sha512 is None:
            raise ValueError("A download requires a SHA-256 or SHA-512 checksum")
        return self


class IsoDownload(ImageDownload):
    installer: Literal["server-minimized", "legacy-netboot", "boot", "minimal-iso", "netinst"]


class WindowsEvaluationIso(StrictModel):
    url: HttpUrl
    source_page: HttpUrl
    sha256: Digest | None = None
    installer: Literal["windows-server-evaluation"]


class ReleaseDownloads(StrictModel):
    status: Literal["testing"] | None = None
    cloud: dict[DownloadArchitecture, ImageDownload] = Field(default_factory=dict)
    iso: dict[DownloadArchitecture, IsoDownload | WindowsEvaluationIso] = Field(default_factory=dict)
    build_images: dict[Slug, CatalogEntry] = Field(default_factory=dict, exclude=True)


class Component(StrictModel):
    id: Slug
    title: str | None = None
    description: str | None = None
    version: StrictInt = Field(ge=1)
    supported_adapters: list[Adapter]
    packages: list[Package] = Field(default_factory=list)
    rpm_packages: list[Package] | None = None

    def packages_for(self, adapter):
        if adapter in RPM_DISTROS and self.rpm_packages is not None:
            return self.rpm_packages
        return self.packages


class Profile(Component):
    components: list[Slug] = Field(default_factory=list)


@dataclass
class Plan:
    recipe: Recipe
    source: dict
    packages: list[str]
    components: dict[str, int]
    profile_version: int | None
    local_packages: list[LocalPackage]

    def document(self):
        return {
            "recipe": self.recipe.model_dump(mode="json", exclude_none=True),
            "source": self.source,
            "packages": self.packages,
            "components": self.components,
            "profile_version": self.profile_version,
            "local_packages": [item.model_dump(exclude_none=True) for item in self.local_packages],
        }


def download_releases(root):
    directory = root / "images" / "sources"
    for path in sorted(directory.glob("*/*.yaml")):
        yield path, ReleaseDownloads.model_validate(load_yaml(path))


def catalog(root):
    settings = CatalogSettings.model_validate(load_yaml(root / IMAGE_SETTINGS))
    images = {}
    for path, release in download_releases(root):
        for identifier, entry in release.build_images.items():
            if identifier in images:
                raise ValueError(f"Duplicate catalog image {identifier!r} in {path}")
            images[identifier] = entry
    return Catalog(**settings.model_dump(), images=images)


def presets(directory, schema):
    entries = {}
    for path in sorted(directory.glob("*.yaml")):
        entry = schema.model_validate(load_yaml(path))
        if entry.id != path.stem:
            raise ValueError(f"ID must match filename in {path}")
        entries[entry.id] = entry
    return entries


def lookup(entries, identifier, label):
    if identifier not in entries:
        raise ValueError(f"Unknown {label} {identifier!r}. Run image-factory list {label}s.")
    return entries[identifier]


def check_url(url, allowed):
    value = urlsplit(url)
    if (value.scheme != "https" or value.netloc != value.hostname or value.hostname not in allowed
            or not value.path.startswith("/") or "?" in url or "#" in url
            or any(character.isspace() or ord(character) < 32 for character in url)
            or "\\" in url):
        raise ValueError("Use a direct HTTPS URL on an approved catalog host without credentials, query, or fragment")


def input_path(root, reference, allowed, suffixes):
    path = Path(reference)
    if ".." in path.parts or not path.name:
        raise ValueError(f"Invalid input path: {reference!r}")
    path = root / path
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise ValueError("Input must be inside the project workspace") from None
    if not any(relative.is_relative_to(parent) for parent in allowed):
        raise ValueError(f"Input must be under {', '.join(allowed)}")
    if path.resolve(strict=True) != path or not path.is_file() or path.suffix.lower() not in suffixes:
        raise ValueError(f"Expected a regular input file without symlinks: {reference!r}")
    return path


def linux_installer(adapter):
    if adapter in RPM_DISTROS:
        return "kickstart"
    if adapter.startswith("debian-") or adapter in LEGACY_UBUNTU:
        return "preseed"
    return "autoinstall"


def resolve(root, recipe):
    reviewed = catalog(root)
    source = recipe.source
    architecture = recipe.architecture or "amd64"
    metadata = {"kind": "disk", "architecture": architecture,
                "firmware": "uefi" if architecture == "arm64" else "bios",
                "adapter": recipe.adapter, "adapter_version": 1}
    if isinstance(source, CatalogSource):
        entry = lookup(reviewed.images, source.id, "image")
        if source.sha256 and entry.sha256 and source.sha256 != entry.sha256:
            raise ValueError("Catalog source checksum changed. Review the catalog entry before rebuilding.")
        if entry.sha256 is None and source.sha256 is None:
            raise ValueError("Set source.sha256 to the approved SHA-256 for this Windows Evaluation ISO")
        if entry.adapter != recipe.adapter:
            raise ValueError("Catalog image is incompatible with the recipe adapter")
        if recipe.architecture and recipe.architecture != entry.architecture:
            raise ValueError("Catalog image does not match the requested architecture")
        check_url(entry.url, reviewed.allowed_https_hosts)
        if entry.install_repository:
            check_url(entry.install_repository, reviewed.allowed_https_hosts)
        if entry.firmware != ("uefi" if entry.architecture == "arm64" else "bios"):
            raise ValueError("Catalog firmware is incompatible with the image architecture")
        metadata.update(entry.model_dump(exclude={"title", "description"}, exclude_none=True),
                        id=source.id, sha256=entry.sha256 or source.sha256)
    elif isinstance(source, URLSource):
        check_url(source.url, reviewed.allowed_https_hosts)
        metadata.update(kind=source.kind, url=source.url, sha256=source.sha256)
    else:
        if source.kind == "iso":
            path = input_path(root, source.path, ("inputs/images",), (".iso",))
        else:
            path = input_path(root, source.path, ("inputs/images", *OUTPUT_DIRS), DISK_SUFFIXES)
        if any(path.is_relative_to(root / folder) for folder in OUTPUT_DIRS):
            from .artifacts import output_path, released_image
            manifest, image = released_image(output_path(root, path), require_validated=True)
            if manifest["source"]["adapter"] != recipe.adapter:
                raise ValueError("Previous output is incompatible with the recipe adapter")
            if image != path:
                raise ValueError("Select the published image file from a completed output")
            architecture = manifest["source"].get("architecture", "amd64")
            if recipe.architecture and recipe.architecture != architecture:
                raise ValueError("Previous output does not match the requested architecture")
            metadata.update(architecture=architecture, firmware=manifest["source"].get("firmware", "bios"))
        metadata.update(kind=source.kind, path=path.relative_to(root).as_posix(), sha256=source.sha256)

    windows = recipe.adapter in WINDOWS_RELEASES
    rpm = recipe.adapter in RPM_DISTROS
    if windows:
        if metadata["architecture"] != "amd64":
            raise ValueError("Windows Server requires amd64")
        if metadata["kind"] != "iso" or isinstance(source, URLSource) or recipe.windows is None:
            raise ValueError("Windows Server requires a catalog or local installation ISO and approved media settings")
        if recipe.adapter == WINDOWS and isinstance(source, CatalogSource) and recipe.windows.edition != "ServerStandardEval":
            raise ValueError("Use ServerStandardEval with the Windows Server Evaluation ISO")
        if isinstance(source, CatalogSource) and not recipe.windows.edition.endswith("Eval"):
            raise ValueError("Use the Evaluation edition with a Windows Evaluation ISO")
        if isinstance(source, CatalogSource) and "download_bytes" not in metadata:
            raise ValueError("The Windows catalog ISO must include its download size")
        if recipe.build.memory_mb < 4096 or recipe.build.disk_size_gib < 32:
            raise ValueError("Windows Server requires at least 4096 MiB RAM and 32 GiB disk")
        if recipe.customization.packages:
            raise ValueError("Use approved local MSIs for Windows customization")
        if recipe.customization.update_os:
            raise ValueError("Use pinned windows.updates for Windows Server 2025 servicing")
        if not recipe.validation.boot_test:
            raise ValueError("Windows requires fresh boot validation")
        if recipe.windows.secure_boot and recipe.windows.firmware != "uefi":
            raise ValueError("Windows Secure Boot requires UEFI firmware")
        if recipe.windows.kms_host:
            if recipe.windows.edition.endswith("Eval"):
                raise ValueError("KMS activation requires licensed Windows Server media")
            _, separator, port = recipe.windows.kms_host.partition(":")
            if separator and not 1 <= int(port) <= 65535:
                raise ValueError("KMS port must be between 1 and 65535")
        metadata["firmware"] = recipe.windows.firmware
        for media, suffix in ((recipe.windows.virtio_iso, ".iso"),
                              (recipe.windows.cloudbase_init_msi, ".msi"),
                              (recipe.windows.guest_agent_msi, ".msi")):
            if media is not None:
                media.path = input_path(root, media.path, ("inputs/windows",), (suffix,)).relative_to(root).as_posix()
        updates = recipe.windows.updates
        if updates:
            if recipe.adapter != "windows-server-2025":
                raise ValueError("Pinned Windows updates require the Windows Server 2025 adapter")
            names = set()
            for media in updates.media:
                path = input_path(root, media.path, ("inputs/windows/updates",), (".msu",))
                if not re.fullmatch(r"[a-zA-Z0-9_.-]+", path.name) or path.name.casefold() in names:
                    raise ValueError("Windows update files require distinct MSU filenames without spaces")
                names.add(path.name.casefold())
                media.path = path.relative_to(root).as_posix()
    elif recipe.windows is not None:
        raise ValueError("Windows media settings require the Windows Server adapter")
    if metadata["kind"] == "iso":
        metadata["format"] = "iso"
        if not windows and (recipe.build.memory_mb < 3072 or recipe.build.disk_size_gib < 12):
            raise ValueError("Linux ISO installation requires at least 3072 MiB of RAM and 12 GiB of disk")
        if metadata.get("sha256") is None:
            raise ValueError("Specify the approved SHA-256 checksum for installation media")

    profile = None
    if recipe.profile:
        profile = lookup(presets(root / "profiles", Profile), recipe.profile, "profile")
        if recipe.adapter not in profile.supported_adapters:
            raise ValueError(f"Profile {profile.id} does not support {recipe.adapter}")
    family = "windows" if windows else "linux"
    components = presets(root / "components" / family, Component)
    required = WINDOWS_COMPONENTS if windows else MANDATORY
    selected = dict.fromkeys(required + (profile.components if profile else [])
                             + recipe.customization.components)
    packages = []
    for identifier in selected:
        component = lookup(components, identifier, "component")
        if recipe.adapter not in component.supported_adapters:
            raise ValueError(f"Component {identifier} does not support {recipe.adapter}")
        packages.extend(component.packages_for(recipe.adapter))
        selected[identifier] = component.version
    if profile:
        packages.extend(profile.packages_for(recipe.adapter))
    packages.extend(recipe.customization.packages)
    merged = {}
    for package in packages:
        name, _, version = package.partition("=")
        if rpm and ":" in name:
            raise ValueError("Use RPM package names without an APT architecture suffix")
        name = name.removesuffix(":amd64")
        old = merged.get(name)
        if old and "=" in old and version and old.split("=", 1)[1] != version:
            raise ValueError(f"Conflicting package versions for {name}")
        if not old or version:
            merged[name] = package

    local = {}
    for item in recipe.customization.local_packages:
        item = LocalPackage(path=item) if isinstance(item, str) else item
        if windows and not item.sha256:
            raise ValueError("Each Windows MSI requires an approved SHA-256 checksum")
        suffix = ".msi" if windows else ".rpm" if rpm else ".deb"
        path = input_path(root, item.path, ("inputs/packages",), (suffix,))
        ref = path.relative_to(root).as_posix()
        if ref in local and local[ref].sha256 != item.sha256:
            raise ValueError(f"Conflicting checksums for {ref}")
        local[ref] = LocalPackage(path=ref, sha256=item.sha256)
    if recipe.resolved and (
        recipe.resolved.components != selected
        or recipe.resolved.packages != list(merged.values())
        or recipe.resolved.profile_version != (profile.version if profile else None)
        or recipe.resolved.source_sha256 != metadata["sha256"]
        or metadata.get("format", recipe.resolved.source_format) != recipe.resolved.source_format
        or recipe.resolved.architecture != metadata["architecture"]
        or recipe.resolved.firmware != metadata["firmware"]
    ):
        raise ValueError("Saved recipe inputs differ from its resolved build. Review the updated definitions.")
    return Plan(recipe, metadata, list(merged.values()), selected,
                profile.version if profile else None, list(local.values()))
