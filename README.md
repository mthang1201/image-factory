# Image Factory

Image Factory builds standalone VM disks with Packer and QEMU/KVM. Use a YAML recipe to produce a QCOW2, RAW, IMG, VDI, or VMDK disk with packages, checksums, and provenance. Use the Linux setup menu to see available sources, including preview builds. Windows Server builds use a YAML recipe and installation ISO.

## Install

Run the CLI as a non-root user with read and write access to `/dev/kvm` on an Ubuntu 24.04 x86-64 host. Install Git, Python 3.11 or later with virtual environment support, Bash, the OpenSSH client, `curl`, `genisoimage`, QEMU for x86-64, `qemu-img`, and SeaBIOS. Put the verified [Packer 1.14.2 binary](https://releases.hashicorp.com/packer/1.14.2/) on your PATH. Packer installs the pinned QEMU plugin when you start a build.

~~~bash
git clone https://github.com/mthang1201/image-factory.git
cd image-factory
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
image-factory doctor
~~~

The CLI finds the project by looking for `images/settings.yaml` in the current directory and its parents, then beside the recipe and its parents, then beside the virtual environment. Set `IMAGE_FACTORY_ROOT` to an absolute path to select a checkout explicitly. Builds in the same checkout share a lock. If SeaBIOS is outside its standard package location, set `IMAGE_FACTORY_SEABIOS` to the firmware file. The default build needs two vCPUs, 1.5 GiB of guest RAM plus host reserve, and at least 26 GiB of free disk space. Allow outbound access to approved download hosts, Packer releases, and APT mirrors.

For arm64 previews, install `qemu-system-aarch64` and AArch64 UEFI firmware. An ISO build also uses QEMU's RAM framebuffer ROM (`vgabios-ramfb.bin`, packaged in `seabios` on Ubuntu). Run `image-factory doctor --architecture arm64`. Linux AArch64 workers use KVM. Linux x86-64 workers can use QEMU software emulation, which takes longer. If needed, set `IMAGE_FACTORY_ARM_FIRMWARE` to the AArch64 UEFI binary. The build uses the architecture of the selected catalog source. For a local file or direct URL, set `architecture: arm64` in the recipe.

## Build an image

~~~bash
image-factory list images
image-factory list downloads
image-factory list components
image-factory plan -f examples/ubuntu-developer.yaml
image-factory build -f examples/ubuntu-developer.yaml
~~~

On a terminal, run `image-factory` or `image-factory build` to open the Linux setup menu. Under **Starting image → Browse image downloads**, choose a distribution, then a release, then a file. Releases appear newest first, and cloud disks show their filename extensions. **Starting image** also has local files, download URLs, previous builds, and guides. Edit **Software** or **Image name and format** as needed. Use the arrow keys to move, Enter to choose, Space to toggle software, and Esc or **Back** to return. **Review and build** shows the packages and output path before you start. Its **Advanced build settings** let you override the automatic CPU and RAM defaults for the temporary build VM and the virtual capacity of the output disk. For scripts and Windows recipes, use `image-factory build -f recipe.yaml`.

**Software** shows `cloud-init` and `qemu-guest-agent` as automatically included in Linux builds. Under **Software → Custom**, type to filter optional components and use Space to select them. Enter any extra package names and choose any local packages to return to **Software**. Select **Save as preset** to name and save those choices, or **Load preset** to reuse them with the same Linux distribution. Presets are stored in the workspace under `software-presets/` and keep software choices and references to local packages. Choose the starting image, output format, and VM resources in their own menus.

Start with the [Ubuntu recipe example](examples/ubuntu-developer.yaml) for a file-based build. Run `image-factory list components` to see component IDs and supported adapters. The `rpm_packages` list, where present, gives the package names used on CentOS Stream and Rocky Linux. APT accepts package names and version pins such as `git=1:2.43.0-1ubuntu7.5` when that version is available. Set `customization.update_os: true` to upgrade packages before installing the requested set.

The build catalog stores direct HTTPS links and records SHA-256 checksums and download sizes where available. Opening the menu, choosing entries, and running `image-factory plan` require no downloads. When you start a build, Image Factory downloads the selected remote image, verifies its checksum, and caches it for reuse. The guest's package manager fetches the selected packages and their dependencies.

After confirming **Build image**, the terminal shows build stages, the amount of source data downloaded, Packer logs, and progress through the two fresh boot checks. Download percentages appear when the source's total size is recorded.

Use **Starting image → Image catalog** to choose a base image supported by the build wizard. **Browse image downloads** shows the full list. Entries marked **Download only** show the URL and checksum for manual use, and entries marked **Windows recipe** open instructions for supplying VirtIO and Cloudbase-Init inputs.

Preview entries have a build configuration and should be checked with their required packages and media. The shared Linux ISO builder uses Autoinstall, Preseed, or Kickstart according to the distribution. The cloud disk builder starts from the vendor disk and uses APT or DNF.

To save an original ISO or cloud disk, choose **Download original image** in the main menu. Pick the distribution, release, file type, and architecture, then confirm the download. The file keeps its original name and is saved under `images/cache/<distribution>/<release>/<architecture>/`. Image Factory verifies the catalog checksum when available. The confirmation shows when an entry, such as some Windows Evaluation ISOs, has no recorded checksum.

Downloads show the amount received and transfer speed, plus the percentage and estimated time remaining when the size is known. Builds and standalone downloads in the same workspace can reuse a cached base image with the matching SHA-256. Each build customizes a private working copy of the source, then saves the finished image under `images/artifacts/`.

Set **Image name and format → Disk format** or the recipe's `output.format` to `qcow2`, `raw`, `img`, `vdi`, or `vmdk`. IMG saves RAW data with an `.img` extension. Use VDI as an existing VirtualBox hard disk or the single-file VMDK as an existing VMware Workstation or Fusion hard disk. Configure the VM with the guest architecture and firmware listed in the plan. ESXi can require a disk import. Image Factory verifies exported disks with QEMU/KVM. Use ISO for installation media in the recipe's `source`.

Image Factory reads `images/sources/<distribution>/<release>.yaml` at runtime. Add approved recipe sources under `build_images` in a release file. The `iso` and `cloud` sections supply the manual download list. Approved HTTPS hosts and guides live in `images/settings.yaml`. Verified remote build media are cached under `images/cache/<sha256>.iso` or `images/cache/<sha256>.img`.

Use `image-factory list downloads` to look up installation media and image downloads by distribution, version, and architecture. The list includes SHA-256 or SHA-512 checksums where recorded. Edit the per-release YAML files under [images/sources](images/sources) to maintain this list. These links are for manual download. Use `image-factory list images` for sources available to build recipes.

For Ubuntu ISO entries marked `server-minimized`, select **Ubuntu Server (minimized)** in the live installer. Entries marked `legacy-netboot` use the older `mini.iso` installer and fetch packages over the network. For CentOS Stream Boot ISOs, use a network installation source and select **Minimal Install** under **Software Selection → Base Environment**. CentOS Stream 10 on amd64 requires an x86-64-v3 CPU or VM CPU model.

The `centos` group also includes CentOS Stream 9 and 10 GenericCloud QCOW2 disks for amd64 and arm64.

AlmaLinux and Rocky Linux entries marked `minimal-iso` use the distribution's Minimal ISO for local installation.

Debian entries include Netinst ISOs and GenericCloud QCOW2 disks. For a minimal Netinst installation, clear the desktop environment in **Software selection**. Debian 14 (Forky) entries are testing builds. Its Netinst URLs track weekly builds, so compare the saved checksums with Debian's current `SHA256SUMS` before using those links.

The `windows-server` group lists English (United States) x64 Evaluation ISOs. Each entry includes a Microsoft source page for locating the media.

The catalog pins Canonical's [Ubuntu Noble cloud image release 20261017](https://cloud-images.ubuntu.com/releases/noble/release-20261017/). Its digest was verified against Canonical's signed `SHA256SUMS`. To use a reviewed local disk, replace the example's source mapping.

~~~yaml
source:
  type: local
  kind: disk
  path: inputs/images/custom.qcow2
~~~

A local source can reference an image from a validated run under `images/artifacts/` or the legacy `outputs/`. All local inputs must reside inside the workspace without symlinks. Choose Ubuntu 24.04 amd64 cloud disks that support the adapter's BIOS and VirtIO devices and accept fresh NoCloud metadata. The worker inspects the private copy with `qemu-img` before handing it to Packer.

For a remote disk, set `source.type: url`, `source.kind: disk`, `source.url` to a direct HTTPS URL from an approved host in `images/settings.yaml`, and `source.sha256` to a trusted digest. Use approved media and packages because they execute on the worker or in its guest.

Add reviewed DEBs under `inputs/packages/` and select them in the recipe.

~~~yaml
customization:
  local_packages:
    - inputs/packages/company-agent.deb
output:
  format: raw
~~~

Each local DEB can use a mapping with `path` and `sha256`. The guest's APT repositories supply dependencies.

## Build CentOS Stream or Rocky Linux

Select the CentOS Stream or Rocky Linux cloud disk in the menu, or use the [CentOS Stream recipe](examples/centos-stream-9.yaml). For Rocky Linux, set `adapter` to `rocky-linux-9` and `source.id` to `rocky-linux-9-amd64`. The cloud images use a 10 GiB source disk. Use a larger `build.disk_size_gib` to leave room for extra packages.

Enter DNF package names under **Software** or in `customization.packages`. To pin an RPM version, use `name=version-release`. Place local RPM packages in `inputs/packages/` and select them in the menu or list them under `customization.local_packages`.

## Install Ubuntu from ISO

Use the [Ubuntu Server recipe](examples/ubuntu-server-iso.yaml) to start from the catalog ISO and run an unattended installation.

~~~bash
image-factory plan -f examples/ubuntu-server-iso.yaml
image-factory build -f examples/ubuntu-server-iso.yaml
~~~

For a local copy of the Ubuntu 24.04 Server amd64 installation ISO, use `source.type: local`, `source.kind: iso`, a path under `inputs/images/`, and the publisher's SHA-256. Allocate at least 3072 MiB RAM and 12 GiB of virtual disk.

## Install Windows Server from ISO

Use authorized Windows Server 2022 Standard Desktop Experience media in English, the matching AMD64 VirtIO driver ISO with QEMU guest agent, and an approved AMD64 Cloudbase-Init MSI. Use media and activation rights for your deployment. Install `isoinfo` and `prlimit` on the build host. The build requires at least 4096 MiB of RAM and a 32 GiB virtual disk. The CLI checks space for the guest disk and staged media before installation. It caps the disposable validation overlay to leave a host disk reserve.

For Microsoft Evaluation media, copy the [Evaluation recipe](examples/windows-server-2022-eval.yaml) to `windows.yaml` and enter your VirtIO and Cloudbase-Init paths and SHA-256 checksums. Run `image-factory plan -f windows.yaml` to review the inputs. Run `image-factory build -f windows.yaml` to download and use the catalog ISO. Use a local ISO for licensed Standard media.

Windows Server 2012, 2016, 2019, and 2025 use the same installer template as preview targets. Set the release-specific adapter and catalog source ID, supply the approved ISO checksum as `source.sha256`, and use the matching full GUI edition, WIM index, and VirtIO drivers. For Windows Server 2012, use adapter `windows-server-2012` and source ID `windows-server-2012-eval-amd64`. Supply a VirtIO ISO with `2k12/amd64` drivers and a QEMU guest agent MSI that supports Windows Server 2012, plus a Cloudbase-Init MSI compatible with Windows Server 2012 build 9200.

Create a recipe using the structure below. Replace each digest placeholder with the corresponding approved SHA-256. Set `image_index` to the Standard Desktop Experience image index on your ISO. For authorized evaluation media, use `ServerStandardEval` as the edition.

~~~yaml
schema_version: 1
name: windows-server
version: 1.0.0
adapter: windows-server-2022
profile: windows-base
source:
  type: local
  kind: iso
  path: inputs/images/windows-server-2022.iso
  sha256: "<installation-iso-sha256>"
windows:
  edition: ServerStandard
  image_index: 2
  virtio_iso:
    path: inputs/windows/virtio-win.iso
    sha256: "<driver-iso-sha256>"
  cloudbase_init_msi:
    path: inputs/windows/cloudbase-init.msi
    sha256: "<cloudbase-init-msi-sha256>"
build:
  cpus: 2
  memory_mb: 4096
  disk_size_gib: 32
~~~

For optional MSI installations, add entries with `path` under `inputs/packages/` and `sha256` under `customization.local_packages`. Use packages that support unattended install and a deferred reboot. Run `image-factory plan -f windows.yaml` and `image-factory build -f windows.yaml`. Windows outputs require successful boot validation.

## Build an Octavia Amphora image

Select **OpenStack Octavia Amphora** in the catalog to see the [OpenStack Amphora build guide](https://docs.openstack.org/octavia/latest/admin/amphora-image-build.html). Follow the guide for your Octavia release and use its `diskimage-create.sh` to produce the HAProxy QCOW2 for Glance.

## Results and repeat builds

Completed image files live directly under `images/artifacts/`. Their filenames include the OS and release, the optional recipe name, the image version, and the build completion time in UTC (`YYYYMMDDThhmmssZ`). Build records live under `images/artifacts/.records/<image-filename>/`, including the checksum, resolved recipe, manifests, validation report, status, and logs.

```sh
output='images/artifacts/ubuntu-24.04-custom-v1.0.0-20261209T103040Z.qcow2'
image-factory validate "$output"
image-factory rebuild "$output"
(cd images/artifacts && sha256sum -c ".records/${output##*/}/checksum.sha256")
```

Use the filename printed by the build. Validation checks disk integrity and confirms that the image boots and initializes successfully. An Ubuntu recipe with `validation.boot_test: false` produces an `unvalidated` result after disk checks. A subsequent `validate` prints a new report and preserves the original records.

A rebuild creates a new output with pinned source and local package digests. The CLI checks the saved resolved package list and component and profile versions. Repository updates and guest timestamps can change the output checksum. Use package pins and repository snapshots when you need stronger reproducibility.

## Troubleshooting

- **KVM unavailable.** Run `image-factory doctor` and check that your account can read and write `/dev/kvm`.
- **Checksum mismatch.** Verify the approved digest and fetch the matching disk or DEB again.
- **SSH or shutdown timeout.** Check the per-run log for QEMU launch, SeaBIOS, loopback forwarding, NoCloud setup, and the finalizer. Allow Packer time to clean up after cancellation.
- **Low disk space.** Check the checkout filesystem. Move older project artifacts to approved storage before retrying. Keep `work/` and `images/artifacts/` on the same filesystem for atomic release.
- **Interrupted or failed run.** Records stay in `work/<build-id>/`. After a hard interruption, check that no process from that run remains. Remove only that run's transient files after its processes have exited. Keep the common lock file in place.
