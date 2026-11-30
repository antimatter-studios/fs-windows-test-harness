### Fixed

- **Windows runner jobs find `jq`.** GitHub's hosted Windows images have it, so workflows call it, and a job on the runner base failed there. `runner-tools` now installs jq 1.8.2 (pinned by size and SHA-256) on the machine `PATH`. Refresh an existing runner base with `local-vm.py runner-tools` and republish it.
