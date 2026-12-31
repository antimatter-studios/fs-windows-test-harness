# Windows VM sizes: homelab live sweep, 2026-12-31

## Status

**Partial live measurements; the defaults stay at 4096 MiB and 2 CPUs.**
On 2026-12-31 the owner approved running the live sizing sweep on the homelab,
verbatim: "you could do this now if you wanted on the homelab, I'm ok with
that". The sweep was resumed from
[2026-11-03](../vm-size-2026-11-03/README.md) with `tests/vm-size-live.py`.
The interrupted 3072 MiB / 4 CPU round 1 record was replaced by a complete
rerun and round 2 was run as well: round 1 passed, round 2 failed two of five
smoke scenarios at `ship-to-vm` while the guest paged out (see Results). A
later 4096 MiB / 2 CPU round 2 cell passed all 6 scenarios, but on a contended
host beside another Windows VM, so its wall times are not comparable with round
1. A 2048 MiB / 4 CPU round 1 cell then passed all 6 scenarios on a much
quieter host, though the guest paged out heavily. A 2048 MiB / 2 CPU round 2
cell then ran on a heavily contended host (load 26.82 -> 31.48 -> 36.82 on 32
CPUs, three other QEMU VMs): its tiny scenario passed 1/1 but took 430.1 s
wall, the smoke preflight failed with an SSH banner timeout (exit 2, 0/0
scenarios), and Windows did not shut down within 300 s, so the cell is
incomplete and still owes a quiet-host round 2. A 2048 MiB / 4 CPU round 2
cell then passed all 6 scenarios but on an even more contended host (load
43.34 -> 46.69 -> 58.73 on 32 CPUs, three other QEMU VMs, three more at the
end): boot took 184.2 s, tiny 682.1 s wall, smoke 1314.6 s wall, and the guest
paged out heavily (peak 8962 pages out/s), so its timings are not comparable
with round 1 either. A 4096 MiB / 4 CPU round 2 cell then passed all 6
scenarios, but on a host whose load was 18-24 on 32 CPUs beside other QEMU
VMs, so its wall times are inflated against round 1 as well. A 3072 MiB / 4
CPU round 3 confirmation cell then passed all 6 scenarios on a host whose load
was 26-37 on 32 CPUs beside several other QEMU VMs, so it confirms that 3072
MiB / 4 CPUs can pass the full matrix but its wall times are inflated too; the
round 2 ship-to-vm failures remain recorded. Finally, a complete 2048 MiB / 2
CPU round 2 cell passed all 6 scenarios on a host whose load was 8-16 on 32
CPUs beside other QEMU processes, replacing the earlier contended partial
attempt (boot 24.9 s, tiny 89.3 s wall, smoke 461.7 s wall, guest paging).

This pass ran on the homelab Linux x86_64 KVM host (Ryzen 9 9950X, 32 logical
CPUs, ~29 GiB RAM) against the provisioned x64 Windows base at
`~/.local/share/fs-windows-test-harness/x64` (4 CPUs / 4096 MiB, Rust 1.95.0
x86_64-pc-windows-msvc, WinFsp installed, `rust-img-vhd.exe` present). The base
was unchanged after the runs (`Base unchanged` in the sweep output).

The sweep used `fs-windows-test-harness` `origin/main` at `7657794`,
`rust-fs-ntfs` `origin/main` at `034fadf5` (the 4096 MiB / 2 CPU round 2 and
2048 MiB / 4 CPU round 1 cells used the newest `rust-fs-ntfs` `origin/main` at
`e62e71f1` at run time, and the 2048 MiB / 4 CPU round 2, 4096 MiB / 4 CPU
round 2, 3072 MiB / 4 CPU round 3 and complete 2048 MiB / 2 CPU round 2 cells
used the newest `origin/main` at `d1e885ef`) and `xfs-win-driver` `origin/main` at
`dcab2ae`. The 2048 MiB /
4 CPU round 1, 2048 MiB / 2 CPU round 2, 2048 MiB / 4 CPU round 2 and
4096 MiB / 4 CPU round 2 cells ran under QEMU 10.0.13 on the homelab. The `xfs-matrix-images` artifact
was downloaded from xfs-win-driver CI run 52937496606 (artifact 18318531066).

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
not yet applied: the xfs workload is still unmeasured, the 3072 MiB / 4 CPU
cell has one clean pass, one failed round and a round 3 pass under host
contention that inflated its timings, the 4096 MiB / 2 CPU and 4096 MiB / 4
CPU round 2 cells passed under host contention that inflated their timings,
the 2048 MiB / 4 CPU round 1 passed while paging out heavily and round 2
passed only on a host loaded above its CPU count, and the 2048 MiB / 2 CPU
round 2 is now complete (6/6 passed) but was measured at host load 8-16 on 32
CPUs beside other QEMU processes, so its timings are inflated against the
2026-12-31 round 1 and need a quieter-host repeat if used for the threshold.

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
  --size 3072:4 --first-round 1 --rounds 2 --slots 3 --slot-wait 60 \
  --output /home/chris/tmp/win-65/results.json
```

The rerun used `--slots 8` because other QEMU processes were running on the
host; the slot count only gates starting a run, not the measurements.

## Results

The complete resumed state is in [results.json](results.json) (the five
2026-11-03 records followed by the 2026-12-31 homelab records). The new
records:

| MiB | CPUs | Round | Result | tiny wall s | tiny peak MiB | smoke wall s | smoke result | guest peak MiB | guest commit MiB | pages out/s | host load before -> during -> after | other VMs |
| ---: | ---: | ---: | --- | ---: | ---: | ---: | --- | ---: | ---: | ---: | --- | --- |
| 3072 | 4 | 1 | tiny 1/1 passed; smoke 5/5 passed | 84.3 | 1402 | 363.5 | 5/5 passed | 2454 | 2307 | 0 | 13.15/15.79/21.02 -> 20.42/15.60/18.41 -> 24.34/17.00/18.77 | 2 |
| 3072 | 4 | 2 | tiny 1/1 passed; smoke 3/5 (2 ship-to-vm failures) | 92.4 | 1339 | 330.8 | exit 101, 3/5 | 2571 | 2423 | 3923 | 24.34/17.00/18.77 -> 8.43/13.96/16.97 -> 8.90/13.73/16.83 | 2 |
| 4096 | 2 | 2 | tiny 1/1 passed; smoke 5/5 passed | 126.5 | 1815 | 583.6 | 5/5 passed | 2493 | 2343 | 0 | 4.44/8.14/10.95 -> 15.39/16.54/14.86 -> 17.35/16.96/15.03 | 2 |
| 2048 | 4 | 1 | tiny 1/1 passed; smoke 5/5 passed | 80.8 | 1171 | 353.2 | 5/5 passed | 1987 | 2494 | 2938 | 3.27/9.73/12.46 -> 5.07/8.83/11.12 -> 4.76/8.63/11.03 | 1 |
| 2048 | 2 | 2 | tiny 1/1 passed; smoke 5/5 passed | 89.3 | 1144 | 461.7 | 5/5 passed | 1910 | 2416 | 2036 | 9.55/13.19/15.45 -> 8.09/15.10/16.13 -> 7.92/14.95/16.08 | 3 |
| 2048 | 4 | 2 | tiny 1/1 passed; smoke 5/5 passed | 682.1 | 1062 | 1314.6 | 5/5 passed | 1982 | 2555 | 8962 | 43.34/37.46/34.60 -> 46.69/47.86/46.95 -> 58.73/49.93/47.66 | 3 |
| 4096 | 4 | 2 | tiny 1/1 passed; smoke 5/5 passed | 113.2 | 1576 | 674.3 | 5/5 passed | 2541 | 2572 | 0 | 19.94/17.31/21.86 -> 17.93/23.30/24.02 -> 18.12/22.55/23.73 | 4 |
| 3072 | 4 | 3 | tiny 1/1 passed; smoke 5/5 passed | 181.6 | 1462 | 1194.1 | 5/5 passed | 2724 | 2511 | 0 | 31.21/22.47/24.66 -> 25.87/30.42/32.54 -> 37.35/33.12/33.27 | 6 |

The first attempt at 3072 MiB / 4 CPUs round 1 was interrupted by an SSH
banner timeout during the smoke `scp` upload (boot 37.9 s, tiny 1/1 passed in
78.68 s runner / 134.2 s wall, smoke exit 255 with 0/0 scenarios); its record
was replaced by the complete rerun above. The rerun round 1 booted in 25.1 s
at 3065 MiB visible / 4 CPUs and passed all 6 scenarios, with chkdsk
validation and no paging.

Round 2 booted in 14.1 s and passed `mac-format-tiny-32mib` (1/1) and three
smoke scenarios, but `mac-format-mac-write-win-repeat-mount-3-win-chkdsk` and
`mac-format-mkdir-set-dirty-win-chkdsk` both failed at `ship-to-vm` (exit 1
after 52 s; the runner reports `step 4 (ship-to-vm) exit Some(1) != expected
0` and `step 5 (ship-to-vm) exit Some(1) != expected 0`, exit 101, 3/5
passed). The guest paged out during that round (peak 3923 pages out/s, peak
commit 2423 MiB against 3065 MiB visible), unlike both rounds at 2 CPUs and
round 1 at 4 CPUs. This cell therefore has one clean pass and one failed
round, so 3072 MiB / 4 CPUs does not qualify as failure-free.

The 4096 MiB / 2 CPU round 2 run booted in 35.5 s and passed all 6 scenarios,
but another 4 CPU Windows VM (`pid 1670559`, outside this sweep's earlier
processes) was running on the host throughout, with host load rising from
4.44/8.14/10.95 to 17.35/16.96/15.03. Its smoke wall time was 583.6 s against
143.3 s in round 1, and its tiny wall time 126.5 s against 43.3 s, so the cell
is a pass but its timing cannot be compared with the quieter round 1; the
script was stopped after this cell completed to keep the pass bounded, so its
closing `Base unchanged` print was not reached (each instance still ran on a
throwaway overlay of the read-only base and shut down cleanly).

The 2048 MiB / 4 CPU round 1 run booted in 13.9 s at 2041 MiB visible / 4
CPUs and passed all 6 scenarios (tiny 1/1, wall 80.8 s / runner 39.25 s / peak
1171 MiB; smoke 5/5, wall 353.2 s / runner 309.89 s; scenarios 148.4, 309.9,
105.3, 90.9 and 194.6 s). The guest paged out heavily: peak commit 2494 MiB
against 2041 MiB visible, minimum available 54 MiB, peak 2938 pages out/s and
279643 pages in/s, so it passed but the guest had almost no free memory. Host
load was 3.27/9.73/12.46 -> 5.07/8.83/11.12 -> 4.76/8.63/11.03 on 32 CPUs,
with one other QEMU VM at the start (`pid 3054838`) and four QEMU processes
listed at the end; the script reached its closing `Base unchanged` print.

The 2048 MiB / 2 CPU round 2 cell was first attempted on a heavily loaded
host (load 26.82/20.18/16.71 -> 31.48/32.90/25.18 -> 36.82/32.86/27.06 on 32
CPUs, three other QEMU processes at the start, `pids 3913424, 3913426,
3966782`): it booted in 108.1 s, tiny passed 1/1 in 430.1 s wall, smoke stopped
at preflight after 11.4 s with an SSH banner timeout (exit 2, 0/0 scenarios),
and Windows did not shut down within 300 s. That incomplete record was replaced
by a complete rerun on a quieter host. The rerun booted in 24.9 s at 2041 MiB
visible / 2 CPUs with host load 9.55/13.19/15.45 -> 8.09/15.10/16.13 ->
7.92/14.95/16.08 on 32 CPUs, three other QEMU processes at the start and one
after. `mac-format-tiny-32mib` passed 1/1 (wall 89.3 s, runner 40.91 s, peak
1144 MiB) and smoke passed 5/5 (wall 461.7 s, runner 410.31 s; scenarios 257.0,
282.4, 221.2, 193.0 and 217.3 s). Guest peak was 1910 MiB, commit 2416 MiB
against 2041 MiB visible, minimum available 131 MiB, peak 2036 pages out/s and
261552 pages in/s, CPU mean 55.8%; the guest paged out. The VM shut down
cleanly and the base hashes were unchanged (`Base unchanged`). The cell is a
complete pass, though still slower than the 2026-11-03 round 1 (tiny 52.7 s,
smoke 169 s), so its timings need a quieter-host repeat if used for the 25%
threshold.

The 2048 MiB / 4 CPU round 2 run booted in 184.2 s at 2041 MiB visible / 4
CPUs on a heavily contended host: load was 43.34/37.46/34.60 -> 46.69/47.86/46.95
-> 58.73/49.93/47.66 on 32 CPUs, with three other QEMU processes at the start
(`pids 1384998, 1385000, 1693500`) and three listed at the end. It passed all
6 scenarios: tiny 1/1 (wall 682.1 s / runner 316.25 s / peak 1062 MiB) and
smoke 5/5 (wall 1314.6 s / runner 1080.83 s; scenarios 564.4, 601.8, 508.8,
480.0 and 600.7 s). The guest paged out heavily: peak commit 2555 MiB against
2041 MiB visible, minimum available 59 MiB, 8962 pages out/s and 119006 pages
in/s, CPU mean 69.5%. The cell therefore has two passes, but round 2's timings
under host load above its CPU count are not comparable with round 1 and a
quiet-host repeat would be needed before using them against the 25% threshold.
The base hashes were unchanged (`Base unchanged`), and the VM shut down
cleanly.

An earlier 4096 MiB / 4 CPU round 2 attempt started on the same homelab host
during heavy contention (load rising to 66.44 on 32 CPUs, four QEMU processes
running). It booted in 88.3 s and then the guest-tools status query timed out
over SSH after 120 s, before either workload started; no scenario ran, the VM
shut down cleanly, the base hashes were unchanged (`Base unchanged`), and the
empty record was removed from `results.json` so the cell resumed as
unmeasured.

The completed 4096 MiB / 4 CPU round 2 run then booted in 82.4 s at 4089 MiB
visible / 4 CPUs and passed all 6 scenarios: tiny 1/1 (wall 113.2 s / runner
64.94 s / peak 1576 MiB) and smoke 5/5 (wall 674.3 s / runner 593.15 s;
scenarios 323.7, 528.1, 323.2, 264.3 and 328.7 s). Guest peak was 2541 MiB,
commit 2572 MiB, minimum available 1548 MiB, pages out/s 0, CPU mean 51.5%.
The host was still contended: load was 19.94/17.31/21.86 -> 17.93/23.30/24.02
-> 18.12/22.55/23.73 on 32 CPUs, with four entries in `other_vms_before`
(`pids 1185334, 1205474, 1215095, 1215097`, one of them defunct, including a
2 CPU Linux guest and another Windows VM), so boot, tiny and smoke took 82.4,
113.2 and 674.3 s against 28.9, 46.7 and 231.6 s in the 2026-11-03 round 1.
The cell is a complete pass but its timings are inflated; it needs a
quieter-host repeat before being used against the 25% threshold. The base
hashes were unchanged (`Base unchanged`), and the VM shut down cleanly.

The 3072 MiB / 4 CPU round 3 confirmation run booted in 74.7 s at 3065 MiB
visible / 4 CPUs and passed all 6 scenarios: tiny 1/1 (wall 181.6 s / runner
122.11 s / peak 1462 MiB) and smoke 5/5 (wall 1194.1 s / runner 1087.48 s;
scenarios 671.4, 966.5, 589.4, 505.5 and 581.8 s). Guest peak was 2724 MiB,
commit 2511 MiB, minimum available 341 MiB, pages out/s 0, CPU mean 64.0%.
The host was contended: load was 31.21/22.47/24.66 -> 25.87/30.42/32.54 ->
37.35/33.12/33.27 on 32 CPUs, with six entries in `other_vms_before` (pids
3066750, 3201575, 3201577, 3317672, 3324326, 3327201, including other QEMU
VMs), so boot, tiny and smoke took 74.7, 181.6 and 1194.1 s against 25.1,
84.3 and 363.5 s in round 1. This confirms 3072 MiB / 4 CPUs passes the full
matrix (including the two scenarios that failed at `ship-to-vm` in round 2),
but the timings are inflated and round 2's failure remains recorded, so this
cell still needs a quiet-host timing repeat if its timings are used. The base
hashes were unchanged (`Base unchanged`), and the VM shut down cleanly.

The older 2026-11-03 rows (macOS host, all three workloads) are in
[2026-11-03/results.json](../vm-size-2026-11-03/results.json) and summarised in
[2026-11-03/README.md](../vm-size-2026-11-03/README.md).

## Remaining

- 2048 MiB, 2 CPUs, a quieter-host repeat if its timings are to be used against
  the 25% threshold (the complete 2026-12-31 round 2 passed 6/6 at host load
  8-16 on 32 CPUs beside other QEMU processes, with guest paging; tiny 89.3 s
  and smoke 461.7 s against 52.7 s and 169 s in the 2026-11-03 round 1).
- 2048 MiB, 4 CPUs, a quiet-host repeat if its timings are to be used (round 1
  passed while paging out heavily and round 2 passed while host load was
  43-59 on 32 CPUs, with the guest paging out heavily).
- 3072 MiB, 4 CPUs, a quiet-host repeat if its timings are used, and a
  decision on the round 2 ship-to-vm failures (round 3 passed all 6 scenarios
  but on a host loaded 26-37 on 32 CPUs with several other QEMU VMs).
- A quieter-host repeat of 4096 MiB / 4 CPUs round 2 if its timings are used
  against the 25% threshold (it passed all 6 scenarios under host load 18-24
  on 32 CPUs and other QEMU VMs, with boot 82.4 s against 28.9 s and smoke
  674.3 s against 231.6 s in the 2026-11-03 round 1).
- A quieter-host repeat of 4096 MiB / 2 CPUs round 2 if its timings are to be
  used against the 25% threshold.
- xfs-win-driver `win-mount` on every cell: needs LLVM/libclang and the four
  sibling crates in the guest base (or shipped with the consumer tree), or a
  base provisioned with them. The images are already available from the CI
  artifact.
- Then apply the 25% threshold above and set `scripts/local-vm.py` defaults if
  a smaller size qualifies.
