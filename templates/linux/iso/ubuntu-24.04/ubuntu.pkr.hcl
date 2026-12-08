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
  description = "Absolute path to the verified Ubuntu Server amd64 installation ISO."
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

source "qemu" "noble" {
  iso_url          = var.source_image
  iso_checksum     = "sha256:${var.source_sha256}"
  disk_image       = false
  use_backing_file = false
  format           = var.output_format
  disk_size        = "${var.disk_size_gib}G"
  output_directory = "${var.work_dir}/disk"
  vm_name          = "image.${var.output_format}"

  accelerator      = "kvm"
  machine_type     = "pc"
  firmware         = var.firmware
  cpu_model        = "host"
  cpus             = var.cpus
  memory           = var.memory_mb
  disk_interface   = "virtio"
  net_device       = "virtio-net"
  headless         = true
  vnc_bind_address = "127.0.0.1"
  boot_wait        = "8s"
  boot_command = [
    "c<wait>",
    "linux /casper/vmlinuz autoinstall console=ttyS0,115200n8 ---<enter><wait>",
    "initrd /casper/initrd<enter><wait>",
    "boot<enter>"
  ]
  qemuargs = [
    ["-serial", "file:${var.work_dir}/installer.log"],
    ["-netdev", "user,id=user.0,hostfwd=tcp:127.0.0.1:{{ .SSHHostPort }}-:22"]
  ]

  cd_label = "CIDATA"
  cd_content = {
    "meta-data" = "instance-id: iid-build-${basename(var.work_dir)}\nlocal-hostname: factory-build\n"
    "user-data" = templatefile("${abspath(path.root)}/autoinstall.pkrtpl", {
      public_key = trimspace(file("${var.work_dir}/build_key.pub"))
    })
  }

  ssh_username         = "factory-build"
  ssh_private_key_file = "${var.work_dir}/build_key"
  ssh_timeout          = "35m"
  shutdown_command     = "sudo systemd-run --quiet --on-active=3s /bin/sh /run/image-factory-finalize"
  shutdown_timeout     = "3m"
}

build {
  sources = ["source.qemu.noble"]

  provisioner "shell" {
    inline = ["mkdir -m 700 /tmp/image-factory-inputs"]
  }

  provisioner "file" {
    source      = var.inputs_dir == "" ? "${path.root}/../../disk/defaults/" : "${var.inputs_dir}/"
    destination = "/tmp/image-factory-inputs/"
  }

  provisioner "file" {
    source      = "${path.root}/../../disk/finalize.sh"
    destination = "/tmp/image-factory-finalize"
  }

  provisioner "shell" {
    script = "${path.root}/../../disk/provision.sh"
  }

  post-processor "manifest" {
    output = "${var.work_dir}/packer-manifest.json"
  }
}
