"""Inspect standalone disks and boot disposable overlays on the worker."""

import hashlib
import json
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import uuid

from .config import DISK_FORMATS
from .progress import heartbeat, report


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def disk_info(path):
    return json.loads(subprocess.check_output(["qemu-img", "info", "--output=json", path]))


def check_disk(info, expected_format=None, expected_size=None):
    details = info.get("format-specific", {}).get("data", {})
    if (info["format"] not in DISK_FORMATS or info.get("backing-filename")
            or info.get("full-backing-filename") or info.get("encrypted")
            or details.get("data-file") or details.get("encrypt") or details.get("corrupt")
            or details.get("dirty-flag") or info.get("dirty-flag")):
        raise ValueError("Expected a standalone, unencrypted QCOW2, RAW, VDI or VMDK disk")
    if info["format"] == "vmdk":
        extents = details.get("extents", [])
        if (details.get("create-type") != "monolithicSparse" or len(extents) != 1
                or not info.get("filename") or extents[0].get("filename") != info["filename"]):
            raise ValueError("Expected a standalone, single-file monolithicSparse VMDK disk")
    if expected_format is not None and info["format"] != expected_format:
        raise ValueError(f"Expected disk format {expected_format}")
    if expected_size is not None and info["virtual-size"] != expected_size:
        raise ValueError(f"Expected virtual size {expected_size} bytes")
    return info


VALIDATION_PORT_SLOTS = 64
GUEST_CHECK_STDERR_LIMIT = 2000


def allocate_port(slot=None):
    if slot is not None:
        base = 20000 + (slot % VALIDATION_PORT_SLOTS) * 32
        for candidate in range(base, base + 32):
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1", candidate))
                    return candidate
                except OSError:
                    continue
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def boot(image, directory, disk_format, packages, firmware, *,
         family="apt", architecture="amd64", accelerator="kvm", slot=None):
    instance = f"iid-test-{uuid.uuid4()}"
    key = directory / "key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test",
                    "-f", key], check=True)
    public = key.with_suffix(".pub").read_text().strip()
    (directory / "meta-data").write_text(f"instance-id: {instance}\nlocal-hostname: factory-test\n")
    username = "factory-test"
    (directory / "user-data").write_text(
        "#cloud-config\n"
        "users:\n"
        f"  - name: {username}\n"
        "    lock_passwd: true\n"
        "    shell: /bin/bash\n"
        "    sudo: 'ALL=(ALL) NOPASSWD:ALL'\n"
        "    ssh_authorized_keys:\n"
        f"      - {public}\n"
    )
    subprocess.run(["genisoimage", "-quiet", "-o", "seed.iso", "-V", "CIDATA",
                    "-J", "-r", "meta-data", "user-data"], cwd=directory, check=True)
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", disk_format,
                    "-b", image, "overlay.qcow2"], cwd=directory, check=True)
    port = allocate_port(slot)

    emulated = accelerator == "tcg"
    ssh = ["ssh", "-F", "/dev/null", "-i", str(key), "-p", str(port),
           "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
           "-o", f"ConnectTimeout={10 if emulated else 3}", "-o", "StrictHostKeyChecking=accept-new",
           "-o", f"UserKnownHostsFile={directory}/known_hosts", f"{username}@127.0.0.1"]
    bios = ["-bios", firmware] if firmware else []
    network_device = "virtio-net-pci,netdev=net0"
    if architecture == "arm64":
        binary, machine = "qemu-system-aarch64", "virt"
        network_device += ",romfile="
        drives = [
            "-drive", "file=overlay.qcow2,format=qcow2,if=none,id=os",
            "-device", "virtio-blk-pci,drive=os,bootindex=0",
            "-device", "virtio-scsi-pci,id=scsi0",
            "-drive", "file=seed.iso,format=raw,if=none,id=seed,media=cdrom,readonly=on",
            "-device", "scsi-cd,bus=scsi0.0,drive=seed",
        ]
    else:
        binary, machine = "qemu-system-x86_64", "pc"
        drives = ["-boot", "c", "-drive", "file=overlay.qcow2,format=qcow2,if=virtio", "-cdrom", "seed.iso"]
    cpu = "max" if emulated else "host"
    vm = subprocess.Popen([
        binary, *bios, "-machine", f"{machine},accel={accelerator}", "-cpu", cpu,
        "-m", "1536", "-smp", "2", "-display", "none", "-monitor", "none",
        "-serial", "none", "-no-reboot", *drives,
        "-netdev", f"user,id=net0,restrict=on,hostfwd=tcp:127.0.0.1:{port}-:22",
        "-device", network_device, "-device", "virtio-serial-pci",
        "-chardev", "null,id=agent", "-device", "virtserialport,chardev=agent,name=org.qemu.guest_agent.0"
    ], cwd=directory, stdin=subprocess.DEVNULL)
    try:
        boot_timeout = 600 if emulated else 300
        deadline = time.monotonic() + boot_timeout
        while time.monotonic() < deadline:
            if vm.poll() is not None:
                raise RuntimeError(f"QEMU exited during startup with status {vm.returncode}")
            try:
                ready = subprocess.run(ssh + ["true"], stdin=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, timeout=20 if emulated else 10)
                if ready.returncode == 0:
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(2)
        else:
            raise TimeoutError(f"Fresh NoCloud SSH access timed out after {boot_timeout // 60} minutes")
        script = Path(__file__).with_name("guest-check.sh").read_text()
        key_material = public.split()[1]
        # SSH passes its remote command through the guest shell.
        remote = shlex.join(["sudo", "sh", "-s", "--", instance, key_material,
                             username, family, *packages])
        while True:
            result = subprocess.run(ssh + [remote],
                                    input=script, text=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=180)
            if result.returncode == 255 and vm.poll() is None and time.monotonic() < deadline:
                time.sleep(2)
                continue
            if result.stderr:
                sys.stderr.write(result.stderr)
                sys.stderr.flush()
            if result.returncode == 0:
                break
            detail = (result.stderr or "").strip()
            if len(detail) > GUEST_CHECK_STDERR_LIMIT:
                detail = "..." + detail[-GUEST_CHECK_STDERR_LIMIT:]
            message = f"Guest validation failed with exit status {result.returncode}"
            if detail:
                message = f"{message}: {detail}"
            raise RuntimeError(message)
        machine, host_key = result.stdout.strip().splitlines()
        if not re.fullmatch(r"[0-9a-f]{32}", machine) or not host_key.startswith("SHA256:"):
            raise ValueError("Invalid machine ID or SSH host fingerprint")
        return {"instance_id": instance, "machine_id": machine, "host_key": host_key}
    finally:
        stop_vm(vm)


def stop_vm(vm):
    if vm.poll() is None:
        vm.terminate()
        try:
            vm.wait(timeout=10)
        except subprocess.TimeoutExpired:
            vm.kill()
            vm.wait()


def validate(image, disk_format, size, *, boot_test=True, packages=(), expected_digest=None,
             scratch=None, firmware=None, boot_guest=None, identity_fields=("machine_id", "host_key")):
    report("Checking the output disk and SHA-256 checksum")
    check_disk(disk_info(image), disk_format, size)
    if disk_format in {"qcow2", "vdi", "vmdk"}:
        subprocess.run(["qemu-img", "check", "-q", "-f", disk_format, image], check=True)
    original = sha256(image)
    if expected_digest and original != expected_digest:
        raise ValueError("Artifact checksum does not match the build manifest")
    if not boot_test:
        return {"status": "unvalidated", "reason": "Boot test disabled by recipe",
                "sha256": original}
    clones = []
    for number in (1, 2):
        with heartbeat(f"Starting fresh boot {number}/2",
                       lambda elapsed: f"Waiting for fresh boot {number}/2 · {elapsed:.0f}s elapsed"):
            with tempfile.TemporaryDirectory(dir=scratch or image.parent) as directory:
                clones.append((boot_guest or boot)(image, Path(directory), disk_format, packages, firmware))
        report(f"Fresh boot {number}/2 passed")
    for field in identity_fields:
        if clones[0][field] == clones[1][field]:
            raise ValueError(f"Clones share the same {field}")
    if sha256(image) != original:
        raise ValueError("Artifact digest changed during boot verification")
    return {"status": "passed", "sha256": original, "clones": clones}
