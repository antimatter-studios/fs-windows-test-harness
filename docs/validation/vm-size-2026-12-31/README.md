# Windows VM sizes: homelab live sweep, 2026-12-31

## Status

**Partial live measurements; the defaults stay at 4096 MiB and 2 CPUs.**
On 2026-12-31 the owner approved running the live sizing sweep on the homelab,
verbatim: "you could do this now if you wanted on the homelab, I'm ok with
that". The sweep was resumed from
[2026-11-03](../vm-size-2026-11-03/README.md) with `tests/vm-size-live.py`.

This pass ran on the homelab Linux x86_64 KVM host (Ryzen 9 9950X, 32 logical
CPUs, ~29 GiB RAM) against the provisioned x64 Windows base at
`~/.local/share/fs-windows-test-harness/x64` (4 CPUs / 4096 MiB, Rust 1.95.0
x86_64-pc-windows-msvc, WinFsp installed, `rust-img-vhd.exe` present). The base
was unchanged after the runs (`Base unchanged` in the sweep output).

The sweep used `fs-windows-test-harness` `origin/main` at `7657794`,
`rust-fs-ntfs` `origin/main` at `034fadf5` and `xfs-win-driver` `origin/main`
at `dcab2ae`. The `xfs-matrix-images` artifact was downloaded from
xfs-win-driver CI run 52937496606 (artifact 18318531066).

Only the rust-fs-ntfs workloads ran in this pass. The xfs-win-driver WinFsp
workload could not build in the homelab base: `winfsp-sys` runs bindgen and the
guest has no LLVM/libclang (`C:\Program Files\LLVM\bin\libclang.dll` absent, no
clang on PATH, no `libclang.dll` under Visual Studio), and the base has no
sibling crates beside the shipped consumer tree (`C:\fswth` held only
`tools\img-vhd-install.log`), while `xfs-win-driver/Cargo.toml` path-depends on
`../winfsp-rs`, `../winfsp-fs-skeleton`, `../rust-fs-core` and `../rust-fs-xfs`.
The 2026-11-03 records include the xfs workload; the new records here do not.

A candidate default is acceptable only when every scenario passes and no
workload's median wall time is more than **25%** slower than the same workload
at 4096 MiB / 4 CPUs in the same sweep. That threshold is recorded now and is
not yet applied: the 3072 MiB / 4 CPU cell, the 2048 MiB cells and the 4096 MiB
/ 4 CPU repeat, and the xfs workload, are still incomplete.

## What was run

Each run boots a fresh instance of the base at one memory / CPU size, samples
guest memory every 2 seconds over SSH, records host load average and other
QEMU VMs, and runs in order:

1. rust-fs-ntfs `mac-format-tiny-32mib` (the shipping/smoke path).
2. rust-fs-ntfs `smoke` (5 scenarios, including chkdsk validation through a
   VHD).

The host-side `target/test-opt/rust-ntfs` CLI was built first in the consumer
worktree with `cargo build --profile test-opt --locked --features harness --bin
rust-ntfs`. The sweep ran with `--slots 3` because two other QEMU VMs were
already running on the homelab at the start (the script's default slot budget
of 2 refused; the two other VMs are listed in `other_vms_before` in
`results.json`).

The host-side script needed two fixes to run on Linux: `host_memory()` called
macOS-only `vm_stat` and `other_vms()` matched only `/opt/homebrew/bin/...`.
Both now work on Linux and every host record carries `load_1` / `load_5` /
`load_15` and `cpus`; `remove_state()` also removes the instance
`active-runs.json` / `active-runs.lock` files left by `local-vm.py`.

Commands (from the `fs-windows-test-harness` worktree):

```sh
RUSTUP_TOOLCHAIN=1.95.0 python3 -u -B tests/vm-size-live.py \
  --state-root /home/chris/tmp/win-65/states \
  --workload /home/chris/tmp/win-65/rust-fs-ntfs:mac-format-tiny-32mib \
  --workload /home/chris/tmp/win-65/rust-fs-ntfs:smoke \
  --size 3072:4 --first-round 1 --rounds 1 --slots 3 --slot-wait 60 \
  --output /home/chris/tmp/win-65/results.json
```

## Results

The complete resumed state is in [results.json](results.json) (the five
2026-11-03 records followed by the 2026-12-31 homelab record). The new record:

| MiB | CPUs | Round | Result | tiny wall s | tiny peak MiB | smoke wall s | smoke result | guest peak MiB | guest commit MiB | pages out/s | host load before -> during -> after | other VMs |
| ---: | ---: | ---: | --- | ---: | ---: | ---: | --- | ---: | ---: | ---: | --- | --- |
| 3072 | 4 | 1 | tiny 1/1 passed; smoke interrupted | 134.2 | 1472 | 68.4 | exit 255, 0/0 (SSH banner timeout during ship) | 2378 | 2186 | 0 | 17.56/19.30/19.72 -> 28.40/28.46/23.55 -> 24.20/27.12/23.41 | none |

The guest booted in 37.9 s at 3065 MiB visible / 4 CPUs. `mac-format-tiny-32mib`
passed 1/1 (78.68 s runner, 134.2 s wall) with chkdsk validation. The `smoke`
run then hit `Connection timed out during banner exchange` / `Connection to
127.0.0.1 port 22370 timed out` during its `scp` upload, exit 255 with 0
scenarios executed; that is a host SSH timeout under load (the host load
average rose to 28.46 on 32 CPUs during the run, see 2026-12-15 for the same
transient SSH connect timeout on the homelab), not a scenario failure. The
cell is therefore **incomplete**: delete its record from `results.json` before
resuming 3072 MiB / 4 CPUs round 1, because the resumable script skips any
size/CPU/round already present.

The older 2026-11-03 rows (macOS host, all three workloads) are in
[2026-11-03/results.json](../vm-size-2026-11-03/results.json) and summarised in
[2026-11-03/README.md](../vm-size-2026-11-03/README.md).

## Remaining

- 2048 MiB, 2 and 4 CPUs, two rounds each (the 2026-11-03 round 1 is the only
  2048 MiB / 2 CPU run; it paged out and was slow).
- 3072 MiB, 4 CPUs, round 1 (its partial record above is interrupted by host SSH timeout and must be rerun) and round 2.
- 4096 MiB, 2 and 4 CPUs, round 2.
- xfs-win-driver `win-mount` on every cell: needs LLVM/libclang and the four
  sibling crates in the guest base (or shipped with the consumer tree), or a
  base provisioned with them. The images are already available from the CI
  artifact.
- Then apply the 25% threshold above and set `scripts/local-vm.py` defaults if
  a smaller size qualifies.
