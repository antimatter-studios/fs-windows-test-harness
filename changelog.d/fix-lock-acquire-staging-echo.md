### Fixed

- The matrix lock's `Acquire` now confirms that the owner's staging directory
  exists when it returns, and says so in the log. A later "upload directory is
  missing" therefore means the directory was removed after `Acquire`, and not
  that `Acquire` never ran (`rust-fs-ntfs` run 48971468390, where the helper
  upload failed with a bare `scp: dest open ... No such file or directory`).
