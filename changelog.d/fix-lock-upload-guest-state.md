### Fixed

- When the matrix lock's helper or staged-file upload fails, the log now says
  which of the guest's workdir, lock directory and owner directory exist, so a
  bare `scp: dest open ".../.fswth-matrix.lock/<token>/matrix-run-lock.ps1": No
  such file or directory` names the guest's state. A consumer pinned to a
  harness older than v4.8.0 (rust-fs-ntfs pins v4.3.0) still lacks the earlier
  fix that makes the directory before the upload.
