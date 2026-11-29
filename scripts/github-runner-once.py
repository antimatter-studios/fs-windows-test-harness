#!/usr/bin/env python3
"""Run one GitHub Actions job in a throwaway copy of the provisioned guest.

The just-in-time runner configuration is read from standard input, never from
the command line, so it does not appear in process listings. Create it with
GitHub's `generate-jitconfig` API (see docs/github-runner.md). The guest
installs the pinned runner from scripts/local-vm/github-runner/runner.json,
takes exactly one job, and is destroyed; its logs land in --results.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
PAYLOAD = SCRIPTS / "local-vm/github-runner"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, help="provisioned base; default: local-vm.py's")
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=6 * 3600, help="job seconds")
    parser.add_argument("--cpus", type=int)
    parser.add_argument("--memory-mib", type=int)
    args = parser.parse_args(argv)
    jitconfig = sys.stdin.read().strip()
    if not jitconfig:
        raise RuntimeError("Pass the encoded JIT configuration on standard input")
    local_vm = [sys.executable, str(SCRIPTS / "local-vm.py")]
    if args.state:
        local_vm += ["--state", str(args.state)]
    status = subprocess.run(
        local_vm + ["status"], check=True, capture_output=True, text=True
    ).stdout
    state = Path(json.loads(status)["state"])
    arch = json.loads((state / "vm.json").read_text()).get("arch", "arm64")
    runner = json.loads((PAYLOAD / "runner.json").read_text())[arch]
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="fswth-runner-") as program:
        program = Path(program)
        shutil.copyfile(PAYLOAD / "runner.ps1", program / "runner.ps1")
        (program / "job.json").write_text(json.dumps(dict(runner, jitconfig=jitconfig)))
        command = local_vm + [
            "run",
            "--program", str(program),
            "--entry", "runner.ps1",
            "--results", str(args.results),
            "--timeout", str(args.timeout),
        ]
        if args.cpus:
            command += ["--cpus", str(args.cpus)]
        if args.memory_mib:
            command += ["--memory-mib", str(args.memory_mib)]
        return subprocess.call(command)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"github-runner-once: {error}", file=sys.stderr)
        sys.exit(1)
