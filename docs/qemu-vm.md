# Persistent Windows VM with QEMU

One setup for three hosts: Linux ARM64 with KVM (including Raspberry Pi 5),
Apple Silicon macOS with Hypervisor.framework (HVF), and Linux x86_64 with
KVM. All use the same tools, commands, state layout and SSH transport. The
guest's architecture follows the host's: ARM64 hosts run the ARM64 guest,
x86_64 hosts the x64 one, so no host ever emulates a foreign CPU (an ARM64
guest on x86_64 would run under TCG, roughly ten times slower). The
architecture and the accelerator are chosen automatically. The scenario runner, recipes,
Windows operations, assertions and CI Windows runner remain the existing
harness. This is a guest provider: prepare once, start when needed, run many
matrices, and shut down explicitly. Tests do not reboot the VM. Every start
begins from a fixed [reset point](#reset-point), and every shutdown discards
what that boot wrote, so the guest disk does not grow from run to run. It is
the default local Windows VM; [vm-setup.md](vm-setup.md) keeps the VMware
alternative.

## Prerequisites

Every host needs Python 3.11+, QEMU with `qemu-img`, UEFI firmware (AAVMF on ARM64, OVMF on x86_64), an
OpenSSH client, curl and `bsdtar` (libarchive, which both extracts the VirtIO
driver and writes the seed ISO). Only the install command differs:

| Host | Accelerator | Install |
|---|---|---|
| Debian / Raspberry Pi OS, ARM64 | KVM: read/write access to `/dev/kvm` | `sudo apt install qemu-system-arm qemu-utils qemu-efi-aarch64 openssh-client curl libarchive-tools python3` |
| macOS, Apple Silicon | HVF: `sysctl kern.hv_support` is 1 | `brew install qemu python` (`bsdtar`, curl and ssh ship with macOS) |
| Debian / Ubuntu, x86_64 | KVM: read/write access to `/dev/kvm` | `sudo apt install qemu-system-x86 qemu-utils ovmf openssh-client curl libarchive-tools python3` |

### x86_64 hosts

The x64 guest is the same Windows 11 IoT Enterprise LTSC 2024 evaluation,
build 26100.1742, from Microsoft's x64 ISO, with `OpenSSH-Win64.zip` and
virtio-win's `amd64` drivers. `prepare` downloads only the media for its own
architecture (`arch` in `media.json`), and `vm.json` records the guest's
`arch`; state written before x64 support has none and is ARM64. The default
`--state` is `~/.local/share/fs-windows-test-harness/<arch>`, so an ARM64
host's state stays where it was.

QEMU runs the guest as `qemu-system-x86_64 -machine q35 -cpu
host,hv-passthrough`: every Hyper-V enlightenment the host's KVM offers, which
Windows' timers and spinlocks need to run at speed. Firmware is Debian's
`ovmf` 4 MiB build (`/usr/share/OVMF/OVMF_CODE_4M.fd` and `OVMF_VARS_4M.fd`),
then QEMU's own `edk2-x86_64-code.fd` with `edk2-i386-vars.fd`. Secure Boot and
a TPM are not configured: IoT Enterprise LTSC does not require them.
`boot-installer` types `bootx64.efi`. The NUMA memory-policy launcher below is
ARM64-only and is not used on x86_64.

Measured on the Ryzen (4 vCPU, 4 GiB): setup 27 minutes, provisioning 42 s, a throwaway `run` boots in 17-30 s
([validation](validation/github-runner-ryzen-2026-11-29/README.md)).

macOS's `/usr/bin/python3` is 3.9 and is refused by name: run the commands
with Homebrew's `python3` (put `$(brew --prefix)/bin` first on `PATH`). No
host root access is needed after dependencies and KVM permissions are
configured; HVF needs none.

On Linux, `up` checks QEMU's inherited memory policy in a separate launcher.
If it is interleaved, the launcher requests the kernel's local allocation
policy before executing QEMU. The kernel chooses the node and permits fallback;
no Pi model or NUMA node number is selected. Default, bind and preferred
policies are preserved. The parent process and other workloads are unchanged.
The ARM64 helper uses the Linux kernel ABI through libc, with no new dependency.
macOS launches QEMU directly with its native allocation policy.
Linux kernels without the NUMA policy API also retain native allocation.

The decision and verified result are logged in `qemu.log`. A denied policy
query or change fails startup explicitly. Some kernels enforce a boot-time
policy and return success while ignoring changes: the launcher reports that
allocation is unchanged and lets QEMU attempt startup. This is observed with
this Pi's `numa_policy=interleave` configuration and confirmed by the
[kernel implementation](https://github.com/raspberrypi/linux/blob/rpi-6.18.y/mm/mempolicy.c#L1675).
The earlier manual node preference was also ignored on this host, so it must
not be credited with fixing startup. The script does not compact memory,
modify host boot settings, or retry a failed QEMU launch; exhausted or
fragmented memory can still fail startup.

`prepare` finds the firmware itself: Debian's `qemu-efi-aarch64`
(`/usr/share/AAVMF/AAVMF_CODE.fd` + `AAVMF_VARS.fd`) first, then QEMU's own
build beside the `qemu-system-aarch64` on `PATH`
(`share/qemu/edk2-aarch64-code.fd` + `edk2-arm-vars.fd`, as Homebrew installs
it). `--firmware-code` and `--firmware-vars` override both and must be passed
together. The chosen paths and their SHA-256 are recorded in `vm.json` and
copied into the state directory, so a later QEMU upgrade does not change an
installed guest's firmware.

Resources: 2 virtual CPUs, 4 GiB RAM, about 6 GiB of cached media and a sparse
128 GiB guest disk, on every host. [Partial measurements](validation/vm-size-2026-11-03/README.md),
continued on the homelab on [2026-12-31](validation/vm-size-2026-12-31/README.md),
have not yet shown a smaller size that keeps a run's speed. Large matrices also need room for host
images. Run one matrix at a time unless
[its conditions for sharing a guest](#one-guest-several-test-runs) hold, and
choose consumer concurrency to fit the guest memory; multiple drive letters do
not guarantee capacity.

## Windows evaluation terms

Read Microsoft's [evaluation instructions and terms](https://www.microsoft.com/en-us/evalcenter/download-windows-11-iot-enterprise-ltsc-eval)
and register as requested there before downloading. The pinned ISO is Windows
11 IoT Enterprise LTSC 2024 Evaluation, ARM64, build 26100.1742. It has a
90-day evaluation period; normal online activation needs no product key.
Downloading it again does **not** establish a renewed licence or permission
for indefinite rolling evaluations. This tool provides no renewal, rearm or
scheduled reinstall. Activation and expiry are recorded in `provision.log`.

`scripts/local-vm/media.json` records exact sizes, SHA-256 hashes and HTTPS
sources. A changed download fails closed. Microsoft's hash PDF covers an older
ISO; the manifest explains the refreshed ISO hash's provenance. The pinned
OpenSSH ARM64 package is Microsoft's `10.0.0.0p2-Preview` release. WinFsp's MSI
signature is checked inside Windows before installation.

## Shared media cache

`prepare` looks for each pinned download in three places: the state's
`media` folder (or `--media-dir`), then a shared S3 bucket, then the original
HTTPS source. A file fetched from the source is uploaded to the bucket, so each
file crosses the internet once for every host that uses the bucket. Every file
from the bucket is checked against its pinned size and SHA-256 like any
download; a copy that fails is reported and replaced from the source, never
used. A miss, an unreachable bucket or a failed upload only costs the
download.

The bucket is `fswth-media` on the Ryzen's private Garage (declared in
homelab-server). Its read-write key is in `~/.config/garage/fswth-media.env`
as `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_ENDPOINT_URL` and
`AWS_REGION`; `FSWTH_MEDIA_BUCKET` (or `GARAGE_BUCKET`, as homelab-server writes it) there names the bucket. Without that
file there is no cache. `FSWTH_MEDIA_CACHE=/path/to/other.env` selects another
file and `FSWTH_MEDIA_CACHE=off` turns the cache off. Objects are
`<sha256>/<file name>`, path-style, signed by curl (`--aws-sigv4`); the key
reaches curl on standard input, not on its command line.

## Prepare and install

Run from the harness checkout:

```sh
python3 scripts/local-vm.py prepare --accept-evaluation-terms
python3 scripts/local-vm.py up --install
python3 scripts/local-vm.py screenshot /tmp/fswth-install.png
```

Default state is `~/.local/share/fs-windows-test-harness/arm64`. To select
another instance, put `--state /absolute/path` **before** the subcommand on
every invocation. `prepare --ssh-port 22261` selects a different loopback
port; default is 22260. `--media-dir /path/to/cache` reuses downloads while
still verifying every hash. Firmware can be selected with `--firmware-code`
and `--firmware-vars`. State paths may contain spaces, but not commas, double
quotes, percent signs or newlines.

There is one initial firmware interaction. If the screenshot shows the
installer's **press any key** prompt, use `key spc`. If it shows **UEFI
Interactive Shell / Shell>**, use:

```sh
python3 scripts/local-vm.py boot-installer
```

This enters `fs0:\efi\boot\bootaa64.efi` and presses space. Only use it at
that initial shell prompt. Subsequent Windows setup is unattended. Take
another screenshot to confirm it has started, then:

```sh
python3 scripts/local-vm.py wait --timeout 1800
python3 scripts/local-vm.py provision
```

The answer file formats **this new guest's disk 0**. No host disks or directories
are passed through. An already prepared disk cannot be prepared again, and
`up --install` is refused after its first launch. If interrupted after Windows
has been copied, use ordinary `up` to boot the installed disk. A failed first
launch or an unusable partial installation needs a separately named state
directory; inspect `qemu.log` before retrying anything.

The first PowerShell session prepares modules and can take tens of seconds
on a Pi. Each readiness probe allows up to 60 seconds, bounded by the total
wait; `provision` allows five minutes for readiness before starting its work.

SSH/network setup runs during Windows specialize. WinFsp installation runs
after setup, because installing its MSI during specialize stalled in the
prototype. `provision` sets RemoteSigned for the dedicated account, performs
normal evaluation activation, installs WinFsp (including developer files),
disables AC idle sleep, and ejects both installer discs. This base guest does
not install every consumer's build dependencies: provision its Rust toolchain,
compiler and helper programs according to that consumer's setup instructions,
then shut down with `down --save` so they become part of the reset point.
A plain `down` discards them.
Provisioning turns off Windows Update (`Disable-AutomaticUpdates` in
`finish.ps1`): it points the update policy at a nonexistent server and
disables the update services, because updates in a throwaway copy are
downloaded again every run and rebooted copies mid-job. Update a base
deliberately: `up`, remove the `WindowsUpdate` policy key and enable
`wuauserv`, install updates and reboot as needed, re-run
`Disable-AutomaticUpdates`, then `down --save`.
IoT evaluation media may lack `winget`; verify that prerequisite before using
a consumer's winget-based installer.

## Run the harness

```sh
python3 scripts/local-vm.py up
python3 scripts/local-vm.py wait
python3 scripts/local-vm.py exec -- chore smoke \
    --vm-host fswth-local --vm-workdir C:/fswth/smoke-consumer

# Repeat: same VM, same installed Windows, all smoke assertions run again.
python3 scripts/local-vm.py exec -- chore smoke \
    --vm-host fswth-local --vm-workdir C:/fswth/smoke-consumer
```

Run ordinary consumer harness commands inside `exec --` too. It preserves
the current working directory and exit status, and supplies `ssh`/`scp`
wrappers with the instance's SSH config. Set `--vm-host=fswth-local` and a
separate `--vm-workdir=C:/fswth/<consumer>` for each consumer. The wrapper's
config supplies the private key; no `--ssh-key` argument is needed. An existing
`.test-env` that names another key must be updated (or reset in a disposable
consumer worktree). A consumer task that explicitly invokes VMware still needs
to call this provider's `up` instead; the harness itself never calls VMware.

`exec` holds a local lock for the complete command, preventing another wrapped
run, provisioning operation or shutdown from using the same guest concurrently.
The existing remote workdir lease remains in force. Commands run outside this
wrapper are not covered by its local lock.

The existing `--no-ship` flag can reuse a known unchanged deployment. Do not
use it after changing source, scripts, build settings or tools; this branch
does not implement automatic deployment fingerprinting.

## Run one program and throw the guest away

`run` is the whole cycle in one command: it makes a throwaway copy of the
provisioned base (a [shared-base instance](#several-instances-one-base) in a
temporary state directory under `~/.local/share/fs-windows-test-harness/runs`,
on a free loopback port), boots it, uploads a host directory, runs one
PowerShell script in it, copies the results back, shuts the copy down and
deletes it. The base is never written, so every run starts from the same clean
Windows and leaves nothing behind.

```sh
python3 scripts/local-vm.py run --program ./my-test --entry test.ps1 \
    --results ./results/run-1
```

- `--program` is uploaded to `C:\fswth-run\program`, and `--entry` (a `.ps1`
  inside it) runs there. `$env:FSWTH_RESULTS` names `C:\fswth-run\results`:
  anything the script writes there is copied back to `--results/guest`.
- `--results` must be new or empty. It receives `console.log` (everything
  the script printed) and `run.json`: exit code, timeout, whether collection
  worked, the guest's architecture and size, and seconds per phase (`boot`,
  `upload`, `program`, `collect`, `shutdown`, `total`).
- The exit status is the script's exit code; 124 if `--timeout` (default
  3600 s) passed, in which case the results are still collected. A failed
  collection is reported in `run.json` and does not hide the script's result.
- `--cpus` and `--memory-mib` size the copy without changing the base.
- If SSH is lost (exit 255), the run waits at most 120 s for Windows to answer
  again, then prints `Crash record:` lines: the cause, QEMU's reset, panic and
  shutdown events with their times, Windows' crash events (41, 1001, 1074,
  6008), and the names and sizes of new dump files. They are also in
  `run.json`. Dumps are not copied, and the exit status stays 255. `exec` and
  `ssh` do not do this.
- If the copy cannot be shut down, it is left running and its state directory
  kept for inspection; the command says where.

[github-runner.md](github-runner.md) uses `run` to take one GitHub Actions
job.

## Optional: share images instead of copying them

> **Experimental: known read failure.** On macOS with the virtiofsd port
> and virtio-win 0.1.302, Windows intermittently fails to read a file from
> the share (`Error performing inpage operation`): 3 of 72 NTFS scenarios in
> each of two runs, while virtiofsd answered every request successfully.
> Shipping was about 81% faster, but a test harness cannot accept spurious
> failures; keep scp for real runs until this is understood
> ([measurements](validation/qemu-virtiofs-macos-2026-10-10/README.md)).

By default every image crosses into and out of the guest over scp. A host
directory can instead be shared with the guest through virtio-fs, so ship
steps copy inside Windows (see [the vocabulary](vocabulary.md)). It is off
unless you ask for it, and a guest started without it behaves as before.

It needs a `virtiofsd` on the host: Debian's `virtiofsd` package, or on macOS
a build of the macOS port (`christhomas/virtiofsd`, branch `cth/macos`):

```sh
cargo build --release --locked      # in the virtiofsd checkout
```

Start the guest with the share, and install the guest side once:

```sh
python3 scripts/local-vm.py up --share /path/to/images \
    --virtiofsd /path/to/virtiofsd/target/release/virtiofsd
python3 scripts/local-vm.py wait
python3 scripts/local-vm.py share-driver     # once per guest
python3 scripts/local-vm.py down --save     # retain the installed guest driver
python3 scripts/local-vm.py up --share /path/to/images \
    --virtiofsd /path/to/virtiofsd/target/release/virtiofsd
python3 scripts/local-vm.py wait
```

Save the driver installation before the next ordinary shutdown: provisioned
guests discard each boot's changes. Later boots reuse the saved driver.

`share-driver` installs virtio-win's ARM64 `viofs` driver from the pinned
VirtIO ISO and its WinFsp-based service, which mounts the share at `Z:` on
every boot. `up --share` starts `virtiofsd` (`--cache never`, so neither side
reads a stale copy) and gives QEMU shared guest memory and the virtio-fs
device; `down` leaves no `virtiofsd` behind. A running guest is reused only
with the same share: `down` first to add, change or remove it. Without a
share the service finds no device and stays idle.

Then point the consumer's ignored `.test-env` at the share:

```sh
HOST_IMAGE_DIR=/path/to/images
VM_SHARE_HOST_DIR=/path/to/images
VM_SHARE_GUEST_DIR=Z:/
```

## Inspect and stop

```sh
python3 scripts/local-vm.py status
python3 scripts/local-vm.py ssh -- 'Get-CimInstance Win32_OperatingSystem | Select-Object Caption,LastBootUpTime'
python3 scripts/local-vm.py ssh -- 'cscript.exe //nologo C:\Windows\System32\slmgr.vbs /xpr'
python3 scripts/local-vm.py down
```

`down` asks Windows to shut down (`shutdown.exe /s /t 0` over the guest's
SSH) and waits for QEMU to exit; it is bounded, a timeout is an error and
leaves the guest running, and no forced kill is hidden behind it. Only when
SSH fails does it press the ACPI power button instead, with a warning: on
HVF that path powered the guest off but Windows recorded an unexpected
shutdown (Kernel-Power 41, EventLog 6008) on its next boot, while its own
shutdown booted clean. QEMU is daemonized, with no system service or
autostart installed. A host restart or stopping its owning service can stop
it; ordinary `up` starts it again from the reset point.

A Mac idle-sleeps on a timer, and a sleeping host freezes the guest. On macOS,
`wait`, `provision`, `down`, `exec` and `ssh` therefore hold an idle-sleep
assertion (`caffeinate -i`) until they exit. Closing the lid still sleeps the
Mac, and a guest left running between commands is frozen while it sleeps:
keep the lid open (on power, for long matrices) while a run is in progress.

State is private to the host account: SSH key, generated local Windows
administrator password, unattended seed and guest disk are never repository
files. SSH forwards **127.0.0.1 only**. QMP and VNC use private Unix sockets.
Windows logs are in `C:\fswth-bootstrap`; host logs are `qemu.log`,
`serial.log` and `provision.log` in the state directory. Initial SSH host-key
trust is scoped to that private instance; later key changes are refused.

## Reset point

Installation and `provision` write the guest disk, `windows.qcow2`, directly.
From the first cold `up` after provisioning, that disk and its UEFI variables
(`uefi-vars.fd`) are the **reset point**. QEMU runs the guest on a throwaway
overlay of both (`run.qcow2`, `run-vars.fd`) and opens the base read-only.
`down` deletes the overlay once Windows has shut down. A cold `up` creates it
again, empty, so a boot that ended without `down` (QEMU killed, host
restarted) is discarded too. `up` on a running guest reuses it, so the runs
within one boot still see what earlier runs left behind.

Without the overlay the disk only grows: the qcow2 keeps every cluster Windows
has ever written. One guest's `windows.qcow2` reached 45.4 GiB while Windows
used 13.8 GB of it.

To keep a change, such as a consumer's toolchain or a Windows setting, make it
on the running guest, then:

```sh
python3 scripts/local-vm.py down --save
```

`--save` first asks Windows to retrim C: (`Optimize-Volume -ReTrim`). The
disk's `discard=unmap` turns each trimmed range into zeroed clusters, and
`detect-zeroes=unmap` stores any write of zeros the same way, so neither costs
host disk writes. After
shutdown, `qemu-img convert` flattens the overlay and its base into a new
`windows.qcow2`, leaving those zeros out. The old base is replaced only once
the copy is complete, so saving needs free host space for that copy. A failed
retrim saves nothing and leaves the guest running; a failed copy leaves the
old reset point in place.

Measured on the macOS validation guest on 2026-10-11: saving took 25 seconds
and shrank its disk from 45.4 GiB to 11.3 GiB. The guest then booted from the
new reset point and passed `chore smoke`, and that boot's 112 MiB overlay was
deleted at `down`.

A guest still running from provisioning, or started by an earlier harness
version, runs on its base disk. Its plain `down` keeps everything, as before;
`down --save` compacts it in place.

## Several instances, one base

`instance` prepares another VM without copying, rebuilding or changing a
provisioned reset point. The existing default state,
`~/.local/share/fs-windows-test-harness/arm64`, remains the base; existing
single-VM commands and state directories are unchanged.

```sh
base="$HOME/.local/share/fs-windows-test-harness/arm64"
first="$HOME/tmp/constellation-loop/windows-a"
second="$HOME/tmp/constellation-loop/windows-b"
python3 scripts/local-vm.py --state "$first" instance --base "$base" --ssh-port 22261
python3 scripts/local-vm.py --state "$second" instance --base "$base" --ssh-port 22262
python3 scripts/local-vm.py --state "$first" up
python3 scripts/local-vm.py --state "$second" up
python3 scripts/local-vm.py --state "$first" wait
python3 scripts/local-vm.py --state "$second" wait
python3 scripts/local-vm.py --state "$first" exec -- chore smoke --vm-host fswth-local --vm-workdir C:/fswth/smoke
python3 scripts/local-vm.py --state "$first" down
python3 scripts/local-vm.py --state "$second" down
```

Each instance stores its own `vm.json`, `operation.lock`, SSH transport,
known-hosts file and a private copy of the base's SSH key. Every boot creates
`run.qcow2` backed by the **absolute path** to the original `windows.qcow2`,
plus its own `run-vars.fd` copied from the original `uefi-vars.fd`. QEMU opens
the backing image and shared firmware code read-only. Each state directory
gets separate QMP/VNC sockets and a PID file; each instance needs a distinct
SSH port. A port already in use causes QEMU's launch to fail rather than
connecting to another guest. CPU and memory settings are inherited from the
base, not divided between instances, unless `instance` is given `--cpus` or
`--memory-mib`. Those change only that instance's `vm.json`.

Only the overlay grows with writes. `down` discards that instance's overlay
and variables, not the base. Instances refuse `up --install`, `provision`,
`boot-installer`, and `down --save`; they cannot promote changes into the
shared reset point. The original base owner retains its existing `--save`
behavior: **do not save, replace, move or remove a base while any instance
uses it**. Shut all instances down before deliberately updating the original
base. A borrowed base cannot itself be another instance.

### One guest, several test runs

Measured on 2026-11-03 at 4096 MiB and 2 CPUs
([the results](validation/shared-base-2026-11-03/README.md#same-guest-measurement)).
Two matrices can run at once in one guest. In the one pair of real matrices
measured, they took longer than one after the other, so a second instance is
the better choice when a VM slot is free.

`local-vm.py exec` registers its process in the shared state directory before
starting a consumer command and deregisters it when that command exits. These
registrations are shared by every checkout using the same `--state`. A killed
owner is removed on the next registry update. If `down` is requested while
another consumer is registered, shutdown waits until the last live command
exits; its exit then completes the pending shutdown. Runs may therefore share
one guest without one checkout shutting it down beneath another.

**One guest may be shared** when all of these hold:

- Each run has its own `C:/fswth/<name>` workdir and its own `HARNESS_DIR`. The
  default `HARNESS_DIR` resolves to one shared sibling directory.
- Each run uses drive letters and mount directories no other run uses, or lets
  Windows assign them, as a VHD attach does.
- Each run has its own images, diagnostics and staging destinations.
- The runs are started with the instance's `bin` first on `PATH`, because
  `local-vm.py exec` holds the instance's operation lock for the whole command
  and refuses a second one.
- A slower run is acceptable, and the guest has the memory for both.

**Use a separate instance** when any of those cannot be guaranteed, when a run
reboots or may crash Windows, or when a run's timing matters. Nothing allocates
these between independent runs: workdir leases are per workdir,
`max_parallel = "drive-letters"` counts free letters without reserving them,
and `exclusive_group` is local to one runner process.

What was measured:

- **Overlap:** three pairs of real `run-tests.sh` runs and one pair of real
  rust-fs-ntfs matrices overlapped in the guest. All passed.
- **Collisions:** a second mount of the same drive letter exits 183, and of the
  same directory exits 5, in 6 of 6 tries each. The first run's contents are
  unchanged and it stays mounted. The second run fails, so a collision costs
  that run, not the other one.
- **One run failing:** in 4 of 4 pairs, 2 by a thrown error and 2 by ending the
  run's PowerShell abruptly, the other run verified its 100 files and passed.
  The failed run's drive letter was free afterwards.
- **Not measured:** a guest crash or reboot during a pair. Both runs share one
  kernel, so neither should expect to survive it. rust-fs-ntfs recorded that
  case on 2026-09-18: Windows stopped responding under 24 concurrent scenarios,
  and all 10 in flight failed.

The opt-in real-Windows proof requires existing QEMU, WinFsp in a provisioned
base, an installed Rust toolchain for the real harness runs, and two free VM
slots. It installs nothing. On the MacBook, with scratch outside the checkout:

```sh
python3 -B tests/shared-base-live.py \
  --state-root "$HOME/tmp/constellation-loop/windows-shared-proof"
```

It hashes the original base before and after, boots two guests, checks QMP's
read-only backing nodes, writes distinct contents to the same guest path and
checks isolation, records boot time, per-file allocated disk bytes and raw
`vm_stat`, then stops both guests in `finally`. It also runs three pairs of
real `run-tests.sh` invocations on one guest with independent workdirs and
X:/Y: mounts, repeated WinFsp drive-letter and directory-mount collision
probes, and pairs where one run fails or dies abruptly. `--failures-only` runs
just those pairs. The resulting `measurement.json` is outside the checkout.
`tests/shared-guest-consumers-live.py` runs two real consumer matrices in one
guest, after the first alone for comparison. `--count 1`
permits the same-guest experiments alongside one existing Linux VM, but does
not establish the two-Windows-VM acceptance criterion. The VM-free tests in
`chore local-vm` remain the CI regression tier. A separate opt-in image oracle
uses installed `qemu-img` and `qemu-io`, without booting a guest, to write
different patterns through two real qcow2 overlays and verify both patterns
and the unchanged backing image:

```sh
python3 -B tests/shared-base-image.py \
  --state-root "$HOME/tmp/constellation-loop/windows-image-proof"
```

The [2026-11-03 measurements](validation/shared-base-2026-11-03/README.md)
record both the simultaneous guests and the same-guest results. The
[2026-12-15 shared-guest validation](validation/shared-guest-2026-12-15/README.md)
records two real consumers overlapping in one running guest, a signal to one
consumer, and both outcomes of a shutdown request.

## Acceptance

`chore local-vm` tests lifecycle decisions, download integrity, locking and
transport without a guest. `chore check` and CI include it. These checks do
not prove Windows behavior. Acceptance requires fresh provisioning through
this branch and a complete real filesystem consumer matrix, with every
scenario accounted for and its diagnostics retained. VMware replacement and
macOS compatibility are separate claims requiring their own evidence.

The [2026-10-09 Pi validation](validation/qemu-ntfs-2026-10-09/README.md)
completed fresh provisioning and WinFsp smoke, then ran the unchanged full
NTFS consumer: 71 scenarios passed and one failed an expected-rejection
assertion. Four online scans used offline fallbacks, and the transcript
exceeded the consumer's budget. Full parity is not yet accepted; that report
retains the evidence and the remaining gates. No NTFS source or tests were
changed.

The [2026-10-10 macOS validation](validation/qemu-ntfs-macos-2026-10-10/README.md)
did the same on an Apple Silicon MacBook with HVF: fresh provisioning,
smoke twice on one Windows boot, a clean shutdown and restart, and the same
unchanged NTFS consumer. All 72 scenarios match the Pi run, the same failure
and four fallbacks included. With the consumer's corrected expectation
(rust-fs-ntfs#461), a fresh guest built by this branch then passed all 72
scenarios over scp. The VMware guest could not attach VHDs reliably, so
provider parity is unmeasured and retiring it is recommended.

The corrected NTFS consumer subsequently passed **72/72 scenarios and all
438 steps** on the Pi using QEMU and SCP. Its
[full evidence](https://github.com/antimatter-studios/rust-fs-ntfs/blob/main/docs/testing/windows-full-matrix-2026-10-10/README.md)
records the exact revisions, unchanged driver binaries, four offline scan
fallbacks and host startup limitations. The correction is in NTFS `main`
through PR #461. This later result does not relabel the historical failures,
prove the corrected Mac run, or validate a newer harness revision after
integration with `main`. Virtiofs is a separate experimental branch; SCP is
the default transport here.

## MacBook, Pi and VMware

A MacBook runs the same provider locally: same commands, same state layout,
HVF in place of KVM. Install its dependencies as in Prerequisites and follow
the same steps. Keep the lid open during long runs.

To offload test work to a Pi instead, SSH from the MacBook into it and run the
existing `local-vm.py exec --` commands there. This keeps the host tool build,
image work and Windows guest on the Pi and preserves the provider lock.
The Pi must have the intended consumer revision and fixtures available;
verify its commit before running.

A MacBook can already use the ordinary SSH-based harness against the Pi's
running Windows guest. The guest SSH port is bound to the Pi's loopback:
use a secured SSH tunnel to that port, with the guest key kept private and
host-key checking enabled. Run the consumer's host tools on the MacBook and
use a distinct Windows work directory. The Linux provider's local lock does
not cover commands issued remotely from the MacBook; serialize runs through
the Pi or otherwise ensure only one run uses that guest. Do not expose the
Windows SSH port publicly to make it reachable.

Before deprecating VMware, retain evidence for these checks:

1. Fresh Windows installation and provisioning on each supported host,
   followed by the complete smoke test, including its expected failing canary.
2. Repeat runs reuse the same Windows boot, and shutdown/restart retains the
   guest installation. Record the host, guest, helper and harness versions.
3. Run the same pinned consumer revision, scenarios, recipes and timeouts on
   both providers. At minimum compare the failed expected-rejection scenario
   and the four online-scan fallback scenarios from the Pi report; compare
   the complete matrix to establish full coverage equivalence.
4. Resolve the consumer's stale expected rejection and remeasure its output
   budget in that repository, then run the complete corrected matrix on Linux
   and macOS. The original failed run remains evidence and is not relabelled.
5. Preserve all step diagnostics and hashes of the images used for supplemental
   investigations. Verify any lifecycle calls in consumer task definitions:
   some still invoke VMware even though the harness transport uses SSH.

Since v4.4.0 this provider is the default local Windows VM. The corrected
matrix passed all 72 scenarios over scp on both hosts, as the reports above
record. Check 3 was never run: the VMware guest could not attach VHDs
reliably. VMware therefore stays documented in [vm-setup.md](vm-setup.md) as
an alternative, not retired, with its parity unmeasured.

A successful QEMU run demonstrates that provider's behavior. A matching
VMware run establishes the comparison. Native Windows CI remains a third
execution environment using the same assertions and needs no local VM.
