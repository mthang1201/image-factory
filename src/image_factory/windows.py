"""Stage approved Windows media and verify the installed guest through config-drive."""

import json
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import subprocess
import time
import uuid

from .validation import sha256, stop_vm
from .config import WINDOWS_RELEASES


DRIVERS = {"viostor": "storage", "netkvm": "network", "vioserial": "serial"}


def copy_approved(root, reference, target):
    shutil.copyfile(root / reference.path, target, follow_symlinks=False)
    if target.is_symlink() or sha256(target) != reference.sha256:
        raise ValueError(f"Approved Windows media checksum does not match: {reference.path}")


def extract_virtio(iso, seed, inputs, driver_release="2k22"):
    command = ["isoinfo", "-i", iso]
    details = subprocess.check_output([*command, "-d"], text=True)
    if "Rock Ridge signatures" in details:
        command.append("-R")
    elif "Joliet with" in details:
        command.append("-J")
    listing = subprocess.check_output([*command, "-f"], text=True)
    for source, target in DRIVERS.items():
        destination = seed / "drivers" / target
        destination.mkdir(parents=True)
        prefix = f"/{source}/{driver_release}/amd64/"
        files = []
        for entry in listing.splitlines():
            item = entry.casefold()
            if not item.startswith(prefix):
                continue
            filename = PurePosixPath(item).name.split(";", 1)[0]
            if re.fullmatch(r"[a-z0-9_.-]+\.(cat|dll|exe|inf|sys)", filename):
                files.append(filename)
                with (destination / filename).open("wb") as output:
                    subprocess.run([*command, "-x", entry], stdout=output, check=True)
        if not {".cat", ".inf", ".sys"}.issubset({Path(name).suffix for name in files}):
            raise ValueError(f"VirtIO ISO must contain signed {driver_release} amd64 {source} drivers")
    for entry in listing.splitlines():
        if entry.casefold().split(";", 1)[0] == "/guest-agent/qemu-ga-x86_64.msi":
            with (inputs / "01-guest-agent.msi").open("wb") as output:
                subprocess.run([*command, "-x", entry], stdout=output, check=True)
            return
    raise ValueError("VirtIO ISO does not contain the x64 QEMU guest agent MSI")


def prepare_windows(root, template, scratch, plan):
    if not shutil.which("isoinfo"):
        raise ValueError("Install isoinfo to read the approved VirtIO driver ISO")
    recipe = plan.recipe
    settings = recipe.windows
    seed = scratch / "windows-seed"
    inputs = seed / "payload"
    inputs.mkdir(parents=True)
    iso = scratch / "virtio.iso"
    copy_approved(root, settings.virtio_iso, iso)
    build_number, driver_release = WINDOWS_RELEASES[recipe.adapter]
    extract_virtio(iso, seed, inputs, driver_release)
    iso.unlink()
    copy_approved(root, settings.cloudbase_init_msi, inputs / "02-cloudbase.msi")
    for index, item in enumerate(plan.local_packages):
        copy_approved(root, item, inputs / f"03-package-{index:03}.msi")
    shutil.copyfile(template / "finalize.ps1", inputs / "finalize.ps1")
    shutil.copyfile(template / "bootstrap.ps1", seed / "bootstrap.ps1")
    (inputs / "settings.json").write_text(json.dumps({"edition": settings.edition, "build_number": build_number}))
    password = "Aa1!" + secrets.token_hex(32)
    answer = (template / "Autounattend.xml.tpl").read_text()
    (seed / "Autounattend.xml").write_text(
        answer.replace("@PASSWORD@", password).replace("@INDEX@", str(settings.image_index)))
    return {"seed_dir": str(seed), "winrm_password": password}


def boot_windows(image, directory, disk_format, packages, firmware, *, template, settings,
                 disk_reserve, overlay_min):
    if not shutil.which("prlimit"):
        raise ValueError("Install prlimit to bound the Windows validation overlay")
    overlay_limit = shutil.disk_usage(directory).free - disk_reserve
    if overlay_limit < overlay_min:
        raise ValueError("Insufficient disk for the Windows validation overlay and host reserve")
    identifier = str(uuid.uuid4())
    nonce = secrets.token_hex(16)
    data = directory / "openstack/latest"
    data.mkdir(parents=True)
    (data / "meta_data.json").write_text(json.dumps({
        "uuid": identifier, "hostname": "factory-" + nonce[:7], "name": "factory-" + nonce[:7],
    }))
    inventory = dict(entry.split("=", 1) for entry in packages)
    script = (template / "boot-check.ps1").read_text()
    (data / "user_data").write_text(
        script.replace("@EXPECTED@", json.dumps(inventory)).replace("@NONCE@", nonce)
        .replace("@EDITION@", settings["edition"])
        .replace("@BUILD@", settings.get("build_number", "20348")))
    subprocess.run(["genisoimage", "-quiet", "-o", "seed.iso", "-V", "config-2",
                    "-J", "-r", "-graft-points", "openstack=openstack"], cwd=directory, check=True)
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", disk_format,
                    "-b", image, "overlay.qcow2"], cwd=directory, check=True)
    vm = subprocess.Popen([
        "prlimit", f"--fsize={overlay_limit}:{overlay_limit}", "--",
        "qemu-system-x86_64", "-bios", firmware, "-machine", "pc,accel=kvm", "-cpu", "host",
        "-m", str(settings["memory_mb"]), "-smp", str(settings["cpus"]), "-boot", "c",
        "-display", "none", "-monitor", "none", "-serial", "file:guest.log",
        "-drive", "file=overlay.qcow2,format=qcow2,if=virtio", "-cdrom", "seed.iso",
        "-netdev", "user,id=net0,restrict=on", "-device", "virtio-net-pci,netdev=net0",
        "-device", "virtio-serial-pci", "-chardev", "null,id=agent",
        "-device", "virtserialport,chardev=agent,name=org.qemu.guest_agent.0",
    ], cwd=directory, stdin=subprocess.DEVNULL)
    try:
        log = directory / "guest.log"
        deadline = time.monotonic() + 900
        prefix = f"IMAGE_FACTORY_READY {nonce} "
        while time.monotonic() < deadline:
            if vm.poll() is not None:
                raise RuntimeError(f"Windows validation VM exited with status {vm.returncode}")
            if log.exists():
                with log.open("rb") as stream:
                    stream.seek(max(0, log.stat().st_size - 65536))
                    output = stream.read().decode("ascii", errors="replace")
                for line in output.splitlines(keepends=True):
                    if line.startswith(prefix) and line.endswith("\n"):
                        result = json.loads(line[len(prefix):])
                        if result.get("error"):
                            raise ValueError(f"Windows guest verification failed: {result['error']}")
                        if result["hostname"].lower() != "factory-" + nonce[:7]:
                            raise ValueError("Unexpected Windows guest hostname")
                        if not re.fullmatch(r"S-1-5-21-\d+-\d+-\d+", result["machine_sid"]):
                            raise ValueError("Windows guest verification returned an invalid machine SID")
                        return {"instance_id": identifier, "hostname": result["hostname"].lower(),
                                "machine_sid": result["machine_sid"]}
            time.sleep(3)
        raise TimeoutError("Windows did not report successful config-drive initialization within 15 minutes")
    finally:
        stop_vm(vm)
