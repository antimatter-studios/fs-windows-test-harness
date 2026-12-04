#!/usr/bin/env python3
"""Exercise release tag updates against an isolated Git remote."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/update-latest-tag.py"


class LatestTag(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "work"
        self.origin = Path(temp.name) / "origin.git"
        self.git("init", "--quiet", str(self.repo), cwd=temp.name)
        self.git("init", "--bare", "--quiet", str(self.origin))
        self.git("config", "user.name", "Tag Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("remote", "add", "origin", str(self.origin))

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", *args], cwd=cwd or self.repo, stderr=subprocess.STDOUT, text=True
        ).strip()

    def release(self, tag):
        self.git("commit", "--quiet", "--allow-empty", "-m", tag)
        self.git("tag", "-a", tag, "-m", tag)
        self.git("push", "origin", f"refs/tags/{tag}")
        return self.git("rev-parse", "HEAD")

    def latest(self):
        return self.git("rev-parse", "refs/tags/latest^{commit}", cwd=self.origin)

    def update(self, *args, status=0):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.assertEqual(result.returncode, status, result.stdout)
        return result.stdout

    def test_creates_latest_at_the_release_commit(self):
        commit = self.release("v4.7.0")
        self.update("v4.7.0")
        self.assertEqual(self.latest(), commit)

    def test_newer_minor_moves_latest(self):
        self.release("v4.6.0")
        self.update("v4.6.0")
        commit = self.release("v4.7.0")
        self.update("v4.7.0")
        self.assertEqual(self.latest(), commit)

    def test_recreates_latest_when_workflow_permission_blocks_update(self):
        old = self.release("v4.6.0")
        self.update("v4.6.0")
        workflows = self.repo / ".github/workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("name: Changed CI\n")
        self.git("add", ".github")
        self.git("commit", "-m", "change CI")
        commit = self.release("v4.7.0")
        hook = self.origin / "hooks/pre-receive"
        hook.write_text(
            "#!/bin/sh\n"
            "while read -r old new ref; do\n"
            "  case $old:$new in 0000000000000000000000000000000000000000:*|"
            "*:0000000000000000000000000000000000000000) continue ;; esac\n"
            "  if [ \"$ref\" = refs/tags/latest ]; then\n"
            "    echo 'refusing to update workflow without `workflows` permission' >&2\n"
            "    exit 1\n"
            "  fi\n"
            "done\n"
        )
        hook.chmod(0o755)
        self.git("push", "origin", f"{old}:refs/heads/main")
        self.assertIn("workflows differ from main", self.update("v4.7.0", status=1))
        self.assertEqual(self.latest(), old)

        self.git("push", "origin", "HEAD:refs/heads/main")
        self.update("v4.7.0")
        self.assertEqual(self.latest(), commit)

    def test_same_version_again(self):
        commit = self.release("v4.7.0")
        self.update("v4.7.0")
        self.update("v4.7.0")
        self.assertEqual(self.latest(), commit)

    def test_older_hotfix_leaves_latest_alone(self):
        commit = self.release("v4.7.0")
        self.update("v4.7.0")
        self.release("v4.6.1")
        self.assertIn("older than v4.7.0", self.update("v4.6.1"))
        self.assertEqual(self.latest(), commit)

    def test_version_components_are_numeric(self):
        self.release("v4.9.0")
        self.update("v4.9.0")
        commit = self.release("v4.10.0")
        self.update("v4.10.0")
        self.assertEqual(self.latest(), commit)

    def test_prerelease_push_is_ignored(self):
        commit = self.release("v4.7.0")
        self.update("v4.7.0")
        self.release("v4.8.0-rc1")
        self.assertIn("Ignoring", self.update("v4.8.0-rc1"))
        self.assertEqual(self.latest(), commit)

    def test_dispatch_selects_highest_plain_release(self):
        commit = self.release("v4.10.0")
        self.release("v4.9.0")
        self.release("v5.0.0-rc1")
        self.update()
        self.assertEqual(self.latest(), commit)

    def test_highest_version_on_latest_commit_sets_the_floor(self):
        commit = self.release("v4.6.0")
        self.git("tag", "-a", "v4.7.0", "-m", "v4.7.0")
        self.git("push", "origin", "refs/tags/v4.7.0")
        self.update("v4.7.0")
        self.release("v4.6.1")
        self.assertIn("older than v4.7.0", self.update("v4.6.1"))
        self.assertEqual(self.latest(), commit)

    def test_latest_without_a_release_tag_is_preserved(self):
        commit = self.release("v4.7.0-rc1")
        self.git("push", "origin", "HEAD:refs/tags/latest")
        self.release("v4.7.0")
        self.assertIn("no plain release tag", self.update("v4.7.0", status=1))
        self.assertEqual(self.latest(), commit)

    def test_concurrent_newer_release_wins(self):
        self.release("v4.6.0")
        self.update("v4.6.0")
        self.release("v4.7.0")
        commit = self.release("v4.8.0")
        hooks = self.repo / "test-hooks"
        hooks.mkdir()
        self.git("config", "core.hooksPath", str(hooks))
        hook = hooks / "pre-push"
        hook.write_text(
            "#!/bin/sh\n"
            f'exec git -C "$2" update-ref refs/tags/latest {commit}\n'
        )
        hook.chmod(0o755)
        self.assertIn("older than v4.8.0", self.update("v4.7.0"))
        self.assertEqual(self.latest(), commit)


if __name__ == "__main__":
    unittest.main()
