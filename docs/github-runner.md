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
   and the copy is powered off (QEMU quits; Windows is not shut down,
   since nothing in it is kept) and deleted.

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

The harness base is Windows 11 IoT Enterprise LTSC, Windows PowerShell 5.1,
OpenSSH and WinFsp. `runner-tools` adds what GitHub jobs expect from
`windows-latest`, once, into the base:

```sh
python3 scripts/local-vm.py runner-tools
```

It installs the pinned tools in `scripts/local-vm/github-runner/tools.json`:

- Git for Windows, with its Unix tools on `PATH` (so `shell: bash` works) and `core.longpaths`.
- PowerShell 7 (`shell: pwsh`).
- jq.
- Visual Studio Build Tools with the C++ workload: MSVC and the Windows SDK.
- rustup with the pinned toolchain plus clippy and rustfmt, for the test account the runner uses.
- The pinned actions runner, unpacked at `C:\actions-runner`, so jobs don't download it.
- Defender exclusions for the runner, cargo and rustup folders.

It then saves the result as the reset point (`down --save`). Each download
goes through `fetch`, so it is verified against its pinned hash and taken from
the shared media cache when there is one. The Build Tools bootstrapper fetches
its components from Microsoft at install time. Anything else a job needs, it
installs itself.

## Memory: the guest gives back what it does not use

Windows touches about 2.2 GiB of a 4 GiB guest while it boots, then frees it.
Its own counters show about 0.9 GiB committed at idle. The host cannot see
that the rest is free: the pages stay held by QEMU. Windows' balloon driver
does not report freed pages, so QEMU's free-page reporting returns nothing
(measured 2026-11-30, counting swap).

Host-driven ballooning does work. `runner-tools` installs the virtio balloon
driver and service. While `run` runs a program, a controller
(`local-vm.py BalloonController`) reads the guest's memory statistics through
the balloon device every 5 s. It inflates the balloon into what Windows is
not using, which QEMU returns to the host at once, and deflates it as soon as
the guest runs short. The target is the guest's use plus 768 MiB, never below
1 GiB or above `-m`. Deflating returns pages Windows then zeroes, so the
controller grows the balloon back in steps rather than all at once.

On the Ryzen, a 4 GiB guest running rust-fs-xfs's whole Windows job held
1.5–2.6 GiB for most of the job. Its peak was 3.5 GiB, during the compile
phase, and all 730 tests passed. A fixed guest holds all of `-m`. Host KSM
(the kernel merging identical pages) folds Windows' zeroed pages as well.

## Running jobs from a cluster

An Actions Runner Controller pool can run every job in a throwaway guest:
pulumi-pipeline-runners' `GithubRunnerPool.vm`. Each runner pod is a launcher.

**Image:** `images/vm-runner`, published as
`ghcr.io/antimatter-studios/fswth-vm-runner` by `vm-runner-image.yml`. It holds
QEMU, the harness scripts and `github-runner-once.py` as its entrypoint.

**What the pod provides:**
- `/base`, a read-only copy of a provisioned base, published on the node with
  `python3 scripts/local-vm.py publish-base /var/lib/fswth/x64`. That writes
  `<target>/<timestamp>` and moves `<target>/current` to it. Running pods keep
  the copy they started with, so remove old copies only once no pod uses them.
- `/dev/kvm`, from a device plugin.
- `/work`, a bounded `emptyDir` for the overlay disk.
- `ACTIONS_RUNNER_INPUT_JITCONFIG`, set by ARC.

**What the launcher does with them:**
- It passes the pod's job-started hooks (`--hooks`, copied to
  `C:\fswth-hooks`) and the jobs' environment (`--env-json`, a JSON object in
  an environment variable) into the guest.
- The guest takes the pod's DNS search list, so cluster service names resolve.
- When Windows crashes, the runner inside it dies, so neither the job's log nor
  its step summary can say why. The launcher runs outside the VM and prints
  the `Crash record:` lines ([qemu-vm.md](qemu-vm.md#run-one-program-and-throw-the-guest-away))
  to the pod log. That log is deleted with the pod: nothing here keeps it longer.
- When the job ends, it prints the runner's output to the pod log and exits
  with the runner's status.

## Compile cache

A fresh guest has an empty cargo target and registry, so without a cache
every job compiles all of its dependencies. `runner-tools` installs sccache
into the base. When the launcher's environment has `SCCACHE_BUCKET`,
`github-runner-once.py` passes every `SCCACHE_*` variable, and with them
`AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, to the job. For an S3
service such as Garage, also set `SCCACHE_ENDPOINT`, `SCCACHE_REGION` and
`SCCACHE_S3_USE_SSL`. The guest starts the sccache server before the runner and sets
`RUSTC_WRAPPER`, unless the job already set one. At the end, it prints
`sccache --show-stats` to the log and to `sccache-stats.txt` in the
results. sccache does not cache incremental builds, so jobs should keep
`CARGO_INCREMENTAL=0`, as CI usually does.

`scripts/sccache-prune.py` keeps the bucket small. Run it daily. It deletes
objects written more than `--days` ago (default 14). sccache never rewrites
an entry it reads, so write age is all S3 records. An entry pruned while
still in use is compiled once more and written again. It reads the bucket
and key from the environment or from `--env FILE`, and `--dry-run` reports
without deleting.

## Security

The runner is registered for one job at a time and only while a copy is
running, but any workflow in the repository whose `runs-on` matches its
labels can take that job. On a public repository, only start one for a job
you queued yourself, and keep fork pull requests behind maintainer approval
(the organization's fork-PR policy). The guest reaches the network through
QEMU user-mode networking on the host.

A configured compile cache gives every job on the pool its S3 key. Any job
can read the cache and write to it, so an untrusted job could leave a
poisoned object for later jobs. Give the key access to the cache bucket
alone, and enable the cache only on pools that run trusted jobs.
