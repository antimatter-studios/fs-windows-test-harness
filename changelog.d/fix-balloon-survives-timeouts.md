### Fixed

- **One slow QMP reply no longer ends the balloon controller.** On a busy host (the Ryzen at a load average of about 50) one `qom-get` timed out after 10 s, and the controller stopped for the rest of the job, leaving the guest at whatever size it had. A failed sample is now skipped. The controller gives up only after six failures in a row, and the `Balloon:` line counts skipped samples.
