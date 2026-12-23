#!/usr/bin/env python3
"""Test a published driver installer the way a person would, in a clean guest.

  installed-driver.py --base STATE --setup Setup.exe --config installed-driver.toml --results DIR

In a throwaway guest made from the provisioned base STATE (docs/qemu-vm.md):

  install     remove the base's WinFsp, install Setup.exe silently, WinFsp with it
  menu        open an image through its Explorer menu entry, read every file,
              and end the mount with Ctrl-C
  disk        plug in a USB disk with the filesystem in a GPT partition, wait
              for the service to mount it, read every file, and unplug it
  reboot      with the disk attached: the service runs again and mounts it
  uninstall   nothing is left that was not there before, WinFsp apart

What the files must hold is decided here, before the reference mkfs named in
the config writes them; the driver under test has no part in it. A step that
cannot run fails. The disk is QEMU's emulated USB storage: this proves nothing
about a physical USB controller, a card reader, or a real cable being pulled.
The guest's architecture is the host's, so one run tests one installer.
"""
import argparse
import base64
import hashlib
import importlib.util
import json
import random
import re
import shutil
import subprocess
import sys
import time
import tomllib
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("local_vm", HERE / "local-vm.py")
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)

GUEST = "C:/installed-driver"
KEYS = {"name", "exe", "service", "menu", "format", "mkfs", "image_mib"}
SECTOR = 512
FIRST = 2048  # the partition's first sector


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def load(path):
    config = tomllib.loads(Path(path).read_text())
    if set(config) != KEYS:
        raise SystemExit(f"{path}: expected exactly {sorted(KEYS)}, found {sorted(config)}")
    for token in ("{uuid}", "{image}", "{tree}"):
        if not any(token in word for word in config["mkfs"]):
            raise SystemExit(f"{path}: mkfs names no {token}")
    return config


def make_tree(root, seed):
    """Write files with known contents; return what a reader must find."""
    noise = random.Random(seed)
    files = {
        "hello.txt": f"known text {seed}\r\n".encode(),
        "empty.bin": b"",
        "one-byte.bin": b"\x00",
        "big.bin": noise.randbytes(3 * 1024 * 1024 + 17),
        "repeating.txt": b"the same line again\n" * 50_000,
        "folder/nested/deep.bin": noise.randbytes(70_001),
        "folder/caf\u00e9 \u65e5\u672c.txt": "caf\u00e9 \u65e5\u672c\n".encode(),
    }
    folders = {"folder", "folder/nested", "empty folder"}
    for folder in folders:
        (root / folder).mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (root / name).write_bytes(data)
    return {
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        "folders": sorted(folders),
    }


def make_image(config, work, name, seed):
    """An image from the reference mkfs, its contents and its UUID."""
    tree, image, ident = work / f"{name}-tree", work / f"{name}.img", str(uuid.uuid4())
    tree.mkdir()
    want = make_tree(tree, seed)
    with open(image, "wb") as f:
        f.truncate(config["image_mib"] << 20)
    words = [w.format(uuid=ident, image=image, tree=tree) for w in config["mkfs"]]
    subprocess.run(words, check=True, stdout=subprocess.DEVNULL, timeout=120)
    want["serial"] = f"{ident[:4]}-{ident[4:8]}".upper()
    return image, want


def make_disk(image, disk):
    """The image as partition 1 of a GPT disk, as a Linux PC would write it."""
    sectors = -(-image.stat().st_size // SECTOR)
    with open(disk, "wb") as f:
        f.truncate((FIRST + sectors + 2048) * SECTOR)
    table = f"label: gpt\nstart={FIRST}, size={sectors}, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4\n"
    subprocess.run([shutil.which("sfdisk") or "/usr/sbin/sfdisk", "--quiet", disk],
                   input=table, text=True, check=True, timeout=30)
    with open(image, "rb") as src, open(disk, "r+b") as dst:
        dst.seek(FIRST * SECTOR)
        shutil.copyfileobj(src, dst)


def volume_problems(got, want, config):
    """How a volume read in the guest differs from what was written."""
    problems = []
    for path in sorted(set(want["files"]) | set(got["files"])):
        a, b = want["files"].get(path), got["files"].get(path)
        if a != b:
            problems.append(f"{path}: written {a or 'never'}, read {b or 'nothing'}")
    # A single folder comes back from PowerShell 5.1 as a string.
    folders = got["folders"] if isinstance(got["folders"], list) else [got["folders"]]
    # A filesystem's own top-level folder (lost+found) is not one of ours.
    if set(want["folders"]) - set(folders):
        problems.append(f"folders {want['folders']}, read {folders}")
    if got["format"] != config["format"]:
        problems.append(f"the drive's format is {got['format']!r}, not {config['format']!r}")
    if got["serial"] != want["serial"]:
        problems.append(f"the volume serial is {got['serial']!r}, the UUID makes it {want['serial']!r}")
    return problems


def leftovers(before, after):
    """What an uninstall left. WinFsp stays on purpose: others may use it."""
    left = []
    for kind in ("services", "paths", "path"):
        left += [f"{kind}: {x}" for x in after[kind] if x not in before[kind] and "winfsp" not in x.lower()]
        left += [f"{kind} removed: {x}" for x in before[kind] if x not in after[kind]]
    added = {k: v for k, v in after["keys"].items() if k not in before["keys"]}
    # WinFsp's own Apps entry and its cached package go by a product code.
    codes = {k.rsplit("\\", 1)[1].lower() for k, v in added.items() if v.lower().startswith("winfsp")}
    left = [x for x in left if not any(code in x.lower() for code in codes)]
    left += [f"key: {k} {v}".rstrip() for k, v in added.items()
             if "winfsp" not in f"{k} {v}".lower() and k.rsplit("\\", 1)[1].lower() not in codes]
    return left


class Guest:
    def __init__(self, state):
        self.state = state

    def shell(self, command, seconds):
        """A short command, asked again while the guest is too busy to answer."""
        deadline = time.monotonic() + seconds
        while True:
            try:
                # The wrapper's 5s to connect is too short for a guest on a busy host.
                quiet = "$ProgressPreference = 'SilentlyContinue'\n" + command
                return vm.run(
                    [self.state / "bin/ssh", "-o", "ConnectTimeout=45", "-n", "fswth-local", "powershell.exe", "-NoProfile", "-NonInteractive",
                     "-ExecutionPolicy", "Bypass", "-EncodedCommand", base64.b64encode(quiet.encode("utf-16-le")).decode()],
                    capture_output=True, timeout=120).stdout.decode("utf-8", "replace").strip()
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"the guest gave no answer for {seconds}s: {(exc.stderr or b'').decode('utf-8', 'replace').strip()}") from exc
                time.sleep(3)

    def do(self, action, argument="", timeout=600):
        """Run one action of vm/installed-driver.ps1 and return its answer."""
        if '"' in argument or "'" in argument:
            raise ValueError(argument)
        ident = f"{action}-{uuid.uuid4().hex[:8]}"
        start = f"& '{GUEST}/installed-driver.ps1' -Action {action} -Id {ident} -Start"
        if argument:
            start += f" -Argument '{argument}'"
        # Asked twice, an action would run twice: once it is registered or
        # has answered, starting it is over.
        self.shell(f"if (-not (Test-Path '{GUEST}/{ident}.json') -and -not (Get-ScheduledTask installed-driver-{ident} -EA SilentlyContinue)) {{ {start} }}", 300)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = self.shell(f"[Console]::OutputEncoding = [Text.Encoding]::UTF8; if (Test-Path '{GUEST}/{ident}.json') {{ Get-Content -Raw -Encoding UTF8 '{GUEST}/{ident}.json' }}", 300)
            if text:
                answer = json.loads(text.lstrip("\ufeff"))
                if "error" in answer:
                    raise RuntimeError(f"{action}: {answer['error']}")
                return answer["value"]
            time.sleep(2)
        raise RuntimeError(f"{action} gave no answer within {timeout}s")

    def send(self, *files):
        subprocess.run([self.state / "bin/scp", "-q", *files, f"fswth-local:{GUEST}/"], check=True, timeout=600)

    def reboot(self):
        """Restart Windows, and wait for a new boot with the desktop up."""
        booted = "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.Ticks"
        before = self.shell(booted, 300)
        self.shell("shutdown.exe /r /t 3", 300)
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            time.sleep(5)
            now = self.shell(f"{booted}; if (Get-Process explorer -EA SilentlyContinue) {{ 'desktop' }}", 600).split()
            if len(now) == 2 and now[0] != before:
                return
        raise RuntimeError("Windows did not restart to a logged-on desktop within 900s")

    def letters(self):
        found = self.do("letters")
        return found if isinstance(found, list) else [found]

    def plug(self, disk, serial):
        vm.qmp(self.state, "blockdev-add", {"driver": "raw", "node-name": "plugged", "read-only": False,
                                            "file": {"driver": "file", "filename": str(disk)}})
        vm.qmp(self.state, "device_add", {"driver": "usb-storage", "id": "plugged-usb", "drive": "plugged",
                                          "serial": serial, "removable": True})

    def plug_again(self, disk, serial):
        # QEMU finishes an unplug when the guest lets go; the node frees then.
        for _ in range(30):
            try:
                vm.qmp(self.state, "blockdev-del", {"node-name": "plugged"})
                break
            except RuntimeError:
                time.sleep(1)
        else:
            raise RuntimeError("the unplugged disk is still held")
        self.plug(disk, serial)

    def unplug(self):
        vm.qmp(self.state, "device_del", {"id": "plugged-usb"})


def check(problems, what):
    if problems:
        raise RuntimeError(f"{what}:\n    " + "\n    ".join(problems))


def run(args, config, work, report):
    state = work / "guest"
    provider = [sys.executable, HERE / "local-vm.py", "--state", state]
    guest = Guest(state)
    image, image_want = make_image(config, work, "menu", 1)
    part, disk_want = make_image(config, work, "disk", 2)
    disk = work / "disk.raw"
    make_disk(part, disk)
    serial = "FSWTH" + uuid.uuid4().hex[:8].upper()

    def step(name):
        print(f"installed-driver: {name}", flush=True)
        report["steps"].append({"name": name, "result": "FAILED"})

    def passed(**facts):
        report["steps"][-1].update(result="passed", **facts)

    try:
        step("a clean guest, logged on, without WinFsp")
        subprocess.run([*provider, "instance", "--base", args.base.resolve(), "--ssh-port", str(vm.free_port())], check=True)
        subprocess.run([*provider, "up"], check=True)
        vm.wait_ready(state, 900)
        vm.ssh(state, f"New-Item -ItemType Directory -Force '{GUEST}' | Out-Null", timeout=60)
        (work / "driver.json").write_text(json.dumps(config))
        shutil.copyfile(args.setup, work / "Setup.exe")
        guest.send(HERE / "vm/installed-driver.ps1", work / "driver.json", work / "Setup.exe", image)
        guest.do("remove-winfsp")
        guest.do("log-on-at-boot", guest.shell("$env:USERNAME", 300))
        guest.reboot()
        guest.letters()
        before = guest.do("footprint")
        passed(windows=vm.ssh(state, "(Get-CimInstance Win32_OperatingSystem).Caption + ' ' + [Environment]::OSVersion.Version",
                              capture_output=True, timeout=60).stdout.decode().strip())

        step("Setup.exe installs silently, and WinFsp with it")
        installed = guest.do("install")
        check([] if installed["sha256"] == report["sha256"] else [installed["sha256"]], "the guest installed other bytes")
        service = guest.do("service")
        check([] if (service["state"], service["start"]) == ("Running", "Auto") else [str(service)], "the service after install")
        passed(**installed)

        step(f"the Explorer menu entry '{config['menu']}' mounts an image")
        # The desktop started before the install; a person's Explorer reads
        # the menu afresh each time, and so does this.
        got = guest.do("open-verb", rf"C:\installed-driver\{image.name}")
        check(volume_problems(got, image_want, config), "the image's files")
        passed(files=len(got["files"]), serial=got["serial"], drive=got["letter"])

        step("Ctrl-C in the mount window releases the drive")
        guest.do("ctrl-c", got["letter"])
        passed()

        step("a USB disk plugged in mounts by itself")
        letters = guest.letters()
        guest.plug(disk, serial)
        letter = guest.do("wait-new", ",".join(letters))
        seen = guest.do("usb-disk", serial)
        check([] if seen and seen["bus"] == "USB" and seen["style"] == "GPT" else [str(seen)], "Windows does not see a GPT USB disk")
        check(volume_problems(guest.do("read", letter), disk_want, config), "the USB disk's files")
        passed(drive=letter, disk=seen)

        step("unplugged, the drive goes away")
        guest.unplug()
        guest.do("wait-gone", letter)
        passed()

        step("after a reboot with the disk attached, the service mounts it")
        guest.plug_again(disk, serial)
        guest.do("wait-new", ",".join(letters))
        guest.reboot()
        guest.letters()
        service = guest.do("service")
        check([] if service["state"] == "Running" and service["uptime"] < 900 else [str(service)], "the service after the reboot")
        letter = guest.do("wait-new", ",".join(letters))
        check(volume_problems(guest.do("read", letter), disk_want, config), "the USB disk's files after the reboot")
        guest.unplug()
        guest.do("wait-gone", letter)
        passed(service=service["state"], drive=letter)

        step("uninstalled, nothing is left behind")
        guest.do("uninstall")
        check(leftovers(before, guest.do("footprint")), "left behind")
        passed()
    except BaseException:
        if state.is_dir() and vm.running(state):
            subprocess.run([*provider, "screenshot", args.results / "failed.ppm"], check=False)
            subprocess.run([state / "bin/scp", "-q", f"fswth-local:{GUEST}/setup.log", args.results], check=False, timeout=60)
        raise
    finally:
        # The guest is thrown away, so it is stopped and not shut down.
        if state.is_dir():
            vm.power_off(state, 60)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", type=Path, required=True, help="provisioned guest state, never written to")
    parser.add_argument("--setup", type=Path, required=True, help="the published Setup.exe")
    parser.add_argument("--sha256", help="what the release says the file's digest is")
    parser.add_argument("--config", type=Path, required=True, help="the driver's installed-driver.toml")
    parser.add_argument("--results", type=Path, required=True, help="new directory for the report")
    args = parser.parse_args()
    config = load(args.config)
    args.results = args.results.resolve()
    args.results.mkdir(parents=True)
    work = args.results / "work"
    work.mkdir(mode=0o700)
    digest = sha256(args.setup)
    if args.sha256 and digest != args.sha256.lower():
        raise SystemExit(f"{args.setup} is {digest}, the release says {args.sha256}")
    report = {"driver": config["name"], "setup": args.setup.name, "sha256": digest, "arch": vm.host_guest()[0], "result": "FAILED",
              "not_proven": ["a physical USB controller, reader or cable", "the UAC and SmartScreen prompts a person sees",
                             "the installer of the other architecture"],
              "steps": []}
    try:
        run(args, config, work, report)
        report["result"] = "passed"
    except Exception as exc:
        report["error"] = str(exc)
        print(f"installed-driver: FAILED: {exc}", file=sys.stderr)
    finally:
        # Never from under a guest that is still running on it.
        if (work / "guest").is_dir() and vm.running(work / "guest") is not None:
            print(f"installed-driver: the guest is still running, so {work} is kept", file=sys.stderr)
        else:
            shutil.rmtree(work)
        (args.results / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(f"installed-driver: {config['name']} {report['result']}: {args.results / 'report.json'}")
    return 0 if report["result"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
