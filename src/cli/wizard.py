"""Interactive Linux build setup."""

import asyncio
from pathlib import PurePosixPath

from prompt_toolkit.application import get_app_session
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from pydantic import TypeAdapter
import questionary
from questionary.prompts.common import InquirerControl
import typer
import yaml

from .artifacts import artifact_name, released_image
from .config import (
    ARTIFACT_DIR, COMPONENTS_DIR, DISK_SUFFIXES, HOST_PACKAGES_DIR, IMAGE_SETTINGS, LINUX_IMAGE_DIR, MANDATORY, PACKAGES_DIR,
    RPM_DISTROS, WINDOWS_RELEASES, Component, Digest, Package, Recipe, Slug,
    catalog, check_url, download_releases, input_path, normalize_adapter, presets, release_images, resolve,
)
from .discovery import discover, local_images, previous_images
from .download_queue import download_queue
from .saved_software import SavedSoftware, load_preset, preset_names, save_preset


ADAPTER = "ubuntu-autoinstall"
LINUX_ADAPTER_CHOICES = (
    ("Ubuntu 22.04+ (autoinstall)", "ubuntu-autoinstall"),
    ("Debian / Ubuntu 20.04 and older (preseed)", "debian-preseed"),
    ("RHEL / CentOS / Rocky / AlmaLinux (kickstart)", "rhel-kickstart"),
)
BACK = object()
CHOICE = questionary.Choice
STYLE = questionary.Style([
    ("qmark", "fg:ansicyan bold"),
    ("question", "bold"),
    ("pointer", "fg:ansicyan bold"),
    ("highlighted", "fg:ansicyan bold"),
    ("selected", "fg:ansigreen"),
    ("answer", "fg:ansicyan"),
    ("instruction", "fg:ansibrightblack"),
])


def ask(prompt):
    bindings = KeyBindings()

    @bindings.add("escape", eager=True)
    def go_back(event):
        event.app.exit(result=BACK)

    original = prompt.application.key_bindings
    prompt.application.key_bindings = merge_key_bindings([original, bindings]) if original else bindings
    prompt.application.erase_when_done = True
    answer = prompt.unsafe_ask()
    if answer is None:
        raise KeyboardInterrupt
    return answer


def select(label, choices, default=None, *, back=True):
    options = [*choices, CHOICE("Back", BACK)] if back else choices
    available = [item.value if isinstance(item, CHOICE) else item for item in options
                 if not isinstance(item, questionary.Separator) and
                 (not isinstance(item, CHOICE) or not item.disabled)]
    if default not in available:
        default = None
    return questionary.select(label, choices=options, default=default, style=STYLE,
                              instruction="↑/↓ Move · Enter Select · Esc Back")


def field(label, value="", hint="Esc Back", validate=None, *, inline_hint=False):
    instruction = f"{hint}\n›" if inline_hint else f"\n{hint}\n›"
    return questionary.text(label, default=str(value), qmark="", instruction=instruction,
                            validate=validate, style=STYLE)


def checklist(label, items, selected, *, action="Save", enter_highlighted=False):
    choices = [CHOICE(title, identifier, checked=identifier in selected, description=description)
               for identifier, title, description in items]
    prompt = questionary.checkbox(label, choices=choices, style=STYLE,
                                  use_jk_keys=False, use_search_filter=True,
                                  instruction=f"Type to filter · ↑/↓ Move · Space Toggle · Enter {action} · Esc Back")
    if enter_highlighted:
        control = next(item for item in prompt.application.layout.find_all_controls()
                       if isinstance(item, InquirerControl))
        bindings = KeyBindings()

        @bindings.add("enter", eager=True)
        def submit(event):
            values = [choice.value for choice in control.get_selected_values()]
            if not values:
                if control.search_filter and not control.found_in_search:
                    event.app.output.bell()
                    return
                values.append(control.get_pointed_at().value)
            event.app.exit(result=values)

        prompt.application.key_bindings = merge_key_bindings([prompt.application.key_bindings, bindings])
    return prompt


def valid_type(annotation, message):
    adapter = TypeAdapter(annotation)

    def validate(value):
        try:
            adapter.validate_python(value)
        except ValueError:
            return message
        return True

    return validate


def valid_integer(minimum, maximum):
    def validate(value):
        try:
            if minimum <= int(value) <= maximum:
                return True
        except ValueError:
            pass
        return f"Enter a whole number from {minimum} to {maximum}."

    return validate


def edit(previous, steps, read_prompt=None):
    """Return a complete section, or the original settings when leaving it."""
    read_prompt = read_prompt or ask
    draft = dict(previous)
    index = 0
    while index >= 0:
        visible = steps(draft)
        if index == len(visible):
            return draft
        key, make_prompt = visible[index]
        answer = read_prompt(make_prompt())
        if answer is BACK:
            index -= 1
        else:
            draft[key] = answer
            index += 1
    return previous


class Setup:
    def __init__(self, project, terminal):
        self.project = project
        self.terminal = terminal
        self.notice = None
        reviewed = catalog(project)
        self.images = reviewed.images
        self.guides = reviewed.guides
        self.hosts = reviewed.allowed_https_hosts
        self.all_components = presets(project / COMPONENTS_DIR / "linux", Component)
        self.source = {"mode": "catalog"}
        self.output = {"name": "ubuntu-custom", "version": "1.0.0", "format": "qcow2"}
        self.resources = {}
        self.set_software_defaults()

    def show_notice(self, text, *, error=False):
        self.notice = (text, typer.colors.RED if error else None)

    def prompt(self, question, *, hint=None):
        self.terminal.cursor_goto(0, 0)
        self.terminal.erase_screen()
        self.terminal.flush()
        typer.secho("Image Factory", fg=typer.colors.CYAN, bold=True)
        if self.notice is not None:
            message, color = self.notice
            self.notice = None
            typer.secho(message, fg=color)
        elif hint:
            typer.echo(hint)
        typer.echo()
        return ask(question)

    @property
    def adapter(self):
        if self.source["mode"] == "catalog" and self.source.get("catalog_id"):
            return self.images[self.source["catalog_id"]].adapter
        if self.source["mode"] == "previous" and self.source.get("previous_path"):
            manifest, _ = released_image(self.project / self.source["previous_path"], require_validated=True)
            return normalize_adapter(manifest["source"]["adapter"])
        return self.source.get("adapter", ADAPTER)

    def set_software_defaults(self):
        adapter = self.adapter
        self.components = {key: value for key, value in self.all_components.items() if adapter in value.supported_adapters}
        self.software = {"components": [], "packages": "", "local_packages": [], "update_os": False}
        self.software_preset = None

    def software_selection(self):
        return SavedSoftware.model_validate({**self.software, "packages": self.software["packages"].split()})

    def software_label(self):
        selected = self.software_selection()
        count = len(selected.components) + len(selected.packages) + len(selected.local_packages)
        name = self.software_preset or "Custom"
        return f"{name} · {count} selected" if count else name

    def edit_software(self):
        while True:
            names = preset_names(self.project, self.adapter)
            action = self.prompt(select("Software", [
                *(CHOICE(package, disabled="Included automatically") for package in MANDATORY),
                CHOICE("Custom", "custom", description="Choose optional software and packages."),
                CHOICE("Load preset", "load", disabled=None if names else "No saved presets for this image"),
                CHOICE("Save as preset", "save", description="Save the current software choices for another build."),
            ]))
            if action is BACK:
                return
            if action == "custom":
                updated = edit(self.software, self.software_steps, self.prompt)
                if updated != self.software:
                    self.software = updated
                    self.software_preset = None
                continue
            try:
                if action == "save":
                    valid_name = valid_type(Slug, "Use lowercase letters, numbers, dots or hyphens.")
                    name = self.prompt(field("Preset name", hint="For example, web-server · Esc Back", validate=valid_name))
                    if name is BACK:
                        continue
                    save_preset(self.project, self.adapter, name, self.software_selection())
                    self.show_notice(f"Saved preset {name!r}.")
                else:
                    name = self.prompt(select("Load a software preset", names, self.software_preset))
                    if name is BACK:
                        continue
                    saved = load_preset(self.project, self.adapter, name)
                    incompatible = [item for item in saved.components if item not in self.components]
                    if incompatible:
                        raise ValueError(f"Preset includes unavailable components: {', '.join(incompatible)}")
                    self.software = {**saved.model_dump(), "packages": " ".join(saved.packages)}
                    self.show_notice(f"Loaded preset {name!r}.")
                self.software_preset = name
            except (ValueError, OSError, yaml.YAMLError) as error:
                self.show_notice(str(error), error=True)

    def browse_downloads(self, *, build_only=False):
        build_sources = {(entry.kind, entry.architecture, entry.url, entry.sha256): identifier
                         for identifier, entry in self.images.items()}
        groups = {}
        for path, release in download_releases(self.project):
            choices = []
            for kind, title, media in (("iso", "ISO", release.iso), ("disk", "Cloud disk", release.cloud)):
                for architecture, image in media.items():
                    identifier = build_sources.get((kind, architecture, str(image.url), image.sha256))
                    windows = identifier is not None and self.images[identifier].adapter in WINDOWS_RELEASES
                    if build_only and (identifier is None or windows):
                        continue
                    extension = PurePosixPath(image.url.path or "").suffix if kind == "disk" else ""
                    label = f"{title} {extension}".strip() + f" · {architecture}"
                    availability = "Download only"
                    if identifier:
                        availability = "CLI build" if windows else "Build source"
                        if self.images[identifier].preview:
                            availability += " (preview)"
                    choices.append(CHOICE(f"{label} · {availability}", (label, image, identifier)))
            if choices:
                groups.setdefault(path.parent.name, {})[path.stem] = (release.status, choices)

        if not groups:
            self.show_notice("No build images in the catalog." if build_only else "No download links in the catalog.")
            return

        def steps(draft):
            prompts = [("distribution", lambda: select("Choose a distribution", sorted(groups), draft.get("distribution")))]
            distribution = draft.get("distribution")
            if distribution is None:
                return prompts

            releases = groups[distribution]
            versions = sorted(releases, key=lambda version: tuple(
                int(part) if part.isdecimal() else -1 for part in version.split(".")
            ), reverse=True)
            versions = [CHOICE(f"{version} ({releases[version][0]})" if releases[version][0] else version, version)
                        for version in versions]
            prompts.append(("version", lambda: select("Choose a version", versions, draft.get("version"))))
            release = releases.get(draft.get("version"))
            if release is None:
                return prompts

            _, choices = release
            prompts.append(("image", lambda: select("Choose an image", choices)))
            return prompts

        selected = edit({}, steps, self.prompt)
        if not selected:
            return
        label, image, identifier = selected["image"]
        if identifier:
            notice = f"Selected {selected['distribution']} {selected['version']} · {label} as starting image."
            if self.images[identifier].preview:
                notice += "\nPreview source. Review its package selections before starting the build."
            self.show_notice(notice)
            return identifier
        details = image.model_dump(exclude_none=True)
        lines = [f"{selected['distribution']} {selected['version']} · {label}",
                 "Download only. Choose an entry marked Build source for this build.", str(image.url)]
        for key, title in (("sha256", "SHA-256"), ("sha512", "SHA-512"), ("source_page", "Source page")):
            if key in details:
                lines.append(f"{title}  {details[key]}")
        self.show_notice("\n".join(lines))

    def download_images(self):
        release_media = {item.source_key: item for item in release_images(self.project)}
        targets = {}
        items = []
        for identifier, entry in sorted(self.images.items()):
            media = release_media.pop((entry.kind, entry.architecture, entry.url, entry.sha256), None)
            target = media.identifier if entry.sha256 is None and media else identifier
            targets[identifier] = target
            label = f"{identifier} · {entry.format.upper()}"
            details = entry.title or ""
            if entry.download_bytes is not None:
                details += f" · {entry.download_bytes / 1024**2:,.0f} MiB"
            if entry.sha256 is None:
                label += " · No catalog checksum" if media else " · SHA-256 required"
            items.append((identifier, label, details))
        for media in release_media.values():
            identifier = media.identifier
            targets[identifier] = identifier
            label = f"{media.distribution} {media.version} · {media.kind.upper()} · {media.architecture}"
            if media.image.sha256 is None and getattr(media.image, "sha512", None) is None:
                label += " · No catalog checksum"
            items.append((identifier, label, str(media.image.url)))
        if not items:
            self.show_notice("No images in the download catalog.")
            return
        selected = self.prompt(checklist("Choose images to download", items, (), action="Download",
                                         enter_highlighted=True))
        if selected is BACK:
            return

        selection = {}
        for identifier in selected:
            target = targets[identifier]
            entry = self.images.get(target)
            override = None
            if entry and entry.sha256 is None:
                override = self.prompt(field(f"Approved SHA-256 for {identifier}",
                                             validate=valid_type(Digest, "Enter 64 lowercase hexadecimal characters")))
                if override is BACK:
                    return
            selection[target] = override

        self.terminal.quit_alternate_screen()
        self.terminal.flush()
        try:
            results = asyncio.run(download_queue(self.project, selection))
            for identifier in selection:
                success, message = results[identifier]
                if success:
                    typer.echo(f"{identifier} → {message}")
                else:
                    typer.secho(f"{identifier} · {message}", fg=typer.colors.RED)
            typer.pause("Press any key to return to the menu …")
        finally:
            self.terminal.enter_alternate_screen()
            self.terminal.flush()

    def edit_source(self):
        choices = [
            CHOICE("Image catalog", ("build-image", None),
                   description="Choose a base image supported by the build wizard."),
            CHOICE("Browse image downloads", ("downloads", None),
                   description="Look up image URLs and checksums by distribution and architecture."),
            CHOICE("Local file", ("local", None), description=f"Use a Linux disk or ISO from {LINUX_IMAGE_DIR}/."),
            CHOICE("Download URL", ("url", None), description="Use an approved Linux HTTPS URL and SHA-256 checksum."),
            CHOICE("Previous build", ("previous", None),
                   disabled=None if next(previous_images(self.project, linux_only=True), None) else "No validated Linux builds",
                   description="Use a validated Linux image."),
        ]
        choices.extend(CHOICE(guide.title, ("guide", key), description=guide.description)
                       for key, guide in self.guides.items())
        current = (self.source["mode"], self.source.get("catalog_id"))
        while True:
            selected = self.prompt(select("Choose a starting image", choices, current))
            if selected is BACK:
                return
            mode, key = selected
            if mode in {"build-image", "downloads"}:
                key = self.browse_downloads(build_only=mode == "build-image")
                if key is None:
                    return
                mode = "catalog"
            if mode == "catalog":
                next_source = {"mode": mode, "catalog_id": key}
                break
            if mode == "guide":
                guide = self.guides[key]
                self.show_notice(f"{guide.title}\n{guide.description}\n{guide.url}")
                return
            initial = self.source if mode == self.source["mode"] else {"mode": mode}
            next_source = edit(initial, self.source_steps, self.prompt)
            if next_source is not initial:
                break
            current = selected

        if mode == "catalog" and self.images[key].adapter in WINDOWS_RELEASES:
            entry = self.images[key]
            lines = [entry.title or key, f"Catalog source: {key}",
                     "See Build Windows Server 2022 in README.md for the image-factory build command."]
            lines.append(f"Installer SHA-256: {entry.sha256}" if entry.sha256 else
                         "Use the approved SHA-256 for the Windows ISO.")
            build_number, driver_release = WINDOWS_RELEASES[entry.adapter]
            lines.append(f"Use {driver_release}/amd64 VirtIO drivers and guest agents compatible with build {build_number}.")
            self.show_notice("\n".join(lines))
            return
        previous_adapter = self.adapter
        previously_iso = self.uses_iso()
        self.source = next_source
        if self.adapter != previous_adapter:
            if self.output["name"] in {"ubuntu-custom", previous_adapter + "-custom"}:
                self.output["name"] = "ubuntu-custom" if self.adapter == ADAPTER else self.adapter + "-custom"
            self.set_software_defaults()
            self.resources = {}
        elif not previously_iso and self.uses_iso():
            for setting, minimum in (("memory_mb", 3072), ("disk_size_gib", 12)):
                if setting in self.resources and int(self.resources[setting]) < minimum:
                    del self.resources[setting]

    def source_steps(self, draft):
        steps = []
        mode = draft["mode"]
        adapter_choices = [CHOICE(label, value) for label, value in LINUX_ADAPTER_CHOICES]
        if mode == "url":
            steps.extend([
                ("adapter", lambda: select("Linux adapter", adapter_choices, draft.get("adapter", self.adapter))),
                ("url_kind", lambda: select("File type", [CHOICE("Bootable disk image", "disk"),
                                                        CHOICE("Installation ISO", "iso")],
                                            draft.get("url_kind", "disk"))),
                ("url", lambda: field("Image download URL", draft.get("url", ""), validate=self.valid_url)),
                ("url_sha256", lambda: self.checksum(draft.get("url_sha256", ""))),
            ])
        elif mode == "previous":
            previous = [str(path.relative_to(self.project)) for path in previous_images(self.project, linux_only=True)]
            if not previous:
                raise ValueError("No validated Linux builds are available.")
            steps.append(("previous_path", lambda: select("Validated Linux image", previous,
                                                         draft.get("previous_path"))))
        else:
            steps.append(("adapter", lambda: select("Linux adapter", adapter_choices, draft.get("adapter", self.adapter))))
            local = [str(path.relative_to(self.project)) for path in local_images(self.project, linux_only=True)]
            local_choice = draft.get("local_choice")
            if local:
                choices = [*local, CHOICE("Enter a path", "manual")]
                steps.append(("local_choice", lambda: select("Local image", choices, local_choice)))
            if not local or local_choice == "manual":
                steps.append(("local_path", lambda: field("Local disk or ISO path", draft.get("local_path", ""),
                                                         f"Under {LINUX_IMAGE_DIR}/ · Esc Back", self.valid_local)))
            if self.local_path(draft).lower().endswith(".iso"):
                steps.append(("local_sha256", lambda: self.checksum(draft.get("local_sha256", ""))))
        return steps

    @staticmethod
    def local_path(draft):
        choice = draft.get("local_choice")
        return choice if choice and choice != "manual" else draft.get("local_path", "")

    def valid_url(self, value):
        try:
            check_url(value, self.hosts)
        except ValueError:
            return f"Enter a direct HTTPS URL on a host approved in {IMAGE_SETTINGS}."
        return True

    def valid_local(self, value):
        try:
            input_path(self.project, value, (LINUX_IMAGE_DIR,), (*DISK_SUFFIXES, ".iso"))
        except (ValueError, OSError):
            return f"Choose an existing disk or ISO under {LINUX_IMAGE_DIR}/ without symlinks."
        return True

    @staticmethod
    def checksum(value):
        return field("Source SHA-256", value, "64 lowercase hexadecimal characters · Esc Back",
                     valid_type(Digest, "Enter the source's 64-character SHA-256 checksum."))

    def selected_source(self):
        data = self.source
        mode = data["mode"]
        if mode == "catalog" and data.get("catalog_id"):
            return {"type": "catalog", "id": data["catalog_id"]}
        if mode == "url" and data.get("url_sha256"):
            return {"type": "url", "kind": data["url_kind"], "url": data["url"], "sha256": data["url_sha256"]}
        if mode == "previous" and data.get("previous_path"):
            return {"type": "local", "kind": "disk", "path": data["previous_path"]}
        if mode == "local" and (path := self.local_path(data)):
            result = {"type": "local", "kind": "iso" if path.lower().endswith(".iso") else "disk", "path": path}
            if result["kind"] == "iso":
                result["sha256"] = data["local_sha256"]
            return result
        return None

    def source_label(self):
        source = self.selected_source()
        if source is None:
            return "Choose an image"
        if source["type"] == "catalog":
            return self.images[source["id"]].title or source["id"]
        return source.get("path") or source["url"]

    def uses_iso(self):
        source = self.selected_source()
        if not source:
            return False
        return (self.images[source["id"]].kind == "iso" if source["type"] == "catalog"
                else source["kind"] == "iso")

    def software_steps(self, data):
        add_ons = [(item.id, item.title or item.id, item.description or ", ".join(item.packages_for(self.adapter)))
                   for item in self.components.values() if item.id not in MANDATORY]
        steps = []
        if add_ons:
            steps.append(("components", lambda: checklist("Optional software", add_ons, data["components"])))
        rpm = self.adapter in RPM_DISTROS
        manager = "DNF" if rpm else "APT"
        packages_valid = valid_type(list[Package], "Enter package names separated by spaces.")
        steps.append(("packages", lambda: field(f"Extra {manager} packages", data["packages"],
                                               "Separate names with spaces or leave blank · Esc Back",
                                               lambda value: packages_valid(value.split()))))
        suffix = ".rpm" if rpm else ".deb"
        local = [str(path.relative_to(self.project))
                 for path in discover(self.project, PACKAGES_DIR, {suffix}, exclude=HOST_PACKAGES_DIR)]
        package_items = [(path, path, None) for path in local]
        package_items.extend((path, path, "File unavailable. Deselect it or restore it before building.")
                             for path in data["local_packages"] if path not in local)
        if package_items:
            steps.append(("local_packages", lambda: checklist(f"Local {suffix[1:].upper()} packages",
                                                              package_items, data["local_packages"])))
        return steps

    def output_steps(self, data):
        slug = valid_type(Slug, "Use lowercase letters, numbers, dots or hyphens.")
        return [
            ("name", lambda: field("Image name", data["name"], validate=slug, inline_hint=True)),
            ("version", lambda: field("Image version", data["version"], validate=slug, inline_hint=True)),
            ("format", lambda: select("Disk format", [
                CHOICE("QCOW2 (.qcow2)", "qcow2", description="Sparse QEMU disk."),
                CHOICE("RAW (.raw)", "raw", description="Flat disk for tools that require RAW."),
                CHOICE("IMG (.img)", "img", description="RAW disk with an .img filename."),
                CHOICE("VDI (.vdi)", "vdi", description="VirtualBox virtual hard disk."),
                CHOICE("VMDK (.vmdk)", "vmdk", description="Single-file VMware Workstation or Fusion disk."),
            ], data["format"])),
        ]

    def vm_settings(self):
        defaults = {"cpus": 2, "memory_mb": 3072 if self.uses_iso() else 1536,
                    "disk_size_gib": 20 if self.adapter in RPM_DISTROS else 14 if self.uses_iso() else 8}
        return {**defaults, **self.resources}

    def resource_steps(self, data):
        settings = {**self.vm_settings(), **data}
        fields = [
            ("cpus", "Build VM vCPUs", "CPU cores for the temporary build VM", 1, 64),
            ("memory_mb", "Build VM memory (MiB)", "RAM for the temporary build VM",
             3072 if self.uses_iso() else 1024, 131072),
            ("disk_size_gib", "Image disk capacity (GiB)", "Virtual size of the output disk",
             12 if self.uses_iso() else 4, 1024),
        ]
        return [(key, lambda key=key, label=label, hint=hint, low=low, high=high:
                 field(label, settings[key], f"{hint} · Esc Back", valid_integer(low, high)))
                for key, label, hint, low, high in fields]

    def review(self):
        while True:
            source = self.selected_source()
            if source is None:
                action = self.prompt(select("Review and build\nNo starting image is set.", [
                    CHOICE("Choose a starting image", "source"),
                    CHOICE("Back to setup", BACK),
                ], default=BACK, back=False))
                if action is BACK:
                    return None
                self.edit_source()
                continue
            try:
                plan = self.review_plan(source)
            except (ValueError, OSError) as error:
                self.prompt(select(f"Review and build\n{error}", [CHOICE("Back to setup", BACK)], back=False))
                return None
            action = self.review_action(plan)
            if action == "advanced":
                self.resources = edit(self.resources, self.resource_steps, self.prompt)
            else:
                return plan if action == "build" else None

    def review_plan(self, source):
        recipe = Recipe.model_validate({
            "schema_version": 1,
            "source": source,
            "adapter": self.adapter,
            "customization": self.software_selection().model_dump(),
            "name": self.output["name"], "version": self.output["version"],
            "output": {"format": self.output["format"]},
            "build": {key: int(value) for key, value in self.vm_settings().items()},
        })
        return resolve(self.project, recipe)

    def review_action(self, plan):
        recipe = plan.recipe
        vm = recipe.build
        rows = {
            "Starting image": self.source_label(),
            "Software": self.software_label(),
            ("DNF packages" if self.adapter in RPM_DISTROS else "APT packages"): ", ".join(plan.packages),
            "Local packages": ", ".join(item.path for item in plan.local_packages) or "None",
            "Build VM": f"{vm.cpus} vCPU · {vm.memory_mb} MiB RAM",
            "Image disk": f"{vm.disk_size_gib} GiB virtual capacity",
            "Output": f"{ARTIFACT_DIR}/{artifact_name(recipe, architecture=plan.source['architecture'])}",
            "Boot validation": "Required",
        }
        summary = "\n".join(f"  {label:<16}  {value}" for label, value in rows.items())
        return self.prompt(select(f"Review your image\n{summary}\n\nReady to build?", [
            CHOICE("Back to setup", BACK),
            CHOICE("Build image", "build", description="Fetch the selected source and install the chosen packages."),
            CHOICE("Advanced build settings", "advanced", description="Change build CPU, RAM, or output disk capacity."),
        ], default=BACK, back=False))


def guided(project):
    terminal = get_app_session().output
    terminal.enter_alternate_screen()
    terminal.flush()
    try:
        return run_setup(Setup(project, terminal))
    finally:
        terminal.quit_alternate_screen()
        terminal.flush()


def run_setup(setup):
    while True:
        output = setup.output
        selected = setup.prompt(select("Build setup", [
            CHOICE("Starting image", "source", description=setup.source_label()),
            CHOICE("Software", "software", description=setup.software_label()),
            CHOICE("Image name and format", "output",
                   description=f"{output['name']} · {output['version']} · {output['format'].upper()}"),
            CHOICE("Review and build", "review", description="Check the final settings before starting."),
            CHOICE("Download images", "download", description="Cache ISOs or cloud disks for offline use."),
            CHOICE("Exit", BACK),
        ], back=False), hint="Build a VM image. Choose a section to change its settings.")
        if selected is BACK:
            return None
        if selected == "source":
            setup.edit_source()
        elif selected == "software":
            setup.edit_software()
        elif selected == "review":
            if (plan := setup.review()) is not None:
                return plan
        elif selected == "download":
            setup.download_images()
        else:
            setup.output = edit(setup.output, setup.output_steps, setup.prompt)
