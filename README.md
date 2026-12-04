# Image Factory

Image Factory builds standalone Ubuntu 24.04 amd64 VM disks with Packer and QEMU/KVM. Use a YAML recipe or the interactive prompts to produce a QCOW2 or RAW disk with packages, checksums, and provenance. The adapter uses SeaBIOS, a VirtIO disk and NIC, and cloud-init NoCloud with temporary SSH access.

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

Run the CLI from the checkout or set `IMAGE_FACTORY_ROOT` to its absolute path. Use the same directory for all invocations on a host so they share a build lock. If SeaBIOS is outside its standard package location, set `IMAGE_FACTORY_SEABIOS` to the firmware file. The default build needs two vCPUs, 1.5 GiB of guest RAM plus host reserve, and at least 26 GiB of free disk space. Allow outbound access to approved download hosts, Packer releases, and APT mirrors.

## Build an image

~~~bash
image-factory list images
image-factory list profiles
image-factory list components
image-factory plan -f examples/ubuntu-developer.yaml
image-factory build -f examples/ubuntu-developer.yaml
~~~

Run `image-factory build` on a terminal for the guided flow. It prompts for the source, profile, packages, components, name, version, resources, and output format. It shows the resolved plan before asking for confirmation. The guided and saved-recipe flows use the same build path.

Start with the [developer example](examples/ubuntu-developer.yaml). The `cloud-base`, `developer`, and `custom` profiles all include cloud-init and the guest agent. Add the `docker` component to install Ubuntu's `docker.io` package. APT accepts package names and version pins such as `git=1:2.43.0-1ubuntu7.5` when that version is available. Set `customization.update_os: true` to upgrade packages before installing the requested set.

The catalog pins Canonical's [Ubuntu Noble cloud image release 20261017](https://cloud-images.ubuntu.com/releases/noble/release-20261017/). Its digest was verified against Canonical's signed `SHA256SUMS`. To use a reviewed local disk, replace the example's source mapping.

~~~yaml
source:
  type: local
  kind: disk
  path: inputs/images/custom.qcow2
~~~

A local source can reference an image from a validated run under `outputs/`. All local inputs must reside inside the workspace without symlinks. Choose Ubuntu 24.04 amd64 cloud disks that support the adapter's BIOS and VirtIO devices and accept fresh NoCloud metadata. The worker inspects the private copy with `qemu-img` before handing it to Packer.

For a remote disk, set `source.type: url`, `source.kind: disk`, `source.url` to a direct HTTPS URL from an approved host in `catalog/images.yaml`, and `source.sha256` to a trusted digest. Use approved media and packages because they execute on the worker or in its guest.

Add reviewed DEBs under `inputs/packages/` and select them in the recipe.

~~~yaml
customization:
  local_packages:
    - inputs/packages/company-agent.deb
output:
  format: raw
~~~

Each local DEB can use a mapping with `path` and `sha256`. The guest's APT repositories supply dependencies.

## Results and repeat builds

Completed outputs live in `outputs/<name>/<version>/<build-id>/`. Each directory includes the disk, `checksum.sha256`, a resolved `recipe.yaml`, the factory and Packer manifests, `validation.json`, `status.json`, and `build.log`. The factory manifest records source and template digests, component revisions, installed package versions, tool versions, and disk geometry. Keep the disk and its checksum together when copying an image.

~~~bash
output='outputs/ubuntu-developer/1.0.0/<build-id>'
image-factory validate "$output"
image-factory rebuild "$output/recipe.yaml"
~~~

Replace `<build-id>` with the ID printed by the build. Validation checks disk integrity and confirms that the image boots and initializes successfully. A recipe with `validation.boot_test: false` produces an `unvalidated` result after disk checks. A subsequent `validate` prints a new report and preserves the original records.

A rebuild creates a new output with pinned source and local package digests. The CLI checks the saved resolved package list and component and profile versions. Repository updates and guest timestamps can change the output checksum. Use package pins and repository snapshots when you need stronger reproducibility.

## Troubleshooting

- **KVM unavailable.** Run `image-factory doctor` and check that your account can read and write `/dev/kvm`.
- **Checksum mismatch.** Verify the approved digest and fetch the matching disk or DEB again.
- **SSH or shutdown timeout.** Check the per-run log for QEMU launch, SeaBIOS, loopback forwarding, NoCloud setup, and the finalizer. Allow Packer time to clean up after cancellation.
- **Low disk space.** Check the checkout filesystem. Move older project artifacts to approved storage before retrying. Keep `work/` and `outputs/` on the same filesystem for atomic release.
- **Interrupted or failed run.** Records stay in `work/<build-id>/`. After a hard interruption, check that no process from that run remains. Remove only that run's transient files after its processes have exited. Keep the common lock file in place.
