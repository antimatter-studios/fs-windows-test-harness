### Fixed

- The matrix lock's file upload makes the owner's staging directory under the
  lease before it copies anything into it. `scp` into
  `.fswth-matrix.lock/<token>/` failed with "No such file or directory" when
  that directory was gone although the lock was still this run's — and the
  message named a path rather than the lock it had lost (`rust-fs-ntfs` run
  48971468390, twice on one Windows runner). The call that makes the
  directory is the lock's own `Invoke`, so an owner that has been reclaimed is
  refused with "ownership changed" instead, and the guarded move is still the
  only thing that puts a file where a command may run it.
