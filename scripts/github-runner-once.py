#!/usr/bin/env python3
"""Run one GitHub Actions job in a throwaway copy of the provisioned guest.

The just-in-time runner configuration is read from standard input, or from
$ACTIONS_RUNNER_INPUT_JITCONFIG as Actions Runner Controller sets it, never
from the command line, so it does not appear in process listings. Create it
with GitHub's `generate-jitconfig` API (see docs/github-runner.md). The guest
uses the runner installed by `local-vm.py runner-tools` (or downloads the
pinned one), takes exactly one job, and is destroyed; its logs land in
--results.

A launcher pod passes its job-started hooks (--hooks, copied to C:\fswth-hooks
in the guest; job-started.sh there becomes the runner's job-started hook) and
the environment jobs get (--env-json, a JSON object of names to values). The
guest resolves names with the host's DNS search list, so cluster service
names work as they do in a Linux runner pod.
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


def dns_search(resolv=Path("/etc/resolv.conf")):
    """The host's DNS search list, which the guest adopts."""
    try:
        lines = resolv.read_text().splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        words = line.split()
        if words and words[0] in ("search", "domain"):
            found = words[1:]
    return found


def cache_env(environ):
    """The launcher's compile-cache settings, which the job gets as they are.

    SCCACHE_* configures sccache in the guest (runner.ps1 turns it on when
    SCCACHE_BUCKET is set); its S3 key travels only with a bucket.
    """
    env = {k: v for k, v in environ.items() if k.startswith("SCCACHE_")}
    if env.get("SCCACHE_BUCKET"):
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            if environ.get(name):
                env[name] = environ[name]
    return env


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, help="provisioned base; default: local-vm.py's")
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=6 * 3600, help="job seconds")
    parser.add_argument("--cpus", type=int)
    parser.add_argument("--memory-mib", type=int)
    parser.add_argument("--hooks", type=Path, help="job-started hook directory")
    parser.add_argument(
        "--env-json", help="environment variable holding a JSON object of job variables"
    )
    parser.add_argument(
        "--print-console", action="store_true", help="copy the runner's output to stdout as it runs"
    )
    args = parser.parse_args(argv)
    jitconfig = os.environ.pop("ACTIONS_RUNNER_INPUT_JITCONFIG", "").strip()
    if not jitconfig and not sys.stdin.isatty():
        jitconfig = sys.stdin.read().strip()
    if not jitconfig:
        raise RuntimeError(
            "Pass the encoded JIT configuration on standard input or in ACTIONS_RUNNER_INPUT_JITCONFIG"
        )
    env = json.loads(os.environ.get(args.env_json, "{}")) if args.env_json else {}
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env.items()
    ):
        raise RuntimeError(f"{args.env_json} must hold a JSON object of strings")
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
        env = {**cache_env(os.environ), **env}
        job = dict(runner, jitconfig=jitconfig, env=env, dns_search=dns_search())
        if args.hooks:
            shutil.copytree(args.hooks, program / "hooks")
            job["hook"] = "job-started.sh"
        (program / "job.json").write_text(json.dumps(job))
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
        if args.print_console:
            command.append("--echo")
        return subprocess.call(command)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"github-runner-once: {error}", file=sys.stderr)
        sys.exit(1)
