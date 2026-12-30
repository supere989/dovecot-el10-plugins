# Migrate the Dovecot upgrade timer

The branch CI discovers vendor releases and builds candidates. This host timer
checks a locally staged package against the release key and reports the legacy
writer's state. A verified package remains subject to the Relay promotion gate.

```mermaid
flowchart LR
  C[Candidate build and signing] --> I[Local reviewed artifact]
  T[systemd report timer] --> V[Signature and unit readback]
  I --> V
  V --> R[Runtime status and audit ledger]
  R --> G[Relay release qualification]
```

## Install and rehearse on AlmaLinux

Use a dedicated staging host. Install the two systemd units in
`/etc/systemd/system/` and the reviewed
`scripts/{receipt.py,runtime_intake.py,migrate-runtime-intake.py,sign-runtime.py,runtime_profile.py}`
under `/opt/chatmail-runtime-intake/scripts/`. Keep these files root-owned.
Place the authorized release public key at
`/etc/chatmail-runtime-intake/release.asc`. In that directory, create
`identity.json` with the full uppercase primary `fingerprint`, the full Relay
`relay_revision`, and the runtime `profile` from the release gate. Point
`/var/lib/chatmail-runtime-candidates/current` at the reviewed signed artifact
tree, including its manifest and exact RPM.

Prepare the root-only verifier directory with a persistent SELinux file
context. The package `policycoreutils-python-utils` supplies `semanage`.

```bash
install -d -o root -g root -m 0700 /var/lib/chatmail-runtime-intake/rpm-audit
semanage fcontext -a -t rpm_var_lib_t '/var/lib/chatmail-runtime-intake/rpm-audit(/.*)?'
restorecon -RF /var/lib/chatmail-runtime-intake/rpm-audit
matchpathcon -V /var/lib/chatmail-runtime-intake/rpm-audit
```

Each report uses a temporary verification directory below that path. The
repository state and the live RPM database remain separate. The service checks
that Python selected the prepared path so it cannot silently fall back to
ordinary `/tmp` when the path is missing or has incorrect permissions.

For the rehearsal, create staging copies of the legacy timer and service unit
shapes. The service command path is `/usr/local/bin/dovecot-upgrade.sh`. Give
the staging script a harmless sentinel action. Enable the fake timer without
running any production updater. Capture the boot ID, package inventory, legacy
unit states, and existing service ownership before applying the migration.

```bash
systemctl daemon-reload
python3 -B /opt/chatmail-runtime-intake/scripts/migrate-runtime-intake.py plan
python3 -B /opt/chatmail-runtime-intake/scripts/migrate-runtime-intake.py apply
```

The migration saves the two prior timer states, stops and disables the old
timer, and checks the old service for an active job. The added drop-in replaces
the legacy executable with a fixed failing command. The report timer starts
with the guard in place. The new service verifies candidate bytes in a private
keyring, reads the RPM inventory, and checks both timers and the guard through
systemd. Its network namespace is private and system paths are read-only.

Check `/var/lib/chatmail-runtime-intake/updater-audit.json` for the exact
artifact digests and boot ID. Use `build-status.json` and
`build-ledger.jsonl` in that directory to see result counters and recorded
failures. A failed run can leave the last successful audit JSON in place.
Use the last event status and report timestamp together. Migration events and
the previous timer state live under `/etc/chatmail-runtime-intake/`.

Exercise migration and restoration with the original staging timer both
enabled and disabled if both states are used. Test an explicit legacy service
start only on the disposable sentinel fixture, and confirm the sentinel stays
absent. Reboot staging and wait for the audit timer to run. Compare the new
boot ID, the exact signed-artifact and installed-package digests, and the
legacy unit states. Only then add `boot_state_preserved=true` to the reviewed
staging receipt. Retain both audit reports and compare their artifact digests.

## Restore the timer state

```bash
python3 -B /opt/chatmail-runtime-intake/scripts/migrate-runtime-intake.py restore
```

This stops the report timer, removes the added guard, and restores the
recorded enablement and active state. It verifies the original service command
and timer state. Restore may schedule the old updater. Use it only when the
previous package layout is also restored and no new release is available
through the legacy automatic feed. If activation fails after the old timer is
stopped, the ledger identifies the unsuccessful migration and the prior state
remains available. Inspect the old service for a job before attempting
restoration.
