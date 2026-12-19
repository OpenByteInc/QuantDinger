"""Offline desktop launcher tests. No Docker daemon, accounts or network required."""

import hashlib
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from package import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import state
from bootstrap_env import _read_values

ORIGINAL = "qd0123456789abcdef"
CANDIDATE = "qd1234567890abcdef"
BACKUP = "20261213-100000-abcdef"
PORTS = ("8890", "8889", "5000", "5432", "6379", "29092")


class DesktopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.mounts = self.base / "volumes"
        for name in state.VOLUMES:
            (self.mounts / name).mkdir(parents=True)
        patched = patch.multiple(state, ROOT=self.base, MOUNTS=self.mounts, KIT=ROOT)
        patched.start()
        self.addCleanup(patched.stop)
        self.addCleanup(os.umask, os.umask(0o077))
        state.main("init", ORIGINAL, "6.1.3", *PORTS)
        self.first = self.base / ORIGINAL
        (self.first / "images.yml").write_text("services: {}\n")
        state.main("activate", ORIGINAL)

    def test_initial_settings(self):
        config = _read_values(self.first / ".env")
        self.assertEqual(config["FRONTEND_PORT"], "8890")
        self.assertIn("localhost:8890", config["FRONTEND_URL"])
        self.assertEqual(config["KAFKA_PORT"], "127.0.0.1:29092")
        self.assertEqual(config["BACKEND_TAG"], "6.1.3")
        secrets = [
            config[key]
            for key in (
                "ADMIN_PASSWORD",
                "POSTGRES_PASSWORD",
                "REDIS_PASSWORD",
                "CELERY_REDIS_PASSWORD",
                "SECRET_KEY",
                "CREDENTIAL_ENCRYPTION_KEY",
            )
        ]
        self.assertEqual(len(set(secrets)), 6)
        self.assertTrue(all(len(value) >= 24 for value in secrets))
        self.assertNotEqual(config.get("QD_SANDBOX_ALLOW_NO_LANDLOCK"), "true")
        self.assertIn(
            "container_name: quantdinger-backend",
            (self.first / "compose.yml").read_text(encoding="utf-8"),
        )
        for name in state.VOLUMES:
            self.assertIn(
                f"{ORIGINAL}_{name}", (self.first / "storage.yml").read_text()
            )

    def test_backup_restore_and_upgrade(self):
        original = _read_values(self.first / ".env")
        record = self.mounts / "postgres_data" / "record"
        record.write_bytes(b"test")
        state.main("backup", ORIGINAL, BACKUP)
        with self.assertRaises(ValueError):
            state.main("restore", CANDIDATE, BACKUP)
        record.unlink()
        state.main("restore", CANDIDATE, BACKUP)
        self.assertEqual(record.read_bytes(), b"test")
        state.main("prepare", CANDIDATE, "6.1.5")
        expected = dict(original, BACKEND_TAG="6.1.5")
        self.assertEqual(_read_values(self.base / CANDIDATE / ".env"), expected)
        self.assertEqual((self.base / "current").read_text().strip(), ORIGINAL)
        state.main("activate", CANDIDATE)
        self.assertEqual((self.base / "current").read_text().strip(), CANDIDATE)
        self.assertEqual(original, _read_values(self.first / ".env"))

    def test_upgrade_from_backup_without_research_volumes(self):
        original = _read_values(self.first / ".env")
        record = self.mounts / "postgres_data" / "record"
        record.write_bytes(b"legacy")
        with patch.object(state, "VOLUMES", state.VOLUMES[:5]):
            state.write_storage(self.first)
            state.main("backup", ORIGINAL, BACKUP)
        record.unlink()
        state.main("restore", CANDIDATE, BACKUP)
        state.main("prepare", CANDIDATE, "6.1.5")
        candidate = self.base / CANDIDATE
        self.assertEqual(record.read_bytes(), b"legacy")
        self.assertEqual(_read_values(candidate / ".env"), dict(original, BACKEND_TAG="6.1.5"))
        for volume in state.VOLUMES[5:]:
            self.assertIn(f"{CANDIDATE}_{volume}", (candidate / "storage.yml").read_text())
            self.assertFalse(any((self.mounts / volume).iterdir()))

    def test_refuse_corrupt_or_partial_backups(self):
        state.main("backup", ORIGINAL, BACKUP)
        (self.base / "backups" / BACKUP / "data.tar").write_bytes(b"broken")
        with self.assertRaisesRegex(ValueError, "Damaged backup"):
            state.main("restore", CANDIDATE, BACKUP)
        self.assertFalse((self.base / CANDIDATE).exists())
        self.assertEqual((self.base / "current").read_text().strip(), ORIGINAL)

    def test_reject_invalid_ids_reinitialization_and_unsafe_settings(self):
        for call in (
            ("init", ORIGINAL, "6.1.3", *PORTS),
            ("restore", CANDIDATE, "../a"),
            ("activate", "../test"),
            ("activate", CANDIDATE),
            ("init", CANDIDATE, "6.1.3", *(["8888"] * 6)),
            ("init", CANDIDATE, "latest", *PORTS),
        ):
            with self.assertRaises(ValueError):
                state.main(*call)

    def run_packager(self, *args, check=True):
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/launcher/package.py"), *args],
            cwd=self.base,
            capture_output=True,
            text=True,
            check=check,
        )

    def test_reject_arbitrary_output_before_writing(self):
        with tempfile.TemporaryDirectory(dir=self.base.parent) as other:
            target = Path(other) / "out"
            for args in (
                (os.path.relpath(target, self.base),),
                (str(target),),
                ("assets/launcher", str(target)),
                ("assets/../out",),
            ):
                with self.subTest(args=args):
                    result = self.run_packager(*args, check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Usage:", result.stderr)
                    self.assertFalse(target.exists())
            self.assertFalse((self.base / "assets").exists())
            self.assertFalse((self.base / "QuantDinger-Launcher.zip").exists())

    def test_website_output_rejects_redirected_parent(self):
        try:
            (self.base / "assets").symlink_to(self.mounts, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        result = self.run_packager("assets/launcher", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.mounts / "launcher").exists())

    def test_release_zip(self):
        self.run_packager()
        path = self.base / "QuantDinger-Launcher.zip"
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.run_packager("assets/launcher")
        site = self.base / "assets/launcher"
        self.assertEqual((site / path.name).read_bytes(), path.read_bytes())
        for directory in (self.base, site):
            self.assertEqual(
                (directory / (path.name + ".sha256")).read_text(encoding="ascii"),
                f"{digest}  {path.name}\n",
            )
        with ZipFile(path) as archive:
            names = archive.namelist()
            self.assertNotIn("QuantDinger/.env", names)
            self.assertIn("QuantDinger/.env.example", names)
            for action in ("Start", "Stop", "Update", "Launcher"):
                self.assertIn("QuantDinger/QuantDinger-" + action + ".bat", names)
                mac = archive.getinfo("QuantDinger/QuantDinger-" + action + ".command")
                self.assertTrue((mac.external_attr >> 16) & 0o111)
            app = "QuantDinger/QuantDinger.app/Contents/"
            binary = plistlib.loads(archive.read(app + "Info.plist"))[
                "CFBundleExecutable"
            ]
            self.assertTrue(
                (archive.getinfo(app + "MacOS/" + binary).external_attr >> 16) & 0o111
            )
            for line in (
                archive.read("QuantDinger/scripts/launcher/messages.tsv")
                .decode()
                .splitlines()
            ):
                self.assertEqual(len(line.split("\t")), 3)


if __name__ == "__main__":
    unittest.main()
