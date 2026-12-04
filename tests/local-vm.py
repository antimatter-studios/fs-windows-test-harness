#!/usr/bin/env python3
"""Host-side lifecycle checks; real Windows evidence is recorded separately."""

import argparse
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

# A host's real media cache (docs/qemu-vm.md) must never serve these tests.
os.environ["FSWTH_MEDIA_CACHE"] = "off"

spec = importlib.util.spec_from_file_location(
    "local_vm", Path(__file__).resolve().parents[1] / "scripts/local-vm.py"
)
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)
memory_spec = importlib.util.spec_from_file_location(
    "linux_memory", vm.RESOURCES / "linux-memory.py"
)
memory = importlib.util.module_from_spec(memory_spec)
memory_spec.loader.exec_module(memory)


class LocalVM(unittest.TestCase):
    def test_interleaved_policy_becomes_local_without_a_node_number(self):
        lib = MagicMock()
        lib.set_mempolicy.return_value = 0
        with patch.object(memory, "read_policy", side_effect=[3, 4]):
            self.assertIn("changed to local", memory.normalize_policy(lib))
        lib.set_mempolicy.assert_called_once_with(4, None, 0)

    def test_default_bind_and_preferred_policies_are_preserved(self):
        for mode in (0, 1, 2, 4, 5):
            lib = MagicMock()
            with patch.object(memory, "read_policy", return_value=mode):
                self.assertIn("retained", memory.normalize_policy(lib))
            lib.set_mempolicy.assert_not_called()

    def test_interleave_nodemask_flags_are_not_node_preferences(self):
        lib = MagicMock()
        lib.set_mempolicy.return_value = 0
        with patch.object(memory, "read_policy", side_effect=[3 | (1 << 14), 4]):
            memory.normalize_policy(lib)
        lib.set_mempolicy.assert_called_once_with(4, None, 0)

    def test_failed_policy_change_is_not_ignored(self):
        lib = MagicMock()
        lib.set_mempolicy.return_value = -1
        with (
            patch.object(memory, "read_policy", return_value=3),
            self.assertRaisesRegex(RuntimeError, "set_mempolicy failed"),
        ):
            memory.normalize_policy(lib)

    def test_kernel_ignored_change_is_reported_without_claiming_a_fix(self):
        lib = MagicMock()
        lib.set_mempolicy.return_value = 0
        with patch.object(memory, "read_policy", side_effect=[3, 3]):
            self.assertIn("unchanged policy", memory.normalize_policy(lib))
        lib.set_mempolicy.assert_called_once_with(4, None, 0)

    def test_failed_policy_query_is_refused(self):
        lib = MagicMock()
        lib.get_mempolicy.return_value = -1
        with self.assertRaisesRegex(RuntimeError, "get_mempolicy failed"):
            memory.read_policy(lib)

    def test_linux_without_numa_uses_native_allocation(self):
        lib = MagicMock()
        lib.get_mempolicy.return_value = -1
        with patch.object(memory.ctypes, "get_errno", return_value=memory.errno.ENOSYS):
            self.assertIn("native allocation retained", memory.normalize_policy(lib))
        lib.set_mempolicy.assert_not_called()

    def test_unsupported_kernel_abi_is_named(self):
        with (
            patch.object(memory.platform, "machine", return_value="unsupported"),
            self.assertRaisesRegex(RuntimeError, "supported ARM64 host"),
        ):
            memory.main(["qemu"])

    def test_linux_launch_uses_memory_policy_wrapper(self):
        with patch.object(vm.platform, "system", return_value="Linux"):
            command = vm.qemu_launch_command(["/usr/bin/qemu", "-daemonize"])
        self.assertEqual(command[-2:], ["/usr/bin/qemu", "-daemonize"])
        self.assertEqual(Path(command[1]).name, "linux-memory.py")

    def test_macos_launch_does_not_use_linux_memory_policy(self):
        with patch.object(vm.platform, "system", return_value="Darwin"):
            self.assertEqual(
                vm.qemu_launch_command(["qemu", "-daemonize"]), ["qemu", "-daemonize"]
            )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fswth-test-")
        self.addCleanup(self.temp.cleanup)
        # main() resolves --state; macOS temp dirs sit behind /var -> /private/var.
        self.state = Path(self.temp.name).resolve()
        self.config = {
            "version": 1,
            "cpus": 2,
            "memory_mib": 4096,
            "media": str(self.state / "media"),
            "ssh_port": 22261,
            "install_started": False,
            "provisioned": False,
        }

    def test_answer_has_no_secret_and_targets_only_disk_zero(self):
        answer = vm.render_answer("A!<&secret")
        root = ET.fromstring(answer)
        ns = {"u": "urn:schemas-microsoft-com:unattend"}
        self.assertEqual(root.find(".//u:Password/u:Value", ns).text, "A!<&secret")
        self.assertEqual([x.text for x in root.findall(".//u:DiskID", ns)], ["0", "0"])
        self.assertNotIn("@PASSWORD@", answer)
        self.assertIn("bootstrap.ps1", answer)
        self.assertNotIn("msiexec", answer)

    def test_manifest_pins_every_download(self):
        manifest = json.loads((vm.RESOURCES / "media.json").read_text())
        self.assertEqual(len(manifest), 6)
        for name, item in manifest.items():
            self.assertIn(item.get("arch", "both"), ("arm64", "x64", "both"))
            self.assertNotIn("/", name)
            self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$")
            self.assertGreater(item["bytes"], 0)
            self.assertTrue(item["url"].startswith("https://"))
            self.assertNotIn("latest", item["url"])

    def test_each_guest_downloads_only_its_own_media(self):
        # prepare must not fetch the other architecture's 5 GB ISO.
        self.assertEqual(
            sorted(vm.media_for("arm64")),
            [
                "OpenSSH-ARM64.zip",
                "virtio-win.iso",
                "windows11-iot-arm64-eval.iso",
                "winfsp-2.1.25156.msi",
            ],
        )
        self.assertEqual(
            sorted(vm.media_for("x64")),
            [
                "OpenSSH-Win64.zip",
                "virtio-win.iso",
                "windows11-iot-x64-eval.iso",
                "winfsp-2.1.25156.msi",
            ],
        )
        for arch, spec in vm.ARCHES.items():
            self.assertIn(spec["iso"], vm.media_for(arch))
            self.assertIn(spec["openssh"], vm.media_for(arch))

    def test_answer_names_the_guest_architecture(self):
        ns = {"u": "urn:schemas-microsoft-com:unattend"}
        for arch, expected in (("arm64", "arm64"), ("x64", "amd64")):
            root = ET.fromstring(vm.render_answer("pw", arch))
            found = {
                c.get("processorArchitecture") for c in root.findall(".//u:component", ns)
            }
            self.assertEqual(found, {expected}, arch)
        self.assertNotIn("@ARCH@", vm.render_answer("pw"))

    def test_size_and_hash_both_required(self):
        path = self.state / "media.iso"
        expected = {"bytes": 4, "sha256": hashlib.sha256(b"good").hexdigest()}
        self.assertFalse(vm.verify(path, expected))
        path.write_bytes(b"bad!")
        self.assertFalse(vm.verify(path, expected))
        path.write_bytes(b"good!")
        self.assertFalse(vm.verify(path, expected))
        path.write_bytes(b"good")
        self.assertTrue(vm.verify(path, expected))

    def test_a_qemu_that_is_exiting_is_not_reported_stopped(self):
        # 2026-11-30, Ryzen: Windows shut down, QEMU reset the monitor
        # connection while exiting, and `down --save` died on the error
        # before saving.
        for error in (ConnectionResetError(104, "reset"), BrokenPipeError(),
                      json.JSONDecodeError("x", "", 0), RuntimeError("QMP closed before responding")):
            with patch.object(vm, "qmp", side_effect=error):
                self.assertEqual(vm.running(self.state), vm.EXITING)
        with patch.object(vm, "qmp", side_effect=ConnectionRefusedError()):
            self.assertIsNone(vm.running(self.state))
        with (
            patch.object(vm, "qmp", side_effect=RuntimeError("QMP query-status: boom")),
            self.assertRaisesRegex(RuntimeError, "boom"),
        ):
            vm.running(self.state)

    def test_bad_cache_never_downloads_over_existing_file(self):
        (self.state / "image.iso").write_bytes(b"bad")
        with (
            patch.object(vm, "run") as run,
            self.assertRaisesRegex(RuntimeError, "Cached media"),
        ):
            vm.fetch(self.state, {"image.iso": {"bytes": 5, "sha256": "a" * 64}})
        run.assert_not_called()
        self.assertEqual((self.state / "image.iso").read_bytes(), b"bad")

    def test_bad_download_is_not_promoted(self):
        def download(*args, **kwargs):
            (self.state / "image.iso.part").write_bytes(b"bad")

        with (
            patch.object(vm, "run", side_effect=download),
            patch.object(vm, "tool", return_value="curl"),
            self.assertRaisesRegex(RuntimeError, "Download hash"),
        ):
            vm.fetch(
                self.state,
                {
                    "image.iso": {
                        "bytes": 5,
                        "sha256": "a" * 64,
                        "url": "https://example.invalid/image.iso",
                    }
                },
            )
        self.assertFalse((self.state / "image.iso").exists())

    def test_qemu_uses_kvm_loopback_and_no_installer_on_normal_boot(self):
        with patch.object(vm, "runtime_dir", return_value=self.state):
            cmd = vm.qemu_command(self.state, self.config)
        text = " ".join(cmd)
        self.assertIn("virt,accel=kvm,gic-version=host", cmd)
        self.assertIn("hostfwd=tcp:127.0.0.1:22261-:22", text)
        self.assertNotIn("id=installer", text)
        self.assertNotIn("id=seed", text)
        self.assertNotIn("tcg", text)

    def test_install_attaches_both_media(self):
        with patch.object(vm, "runtime_dir", return_value=self.state):
            cmd = " ".join(vm.qemu_command(self.state, self.config, True))
        self.assertIn("usb-storage,drive=installer,bootindex=2", cmd)
        self.assertIn("usb-storage,drive=seed", cmd)
        self.assertIn("bootindex=1", cmd)

    def test_up_reuses_running_vm_without_launch_or_reboot(self):
        with (
            patch.object(vm, "running", return_value={"running": True}),
            patch.object(vm, "run") as run,
        ):
            vm.up(self.state, self.config, True)
        run.assert_not_called()

    def test_paused_vm_is_not_reported_ready(self):
        with (
            patch.object(vm, "running", return_value={"running": False}),
            self.assertRaisesRegex(RuntimeError, "not running"),
        ):
            vm.up(self.state, self.config)

    def test_up_refuses_unprepared_boot_and_second_installer(self):
        with patch.object(vm, "running", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "First boot"):
                vm.up(self.state, self.config)
            self.config["install_started"] = True
            with self.assertRaisesRegex(RuntimeError, "refusing to reattach"):
                vm.up(self.state, self.config, True)

    def test_install_is_marked_before_launch_even_if_launch_fails(self):
        def launch(*args, **kwargs):
            self.assertTrue(
                json.loads((self.state / "vm.json").read_text())["install_started"]
            )
            raise subprocess.CalledProcessError(1, "qemu")

        with (
            patch.object(vm, "running", return_value=None),
            patch.object(vm, "runtime_dir", return_value=self.state),
            patch.object(vm, "run", side_effect=launch),
            self.assertRaisesRegex(RuntimeError, "QEMU launch failed"),
        ):
            vm.up(self.state, self.config, True)

    def test_exclusive_lock_refuses_another_operation(self):
        with (
            vm.exclusive(self.state),
            self.assertRaisesRegex(RuntimeError, "Another lifecycle"),
            vm.exclusive(self.state),
        ):
            self.fail("lock allowed concurrent operation")
        with vm.exclusive(self.state):
            pass

    def test_ssh_wrappers_preserve_spaces_in_paths_and_arguments(self):
        state = self.state / "state with spaces"
        state.mkdir()
        fake = self.state / "fake ssh"
        fake.write_text(
            "#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n"
        )
        fake.chmod(0o700)
        with patch.object(vm, "tool", return_value=str(fake)):
            vm.transport(state, 22261)
        result = subprocess.run(
            [state / "bin/ssh", "fswth-local", "a b"],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            json.loads(result.stdout),
            ["-F", str(state / "ssh_config"), "fswth-local", "a b"],
        )
        self.assertIn(
            f'IdentityFile "{state / "ssh-key"}"', (state / "ssh_config").read_text()
        )

    def test_powershell_commands_suppress_progress_before_running(self):
        # A fresh guest's first shell printed "Preparing modules for first
        # use" as CLIXML into provision.log (macOS validation, 2026-10-10).
        with patch.object(vm, "run") as run:
            vm.ssh(self.state, "& C:\\fswth-bootstrap\\finish.ps1")
        argv = run.call_args.args[0]
        script = base64.b64decode(argv[argv.index("-EncodedCommand") + 1]).decode(
            "utf-16-le"
        )
        first, rest = script.split("\n", 1)
        self.assertEqual(first, "$ProgressPreference = 'SilentlyContinue'")
        self.assertEqual(rest, "& C:\\fswth-bootstrap\\finish.ps1")

    def test_wait_requires_setup_completion_marker(self):
        responses = [
            subprocess.CompletedProcess([], 0, stdout=b"unexpected"),
            subprocess.CompletedProcess([], 0, stdout=b"FSWTH_READY\r\n"),
        ]
        with (
            patch.object(vm, "ssh", side_effect=responses) as ssh,
            patch.object(vm.time, "sleep"),
        ):
            vm.wait_ready(self.state, 20)
        self.assertEqual(ssh.call_count, 2)
        self.assertIn("SystemSetupInProgress", ssh.call_args.args[1])

    def test_wait_timeout_is_failure(self):
        with (
            patch.object(vm.time, "monotonic", side_effect=[0, 2]),
            self.assertRaises(TimeoutError),
        ):
            vm.wait_ready(self.state, 1)

    def test_failed_provision_never_marks_ready_or_ejects(self):
        with (
            patch.object(vm, "wait_ready"),
            patch.object(vm, "run"),
            patch.object(
                vm, "ssh", side_effect=subprocess.CalledProcessError(1, "ssh")
            ),
            patch.object(vm, "qmp") as qmp,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            vm.provision(self.state, self.config)
        self.assertFalse(self.config["provisioned"])
        qmp.assert_not_called()

    def test_successful_provision_ejects_only_installation_media(self):
        blocks = [
            {"device": "system", "inserted": True},
            {"device": "installer", "inserted": True},
            {"device": "seed"},
        ]
        with (
            patch.object(vm, "wait_ready"),
            patch.object(vm, "run"),
            patch.object(vm, "ssh"),
            patch.object(vm, "qmp", side_effect=[blocks, {}]) as qmp,
        ):
            vm.provision(self.state, self.config)
        qmp.assert_any_call(
            self.state, "eject", {"device": "installer", "force": False}
        )
        self.assertEqual(qmp.call_count, 2)
        self.assertTrue(json.loads((self.state / "vm.json").read_text())["provisioned"])

    def test_shutdown_waits_and_never_forces_kill(self):
        with (
            patch.object(vm, "running", side_effect=[{"running": True}, None]),
            patch.object(
                vm, "ssh", side_effect=subprocess.CalledProcessError(255, "ssh")
            ),
            patch.object(vm, "qmp") as qmp,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            vm.down(self.state, 10)
        qmp.assert_called_once_with(self.state, "system_powerdown")

    def test_shutdown_is_requested_inside_windows_first(self):
        # ACPI system_powerdown left Windows dirty: Kernel-Power 41 and
        # EventLog 6008 on the next boot, twice with the host awake. Windows'
        # own shutdown logged 1074/6006/109 and the next boot was clean.
        with (
            patch.object(vm, "running", side_effect=[{"running": True}, None]),
            patch.object(vm, "ssh") as ssh,
            patch.object(vm, "qmp") as qmp,
        ):
            vm.down(self.state, 10)
        self.assertIn("shutdown.exe /s /t 0", ssh.call_args.args[1])
        self.assertLessEqual(ssh.call_args.kwargs["timeout"], 60)
        qmp.assert_not_called()

    def test_shutdown_falls_back_to_acpi_only_without_ssh(self):
        for error in (
            subprocess.CalledProcessError(255, "ssh"),
            subprocess.TimeoutExpired("ssh", 60),
        ):
            with (
                self.subTest(error=type(error).__name__),
                patch.object(vm, "running", side_effect=[{"running": True}, None]),
                patch.object(vm, "ssh", side_effect=error),
                patch.object(vm, "qmp") as qmp,
                contextlib.redirect_stderr(io.StringIO()) as stderr,
            ):
                vm.down(self.state, 10)
            qmp.assert_called_once_with(self.state, "system_powerdown")
            self.assertIn("unexpected shutdown", stderr.getvalue())

    def test_stop_timeout_is_failure(self):
        with (
            patch.object(vm, "running", return_value={"running": True}),
            patch.object(
                vm, "ssh", side_effect=subprocess.CalledProcessError(255, "ssh")
            ),
            patch.object(vm, "qmp") as qmp,
            contextlib.redirect_stderr(io.StringIO()),
            patch.object(vm.time, "monotonic", side_effect=[0, 2]),
            self.assertRaises(TimeoutError),
        ):
            vm.down(self.state, 1)
        qmp.assert_called_once_with(self.state, "system_powerdown")

    def guest_files(self, overlay=True):
        files = {"windows.qcow2": b"reset point", "uefi-vars.fd": b"reset vars"}
        if overlay:
            files.update({"run.qcow2": b"last boot", "run-vars.fd": b"last vars"})
        for name, body in files.items():
            (self.state / name).write_bytes(body)

    def read(self, name):
        path = self.state / name
        return path.read_bytes() if path.exists() else None

    def test_disk_and_variables_follow_the_reset_point_mode(self):
        for disk, image, variables in (
            ("overlay", "run.qcow2", "run-vars.fd"),
            ("base", "windows.qcow2", "uefi-vars.fd"),
        ):
            self.config["disk"] = disk
            with (
                self.subTest(disk=disk),
                patch.object(vm, "runtime_dir", return_value=self.state),
            ):
                text = " ".join(vm.qemu_command(self.state, self.config))
                self.assertIn(
                    f"format=qcow2,discard=unmap,detect-zeroes=unmap,file={self.state / image}", text
                )
                self.assertIn(f"format=raw,file={self.state / variables}", text)
                other = "windows.qcow2" if disk == "overlay" else "run.qcow2"
                self.assertNotIn(other, text)

    def test_cold_start_of_a_provisioned_guest_begins_at_the_reset_point(self):
        self.guest_files()
        self.config.update(install_started=True, provisioned=True)
        calls = []

        def run(argv, **kwargs):
            calls.append([str(x) for x in argv])
            if argv[:2] == ["qemu-img", "create"]:
                Path(argv[-1]).write_bytes(b"empty overlay")

        with (
            patch.object(vm, "running", return_value=None),
            patch.object(vm, "runtime_dir", return_value=self.state),
            patch.object(vm, "run", side_effect=run),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            vm.up(self.state, self.config)
        create, launch = calls
        self.assertEqual(
            create,
            [
                "qemu-img",
                "create",
                "-q",
                "-f",
                "qcow2",
                "-F",
                "qcow2",
                "-b",
                "windows.qcow2",
                str(self.state / "run.qcow2"),
            ],
        )
        self.assertEqual(self.read("run.qcow2"), b"empty overlay")
        self.assertEqual(self.read("run-vars.fd"), b"reset vars")
        self.assertEqual(self.read("windows.qcow2"), b"reset point")
        self.assertIn(f"file={self.state / 'run.qcow2'}", " ".join(launch))
        self.assertEqual(vm.load_config(self.state)["disk"], "overlay")

    def test_installation_and_provisioning_write_the_reset_point_itself(self):
        self.guest_files(overlay=False)
        self.config["install_started"] = True
        with (
            patch.object(vm, "running", return_value=None),
            patch.object(vm, "runtime_dir", return_value=self.state),
            patch.object(vm, "run") as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            vm.up(self.state, self.config)
        run.assert_called_once()
        self.assertIn(
            f"file={self.state / 'windows.qcow2'}", " ".join(run.call_args.args[0])
        )
        self.assertFalse((self.state / "run.qcow2").exists())
        self.assertEqual(vm.load_config(self.state)["disk"], "base")

    def test_shutdown_discards_the_boot_and_keeps_the_reset_point(self):
        self.guest_files()
        self.config["disk"] = "overlay"
        with (
            patch.object(vm, "running", side_effect=[{"running": True}, None]),
            patch.object(vm, "ssh") as ssh,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            vm.down(self.state, 10, self.config)
        self.assertEqual(ssh.call_count, 1)
        self.assertIsNone(self.read("run.qcow2"))
        self.assertIsNone(self.read("run-vars.fd"))
        self.assertEqual(self.read("windows.qcow2"), b"reset point")
        self.assertEqual(self.read("uefi-vars.fd"), b"reset vars")
        self.assertIn("changes are discarded", stdout.getvalue())

    def test_stopped_guest_has_a_leftover_boot_discarded(self):
        # QEMU killed or the host restarted: no down ran for that boot.
        self.guest_files()
        with (
            patch.object(vm, "running", return_value=None),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            vm.down(self.state, 10, self.config)
        self.assertIsNone(self.read("run.qcow2"))
        self.assertEqual(self.read("windows.qcow2"), b"reset point")
        with (
            patch.object(vm, "running", return_value=None),
            self.assertRaisesRegex(RuntimeError, "nothing to save"),
        ):
            vm.down(self.state, 10, self.config, keep=True)

    def test_save_retrims_before_shutdown_then_flattens_the_boot(self):
        self.guest_files()
        self.config["disk"] = "overlay"
        calls = []

        def run(argv, **kwargs):
            calls.append([str(x) for x in argv])
            self.assertEqual(self.read("windows.qcow2"), b"reset point")
            Path(argv[-1]).write_bytes(b"flattened")

        with (
            patch.object(vm, "running", side_effect=[{"running": True}, None]),
            patch.object(vm, "ssh") as ssh,
            patch.object(vm, "run", side_effect=run),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            vm.down(self.state, 10, self.config, keep=True)
        retrim, shutdown = (call.args[1] for call in ssh.call_args_list)
        self.assertIn("Optimize-Volume -DriveLetter C -ReTrim", retrim)
        self.assertIn("shutdown.exe", shutdown)
        self.assertEqual(
            calls,
            [
                [
                    "qemu-img",
                    "convert",
                    "-O",
                    "qcow2",
                    str(self.state / "run.qcow2"),
                    str(self.state / "windows.qcow2.new"),
                ]
            ],
        )
        self.assertEqual(self.read("windows.qcow2"), b"flattened")
        self.assertEqual(self.read("uefi-vars.fd"), b"last vars")
        for name in (
            "run.qcow2",
            "run-vars.fd",
            "windows.qcow2.new",
            "uefi-vars.fd.new",
        ):
            self.assertIsNone(self.read(name), name)
        self.assertIn("new reset point", stdout.getvalue())

    def test_saving_a_guest_on_its_base_disk_compacts_it_in_place(self):
        # A guest still running from provisioning, or started before reset
        # points existed, has no overlay: its base is flattened instead.
        self.guest_files(overlay=False)

        def run(argv, **kwargs):
            Path(argv[-1]).write_bytes(b"compacted")

        with (
            patch.object(vm, "running", side_effect=[{"running": True}, None]),
            patch.object(vm, "ssh"),
            patch.object(vm, "run", side_effect=run) as convert,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            vm.down(self.state, 10, {}, keep=True)
        self.assertEqual(convert.call_args.args[0][4], self.state / "windows.qcow2")
        self.assertEqual(self.read("windows.qcow2"), b"compacted")
        self.assertEqual(self.read("uefi-vars.fd"), b"reset vars")

    def test_failed_retrim_saves_nothing_and_leaves_the_guest_running(self):
        self.guest_files()
        self.config["disk"] = "overlay"
        with (
            patch.object(vm, "running", return_value={"running": True}),
            patch.object(
                vm, "ssh", side_effect=subprocess.CalledProcessError(1, "ssh")
            ) as ssh,
            patch.object(vm, "qmp") as qmp,
            patch.object(vm, "run") as run,
            self.assertRaisesRegex(RuntimeError, "retrim.*left running"),
        ):
            vm.down(self.state, 10, self.config, keep=True)
        ssh.assert_called_once()
        qmp.assert_not_called()
        run.assert_not_called()
        self.assertEqual(self.read("run.qcow2"), b"last boot")
        self.assertEqual(self.read("windows.qcow2"), b"reset point")

    def test_failed_flatten_keeps_the_reset_point_and_the_boot(self):
        self.guest_files()
        self.config["disk"] = "overlay"

        def run(argv, **kwargs):
            Path(argv[-1]).write_bytes(b"partial")
            raise subprocess.CalledProcessError(1, "qemu-img")

        with (
            patch.object(vm, "running", side_effect=[{"running": True}, None]),
            patch.object(vm, "ssh"),
            patch.object(vm, "run", side_effect=run),
            self.assertRaisesRegex(RuntimeError, "run.qcow2 only until the next up"),
        ):
            vm.down(self.state, 10, self.config, keep=True)
        self.assertEqual(self.read("windows.qcow2"), b"reset point")
        self.assertEqual(self.read("uefi-vars.fd"), b"reset vars")
        self.assertEqual(self.read("run.qcow2"), b"last boot")
        self.assertIsNone(self.read("windows.qcow2.new"))

    def test_shutdown_timeout_discards_nothing(self):
        self.guest_files()
        self.config["disk"] = "overlay"
        with (
            patch.object(vm, "running", return_value={"running": True}),
            patch.object(vm, "ssh"),
            patch.object(vm.time, "monotonic", side_effect=[0, 2]),
            self.assertRaises(TimeoutError),
        ):
            vm.down(self.state, 1, self.config)
        self.assertEqual(self.read("run.qcow2"), b"last boot")

    def test_configuration_and_argument_validation(self):
        with self.assertRaisesRegex(RuntimeError, "prepare first"):
            vm.load_config(self.state)
        vm.write_json(self.state / "vm.json", self.config)
        self.assertEqual(vm.load_config(self.state), self.config)
        vm.write_json(self.state / "vm.json", {"version": 100})
        with self.assertRaisesRegex(RuntimeError, "Unsupported"):
            vm.load_config(self.state)
        self.assertEqual(vm.positive("2"), 2)
        with self.assertRaises(argparse.ArgumentTypeError):
            vm.positive("0")
        self.assertEqual(
            vm.parse_args(["exec", "--", "echo", "a b"]).command, ["--", "echo", "a b"]
        )
        self.assertFalse(vm.parse_args(["down"]).save)
        self.assertTrue(vm.parse_args(["down", "--save"]).save)

    def test_missing_tool_fails_with_prerequisite(self):
        with (
            patch.object(vm.shutil, "which", return_value=None),
            self.assertRaisesRegex(RuntimeError, "Missing qemu.*prerequisites"),
        ):
            vm.tool("qemu")

    def test_prepare_requires_terms_and_supported_host(self):
        args = vm.parse_args(["prepare"])
        with self.assertRaisesRegex(RuntimeError, "evaluation terms"):
            vm.prepare(self.state, args)
        args.accept_evaluation_terms = True
        for system, machine in (("Darwin", "x86_64"), ("Linux", "riscv64")):
            with (
                self.subTest(system=system, machine=machine),
                patch.object(vm.platform, "system", return_value=system),
                patch.object(vm.platform, "machine", return_value=machine),
                self.assertRaisesRegex(RuntimeError, "Unsupported host"),
            ):
                vm.prepare(self.state, args)
        for machine in ("aarch64", "x86_64"):
            with (
                self.subTest(machine=machine),
                patch.object(vm.platform, "system", return_value="Linux"),
                patch.object(vm.platform, "machine", return_value=machine),
                patch.object(vm.os, "access", return_value=False),
                self.assertRaisesRegex(RuntimeError, "/dev/kvm"),
            ):
                vm.prepare(self.state, args)
        with (
            patch.object(vm.platform, "system", return_value="Darwin"),
            patch.object(vm.platform, "machine", return_value="arm64"),
            patch.object(
                vm.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, stdout="0\n"),
            ),
            self.assertRaisesRegex(RuntimeError, "Hypervisor.framework"),
        ):
            vm.prepare(self.state, args)
        self.assertFalse((self.state / "vm.json").exists())

    def test_each_supported_host_selects_its_accelerator(self):
        hv_support = subprocess.CompletedProcess([], 0, stdout="1\n")
        for system, machine, expected in (
            ("Linux", "aarch64", "kvm"),
            ("Linux", "arm64", "kvm"),
            ("Darwin", "arm64", "hvf"),
            ("Linux", "x86_64", "kvm"),
        ):
            with (
                self.subTest(system=system, machine=machine),
                patch.object(vm.platform, "system", return_value=system),
                patch.object(vm.platform, "machine", return_value=machine),
                patch.object(vm.os, "access", return_value=True),
                patch.object(vm.subprocess, "run", return_value=hv_support) as run,
            ):
                self.assertEqual(vm.accelerator(), expected)
            if expected == "hvf":
                self.assertEqual(
                    run.call_args.args[0], ["sysctl", "-n", "kern.hv_support"]
                )

    def test_qemu_uses_hvf_with_emulated_gicv3(self):
        # gic-version=host is refused without KVM (QEMU 10.2.2, Apple M3 Pro).
        self.config["accelerator"] = "hvf"
        with patch.object(vm, "runtime_dir", return_value=self.state):
            cmd = vm.qemu_command(self.state, self.config)
        self.assertIn("virt,accel=hvf,gic-version=3", cmd)
        self.assertNotIn("kvm", " ".join(cmd))
        self.assertEqual(cmd[cmd.index("-cpu") + 1], "host")

    def test_guest_architecture_follows_the_host(self):
        # Never an emulated guest: ARM64 on x86_64 would run under TCG.
        for system, machine, arch in (
            ("Linux", "aarch64", "arm64"),
            ("Darwin", "arm64", "arm64"),
            ("Linux", "x86_64", "x64"),
        ):
            with (
                self.subTest(system=system, machine=machine),
                patch.object(vm.platform, "system", return_value=system),
                patch.object(vm.platform, "machine", return_value=machine),
            ):
                self.assertEqual(vm.host_guest()[0], arch)
                self.assertEqual(vm.default_state(), vm.STATE_ROOT / arch)
        # State written before x64 support has no arch: it is ARM64, and an
        # ARM64 host's default state stays where it always was.
        self.assertEqual(vm.guest_arch(self.config), "arm64")
        self.assertEqual(vm.DEFAULT_STATE, vm.STATE_ROOT / "arm64")

    def test_x64_guest_runs_on_q35_with_hyper_v_enlightenments(self):
        self.config.update(arch="x64", accelerator="kvm", install_started=True)
        with patch.object(vm, "runtime_dir", return_value=self.state):
            cmd = vm.qemu_command(self.state, self.config, install=True)
        self.assertEqual(cmd[0], "qemu-system-x86_64")
        self.assertIn("q35,accel=kvm", cmd)
        self.assertEqual(cmd[cmd.index("-cpu") + 1], "host,hv-passthrough")
        self.assertNotIn("ramfb", cmd)
        self.assertNotIn("gic-version", " ".join(cmd))
        self.assertIn("windows11-iot-x64-eval.iso", " ".join(cmd))
        self.assertNotIn("arm64", " ".join(cmd))
        # The ARM64 guest's command line is unchanged.
        self.config["arch"] = "arm64"
        with patch.object(vm, "runtime_dir", return_value=self.state):
            cmd = vm.qemu_command(self.state, self.config, install=True)
        self.assertEqual(cmd[0], "qemu-system-aarch64")
        self.assertIn("ramfb", cmd)
        self.assertIn("windows11-iot-arm64-eval.iso", " ".join(cmd))

    def test_x64_boot_does_not_add_an_implicit_cdrom(self):
        self.config.update(arch="x64", accelerator="kvm")
        with patch.object(vm, "runtime_dir", return_value=self.state):
            cmd = vm.qemu_command(self.state, self.config)
        self.assertIn("-nodefaults", cmd)

    def test_x86_64_launch_skips_the_arm64_memory_policy_launcher(self):
        with patch.object(vm.platform, "system", return_value="Linux"):
            self.assertEqual(
                vm.qemu_launch_command(["qemu", "-daemonize"], "x64"),
                ["qemu", "-daemonize"],
            )

    def test_x64_firmware_is_ovmf(self):
        prefix = self.state / "qemu"
        (prefix / "bin").mkdir(parents=True)
        (prefix / "share/qemu").mkdir(parents=True)
        (prefix / "bin/qemu-system-x86_64").touch()
        args = vm.parse_args(["prepare"])
        with (
            patch.object(vm, "tool", return_value=str(prefix / "bin/qemu-system-x86_64")),
            patch.object(vm, "SYSTEM_FIRMWARE_X64", (self.state / "none.fd",) * 2),
        ):
            with self.assertRaisesRegex(RuntimeError, "x64 UEFI.*edk2-x86_64-code.fd"):
                vm.firmware(args, "x64")
            for name in ("edk2-x86_64-code.fd", "edk2-i386-vars.fd"):
                (prefix / "share/qemu" / name).write_bytes(name.encode())
            self.assertEqual(
                vm.firmware(args, "x64"),
                (
                    prefix / "share/qemu/edk2-x86_64-code.fd",
                    prefix / "share/qemu/edk2-i386-vars.fd",
                ),
            )
            system = (self.state / "OVMF_CODE_4M.fd", self.state / "OVMF_VARS_4M.fd")
            for path in system:
                path.write_bytes(b"debian")
            with patch.object(vm, "SYSTEM_FIRMWARE_X64", system):
                self.assertEqual(vm.firmware(args, "x64"), system)

    def test_x64_seed_takes_the_amd64_network_driver(self):
        def run(argv, **kwargs):
            if "-x" in argv:
                root = Path(argv[argv.index("-C") + 1]) / "NetKVM"
                for name, body in (("w11/ARM64", b"arm64"), ("w11/amd64", b"x64")):
                    (root / name).mkdir(parents=True)
                    (root / name / "netkvm.inf").write_bytes(body)

        (self.state / "seed").mkdir()
        with patch.object(vm, "run", side_effect=run):
            vm.seed_media(self.state, self.state / "virtio-win.iso", "x64")
        self.assertEqual((self.state / "seed/drivers/netkvm.inf").read_bytes(), b"x64")

    def test_x64_boot_recovery_types_the_x64_loader(self):
        self.config.update(arch="x64", install_started=True)
        with patch.object(vm, "qmp") as qmp, patch.object(vm.time, "sleep"):
            vm.boot_installer(self.state, self.config)
        typed = [
            c.args[2]["command-line"].split()[1]
            for c in qmp.call_args_list
            if c.args[1] == "human-monitor-command"
        ]
        codes = {":": "shift-semicolon", "\\": "backslash", ".": "dot", "\n": "ret"}
        self.assertEqual(
            typed, [codes.get(c, c) for c in "fs0:\\efi\\boot\\bootx64.efi\n"]
        )

    def test_firmware_override_must_name_both_files(self):
        code = self.state / "code.fd"
        code.write_bytes(b"code")
        args = vm.parse_args(["prepare", "--firmware-code", str(code)])
        with self.assertRaisesRegex(RuntimeError, "both --firmware-code"):
            vm.firmware(args)
        args.firmware_vars = str(self.state / "missing.fd")
        with self.assertRaisesRegex(RuntimeError, "missing.fd"):
            vm.firmware(args)

    def test_firmware_is_found_beside_the_qemu_installation(self):
        prefix = self.state / "Cellar/qemu/10.2.2"
        (prefix / "bin").mkdir(parents=True)
        (prefix / "share/qemu").mkdir(parents=True)
        binary = prefix / "bin/qemu-system-aarch64"
        binary.touch()
        link = self.state / "bin-qemu"
        link.symlink_to(binary)
        args = vm.parse_args(["prepare"])
        with (
            patch.object(vm, "tool", return_value=str(link)),
            patch.object(vm, "SYSTEM_FIRMWARE", (self.state / "none.fd",) * 2),
        ):
            with self.assertRaisesRegex(RuntimeError, "edk2-aarch64-code.fd"):
                vm.firmware(args)
            # QEMU's bundled aarch64 build uses the shared ARM vars template.
            for name in ("edk2-aarch64-code.fd", "edk2-arm-vars.fd"):
                (prefix / "share/qemu" / name).write_bytes(name.encode())
            self.assertEqual(
                vm.firmware(args),
                (
                    prefix / "share/qemu/edk2-aarch64-code.fd",
                    prefix / "share/qemu/edk2-arm-vars.fd",
                ),
            )
            system = (self.state / "AAVMF_CODE.fd", self.state / "AAVMF_VARS.fd")
            for path in system:
                path.write_bytes(b"debian")
            with patch.object(vm, "SYSTEM_FIRMWARE", system):
                self.assertEqual(vm.firmware(args), system)

    def test_seed_media_use_one_archiver_on_every_host(self):
        calls = []

        def run(argv, **kwargs):
            calls.append([str(x) for x in argv])
            if "-x" in argv:
                # The pinned VirtIO ISO shares extents between identical
                # drivers; libarchive lists w11/ARM64's files as hard links
                # to NetKVM/2k25/..., so the whole tree must be extracted.
                root = Path(argv[argv.index("-C") + 1]) / "NetKVM"
                for name, body in (("w11/ARM64", b"arm64"), ("2k25/amd64", b"x64")):
                    (root / name).mkdir(parents=True)
                    (root / name / "netkvm.inf").write_bytes(body)
                    (root / name / "netkvm.inf").chmod(0o555)
                    (root / name).chmod(0o555)

        (self.state / "seed").mkdir()
        (self.state / "seed/bootstrap.ps1").touch()
        with patch.object(vm, "run", side_effect=run):
            vm.seed_media(self.state, self.state / "virtio-win.iso")
        extract, create = calls
        self.assertEqual(
            extract[:4], ["bsdtar", "-x", "-f", str(self.state / "virtio-win.iso")]
        )
        self.assertEqual(extract[-1], "NetKVM")
        self.assertNotIn("--strip-components", extract)
        drivers = self.state / "seed/drivers"
        self.assertEqual(os.listdir(drivers), ["netkvm.inf"])
        self.assertEqual((drivers / "netkvm.inf").read_bytes(), b"arm64")
        self.assertEqual(
            sorted(os.listdir(self.state / "seed")), ["bootstrap.ps1", "drivers"]
        )
        self.assertEqual(
            [p.name for p in self.state.iterdir() if p.name.startswith("virtio")], []
        )
        self.assertEqual(create[0], "bsdtar")
        self.assertIn("iso9660", create)
        self.assertIn("iso9660:volume-id=FSWTH_SEED", create)
        self.assertEqual(create[create.index("-f") + 1], str(self.state / "seed.iso"))
        self.assertEqual(create[-2:], ["bootstrap.ps1", "drivers"])
        with (
            patch.object(vm, "run"),
            self.assertRaisesRegex(RuntimeError, "NetKVM driver was not extracted"),
        ):
            shutil.rmtree(drivers)
            vm.seed_media(self.state, self.state / "virtio-win.iso")

    def test_long_operations_keep_a_mac_awake_until_they_exit(self):
        # Idle sleep froze the guest mid-smoke and under both failed ACPI
        # shutdowns (pmset log, battery, sleep=1; macOS validation 2026-10-10).
        self.config["provisioned"] = True
        vm.write_json(self.state / "vm.json", self.config)
        for system, action, expected in (
            ("Darwin", ["exec", "--", "true"], True),
            ("Darwin", ["status"], False),
            ("Linux", ["exec", "--", "true"], False),
        ):
            with (
                self.subTest(system=system, action=action[0]),
                patch.object(vm.platform, "system", return_value=system),
                patch.object(vm, "running", return_value={"running": True}),
                patch.object(vm.subprocess, "call", return_value=0),
                patch.object(vm.subprocess, "Popen") as popen,
            ):
                vm.main(["--state", str(self.state), *action])
            if expected:
                popen.assert_called_once()
                self.assertEqual(
                    popen.call_args.args[0],
                    ["caffeinate", "-i", "-w", str(os.getpid())],
                )
                # Released and reaped when the command ends, not left behind.
                popen.return_value.terminate.assert_called_once()
                popen.return_value.wait.assert_called_once()
            else:
                popen.assert_not_called()

    def test_a_share_adds_shared_guest_memory_and_a_virtio_fs_device(self):
        with patch.object(vm, "runtime_dir", return_value=self.state):
            plain = vm.qemu_command(self.state, self.config)
            shared = vm.qemu_command(self.state, self.config, share=True)
        self.assertNotIn("vhost-user-fs-pci", " ".join(plain))
        self.assertNotIn("memory-backend", " ".join(plain))
        machine = shared[shared.index("-machine") + 1]
        self.assertTrue(machine.endswith(",memory-backend=mem"), machine)
        # vhost-user maps guest RAM into virtiofsd; macOS has no memfd, so
        # POSIX shared memory serves both hosts.
        self.assertIn("memory-backend-shm,id=mem,size=4096M,share=on", shared)
        self.assertIn(f"socket,id=vfs,path={self.state / 'vfs.sock'}", shared)
        self.assertIn("vhost-user-fs-pci,queue-size=1024,chardev=vfs,tag=fswth", shared)

    def test_up_with_a_share_starts_virtiofsd_before_qemu(self):
        share = self.state / "images"
        share.mkdir()
        self.config["install_started"] = True
        order = []

        def daemon(argv, **kwargs):
            order.append("virtiofsd")
            (self.state / "vfs.sock").touch()
            return MagicMock(pid=4242, poll=MagicMock(return_value=None))

        with (
            patch.object(vm, "running", return_value=None),
            patch.object(vm, "runtime_dir", return_value=self.state),
            patch.object(vm.subprocess, "Popen", side_effect=daemon) as popen,
            patch.object(
                vm, "run", side_effect=lambda *a, **k: order.append("qemu")
            ) as run,
        ):
            vm.up(self.state, self.config, share=share, virtiofsd="/opt/virtiofsd")
            self.assertEqual(vm.current_share(self.state), str(share))
        self.assertEqual(order, ["virtiofsd", "qemu"])
        self.assertEqual(
            [str(x) for x in popen.call_args.args[0]],
            [
                "/opt/virtiofsd",
                "--shared-dir",
                str(share),
                "--socket-path",
                str(self.state / "vfs.sock"),
                "--sandbox",
                "none",
                "--cache",
                "never",
            ],
        )
        self.assertIn(
            "vhost-user-fs-pci,queue-size=1024,chardev=vfs,tag=fswth",
            run.call_args.args[0],
        )

    def test_a_running_vm_is_reused_only_with_the_same_share(self):
        share = self.state / "images"
        share.mkdir()
        with (
            patch.object(vm, "running", return_value={"running": True}),
            patch.object(vm, "runtime_dir", return_value=self.state),
            patch.object(vm, "run") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "down first"):
                vm.up(self.state, self.config, share=share)
            vm.write_json(self.state / "share.json", {"dir": str(share)})
            vm.up(self.state, self.config, share=share)
            with self.assertRaisesRegex(RuntimeError, "down first"):
                vm.up(self.state, self.config)
        run.assert_not_called()

    def test_a_share_without_virtiofsd_or_a_directory_is_refused(self):
        self.config["install_started"] = True
        with (
            patch.object(vm, "running", return_value=None),
            patch.object(vm, "runtime_dir", return_value=self.state),
            patch.object(vm.shutil, "which", return_value=None),
            patch.object(vm, "VIRTIOFSD_PATHS", ()),
            patch.object(vm, "run") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "Missing virtiofsd"):
                vm.up(self.state, self.config, share=self.state)
            with self.assertRaisesRegex(RuntimeError, "not a directory"):
                vm.up(
                    self.state, self.config, share=self.state / "absent", virtiofsd="/v"
                )
        run.assert_not_called()

    def test_virtiofsd_is_stopped_when_it_or_qemu_fails_to_start(self):
        self.config["install_started"] = True
        daemon = MagicMock(pid=4242, poll=MagicMock(return_value=1))
        with (
            patch.object(vm, "running", return_value=None),
            patch.object(vm, "runtime_dir", return_value=self.state),
            patch.object(vm.subprocess, "Popen", return_value=daemon),
            patch.object(vm, "run") as run,
            self.assertRaisesRegex(RuntimeError, "virtiofsd.log"),
        ):
            vm.up(self.state, self.config, share=self.state, virtiofsd="/v")
        run.assert_not_called()
        daemon.terminate.assert_called_once()

        def listening(argv, **kwargs):
            (self.state / "vfs.sock").touch()
            return daemon

        daemon = MagicMock(pid=4242, poll=MagicMock(return_value=None))
        with (
            patch.object(vm, "running", return_value=None),
            patch.object(vm, "runtime_dir", return_value=self.state),
            patch.object(vm.subprocess, "Popen", side_effect=listening),
            patch.object(
                vm, "run", side_effect=subprocess.CalledProcessError(1, "qemu")
            ),
            self.assertRaisesRegex(RuntimeError, "QEMU launch failed"),
        ):
            vm.up(self.state, self.config, share=self.state, virtiofsd="/v")
        daemon.terminate.assert_called_once()
        self.assertIsNone(vm.current_share(self.state))

    def test_down_stops_only_its_own_virtiofsd(self):
        (self.state / "virtiofsd.pid").write_text("4242")
        vm.write_json(self.state / "share.json", {"dir": "/srv/images"})
        for name, killed in (("virtiofsd", True), ("bash", False)):
            with (
                self.subTest(name=name),
                patch.object(vm, "runtime_dir", return_value=self.state),
                patch.object(vm, "process_name", return_value=name),
                patch.object(vm.os, "kill") as kill,
            ):
                vm.stop_virtiofsd(self.state)
            if killed:
                kill.assert_called_once_with(4242, vm.signal.SIGTERM)
            else:
                kill.assert_not_called()
        self.assertIsNone(vm.current_share(self.state))
        self.assertFalse((self.state / "virtiofsd.pid").exists())

    def test_share_driver_copies_virtio_fs_from_the_pinned_iso(self):
        self.config["provisioned"] = True
        calls = []

        def run(argv, **kwargs):
            calls.append([str(x) for x in argv])
            if "-x" in argv:
                arm64 = Path(argv[argv.index("-C") + 1]) / "viofs/w11/ARM64"
                arm64.mkdir(parents=True)
                for name in ("viofs.inf", "viofs.sys", "virtiofs.exe"):
                    (arm64 / name).write_bytes(name.encode())

        with (
            patch.object(vm, "run", side_effect=run),
            patch.object(vm, "ssh") as ssh,
        ):
            vm.share_driver(self.state, self.config)
        extract, copy = calls
        self.assertEqual(extract[-1], "viofs/w11/ARM64")
        self.assertEqual(copy[-1], "fswth-local:C:/fswth-bootstrap/viofs/")
        self.assertEqual(
            sorted(Path(x).name for x in copy[1:-1]),
            ["share-driver.ps1", "viofs.inf", "viofs.sys", "virtiofs.exe"],
        )
        self.assertIn("share-driver.ps1", ssh.call_args.args[1])
        with (
            patch.object(vm, "run"),
            self.assertRaisesRegex(RuntimeError, "virtio-fs driver was not extracted"),
        ):
            vm.share_driver(self.state, self.config)

    def test_old_python_is_refused_by_name(self):
        with (
            patch.object(vm.sys, "version_info", (3, 9, 6)),
            self.assertRaisesRegex(RuntimeError, "Python 3.11"),
        ):
            vm.main(["status"])

    def test_prepare_creates_private_seed_and_persistent_configuration(self):
        args = vm.parse_args(["prepare", "--accept-evaluation-terms"])
        fw = self.state / "firmware"
        fw.write_bytes(b"firmware")
        args.firmware_code = args.firmware_vars = str(fw)

        def fetch(media, manifest):
            media.mkdir()
            for name in manifest:
                (media / name).write_bytes(b"fixture")

        def run(argv, **kwargs):
            if argv[0] == "ssh-keygen":
                (self.state / "ssh-key").write_text("test private key")
                (self.state / "ssh-key.pub").write_text("test public key")
            if argv[0] == "bsdtar" and "-x" in argv:
                (self.state / "seed/drivers/netkvm.inf").touch()

        with (
            patch.object(vm.platform, "system", return_value="Linux"),
            patch.object(vm.platform, "machine", return_value="aarch64"),
            patch.object(vm.os, "access", return_value=True),
            patch.object(vm, "tool", side_effect=lambda name: name),
            patch.object(vm, "fetch", side_effect=fetch),
            patch.object(vm, "run", side_effect=run),
        ):
            vm.prepare(self.state, args)
            with self.assertRaisesRegex(RuntimeError, "already prepared"):
                vm.prepare(self.state, args)
        config = vm.load_config(self.state)
        self.assertFalse(config["install_started"])
        self.assertFalse(config["provisioned"])
        self.assertEqual(config["disk_gib"], 128)
        self.assertEqual(config["accelerator"], "kvm")
        self.assertEqual(config["arch"], "arm64")
        self.assertEqual(
            config["firmware"],
            {
                "code": str(fw),
                "code_sha256": hashlib.sha256(b"firmware").hexdigest(),
                "vars": str(fw),
                "vars_sha256": hashlib.sha256(b"firmware").hexdigest(),
            },
        )
        self.assertEqual((self.state / "ssh-key").stat().st_mode & 0o777, 0o600)
        answer = (self.state / "seed/Autounattend.xml").read_text()
        self.assertIn(
            (self.state / "local-account-password").read_text().strip(), answer
        )
        self.assertNotIn("private key", answer)

    def test_qmp_ignores_events_and_matches_response_ids(self):
        with (
            patch.object(vm.socket, "socket") as socket,
            patch.object(vm, "runtime_dir", return_value=self.state),
        ):
            stream = socket.return_value.__enter__.return_value.makefile.return_value.__enter__.return_value
            stream.readline.side_effect = [
                b'{"QMP":{}}\n',
                b'{"return":{},"id":1}\n',
                b'{"event":"RESUME"}\n',
                b'{"return":{"running":true},"id":2}\n',
            ]
            self.assertEqual(vm.qmp(self.state, "query-status"), {"running": True})
            self.assertEqual(
                json.loads(stream.write.call_args.args[0])["execute"], "query-status"
            )

    def test_qmp_errors_are_not_stopped_status(self):
        for response in (b'{"error":{"desc":"broken"},"id":1}\n', b""):
            with (
                self.subTest(response=response),
                patch.object(vm.socket, "socket") as socket,
                patch.object(vm, "runtime_dir", return_value=self.state),
            ):
                stream = socket.return_value.__enter__.return_value.makefile.return_value.__enter__.return_value
                stream.readline.side_effect = [b'{"QMP":{}}\n', response]
                with self.assertRaises(RuntimeError):
                    vm.qmp(self.state, "query-status")
        with patch.object(vm, "qmp", side_effect=ConnectionRefusedError):
            self.assertIsNone(vm.running(self.state))
        with (
            patch.object(vm, "qmp", side_effect=TimeoutError),
            self.assertRaises(TimeoutError),
        ):
            vm.running(self.state)

    def test_boot_recovery_is_only_for_initial_install(self):
        with self.assertRaisesRegex(RuntimeError, "first installation"):
            vm.boot_installer(self.state, self.config)
        self.config["install_started"] = True
        with patch.object(vm, "qmp") as qmp, patch.object(vm.time, "sleep"):
            vm.boot_installer(self.state, self.config)
        qmp.assert_any_call(
            self.state,
            "human-monitor-command",
            {"command-line": "sendkey shift-semicolon 20"},
        )
        self.assertEqual(
            sum(call.args[1] == "send-key" for call in qmp.call_args_list), 8
        )

    def test_main_exec_preserves_command_exit_status_and_transport(self):
        self.config["provisioned"] = True
        vm.write_json(self.state / "vm.json", self.config)
        with (
            patch.object(vm, "running", return_value={"running": True}),
            patch.object(vm.subprocess, "call", return_value=23) as call,
        ):
            result = vm.main(["--state", str(self.state), "exec", "--", "echo", "a b"])
        self.assertEqual(result, 23)
        self.assertEqual(call.call_args.args[0], ["echo", "a b"])
        self.assertTrue(
            call.call_args.kwargs["env"]["PATH"].startswith(str(self.state / "bin"))
        )

    def test_ready_probe_allows_measured_cold_powershell_startup(self):
        # Fresh Windows on Pi took 23.201s preparing PowerShell modules.
        # A 15s per-probe cap kept killing a healthy, initializing shell.
        with patch.object(
            vm,
            "ssh",
            return_value=subprocess.CompletedProcess([], 0, stdout=b"FSWTH_READY"),
        ) as ssh:
            vm.wait_ready(self.state, 300)
        self.assertGreaterEqual(ssh.call_args.kwargs["timeout"], 24)
        self.assertLessEqual(ssh.call_args.kwargs["timeout"], 300)

    def test_main_rejects_missing_command_and_unprovisioned_guest(self):
        vm.write_json(self.state / "vm.json", self.config)
        for command, error in (
            ([], "needs a command"),
            (["echo"], "running and provisioned"),
        ):
            with self.assertRaisesRegex(RuntimeError, error):
                vm.main(["--state", str(self.state), "exec", "--", *command])
        with self.assertRaisesRegex(RuntimeError, "State path"):
            vm.main(["--state", "/tmp/bad,dir", "status"])

    def test_a_shared_cold_boot_uses_the_reset_overlay(self):
        self.config.update(install_started=True, provisioned=True)
        (self.state / vm.BASE_VARS).write_bytes(b"reset variables")
        share = self.state / "images"
        share.mkdir()
        order = []

        def daemon(*args, **kwargs):
            order.append("virtiofsd")
            (self.state / "vfs.sock").touch()
            return MagicMock(pid=4242, poll=MagicMock(return_value=None))

        def run(command, **kwargs):
            order.append("reset" if command[0] == "qemu-img" else "qemu")

        with (
            patch.object(vm, "running", return_value=None),
            patch.object(vm, "runtime_dir", return_value=self.state),
            patch.object(vm.subprocess, "Popen", side_effect=daemon),
            patch.object(vm, "run", side_effect=run) as launch,
        ):
            vm.up(self.state, self.config, share=share, virtiofsd="/virtiofsd")
            self.assertEqual(vm.current_share(self.state), str(share))
        self.assertEqual(order, ["reset", "virtiofsd", "qemu"])
        command = launch.call_args.args[0]
        self.assertIn(
            f"if=none,id=system,format=qcow2,discard=unmap,detect-zeroes=unmap,file={self.state / vm.RUN_DISK}",
            command,
        )
        self.assertIn(f"if=pflash,format=raw,file={self.state / vm.RUN_VARS}", command)
        self.assertEqual((self.state / vm.RUN_VARS).read_bytes(), b"reset variables")

    def test_saving_a_shared_boot_stops_its_daemon_before_saving(self):
        self.config["disk"] = "overlay"
        for name in (vm.RUN_DISK, vm.RUN_VARS):
            (self.state / name).write_bytes(b"this boot")
        (self.state / "virtiofsd.pid").write_text("4242")
        vm.write_json(self.state / "share.json", {"dir": "/images"})
        order = []

        def save(state, config):
            order.append("save")
            self.assertFalse((state / "virtiofsd.pid").exists())
            self.assertIsNone(vm.current_share(state))
            self.assertEqual((state / vm.RUN_DISK).read_bytes(), b"this boot")

        with (
            patch.object(vm, "running", side_effect=[{"running": True}, None]),
            patch.object(vm, "runtime_dir", return_value=self.state),
            patch.object(vm, "ssh"),
            patch.object(vm, "process_name", return_value="virtiofsd"),
            patch.object(vm.os, "kill", side_effect=lambda *args: order.append("stop")),
            patch.object(vm, "save", side_effect=save),
        ):
            vm.down(self.state, 30, self.config, keep=True)
        self.assertEqual(order, ["stop", "save"])
        self.assertFalse((self.state / vm.RUN_DISK).exists())
        self.assertFalse((self.state / vm.RUN_VARS).exists())


class RunnerTools(unittest.TestCase):
    """runner-tools, publish-base and the one-job launcher's inputs."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="fswth-tools-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "x64"
        self.state.mkdir()
        self.config = {
            "version": 1, "arch": "x64", "cpus": 4, "memory_mib": 4096, "ssh_port": 22260,
            "accelerator": "kvm", "install_started": True, "provisioned": True,
            "disk": "overlay",
        }
        vm.write_json(self.state / "vm.json", self.config)
        for name in (vm.BASE_DISK, vm.BASE_VARS, "uefi-code.fd", "ssh-key"):
            (self.state / name).write_bytes(name.encode())
            (self.state / name).chmod(0o600)

    def test_every_pinned_tool_and_the_runner_are_hashed(self):
        toolchain, runner_zip, media = vm.runner_tools_manifest("x64")
        self.assertRegex(toolchain, r"^\d+\.\d+\.\d+$")
        self.assertIn(runner_zip, media)
        for name in ("Git-", "PowerShell-", "vs_BuildTools.exe", "rustup-init-", "jq-"):
            self.assertTrue(any(key.startswith(name) for key in media), name)
        for spec in media.values():
            self.assertRegex(spec["sha256"], r"^[0-9a-f]{64}$")
            self.assertGreater(spec["bytes"], 0)
            self.assertTrue(spec["url"].startswith("https://"))
        with self.assertRaisesRegex(RuntimeError, "arm64"):
            vm.runner_tools_manifest("arm64")

    def test_the_installer_puts_jq_on_the_machine_path_and_runs_it(self):
        """GitHub's hosted Windows images have jq, so workflows call it bare."""
        script = (vm.RUNNER_PAYLOAD / "tools.ps1").read_text()
        for line in (
            "Get-ChildItem 'jq-*-windows-amd64.exe'",
            "Add-MachinePath 'C:\\Program Files\\jq'",
            "& 'C:\\Program Files\\jq\\jq.exe' --version",
        ):
            self.assertTrue(line in script, f"tools.ps1 lacks: {line}")

    def test_the_installer_stops_defender_sending_samples_to_microsoft(self):
        """Cloud protection uploads what it scans: our scripts, our builds.

        MAPSReporting 0 turns cloud reporting off, SubmitSamplesConsent 2
        never sends samples. Both hold under tamper protection on the
        Windows 11 IoT Enterprise LTSC 2024 guest.
        """
        script = (vm.RUNNER_PAYLOAD / "tools.ps1").read_text()
        self.assertIn("Set-MpPreference -MAPSReporting 0 -SubmitSamplesConsent 2", script)

    def test_runner_tools_installs_in_the_guest_then_saves_the_reset_point(self):
        steps = []
        with (
            patch.object(vm, "fetch", side_effect=lambda media, manifest: steps.append("fetch")),
            patch.object(vm, "balloon_driver", return_value=self.state / "balloon"),
            patch.object(vm, "running", return_value=None),
            patch.object(vm, "up", side_effect=lambda state, config: steps.append("up")),
            patch.object(vm, "wait_ready", side_effect=lambda state, t: steps.append("wait")),
            patch.object(vm, "ssh", side_effect=lambda state, command, **k: steps.append(
                "install" if "tools.ps1" in command else "ssh")),
            patch.object(vm, "run", side_effect=lambda argv, **k: steps.append("scp")),
            patch.object(vm, "down", side_effect=lambda state, t, config, keep: steps.append(
                f"down keep={keep}")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            vm.runner_tools(self.state, dict(self.config))
        self.assertEqual(
            steps, ["fetch", "up", "wait", "ssh", "scp", "scp", "install", "ssh", "down keep=True"]
        )
        config = vm.load_config(self.state)
        self.assertIn("runner_tools", config)
        self.assertTrue(config["balloon"], "the balloon device is part of the base from then on")

    def test_a_ballooned_guest_has_the_device_the_controller_drives(self):
        with patch.object(vm, "runtime_dir", return_value=self.root):
            plain = " ".join(vm.qemu_command(self.state, dict(self.config)))
            ballooned = " ".join(vm.qemu_command(self.state, dict(self.config, balloon=True)))
        self.assertNotIn("virtio-balloon", plain)
        self.assertIn("virtio-balloon-pci,id=balloon0,deflate-on-oom=on", ballooned)

    def test_runner_tools_refuses_an_instance(self):
        with self.assertRaisesRegex(RuntimeError, "Shared-base"):
            vm.runner_tools(self.state, dict(self.config, base_state="/elsewhere"))

    def test_publish_base_copies_a_readable_base_and_moves_current(self):
        target = self.root / "published"
        old_umask = os.umask(0o077)
        self.addCleanup(os.umask, old_umask)
        with (
            patch.object(vm, "running", return_value=None),
            patch.object(vm.time, "strftime", side_effect=["20261130T000000Z", "20261130T010000Z"]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            vm.publish_base(self.state, dict(self.config, runner_tools={"rust": "1.95.0"}), target)
            first = (target / "current").resolve()
            vm.publish_base(self.state, self.config, target)
        self.assertEqual(first.name, "20261130T000000Z")
        self.assertEqual((target / "current").resolve().name, "20261130T010000Z")
        self.assertTrue(first.is_dir())
        current = target / "current"
        for name in (vm.BASE_DISK, vm.BASE_VARS, "uefi-code.fd", "ssh-key", "vm.json"):
            self.assertEqual((current / name).stat().st_mode & 0o777, 0o644, name)
        published = json.loads((first / "vm.json").read_text())
        self.assertEqual(published["runner_tools"], {"rust": "1.95.0"})
        self.assertNotIn("media", published)
        self.assertEqual([p.name for p in target.iterdir() if p.name.startswith(".")], [])
        self.assertEqual(target.stat().st_mode & 0o777, 0o755)

    def test_publish_base_needs_the_base_stopped(self):
        with (
            patch.object(vm, "running", return_value={"running": True}),
            self.assertRaisesRegex(RuntimeError, "stopped"),
        ):
            vm.publish_base(self.state, self.config, self.root / "published")


launcher_spec = importlib.util.spec_from_file_location(
    "github_runner_once", Path(__file__).resolve().parents[1] / "scripts/github-runner-once.py"
)
launcher = importlib.util.module_from_spec(launcher_spec)
launcher_spec.loader.exec_module(launcher)


class OneJobLauncher(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="fswth-launcher-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "base"
        self.state.mkdir()
        (self.state / "vm.json").write_text(json.dumps({"arch": "x64"}))
        self.hooks = self.root / "hooks"
        self.hooks.mkdir()
        (self.hooks / "job-started.sh").write_text("#!/bin/bash\n")

    def launch(self, env, *extra):
        seen = {}

        def call(command):
            program = Path(command[command.index("--program") + 1])
            seen["job"] = json.loads((program / "job.json").read_text())
            seen["hooks"] = sorted(p.name for p in (program / "hooks").iterdir()) \
                if (program / "hooks").exists() else None
            seen["echo"] = "--echo" in command
            return 0

        status = subprocess.CompletedProcess([], 0, stdout=json.dumps({"state": str(self.state)}))
        with (
            patch.dict(os.environ, env, clear=False),
            patch.object(launcher.subprocess, "run", return_value=status),
            patch.object(launcher.subprocess, "call", side_effect=call),
            patch.object(launcher, "dns_search", return_value=["ns.svc.cluster.local", "svc.cluster.local"]),
            patch.object(launcher.sys, "stdin", io.StringIO("")),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            code = launcher.main(["--results", str(self.root / "results"), *extra])
        return code, seen, out.getvalue()

    def test_arc_jit_config_hooks_env_and_dns_reach_the_guest(self):
        code, seen, out = self.launch(
            {"ACTIONS_RUNNER_INPUT_JITCONFIG": "jit-from-arc",
             "FSWTH_GUEST_ENV": json.dumps({"RUNNER_GATE_URL": "http://gate.ns.svc:8080"})},
            "--hooks", str(self.hooks), "--env-json", "FSWTH_GUEST_ENV", "--print-console",
        )
        self.assertEqual(code, 0)
        self.assertEqual(seen["job"]["jitconfig"], "jit-from-arc")
        self.assertEqual(seen["job"]["env"], {"RUNNER_GATE_URL": "http://gate.ns.svc:8080"})
        self.assertEqual(seen["job"]["hook"], "job-started.sh")
        self.assertEqual(seen["job"]["dns_search"], ["ns.svc.cluster.local", "svc.cluster.local"])
        self.assertEqual(seen["hooks"], ["job-started.sh"])
        self.assertNotIn("ACTIONS_RUNNER_INPUT_JITCONFIG", os.environ)
        self.assertTrue(seen["echo"], "--print-console streams the runner's output")

    def test_a_configured_compile_cache_reaches_the_job(self):
        code, seen, _ = self.launch(
            {"ACTIONS_RUNNER_INPUT_JITCONFIG": "jit",
             "SCCACHE_BUCKET": "fswth-sccache", "SCCACHE_ENDPOINT": "http://garage:3900",
             "AWS_ACCESS_KEY_ID": "GKkey", "AWS_SECRET_ACCESS_KEY": "s3cr3t",
             "FSWTH_GUEST_ENV": json.dumps({"SCCACHE_REGION": "garage"})},
            "--env-json", "FSWTH_GUEST_ENV",
        )
        self.assertEqual(code, 0)
        self.assertEqual(seen["job"]["env"], {
            "SCCACHE_BUCKET": "fswth-sccache", "SCCACHE_ENDPOINT": "http://garage:3900",
            "AWS_ACCESS_KEY_ID": "GKkey", "AWS_SECRET_ACCESS_KEY": "s3cr3t",
            "SCCACHE_REGION": "garage",
        })

    def test_an_s3_key_without_a_cache_bucket_stays_with_the_launcher(self):
        self.assertEqual(
            launcher.cache_env({"AWS_ACCESS_KEY_ID": "GKkey", "AWS_SECRET_ACCESS_KEY": "s3cr3t"}),
            {},
        )

    def test_without_a_jit_config_it_refuses(self):
        with self.assertRaisesRegex(RuntimeError, "JIT configuration"):
            self.launch({})

    def test_dns_search_reads_the_last_search_line(self):
        resolv = self.root / "resolv.conf"
        resolv.write_text("nameserver 10.43.0.10\nsearch a.svc.cluster.local svc.cluster.local\noptions ndots:5\n")
        self.assertEqual(launcher.dns_search(resolv), ["a.svc.cluster.local", "svc.cluster.local"])
        self.assertEqual(launcher.dns_search(self.root / "missing"), [])


prune_spec = importlib.util.spec_from_file_location(
    "sccache_prune", Path(__file__).resolve().parents[1] / "scripts/sccache-prune.py"
)
pruner = importlib.util.module_from_spec(prune_spec)
prune_spec.loader.exec_module(pruner)


class SccachePrune(unittest.TestCase):
    """Objects written before the cutoff go; newer ones stay."""

    S3 = {"bucket": "fswth-sccache", "endpoint": "http://garage:3900", "region": "garage",
          "key": "GKkey", "secret": "s3cr3t"}

    def page(self, items, token=None):
        rows = "".join(
            f"<Contents><Key>{k}</Key><Size>{n}</Size><LastModified>{t}</LastModified></Contents>"
            for k, n, t in items
        )
        more = f"<IsTruncated>true</IsTruncated><NextContinuationToken>{token}</NextContinuationToken>" \
            if token else "<IsTruncated>false</IsTruncated>"
        return (f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                f"{rows}{more}</ListBucketResult>").encode()

    def run_prune(self, dry_run=False):
        pages = [
            self.page([("a/old", 1 << 20, "2026-11-01T00:00:00.000Z")], token="t1"),
            self.page([("b/new", 2 << 20, "2026-11-29T00:00:00.000Z")]),
        ]
        calls = []

        def request(s3, method, path, query=""):
            calls.append((method, path, query))
            return pages.pop(0) if method == "GET" else b""

        now = pruner.datetime.datetime(2026, 11, 30, tzinfo=pruner.datetime.timezone.utc)
        with patch.object(pruner, "request", side_effect=request), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            removed = pruner.prune(self.S3, 14, dry_run, now=now)
        return removed, calls, out.getvalue()

    def test_only_objects_written_before_the_cutoff_are_deleted(self):
        removed, calls, out = self.run_prune()
        self.assertEqual(removed, 1)
        self.assertEqual([c for c in calls if c[0] == "DELETE"], [("DELETE", "/a/old", "")])
        self.assertIn("continuation-token=t1", calls[1][2])
        self.assertIn("deleted 1 objects (1 MiB)", out)

    def test_a_dry_run_deletes_nothing(self):
        removed, calls, out = self.run_prune(dry_run=True)
        self.assertEqual(removed, 1)
        self.assertFalse([c for c in calls if c[0] == "DELETE"])
        self.assertIn("would delete", out)

    def test_settings_take_the_endpoint_from_either_name(self):
        env = {"SCCACHE_BUCKET": "b", "AWS_ENDPOINT_URL": "http://h:1/", "AWS_ACCESS_KEY_ID": "k",
               "AWS_SECRET_ACCESS_KEY": "s"}
        self.assertEqual(pruner.settings(env)["endpoint"], "http://h:1")
        self.assertEqual(pruner.settings(env)["region"], "garage")
        with self.assertRaisesRegex(RuntimeError, "SCCACHE_BUCKET"):
            pruner.settings({})


class MediaCache(unittest.TestCase):
    """fetch: local folder, then the shared S3 cache, then the source."""

    DATA = b"pinned media"

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="fswth-cache-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.media = self.root / "media"
        self.env = self.root / "fswth-media.env"
        self.env.write_text(
            "# written by homelab-server\n"
            "AWS_ACCESS_KEY_ID=GKkey\n"
            "AWS_SECRET_ACCESS_KEY=s3cr3t\n"
            "AWS_ENDPOINT_URL=http://10.43.0.9:3900/\n"
            "AWS_REGION=garage\n"
        )
        self.spec = {
            "bytes": len(self.DATA),
            "sha256": hashlib.sha256(self.DATA).hexdigest(),
            "url": "https://example.invalid/image.iso",
        }
        self.calls = []
        for name, value in (
            ("tool", lambda name: name),
            ("os.environ", None),
        ):
            if name == "os.environ":
                patcher = patch.dict(os.environ, {"FSWTH_MEDIA_CACHE": str(self.env)})
            else:
                patcher = patch.object(vm, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fetch(self, cache=None, source=None, upload=None):
        def run(argv, **kwargs):
            argv = [str(arg) for arg in argv]
            url = argv[-1]
            if url.startswith("http://10.43.0.9"):
                self.assertNotIn("s3cr3t", " ".join(argv))
                self.assertIn(b'user = "GKkey:s3cr3t"', kwargs["input"])
                self.assertIn(b'aws-sigv4 = "aws:amz:garage:s3"', kwargs["input"])
                self.assertEqual(
                    url, f"http://10.43.0.9:3900/fswth-media/{self.spec['sha256']}/image.iso"
                )
                if "--upload-file" in argv:
                    self.calls.append("upload")
                    self.uploaded = Path(argv[argv.index("--upload-file") + 1]).read_bytes()
                    if upload:
                        upload()
                    return
                self.calls.append("cache")
                cache(Path(argv[argv.index("--output") + 1]))
                return
            self.calls.append("source")
            (source or (lambda part: part.write_bytes(self.DATA)))(
                Path(argv[argv.index("--output") + 1])
            )

        with (
            patch.object(vm, "run", side_effect=run),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            vm.fetch(self.media, {"image.iso": self.spec})
        self.out, self.err = out.getvalue(), err.getvalue()
        return (self.media / "image.iso").read_bytes()

    @staticmethod
    def http_error(status):
        def fail(part):
            raise subprocess.CalledProcessError(
                22, "curl", stderr=f"curl: (22) The requested URL returned error: {status}".encode()
            )
        return fail

    def test_a_cached_file_is_used_without_touching_the_source(self):
        self.assertEqual(self.fetch(cache=lambda part: part.write_bytes(self.DATA)), self.DATA)
        self.assertEqual(self.calls, ["cache"])
        self.assertIn("from the media cache", self.out)

    def test_a_miss_downloads_from_the_source_and_fills_the_cache(self):
        self.assertEqual(self.fetch(cache=self.http_error(404)), self.DATA)
        self.assertEqual(self.calls, ["cache", "source", "upload"])
        self.assertEqual(self.uploaded, self.DATA)
        self.assertEqual(self.err, "")

    def test_a_bad_cached_copy_is_refused_and_replaced_from_the_source(self):
        self.assertEqual(self.fetch(cache=lambda part: part.write_bytes(b"tampered!!!!")), self.DATA)
        self.assertEqual(self.calls, ["cache", "source", "upload"])
        self.assertIn("fails its pinned hash", self.err)

    def test_an_unreachable_cache_is_reported_and_the_source_used(self):
        self.assertEqual(self.fetch(cache=self.http_error(403)), self.DATA)
        self.assertEqual(self.calls, ["cache", "source", "upload"])
        self.assertIn("unavailable", self.err)

    def test_a_failed_upload_does_not_fail_the_download(self):
        def refuse():
            raise subprocess.CalledProcessError(22, "curl", stderr=b"403")

        self.assertEqual(self.fetch(cache=self.http_error(404), upload=refuse), self.DATA)
        self.assertIn("Could not store", self.err)

    def test_a_bad_source_download_is_never_cached(self):
        with self.assertRaisesRegex(RuntimeError, "Download hash"):
            self.fetch(cache=self.http_error(404), source=lambda part: part.write_bytes(b"bad"))
        self.assertEqual(self.calls, ["cache", "source"])

    def test_without_an_env_file_or_with_off_there_is_no_cache(self):
        for setting in ("off", str(self.root / "missing.env")):
            self.calls = []
            shutil.rmtree(self.media, ignore_errors=True)
            with patch.dict(os.environ, {"FSWTH_MEDIA_CACHE": setting}):
                self.fetch()
            self.assertEqual(self.calls, ["source"])

    def test_an_incomplete_env_file_is_an_error(self):
        self.env.write_text("AWS_ACCESS_KEY_ID=GKkey\n")
        with self.assertRaisesRegex(RuntimeError, "AWS_SECRET_ACCESS_KEY"):
            vm.media_cache()


class BalloonTarget(unittest.TestCase):
    """The controller keeps a guest at its working set plus a margin."""

    def target(self, actual, available):
        return vm.balloon_target(actual, available, total=4096, floor=1024, margin=768)

    def test_a_freshly_booted_guest_gives_back_what_it_does_not_use(self):
        # Measured: 4096 MiB guest, 3071 MiB available after boot.
        self.assertEqual(self.target(4096, 3071), 1025 + 768)

    def test_a_guest_running_short_grows_at_once_up_to_its_size(self):
        self.assertEqual(self.target(1793, 200), 1593 + 1536)
        self.assertEqual(self.target(3800, 100), 4096)

    def test_inside_the_band_nothing_changes(self):
        for available in (384, 768, 1536):
            self.assertIsNone(self.target(2000, available))

    def test_never_below_the_floor(self):
        self.assertEqual(self.target(2000, 1900), 1024)

    def test_a_run_logs_one_line_about_the_balloon(self):
        summary = {"samples": 60, "min_mib": 1793, "max_mib": 4096, "resizes": 3, "skipped": 0,
                   "error": None}
        self.assertEqual(
            vm.balloon_line(summary, 4096),
            "60 samples, guest held 1793-4096 of 4096 MiB, 3 resizes",
        )
        silent = dict(summary, samples=0, min_mib=None, max_mib=None, resizes=0)
        self.assertIn("never reported", vm.balloon_line(silent, 4096))
        failed = dict(summary, error="ConnectionResetError: gone")
        self.assertIn("ConnectionResetError", vm.balloon_line(failed, 4096))


class BalloonControllerErrors(unittest.TestCase):
    """A busy host's QMP timeout skips one sample; it does not end the controller."""

    def controller(self, replies, ticks=20):
        def qmp(state, command, arguments=None):
            reply = replies.pop(0) if replies else {}
            if isinstance(reply, BaseException):
                raise reply
            return reply

        balloon = vm.BalloonController(Path("/nonexistent"), 4096, interval=0)
        ticks = iter([False] * ticks + [True])
        balloon.stop = MagicMock(wait=lambda timeout: next(ticks))
        with patch.object(vm, "qmp", side_effect=qmp):
            balloon.run()
        return balloon

    def test_one_timeout_is_skipped_and_sampling_goes_on(self):
        stats = {"stats": {"stat-available-memory": 3000 * vm.MIB}}
        replies = [{}, TimeoutError("timed out")] + [stats, {"actual": 4096 * vm.MIB}, {}] * 5
        # One tick fails, the next five sample, then the run ends.
        balloon = self.controller(replies, ticks=6)
        summary = balloon.summary()
        self.assertIsNone(summary["error"])
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["samples"], 5)
        self.assertIn("1 samples skipped", vm.balloon_line(summary, 4096))

    def test_a_monitor_that_keeps_failing_ends_the_controller(self):
        balloon = self.controller([TimeoutError("timed out")] * 20)
        summary = balloon.summary()
        self.assertEqual(summary["skipped"], vm.BalloonController.GIVE_UP_AFTER)
        self.assertIn("TimeoutError", vm.balloon_line(summary, 4096))


class PowerOff(unittest.TestCase):
    """A throwaway copy stops at once, without a Windows shutdown."""

    def test_qemu_quits_and_the_call_returns_once_it_is_gone(self):
        states = [{"status": "running"}, dict(vm.EXITING), None]
        calls = []
        with (
            patch.object(vm, "qmp", side_effect=lambda state, cmd, args=None: calls.append(cmd) or {}),
            patch.object(vm, "running", side_effect=lambda state: states.pop(0)),
            patch.object(vm, "stop_virtiofsd", side_effect=lambda state: calls.append("virtiofsd")),
            patch.object(vm.time, "sleep"),
        ):
            vm.power_off(Path("/nonexistent"))
        self.assertEqual(calls, ["quit", "virtiofsd"])
        self.assertEqual(states, [])

    def test_a_monitor_that_closes_as_qemu_exits_is_not_an_error(self):
        with (
            patch.object(vm, "qmp", side_effect=ConnectionResetError),
            patch.object(vm, "running", return_value=None),
            patch.object(vm, "stop_virtiofsd"),
        ):
            vm.power_off(Path("/nonexistent"))

    def test_a_qemu_that_will_not_quit_is_reported(self):
        with (
            patch.object(vm, "qmp", return_value={}),
            patch.object(vm, "running", return_value={"status": "running"}),
            patch.object(vm.time, "sleep"),
            patch.object(vm.time, "monotonic", side_effect=[0, 0, 100]),
        ):
            with self.assertRaises(TimeoutError):
                vm.power_off(Path("/nonexistent"))


class SharedBaseVM(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fswth-shared-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.base = self.root / "base"
        self.base.mkdir()
        self.config = {
            "version": 1,
            "cpus": 2,
            "memory_mib": 4096,
            "ssh_port": 22260,
            "accelerator": "hvf",
            "install_started": True,
            "provisioned": True,
            "disk": "overlay",
        }
        vm.write_json(self.base / "vm.json", self.config)
        for name in (vm.BASE_DISK, vm.BASE_VARS, "uefi-code.fd", "ssh-key"):
            (self.base / name).write_bytes(name.encode())
        self.original = {
            name: vm.sha256(self.base / name)
            for name in (vm.BASE_DISK, vm.BASE_VARS, "uefi-code.fd", "ssh-key", "vm.json")
        }

    def instance(self, name="one", port=22261, extra=()):
        state = self.root / name
        with (
            patch.object(vm, "tool", side_effect=lambda name: name),
            patch.object(vm, "running", return_value=None),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(
                vm.main([
                    "--state", str(state), "instance", "--base", str(self.base),
                    "--ssh-port", str(port), *extra,
                ]),
                0,
            )
        return state, vm.load_config(state)

    def assert_base_unchanged(self):
        self.assertEqual(
            self.original,
            {name: vm.sha256(self.base / name) for name in self.original},
        )

    def test_instances_have_private_disks_vars_ports_sockets_and_locks(self):
        first, first_config = self.instance()
        second, second_config = self.instance("two", 22262)
        for state, config, port in (
            (first, first_config, 22261), (second, second_config, 22262),
        ):
            self.assertEqual(config["base_state"], str(self.base))
            self.assertFalse((state / vm.BASE_DISK).exists())
            command = " ".join(vm.qemu_command(state, config))
            self.assertIn(f"file={state / vm.RUN_DISK}", command)
            self.assertIn(f"file={state / vm.RUN_VARS}", command)
            self.assertIn(f"readonly=on,file={self.base / 'uefi-code.fd'}", command)
            self.assertIn("backing.read-only=on", command)
            self.assertIn(f"127.0.0.1:{port}-:22", command)
            self.assertIn(f"Port {port}", (state / "ssh_config").read_text())
            self.assertTrue((state / "operation.lock").exists())
        self.assertNotEqual(vm.runtime_dir(first), vm.runtime_dir(second))
        with vm.exclusive(first), vm.exclusive(second):
            with self.assertRaisesRegex(RuntimeError, "Another lifecycle"):
                with vm.exclusive(first):
                    self.fail("the same instance was locked twice")
        self.assert_base_unchanged()

    def test_reset_backs_each_overlay_with_the_same_absolute_base(self):
        for name, port in (("one", 22261), ("two", 22262)):
            state, config = self.instance(name, port)
            with patch.object(vm, "run") as run:
                vm.reset(state)
            command = [str(value) for value in run.call_args.args[0]]
            self.assertEqual(command[command.index("-b") + 1], str(self.base / vm.BASE_DISK))
            self.assertEqual(command[-1], str(state / vm.RUN_DISK))
            self.assertEqual((state / vm.RUN_VARS).read_bytes(), vm.BASE_VARS.encode())
            self.assertTrue(config["provisioned"])
        self.assert_base_unchanged()

    def test_an_instance_can_size_its_guest_without_changing_the_base(self):
        state, config = self.instance(extra=("--cpus", "4", "--memory-mib", "3072"))
        command = vm.qemu_command(state, config)
        self.assertEqual(command[command.index("-smp") + 1], "4")
        self.assertEqual(command[command.index("-m") + 1], "3072")
        self.assert_base_unchanged()

    def test_an_instance_inherits_the_size_it_is_not_given(self):
        state, config = self.instance(extra=("--memory-mib", "3072"))
        command = vm.qemu_command(state, config)
        self.assertEqual(command[command.index("-smp") + 1], "2")
        self.assertEqual(command[command.index("-m") + 1], "3072")
        state, config = self.instance("two", 22262)
        command = vm.qemu_command(state, config)
        self.assertEqual(command[command.index("-m") + 1], "4096")

    def test_instance_refuses_every_base_writing_lifecycle_action(self):
        state, config = self.instance()
        for action in (["up", "--install"], ["provision"], ["down", "--save"], ["boot-installer"]):
            with (
                self.subTest(action=action),
                patch.object(vm, "run") as run,
                self.assertRaisesRegex(RuntimeError, "shared.base|Shared.base"),
            ):
                vm.main(["--state", str(state), *action])
            run.assert_not_called()
        self.assert_base_unchanged()

    def test_instance_requires_a_provisioned_base_and_a_different_port(self):
        self.config["provisioned"] = False
        vm.write_json(self.base / "vm.json", self.config)
        with self.assertRaisesRegex(RuntimeError, "provisioned"):
            self.instance()
        self.config["provisioned"] = True
        vm.write_json(self.base / "vm.json", self.config)
        with self.assertRaisesRegex(RuntimeError, "port"):
            self.instance(port=22260)
        with self.assertRaisesRegex(RuntimeError, "already prepared|base.*state"):
            self.instance(name="base")

    def test_stale_disk_mode_cannot_select_the_shared_base_for_writing(self):
        state, config = self.instance()
        config["disk"] = "base"
        command = " ".join(vm.qemu_command(state, config))
        self.assertIn(f"file={state / vm.RUN_DISK}", command)
        self.assertIn("backing.read-only=on", command)
        self.assertNotIn(f"file={self.base / vm.BASE_DISK}", command)
        self.assert_base_unchanged()

    def test_direct_save_and_provision_also_refuse_shared_bases(self):
        state, config = self.instance()
        for action in (vm.save, vm.provision, vm.boot_installer):
            with (
                self.subTest(action=action.__name__),
                patch.object(vm, "run") as run,
                self.assertRaisesRegex(RuntimeError, "Shared-base"),
            ):
                action(state, config)
            run.assert_not_called()
        self.assert_base_unchanged()

    def test_instance_never_overwrites_an_existing_target_file(self):
        state = self.root / "one"
        state.mkdir()
        marker = state / "ssh-key"
        marker.write_text("keep this key")
        with self.assertRaisesRegex(RuntimeError, "empty state"):
            self.instance()
        self.assertEqual(marker.read_text(), "keep this key")
        self.assert_base_unchanged()

    def test_instance_rejects_missing_base_files_before_copying_credentials(self):
        (self.base / "ssh-key").rename(self.base / "saved-key")
        with self.assertRaisesRegex(RuntimeError, "Shared-base file is missing"):
            self.instance()
        self.assertFalse((self.root / "one/ssh-key").exists())
        self.assertFalse((self.root / "one/vm.json").exists())

    def test_instance_cannot_chain_another_instance_as_its_base(self):
        state, config = self.instance()
        with self.assertRaisesRegex(RuntimeError, "original base"):
            vm.main([
                "--state", str(self.root / "nested"), "instance",
                "--base", str(state), "--ssh-port", "22263",
            ])
        self.assert_base_unchanged()


class RunOnce(unittest.TestCase):
    """`run`: one program in a throwaway copy of the provisioned base."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="fswth-run-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.base = self.root / "base"
        self.base.mkdir()
        vm.write_json(self.base / "vm.json", {
            "version": 1, "arch": "x64", "cpus": 4, "memory_mib": 4096,
            "ssh_port": 22260, "accelerator": "kvm", "install_started": True,
            "provisioned": True, "disk": "overlay",
        })
        for name in (vm.BASE_DISK, vm.BASE_VARS, "uefi-code.fd", "ssh-key"):
            (self.base / name).write_bytes(name.encode())
        self.program = self.root / "program"
        self.program.mkdir()
        (self.program / "test.ps1").write_text("'hello'\n")
        self.results = self.root / "results"
        self.calls = []
        for name, value in (
            ("STATE_ROOT", self.root / "root"),
            ("tool", lambda name: name),
            ("keep_awake", lambda action: contextlib.nullcontext()),
            ("up", lambda state, config: self.calls.append("up")),
            ("wait_ready", lambda state, timeout: self.calls.append("wait")),
            ("power_off", lambda state: self.calls.append("power_off")),
            ("running", lambda state: None),
        ):
            patcher = patch.object(vm, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def main(self, *extra, ssh_result=0, scp=None):
        def ssh(state, command, **kwargs):
            self.calls.append("ssh")
            if "FSWTH_RESULTS" not in command:
                return subprocess.CompletedProcess([], 0)
            self.calls.append("program")
            self.command = command
            if isinstance(ssh_result, BaseException):
                raise ssh_result
            kwargs["stdout"].write(b"program output\n")
            return subprocess.CompletedProcess([], ssh_result)

        def run(argv, **kwargs):
            argv = [str(arg) for arg in argv]
            self.calls.append("scp " + " ".join(argv[2:]))
            if scp is not None:
                scp(argv)

        with (
            patch.object(vm, "ssh", side_effect=ssh),
            patch.object(vm, "run", side_effect=run),
            contextlib.redirect_stdout(io.StringIO()) as self.stdout,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return vm.main([
                "--state", str(self.base), "run", "--program", str(self.program),
                "--entry", "test.ps1", "--results", str(self.results), *extra,
            ])

    def summary(self):
        return json.loads((self.results / "run.json").read_text())

    def test_run_boots_uploads_runs_collects_and_destroys_the_copy(self):
        self.assertEqual(self.main(), 0)
        steps = [call.split(" ")[0] for call in self.calls]
        self.assertEqual(
            steps, ["up", "wait", "ssh", "scp", "ssh", "program", "scp", "power_off"]
        )
        upload, collect = (c for c in self.calls if c.startswith("scp"))
        self.assertIn(f"{self.program} fswth-local:C:/fswth-run/program", upload)
        self.assertIn(f"fswth-local:C:/fswth-run/results {self.results / 'guest'}", collect)
        self.assertIn("& .\\test.ps1", self.command)
        self.assertEqual(
            (self.results / "console.log").read_bytes(), b"program output\n"
        )
        summary = self.summary()
        self.assertEqual(
            (summary["exit_code"], summary["collected"], summary["arch"]), (0, True, "x64")
        )
        self.assertEqual(list((self.root / "root/runs").iterdir()), [])
        self.assertEqual(vm.load_config(self.base)["ssh_port"], 22260)

    def test_echo_copies_the_output_to_stdout_and_the_console_log(self):
        def ssh(state, command, **kwargs):
            if "FSWTH_RESULTS" in command:
                os.write(kwargs["stdout"], b"live line\n")
            return subprocess.CompletedProcess([], 0)

        stdout = io.BytesIO()
        fake = MagicMock(buffer=stdout)
        with (
            patch.object(vm, "ssh", side_effect=ssh),
            patch.object(vm, "run"),
            patch.object(vm.sys, "stdout", fake),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(
                vm.main([
                    "--state", str(self.base), "run", "--program", str(self.program),
                    "--entry", "test.ps1", "--results", str(self.results), "--echo",
                ]),
                0,
            )
        self.assertEqual(stdout.getvalue(), b"live line\n")
        self.assertEqual((self.results / "console.log").read_bytes(), b"live line\n")

    def test_the_programs_exit_code_is_the_runs(self):
        self.assertEqual(self.main(ssh_result=3), 3)
        self.assertEqual(self.summary()["exit_code"], 3)
        self.assertIn("power_off", self.calls)

    def test_lost_ssh_prints_the_crash_record_before_the_copy_goes(self):
        def record(state, events, started, clock):
            self.assertTrue(state.is_dir())
            self.calls.append("record")
            return ["cause: Windows crashed"]

        with patch.object(vm, "crash_record", side_effect=record):
            self.assertEqual(self.main(ssh_result=255), 255)
        self.assertLess(self.calls.index("record"), self.calls.index("power_off"))
        self.assertIn("Crash record: cause: Windows crashed\n", self.stdout.getvalue())
        self.assertEqual(self.summary()["crash"], ["cause: Windows crashed"])
        self.assertEqual(self.summary()["exit_code"], 255)

    def test_a_failing_crash_record_keeps_the_exit_code(self):
        with patch.object(vm, "crash_record", side_effect=KeyError("x")):
            self.assertEqual(self.main(ssh_result=255), 255)
        self.assertIn("Crash record: failed: KeyError", self.stdout.getvalue())
        self.assertIn("power_off", self.calls)

    def test_an_unprintable_crash_record_keeps_the_exit_code(self):
        lines = ["cause: \u2603"]
        real = print

        def ascii_print(*args, **kwargs):
            "".join(map(str, args)).encode("ascii")
            real(*args, **kwargs)

        with (
            patch.object(vm, "crash_record", return_value=lines),
            patch.object(vm, "print", ascii_print, create=True),
        ):
            self.assertEqual(self.main(ssh_result=255), 255)
        self.assertIn("SSH ended with 255", self.stdout.getvalue())
        self.assertIn("UnicodeEncodeError", self.stdout.getvalue())
        self.assertIn("\u2603", self.summary()["crash"][0])

    def test_other_exits_look_for_no_crash(self):
        for code in (0, 1):
            with patch.object(vm, "crash_record") as record:
                self.assertEqual(self.main(ssh_result=code), code)
            record.assert_not_called()
            self.assertNotIn("Crash record", self.stdout.getvalue())
            shutil.rmtree(self.results)

    def test_a_timed_out_program_is_still_collected_and_shut_down(self):
        self.assertEqual(
            self.main("--timeout", "5", ssh_result=subprocess.TimeoutExpired("ssh", 5)),
            124,
        )
        self.assertTrue(self.summary()["timed_out"])
        self.assertTrue(self.summary()["collected"])
        self.assertEqual(self.calls[-1], "power_off")

    def test_a_failed_collection_is_reported_not_fatal(self):
        def scp(argv):
            if "results" in argv[-2]:
                raise subprocess.CalledProcessError(1, "scp")

        self.assertEqual(self.main(scp=scp), 0)
        self.assertFalse(self.summary()["collected"])
        self.assertEqual(self.calls[-1], "power_off")

    def test_a_guest_left_running_keeps_its_state_for_inspection(self):
        with patch.object(vm, "running", return_value={"running": True}):
            self.assertEqual(self.main(), 0)
        self.assertEqual(len(list((self.root / "root/runs").iterdir())), 1)

    def test_run_refuses_bad_entries_and_used_result_directories(self):
        for entry in ("missing.ps1", "../base/vm.json"):
            with self.assertRaisesRegex(RuntimeError, "--entry"):
                vm.main([
                    "--state", str(self.base), "run", "--program", str(self.program),
                    "--entry", entry, "--results", str(self.results),
                ])
        self.results.mkdir()
        (self.results / "old").write_text("x")
        with self.assertRaisesRegex(RuntimeError, "--results"):
            self.main()
        self.assertEqual(self.calls, [])


class CrashRecord(unittest.TestCase):
    """Lost SSH: what QEMU (a fake QMP server) and Windows (fake SSH) say."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="fswth-crash-")
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.now = [1000.0]
        clock = MagicMock(wraps=time)
        clock.monotonic.side_effect = lambda: self.now[0]
        clock.sleep.side_effect = lambda s: self.now.__setitem__(0, self.now[0] + s)
        for name, value in (("runtime_dir", lambda state, create=True: self.state),
                            ("time", clock)):
            patcher = patch.object(vm, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def event(self, name, seconds=5000, **data):
        return {"event": name, "data": data, "timestamp": {"seconds": seconds, "microseconds": 0}}

    def listen(self, sent, greeting=b'{"QMP": {}}\n'):
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(self.state / "events.sock"))
        server.listen()

        def serve():
            with server.accept()[0] as conn, conn.makefile("rwb", buffering=0) as stream:
                stream.write(greeting)
                if stream.readline():
                    stream.write(b'{"return": {}, "id": 1}\n')
                    for event in sent:
                        stream.write(json.dumps(event).encode() + b"\n")

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        events = vm.GuestEvents(self.state)
        self.addCleanup(events.close)
        events.start()
        events.join(timeout=5)
        return events

    def record(self, sent=(), answers=(), alive=True):
        """`answers`: each SSH attempt's reply, None for no reply; the last repeats."""
        events, replies = self.listen(sent), list(answers) or [None]
        self.tries = 0

        def ssh(state, command, **kwargs):
            self.tries += 1
            self.assertLessEqual(kwargs["timeout"], 60)
            reply = replies.pop(0) if len(replies) > 1 else replies[0]
            if reply is None:
                self.now[0] += min(5, kwargs["timeout"])
                raise subprocess.CalledProcessError(255, "ssh")
            return subprocess.CompletedProcess(
                [], 0, stdout=b"noise\r\nFSWTH_CRASH " + json.dumps(reply).encode() + b"\r\n")

        with (
            patch.object(vm, "ssh", side_effect=ssh),
            patch.object(vm, "running", return_value={"running": True} if alive else None),
        ):
            # The program began 600 s before SSH was lost, at host time 4000.
            return vm.crash_record(self.state, events, 4000, self.now[0] - 600)

    KERNEL_POWER = {"id": 41, "time": "18:11:20Z", "message": "The system has\r\nrebooted",
                    "data": ["209", "0x8", "0x2", "0x0", "0x1"]}
    RESET = {"guest": True, "reason": "guest-reset"}

    def test_a_crash_and_restart_names_the_bugcheck_and_the_dump(self):
        back = {"up": 12, "dump_type": 3, "events": [self.KERNEL_POWER], "dumps": [
            {"path": "C:\\Windows\\Minidump\\1.dmp", "bytes": 262144}]}
        lines = self.record([self.event("RESET", **self.RESET)], [None, None, back])
        self.assertEqual(
            lines[0], "cause: Windows crashed with bugcheck 0xD1 (DRIVER_IRQL_NOT_LESS_OR_EQUAL)")
        text = "\n".join(lines)
        self.assertIn("QEMU 01:23:20Z RESET", text)
        self.assertIn("guest-reset", text)
        self.assertIn("Windows event 41 at 18:11:20Z bugcheck 0xD1", text)
        self.assertIn("The system has rebooted", text)
        self.assertIn("1.dmp (262144 bytes, not copied)", text)
        self.assertNotIn("CrashDumpEnabled", text)
        self.assertEqual(self.tries, 3)

    def test_the_code_is_awaited_when_ssh_answers_before_windows_logs_it(self):
        logged = {"id": 1001, "time": "t", "data": [],
                  "message": "The bugcheck was: 0x00000024 (0x0000001904fb, 0x1)."}
        lines = self.record((), [{"up": 5, "events": []}, {"up": 11, "events": [logged]}])
        self.assertIn("0x24 (NTFS_FILE_SYSTEM)", lines[0])

    def test_event_41_without_a_code_is_not_called_a_crash_code(self):
        lines = self.record((), [{"up": 5, "events": [dict(self.KERNEL_POWER, data=["0"])]}])
        self.assertIn("recorded no bugcheck code", lines[0])

    def test_a_requested_restart_is_not_called_a_crash(self):
        asked = {"id": 1074, "time": "t", "message": "MoUsoCoreWorker.exe", "data": []}
        lines = self.record((), [{"up": 5, "events": [asked]}])
        self.assertIn("asked Windows to restart", lines[0])
        self.assertIn("MoUsoCoreWorker.exe", "\n".join(lines))

    def test_windows_that_kept_running_is_answered_at_once(self):
        lines = self.record((), [{"up": 900, "dump_type": 7, "events": []}])
        self.assertIn("Windows kept running", lines[0])
        self.assertIn("CrashDumpEnabled is 7", lines[-1])
        self.assertEqual(self.tries, 1)

    def test_silent_windows_is_waited_for_a_bounded_time(self):
        start = self.now[0]
        lines = self.record((), [None])
        self.assertIn("did not answer for 120 s and no restart", lines[0])
        self.assertLessEqual(self.now[0] - start, vm.CRASH_WAIT)

    def test_a_slow_qemu_and_hanging_ssh_stay_within_the_wait(self):
        # (10, 4): the deadline falls inside a QEMU check; the others, in SSH.
        for slow, hang in ((7, 60), (9, 60), (10, 60), (10, 4)):
            start, given = self.now[0], []

            def alive(state, timeout):
                self.now[0] += min(slow, timeout)
                return True

            def guest(state, seconds, timeout):
                self.assertGreater(timeout, 0)
                given.append(timeout)
                self.now[0] += min(hang, timeout)

            with (
                patch.object(vm, "qemu_alive", side_effect=alive),
                patch.object(vm, "guest_crash", side_effect=guest),
            ):
                vm.crash_record(self.state, MagicMock(error=None, since=lambda t: []),
                                4000, start - 600)
            self.assertLessEqual(self.now[0] - start, vm.CRASH_WAIT)
            self.assertLess(given[-1], 60)

    def test_a_monitor_that_never_answers_is_capped_and_counts_as_alive(self):
        release = threading.Event()
        self.addCleanup(release.set)
        with patch.object(vm, "running", side_effect=lambda state: release.wait(30)):
            start = time.monotonic()
            self.assertTrue(vm.qemu_alive(self.state, 0.05))
            self.assertLess(time.monotonic() - start, 10)

    def test_a_failing_monitor_counts_as_alive(self):
        with patch.object(vm, "running", side_effect=TimeoutError):
            self.assertTrue(vm.qemu_alive(self.state, 5))

    def test_a_hyper_v_panic_that_ends_qemu_still_gives_the_code(self):
        (self.state / "qemu.log").write_text("last words\n")
        lines = self.record([
            self.event("GUEST_PANICKED", action="poweroff", info={
                "type": "hyper-v", "arg1": 0x7A, "arg2": 1, "arg3": 2, "arg4": 3, "arg5": 4}),
            self.event("SHUTDOWN", guest=True, reason="guest-panic"),
        ], alive=False)
        self.assertIn("bugcheck 0x7A (KERNEL_DATA_INPAGE_ERROR)", lines[0])
        self.assertIn("qemu.log: last words", lines)
        self.assertEqual(self.tries, 0)

    def test_a_stopped_vm_names_who_stopped_it(self):
        lines = self.record(
            [self.event("SHUTDOWN", guest=False, reason="host-signal")], alive=False)
        self.assertIn("by the host (reason: host-signal)", lines[0])

    def test_a_killed_qemu_is_named(self):
        self.assertIn("crashed or was killed", self.record(alive=False)[0])

    def test_only_wanted_events_since_the_program_began_are_kept(self):
        events = self.listen([
            self.event("RESET", 3999), self.event("BALLOON_CHANGE", actual=1),
            self.event("RESET", 4000),
        ])
        self.assertEqual([e["timestamp"]["seconds"] for e in events.since(4000.9)], [4000])

    def test_without_an_event_monitor_the_run_goes_on(self):
        events = vm.GuestEvents(self.state)
        self.addCleanup(events.close)
        events.start()
        events.join(timeout=5)
        self.assertIn("FileNotFoundError", events.error)
        self.assertEqual(events.since(0), [])

    def test_only_a_run_gets_the_event_monitor(self):
        config = {"cpus": 2, "memory_mib": 4096, "ssh_port": 22260, "provisioned": True}
        self.assertNotIn("events.sock", " ".join(map(str, vm.qemu_command(self.state, config))))
        command = " ".join(map(str, vm.qemu_command(self.state, dict(config, events=True))))
        self.assertIn(f"-qmp unix:{self.state}/events.sock,server=on,wait=off", command)

    def test_the_guest_reads_the_log_and_never_copies_a_dump(self):
        for word in ("41,1001,1074,6008", "Minidump", "CrashDumpEnabled"):
            self.assertIn(word, vm.GUEST_CRASH)
        for script in ("finish.ps1", "github-runner/tools.ps1"):
            self.assertIn("CrashDumpEnabled -Value 3", (vm.RESOURCES / script).read_text())


class SharedBaseLiveCheck(unittest.TestCase):
    """The live proof reads a run's result where the harness writes it."""

    def setUp(self):
        live_spec = importlib.util.spec_from_file_location(
            "shared_base_live", Path(__file__).with_name("shared-base-live.py")
        )
        self.live = importlib.util.module_from_spec(live_spec)
        live_spec.loader.exec_module(self.live)
        self.temp = tempfile.TemporaryDirectory(prefix="fswth-live-check-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def runs(self, results):
        """Runs the proof's real check over a harness stand-in writing `results`."""

        class Harness:
            def __init__(self, command, env, stdout, stderr):
                # As run-matrix does: results.json is written, the matrix is not.
                if results is not None:
                    matrix = Path(env["CONSUMER_ROOT"]) / "test-diagnostics/matrix"
                    matrix.mkdir(parents=True)
                    (matrix / "results.json").write_text(json.dumps(results))

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        answer = MagicMock(stdout=json.dumps({
            "start_utc": "2026-11-03T11:00:00+00:00",
            "end_utc": "2026-11-03T11:00:10+00:00",
        }).encode())
        with (
            patch.object(self.live.subprocess, "Popen", Harness),
            patch.object(self.live.vm, "run"),
            patch.object(self.live.vm, "ssh", return_value=answer),
        ):
            return self.live.concurrent_runs(self.root / "state", self.root, "C:/fswth/proof")

    def test_a_run_the_harness_passed_counts_though_the_matrix_stays_pending(self):
        records = self.runs([{"name": "shared-vm-probe", "status": "passed"}])
        self.assertEqual(len(records), 3)
        self.assertEqual({record["overlap_seconds"] for record in records}, {10.0})

    def test_a_run_the_harness_failed_stops_the_proof(self):
        with self.assertRaisesRegex(AssertionError, "did not report passed"):
            self.runs([{"name": "shared-vm-probe", "status": "failed"}])

    def test_a_run_that_reported_nothing_stops_the_proof(self):
        with self.assertRaisesRegex(AssertionError, "did not report passed"):
            self.runs(None)


class SharedRunRegistry(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fswth-registry-")
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)

    def test_shutdown_waits_for_all_live_runs_and_prunes_dead_owners(self):
        first = vm.register_run(self.state, pid=os.getpid())
        dead = vm.register_run(self.state, pid=99999999)
        second = vm.register_run(self.state, pid=os.getpid())
        self.assertFalse(vm.request_shutdown(self.state))
        self.assertFalse(vm.deregister_run(self.state, first))
        self.assertTrue(vm.deregister_run(self.state, second))
        registry = json.loads((self.state / vm.RUN_REGISTRY).read_text())
        self.assertEqual(registry["runs"], [])
        self.assertFalse(registry["shutdown_requested"])

    def test_killing_one_checkout_run_leaves_the_other_registered(self):
        worker = r'''import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location("local_vm", sys.argv[1])
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)
state, ready = pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3])
run_id = vm.register_run(state)
ready.write_text(str(pathlib.Path.cwd()))
sys.stdin.readline()
print("SHUTDOWN" if vm.deregister_run(state, run_id) else "KEPT_RUNNING", flush=True)
'''
        checkouts = [self.state / "checkout-one", self.state / "checkout-two"]
        workers = []
        try:
            for index, checkout in enumerate(checkouts):
                checkout.mkdir()
                # Each consumer keeps its image and workdir under its own checkout.
                (checkout / "image.vhdx").write_bytes(f"disk-{index}".encode())
                ready = self.state / f"ready-{index}"
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        worker,
                        str(Path(__file__).resolve().parents[1] / "scripts/local-vm.py"),
                        str(self.state),
                        str(ready),
                    ],
                    cwd=checkout,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                )
                workers.append((process, ready, checkout))

            deadline = time.monotonic() + 5
            while not all(ready.exists() for _, ready, _ in workers):
                if time.monotonic() >= deadline:
                    self.fail("checkout runs did not register")
                time.sleep(0.01)

            self.assertEqual(
                {ready.read_text() for _, ready, _ in workers},
                {str(checkout.resolve()) for _, _, checkout in workers},
            )
            self.assertFalse(vm.request_shutdown(self.state))
            workers[0][0].kill()
            workers[0][0].wait(timeout=5)
            self.assertIsNone(workers[1][0].poll())

            workers[1][0].stdin.write("finish\n")
            workers[1][0].stdin.flush()
            self.assertEqual(workers[1][0].stdout.readline().strip(), "SHUTDOWN")
            workers[1][0].wait(timeout=5)
            registry = json.loads((self.state / vm.RUN_REGISTRY).read_text())
            self.assertEqual(registry["runs"], [])
            self.assertFalse(registry["shutdown_requested"])
        finally:
            for process, _, _ in workers:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
                # Unclosed pipes print ResourceWarnings into the output budget.
                process.stdin.close()
                process.stdout.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
