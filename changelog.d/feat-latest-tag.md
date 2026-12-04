### Added

- **Consumer pipelines can use the `latest` tag.** Publishing a release
  advances `latest` when its version is at least as high as the release it
  already points to. Consumers can use a version tag to reproduce an older run.
