# Testing a published installer in a clean guest

`scripts/installed-driver.py` does what a person would do with a driver's
`Setup.exe`, in a throwaway guest made from a provisioned base
([qemu-vm.md](qemu-vm.md)). The base is only read.

```sh
python3 scripts/installed-driver.py --base /var/lib/fswth/x64/current \
    --setup my-driver-1.2.3-x64-Setup.exe --sha256 <the release's digest> \
    --config ../my-driver/installed-driver.toml --results results/1.2.3
```

| Step | What must hold |
|---|---|
| Install | On a guest without WinFsp, `Setup.exe` installs silently with WinFsp, and the service runs and starts by itself. |
| Menu entry | The `.img` file's own shell menu holds the driver's entry, and invoking it mounts a drive whose every file and folder is as written. |
| Ctrl-C | Sent to the mount window, it releases the drive. |
| USB disk | A hot-plugged USB disk, GPT with the filesystem in partition 1, mounts by itself and reads as written; unplugged, the drive goes. |
| Reboot | With the disk attached, the service runs again and mounts it. |
| Uninstall | Services, registry keys, files, the Start menu and PATH are as they were, WinFsp apart, which other programs may use. |

A step that cannot run fails. The host decides the files' contents and the
UUID before the reference `mkfs` writes them, so the driver under test has no
part in what it is held to. The drive's format and serial number are checked
too. `report.json` records the installer's SHA-256, each step and what was
not proven.

**Not proven:** a physical USB controller, card reader or pulled cable (the
disk is QEMU's emulated USB storage); the UAC and SmartScreen prompts, which
an install over SSH never meets; and the other architecture's installer, since
the guest's architecture is the host's.

## The driver's config

```toml
name = "my-driver"          # the Apps entry and the folder in Program Files
exe = "my.exe"
service = "MyWatcher"
menu = "Mount as myfs"      # the menu entry's text
format = "myfs"             # what Windows calls the drive's filesystem
mkfs = ["mkfs.myfs", "-U", "{uuid}", "--rootdir", "{tree}", "{image}"]
image_mib = 300
```
