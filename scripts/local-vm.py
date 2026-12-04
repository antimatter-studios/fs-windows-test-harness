#!/usr/bin/env python3
"""Persistent Windows evaluation VM for Linux ARM64/KVM, Apple Silicon
macOS/HVF and Linux x86_64/KVM (Python 3.11+).

VM lifecycle is explicit. Running a harness command leaves the guest running.
A provisioned guest boots from its reset point: every cold start and every
shutdown discards what the previous boot wrote, unless down --save keeps it.
State, media, credentials and logs stay outside the checkout. Every host uses
the same tools, commands and state layout; the guest's architecture follows
the host's (an ARM64 guest on ARM64, an x64 guest on x86_64), and only that
and the accelerator differ.
"""

import argparse
import base64
import collections
import contextlib
import fcntl
import hashlib
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from xml.sax.saxutils import escape

RESOURCES = Path(__file__).resolve().with_suffix("")
STATE_ROOT = Path.home() / ".local/share/fs-windows-test-harness"
DEFAULT_STATE = STATE_ROOT / "arm64"
# Each host runs a guest of its own architecture, never an emulated one: an
# ARM64 guest on an x86_64 host would run under TCG, roughly ten times slower.
# gic-version=host requires KVM, so HVF uses QEMU's emulated GICv3 (measured:
# QEMU 10.2.2, Apple M3 Pro).
HOSTS = {
    ("Linux", "aarch64"): ("arm64", "kvm"),
    ("Linux", "arm64"): ("arm64", "kvm"),
    ("Darwin", "arm64"): ("arm64", "hvf"),
    ("Linux", "x86_64"): ("x64", "kvm"),
    ("Linux", "amd64"): ("x64", "kvm"),
}
GIC = {"kvm": "host", "hvf": "3"}
# What differs between the two guests. State prepared before x64 support has
# no "arch" in vm.json: it is ARM64.
ARCHES = {
    "arm64": {
        "qemu": "qemu-system-aarch64",
        "iso": "windows11-iot-arm64-eval.iso",
        "openssh": "OpenSSH-ARM64.zip",
        # virtio-win's directory names, under NetKVM/w11 and viofs/w11.
        "drivers": "ARM64",
        "answer": "arm64",
        "boot_efi": "bootaa64.efi",
        "firmware": "ARM",
    },
    "x64": {
        "qemu": "qemu-system-x86_64",
        "iso": "windows11-iot-x64-eval.iso",
        "openssh": "OpenSSH-Win64.zip",
        "drivers": "amd64",
        "answer": "amd64",
        "boot_efi": "bootx64.efi",
        "firmware": "x64",
    },
}
# bsdtar (libarchive) reads and writes ISO 9660 on both hosts: built into
# macOS, libarchive-tools on Debian. The QEMU system emulator is the guest
# architecture's (ARCHES).
TOOLS = (
    "qemu-img",
    "ssh-keygen",
    "ssh",
    "scp",
    "bsdtar",
    "curl",
)
# Debian/Raspberry Pi OS qemu-efi-aarch64, checked before QEMU's own build.
SYSTEM_FIRMWARE = (
    Path("/usr/share/AAVMF/AAVMF_CODE.fd"),
    Path("/usr/share/AAVMF/AAVMF_VARS.fd"),
)
# Debian/Ubuntu ovmf (the 4 MiB build, without Secure Boot: Windows 11 IoT
# Enterprise LTSC does not require it), checked before QEMU's own build.
SYSTEM_FIRMWARE_X64 = (
    Path("/usr/share/OVMF/OVMF_CODE_4M.fd"),
    Path("/usr/share/OVMF/OVMF_VARS_4M.fd"),
)
# The reset point is the base disk and its UEFI variables. A provisioned
# guest runs on a throwaway overlay of both, so a test run never grows the
# base. Without it the qcow2 keeps every cluster Windows ever wrote: one
# guest reached 45.4 GiB while Windows used 13.8 GB (macOS, 2026-10-11).
BASE_DISK, BASE_VARS = "windows.qcow2", "uefi-vars.fd"
RUN_DISK, RUN_VARS = "run.qcow2", "run-vars.fd"
RUN_REGISTRY = "active-runs.json"

# Optional virtio-fs share (`up --share`). The guest's VirtioFsSvc mounts the
# device with this tag at Z:. Debian installs virtiofsd outside PATH.
SHARE_TAG = "fswth"
VIRTIOFSD_PATHS = (Path("/usr/libexec/virtiofsd"), Path("/usr/lib/qemu/virtiofsd"))


def run(argv, **kwargs):
    kwargs.setdefault("check", True)
    return subprocess.run([str(x) for x in argv], **kwargs)


def write_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, indent=2) + "\n")
    temp.replace(path)


def tool(name):
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"Missing {name}; see docs/qemu-vm.md prerequisites")
    return found


def default_state():
    """ARM64 state keeps its old place; an x86_64 host's guest has its own."""
    found = host_guest()
    return STATE_ROOT / found[0] if found else DEFAULT_STATE


def guest_arch(config):
    return config.get("arch", "arm64")


def media_for(arch):
    """The pinned downloads one guest needs: shared ones, and its own."""
    manifest = json.loads((RESOURCES / "media.json").read_text())
    return {
        name: spec
        for name, spec in manifest.items()
        if spec.get("arch", arch) == arch
    }


def private_dir(path):
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if path.stat().st_uid != os.getuid():
        raise RuntimeError(f"Directory is owned by another user: {path}")
    path.chmod(0o700)


def runtime_dir(state, create=True):
    # sun_path is 108 bytes on Linux, 104 on macOS; keep sockets independent
    # of long state paths. Lookups pass create=False and leave nothing behind.
    parent = Path(f"/tmp/fswth-{os.getuid()}")
    path = parent / hashlib.sha256(os.fsencode(state)).hexdigest()[:16]
    if create:
        private_dir(parent)
        private_dir(path)
    return path


@contextlib.contextmanager
def exclusive(state):
    private_dir(state)
    with (state / "operation.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                "Another lifecycle operation or test run owns this VM"
            ) from exc
        yield


def _owner_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _update_runs(state, update):
    private_dir(state)
    lock_path = state / "active-runs.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = state / RUN_REGISTRY
        registry = json.loads(path.read_text()) if path.exists() else {
            "runs": [], "shutdown_requested": False
        }
        registry["runs"] = [run for run in registry["runs"] if _owner_alive(run["pid"])]
        result = update(registry)
        write_json(path, registry)
        return result


def register_run(state, pid=None):
    run_id = secrets.token_hex(16)
    _update_runs(state, lambda registry: registry["runs"].append(
        {"id": run_id, "pid": pid or os.getpid()}
    ))
    return run_id


def deregister_run(state, run_id):
    def remove(registry):
        registry["runs"] = [run for run in registry["runs"] if run["id"] != run_id]
        shutdown = registry["shutdown_requested"] and not registry["runs"]
        if shutdown:
            registry["shutdown_requested"] = False
        return shutdown
    return _update_runs(state, remove)


def request_shutdown(state):
    def request(registry):
        registry["shutdown_requested"] = True
        if not registry["runs"]:
            registry["shutdown_requested"] = False
            return True
        return False
    return _update_runs(state, request)


def qmp(state, command, arguments=None):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(10)
        sock.connect(str(runtime_dir(state) / "qmp.sock"))
        with sock.makefile("rwb", buffering=0) as stream:
            if "QMP" not in json.loads(stream.readline()):
                raise RuntimeError("Unexpected QMP greeting")
            for ident, name, args in (
                (1, "qmp_capabilities", {}),
                (2, command, arguments or {}),
            ):
                stream.write(
                    (
                        json.dumps({"execute": name, "arguments": args, "id": ident})
                        + "\n"
                    ).encode()
                )
                deadline = time.monotonic() + 10
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"QMP {name} timed out")
                    line = stream.readline()
                    if not line:
                        raise RuntimeError("QMP closed before responding")
                    result = json.loads(line)
                    if result.get("id") == ident:
                        break
                if "error" in result:
                    raise RuntimeError(f"QMP {name}: {result['error']}")
            return result["return"]


# What running() reports while QEMU is exiting: its monitor socket still exists
# but resets or closes the connection. The process may still be writing the
# overlay, so this is not "stopped": callers that wait for None keep waiting.
EXITING = {"status": "exiting", "running": False}


def running(state):
    try:
        return qmp(state, "query-status")
    except (FileNotFoundError, ConnectionRefusedError):
        return None
    except (ConnectionResetError, BrokenPipeError, json.JSONDecodeError):
        return dict(EXITING)
    except RuntimeError as exc:
        if "QMP closed" in str(exc):
            return dict(EXITING)
        raise


def verify(path, spec):
    if not path.is_file() or path.stat().st_size != spec["bytes"]:
        return False
    return sha256(path) == spec["sha256"]


# Optional shared download cache: an S3 bucket (the Ryzen's private Garage),
# read before the original source and filled after it. FSWTH_MEDIA_CACHE names
# another env file, or "off". Objects are keyed by SHA-256, and everything read
# from the cache is verified like a download, so a bad object is never used.
MEDIA_CACHE_ENV = Path.home() / ".config/garage/fswth-media.env"
MEDIA_BUCKET = "fswth-media"


def media_cache():
    setting = os.environ.get("FSWTH_MEDIA_CACHE", "")
    if setting == "off":
        return None
    path = Path(setting).expanduser() if setting else MEDIA_CACHE_ENV
    if not path.is_file():
        return None
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    missing = [
        name
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_ENDPOINT_URL")
        if not values.get(name)
    ]
    if missing:
        raise RuntimeError(f"Media cache {path} lacks {', '.join(missing)}")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_REGION"):
        if any(c in values.get(name, "") for c in '"\\:\n'):
            raise RuntimeError(f"Media cache {path}: {name} has an unsupported character")
    return {
        "key": values["AWS_ACCESS_KEY_ID"],
        "secret": values["AWS_SECRET_ACCESS_KEY"],
        "endpoint": values["AWS_ENDPOINT_URL"].rstrip("/"),
        "region": values.get("AWS_REGION") or "garage",
        "bucket": values.get("FSWTH_MEDIA_BUCKET") or values.get("GARAGE_BUCKET") or MEDIA_BUCKET,
    }


def cache_transfer(cache, name, spec, args):
    """One signed S3 request (path-style). The key reaches curl on stdin,
    never on the command line."""
    config = (
        f'user = "{cache["key"]}:{cache["secret"]}"\n'
        f'aws-sigv4 = "aws:amz:{cache["region"]}:s3"\n'
    )
    url = f'{cache["endpoint"]}/{cache["bucket"]}/{spec["sha256"]}/{name}'
    return run(
        [tool("curl"), "--fail", "--silent", "--show-error", "--config", "-", *args, url],
        input=config.encode(),
        capture_output=True,
        timeout=5500,
    )


def from_cache(cache, name, spec, part):
    try:
        cache_transfer(cache, name, spec, ["--output", part])
    except subprocess.CalledProcessError as exc:
        # curl exits 22 for an HTTP error; 404 is an ordinary miss.
        if exc.returncode != 22 or b" 404" not in (exc.stderr or b""):
            print(f"Media cache unavailable for {name}: {(exc.stderr or b'').decode().strip()}",
                  file=sys.stderr, flush=True)
        part.unlink(missing_ok=True)
        return False
    except subprocess.TimeoutExpired:
        print(f"Media cache timed out for {name}", file=sys.stderr, flush=True)
        part.unlink(missing_ok=True)
        return False
    if verify(part, spec):
        return True
    print(f"Media cache copy of {name} fails its pinned hash/size; not used",
          file=sys.stderr, flush=True)
    part.unlink(missing_ok=True)
    return False


def to_cache(cache, name, spec, path):
    try:
        cache_transfer(cache, name, spec, ["--upload-file", path])
        print(f"Cached {name} in the media cache", flush=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = getattr(exc, "stderr", b"") or b""
        print(f"Could not store {name} in the media cache: {detail.decode().strip()}",
              file=sys.stderr, flush=True)


def fetch(media, manifest):
    private_dir(media)
    cache = media_cache()
    for name, spec in manifest.items():
        dest = media / name
        if dest.exists():
            if not verify(dest, spec):
                raise RuntimeError(
                    f"Cached media does not match pinned hash/size: {dest}"
                )
            print(f"Verified {name}", flush=True)
            continue
        part = dest.with_suffix(dest.suffix + ".part")
        if cache is not None and from_cache(cache, name, spec, part):
            part.replace(dest)
            print(f"Verified {name} (from the media cache)", flush=True)
            continue
        print(f"Downloading {name}", flush=True)
        run(
            [
                tool("curl"),
                "--fail",
                "--location",
                "--silent",
                "--show-error",
                "--retry",
                "2",
                "--connect-timeout",
                "20",
                "--max-time",
                "1800",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--output",
                part,
                spec["url"],
            ],
            timeout=5500,
        )
        if not verify(part, spec):
            raise RuntimeError(f"Download hash/size mismatch: {part}; not used")
        if cache is not None:
            to_cache(cache, name, spec, part)
        part.replace(dest)
        print(f"Verified {name}", flush=True)


def render_answer(password, arch="arm64"):
    return (
        (RESOURCES / "Autounattend.xml.in")
        .read_text()
        .replace("@PASSWORD@", escape(password))
        .replace("@ARCH@", ARCHES[arch]["answer"])
    )


def ssh_config(state, port):
    return f'''Host fswth-local
    HostName 127.0.0.1
    Port {port}
    User fswth
    IdentityFile "{state / "ssh-key"}"
    IdentitiesOnly yes
    BatchMode yes
    ConnectTimeout 5
    ServerAliveInterval 15
    ServerAliveCountMax 3
    StrictHostKeyChecking accept-new
    UserKnownHostsFile "{state / "known_hosts"}"
'''


def transport(state, port):
    (state / "ssh_config").write_text(ssh_config(state, port))
    private_dir(state / "bin")
    # Both bash and the Rust runner execute these. SSH_OPTS alone does not
    # carry the forwarded port through the Rust runner's SSH/scp calls.
    for name in ("ssh", "scp"):
        executable = tool(name)
        wrapper = state / "bin" / name
        wrapper.write_text(
            f'#!/bin/sh\nexec {shlex.quote(executable)} -F {shlex.quote(str(state / "ssh_config"))} "$@"\n'
        )
        wrapper.chmod(0o700)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def host_guest():
    """(guest architecture, accelerator) for this host, or None."""
    return HOSTS.get((platform.system(), platform.machine().lower()))


def accelerator():
    system, machine = platform.system(), platform.machine().lower()
    found = host_guest()
    if found is None:
        raise RuntimeError(
            f"Unsupported host {system} {machine}; needs Linux ARM64 or x86_64 with KVM, or an Apple Silicon Mac"
        )
    accel = found[1]
    if accel == "kvm" and not os.access("/dev/kvm", os.R_OK | os.W_OK):
        raise RuntimeError(
            "/dev/kvm is not accessible; enable KVM and grant this user access"
        )
    if accel == "hvf":
        result = subprocess.run(
            ["sysctl", "-n", "kern.hv_support"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.stdout.strip() != "1":
            raise RuntimeError(
                "Hypervisor.framework is unavailable (sysctl kern.hv_support is not 1)"
            )
    return accel


def firmware(args, arch="arm64"):
    if args.firmware_code or args.firmware_vars:
        if not (args.firmware_code and args.firmware_vars):
            raise RuntimeError("Pass both --firmware-code and --firmware-vars")
        candidates = [(Path(args.firmware_code), Path(args.firmware_vars))]
    else:
        # QEMU's bundled edk2 build (Homebrew, MacPorts, source installs):
        # its aarch64 code shares the ARM variable-store template, and its
        # x86_64 code the i386 one.
        share = Path(tool(ARCHES[arch]["qemu"])).resolve().parents[1] / "share/qemu"
        if arch == "x64":
            candidates = [
                SYSTEM_FIRMWARE_X64,
                (share / "edk2-x86_64-code.fd", share / "edk2-i386-vars.fd"),
            ]
        else:
            candidates = [
                SYSTEM_FIRMWARE,
                (share / "edk2-aarch64-code.fd", share / "edk2-arm-vars.fd"),
            ]
    for code, variables in candidates:
        if code.is_file() and variables.is_file():
            return code.resolve(), variables.resolve()
    tried = "; ".join(f"{code} + {variables}" for code, variables in candidates)
    raise RuntimeError(
        f"Missing {ARCHES[arch]['firmware']} UEFI firmware (tried {tried}); install it or pass --firmware-code/--firmware-vars"
    )


def seed_media(state, virtio, arch="arm64"):
    seed = state / "seed"
    (seed / "drivers").mkdir(exist_ok=True)
    drivers = ARCHES[arch]["drivers"]
    # The pinned ISO shares extents between identical drivers, which
    # libarchive lists as hard links into other NetKVM directories (w11/ARM64
    # links to 2k25/...). Extract the whole tree, then copy only the guest
    # architecture's Win11 driver.
    with tempfile.TemporaryDirectory(prefix="virtio-", dir=state) as scratch:
        run(["bsdtar", "-x", "-f", virtio, "-C", scratch, "NetKVM"], timeout=120)
        source = Path(scratch) / "NetKVM/w11" / drivers
        for item in source.iterdir() if source.is_dir() else ():
            shutil.copyfile(item, seed / "drivers" / item.name)
    if not (seed / "drivers/netkvm.inf").is_file():
        raise RuntimeError(f"{drivers} NetKVM driver was not extracted")
    # ISO 9660 with Joliet and Rock Ridge (libarchive's defaults); Windows
    # setup reads Autounattend.xml from its root.
    run(
        [
            "bsdtar",
            "-c",
            "-f",
            state / "seed.iso",
            "--format",
            "iso9660",
            "--options",
            "iso9660:volume-id=FSWTH_SEED",
            "-C",
            seed,
            *sorted(os.listdir(seed)),
        ],
        timeout=120,
    )


def prepare(state, args):
    if not args.accept_evaluation_terms:
        raise RuntimeError(
            "Read Microsoft's evaluation terms in docs/qemu-vm.md, then pass --accept-evaluation-terms"
        )
    accel = accelerator()
    arch = host_guest()[0]
    if (state / "vm.json").exists() or (state / "windows.qcow2").exists():
        raise RuntimeError(
            "State already prepared; use up. A fresh installation needs a new --state directory"
        )
    for name in (ARCHES[arch]["qemu"], *TOOLS):
        tool(name)
    code, variables = firmware(args, arch)
    media = (
        Path(args.media_dir).expanduser().resolve()
        if args.media_dir
        else state / "media"
    )
    fetch(media, media_for(arch))
    private_dir(state / "seed")
    seed = state / "seed"
    if not (state / "ssh-key").exists():
        run(
            [
                "ssh-keygen",
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                "fswth-local",
                "-f",
                state / "ssh-key",
            ]
        )
    (state / "ssh-key").chmod(0o600)
    password = "Fswth!" + secrets.token_urlsafe(24)
    (state / "local-account-password").write_text(password + "\n")
    (seed / "Autounattend.xml").write_text(render_answer(password, arch))
    for name in (ARCHES[arch]["openssh"], "winfsp-2.1.25156.msi"):
        shutil.copyfile(media / name, seed / name)
    shutil.copyfile(state / "ssh-key.pub", seed / "authorized_keys")
    shutil.copyfile(RESOURCES / "bootstrap.ps1", seed / "bootstrap.ps1")
    seed_media(state, media / "virtio-win.iso", arch)
    shutil.copyfile(code, state / "uefi-code.fd")
    shutil.copyfile(variables, state / "uefi-vars.fd")
    run(
        [
            "qemu-img",
            "create",
            "-f",
            "qcow2",
            state / "windows.qcow2",
            f"{args.disk_gib}G",
        ],
        timeout=30,
    )
    transport(state, args.ssh_port)
    write_json(
        state / "vm.json",
        {
            "version": 1,
            "media": str(media),
            "ssh_port": args.ssh_port,
            "cpus": args.cpus,
            "memory_mib": args.memory_mib,
            "disk_gib": args.disk_gib,
            "arch": arch,
            "accelerator": accel,
            "firmware": {
                "code": str(code),
                "code_sha256": sha256(code),
                "vars": str(variables),
                "vars_sha256": sha256(variables),
            },
            "install_started": False,
            "provisioned": False,
        },
    )
    print(f"Prepared {state} for an {arch} guest on {accel}; next: up --install")


def load_config(state):
    if not (state / "vm.json").is_file():
        raise RuntimeError("VM is not prepared; run prepare first")
    config = json.loads((state / "vm.json").read_text())
    if config.get("version") != 1:
        raise RuntimeError("Unsupported VM state version")
    return config


def instance(state, args):
    base = args.base.expanduser().resolve()
    if any(char in str(base) for char in ',"%\n\r'):
        raise RuntimeError(
            "Base state path cannot contain commas, double quotes, %, or newlines"
        )
    if state == base or (state / "vm.json").exists():
        raise RuntimeError("State already prepared; choose a new --state for the instance")
    if any(entry.name != "operation.lock" for entry in state.iterdir()):
        raise RuntimeError("Shared-base instance needs an empty state directory")
    config = load_config(base)
    if not config.get("provisioned") or not config.get("install_started"):
        raise RuntimeError("Shared-base instance needs a provisioned base")
    if config.get("base_state"):
        raise RuntimeError("Shared-base instance must reference the original base state")
    if not 1 <= args.ssh_port <= 65535 or args.ssh_port == config["ssh_port"]:
        raise RuntimeError(
            "Instance SSH port must be 1..65535 and differ from the base port"
        )
    for name in (BASE_DISK, BASE_VARS, "uefi-code.fd", "ssh-key"):
        if not (base / name).is_file():
            raise RuntimeError(f"Shared-base file is missing: {base / name}")
    config.update(base_state=str(base), ssh_port=args.ssh_port, disk="overlay")
    if args.cpus is not None:
        config["cpus"] = args.cpus
    if args.memory_mib is not None:
        config["memory_mib"] = args.memory_mib
    shutil.copyfile(base / "ssh-key", state / "ssh-key")
    (state / "ssh-key").chmod(0o600)
    transport(state, args.ssh_port)
    write_json(state / "vm.json", config)
    print(f"Prepared instance {state}; read-only base {base}; next: up")


def writable_base(config):
    if config.get("base_state"):
        raise RuntimeError(
            "Shared-base instances cannot install, provision, or save the base"
        )


def qemu_command(state, config, install=False, share=False):
    runtime = runtime_dir(state)
    base = Path(config.get("base_state", state))
    # State prepared before HVF support has no accelerator: it was KVM.
    accel = config.get("accelerator", "kvm")
    arch = guest_arch(config)
    disk, variables = (
        (RUN_DISK, RUN_VARS)
        if config.get("disk") == "overlay" or config.get("base_state")
        else (BASE_DISK, BASE_VARS)
    )
    if arch == "x64":
        # q35 with the host CPU and every Hyper-V enlightenment KVM offers:
        # Windows' timers and spinlocks are slow without them.
        machine = [
            # QEMU otherwise adds an empty IDE CD-ROM whose volume cannot
            # report disk extents. The installer and seed are added below.
            "-nodefaults",
            "-machine",
            f"q35,accel={accel}",
            "-cpu",
            "host,hv-passthrough",
        ]
        display = ["-vga", "std"]
    else:
        machine = [
            "-machine",
            f"virt,accel={accel},gic-version={GIC[accel]}",
            "-cpu",
            "host",
        ]
        display = ["-device", "ramfb"]
    command = [
        ARCHES[arch]["qemu"],
        "-name",
        "fswth-local",
        *machine,
        "-smp",
        str(config["cpus"]),
        "-m",
        str(config["memory_mib"]),
        "-drive",
        f"if=pflash,format=raw,readonly=on,file={base / 'uefi-code.fd'}",
        "-drive",
        f"if=pflash,format=raw,file={state / variables}",
        *display,
        "-device",
        "qemu-xhci",
        "-device",
        "usb-kbd",
        "-device",
        "usb-tablet",
        "-display",
        "none",
        "-vnc",
        f"unix:{runtime / 'display.sock'}",
        "-qmp",
        f"unix:{runtime / 'qmp.sock'},server=on,wait=off",
        "-serial",
        f"file:{state / 'serial.log'}",
        "-monitor",
        "none",
        "-pidfile",
        str(runtime / "vm.pid"),
        "-daemonize",
        # discard=unmap passes Windows' TRIM to the qcow2, so freed clusters
        # read as zeros and are dropped when down --save flattens the disk.
        # detect-zeroes=unmap stores a guest write of zeros as zero clusters,
        # not as data: jobs that zero-fill fixed VHDs and copy mostly empty
        # disk images otherwise write every one of those bytes to the host.
        "-drive",
        f"if=none,id=system,format=qcow2,discard=unmap,detect-zeroes=unmap,file={state / disk}"
        + (",backing.read-only=on" if config.get("base_state") else ""),
        "-device",
        "nvme,drive=system,serial=FSWTHBOOT,bootindex=1",
        "-netdev",
        f"user,id=net0,hostfwd=tcp:127.0.0.1:{config['ssh_port']}-:22",
        "-device",
        "virtio-net-pci,netdev=net0",
    ]
    if config.get("events"):
        command += ["-qmp", f"unix:{runtime / 'events.sock'},server=on,wait=off"]
    if config.get("balloon"):
        # Host-driven: the launcher's BalloonController reads the guest's
        # memory statistics through this device and inflates or deflates it.
        # Free-page reporting is not used: measured on 2026-11-30, Windows'
        # driver reports no freed pages, so the memory stayed held.
        command += ["-device", "virtio-balloon-pci,id=balloon0,deflate-on-oom=on"]
    if install:
        for name, path in (
            ("installer", Path(config["media"]) / ARCHES[arch]["iso"]),
            ("seed", state / "seed.iso"),
        ):
            command += [
                "-drive",
                f"if=none,id={name},format=raw,media=cdrom,readonly=on,file={path}",
                "-device",
                f"usb-storage,drive={name}"
                + (",bootindex=2" if name == "installer" else ""),
            ]
    if share:
        # vhost-user maps guest RAM into virtiofsd. macOS has no memfd;
        # POSIX shared memory works on both hosts.
        command[command.index("-machine") + 1] += ",memory-backend=mem"
        command += [
            "-object",
            f"memory-backend-shm,id=mem,size={config['memory_mib']}M,share=on",
            "-chardev",
            f"socket,id=vfs,path={runtime / 'vfs.sock'}",
            "-device",
            f"vhost-user-fs-pci,queue-size=1024,chardev=vfs,tag={SHARE_TAG}",
        ]
    return command


def discard(state):
    for name in (RUN_DISK, RUN_VARS):
        (state / name).unlink(missing_ok=True)


def reset(state):
    config = load_config(state) if (state / "vm.json").is_file() else {}
    base = Path(config.get("base_state", state))
    # Recreating the overlay replaces the last boot's. A relative backing
    # name keeps the state directory movable.
    run(
        [
            "qemu-img",
            "create",
            "-q",
            "-f",
            "qcow2",
            "-F",
            "qcow2",
            "-b",
            base / BASE_DISK if config.get("base_state") else BASE_DISK,
            state / RUN_DISK,
        ],
        timeout=30,
    )
    shutil.copyfile(base / BASE_VARS, state / RUN_VARS)


def save(state, config):
    """Make the stopped guest's disk the new reset point, flattened."""
    writable_base(config)
    overlay = config.get("disk") == "overlay"
    new = state / (BASE_DISK + ".new")
    new.unlink(missing_ok=True)
    try:
        # Flattening copies only allocated, non-zero clusters: everything
        # Windows trimmed is left out, so the reset point is also compacted.
        run(
            [
                "qemu-img",
                "convert",
                "-O",
                "qcow2",
                state / (RUN_DISK if overlay else BASE_DISK),
                new,
            ],
            timeout=3600,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        new.unlink(missing_ok=True)
        kept = (
            f"this boot's changes stay in {state / RUN_DISK} only until the next up"
            if overlay
            else "the reset point is unchanged"
        )
        raise RuntimeError(f"Saving the reset point failed; {kept}") from exc
    if overlay:
        shutil.copyfile(state / RUN_VARS, state / (BASE_VARS + ".new"))
        (state / (BASE_VARS + ".new")).replace(state / BASE_VARS)
    new.replace(state / BASE_DISK)


def current_share(state):
    marker = runtime_dir(state, create=False) / "share.json"
    if not marker.is_file():
        return None
    return json.loads(marker.read_text())["dir"]


def find_virtiofsd(explicit):
    if explicit:
        return explicit
    found = shutil.which("virtiofsd") or next(
        (str(p) for p in VIRTIOFSD_PATHS if p.is_file()), None
    )
    if not found:
        raise RuntimeError(
            "Missing virtiofsd for --share; see docs/qemu-vm.md (Debian: apt install virtiofsd)"
        )
    return found


def start_virtiofsd(state, share, binary):
    runtime = runtime_dir(state)
    socket_path = runtime / "vfs.sock"
    socket_path.unlink(missing_ok=True)
    with (state / "virtiofsd.log").open("a") as log:
        daemon = subprocess.Popen(
            [
                binary,
                "--shared-dir",
                share,
                "--socket-path",
                socket_path,
                "--sandbox",
                "none",
                # Host and guest both write these files: never serve a cached
                # copy (the spike's 40 read-after-write checks used this).
                "--cache",
                "never",
            ],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    (runtime / "virtiofsd.pid").write_text(f"{daemon.pid}\n")
    deadline = time.monotonic() + 10
    while not socket_path.exists():
        if daemon.poll() is not None or time.monotonic() >= deadline:
            daemon.terminate()
            (runtime / "virtiofsd.pid").unlink(missing_ok=True)
            raise RuntimeError(
                f"virtiofsd did not start; inspect {state / 'virtiofsd.log'}"
            )
        time.sleep(0.1)
    return daemon


def process_name(pid):
    result = subprocess.run(
        ["ps", "-o", "comm=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip()


def stop_virtiofsd(state):
    """virtiofsd ends with its QEMU; stop one left behind, and only ours."""
    runtime = runtime_dir(state, create=False)
    pid_file = runtime / "virtiofsd.pid"
    if pid_file.is_file():
        pid = int(pid_file.read_text())
        if "virtiofsd" in process_name(pid):
            os.kill(pid, signal.SIGTERM)
        pid_file.unlink()
    (runtime / "share.json").unlink(missing_ok=True)


def qemu_launch_command(command, arch="arm64"):
    # The memory-policy launcher speaks Linux ARM64's syscall ABI; it exists
    # for the Pi's boot-time interleave policy. x86_64 hosts launch directly.
    if platform.system() == "Linux" and arch == "arm64":
        return [sys.executable, str(RESOURCES / "linux-memory.py"), *command]
    return command


def up(state, config, install=False, share=None, virtiofsd=None):
    if config.get("base_state") and (install or not config.get("provisioned")):
        writable_base(config)
    if share is not None:
        share = Path(share).expanduser().resolve()
        if not share.is_dir():
            raise RuntimeError(f"--share is not a directory: {share}")
    status = running(state)
    if status is not None:
        if not status.get("running"):
            raise RuntimeError(f"VM exists but is not running: {status}")
        wanted, current = (str(share) if share else None), current_share(state)
        if wanted != current:
            raise RuntimeError(
                f"VM is running {'with share ' + current if current else 'without a share'}; "
                "down first to change its share"
            )
        print("VM is already running; boot and disk are reused")
        return
    if install and config["install_started"]:
        raise RuntimeError(
            "Installer already launched; refusing to reattach disk-wiping unattended media"
        )
    if not install and not config["install_started"]:
        raise RuntimeError("First boot needs up --install")
    # Installation and provisioning build the reset point itself; every cold
    # start after that begins from it, whatever the last boot left behind.
    config["disk"] = "overlay" if config["provisioned"] else "base"
    if config["disk"] == "overlay":
        reset(state)
    command = qemu_command(state, config, install, share=share is not None)
    daemon = None
    if share is not None:
        daemon = start_virtiofsd(state, share, find_virtiofsd(virtiofsd))
    # Mark before launching: a killed command must not allow a destructive retry.
    if install:
        config["install_started"] = True
    write_json(state / "vm.json", config)
    with (state / "qemu.log").open("a") as log:
        try:
            run(
                qemu_launch_command(command, guest_arch(config)),
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=30,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            if daemon is not None:
                daemon.terminate()
                (runtime_dir(state) / "virtiofsd.pid").unlink(missing_ok=True)
            raise RuntimeError(
                f"QEMU launch failed; inspect {state / 'qemu.log'}"
            ) from exc
    if share is not None:
        write_json(runtime_dir(state) / "share.json", {"dir": str(share)})
    print(
        f"VM started; SSH 127.0.0.1:{config['ssh_port']}; it stays running until down"
        + (f"; {share} is shared as Z:" if share is not None else "")
    )


def ssh(state, command, **kwargs):
    # Before any module loads: progress records otherwise reach the host as
    # CLIXML, as in scripts/run-tests.sh.
    command = "$ProgressPreference = 'SilentlyContinue'\n" + command
    encoded = base64.b64encode(command.encode("utf-16-le")).decode()
    return run(
        [
            state / "bin/ssh",
            "-n",
            "fswth-local",
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded,
        ],
        **kwargs,
    )


def wait_ready(state, timeout):
    deadline = time.monotonic() + timeout
    command = "if ((Get-ItemProperty 'HKLM:\\SYSTEM\\Setup').SystemSetupInProgress -ne 0) { exit 1 }; 'FSWTH_READY'"
    while time.monotonic() < deadline:
        try:
            result = ssh(
                state,
                command,
                # The first shell prepares PowerShell modules: measured
                # at 23.201s on Pi. Keep it bounded without killing it at 15s.
                timeout=min(60, max(1, deadline - time.monotonic())),
                capture_output=True,
            )
            if b"FSWTH_READY" in result.stdout:
                print("Windows setup completed and SSH is ready")
                return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            pass
        time.sleep(min(5, max(0, deadline - time.monotonic())))
    raise TimeoutError(
        f"Windows SSH/setup not ready within {timeout}s; use screenshot and inspect guest C:\\fswth-bootstrap\\provision.log"
    )


def provision(state, config):
    writable_base(config)
    wait_ready(state, 300)
    with (state / "provision.log").open("a") as log:
        run(
            [
                state / "bin/scp",
                RESOURCES / "finish.ps1",
                "fswth-local:C:/fswth-bootstrap/finish.ps1",
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
        ssh(
            state,
            "& C:\\fswth-bootstrap\\finish.ps1; if (-not $?) { exit 1 }",
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=600,
        )
    for block in qmp(state, "query-block"):
        if block.get("device") in ("installer", "seed") and block.get("inserted"):
            qmp(state, "eject", {"device": block["device"], "force": False})
    config["provisioned"] = True
    write_json(state / "vm.json", config)
    print(
        f"Windows activated, WinFsp installed, installer ejected; log: {state / 'provision.log'}"
    )


def down(state, timeout, config=None, keep=False):
    if keep:
        writable_base(config if config is not None else load_config(state))
    if running(state) is None:
        if keep:
            raise RuntimeError(
                "VM is stopped, so there is nothing to save: up, make the changes, then down --save"
            )
        # A boot that ended without down (host restart, killed QEMU) left
        # its overlay behind; it would only be discarded by the next up.
        discard(state)
        stop_virtiofsd(state)
        print("VM is already stopped")
        return
    if keep:
        # Trimmed clusters read as zeros, which save() leaves out.
        try:
            ssh(
                state,
                "Optimize-Volume -DriveLetter C -ReTrim -ErrorAction Stop",
                capture_output=True,
                timeout=1200,
            )
        except (
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            OSError,
        ) as exc:
            raise RuntimeError(
                "Windows could not retrim C:; nothing was saved and the VM is left running"
            ) from exc
    # Windows' own shutdown is clean; the ACPI power button left it dirty
    # (Kernel-Power 41 and EventLog 6008 on the next boot, measured on HVF).
    try:
        ssh(
            state,
            "shutdown.exe /s /t 0",
            capture_output=True,
            timeout=min(60, timeout),
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        print(
            "Guest SSH unavailable; pressing the ACPI power button, which Windows records as an unexpected shutdown",
            file=sys.stderr,
        )
        qmp(state, "system_powerdown")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if running(state) is None:
            stop_virtiofsd(state)
            config = config or {}
            if keep:
                save(state, config)
            discard(state)
            if keep:
                outcome = "; this boot is the new reset point"
            elif config.get("disk") == "overlay":
                outcome = "; this boot's changes are discarded"
            else:
                outcome = ""
            print(f"VM shut down cleanly{outcome}")
            return
        time.sleep(2)
    raise TimeoutError("Windows did not shut down; left running, no forced kill")


def power_off(state, timeout=30):
    """Stop a throwaway guest at once: QEMU quits without shutting Windows down.

    Only for a copy that is deleted next, never a base or a guest kept with
    down: Windows records the stop as an unexpected shutdown.
    """
    try:
        qmp(state, "quit")
    except (ConnectionResetError, BrokenPipeError, json.JSONDecodeError, RuntimeError):
        pass  # QEMU closed the monitor as it exited
    except (FileNotFoundError, ConnectionRefusedError):
        return  # already stopped
    deadline = time.monotonic() + timeout
    while running(state) is not None:
        if time.monotonic() > deadline:
            raise TimeoutError("QEMU did not quit")
        time.sleep(0.2)
    stop_virtiofsd(state)


def share_driver(state, config):
    """Install virtio-win's virtio-fs driver and service in the guest."""
    drivers = ARCHES[guest_arch(config)]["drivers"]
    with tempfile.TemporaryDirectory(prefix="virtio-", dir=state) as scratch:
        run(
            [
                "bsdtar",
                "-x",
                "-f",
                Path(config["media"]) / "virtio-win.iso",
                "-C",
                scratch,
                f"viofs/w11/{drivers}",
            ],
            timeout=120,
        )
        source = Path(scratch) / "viofs/w11" / drivers
        files = sorted(source.iterdir()) if source.is_dir() else []
        if not any(f.name == "viofs.inf" for f in files):
            raise RuntimeError(f"{drivers} virtio-fs driver was not extracted")
        ssh(
            state,
            "New-Item -ItemType Directory -Force C:\\fswth-bootstrap\\viofs | Out-Null",
            capture_output=True,
            timeout=60,
        )
        run(
            [
                state / "bin/scp",
                *files,
                RESOURCES / "share-driver.ps1",
                "fswth-local:C:/fswth-bootstrap/viofs/",
            ],
            timeout=120,
        )
    ssh(
        state,
        "& C:\\fswth-bootstrap\\viofs\\share-driver.ps1; if (-not $?) { exit 1 }",
        timeout=300,
    )


def boot_installer(state, config):
    """Recover the initial UEFI Shell prompt after missing 'press any key'."""
    writable_base(config)
    if not config["install_started"] or config["provisioned"]:
        raise RuntimeError(
            "boot-installer is only for the first installation's UEFI Shell"
        )
    codes = {":": "shift-semicolon", "\\": "backslash", ".": "dot", "\n": "ret"}
    boot = ARCHES[guest_arch(config)]["boot_efi"]
    for char in f"fs0:\\efi\\boot\\{boot}\n":
        qmp(
            state,
            "human-monitor-command",
            {"command-line": f"sendkey {codes.get(char, char)} 20"},
        )
        time.sleep(0.05)
    for _ in range(8):
        time.sleep(1)
        qmp(state, "send-key", {"keys": [{"type": "qcode", "data": "spc"}]})
    print("Installer boot command sent; use screenshot to check progress")


GUEST_RUN = "C:/fswth-run"
# PowerShell's exit status for a script: its native exit code, or 1 if the
# script itself failed. Without this a failing script can report success.
GUEST_ENTRY = """$env:FSWTH_RESULTS = 'C:\\fswth-run\\results'
Set-Location C:\\fswth-run\\program
$global:LASTEXITCODE = 0
try {{ & .\\{entry}; $ok = $? }} catch {{ $_ | Out-String | Write-Output; $ok = $false }}
if ($LASTEXITCODE) {{ exit $LASTEXITCODE }} elseif ($ok) {{ exit 0 }} else {{ exit 1 }}
"""


def copy_stream(read_fd, *outputs):
    """Copy a pipe to every output until its writers close it."""
    with os.fdopen(read_fd, "rb", buffering=0) as source:
        for chunk in iter(lambda: source.read(65536), b""):
            for output in outputs:
                output.write(chunk)
                output.flush()


MIB = 1 << 20


def balloon_target(actual, available, total, floor, margin):
    """The balloon size to ask for, in MiB, or None to leave it.

    Windows touches far more memory while booting than it then uses, and
    keeps a build's freed memory as free or cache, which the host still
    holds. So the guest is kept at what it uses plus `margin`: shrunk when
    more than twice the margin is spare, grown at once when less than half
    is, and never below `floor` or above its configured size.
    """
    used = actual - available
    if available < margin // 2:
        target = min(total, used + 2 * margin)
    elif available > 2 * margin:
        target = max(floor, used + margin)
    else:
        return None
    target = max(floor, min(total, target))
    return None if target == actual else target


class BalloonController(threading.Thread):
    """Keeps a running guest's balloon at its working set (balloon_target)."""

    PATH = "/machine/peripheral/balloon0"

    def __init__(self, state, total, floor=1024, margin=768, interval=5):
        super().__init__(daemon=True)
        self.state, self.total, self.floor = state, total, floor
        self.margin, self.interval = margin, interval
        self.stop = threading.Event()
        self.samples = []
        self.skipped = 0
        self.error = None

    # A busy host can make one QMP call time out (measured on the Ryzen at a
    # load average of 50: one timeout ended the controller for the rest of a
    # job). A sample that fails is skipped; only this many in a row give up.
    GIVE_UP_AFTER = 6

    def run(self):
        started = time.monotonic()
        polling = False
        failures = 0
        while not self.stop.wait(self.interval):
            try:
                if not polling:
                    qmp(self.state, "qom-set", {"path": self.PATH,
                        "property": "guest-stats-polling-interval", "value": 2})
                    polling = True
                self.sample(started)
                failures = 0
            except Exception as exc:  # never fail the run over the balloon
                failures += 1
                self.skipped += 1
                if failures >= self.GIVE_UP_AFTER:
                    self.error = f"{type(exc).__name__}: {exc}"
                    return

    def sample(self, started):
        stats = qmp(self.state, "qom-get", {"path": self.PATH,
            "property": "guest-stats"})["stats"]
        available = stats.get("stat-available-memory", -1)
        if available < 0:
            return  # the driver has not reported yet
        actual = qmp(self.state, "query-balloon")["actual"] // MIB
        available //= MIB
        target = balloon_target(actual, available, self.total,
                                self.floor, self.margin)
        if target is not None:
            qmp(self.state, "balloon", {"value": target * MIB})
        self.samples.append(
            [round(time.monotonic() - started), actual, available, target]
        )

    def summary(self):
        sizes = [s[1] for s in self.samples]
        return {
            "samples": len(self.samples),
            "min_mib": min(sizes, default=None),
            "max_mib": max(sizes, default=None),
            "resizes": sum(1 for s in self.samples if s[3] is not None),
            "skipped": self.skipped,
            "error": self.error,
        }


def balloon_line(balloon, total):
    """One log line for a run's balloon summary."""
    if balloon["error"]:
        return (f"stopped after {balloon['samples']} samples and "
                f"{balloon.get('skipped', 0)} failed ones: {balloon['error']}")
    if not balloon["samples"]:
        return "no samples: the guest's balloon driver never reported its memory"
    return (
        f"{balloon['samples']} samples, guest held {balloon['min_mib']}"
        f"-{balloon['max_mib']} of {total} MiB, {balloon['resizes']} resizes"
        + (f", {balloon['skipped']} samples skipped" if balloon.get("skipped") else "")
    )


class GuestEvents(threading.Thread):
    """Remembers QEMU's reset, panic and shutdown events while a program runs.

    QEMU sends an event only to a monitor that is connected at that moment, and
    one QMP socket serves one client at a time. So this has a monitor of its
    own (events.sock). It sleeps in a read and writes nothing.
    """

    WANTED = ("RESET", "SHUTDOWN", "STOP", "POWERDOWN", "GUEST_PANICKED",
              "GUEST_CRASHLOADED", "WATCHDOG", "BLOCK_IO_ERROR", "MEMORY_FAILURE")

    def __init__(self, state):
        super().__init__(daemon=True)
        self.events = collections.deque(maxlen=20)
        self.error = None
        self.sock = None
        try:
            sock = self.sock = socket.socket(socket.AF_UNIX)
            sock.settimeout(10)
            sock.connect(str(runtime_dir(state) / "events.sock"))
            self.stream = sock.makefile("rwb", buffering=0)
            if "QMP" not in json.loads(self.stream.readline()):
                raise RuntimeError("Unexpected QMP greeting")
            self.stream.write(b'{"execute": "qmp_capabilities", "id": 1}\n')
            while json.loads(self.stream.readline()).get("id") != 1:
                pass
            sock.settimeout(None)
        except (OSError, RuntimeError, ValueError) as exc:
            # A run must not fail because its crash record cannot be kept.
            self.error = f"{type(exc).__name__}: {exc}"

    def run(self):
        if self.error:
            return
        try:
            for line in self.stream:
                event = json.loads(line)
                if event.get("event") in self.WANTED:
                    self.events.append(event)
        except (OSError, ValueError) as exc:
            self.error = f"{type(exc).__name__}: {exc}"

    def close(self):
        if self.sock is not None:
            with contextlib.suppress(OSError):
                self.sock.shutdown(socket.SHUT_RDWR)
            if self.is_alive():
                self.join(timeout=5)
            if hasattr(self, "stream"):
                self.stream.close()
            self.sock.close()

    def since(self, when):
        """Events from host time `when` on, oldest first."""
        return [e for e in list(self.events)
                if e.get("timestamp", {}).get("seconds", when) >= int(when)]


SSH_LOST = 255  # ssh's own failure: the connection, not the program
CRASH_WAIT = 120
BUGCHECKS = {
    0x0A: "IRQL_NOT_LESS_OR_EQUAL", 0x1E: "KMODE_EXCEPTION_NOT_HANDLED",
    0x24: "NTFS_FILE_SYSTEM", 0x3B: "SYSTEM_SERVICE_EXCEPTION",
    0x50: "PAGE_FAULT_IN_NONPAGED_AREA", 0x77: "KERNEL_STACK_INPAGE_ERROR",
    0x7A: "KERNEL_DATA_INPAGE_ERROR", 0x7E: "SYSTEM_THREAD_EXCEPTION_NOT_HANDLED",
    0x9F: "DRIVER_POWER_STATE_FAILURE", 0xD1: "DRIVER_IRQL_NOT_LESS_OR_EQUAL",
    0xEF: "CRITICAL_PROCESS_DIED", 0x101: "CLOCK_WATCHDOG_TIMEOUT",
    0x133: "DPC_WATCHDOG_VIOLATION", 0x139: "KERNEL_SECURITY_CHECK_FAILURE",
}
# Windows' own account, one JSON line. Only names and sizes of dump files: a
# dump is never read or copied.
GUEST_CRASH = r"""
$ErrorActionPreference = 'SilentlyContinue'
$now = Get-Date
$since = $now.AddSeconds(-@SECONDS@)
$events = Get-WinEvent -FilterHashtable @{LogName='System'; Id=41,1001,1074,6008; StartTime=$since} |
    Where-Object { $_.ProviderName -in 'Microsoft-Windows-Kernel-Power','Microsoft-Windows-WER-SystemErrorReporting','BugCheck','User32','EventLog' } |
    Sort-Object TimeCreated | Select-Object -First 10
$dumps = Get-ChildItem "$env:SystemRoot\Minidump\*.dmp", "$env:SystemRoot\MEMORY.DMP" |
    Where-Object { $_.LastWriteTime -ge $since }
'FSWTH_CRASH ' + (ConvertTo-Json -Compress -Depth 4 @{
    up = [int]($now - (Get-CimInstance Win32_OperatingSystem).LastBootUpTime).TotalSeconds
    dump_type = (Get-ItemProperty HKLM:\SYSTEM\CurrentControlSet\Control\CrashControl).CrashDumpEnabled
    events = @($events | ForEach-Object { @{
        id = $_.Id; time = $_.TimeCreated.ToUniversalTime().ToString('HH:mm:ssZ')
        message = [string]$_.Message
        data = @($_.Properties | Select-Object -First 5 | ForEach-Object { [string]$_.Value }) } })
    dumps = @($dumps | ForEach-Object { @{ path = $_.FullName; bytes = $_.Length } })
})
"""


def guest_crash(state, seconds, timeout):
    """What Windows recorded in the last `seconds`, or None if it is silent."""
    try:
        done = ssh(state, GUEST_CRASH.replace("@SECONDS@", str(seconds)),
                   capture_output=True, timeout=timeout)
        for line in done.stdout.decode(errors="replace").splitlines():
            if line.startswith("FSWTH_CRASH "):
                found = json.loads(line.removeprefix("FSWTH_CRASH "))
                return found if isinstance(found, dict) else None
    except (subprocess.SubprocessError, OSError, ValueError):
        pass
    return None


def bugcheck(code):
    return f"0x{code:X}" + (f" ({BUGCHECKS[code]})" if code in BUGCHECKS else "")


def event_bugcheck(event):
    """The bugcheck code in a System log event, or None."""
    if event["id"] == 41:
        data = event.get("data") or ["0"]
        return int(data[0]) or None if data[0].isdigit() else None
    if event["id"] == 1001:
        found = re.search(r"0x([0-9a-fA-F]{8})\b", event.get("message") or "")
        return int(found[1], 16) if found else None
    return None


def crash_cause(qemu, alive, guest, elapsed):
    """One sentence: why SSH to the guest was lost."""
    names = [e["event"] for e in qemu]
    codes = [c for e in (guest or {}).get("events", []) if (c := event_bugcheck(e))]
    for event in qemu:
        if event["event"] == "GUEST_PANICKED":
            info = event.get("data", {}).get("info") or {}
            if info.get("type") == "hyper-v":
                codes.append(info["arg1"])
    if codes:
        return f"Windows crashed with bugcheck {bugcheck(codes[0])}"
    if "GUEST_PANICKED" in names:
        return "Windows crashed; it gave no bugcheck code"
    if not alive:
        if "SHUTDOWN" in names:
            data = next(e for e in qemu if e["event"] == "SHUTDOWN").get("data", {})
            who = "the guest" if data.get("guest") else "the host"
            return f"the VM was shut down by {who} (reason: {data.get('reason', 'not given')})"
        return "QEMU ended without a shutdown event: it crashed or was killed (out of memory?)"
    if guest is None:
        if "RESET" in names:
            return f"Windows restarted and did not answer within {CRASH_WAIT} s"
        return (f"Windows did not answer for {CRASH_WAIT} s and no restart was seen: "
                "it hung, or its network or SSH service failed")
    ids = {e["id"] for e in guest.get("events", [])}
    restarted = guest.get("up", elapsed) < elapsed or "RESET" in names
    if restarted and ids & {41, 6008}:
        return "Windows restarted unexpectedly and recorded no bugcheck code (a reset, or a crash too early to record)"
    if restarted and 1074 in ids:
        return "a program asked Windows to restart (event 1074 names it)"
    if restarted:
        return "Windows restarted; its System log does not say why"
    return "Windows kept running: the SSH connection broke, or the program itself exited with 255"


def qemu_alive(state, timeout):
    """Whether QEMU still runs, asked for at most `timeout` seconds in all.

    One QMP call can take several socket timeouts, so it has its own thread. A
    slow or failing monitor is not a stopped QEMU.
    """
    answer = [True]

    def ask():
        with contextlib.suppress(OSError, RuntimeError):
            answer[0] = running(state) is not None

    asker = threading.Thread(target=ask, daemon=True)
    asker.start()
    asker.join(timeout=timeout)
    return answer[0]


def crash_record(state, events, started, clock):
    """Lines that say why SSH was lost. Bounded by CRASH_WAIT, never fatal.

    `started` is the host time and `clock` the monotonic time the program began.
    """
    deadline = time.monotonic() + CRASH_WAIT
    alive, guest = True, None
    while (left := deadline - time.monotonic()) > 0:
        alive = qemu_alive(state, min(10, left))
        left = deadline - time.monotonic()
        if not alive or left <= 0:
            break
        elapsed = int(time.monotonic() - clock) + 1
        found = guest_crash(state, elapsed, min(60, left))
        if found is not None:
            guest = found
            restarted = found.get("up", elapsed) < elapsed
            # SSH can answer before Windows has logged the crash, and a first
            # answer can still come from a Windows that is going down.
            logged = any(e["id"] == 1074 or event_bugcheck(e) for e in found.get("events", []))
            reset = any(e["event"] == "RESET" for e in events.since(started))
            if logged or not (restarted or reset):
                break
        time.sleep(min(5, max(0, deadline - time.monotonic())))
    elapsed = int(time.monotonic() - clock) + 1
    if not alive:
        events.join(timeout=min(2, max(0, deadline - time.monotonic())))  # QEMU's last events are still being read
    qemu = events.since(started)
    lines = [f"cause: {crash_cause(qemu, alive, guest, elapsed)}"]
    for event in qemu:
        at = time.strftime("%H:%M:%SZ", time.gmtime(event.get("timestamp", {}).get("seconds", 0)))
        lines.append(f"QEMU {at} {event['event']} {json.dumps(event.get('data', {}))}")
    if not qemu:
        lines.append("QEMU reported no reset, panic or shutdown"
                     + (f" (event monitor failed: {events.error})" if events.error else ""))
    if not alive:
        with contextlib.suppress(OSError):
            tail = (state / "qemu.log").read_text(errors="replace").splitlines()[-5:]
            lines += [f"qemu.log: {line[:300]}" for line in tail]
    if guest is not None:
        lines.append(f"Windows answered again; up {guest.get('up')} s")
        for event in guest.get("events", []):
            message = " ".join((event.get("message") or "").split())[:400]
            code = event_bugcheck(event)
            lines.append(f"Windows event {event['id']} at {event.get('time')}"
                         + (f" bugcheck {bugcheck(code)}" if code else "") + f": {message}")
        dumps = guest.get("dumps", [])
        lines += [f"dump file: {d['path']} ({d['bytes']} bytes, not copied)" for d in dumps]
        if not dumps:
            lines.append("no new dump file")
        kind = guest.get("dump_type")
        if kind not in (None, 0, 3):
            lines.append(f"note: CrashDumpEnabled is {kind}, not 3 (small): a crash writes a large "
                         "dump; re-run runner-tools on the base")
    return lines


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run_once(base, args):
    """Boot a throwaway copy of a provisioned base, run one program, collect
    its results and destroy the copy. The base is never written."""
    program = args.program.expanduser().resolve()
    entry = program / args.entry
    if (
        not entry.is_file()
        or entry.suffix.lower() != ".ps1"
        or not entry.resolve().is_relative_to(program)
    ):
        raise RuntimeError(f"--entry must be a .ps1 file inside --program: {entry}")
    if any(c in args.entry for c in "'\"`$;\n\r"):
        raise RuntimeError("--entry cannot contain quotes, $, ; or newlines")
    results = args.results.expanduser().resolve()
    if results.exists() and any(results.iterdir()):
        raise RuntimeError(f"--results must be new or empty: {results}")
    results.mkdir(parents=True, exist_ok=True)
    runs = STATE_ROOT / "runs"
    private_dir(runs)
    work = Path(tempfile.mkdtemp(prefix="run-", dir=runs))
    summary = {
        "base": str(base),
        "state": str(work),
        "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "exit_code": None,
        "timed_out": False,
        "collected": False,
    }
    clock = time.monotonic()
    phases = summary["seconds"] = {}

    def lap(name, since):
        phases[name] = round(time.monotonic() - since, 1)
        return time.monotonic()

    config = events = None
    try:
        with exclusive(work):
            port = args.ssh_port or free_port()
            instance(
                work,
                argparse.Namespace(
                    base=base, ssh_port=port, cpus=args.cpus, memory_mib=args.memory_mib
                ),
            )
            config = load_config(work)
            summary.update(
                arch=guest_arch(config), cpus=config["cpus"], memory_mib=config["memory_mib"]
            )
            mark = time.monotonic()
            config["events"] = True
            up(work, config)
            events = GuestEvents(work)
            events.start()
            wait_ready(work, args.boot_timeout)
            mark = lap("boot", mark)
            balloon = None
            if config.get("balloon"):
                balloon = BalloonController(work, config["memory_mib"])
                balloon.start()
            ssh(work, f"New-Item -ItemType Directory -Force {GUEST_RUN}/results | Out-Null",
                capture_output=True, timeout=120)
            run([work / "bin/scp", "-q", "-r", program, f"fswth-local:{GUEST_RUN}/program"],
                timeout=1800)
            mark = lap("upload", mark)
            program_started = time.time()
            with (results / "console.log").open("wb") as log:
                sink, tee = log, None
                if args.echo:
                    # As it happens, for a pod's log: a job runs for hours.
                    read, sink = os.pipe()
                    tee = threading.Thread(
                        target=copy_stream, args=(read, log, sys.stdout.buffer), daemon=True
                    )
                    tee.start()
                try:
                    done = ssh(
                        work,
                        GUEST_ENTRY.format(entry=args.entry.replace("/", "\\")),
                        check=False,
                        stdout=sink,
                        stderr=subprocess.STDOUT,
                        timeout=args.timeout,
                    )
                    summary["exit_code"] = done.returncode
                except subprocess.TimeoutExpired:
                    summary["timed_out"] = True
                finally:
                    if tee is not None:
                        os.close(sink)
                        tee.join(timeout=60)
            if summary["exit_code"] == SSH_LOST:
                # Now, while the guest exists: the copy is deleted below and
                # a launcher pod keeps only its log.
                try:
                    summary["crash"] = crash_record(work, events, program_started, mark)
                    print(f"SSH ended with {SSH_LOST}. What happened:", flush=True)
                    for line in summary["crash"]:
                        print(f"Crash record: {line}", flush=True)
                except Exception as exc:  # never hide the program's failure
                    failed = f"failed: {type(exc).__name__}: {exc}"
                    summary.setdefault("crash", []).append(failed)
                    with contextlib.suppress(Exception):
                        print(ascii(f"Crash record: {failed}").strip("'"), flush=True)
            mark = lap("program", mark)
            try:
                run([work / "bin/scp", "-q", "-r", f"fswth-local:{GUEST_RUN}/results",
                     results / "guest"], timeout=1800)
                summary["collected"] = True
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                print(f"Collecting guest results failed: {exc}", file=sys.stderr)
            mark = lap("collect", mark)
            if balloon is not None:
                balloon.stop.set()
                balloon.join(timeout=30)
                summary["balloon"] = balloon.summary()
            # The copy is thrown away, so nothing in it needs a clean
            # shutdown: Windows took about 24 s of every run to shut down.
            power_off(work)
            lap("shutdown", mark)
    finally:
        if events is not None:
            events.close()
        if config is not None and running(work) is not None:
            print(f"Guest still running; kept {work} for inspection", file=sys.stderr)
        else:
            shutil.rmtree(work, ignore_errors=True)
        summary["seconds"]["total"] = round(time.monotonic() - clock, 1)
        write_json(results / "run.json", summary)
    print(f"Run finished: exit {summary['exit_code']}; results in {results}")
    if "balloon" in summary:
        # A launcher pod keeps only its log, not run.json.
        print(f"Balloon: {balloon_line(summary['balloon'], summary['memory_mib'])}")
    if summary["timed_out"]:
        return 124
    return summary["exit_code"] if summary["exit_code"] is not None else 1



RUNNER_PAYLOAD = RESOURCES / "github-runner"
GUEST_TOOLS = "C:/fswth-tools"


def runner_tools_manifest(arch):
    """The pinned build tools and actions runner for one guest architecture."""
    tools = json.loads((RUNNER_PAYLOAD / "tools.json").read_text())
    if arch not in tools:
        raise RuntimeError(f"No runner tools are pinned for {arch} guests yet")
    runner = json.loads((RUNNER_PAYLOAD / "runner.json").read_text())[arch]
    media = dict(tools[arch]["media"])
    runner_zip = runner["url"].rsplit("/", 1)[1]
    media[runner_zip] = {key: runner[key] for key in ("bytes", "sha256", "url")}
    return tools[arch]["rust_toolchain"], runner_zip, media


def balloon_driver(state, config):
    """The pinned virtio-win ISO's balloon driver for this guest, extracted
    once into the state directory."""
    target = state / "balloon"
    if (target / "balloon.inf").is_file():
        return target
    drivers = ARCHES[guest_arch(config)]["drivers"]
    with tempfile.TemporaryDirectory() as scratch:
        # The whole directory, whatever bsdtar's status: the ISO stores
        # identical files as hard links, w11's into 2k25 and some older
        # versions' WdfCoInstaller into drivers left out here, which libarchive
        # reports as errors. The files this guest needs are checked below.
        run(["bsdtar", "-x", "-f", state / "media/virtio-win.iso", "-C", scratch, "Balloon"],
            timeout=120, check=False, capture_output=True)
        source = Path(scratch) / "Balloon/w11" / drivers
        target.mkdir(exist_ok=True)
        for item in source.iterdir() if source.is_dir() else ():
            if item.suffix.lower() in (".inf", ".cat", ".sys", ".exe"):
                shutil.copyfile(item, target / item.name)
        # The ISO's files are read-only, directories included.
        for root, dirs, _ in os.walk(scratch):
            for name in dirs:
                os.chmod(os.path.join(root, name), 0o700)
    for name in ("balloon.inf", "balloon.cat", "balloon.sys", "blnsvr.exe"):
        if not (target / name).is_file():
            raise RuntimeError(f"{drivers} balloon driver was not extracted: no {name}")
    return target


def runner_tools(state, config):
    """Install Git, PowerShell 7, MSVC, Rust and the actions runner into the
    base, then make that the reset point."""
    writable_base(config)
    if not config["provisioned"]:
        raise RuntimeError("runner-tools needs a provisioned VM")
    toolchain, runner_zip, media = runner_tools_manifest(guest_arch(config))
    fetch(state / "media", media)
    balloon = balloon_driver(state, config)
    if running(state) is None:
        # The balloon device is there from this boot on, so its driver binds.
        config["balloon"] = True
        up(state, config)
    elif not config.get("balloon"):
        raise RuntimeError("runner-tools adds a device: down first, then run it again")
    wait_ready(state, 900)
    with (state / "runner-tools.log").open("a") as log:
        ssh(state, f"New-Item -ItemType Directory -Force {GUEST_TOOLS} | Out-Null",
            stdout=log, stderr=subprocess.STDOUT, timeout=120)
        run([state / "bin/scp", "-q", *(state / "media" / name for name in media),
             RUNNER_PAYLOAD / "tools.ps1", f"fswth-local:{GUEST_TOOLS}/"],
            stdout=log, stderr=subprocess.STDOUT, timeout=1800)
        run([state / "bin/scp", "-q", "-r", balloon, f"fswth-local:{GUEST_TOOLS}/balloon"],
            stdout=log, stderr=subprocess.STDOUT, timeout=600)
        ssh(
            state,
            f"& {GUEST_TOOLS}/tools.ps1 -RustToolchain {toolchain} -RunnerZip {runner_zip}"
            "; if (-not $?) { exit 1 }",
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=7200,
        )
        ssh(state, f"Remove-Item -Recurse -Force {GUEST_TOOLS}",
            stdout=log, stderr=subprocess.STDOUT, timeout=300)
    down(state, 1800, config, keep=True)
    config["runner_tools"] = {"rust": toolchain, "runner": runner_zip, "media": sorted(media)}
    write_json(state / "vm.json", config)
    print(f"Runner tools installed and saved; log: {state / 'runner-tools.log'}")


def publish_base(state, config, target):
    """Copy the stopped, provisioned base to target/<stamp> for launcher pods
    (docs/github-runner.md) and point target/current at it. Readable by
    everyone, because a pod's user namespace maps the host's owner away; the
    SSH key only reaches guests on a pod's own loopback. Older copies stay
    until removed, since running pods still read them."""
    if not config["provisioned"] or config.get("base_state"):
        raise RuntimeError("publish-base needs an original, provisioned base")
    if running(state) is not None:
        raise RuntimeError("publish-base needs the base stopped (down first)")
    target = target.expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    # Explicitly: main() runs under umask 077, and a pod must be able to enter.
    target.chmod(0o755)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    temp = target / f".{stamp}.tmp"
    temp.mkdir(mode=0o755)
    try:
        for name in (BASE_DISK, BASE_VARS, "uefi-code.fd", "ssh-key"):
            shutil.copyfile(state / name, temp / name)
            (temp / name).chmod(0o644)
        published = {
            key: config[key]
            for key in ("version", "arch", "accelerator", "cpus", "memory_mib",
                        "ssh_port", "install_started", "provisioned", "runner_tools",
                        "balloon")
            if key in config
        }
        published["disk"] = "overlay"
        write_json(temp / "vm.json", published)
        (temp / "vm.json").chmod(0o644)
        temp.chmod(0o755)
        temp.rename(target / stamp)
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise
    link = target / ".current.tmp"
    link.unlink(missing_ok=True)
    link.symlink_to(stamp)
    link.replace(target / "current")
    print(f"Published {target / stamp}; {target / 'current'} points at it")


@contextlib.contextmanager
def keep_awake(action):
    # A Mac idle-sleeps on a timer, and a sleeping host freezes the guest:
    # measured mid-smoke and under both failed ACPI shutdowns on a battery
    # MacBook. Hold an idle-sleep assertion for the command; -w also ends it
    # if this process is killed. Closing the lid still sleeps.
    if platform.system() != "Darwin" or action not in (
        "wait",
        "provision",
        "share-driver",
        "down",
        "exec",
        "ssh",
    ):
        yield
        return
    assertion = subprocess.Popen(
        ["caffeinate", "-i", "-w", str(os.getpid())],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield
    finally:
        assertion.terminate()
        assertion.wait()


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state", type=Path, help="default: one directory per guest architecture"
    )
    sub = parser.add_subparsers(dest="action", required=True)
    prep = sub.add_parser(
        "prepare", help="download verified media and create a fresh guest disk"
    )
    prep.add_argument("--accept-evaluation-terms", action="store_true")
    prep.add_argument(
        "--media-dir", help="reuse a local download cache (hashes always checked)"
    )
    prep.add_argument("--ssh-port", type=int, default=22260)
    prep.add_argument("--cpus", type=positive, default=2)
    prep.add_argument("--memory-mib", type=positive, default=4096)
    prep.add_argument("--disk-gib", type=positive, default=128)
    prep.add_argument("--firmware-code", help="default: discovered (docs/qemu-vm.md)")
    prep.add_argument("--firmware-vars", help="variable-store template for the code")
    child = sub.add_parser(
        "instance", help="reuse a provisioned base without copying its disk"
    )
    child.add_argument(
        "--base", type=Path, required=True, help="original provisioned --state directory"
    )
    child.add_argument(
        "--ssh-port", type=int, required=True, help="unique loopback SSH port"
    )
    child.add_argument("--cpus", type=positive, help="default: the base's")
    child.add_argument("--memory-mib", type=positive, help="default: the base's")
    start = sub.add_parser("up", help="start once; reuse a running VM")
    start.add_argument(
        "--share",
        type=Path,
        help="also share this host directory with the guest (virtio-fs, Z:)",
    )
    start.add_argument(
        "--virtiofsd", help="virtiofsd binary (default: PATH, then /usr/libexec)"
    )
    start.add_argument(
        "--install",
        action="store_true",
        help="first boot ONLY; unattended setup wipes this VM's disk",
    )
    for name, seconds in (("wait", 1800), ("down", 180)):
        cmd = sub.add_parser(name)
        cmd.add_argument("--timeout", type=positive, default=seconds)
        if name == "down":
            cmd.add_argument(
                "--save",
                action="store_true",
                help="keep this boot's changes as the new reset point",
            )
    sub.add_parser("status")
    sub.add_parser(
        "boot-installer",
        help="from the initial UEFI Shell only: boot fs0's Windows installer",
    )
    sub.add_parser(
        "provision", help="activate evaluation and install WinFsp after Windows setup"
    )
    sub.add_parser(
        "runner-tools",
        help="install Git, pwsh 7, MSVC, Rust and the actions runner into the base",
    )
    publish = sub.add_parser(
        "publish-base", help="copy the stopped base for launcher pods: TARGET/<stamp>, TARGET/current"
    )
    publish.add_argument("target", type=Path)
    sub.add_parser(
        "share-driver",
        help="once, on a guest started with up --share: install virtio-fs as Z:",
    )
    for name in ("exec", "ssh"):
        cmd = sub.add_parser(
            name,
            help="run a host command with VM SSH config"
            if name == "exec"
            else "run a PowerShell command",
        )
        cmd.add_argument("command", nargs=argparse.REMAINDER)
    once = sub.add_parser(
        "run",
        help="run one program in a throwaway copy of the provisioned guest, collect, destroy",
    )
    once.add_argument("--program", type=Path, required=True, help="host directory to upload")
    once.add_argument("--entry", required=True, help="PowerShell script inside --program")
    once.add_argument("--results", type=Path, required=True, help="new or empty host directory")
    once.add_argument("--timeout", type=positive, default=3600, help="program seconds")
    once.add_argument(
        "--echo", action="store_true", help="also copy the program's output to stdout as it runs"
    )
    once.add_argument("--boot-timeout", type=positive, default=900)
    once.add_argument("--ssh-port", type=int, help="default: a free loopback port")
    once.add_argument("--cpus", type=positive, help="default: the base's")
    once.add_argument("--memory-mib", type=positive, help="default: the base's")
    shot = sub.add_parser("screenshot")
    shot.add_argument("output", type=Path)
    key = sub.add_parser(
        "key", help="send a QEMU key name, e.g. spc or ret, for initial installer boot"
    )
    key.add_argument("qcode")
    args = parser.parse_args(argv)
    if args.state is None:
        args.state = default_state()
    if args.action == "prepare" and not 1024 <= args.ssh_port <= 65535:
        parser.error("--ssh-port must be in 1024..65535")
    return args


def main(argv=None):
    # macOS's /usr/bin/python3 is 3.9; fail by name, not on a missing API.
    if sys.version_info < (3, 11):  # noqa: UP036 - diagnose unsupported system Python
        raise RuntimeError("Python 3.11+ is required; see docs/qemu-vm.md")
    args = parse_args(argv)
    state = args.state.expanduser().resolve()
    if any(c in str(state) for c in ',"%\n\r'):
        raise RuntimeError(
            "State path cannot contain commas, double quotes, %, or newlines"
        )
    os.umask(0o077)
    if args.action == "status":
        print(
            json.dumps(
                {
                    "state": str(state),
                    "qemu": running(state),
                    "share": current_share(state),
                },
                indent=2,
            )
        )
        return 0
    if args.action == "exec":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            raise RuntimeError("exec needs a command after --")
        config = load_config(state)
        if not config["provisioned"] or running(state) is None:
            raise RuntimeError("VM must be running and provisioned before exec")
        run_id = register_run(state)
        with keep_awake("exec"):
            try:
                env = dict(
                    os.environ,
                    PATH=str(state / "bin") + os.pathsep + os.environ["PATH"],
                )
                return subprocess.call(command, env=env)
            finally:
                if deregister_run(state, run_id):
                    with exclusive(state):
                        down(state, 180, config)
    if args.action == "run":
        with keep_awake("run"):
            return run_once(state, args)
    if args.action == "down" and not request_shutdown(state):
        print("Shutdown deferred until registered runs finish")
        return 0
    with exclusive(state), keep_awake(args.action):
        if args.action == "prepare":
            prepare(state, args)
            return 0
        if args.action == "instance":
            instance(state, args)
            return 0
        config = load_config(state)
        if args.action == "up":
            up(state, config, args.install, share=args.share, virtiofsd=args.virtiofsd)
        elif args.action == "wait":
            wait_ready(state, args.timeout)
        elif args.action == "provision":
            provision(state, config)
        elif args.action == "publish-base":
            publish_base(state, config, args.target)
        elif args.action == "runner-tools":
            runner_tools(state, config)
        elif args.action == "share-driver":
            if not config["provisioned"] or current_share(state) is None:
                raise RuntimeError(
                    "share-driver needs a provisioned VM started with up --share"
                )
            share_driver(state, config)
        elif args.action == "down":
            down(state, args.timeout, config, args.save)
        elif args.action == "boot-installer":
            boot_installer(state, config)
        elif args.action == "screenshot":
            qmp(
                state,
                "screendump",
                {"filename": str(args.output.resolve()), "format": "png"},
            )
        elif args.action == "key":
            qmp(state, "send-key", {"keys": [{"type": "qcode", "data": args.qcode}]})
        elif args.action == "ssh":
            command = args.command[1:] if args.command[:1] == ["--"] else args.command
            if not command:
                raise RuntimeError(f"{args.action} needs a command after --")
            if args.action == "ssh":
                ssh(state, " ".join(command), timeout=300)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"local-vm: {error}", file=sys.stderr)
        sys.exit(1)
