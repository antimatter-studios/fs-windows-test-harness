### Added

- **A run that loses SSH says why.** When SSH to the guest ends with 255, `local-vm.py run` waits at most 120 s for Windows to come back, then prints the cause, QEMU's reset, panic and shutdown events with times, Windows' crash events with the bugcheck code, and the names of new dump files. The exit status stays 255.

### Changed

- **The base writes a small crash dump.** `provision` and `runner-tools` set `CrashDumpEnabled` to 3 (256 KiB). Windows' default is a kernel dump, up to gigabytes per crash. An existing base changes when `runner-tools` is run on it again.
