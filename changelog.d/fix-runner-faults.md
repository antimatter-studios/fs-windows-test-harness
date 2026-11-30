### Fixed

- Windows runner jobs can replace the bootstrap SSH keys for localhost testing. Refresh an existing runner base with `local-vm.py runner-tools` and republish it.
- The x64 guest omits QEMU's empty DVD drive so disk volume queries can run without an unsupported device.
