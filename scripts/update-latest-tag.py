#!/usr/bin/env python3
"""Advance origin's latest tag to a plain release tag."""

import argparse
import re
import subprocess
import sys

LATEST = "refs/tags/latest"
TAG_PREFIX = "refs/tags/"
RELEASE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def version(tag):
    match = RELEASE.fullmatch(tag)
    return tuple(map(int, match.groups())) if match else None


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def remote_tags(*patterns):
    return {
        ref: oid
        for oid, ref in (
            line.split("\t") for line in git("ls-remote", "--tags", "origin", *patterns).splitlines()
        )
    }


def target(tags, ref):
    # ls-remote lists both the tag object and its peeled target for annotated tags.
    return tags.get(ref + "^{}", tags.get(ref))


def push_latest(lease, refspec):
    push = subprocess.run(
        ["git", "push", f"--force-with-lease={LATEST}:{lease}", "origin", refspec],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    print(push.stdout, end="")
    return push


def recreate_latest(lease, commit):
    # A fresh ref to the workflows already on main needs no workflow permission.
    # Preserve latest when the target would publish different workflows.
    git("fetch", "--quiet", "--no-tags", "origin", "refs/heads/main")
    if git("diff", "--name-only", "FETCH_HEAD", commit, "--", ".github/workflows"):
        raise RuntimeError("The release workflows differ from main. Latest was not deleted.")

    if push_latest(lease, f":{LATEST}").returncode:
        return False
    if push_latest("", f"{commit}:{LATEST}").returncode == 0:
        return True
    if not remote_tags(LATEST).get(LATEST):
        raise RuntimeError("Latest is absent after deletion. Rerun the release workflow to recreate it.")
    return False


def update(requested_tag):
    if requested_tag is not None and version(requested_tag) is None:
        print(f"Ignoring {requested_tag}: only plain vX.Y.Z releases move latest.")
        return

    for _ in range(3):
        tags = remote_tags()
        releases = {}
        for ref in tags:
            tag = ref.removeprefix(TAG_PREFIX)
            release_version = version(tag)
            if release_version is not None:
                releases[tag] = release_version
        if requested_tag is None and not releases:
            print("No plain vX.Y.Z release tags found. Leaving latest alone.")
            return
        candidate = requested_tag or max(releases, key=releases.__getitem__)
        if candidate not in releases:
            raise RuntimeError(f"{candidate} is missing from origin.")

        latest_oid = tags.get(LATEST, "")
        if latest_oid:
            latest_commit = target(tags, LATEST)
            current = max(
                (tag for tag in releases if target(tags, TAG_PREFIX + tag) == latest_commit),
                key=releases.__getitem__,
                default=None,
            )
            if current is None:
                raise RuntimeError("The latest tag points to a commit with no plain release tag.")
            if releases[candidate] < releases[current]:
                print(f"Leaving latest at {current}: {candidate} is older than {current}.")
                return
            if target(tags, TAG_PREFIX + candidate) == latest_commit:
                print(f"Latest already points to {current}.")
                return

        candidate_ref = TAG_PREFIX + candidate
        git("fetch", "--quiet", "--no-tags", "origin", candidate_ref)
        if git("rev-parse", "FETCH_HEAD") != tags[candidate_ref]:
            print(f"{candidate} changed during the fetch. Checking again.")
            continue

        commit = git("rev-parse", "FETCH_HEAD^{commit}")
        # An empty expected value requires that latest still be absent.
        push = push_latest(latest_oid, f"{commit}:{LATEST}")
        moved = push.returncode == 0
        if not moved and latest_oid and "without `workflows` permission" in push.stdout:
            moved = recreate_latest(latest_oid, commit)
        if moved:
            print(f"Moved latest to {candidate} ({commit}).")
            return
        if remote_tags(LATEST).get(LATEST, "") == latest_oid:
            raise RuntimeError("Git rejected the latest tag update.")
        print("Latest changed during the push. Checking its version again.")

    raise RuntimeError("Release tags kept changing during the update. Rerun the workflow.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", nargs="?", help="release tag to promote (defaults to the highest release)")
    try:
        update(parser.parse_args().tag)
    except (RuntimeError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
