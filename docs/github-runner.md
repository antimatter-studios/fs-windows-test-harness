# One GitHub Actions job in a throwaway Windows guest

`scripts/github-runner-once.py` turns the provisioned QEMU guest
([qemu-vm.md](qemu-vm.md)) into a self-hosted Windows runner for exactly one
job. It uses [`local-vm.py run`](qemu-vm.md#run-one-program-and-throw-the-guest-away):

1. A throwaway copy of the provisioned base boots.
2. The guest downloads GitHub's runner (the version and SHA-256 pinned in
   `scripts/local-vm/github-runner/runner.json`) and checks its hash.
3. The runner starts with a just-in-time (JIT) configuration: GitHub's
   single-use registration that takes one job and then unregisters itself.
4. When the job ends the runner exits, its `_diag` logs are copied back,
   and the copy is shut down and deleted.

Every job gets a clean Windows. Nothing a job writes survives it.

## Running one job

Create the JIT configuration with a token that can administer the repository
(or organization) and pass it on standard input, never as an argument:

```sh
gh api -X POST repos/OWNER/REPO/actions/runners/generate-jitconfig \
    -f name="ryzen-windows-$(date +%s)" -F runner_group_id=1 \
    -f 'labels[]=self-hosted' -f 'labels[]=Windows' -f 'labels[]=X64' \
    -f 'labels[]=ryzen-windows-proof' --jq .encoded_jit_config \
  | ssh HOST 'cd fs-windows-test-harness && python3 scripts/github-runner-once.py --results ~/runner-results/$(date +%s)'
```

A workflow job whose `runs-on` matches those labels runs in the guest. The
command's exit status is the runner's; `--results` holds `console.log`
(the runner's output), `run.json` (timings) and `guest/runner-diag`.

`--timeout` (default six hours) bounds the job, `--cpus` and
`--memory-mib` size the guest without changing the base.

## What the guest has

The guest is the harness base: Windows 11 IoT Enterprise LTSC, Windows
PowerShell 5.1, OpenSSH and WinFsp. It does not have Git, PowerShell 7,
compilers or Rust: GitHub's hosted `windows-latest` image installs hundreds of
tools that this guest does not. `actions/checkout` works without Git (it
downloads the commit through the REST API); jobs use `shell: powershell`.
A job that needs more installs it, or the base gains it once (`up`, install,
`down --save`) so that every later copy starts with it.

## Security

The runner is registered for one job at a time and only while a copy is
running, but any workflow in the repository whose `runs-on` matches its
labels can take that job. On a public repository, only start one for a job
you queued yourself, and keep fork pull requests behind maintainer approval
(the organization's fork-PR policy). The guest reaches the network through
QEMU user-mode networking on the host.
