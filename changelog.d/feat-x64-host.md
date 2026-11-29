### Added

- **The local QEMU guest runs on Linux x86_64 hosts with KVM.** The guest's architecture follows the host's: an x86_64 host prepares, installs and runs the x64 build of the same Windows 11 IoT Enterprise LTSC 2024 evaluation (`q35`, OVMF, Hyper-V enlightenments), with the same commands, reset point and shared-base instances. `prepare` downloads only its own architecture's media, and `vm.json` records the guest's `arch`. ARM64 hosts are unchanged, and existing state stays ARM64. (#80)
