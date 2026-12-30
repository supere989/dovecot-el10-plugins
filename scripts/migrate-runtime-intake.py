#!/usr/bin/env python3
"""Switch between the legacy updater and the report timer on one reviewed host."""

import argparse
import fcntl
import json
import os
import sys
from pathlib import Path

from receipt import event
from runtime_intake import (
    AUDIT_SERVICE,
    AUDIT_TIMER,
    CONTROL,
    GUARD,
    GUARD_CONTENT,
    LEGACY_SERVICE,
    LEGACY_TIMER,
    LEGACY_WRITER,
    guarded_units,
    run,
    unit_state,
)

STATE = CONTROL / "migration.json"
LOCK = CONTROL / "migration.lock"
UNIT_DIR = Path("/etc/systemd/system")


def systemctl(*args):
    return run(["/usr/bin/systemctl", *args], timeout=180)


def plan():
    if STATE.exists() or GUARD.exists() or GUARD.is_symlink():
        raise ValueError("existing migration or guard requires inspection")
    writer = unit_state(LEGACY_SERVICE, "ExecStart")
    if (
        writer["LoadState"] != "loaded"
        or writer["FragmentPath"] != str(UNIT_DIR / LEGACY_SERVICE)
        or f"path={LEGACY_WRITER} " not in writer["ExecStart"]
        or writer["ActiveState"] not in {"inactive", "failed"}
    ):
        raise ValueError("legacy service is running or differs from the reviewed unit")
    timer = unit_state(LEGACY_TIMER)
    if (
        timer["LoadState"] != "loaded"
        or timer["FragmentPath"] != str(UNIT_DIR / LEGACY_TIMER)
        or timer["UnitFileState"] not in {"enabled", "disabled"}
        or timer["ActiveState"] not in {"active", "inactive"}
    ):
        raise ValueError("legacy timer differs from the reviewed unit")
    report = unit_state(AUDIT_TIMER)
    if (
        report["LoadState"] != "loaded"
        or report["UnitFileState"] != "disabled"
        or report["ActiveState"] != "inactive"
    ):
        raise ValueError("new report timer must be installed, disabled and inactive")
    return {
        "version": 1,
        "legacy_enabled": timer["UnitFileState"] == "enabled",
        "legacy_active": timer["ActiveState"] == "active",
    }


def apply():
    previous = plan()
    fd = os.open(STATE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as output:
        json.dump(previous, output, sort_keys=True)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    systemctl("disable", "--now", LEGACY_TIMER)
    writer = unit_state(LEGACY_SERVICE)
    if writer["ActiveState"] not in {"inactive", "failed"}:
        raise ValueError("legacy job started during migration; leave timer off until the job finishes")
    GUARD.parent.mkdir(exist_ok=True)
    with GUARD.open("x") as guard:
        guard.write(GUARD_CONTENT)
    systemctl("daemon-reload")
    systemctl("enable", "--now", AUDIT_TIMER)
    guarded_units()
    systemctl("start", AUDIT_SERVICE)


def restore():
    if STATE.is_symlink() or GUARD.is_symlink():
        raise ValueError("migration state and guard must be regular files")
    previous = json.loads(STATE.read_text())
    if (
        previous.get("version") != 1
        or type(previous.get("legacy_active")) is not bool
        or type(previous.get("legacy_enabled")) is not bool
    ):
        raise ValueError("invalid recorded previous state")
    if GUARD.exists() and GUARD.read_text() != GUARD_CONTENT:
        raise ValueError("guard has changed since migration")
    systemctl("disable", "--now", AUDIT_TIMER)
    systemctl("stop", AUDIT_SERVICE)
    GUARD.unlink(missing_ok=True)
    systemctl("daemon-reload")
    writer = unit_state(LEGACY_SERVICE, "ExecStart")
    if f"path={LEGACY_WRITER} " not in writer["ExecStart"]:
        raise ValueError("original legacy service command did not return")
    systemctl("enable" if previous["legacy_enabled"] else "disable", LEGACY_TIMER)
    systemctl("start" if previous["legacy_active"] else "stop", LEGACY_TIMER)
    timer = unit_state(LEGACY_TIMER)
    if (
        timer["UnitFileState"] != ("enabled" if previous["legacy_enabled"] else "disabled")
        or timer["ActiveState"] != ("active" if previous["legacy_active"] else "inactive")
    ):
        raise ValueError("original timer state did not return")
    STATE.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["plan", "apply", "restore"])
    args = parser.parse_args()
    if os.geteuid():
        parser.error("run as root")
    os.environ["ARTIFACT_DIR"] = str(CONTROL)
    if args.mode == "plan":
        try:
            print(json.dumps(plan(), sort_keys=True))
        except (ValueError, RuntimeError) as exc:
            parser.exit(1, f"{exc}\n")
        return 0
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another updater migration is in progress", file=sys.stderr)
            return 1
        else:
            try:
                {"apply": apply, "restore": restore}[args.mode]()
            except Exception as exc:
                detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                event(f"updater-{args.mode}", "fail", detail[:240])
                return 1
            event(f"updater-{args.mode}", "ok", "verified timer and legacy writer unit readback")
    return 0


if __name__ == "__main__":
    sys.exit(main())
