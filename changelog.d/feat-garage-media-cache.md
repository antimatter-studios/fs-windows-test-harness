### Added

- **`prepare` reads and fills a shared media cache.** Each pinned download is looked for in the local media folder, then an S3 bucket (`fswth-media` on the Ryzen's Garage, configured by `~/.config/garage/fswth-media.env`), then its original source; anything downloaded from the source is uploaded to the bucket. Cached files are verified against their pinned SHA-256 like downloads, and a cache that is missing, unreachable or wrong only costs the download. (#84)
