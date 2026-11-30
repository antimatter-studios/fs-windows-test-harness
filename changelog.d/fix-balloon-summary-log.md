### Fixed

- **A run's log says what the balloon did.** `local-vm.py run` kept the balloon controller's summary only in `run.json`, which a launcher pod throws away with its work directory, so the pod log of a cluster job gave no sign whether the guest gave memory back. The run now ends with one `Balloon:` line: how many samples were taken, the smallest and largest size the guest held against its `-m`, and how many times the target changed, or why there were no samples (the guest's driver never reported, or the controller failed).
