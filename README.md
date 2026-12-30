# Image Factory

Image Factory builds standalone VM images with Packer and QEMU. Use the command line for repeatable builds or the terminal menu to choose Linux images and software interactively.

## Install

Use Ubuntu 24.04 x86-64 and a non-root build account. With Git available, clone the repository.

```bash
git clone https://github.com/mthang1201/image-factory.git
cd image-factory
```

Copy the offline host bundle for this checkout into `inputs/packages/host/`. It is distributed separately from the Git checkout. Install the host dependencies from the local APT repository in `inputs/packages/host/apt/`, then install bundled Packer 1.14.2 and the QEMU plugin.

```bash
(cd inputs/packages/host && sha256sum -c --quiet SHA256SUMS)
sudo bash inputs/packages/host/install-offline.sh system
bash inputs/packages/host/install-offline.sh packer
```

Create the Python virtual environment and install Image Factory from the bundled wheel.

```bash
python3 -m venv .venv
source inputs/packages/host/activate.sh
python -m pip install --no-index --find-links inputs/packages/host/python \
  inputs/packages/host/python/image_factory-0.3.0-py3-none-any.whl
packer version
image-factory doctor
```

Run `source inputs/packages/host/activate.sh` in each new Bash session to activate the virtual environment and make Packer and its plugin available. Run `image-factory` to open the terminal menu. Set `IMAGE_FACTORY_ROOT` to the absolute checkout path when running from elsewhere. Image Factory uses KVM when available and falls back to QEMU software emulation. For arm64 builds, install `qemu-system-aarch64` and AArch64 UEFI firmware. Set `IMAGE_FACTORY_ARM_FIRMWARE` to the firmware file when needed.

Keep local packages to install in the image in `inputs/packages/guest/`. Use `.deb` for APT guests (`ubuntu-autoinstall` and `debian-preseed`), `.rpm` for DNF guests (`rhel-kickstart`), or `.msi` for Windows. To keep Linux packages separated by family, use subfolders named `<adapter>-<architecture>`, such as `ubuntu-autoinstall-amd64`, `debian-preseed-amd64`, or `rhel-kickstart-amd64`. Use `--package-mode online` to install strictly from remote repositories or `--package-mode offline` to install strictly from local packages. Prepare the installation media and any guest package repositories needed by the offline build.

Python CLI and TUI code lives in `src/cli/`. Packer templates live in `src/templates/`, and component definitions live in `src/components/`.

## Build Ubuntu 24.04

```bash
image-factory build \
  --source-file inputs/images/linux/ubuntu-24.04.5-live-server-amd64.iso \
  --source-kind iso \
  --adapter ubuntu-autoinstall \
  --architecture amd64 \
  --name ubuntu-24.04-server \
  --version 1.0.0 \
  --package curl wget vim git net-tools bind9-dnsutils htop rsync unzip chrony \
  --cpus 2 \
  --memory-mb 3072 \
  --disk-size-gib 14 \
  --format qcow2
```

Use `--adapter ubuntu-autoinstall` for Ubuntu 22.04 and newer, `--adapter debian-preseed` for Debian and Ubuntu 20.04 or older, and `--adapter rhel-kickstart` for CentOS Stream, AlmaLinux, and Rocky Linux.

## Build Windows Server 2022

Place the English x64 [Windows Server 2022 Evaluation ISO](https://www.microsoft.com/en-us/evalcenter/download-windows-server-2022) at `inputs/images/windows/windows-server-2022-eval-amd64.iso`. Put a VirtIO ISO with the `2k22/amd64` drivers and bundled QEMU Guest Agent, and the Cloudbase-Init x64 MSI, at the paths in the command. Adjust the flags if your filenames differ. Index 2 selects Standard Evaluation with Desktop Experience on this ISO.

```bash
image-factory build \
  --source-file inputs/images/windows/windows-server-2022-eval-amd64.iso \
  --source-kind iso \
  --adapter windows-server-2022 \
  --architecture amd64 \
  --name windows-server-2022-eval \
  --version 1.0.0 \
  --edition ServerStandardEval \
  --image-index 2 \
  --virtio-iso inputs/images/windows/virtio-win.iso \
  --cloudbase-init inputs/images/windows/cloudbase-init.msi \
  --disk-bus virtio \
  --cpus 2 \
  --memory-mb 4096 \
  --disk-size-gib 32 \
  --format qcow2
```

Image Factory calculates SHA-256 for local ISO and MSI inputs when expected digests are omitted and records the values in the build records. To verify media against known digests, supply `--source-sha256`, `--virtio-sha256`, and `--cloudbase-init-sha256`, respectively. To let Image Factory download the pinned Windows ISO, replace `--source-file` and `--source-kind` with `--source windows-server-2022-eval-amd64`.

Other Windows Server catalog entries are preview targets and require matching drivers, guest agents, and installation parameters. Use a saved YAML recipe for settings such as Windows Server 2025 offline updates, UEFI, or Secure Boot.

## Preview, download, or rebuild

- Append `--dry-run` to either build command to inspect the resolved plan without downloading media or starting a VM.
- Run `image-factory list images` for build sources and `image-factory list downloads` for the full download catalog. Run `image-factory download <source-id>` or choose **Download images** in the menu. The tool prints the saved path. For example, `image-factory download windows-server-2022-eval-amd64` saves the ISO under `inputs/images/windows/`.
- Run `image-factory build -f <recipe.yaml>` to build from a saved recipe. Run `image-factory rebuild <output-file>` to reuse a completed build's recorded recipe.
- Run `image-factory validate <output-file>` to verify its checksum and repeat the guest boot checks.
- Multiple `build`, `rebuild`, and `validate` commands can run in parallel when the host has enough available CPU, RAM, and disk space for the combined reservations.

## Build directories

| Path | Contents |
| --- | --- |
| `outputs/` | Finished images. Each image's checksum, resolved recipe, validation report, and logs are in `outputs/.records/<image-filename>/`. |
| `inputs/images/sources/` | Catalog entries with download links and checksums. |
| `inputs/images/windows/` | Downloaded Windows ISOs and Windows media you supply. |
| `inputs/images/linux/` | Downloaded Linux ISOs and cloud disks, plus local Linux media. |
| `tmp/cache/` | Partial downloads, download locks, and media fetched from custom build URLs. |
| `tmp/<build-id>/` | Build staging, including Packer's cache, provisioning ISO, variables, and guest boot checks. Successful build records move to `outputs/.records/`. Failed and cancelled run logs stay under `tmp/`. |

Keep `inputs/images/`, `tmp/`, and `outputs/` on the same filesystem so Image Factory can publish downloads and finished images by rename. Packer plugins are installed in Packer's normal plugin directory, configurable with `PACKER_PLUGIN_PATH`.

When upgrading an existing checkout, finish running builds before switching CLI versions. Put new source files in `inputs/images/linux/` or `inputs/images/windows/`. If you move a source file there from the top level of `inputs/images/` and keep its filename, saved recipes can still resolve it. Build and download commands can reuse existing cached media when its checksum matches.

## Update Image Factory

To update an existing installation, copy the new offline host bundle into `inputs/packages/host/` and reinstall the wheel. `--force-reinstall` is needed when the version number has not changed.

```bash
source inputs/packages/host/activate.sh
python -m pip install --no-index --no-deps --force-reinstall inputs/packages/host/python/image_factory-0.3.0-py3-none-any.whl
```
