### Added

- **`scripts/installed-driver.py` tests a published driver installer in a
  clean Windows guest.** It installs `Setup.exe`, opens an image through its
  Explorer menu entry, hot-plugs a USB disk, reboots and uninstalls, checking
  file contents against what the reference `mkfs` was given
  (`docs/installed-driver.md`).
