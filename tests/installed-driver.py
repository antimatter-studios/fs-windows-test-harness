#!/usr/bin/env python3
"""scripts/installed-driver.py's judgements, without a guest.

Each check that decides a verdict is shown both a good answer and the bad one
it exists to refuse. The guest half runs only against a real guest.
"""
import copy
import importlib.util
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("installed_driver", ROOT / "scripts/installed-driver.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

CONFIG = {"format": "zfs"}
WANT = {"files": {"a.txt": "11", "folder/b": "22"}, "folders": ["folder"], "serial": "5D0A-E107"}
GOT = {"files": {"a.txt": "11", "folder/b": "22"}, "folders": ["folder"], "format": "zfs", "serial": "5D0A-E107"}
UNINSTALL = r"HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
BEFORE = {"services": ["Spooler"], "paths": [r"C:\Program Files\Git"], "path": [r"C:\Windows"], "keys": {UNINSTALL + r"\Git": "Git"}}


class Volume(unittest.TestCase):
    def problems(self, **change):
        got = copy.deepcopy(GOT)
        got.update(change)
        return tool.volume_problems(got, WANT, CONFIG)

    def test_what_was_written_passes(self):
        self.assertEqual(self.problems(), [])
        self.assertEqual(self.problems(folders="folder"), [])

    def test_a_wrong_missing_or_extra_file_is_refused(self):
        self.assertTrue(self.problems(files={"a.txt": "99", "folder/b": "22"}))
        self.assertTrue(self.problems(files={"a.txt": "11"}))
        self.assertTrue(self.problems(files={**GOT["files"], "extra": "33"}))

    def test_a_missing_folder_format_or_serial_is_refused(self):
        self.assertTrue(self.problems(folders=[]))
        self.assertTrue(self.problems(format="NTFS"))
        self.assertTrue(self.problems(serial="0000-0000"))


class Leftovers(unittest.TestCase):
    def left(self, **change):
        after = copy.deepcopy(BEFORE)
        after.update(change)
        return tool.leftovers(BEFORE, after)

    def test_a_clean_uninstall_and_winfsp_pass(self):
        code = "{d9a1b8e2-0000-4000-8000-000000000001}"
        self.assertEqual(self.left(), [])
        self.assertEqual(self.left(
            services=["Spooler", "WinFsp.Launcher"],
            paths=[*BEFORE["paths"], r"C:\Program Files (x86)\WinFsp", rf"C:\ProgramData\Package Cache\{code}v2.1"],
            keys={**BEFORE["keys"], rf"{UNINSTALL}\{code}": "WinFsp 2025"}), [])

    def test_each_kind_of_leftover_is_refused(self):
        self.assertTrue(self.left(services=["Spooler", "ZfsWatcher"]))
        self.assertTrue(self.left(paths=[*BEFORE["paths"], r"C:\Program Files\zfs-win-driver"]))
        self.assertTrue(self.left(path=[r"C:\Windows", r"C:\Program Files\zfs-win-driver"]))
        self.assertTrue(self.left(keys={**BEFORE["keys"], rf"{UNINSTALL}\{{1}}": "zfs-win-driver"}))

    def test_taking_something_else_along_is_refused(self):
        self.assertTrue(self.left(services=[]))
        self.assertTrue(self.left(path=[]))


class Images(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.work)

    def test_the_tree_on_disk_is_the_recorded_one(self):
        want = tool.make_tree(self.work, 1)
        found = {str(p.relative_to(self.work)): tool.sha256(p) for p in self.work.rglob("*") if p.is_file()}
        self.assertEqual(found, want["files"])
        self.assertIn("empty folder", want["folders"])

    def test_the_image_is_partition_one_of_the_disk(self):
        image, disk = self.work / "image", self.work / "disk"
        image.write_bytes(b"first sector".ljust(512, b"\1") + b"\2" * 512 * 63)
        tool.make_disk(image, disk)
        data = disk.read_bytes()
        self.assertEqual(data[512:520], b"EFI PART")
        self.assertEqual(data[2048 * 512:2048 * 512 + 512 * 64], image.read_bytes())

    def test_a_config_with_a_missing_or_unknown_key_is_refused(self):
        path = self.work / "c.toml"
        path.write_text('name = "zfs"\nsurprise = 1\n')
        with self.assertRaises(SystemExit):
            tool.load(path)
        path.write_text('name="z"\nexe="z"\nservice="z"\nmenu="z"\nformat="z"\nimage_mib=1\nmkfs=["mkfs", "{image}"]\n')
        with self.assertRaises(SystemExit):
            tool.load(path)


class Wrapper(unittest.TestCase):
    def test_a_setup_that_is_not_the_released_one_never_reaches_a_guest(self):
        with tempfile.TemporaryDirectory() as work:
            work = Path(work)
            (work / "Setup.exe").write_bytes(b"other bytes")
            (work / "c.toml").write_text('name="z"\nexe="z"\nservice="z"\nmenu="z"\nformat="z"\nimage_mib=1\nmkfs=["m", "{uuid}", "{image}", "{tree}"]\n')
            done = subprocess.run(["python3", ROOT / "scripts/installed-driver.py", "--base", work / "none", "--setup", work / "Setup.exe",
                                   "--sha256", "00" * 32, "--config", work / "c.toml", "--results", work / "r"], capture_output=True, text=True)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("the release says", done.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
