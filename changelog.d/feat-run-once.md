### Added

- **`local-vm.py run` runs one program in a throwaway copy of the guest.** It boots a copy of the provisioned base, uploads a directory, runs one PowerShell script, copies its results and a `run.json` of timings back, then shuts the copy down and deletes it. The base is never written, so every run starts clean. (#82)
- **`github-runner-once.py` runs one GitHub Actions job in that throwaway guest.** It installs the pinned GitHub runner, registers it with a single-use just-in-time configuration read from standard input, takes one job and is destroyed (`docs/github-runner.md`). (#82)

### Changed

- **Provisioning turns off Windows Update in the guest.** Updates in a throwaway copy rebooted it mid-job on the Ryzen. The update policy now points at a nonexistent server and the update services are disabled; bases are updated deliberately (`docs/qemu-vm.md`). (#82)
