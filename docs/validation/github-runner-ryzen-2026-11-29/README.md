# x64 guest, `run` and one GitHub job on the Ryzen (2026-11-29)

Host: the Ryzen homelab server (AMD Ryzen 9 9950X, 32 threads, 31 GiB, Debian 13,
KVM), shared with k3s and other QEMU guests (load average 15-44 during the runs).
Guest: 4 vCPU, 4096 MiB, Windows 11 IoT Enterprise LTSC 2024 Evaluation x64,
build 26100.

## Install (closes the live proof owed by #80)

| Step | Result | Time |
| --- | --- | --- |
| `prepare` | x64 ISO from Microsoft, other media verified | ISO ~2 min; virtio-win from fedorapeople ran at ~0.5 MB/s and was copied from another host's verified cache instead |
| `up --install`, `boot-installer` | OVMF stops at the UEFI shell as on ARM64; `boot-installer` started setup | - |
| `wait` | Setup finished, SSH ready | 26 min 45 s |
| `provision` | Activated (expires 2027-02-27), WinFsp installed | 42 s |
| `down` | Clean shutdown | 32 s |

## `run`

`run --program hello --entry test.ps1`: a fresh copy booted, a 64 MiB
write/read/hash check passed, results came back, the copy was deleted.
`run.json` seconds: boot 30.0, upload 7.6, program 12.8, collect 1.9,
shutdown 49.7, total 101.9.

## One GitHub Actions job

`github-runner-once.py` served rust-fs-ntfs's `ryzen-windows-proof` workflow
(branch `ci/ryzen-windows-runner-proof`), labels
`self-hosted, Windows, X64, ryzen-windows-proof`.

The first two attempts failed the same way: Windows Update in the copy
downloaded KB5135000 and KB5050575, installed them and rebooted the guest
(Kernel-Power 109 "Power Action Reboot", at 7 and 4 minutes after boot). The
job lost its runner and SSH dropped until the guest came back. Disabling
`wuauserv` and `UsoSvc` alone was not enough: the second copy re-enabled
`wuauserv` and installed the same update again.

Fix (`finish.ps1` `Disable-AutomaticUpdates`): Windows Update policy points at
a nonexistent server (`WUServer=http://127.0.0.1:9`, `UseWUServer=1`,
`DoNotConnectToWindowsUpdateInternetLocations=1`,
`DisableWindowsUpdateAccess=1`), automatic updates and reboots are off, Store
auto-download is off, and both services stay disabled. Applied to the existing
base with `up`, the function, `down --save`.

- 15-minute idle `run` afterwards: 0 Windows Update events, no reboot.
- Third attempt: [run 46305245090, attempt 3](https://github.com/antimatter-studios/rust-fs-ntfs/actions/runs/46305245090)
  succeeded. Every step passed; the job reported `Microsoft Windows 11 IoT
  Enterprise LTSC Evaluation`, build 26100, 4 logical processors, runner
  `ryzen-windows-proof-1795986115 (Windows X64)`, user `fswth`. Runner
  connected 21:02:46, job ran 21:02:48-21:04:04, runner removed its
  registration and exited 0. `run.json` seconds: boot 26.0, upload 7.2,
  program 96.6, collect 1.6, shutdown 7.0, total 138.4.
