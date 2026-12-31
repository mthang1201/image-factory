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
  description = "Absolute path to the verified amd64 cloud disk."
}

variable "work_dir" {
  type        = string
  description = "Unique private absolute directory containing the ephemeral build key."
}

variable "source_sha256" {
  type    = string
  default = "04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94"
}

variable "inputs_dir" {
  type    = string
  default = ""
}

variable "firmware" {
  type    = string
  default = ""
}

variable "package_manager" {
  type    = string
  default = "apt"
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

source "qemu" "linux" {
  iso_url          = var.source_image
  iso_checksum     = "sha256:${var.source_sha256}"
  disk_image       = true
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
  http_port_min    = var.http_port_min
  http_port_max    = var.http_port_max
  qemuargs = concat([
    ["-netdev", "user,id=user.0,hostfwd=tcp:127.0.0.1:{{ .SSHHostPort }}-:22"]
    ], var.architecture == "arm64" ? [
    ["-bios", var.firmware],
    ["-serial", "file:${var.work_dir}/guest-console.log"],
    ["-device", "virtio-net-pci,netdev=user.0,romfile="],
    ["-device", "virtio-scsi-pci,id=scsi0"],
    ["-device", "scsi-cd,bus=scsi0.0,drive=cdrom0"],
  ] : [])

  cd_label = "CIDATA"
  cd_content = {
    "meta-data" = "instance-id: iid-build-${basename(var.work_dir)}\nlocal-hostname: factory-build\n"
    "user-data" = templatefile("${abspath(path.root)}/user-data.pkrtpl", {
      public_key = trimspace(file("${var.work_dir}/build_key.pub"))
    })
  }

  ssh_username         = "factory-build"
  ssh_private_key_file = "${var.work_dir}/build_key"
  ssh_timeout          = "8m"
  shutdown_command     = "sudo systemd-run -- /bin/sh -c 'sleep 3; exec /bin/sh /run/image-factory-finalize'"
  shutdown_timeout     = "3m"
}

build {
  sources = ["source.qemu.linux"]

  provisioner "shell" {
    inline = ["mkdir -m 700 /tmp/image-factory-inputs"]
  }

  provisioner "file" {
    source      = var.inputs_dir == "" ? "${path.root}/defaults/" : "${var.inputs_dir}/"
    destination = "/tmp/image-factory-inputs/"
  }

  provisioner "file" {
    source      = "${path.root}/finalize.sh"
    destination = "/tmp/image-factory-finalize"
  }

  provisioner "shell" {
    environment_vars = ["IMAGE_FACTORY_FAMILY=${var.guest_family}", "IMAGE_FACTORY_ARCHITECTURE=${var.architecture}"]
    script           = var.package_manager == "dnf" ? "${path.root}/provision-rpm.sh" : "${path.root}/provision.sh"
  }

  post-processor "manifest" {
    output = "${var.work_dir}/packer-manifest.json"
  }
}
