import hashlib
import importlib.util
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location(
    "sign_runtime", ROOT / "scripts/sign-runtime.py"
)
signing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(signing)


class SigningTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.pin = "A" * 40
        self.key = self.root / "key.asc"
        self.key.write_text(
            "-----BEGIN PGP PUBLIC KEY BLOCK-----\n"
            "synthetic payload for mocked GPG\n"
            "-----END PGP PUBLIC KEY BLOCK-----\n"
        )

    def test_only_pinned_primary_is_importable(self):
        fingerprints = [
            (f"pub:-\nfpr:::::::::{self.pin}:\nsub\nfpr:::::::::{'B' * 40}:\n", True),
            (f"pub:-\nfpr:::::::::{'B' * 40}:\nsub\nfpr:::::::::{self.pin}:\n", False),
            (f"pub:-\nfpr:::::::::{self.pin}:\npub:-\nfpr:::::::::{'B' * 40}:\n", False),
        ]
        for index, (listing, expected) in enumerate(fingerprints):
            scratch = self.root / str(index)
            scratch.mkdir()
            with (
                self.subTest(listing=listing),
                patch.object(signing, "run", return_value=listing),
            ):
                if expected:
                    trusted = signing.trusted_key(self.key, self.pin, scratch)
                    self.assertEqual(trusted.read_bytes(), self.key.read_bytes())
                else:
                    with self.assertRaisesRegex(ValueError, "exactly the pinned primary"):
                        signing.trusted_key(self.key, self.pin, scratch)

    def test_secret_or_short_identity_rejected_before_import(self):
        with patch.object(signing, "run") as execute:
            with self.assertRaisesRegex(ValueError, "full uppercase"):
                signing.trusted_key(self.key, self.pin[:16], self.root)
            self.key.write_text("-----BEGIN PGP PRIVATE KEY BLOCK-----\n")
            with self.assertRaisesRegex(ValueError, "armored public key"):
                signing.trusted_key(self.key, self.pin, self.root)
            execute.assert_not_called()

    def test_revoked_release_primary_rejected(self):
        listing = f"pub:r\nfpr:::::::::{self.pin}:\n"
        with patch.object(signing, "run", return_value=listing):
            with self.assertRaisesRegex(ValueError, "revoked"):
                signing.trusted_key(self.key, self.pin, self.root)

    def test_successful_digest_without_signature_is_rejected(self):
        digest = "    Payload SHA256 digest: OK\n"
        signature = "    Header V4 RSA/SHA256 Signature, key ID 1234abcd: "
        signing.require_signed(signature + "OK\n" + digest)
        for result in (digest, signature + "NOKEY\n" + digest, signature + "OK\n"):
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, "no verified"):
                signing.require_signed(result)

    def test_content_hash_excludes_signature_header_only(self):
        package = self.root / "candidate.rpm"
        main = signing.RPM_HEADER_MAGIC + b"main header and payload"
        lead = b"\xed\xab\xee\xdb" + bytes(92)
        for sig in (b"unsigned", b"signed with studio key"):
            header = signing.RPM_HEADER_MAGIC + struct.pack(">II", 0, len(sig))
            package.write_bytes(lead + header + sig + bytes(-len(sig) % 8) + main)
            self.assertEqual(
                signing.content_digest(package), hashlib.sha256(main).hexdigest()
            )
        package.write_bytes(lead + header + sig + bytes(-len(sig) % 8) + main[8:])
        with self.assertRaisesRegex(ValueError, "main header"):
            signing.content_digest(package)

    def signed_fixture(self):
        root = self.root / "bundle"
        (root / "rpms").mkdir(parents=True)
        package = root / "rpms/chatmail-dovecot-runtime-2.4.5-1.el10.x86_64.rpm"
        package.write_bytes(b"signed synthetic payload")
        original = {
            "schema_version": 1,
            "version": "2.4.5",
            "prefix": "/opt/chatmail-dovecot/2.4.5",
            "source_revision": "c" * 40,
            "production_ready": False,
            "rpm": {"name": package.name, "sha256": "a" * 64, "signed": False},
        }
        original_path = root / "unsigned-manifest.json"
        signing.json_write(original_path, original)
        signed = original | {
            "rpm": original["rpm"] | {
                "signed": True,
                "sha256": signing.digest(package),
                "signer_primary_fingerprint": self.pin,
                "unsigned_sha256": original["rpm"]["sha256"],
                "unsigned_manifest_sha256": signing.digest(original_path),
            }
        }
        signing.json_write(root / "manifest.json", signed)
        return root, package, signed

    def test_verified_receipt_binds_snapshot_and_manifests(self):
        root, package, metadata = self.signed_fixture()
        with patch.object(signing, "verify_rpm") as verify_rpm:
            verification = signing.verify(root, self.key, self.pin)
        verify_rpm.assert_called_once()
        self.assertNotEqual(verify_rpm.call_args.args[0], package)
        self.assertEqual(verification["rpm_sha256"], signing.digest(package))
        self.assertEqual(
            verification["manifest_sha256"], signing.digest(root / "manifest.json")
        )
        self.assertEqual(
            verification["unsigned_manifest_sha256"],
            metadata["rpm"]["unsigned_manifest_sha256"],
        )

    def test_altered_artifact_or_lineage_rejected_before_rpmkeys(self):
        root, package, metadata = self.signed_fixture()
        with patch.object(signing, "verify_rpm") as verify_rpm:
            package.write_bytes(b"wrong bytes")
            with self.assertRaisesRegex(ValueError, "signed RPM differs"):
                signing.verify(root, self.key, self.pin)
            metadata["source_revision"] = "d" * 40
            (root / "manifest.json").write_text(json.dumps(metadata))
            with self.assertRaisesRegex(ValueError, "lineage differ"):
                signing.verify(root, self.key, self.pin)
            verify_rpm.assert_not_called()


if __name__ == "__main__":
    unittest.main()
