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
  description = "Absolute path to the verified Authorized Windows Server 2022 installation ISO."
}

variable "work_dir" {
  type        = string
  description = "Unique private directory for this build."
}

variable "source_sha256" {
  type = string
}

variable "inputs_dir" {
  type = string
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
  default = 32
}

variable "cpus" {
  type = number
}

variable "memory_mb" {
  type = number
}

variable "seed_dir" {
  type = string
}

variable "winrm_password" {
  type      = string
  sensitive = true
}

source "qemu" "windows" {
  iso_url          = var.source_image
  iso_checksum     = "sha256:${var.source_sha256}"
  format           = var.output_format
  skip_compaction  = true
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
  net_device       = "virtio-net-pci"
  headless         = true
  vnc_bind_address = "127.0.0.1"
  boot_wait        = "2s"
  boot_command     = ["<enter><wait><enter><wait><enter>"]
  qemuargs = [
    ["-serial", "file:${var.work_dir}/installer.log"],
    ["-netdev", "user,id=user.0,restrict=on,hostfwd=tcp:127.0.0.1:{{ .SSHHostPort }}-:5986"],
    ["-device", "virtio-net-pci,netdev=user.0"],
    ["-device", "virtio-serial-pci"],
    ["-chardev", "null,id=agent"],
    ["-device", "virtserialport,chardev=agent,name=org.qemu.guest_agent.0"]
  ]

  cd_label = "IFSEED"
  cd_files = ["${var.seed_dir}/*"]

  communicator   = "winrm"
  winrm_username = "Administrator"
  winrm_password = var.winrm_password
  winrm_use_ntlm = true
  winrm_use_ssl  = true
  winrm_insecure = true
  winrm_port     = 5986
  winrm_timeout  = "50m"

  shutdown_command = "powershell.exe -NoProfile -Command Start-ScheduledTask -TaskName ImageFactoryFinalize"
  shutdown_timeout = "15m"
}

build {
  sources = ["source.qemu.windows"]

  provisioner "powershell" {
    inline = ["New-Item -ItemType Directory -Path C:/Windows/Temp/image-factory -Force | Out-Null"]
  }

  provisioner "file" {
    source      = "${var.inputs_dir}/"
    destination = "C:/Windows/Temp/image-factory/"
  }

  provisioner "powershell" {
    script = "${path.root}/install.ps1"
  }

  provisioner "windows-restart" {
    restart_timeout = "20m"
  }

  provisioner "powershell" {
    script = "${path.root}/prepare.ps1"
  }

  post-processor "manifest" {
    output = "${var.work_dir}/packer-manifest.json"
  }
}
