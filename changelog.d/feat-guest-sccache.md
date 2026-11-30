### Added

- **Windows jobs can share a compile cache.** `runner-tools` installs sccache 0.19.0 (pinned by size and SHA-256) into the base. When a launcher has `SCCACHE_BUCKET` set, `github-runner-once.py` passes its `SCCACHE_*` settings, and the S3 key that goes with them (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`), to the job. The guest then starts the sccache server before the runner and builds Rust through it (`RUSTC_WRAPPER`), unless the job sets its own wrapper. The runner's log and `sccache-stats.txt` in the results show the job's hits and misses. Every job used to compile all of its dependencies from nothing in a fresh guest. Without `SCCACHE_BUCKET`, jobs run as before.
- **`scripts/sccache-prune.py` keeps the compile cache from growing without end.** Run daily, it deletes objects written more than `--days` ago (default 14), page by page through the bucket listing, with requests signed by curl as the media cache's are. `--dry-run` reports what it would delete.

### Fixed

- **`runner-tools` runs again on a base that already has the balloon driver.** The second run failed copying `blnsvr.exe`, which the running BalloonService held open. It stops the service before copying and starts it again after.
