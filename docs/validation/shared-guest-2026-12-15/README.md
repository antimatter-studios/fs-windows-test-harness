# One shared Windows guest: live validation, 2026-12-15

## Status

**Two real rust-fs-ntfs consumer matrices ran at once in one local x64 QEMU
Windows guest; both exited 0 with all three selected scenarios passed. In a
second overlapping pair, SIGTERM sent to one consumer stopped only that run
while the guest stayed up and the other completed and passed. A shutdown
request while one registration was live was deferred and left the guest
running; after its owner process was killed and the stale registration was
dropped, the same request stopped the guest.**

- Harness: `fs-windows-test-harness` branch `test/77-shared-guest-live` at
  `48103f4`.
- Consumers: worktrees `77-live-a` and `77-live-b` of
  `antimatter-studios/rust-fs-ntfs` at `033e6652`, each with its own
  `.test-env`, `VM_WORKDIR` (`C:/fswth/77-live-a`, `C:/fswth/77-live-b`),
  `HARNESS_DIR=harness` and `HOST_IMAGE_DIR`/`VM_IMAGE_DIR`.
- Guest: local x64 QEMU instance prepared from the provisioned base
  `/home/chris/.local/share/fs-windows-test-harness/x64`, `4` CPUs and
  `4096` MiB, state outside the checkout
  (`/home/chris/tmp/77-live-state4` for the pair, `...state3` for the
  signal/shutdown run).
- Filter: `repeat-mount` (`3` scenarios, `max_parallel = 4`). All selected
  scenarios are listed below; none was skipped.

## Pair: two consumers at once

`tests/shared-guest-consumers-live.py` ran the first consumer alone for the
comparison wall, then both consumers at once in the one running guest.

| Phase | Consumer | Exit | Wall (s) | Scenario window (UTC) |
| --- | --- | ---: | ---: | --- |
| alone | 77-live-a | 0 | 385.1 | 2026-12-15T10:21:50–2026-12-15T10:27:12 |
| pair | 77-live-a | 0 | 331.2 | 2026-12-15T10:28:23–2026-12-15T10:32:42 |
| pair | 77-live-b | 0 | 331.8 | 2026-12-15T10:28:24–2026-12-15T10:32:44 |

Pair wall: `331.8` s; overlap of the scenario
windows: `258.0` s. Attached disk images
after the run: `0`.

| Consumer | Scenario | Status | Seconds |
| --- | --- | --- | ---: |
| 77-live-a | mac-format-mac-write-win-repeat-mount-3-win-chkdsk | passed | 226.0 |
| 77-live-a | mac-format-win-repeat-mount-10-win-chkdsk | passed | 259.0 |
| 77-live-a | mac-format-win-repeat-mount-5-win-chkdsk | passed | 254.7 |
| 77-live-b | mac-format-mac-write-win-repeat-mount-3-win-chkdsk | passed | 234.8 |
| 77-live-b | mac-format-win-repeat-mount-10-win-chkdsk | passed | 259.4 |
| 77-live-b | mac-format-win-repeat-mount-5-win-chkdsk | passed | 244.5 |

The raw report is `shared-guest-consumers-live-report.json`; stdout is
`shared-guest-consumers-live-stdout.txt`; the logs are
`alone-77-live-a.log`, `pair-77-live-a.log` and `pair-77-live-b.log`.

## First attempt: failed heartbeat under host load

The first attempt is kept under `first-attempt/`. Its alone run passed 3/3,
and in its pair both consumers passed all 3 scenarios with
`200.0` s overlap. `77-live-a` (exit
`74`) then ended after its scenarios because
its lease heartbeat logged:

```text
Connection to 127.0.0.1 port 22390 timed out
```

That is the single line in its `vm-lease-heartbeat.log`. The same port was
used successfully by scenario steps at 10:00:39–10:01:21, the guest stayed
up, and the host load average was about 19 beside other workers' VMs. This is
a transient SSH connect timeout against the 5-second `ConnectTimeout` in the
state's generated SSH config, not an expired lease (the lease was 1800 s) or a
stale registration. Nothing in the harness was changed for the rerun: the
scratch SSH config and consumer `.test-env` `SSH_OPTS` used `ConnectTimeout
30`, and the same scenario set was run.

## Signal one consumer

Two consumers were started at once with the same `repeat-mount` filter. After
both had started scenarios, SIGTERM was sent to the `77-live-a` process
group at `2026-12-15T10:35:42Z`.

| Consumer | Exit | Passed summary in log | Scenarios |
| --- | ---: | --- | --- |
| `77-live-a` | -15 | False | stopped by SIGTERM before a result |
| `77-live-b` | 0 | True | 3 passed |

`77-live-b` passed:
- `mac-format-mac-write-win-repeat-mount-3-win-chkdsk` — passed (294.0 s)
- `mac-format-win-repeat-mount-10-win-chkdsk` — passed (309.4 s)
- `mac-format-win-repeat-mount-5-win-chkdsk` — passed (297.8 s)

The guest stayed running after the signal (`guest_alive_after_signal =
True`, status QMP running) and after the other
consumer finished (`guest_alive_after_other_finished =
True`). Logs: `signal-77-live-a.log`,
`signal-77-live-b.log`; summary: `signal-shutdown-report.json`.

## Shutdown request and registration

A registered run (`local-vm.py --state ... exec -- sleep 300`) recorded
`1` live registration in
`active-runs.json`. While it was live, `local-vm.py down` printed:

```text
Shutdown deferred until registered runs finish
```

The guest was still running (`True`) and
the registry showed `shutdown_requested` pending. The owner process
(`pid 105126`) was then killed with SIGKILL without
deregistering, leaving its stale entry. The same `down` request was made
again; it dropped the dead entry and stopped the guest:

```text
VM shut down cleanly; this boot's changes are discarded
```

After that request `guest_alive = False`
and the registry was `{"runs": [], "shutdown_requested": false}`.
The exec output is in `shutdown-registration-exec.log`.

## What remains

- The process-level regression tests from #78/#79 stay green in CI: this is
  confirmed only by the draft pull request's CI; the draft pull request runs no
  pipeline until it is made ready.
