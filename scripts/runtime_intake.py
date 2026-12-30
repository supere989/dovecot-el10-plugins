#!/usr/bin/env python3
"""Audit one locally staged runtime and the updater units without changing either."""

import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from receipt import event

LEGACY_SERVICE = "dovecot-upgrade.service"
LEGACY_TIMER = "dovecot-upgrade.timer"
AUDIT_SERVICE = "chatmail-runtime-intake.service"
AUDIT_TIMER = "chatmail-runtime-intake.timer"
CONTROL = Path("/etc/chatmail-runtime-intake")
GUARD = Path("/etc/systemd/system") / f"{LEGACY_SERVICE}.d/90-chatmail-no-writes.conf"
LEGACY_WRITER = "/usr/local/bin/dovecot-upgrade.sh"
EXEC_HOOKS = ("ExecCondition", "ExecStartPre", "ExecStartPost", "ExecReload", "ExecStop", "ExecStopPost")
GUARD_CONTENT = (
    "[Service]\n"
    + "".join(f"{hook}=\n" for hook in EXEC_HOOKS)
    + "ExecStart=\nExecStart=/usr/bin/false\n"
)
PROBE_FIELDS = ("LoadState", "UnitFileState", "ActiveState", "FragmentPath")


def run(command, timeout=15):
    return subprocess.run(
        command, check=True, text=True, capture_output=True, timeout=timeout
    ).stdout


def unit_state(unit, *extra):
    fields = (*PROBE_FIELDS, *extra)
    lines = run(["/usr/bin/systemctl", "show", "--all", unit, *[f"--property={x}" for x in fields]])
    result = dict(line.split("=", 1) for line in lines.splitlines())
    if set(fields) - result.keys() - set(EXEC_HOOKS) or result.keys() - set(fields):
        raise ValueError("unit readback incomplete")
    # systemctl omits unset execution hooks, even with --all.
    return {name: result.get(name, "") for name in fields}


def guarded_units():
    service = unit_state(LEGACY_SERVICE, "ExecStart", *EXEC_HOOKS)
    timer = unit_state(LEGACY_TIMER)
    report_timer = unit_state(AUDIT_TIMER)
    report_service = unit_state(AUDIT_SERVICE, "ExecStart")
    writer_inactive = (
        service["ActiveState"] in {"inactive", "failed"}
        and re.findall(r"(?:^|\s)path=(\S+)", service["ExecStart"]) == ["/usr/bin/false"]
        and all(not service[hook] for hook in EXEC_HOOKS)
        and timer["UnitFileState"] == "disabled"
        and timer["ActiveState"] == "inactive"
        and GUARD.read_text() == GUARD_CONTENT
    )
    expected_script = "/opt/chatmail-runtime-intake/scripts/runtime_intake.py"
    report_active = (
        report_timer["UnitFileState"] == "enabled"
        and report_timer["ActiveState"] == "active"
        and f"argv[]=/usr/bin/python3 -B {expected_script} " in report_service["ExecStart"]
    )
    if not writer_inactive or not report_active:
        raise ValueError("old writer or new timer failed readback")
    return {"legacy_writer_inactive": writer_inactive, "report_only_timer_active": report_active}


def packages():
    # Canonical inventory excludes the order in which RPM happens to read its DB.
    raw = run(["/usr/bin/rpm", "-qa", "--qf", "%{NAME} %{EPOCHNUM} %{VERSION} %{RELEASE} %{ARCH}\n"])
    lines = sorted(raw.splitlines())
    if not lines:
        raise ValueError("RPM inventory is empty")
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def verify_scratch(state):
    scratch = state / "rpm-audit"
    info = scratch.stat(follow_symlinks=False)
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != 0
        or info.st_gid != 0
        or os.environ.get("TMPDIR") != str(scratch)
        or tempfile.gettempdir() != str(scratch)
    ):
        raise ValueError("prepared root-only RPM audit scratch is unavailable")


def audit(artifacts, public_key, identity, output):
    settings = json.loads(Path(identity).read_text())
    fingerprint, revision = settings["fingerprint"], settings["relay_revision"]
    if not re.fullmatch(r"[0-9A-F]{40}", fingerprint) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("missing pinned signing fingerprint or Relay revision")
    artifacts = Path(artifacts).resolve(strict=True)
    manifest = (artifacts / "manifest.json").read_bytes()
    if json.loads(manifest).get("profile") != settings["profile"]:
        raise ValueError("staged manifest does not match the configured profile")
    checks = guarded_units()
    before = packages()
    verifier = Path(__file__).with_name("sign-runtime.py")
    verified = json.loads(run([
        sys.executable, "-B", str(verifier), "verify", "--artifacts", str(artifacts),
        "--public-key", str(public_key), "--fingerprint", fingerprint,
    ], timeout=90))
    if verified.get("result") != "verified" or verified.get("signer_primary_fingerprint") != fingerprint:
        raise ValueError("signature verifier did not confirm the configured primary fingerprint")
    for key in ("rpm_sha256", "manifest_sha256"):
        if not re.fullmatch(r"[0-9a-f]{64}", verified.get(key, "")):
            raise ValueError("signature verifier did not return bound SHA-256 digests")
    if verified["manifest_sha256"] != hashlib.sha256(manifest).hexdigest():
        raise ValueError("staged manifest changed during verification")
    after = packages()
    if before != after:
        raise ValueError("RPM inventory changed during report")
    result = {
        "schema_version": 1,
        "check": "legacy_updater",
        "profile": settings["profile"],
        "staging_target": socket.gethostname(),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "rpm_sha256": verified["rpm_sha256"],
        "manifest_sha256": verified["manifest_sha256"],
        "signer_primary_fingerprint": fingerprint,
        "relay_revision": revision,
        "rpm_inventory_sha256": after,
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "contracts": dict(checks, no_package_writes=True),
    }
    temporary = output.with_suffix(".tmp")
    temporary.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    temporary.replace(output)


def main(argv):
    if len(argv) != 3:
        raise SystemExit("usage: runtime_intake.py ARTIFACTS PUBLIC_KEY IDENTITY_JSON")
    state = Path(os.environ["STATE_DIRECTORY"])
    os.environ["ARTIFACT_DIR"] = str(state)
    try:
        verify_scratch(state)
        audit(*argv, state / "updater-audit.json")
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        # Only the failure type enters the ledger. Unit and verifier stderr can contain paths.
        event("runtime-intake", "fail", type(exc).__name__)
        return 1
    event("runtime-intake", "ok", "verified signed candidate and report-only timer")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
