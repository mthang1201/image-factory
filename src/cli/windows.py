"""Stage approved Windows media and verify the installed guest through config-drive."""

import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import socket
import subprocess
import time
import uuid

from .config import WINDOWS_RELEASES
from .validation import sha256, stop_vm


def copy_approved(root, reference, target):
    shutil.copyfile(root / reference.path, target, follow_symlinks=False)
    if target.is_symlink() or sha256(target) != reference.sha256:
        raise ValueError(f"Approved Windows media checksum does not match: {reference.path}")


def extract_virtio(iso, seed, inputs, driver_release="2k22", disk_bus="virtio", balloon=False,
                   bundled_agent=True):
    command = ["isoinfo", "-i", iso]
    details = subprocess.check_output([*command, "-d"], text=True)
    if "Rock Ridge signatures" in details:
        command.append("-R")
    elif "Joliet with" in details:
        command.append("-J")
    listing = subprocess.check_output([*command, "-f"], text=True).splitlines()
    storage = "vioscsi" if disk_bus == "virtio-scsi" else "viostor"
    drivers = {storage: "storage", "netkvm": "network", "vioserial": "serial"}
    if balloon:
        drivers["balloon"] = "balloon"
    for source, target in drivers.items():
        if target == "storage" and driver_release in {"2k12", "2k12r2"}:
            destination = seed / "$WinPEDriver$"
        else:
            destination = seed / "drivers" / target
        destination.mkdir(parents=True)
        prefix = f"/{source}/{driver_release}/amd64/"
        files = []
        for entry in listing:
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
        if source == "balloon" and "blnsvr.exe" not in files:
            raise ValueError(f"VirtIO ISO must contain {driver_release} amd64 Balloon/blnsvr.exe")
    if not bundled_agent:
        return
    for entry in listing:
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
    extract_virtio(iso, seed, inputs, driver_release, settings.disk_bus, settings.balloon,
                   settings.guest_agent_msi is None)
    iso.unlink()
    if settings.guest_agent_msi:
        copy_approved(root, settings.guest_agent_msi, inputs / "01-guest-agent.msi")
    copy_approved(root, settings.cloudbase_init_msi, inputs / "02-cloudbase.msi")
    updates = settings.updates
    if updates:
        os_updates = seed / "updates" / "os"
        dotnet_updates = seed / "updates" / "dotnet"
        os_updates.mkdir(parents=True)
        dotnet_updates.mkdir()
        for index, reference in enumerate(updates.checkpoints):
            copy_approved(root, reference, os_updates / f"checkpoint-{index:03}.msu")
        copy_approved(root, updates.os, os_updates / "os.msu")
        copy_approved(root, updates.dotnet, dotnet_updates / "dotnet.msu")
        shutil.copyfile(template / "verify-updates.ps1", inputs / "verify-updates.ps1")
    for index, item in enumerate(plan.local_packages):
        copy_approved(root, item, inputs / f"03-package-{index:03}.msi")
    shutil.copyfile(template / "finalize.ps1", inputs / "finalize.ps1")
    shutil.copyfile(template / "bootstrap.ps1", seed / "bootstrap.ps1")
    (inputs / "settings.json").write_text(json.dumps({
        "edition": settings.edition, "build_number": build_number, "balloon": settings.balloon,
        "firmware": settings.firmware, "secure_boot": settings.secure_boot,
        "kms_host": settings.kms_host,
        "updates": {
            "os_revision": updates.os_revision,
            "dotnet_package": updates.dotnet_package,
        } if updates else None,
    }))
    password = "Aa1!" + secrets.token_hex(32)
    answer = (template / "Autounattend.xml.tpl").read_text()
    # Older Setup treats missing paths as fatal and discovers the boot driver
    # in $WinPEDriver$ at the root of the provisioning CD instead.
    driver_paths = "" if driver_release in {"2k12", "2k12r2"} else (
        template / "WinPE-DriverPaths.xml.tpl"
    ).read_text()
    answer = answer.replace("@WINPE_DRIVER_PATHS@", driver_paths)
    if settings.firmware == "uefi":
        msr_size = 128 if int(build_number) < 14393 else 16
        partitions = f"""
            <CreatePartition wcm:action="add">
              <Order>1</Order><Type>EFI</Type><Size>260</Size>
            </CreatePartition>
            <CreatePartition wcm:action="add">
              <Order>2</Order><Type>MSR</Type><Size>{msr_size}</Size>
            </CreatePartition>
            <CreatePartition wcm:action="add">
              <Order>3</Order><Type>Primary</Type><Extend>true</Extend>
            </CreatePartition>"""
        modify = """
            <ModifyPartition wcm:action="add">
              <Order>1</Order><PartitionID>1</PartitionID><Format>FAT32</Format><Label>System</Label>
            </ModifyPartition>
            <ModifyPartition wcm:action="add">
              <Order>2</Order><PartitionID>3</PartitionID><Format>NTFS</Format><Label>Windows</Label><Letter>C</Letter>
            </ModifyPartition>"""
        os_partition = "3"
    else:
        partitions = """
            <CreatePartition wcm:action="add">
              <Order>1</Order><Type>Primary</Type><Extend>true</Extend>
            </CreatePartition>"""
        modify = """
            <ModifyPartition wcm:action="add">
              <Order>1</Order><PartitionID>1</PartitionID><Active>true</Active><Format>NTFS</Format><Label>Windows</Label>
            </ModifyPartition>"""
        os_partition = "1"
    answer = (answer.replace("@PARTITIONS@", partitions)
              .replace("@MODIFY_PARTITIONS@", modify).replace("@OS_PARTITION@", os_partition))
    # Keep one interactive logon after the MSI restart for the Sysprep task.
    # A serviced build also restarts after the OS and .NET updates.
    logon_count = "4" if updates else "2"
    (seed / "Autounattend.xml").write_text(
        answer.replace("@PASSWORD@", password).replace("@INDEX@", str(settings.image_index))
        .replace("@LOGON_COUNT@", logon_count))
    return {"seed_dir": str(seed), "winrm_password": password,
            "disk_bus": settings.disk_bus, "balloon": settings.balloon,
            "apply_updates": updates is not None}


def windows_cpu(accelerator, build_number):
    if accelerator != "tcg":
        return "host,hv_relaxed,hv_vapic,hv_spinlocks=0x1fff,hv_time"
    if build_number == WINDOWS_RELEASES["windows-server-2025"][0]:
        # Server 2025 needs SSE4.2 and POPCNT and can stall with the TCG max model.
        return "Nehalem"
    # The Server 2022 installer stalls after its logo with the TCG max model.
    return "qemu64" if build_number == WINDOWS_RELEASES["windows-server-2022"][0] else "max"


def guest_agent_ready(directory):
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(3)
            # Use the directory descriptor to stay within the Unix socket path limit.
            connection.connect(f"/proc/self/fd/{directory_fd}/agent.sock")
            connection.sendall(b'{"execute":"guest-ping"}\n')
            with connection.makefile("rb") as response:
                return json.loads(response.readline(65536)) == {"return": {}}
    except (OSError, ValueError):
        return False
    finally:
        os.close(directory_fd)


def boot_windows(image, directory, disk_format, packages, firmware, *, template, settings,
                 disk_reserve, overlay_min, accelerator="kvm", reserved_disk=0):
    if not shutil.which("prlimit"):
        raise ValueError("Install prlimit to bound the Windows validation overlay")
    reserved = reserved_disk() if callable(reserved_disk) else reserved_disk
    overlay_limit = shutil.disk_usage(directory).free - reserved - disk_reserve
    if overlay_limit < overlay_min:
        raise ValueError("Insufficient disk for the Windows validation overlay and host reserve")
    identifier = str(uuid.uuid4())
    nonce = secrets.token_hex(16)
    password = "Aa1!" + secrets.token_hex(24)
    expanded_size = settings.get("disk_size_gib", 32) + 8
    guest_checks = settings.get("guest_checks", False)
    data = directory / "openstack/latest"
    data.mkdir(parents=True)
    (data / "meta_data.json").write_text(json.dumps({
        "uuid": identifier, "hostname": "factory-" + nonce[:7], "name": "factory-" + nonce[:7],
        "meta": {"admin_pass": password},
    }))
    inventory = dict(entry.split("=", 1) for entry in packages)
    script = (template / "boot-check.ps1").read_text()
    update_check = ""
    if updates := settings.get("updates"):
        verifier = (template / "verify-updates.ps1").read_text()
        revision = int(updates["os_revision"])
        package = updates["dotnet_package"].replace("'", "''")
        update_check = (
            f"{verifier}\n"
            f"Assert-ImageFactoryUpdates {revision} '{package}'"
        )
    script = script.replace("@UPDATE_CHECK@", update_check)
    (data / "user_data").write_text(
        script.replace("@EXPECTED@", json.dumps(inventory)).replace("@NONCE@", nonce)
        .replace("@EDITION@", settings["edition"])
        .replace("@BUILD@", settings.get("build_number", "20348"))
        .replace("@BALLOON@", "$true" if settings.get("balloon") else "$false")
        .replace("@GUEST_CHECKS@", "$true" if guest_checks else "$false")
        .replace("@PARTITION_STYLE@", "GPT" if settings.get("firmware") == "uefi" else "MBR")
        .replace("@SECURE_BOOT@", "$true" if settings.get("secure_boot") else "$false")
        .replace("@STORAGE_DRIVER@", "vioscsi" if settings.get("disk_bus") == "virtio-scsi" else "viostor")
        .replace("@CLOUD_PASSWORD@", password)
        .replace("@MIN_SYSTEM_BYTES@", str((expanded_size - 1) * 1024**3)))
    subprocess.run(["genisoimage", "-quiet", "-o", "seed.iso", "-V", "config-2",
                    "-J", "-r", "-graft-points", "openstack=openstack"], cwd=directory, check=True)
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", disk_format,
                    "-b", image, "overlay.qcow2", *([f"{expanded_size}G"] if guest_checks else [])],
                   cwd=directory, check=True)
    cpu = windows_cpu(accelerator, settings.get("build_number", "20348"))
    timeout_minutes = 45 if accelerator == "tcg" else 30
    if settings.get("disk_bus") == "virtio-scsi":
        disk = ["-drive", "file=overlay.qcow2,format=qcow2,if=none,id=drive0",
                "-device", "virtio-scsi-pci,id=scsi0", "-device", "scsi-hd,bus=scsi0.0,drive=drive0"]
    else:
        disk = ["-drive", "file=overlay.qcow2,format=qcow2,if=virtio"]
    balloon = ["-device", "virtio-balloon-pci"] if settings.get("balloon") else []
    firmware_args = ["-bios", firmware]
    if settings.get("firmware") == "uefi":
        shutil.copyfile(settings["efi_firmware_vars"], directory / "uefi-vars.fd")
        firmware_args = [
            "-drive", f"if=pflash,unit=0,format=raw,readonly=on,file={settings['efi_firmware_code']}",
            "-drive", "if=pflash,unit=1,format=raw,file=uefi-vars.fd",
        ]
    if settings.get("secure_boot"):
        firmware_args.extend(["-global", "driver=cfi.pflash01,property=secure,value=on"])
    machine = "q35" if settings.get("secure_boot") else "pc"
    vm = subprocess.Popen([
        "prlimit", f"--fsize={overlay_limit}:{overlay_limit}", "--",
        "qemu-system-x86_64", *firmware_args, "-machine", f"{machine},accel={accelerator}", "-cpu", cpu,
        "-m", str(settings["memory_mb"]), "-smp", str(settings["cpus"]), "-boot", "c",
        "-display", "none", "-monitor", "none", "-serial", "file:guest.log",
        *disk, "-cdrom", "seed.iso",
        "-netdev", "user,id=net0,restrict=on", "-device", "virtio-net-pci,netdev=net0",
        "-device", "virtio-serial-pci", "-chardev", "socket,id=agent,path=agent.sock,server=on,wait=off",
        "-device", "virtserialport,chardev=agent,name=org.qemu.guest_agent.0", *balloon,
    ], cwd=directory, stdin=subprocess.DEVNULL)
    try:
        log = directory / "guest.log"
        deadline = time.monotonic() + timeout_minutes * 60
        prefix = f"IMAGE_FACTORY_READY {nonce} "
        reported = False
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
                        reported = True
                        if guest_checks and not guest_agent_ready(directory):
                            break
                        identity = {"instance_id": identifier, "hostname": result["hostname"].lower(),
                                    "machine_sid": result["machine_sid"]}
                        if guest_checks:
                            identity.update(guest_agent="passed", metadata_password="passed",
                                            system_partition_bytes=result["system_partition_bytes"])
                        return identity
            time.sleep(3)
        if reported:
            raise TimeoutError("QEMU guest agent did not answer guest-ping")
        raise TimeoutError(
            f"Windows did not report successful config-drive initialization within {timeout_minutes} minutes")
    finally:
        stop_vm(vm)
