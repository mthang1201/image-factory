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
  description = "Absolute path to the verified Windows Server installation ISO."
}

variable "work_dir" {
  type        = string
  description = "Unique private directory for this build."
}

variable "source_sha256" {
  type = string
}

variable "firmware" {
  type    = string
  default = ""
}

variable "efi_firmware_code" {
  type    = string
  default = ""
}

variable "efi_firmware_vars" {
  type    = string
  default = ""
}

variable "secure_boot" {
  type    = bool
  default = false
}

variable "output_format" {
  type    = string
  default = "qcow2"
}

variable "disk_bus" {
  type    = string
  default = "virtio"
}

variable "balloon" {
  type    = bool
  default = false
}

variable "apply_updates" {
  type    = bool
  default = false
}

variable "disk_size_gib" {
  type    = number
  default = 32
}

variable "cpus" {
  type = number
}

variable "accelerator" {
  type    = string
  default = "kvm"
}

variable "cpu_model" {
  type    = string
  default = null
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

source "qemu" "windows" {
  iso_url          = var.source_image
  iso_checksum     = "sha256:${var.source_sha256}"
  format           = var.output_format
  skip_compaction  = true
  disk_size        = "${var.disk_size_gib}G"
  output_directory = "${var.work_dir}/disk"
  vm_name          = "image.${var.output_format}"

  accelerator       = var.accelerator
  machine_type      = var.secure_boot ? "q35" : "pc"
  firmware          = var.firmware
  efi_firmware_code = var.efi_firmware_code != "" ? var.efi_firmware_code : null
  efi_firmware_vars = var.efi_firmware_vars != "" ? var.efi_firmware_vars : null
  cpu_model         = coalesce(var.cpu_model, var.accelerator == "tcg" ? "max" : "host,hv_relaxed,hv_vapic,hv_spinlocks=0x1fff,hv_time")
  cpus              = var.cpus
  memory            = var.memory_mb
  disk_interface    = var.disk_bus
  disk_discard      = "unmap"
  net_device        = "virtio-net-pci"
  headless          = true
  vnc_bind_address  = "127.0.0.1"
  vnc_port_min      = var.vnc_port_min
  vnc_port_max      = var.vnc_port_max
  host_port_min     = var.host_port_min
  host_port_max     = var.host_port_max
  http_port_min     = var.http_port_min
  http_port_max     = var.http_port_max
  boot_wait         = "2s"
  boot_command      = var.efi_firmware_code != "" ? [for i in range(15) : "<enter><wait>"] : ["<enter><wait><enter><wait><enter>"]
  # Custom -device arguments replace Packer's generated devices. The SCSI disk
  # still uses Packer's generated -drive with id drive0.
  qemuargs = concat([
    ["-serial", "file:${var.work_dir}/installer.log"],
    ["-netdev", "user,id=user.0,restrict=on,hostfwd=tcp:127.0.0.1:{{ .SSHHostPort }}-:5986"],
    ["-device", "virtio-net-pci,netdev=user.0"],
    ["-device", "virtio-serial-pci"],
    ["-chardev", "null,id=agent"],
    ["-device", "virtserialport,chardev=agent,name=org.qemu.guest_agent.0"]
    ], var.disk_bus == "virtio-scsi" ? [
    ["-device", "virtio-scsi-pci,id=scsi0"],
    ["-device", "scsi-hd,bus=scsi0.0,drive=drive0"]
    ] : [], var.balloon ? [["-device", "virtio-balloon-pci"]] : [],
  var.secure_boot ? [["-global", "driver=cfi.pflash01,property=secure,value=on"]] : [])

  cd_label = "IFSEED"
  cd_files = ["${var.seed_dir}/*"]

  communicator   = "winrm"
  winrm_username = "Administrator"
  winrm_password = var.winrm_password
  winrm_use_ntlm = true
  winrm_use_ssl  = true
  winrm_insecure = true
  winrm_port     = 5986
  winrm_timeout  = var.accelerator == "tcg" ? "3h" : "2h"

  shutdown_command = "powershell.exe -NoProfile -Command Start-ScheduledTask -TaskName ImageFactoryFinalize"
  shutdown_timeout = var.accelerator == "tcg" ? "45m" : "25m"
}

build {
  sources = ["source.qemu.windows"]

  provisioner "powershell" {
    except           = var.apply_updates ? [] : ["qemu.windows"]
    script           = "${path.root}/install-updates.ps1"
    environment_vars = ["IF_UPDATE_KIND=os", "IF_UPDATE_MINUTES=${var.accelerator == "tcg" ? 480 : 120}"]
    timeout          = var.accelerator == "tcg" ? "8h30m" : "2h30m"
  }

  provisioner "windows-restart" {
    except          = var.apply_updates ? [] : ["qemu.windows"]
    restart_timeout = var.accelerator == "tcg" ? "90m" : "45m"
  }

  provisioner "powershell" {
    except           = var.apply_updates ? [] : ["qemu.windows"]
    script           = "${path.root}/install-updates.ps1"
    environment_vars = ["IF_UPDATE_KIND=dotnet", "IF_UPDATE_MINUTES=${var.accelerator == "tcg" ? 180 : 90}"]
    timeout          = var.accelerator == "tcg" ? "3h30m" : "2h"
  }

  provisioner "windows-restart" {
    except          = var.apply_updates ? [] : ["qemu.windows"]
    restart_timeout = var.accelerator == "tcg" ? "90m" : "45m"
  }

  provisioner "powershell" {
    script = "${path.root}/install.ps1"
  }

  provisioner "windows-restart" {
    restart_timeout = var.accelerator == "tcg" ? "45m" : "20m"
  }

  provisioner "powershell" {
    except = var.apply_updates ? [] : ["qemu.windows"]
    inline = [
      "$ErrorActionPreference = 'Stop'",
      "$root = 'C:/Windows/Temp/image-factory'",
      ". \"$root/verify-updates.ps1\"",
      "$updates = (Get-Content \"$root/settings.json\" -Raw | ConvertFrom-Json).updates",
      "Assert-ImageFactoryUpdates $updates.os_revision $updates.dotnet_package",
    ]
  }

  provisioner "powershell" {
    script = "${path.root}/prepare.ps1"
  }

  provisioner "file" {
    direction   = "download"
    source      = "C:/Windows/Temp/image-factory/setup-diagnostics.log"
    destination = "${var.work_dir}/setup-diagnostics.log"
  }

  post-processor "manifest" {
    output = "${var.work_dir}/packer-manifest.json"
  }
}
