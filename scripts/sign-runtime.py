#!/usr/bin/env python3
"""Sign a copy of the reviewed private runtime and verify its release identity."""

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import receipt
from runtime_profile import point

FINGERPRINT = re.compile(r"(?:[A-F0-9]{40}|[A-F0-9]{64})")
SHA256 = re.compile(r"[a-f0-9]{64}")
RPM_HEADER_MAGIC = b"\x8e\xad\xe8\x01\0\0\0\0"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def json_write(path, data):
    with path.open("x") as stream:
        stream.write(json.dumps(data, indent=2, sort_keys=True) + "\n")


def read_bundle(root):
    manifest = root / "manifest.json"
    if manifest.is_symlink() or not manifest.is_file():
        raise ValueError("expected a regular build manifest")
    manifest_bytes = manifest.read_bytes()
    data = json.loads(manifest_bytes)
    version = data["version"]
    point(version)
    name = data["rpm"]["name"]
    if (
        data["schema_version"] != 1
        or data["prefix"] != f"/opt/chatmail-dovecot/{version}"
        or data["production_ready"] is not False
        or not re.fullmatch(r"[a-f0-9]{40}", data["source_revision"])
        or not re.fullmatch(
            rf"chatmail-dovecot-runtime-{re.escape(version)}-[0-9]+\.el10\.x86_64\.rpm",
            name,
        )
        or not SHA256.fullmatch(data["rpm"]["sha256"])
    ):
        raise ValueError("invalid private runtime build manifest")
    package = root / "rpms" / name
    if package.parent.is_symlink() or package.is_symlink() or not package.is_file():
        raise ValueError("expected a regular runtime RPM")
    return data, manifest_bytes, package


def run(*args):
    return subprocess.run(
        args,
        env=dict(os.environ, LC_ALL="C"),
        capture_output=True,
        check=True,
        text=True,
        timeout=120,
    ).stdout


def trusted_key(public_key, fingerprint, scratch):
    if not FINGERPRINT.fullmatch(fingerprint):
        raise ValueError("release trust needs a full uppercase primary fingerprint")
    key_file = scratch / "release-key.asc"
    key_bytes = public_key.read_bytes()
    if (
        not key_bytes.startswith(b"-----BEGIN PGP PUBLIC KEY BLOCK-----")
        or not key_bytes.rstrip().endswith(b"-----END PGP PUBLIC KEY BLOCK-----")
        or b"PRIVATE KEY BLOCK" in key_bytes
    ):
        raise ValueError("expected one armored public key export")
    key_file.write_bytes(key_bytes)
    keyring = scratch / "gnupg"
    keyring.mkdir(mode=0o700)
    listing = run(
        "gpg",
        "--no-options",
        "--batch",
        "--homedir",
        str(keyring),
        "--with-colons",
        "--import-options",
        "show-only",
        "--dry-run",
        "--import",
        str(key_file),
    )
    primary = []
    need_fingerprint = False
    for line in listing.splitlines():
        fields = line.split(":")
        if fields[0] in ("sec", "ssb"):
            raise ValueError("release trust input contains secret key material")
        if fields[0] == "pub":
            if fields[1] in ("r", "e", "d", "i"):
                raise ValueError("release primary is revoked, expired, disabled or invalid")
            primary.append(None)
            need_fingerprint = True
        elif fields[0] == "fpr" and need_fingerprint:
            primary[-1] = fields[9]
            need_fingerprint = False
        elif fields[0] == "sub":
            need_fingerprint = False
    if primary != [fingerprint]:
        raise ValueError("release key does not contain exactly the pinned primary")
    return key_file


def require_signed(output):
    # rpmkeys can exit successfully for an unsigned RPM whose digests match.
    # Check explicit validation of a signature and the payload in C locale.
    if not (
        re.search(r"\bSignature(?:, key ID [a-fA-F0-9]+)?: OK\s*$", output, re.M)
        and re.search(r"\bPayload SHA(?:256|512) digest: OK\s*$", output, re.M)
    ):
        raise ValueError("RPM has no verified signature or strong payload digest")


def verify_rpm(package, public_key, fingerprint, scratch):
    key_file = trusted_key(public_key, fingerprint, scratch)
    rpm_db = scratch / "rpmdb"
    rpm_db.mkdir(mode=0o700)
    run("rpm", "--dbpath", str(rpm_db), "--initdb")
    run("rpmkeys", "--dbpath", str(rpm_db), "--import", str(key_file))
    require_signed(
        run("rpmkeys", "--dbpath", str(rpm_db), "--checksig", "--verbose", str(package))
    )


def content_digest(package):
    """Hash the main RPM header and payload, which rpmsign must preserve."""
    with package.open("rb") as stream:
        lead = stream.read(96)
        header = stream.read(16)
        if len(lead) != 96 or not lead.startswith(b"\xed\xab\xee\xdb"):
            raise ValueError("invalid RPM lead")
        if len(header) != 16 or not header.startswith(RPM_HEADER_MAGIC):
            raise ValueError("invalid RPM signature header")
        count, store_size = struct.unpack(">II", header[8:])
        size = count * 16 + store_size
        stream.seek((size + 7) & ~7, os.SEEK_CUR)
        if stream.read(8) != RPM_HEADER_MAGIC:
            raise ValueError("invalid RPM main header")
        stream.seek(-8, os.SEEK_CUR)
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(artifacts, public_key, fingerprint):
    manifest, manifest_bytes, package = read_bundle(artifacts)
    metadata = manifest["rpm"]
    if (
        metadata.get("signed") is not True
        or metadata.get("signer_primary_fingerprint") != fingerprint
        or not SHA256.fullmatch(metadata.get("unsigned_sha256", ""))
        or not SHA256.fullmatch(metadata.get("unsigned_manifest_sha256", ""))
        or metadata["sha256"] == metadata["unsigned_sha256"]
    ):
        raise ValueError("runtime manifest is missing verified signing lineage")
    unsigned_manifest = artifacts / "unsigned-manifest.json"
    if unsigned_manifest.is_symlink() or not unsigned_manifest.is_file():
        raise ValueError("expected a regular unsigned build manifest")
    unsigned_bytes = unsigned_manifest.read_bytes()
    if (
        hashlib.sha256(unsigned_bytes).hexdigest()
        != metadata["unsigned_manifest_sha256"]
    ):
        raise ValueError("unsigned build manifest differs from signing lineage")
    original = json.loads(unsigned_bytes)
    if (
        original["rpm"] != {
            "name": metadata["name"],
            "sha256": metadata["unsigned_sha256"],
            "signed": False,
        }
        or (original | {"rpm": metadata}) != manifest
    ):
        raise ValueError("signed and unsigned build lineage differ")
    with tempfile.TemporaryDirectory(prefix="chatmail-rpm-verify-") as work:
        scratch = Path(work)
        snapshot = scratch / package.name
        shutil.copyfile(package, snapshot)
        if digest(snapshot) != metadata["sha256"]:
            raise ValueError("signed RPM differs from its manifest")
        verify_rpm(snapshot, public_key, fingerprint, scratch)
    return {
        "schema_version": 1,
        "rpm_sha256": metadata["sha256"],
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "unsigned_rpm_sha256": metadata["unsigned_sha256"],
        "unsigned_manifest_sha256": metadata["unsigned_manifest_sha256"],
        "signer_primary_fingerprint": fingerprint,
        "result": "verified",
    }


def sign(source, destination, public_key, fingerprint):
    manifest, manifest_bytes, package = read_bundle(source)
    if manifest["rpm"] != {
        "name": package.name,
        "sha256": manifest["rpm"]["sha256"],
        "signed": False,
    }:
        raise ValueError("signing requires an original unsigned build manifest")
    with tempfile.TemporaryDirectory(prefix="sign-", dir=destination) as work:
        scratch = Path(work)
        key_file = trusted_key(public_key, fingerprint, scratch)
        (scratch / "rpms").mkdir()
        signed_rpm = scratch / "rpms" / package.name
        shutil.copyfile(package, signed_rpm)
        unsigned_digest = digest(signed_rpm)
        if unsigned_digest != manifest["rpm"]["sha256"]:
            raise ValueError("unsigned RPM differs from the reviewed manifest")
        if re.search(
            r"\bSignature\b",
            run("rpmkeys", "--checksig", "--verbose", str(signed_rpm)),
        ):
            raise ValueError("the input RPM already contains a signature")
        content = content_digest(signed_rpm)
        run(
            "rpmsign",
            "--define",
            f"_gpg_name {fingerprint}",
            "--define",
            f"_openpgp_sign_id {fingerprint}",
            "--addsign",
            str(signed_rpm),
        )
        if content_digest(signed_rpm) != content:
            raise ValueError("RPM header or payload changed while signing")
        manifest["rpm"].update(
            sha256=digest(signed_rpm),
            signed=True,
            signer_primary_fingerprint=fingerprint,
            unsigned_sha256=unsigned_digest,
            unsigned_manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        )
        (scratch / "unsigned-manifest.json").write_bytes(manifest_bytes)
        json_write(scratch / "manifest.json", manifest)
        result = verify(scratch, key_file, fingerprint)
        json_write(scratch / "signing-receipt.json", result)
        for name in (
            "rpms", "unsigned-manifest.json", "manifest.json", "signing-receipt.json"
        ):
            (scratch / name).rename(destination / name)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("sign", "verify"))
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--public-key", type=Path, required=True)
    parser.add_argument("--fingerprint", required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if (args.operation == "sign") != bool(args.output):
        parser.error("--output is required for sign and unavailable for verify")
    try:
        if args.operation == "sign":
            args.output.mkdir(mode=0o700)
            os.environ["ARTIFACT_DIR"] = str(args.output)
            try:
                result = sign(args.artifacts, args.output, args.public_key, args.fingerprint)
            except Exception as error:
                receipt.event("runtime24-sign", "fail", type(error).__name__)
                raise
            receipt.event("runtime24-sign", "ok", "exact signed RPM authenticated")
        else:
            result = verify(args.artifacts, args.public_key, args.fingerprint)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (
        OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError
    ) as error:
        # A subprocess may print local configuration or untrusted key details.
        detail = str(error) if type(error) is ValueError else type(error).__name__
        print(f"runtime24-{args.operation} failed: {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
