packer {
  required_version = "= 1.14.2"
  required_plugins {
    qemu = {
      source  = "github.com/hashicorp/qemu"
      version = "= 1.1.8"
    }
  }
}

variable "source_image" {
  type        = string
  description = "Absolute path to the verified Linux installation ISO."
}

variable "work_dir" {
  type        = string
  description = "Unique private absolute directory containing the ephemeral build key."
}

variable "source_sha256" {
  type = string
}

variable "inputs_dir" {
  type    = string
  default = ""
}

variable "firmware" {
  type    = string
  default = ""
}

variable "accelerator" {
  type    = string
  default = "kvm"
}

variable "architecture" {
  type    = string
  default = "amd64"
}

variable "guest_family" {
  type    = string
  default = "apt"
}

variable "installer" {
  type    = string
  default = "autoinstall"
}

variable "bios_bootloader" {
  type    = string
  default = "isolinux"
}

variable "autoinstall_minimal_source" {
  type    = bool
  default = true
}

variable "install_repository" {
  type    = string
  default = ""
}

variable "output_format" {
  type    = string
  default = "qcow2"
}

variable "disk_size_gib" {
  type    = number
  default = 8
}

variable "cpus" {
  type    = number
  default = 2
}

variable "memory_mb" {
  type    = number
  default = 1536
}

variable "vnc_port_min" {
  type    = number
  default = 5900
}

variable "vnc_port_max" {
  type    = number
  default = 6000
}

variable "host_port_min" {
  type    = number
  default = 2222
}

variable "host_port_max" {
  type    = number
  default = 4444
}

variable "http_port_min" {
  type    = number
  default = 8000
}

variable "http_port_max" {
  type    = number
  default = 9000
}

locals {
  arm        = var.architecture == "arm64"
  console    = local.arm ? "ttyAMA0" : "ttyS0"
  answer_url = "http://10.0.2.2:{{ .HTTPPort }}"
  preseed    = "auto=true priority=critical netcfg/choose_interface=auto ipv6.disable=1 url=${local.answer_url}/preseed.cfg --- console=${local.console},115200n8"
  auto = [
    "c<wait>",
    "linux /casper/vmlinuz autoinstall console=${local.console},115200n8 ---<enter><wait>",
    "initrd /casper/initrd<enter><wait>",
    "boot<enter>",
  ]
  bios = {
    preseed = ["<esc><wait>", "install ${local.preseed}<enter>"]
    kickstart = [
      "<home><tab><wait>",
      " inst.ks=${local.answer_url}/kickstart.cfg inst.text ip=dhcp console=${local.console},115200n8<enter>",
    ]
  }
  gfxboot = {
    preseed = [
      "<esc><wait><esc><wait><enter><wait>",
      "/install/vmlinuz initrd=/install/initrd.gz ${local.preseed}<enter>",
    ]
    autoinstall = [
      "<esc><wait><esc><wait><enter><wait>",
      "/casper/vmlinuz initrd=/casper/initrd autoinstall console=${local.console},115200n8 ---<enter>",
    ]
  }
  grub = {
    preseed = [
      "c<wait>",
      "if [ -f /install.a64/vmlinuz ]; then set k=/install.a64/vmlinuz; set r=/install.a64/initrd.gz; else set k=/linux; set r=/initrd.gz; fi<enter><wait>",
      "linux $k ${local.preseed}<enter><wait>",
      "initrd $r<enter><wait>",
      "boot<enter>",
    ]
    kickstart = [
      "c<wait>",
      "linux /images/pxeboot/vmlinuz inst.stage2=cdrom inst.ks=${local.answer_url}/kickstart.cfg inst.text ip=dhcp console=${local.console},115200n8<enter><wait>",
      "initrd /images/pxeboot/initrd.img<enter><wait>",
      "boot<enter>",
    ]
  }
}

source "qemu" "linux" {
  iso_url          = var.source_image
  iso_checksum     = "sha256:${var.source_sha256}"
  disk_image       = false
  use_backing_file = false
  format           = var.output_format
  disk_size        = "${var.disk_size_gib}G"
  output_directory = "${var.work_dir}/disk"
  vm_name          = "image.${var.output_format}"

  accelerator      = var.accelerator
  qemu_binary      = var.architecture == "arm64" ? "qemu-system-aarch64" : "qemu-system-x86_64"
  machine_type     = var.architecture == "arm64" ? "virt" : "pc"
  cdrom_interface  = var.architecture == "arm64" ? "virtio-scsi" : ""
  firmware         = var.architecture == "arm64" ? "" : var.firmware
  cpu_model        = var.accelerator == "tcg" ? "max" : "host"
  cpus             = var.cpus
  memory           = var.memory_mb
  disk_interface   = "virtio"
  net_device       = "virtio-net"
  headless         = true
  vnc_bind_address = "127.0.0.1"
  vnc_port_min     = var.vnc_port_min
  vnc_port_max     = var.vnc_port_max
  host_port_min    = var.host_port_min
  host_port_max    = var.host_port_max
  boot_wait        = local.arm ? "25s" : "8s"
  boot_command = split("|", var.installer == "autoinstall" ? (
    !local.arm && var.bios_bootloader == "isolinux-gfxboot"
    ? join("|", local.gfxboot.autoinstall)
    : join("|", local.auto)
    ) : (
    local.arm || (var.installer == "kickstart" && var.bios_bootloader == "grub")
    ? join("|", local.grub[var.installer])
    : (
      var.installer == "preseed" && var.bios_bootloader == "isolinux-gfxboot"
      ? join("|", local.gfxboot.preseed)
      : join("|", local.bios[var.installer])
    )
  ))
  http_bind_address = "127.0.0.1"
  http_port_min     = var.http_port_min
  http_port_max     = var.http_port_max
  http_content = var.installer == "autoinstall" ? {} : {
    (var.installer == "kickstart" ? "/kickstart.cfg" : "/preseed.cfg") = templatefile(
      "${abspath(path.root)}/${var.installer}.pkrtpl", {
        public_key         = trimspace(file("${var.work_dir}/build_key.pub"))
        install_repository = var.install_repository
        architecture       = var.architecture
        ubuntu_mirror_host = local.arm ? "ports.ubuntu.com" : "archive.ubuntu.com"
        ubuntu_mirror_path = local.arm ? "/ubuntu-ports" : "/ubuntu"
    })
  }
  qemuargs = concat([
    ["-serial", "file:${var.work_dir}/installer.log"],
    ["-netdev", "user,id=user.0,hostfwd=tcp:127.0.0.1:{{ .SSHHostPort }}-:22"]
    ], local.arm ? concat([
      ["-bios", var.firmware],
      ["-device", "virtio-net-pci,netdev=user.0,romfile="],
      ["-device", "ramfb"],
      ["-device", "qemu-xhci,id=xhci"],
      ["-device", "usb-kbd,bus=xhci.0"],
      ["-device", "virtio-scsi-pci,id=scsi0"],
      ["-device", "scsi-cd,bus=scsi0.0,drive=cdrom0"],
      ], var.installer == "autoinstall" ? [
      ["-device", "scsi-cd,bus=scsi0.0,drive=cdrom1"],
  ] : []) : [])

  cd_label = "CIDATA"
  cd_content = var.installer == "autoinstall" ? {
    "meta-data" = "instance-id: iid-build-${basename(var.work_dir)}\nlocal-hostname: factory-build\n"
    "user-data" = templatefile("${abspath(path.root)}/autoinstall.pkrtpl", {
      public_key     = trimspace(file("${var.work_dir}/build_key.pub"))
      minimal_source = var.autoinstall_minimal_source
    })
  } : {}

  ssh_username         = "factory-build"
  ssh_private_key_file = "${var.work_dir}/build_key"
  ssh_timeout          = "35m"
  shutdown_command     = "sudo systemd-run -- /bin/sh -c 'sleep 3; exec /bin/sh /run/image-factory-finalize'"
  shutdown_timeout     = "3m"
}

build {
  sources = ["source.qemu.linux"]

  provisioner "shell" {
    inline = ["mkdir -m 700 /tmp/image-factory-inputs"]
  }

  provisioner "file" {
    source      = var.inputs_dir == "" ? "${path.root}/../disk/defaults/" : "${var.inputs_dir}/"
    destination = "/tmp/image-factory-inputs/"
  }

  provisioner "file" {
    source      = "${path.root}/../disk/finalize.sh"
    destination = "/tmp/image-factory-finalize"
  }

  provisioner "shell" {
    environment_vars = ["IMAGE_FACTORY_FAMILY=${var.guest_family}", "IMAGE_FACTORY_ARCHITECTURE=${var.architecture}"]
    script           = var.installer == "kickstart" ? "${path.root}/../disk/provision-rpm.sh" : "${path.root}/../disk/provision.sh"
  }

  post-processor "manifest" {
    output = "${var.work_dir}/packer-manifest.json"
  }
}
