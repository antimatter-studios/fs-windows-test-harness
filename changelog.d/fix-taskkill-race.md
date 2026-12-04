### Fixed

- **An op whose mount process has already exited no longer fails.** The mount-op-unmount scripts tree-kill the mount with `taskkill` once the op is done. When the mount had already exited, taskkill's "process not found" became a terminating error under the scripts' error preference, and a step whose op had worked exited 1 (seen on `win-rmdir` in the smoke job). The kill now ignores a process that is gone, still tree-kills a live one, and the step's exit code comes from the op alone.
