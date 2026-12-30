import importlib.util
import io
import hashlib
import json
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import runtime_intake as intake


SPEC = importlib.util.spec_from_file_location("migration", SCRIPTS / "migrate-runtime-intake.py")
migration = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(migration)

PROFILE = "upstream-2.4.5-alma10-x86_64"
FINGERPRINT = "A" * 40
MANIFEST = json.dumps({"profile": PROFILE})
MANIFEST_SHA = hashlib.sha256(MANIFEST.encode()).hexdigest()


class AuditTests(unittest.TestCase):
    def test_verification_refuses_temporary_directory_fallback_and_unsafe_modes(self):
        state = Path("/var/lib/chatmail-runtime-intake")
        scratch = str(state / "rpm-audit")
        root_only = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=0, st_gid=0)
        with patch.dict(intake.os.environ, TMPDIR=scratch), patch.object(Path, "stat", return_value=root_only):
            with patch.object(intake.tempfile, "gettempdir", return_value=scratch):
                intake.verify_scratch(state)
            with (
                patch.object(intake.tempfile, "gettempdir", return_value="/tmp"),
                self.assertRaisesRegex(ValueError, "scratch is unavailable"),
            ):
                intake.verify_scratch(state)
            root_only.st_mode = stat.S_IFDIR | 0o755
            with self.assertRaisesRegex(ValueError, "scratch is unavailable"):
                intake.verify_scratch(state)

    def test_systemctl_may_omit_unset_execution_hooks(self):
        props = "LoadState=loaded\nActiveState=inactive\nUnitFileState=static\nFragmentPath=/a\n"
        with patch.object(intake, "run", return_value=props):
            self.assertEqual(intake.unit_state(intake.LEGACY_SERVICE, "ExecStartPre")["ExecStartPre"], "")
            with self.assertRaisesRegex(ValueError, "incomplete"):
                intake.unit_state(intake.LEGACY_SERVICE, "ExecStart")

    def test_report_binds_exact_digests_and_leaves_boot_claim_to_rehearsal(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            identity = root / "identity.json"
            identity.write_text(json.dumps({
                "profile": PROFILE, "fingerprint": FINGERPRINT, "relay_revision": "b" * 40
            }))
            (root / "manifest.json").write_text(MANIFEST)
            checks = dict(legacy_writer_inactive=True, report_only_timer_active=True)
            verification = dict(
                rpm_sha256="0" * 64, manifest_sha256=MANIFEST_SHA,
                signer_primary_fingerprint=FINGERPRINT, result="verified",
            )
            output = root / "updater-audit.json"
            with (
                patch.object(intake, "guarded_units", return_value=checks),
                patch.object(intake, "packages", return_value="2" * 64),
                patch.object(intake, "run", return_value=json.dumps(verification)) as verify,
            ):
                intake.audit(root, root / "release.asc", identity, output)
            result = json.loads(output.read_text())
            self.assertEqual(result["contracts"], dict(checks, no_package_writes=True))
            self.assertEqual(result["rpm_sha256"], "0" * 64)
            self.assertEqual(result["manifest_sha256"], MANIFEST_SHA)
            self.assertEqual(result["relay_revision"], "b" * 40)
            self.assertIn("verify", verify.call_args.args[0])

    def test_verifier_and_inventory_drift_fail_before_receipt(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            identity = root / "identity.json"
            identity.write_text(json.dumps({
                "profile": PROFILE, "fingerprint": FINGERPRINT, "relay_revision": "b" * 40
            }))
            (root / "manifest.json").write_text(MANIFEST)
            result = root / "updater-audit.json"
            verified = dict(
                rpm_sha256="0" * 64, manifest_sha256=MANIFEST_SHA,
                signer_primary_fingerprint=FINGERPRINT, result="verified",
            )
            checks = dict(legacy_writer_inactive=True, report_only_timer_active=True)
            with patch.object(intake, "guarded_units", return_value=checks):
                for verification, inventories, error in (
                    ({**verified, "signer_primary_fingerprint": "B" * 40}, ["one"], "fingerprint"),
                    ({**verified, "manifest_sha256": "1" * 64}, ["one"], "staged manifest changed"),
                    (verified, ["one", "two"], "changed during report"),
                ):
                    with (
                        self.subTest(error=error),
                        patch.object(intake, "packages", side_effect=inventories),
                        patch.object(intake, "run", return_value=json.dumps(verification)),
                        self.assertRaisesRegex(ValueError, error),
                    ):
                        intake.audit(root, root / "release.asc", identity, result)
                    self.assertFalse(result.exists())

    def test_active_writer_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            guard = Path(root) / "override.conf"
            guard.write_text(intake.GUARD_CONTENT)
            with (
                patch.object(intake, "GUARD", guard),
                patch.object(intake, "unit_state", side_effect=[
                    {"ActiveState": "activating", "ExecStart": "path=/usr/bin/false "},
                    {"ActiveState": "inactive", "UnitFileState": "disabled"},
                    {"ActiveState": "active", "UnitFileState": "enabled"},
                    {"ExecStart": "argv[]=/usr/bin/python3 -B /opt/chatmail-runtime-intake/scripts/runtime_intake.py "},
                ]),
                self.assertRaisesRegex(ValueError, "failed readback"),
            ):
                intake.guarded_units()


class MigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.state = root / "migration.json"
        self.guard = root / "dropin" / "override.conf"
        for name, value in (("STATE", self.state), ("GUARD", self.guard)):
            context = patch.object(migration, name, value)
            context.start()
            self.addCleanup(context.stop)

    def test_concurrent_migration_does_not_touch_units(self):
        root = self.state.parent
        with (
            patch.object(migration.os, "geteuid", return_value=0),
            patch.dict(migration.os.environ),
            patch.object(migration, "LOCK", root / "migration.lock"),
            patch.object(sys, "argv", ["migrate-runtime-intake.py", "apply"]),
            patch.object(sys, "stderr", new_callable=io.StringIO) as errors,
            patch.object(migration.fcntl, "flock", side_effect=BlockingIOError),
            patch.object(migration, "apply") as apply,
        ):
            self.assertEqual(migration.main(), 1)
        apply.assert_not_called()
        self.assertIn("another updater migration", errors.getvalue())

    def test_refuses_running_legacy_before_any_mutation(self):
        state = {
            "LoadState": "loaded",
            "FragmentPath": str(migration.UNIT_DIR / intake.LEGACY_SERVICE),
            "ExecStart": f"path={intake.LEGACY_WRITER} ",
            "ActiveState": "activating",
        }
        with (
            patch.object(migration, "unit_state", return_value=state),
            patch.object(migration, "systemctl") as control,
            self.assertRaisesRegex(ValueError, "legacy service is running"),
        ):
            migration.apply()
        control.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_guard_before_new_timer_and_explicit_restore(self):
        original = dict(version=1, legacy_enabled=True, legacy_active=True)
        calls = []

        def control(*args):
            calls.append(args)
            if args == ("enable", "--now", intake.AUDIT_TIMER):
                self.assertEqual(self.guard.read_text(), intake.GUARD_CONTENT)
                self.assertEqual(json.loads(self.state.read_text()), original)
            if args == ("start", intake.LEGACY_TIMER):
                self.assertFalse(self.guard.exists())

        with (
            patch.object(migration, "plan", return_value=original),
            patch.object(migration, "guarded_units"),
            patch.object(migration, "unit_state", side_effect=[
                {"ActiveState": "inactive"},
                {"ExecStart": f"path={intake.LEGACY_WRITER} "},
                {"UnitFileState": "enabled", "ActiveState": "active"},
            ]),
            patch.object(migration, "systemctl", side_effect=control),
        ):
            migration.apply()
            migration.restore()
        self.assertEqual(calls, [
            ("disable", "--now", intake.LEGACY_TIMER), ("daemon-reload",),
            ("enable", "--now", intake.AUDIT_TIMER), ("start", intake.AUDIT_SERVICE),
            ("disable", "--now", intake.AUDIT_TIMER), ("stop", intake.AUDIT_SERVICE),
            ("daemon-reload",), ("enable", intake.LEGACY_TIMER), ("start", intake.LEGACY_TIMER),
        ])
        self.assertFalse(self.state.exists())


if __name__ == "__main__":
    unittest.main()
