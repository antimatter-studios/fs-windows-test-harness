#!/usr/bin/env bash
# tests/vm-lock-loader.sh -- the VM lock helper reaches Windows as plain text,
# and a lock call that PowerShell never finished fails the run.
#
# Up to v4.4.0 run-tests.sh sent the helper inside its -EncodedCommand as
# gzip + base64, unpacked with GZipStream and run through
# [ScriptBlock]::Create. Windows Defender (real-time protection on, tamper
# protection keeping it on) calls that shape Behavior:Win32/PShellCobStager.A
# and kills powershell.exe, and the ssh session still exits 0. Acquire then
# "succeeded" with no lock taken, and the run failed later at an unrelated
# scp into the lock folder that was never made.
#
# A stand-in `ssh` decodes every lock call and:
#
#   * records the PowerShell it was sent, so no call may carry the loader;
#   * answers like the real helper, ending with the per-call confirmation;
#   * for the action named in STAND_IN_SILENT, exits 0 having printed
#     nothing -- what a killed powershell.exe looks like over ssh;
#   * for the action named in STAND_IN_STALE, confirms with a nonce that is
#     not this call's.
#
# Compatible with macOS bash 3.2. Needs python3 (as run-tests.sh does).

set -uo pipefail

HARNESS_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/fswth-vm-lock-loader.XXXXXX")"
trap 'rm -rf "${WORK_DIR}"' EXIT

PASS=0
FAIL=0
ok()  { printf '  PASS  %s\n' "$1"; PASS=$((PASS + 1)); }
bad() { printf '  FAIL  %s\n' "$1"; FAIL=$((FAIL + 1)); }

BIN="${WORK_DIR}/bin"
mkdir -p "${BIN}"

cat > "${BIN}/ssh" <<'PY'
#!/usr/bin/env python3
import base64, json, os, re, sys

argv = sys.argv[1:]
command = argv[-1] if argv else ""
if command == "echo OK":                     # run-tests.sh's preflight probe
    print("OK")
    sys.exit(0)

action, nonce, script = "other", "", ""
encoded = re.search(r"-EncodedCommand\s+(\S+)", command)
if encoded:
    script = base64.b64decode(encoded.group(1)).decode("utf-16le")
    named = re.search(r"-Action '(\w+)'", script)
    if named:
        action = named.group(1)
    else:
        # v4.4.0 carried the action in base64 JSON. Reading it lets this test
        # fail on that loader rather than mistake it for some other call.
        for blob in re.findall(r"FromBase64String\('([A-Za-z0-9+/=]+)'\)", script):
            try:
                action = json.loads(base64.b64decode(blob))["action"]
                break
            except Exception:
                continue
    sent = re.search(r"-Nonce '([0-9a-f]+)'", script)
    nonce = sent.group(1) if sent else ""

log = os.environ["STAND_IN_LOG"]
with open(log, "a") as f:
    f.write("%s %s %d\n" % (action, nonce or "-", len(command)))
if script:
    with open("%s.%d.ps1" % (log, os.getpid()), "w") as f:
        f.write(script)

if "-n" not in argv:
    sys.stdin.buffer.read()
if action == os.environ.get("STAND_IN_SILENT", ""):
    sys.exit(0)                              # killed: no output, exit 0
if action == "PrepareUpload":
    open(log + ".upload-dir", "w").close()
if action == "Acquire":
    print("[run-tests] VM matrix lock acquired: stand-in\r")
if action == os.environ.get("STAND_IN_STALE", ""):
    nonce = "0" * 32
if nonce:
    print("[fswth-lock] done %s\r" % nonce)
sys.exit(0)
PY

cat > "${BIN}/scp" <<'SH'
#!/usr/bin/env bash
echo "scp $*" >> "${STAND_IN_LOG}.scp"
if [[ "${STAND_IN_MISSING_DIR:-}" == 1 && "$*" == *'/matrix-run-lock.ps1' \
    && ! -e "${STAND_IN_LOG}.upload-dir" ]]; then
    echo 'scp: dest open: No such file or directory' >&2
    exit 1
fi
if [[ "${STAND_IN_SCP_FAIL:-}" == 1 && "$*" == *'/matrix-run-lock.ps1' ]]; then
    echo 'scp: dest open: No such file or directory' >&2
    exit 1
fi
exit 0
SH

cat > "${BIN}/cargo" <<'SH'
#!/usr/bin/env bash
echo "runner" >> "${STAND_IN_LOG}.runner"
exit 0
SH
chmod +x "${BIN}/ssh" "${BIN}/scp" "${BIN}/cargo"

make_consumer() {
    local dir="$1"
    mkdir -p "${dir}"
    cat > "${dir}/fs-windows-test-harness.toml" <<'TOML'
[project]
name        = "vm-lock-loader-fixture"
matrix_path = "test-matrix.json"

[vm]
host      = "${VM_HOST}"
workdir   = "${VM_WORKDIR}"
image_dir = "images"

[ops.on-vm]
host        = "vm"
command     = "Start-Sleep -Seconds 1"
expect_exit = 0
TOML
    cat > "${dir}/test-matrix.json" <<'JSON'
{ "scenarios": { "vm-one": { "status": "pending", "recipe": [ { "op": "on-vm" } ] } } }
JSON
}

# run_case NAME [VAR=VALUE...]: sets DIR, RC and OUT.
DIR=""
RC=0
OUT=""
run_case() {
    DIR="${WORK_DIR}/$1"
    shift
    make_consumer "${DIR}"
    : > "${DIR}/ssh.log"
    (
        cd "${DIR}" || exit 99
        env PATH="${BIN}:${PATH}" STAND_IN_LOG="${DIR}/ssh.log" FSWTH_REMOTE_TIMEOUT_SECONDS=20 "$@" \
            bash "${HARNESS_ROOT}/scripts/run-tests.sh" vm-one --no-ship \
                --vm-host=tester@stand-in --vm-workdir=C:/fswth-vm-lock-loader
    ) > "${DIR}/out.txt" 2>&1 < /dev/null
    RC=$?
    OUT="$(cat "${DIR}/out.txt")"
}

# ── a clean run: plain text, one fresh nonce per lock call ──────
run_case clean
if [[ "${RC}" -eq 0 ]]; then
    ok "a run whose lock calls all confirm passes"
else
    bad "a run whose lock calls all confirm passes (rc=${RC}: $(tr '\n' '|' <<< "${OUT}"))"
fi
loader=""
for f in "${DIR}"/ssh.log.*.ps1; do
    [[ -e "${f}" ]] || continue
    for word in 'FromBase64String' 'GZipStream' 'ScriptBlock]::Create'; do
        grep -qF "${word}" "${f}" && loader="${loader} ${word}"
    done
done
if [[ -z "${loader}" ]] && grep -q '^Acquire ' "${DIR}/ssh.log"; then
    ok "no command sent to the VM carries the gzip/base64/ScriptBlock loader"
else
    bad "no command sent to the VM carries the gzip/base64/ScriptBlock loader (found:${loader:- no Acquire})"
fi
nonces="$(awk '$1 != "Invoke" && $1 != "other" {print $2}' "${DIR}/ssh.log")"
if [[ -n "${nonces}" ]] && ! grep -qx -- '-' <<< "${nonces}" \
    && [[ "$(sort <<< "${nonces}" | uniq -d)" == "" ]]; then
    ok "every lock action carries its own nonce ($(wc -l <<< "${nonces}" | tr -d ' ') calls)"
else
    bad "every lock action carries its own nonce ($(tr '\n' ' ' < "${DIR}/ssh.log"))"
fi
longest="$(awk 'BEGIN {m = 0} $3 > m {m = $3} END {print m}' "${DIR}/ssh.log")"
if (( longest < 30000 )); then
    ok "the longest lock command fits a Windows command line (${longest} < 30000)"
else
    bad "the longest lock command fits a Windows command line (${longest})"
fi
if grep -q 'fswth-lock\] done' <<< "${OUT}"; then
    bad "the confirmation lines are not printed"
else
    ok "the confirmation lines are not printed"
fi

# Acquire confirms ownership, but the per-run upload directory is missing.
run_case missing-dir STAND_IN_MISSING_DIR=1
if [[ "${RC}" -eq 0 && -e "${DIR}/ssh.log.scp" && -e "${DIR}/ssh.log.runner" ]]; then
    ok "the current owner prepares a missing directory before uploading the helper"
else
    bad "the current owner prepares a missing directory before uploading the helper (rc=${RC}: $(tr '\n' '|' <<< "${OUT}"))"
fi

# An upload that fails after Acquire confirmed (issue #108: a bare
# "scp: dest open ...: No such file or directory") fails the run and says what
# the guest holds: the probe asks about the workdir, the lock directory and the
# owner's staging directory, so a removed directory is told from a no-op Acquire.
run_case scp-fails STAND_IN_SCP_FAIL=1
if [[ "${RC}" -ne 0 && ! -e "${DIR}/ssh.log.runner" ]]; then
    ok "an upload that still fails fails the run before the runner starts (rc=${RC})"
else
    bad "an upload that still fails fails the run before the runner starts (rc=${RC}: $(tr '\n' '|' <<< "${OUT}"))"
fi
if grep -q 'upload to .*matrix-run-lock.ps1 failed' <<< "${OUT}" \
    && grep -q "probing the guest's lock state" <<< "${OUT}"; then
    ok "a failed upload says it is probing the guest's lock state"
else
    bad "a failed upload says it is probing the guest's lock state ($(tr '\n' '|' <<< "${OUT}"))"
fi
probe=""
for f in "${DIR}"/ssh.log.*.ps1; do
    [[ -e "${f}" ]] || continue
    if grep -qF 'guest path' "${f}"; then probe="${f}"; fi
done
if [[ -n "${probe}" ]] && grep -qF '.fswth-matrix.lock' "${probe}" \
    && grep -qF 'fswth-vm-lock-loader' "${probe}" \
    && grep -Eq '\.fswth-matrix\.lock/[0-9a-f-]{36}' "${probe}"; then
    ok "the probe sent to the guest names the workdir, the lock directory and the owner's directory"
else
    bad "the probe sent to the guest names the workdir, the lock directory and the owner's directory (${probe:-no probe sent})"
fi

# ── PowerShell killed: ssh exits 0 with no output ───────────────
for action in Acquire PrepareUpload Verify Release; do
    run_case "silent-${action}" STAND_IN_SILENT="${action}"
    if [[ "${RC}" -ne 0 ]] && grep -q "VM lock ${action}" <<< "${OUT}" \
        && grep -qi 'antivirus' <<< "${OUT}"; then
        ok "VM lock ${action} that exits 0 unconfirmed fails the run, naming an antivirus kill (rc=${RC})"
    else
        bad "VM lock ${action} that exits 0 unconfirmed fails the run, naming an antivirus kill (rc=${RC}: $(tr '\n' '|' <<< "${OUT}"))"
    fi
    if [[ "${action}" == Acquire || "${action}" == PrepareUpload ]]; then
        if [[ ! -e "${DIR}/ssh.log.scp" && ! -e "${DIR}/ssh.log.runner" ]]; then
            ok "after an unconfirmed ${action} nothing is uploaded and the runner never starts"
        else
            bad "after an unconfirmed ${action} nothing is uploaded and the runner never starts"
        fi
    fi
done

# ── a confirmation that is not this call's ──────────────────────
run_case stale STAND_IN_STALE=Acquire
if [[ "${RC}" -ne 0 ]] && grep -q 'VM lock Acquire' <<< "${OUT}"; then
    ok "an Acquire confirmed with another call's nonce fails the run (rc=${RC})"
else
    bad "an Acquire confirmed with another call's nonce fails the run (rc=${RC})"
fi

echo "==============================================================="
echo "  results: ${PASS} passed, ${FAIL} failed"
echo "==============================================================="
[[ ${FAIL} -eq 0 ]]
