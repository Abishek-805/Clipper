import base64
import csv
import hashlib
from importlib.metadata import PathDistribution
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tools.runtime_inventory import locked_packages, write_inventory


class RuntimeInventoryTests(unittest.TestCase):
    def test_archives_exact_notices_and_checks_native_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = root / "runtime.lock"
            lock.write_text("demo==1 --hash=sha256:" + "a" * 64)
            info = root / "demo-1.dist-info"
            info.mkdir()
            (info / "METADATA").write_text("Name: demo\nVersion: 1\nLicense-Expression: MIT\n")
            native, notice = root / "video.dll", info / "LICENSE"
            native.write_bytes(b"library")
            notice.write_bytes(b"License\r\n")
            attribution = root / "ThirdPartyNotices.txt"
            attribution.write_bytes(b"Component attribution")
            with (info / "RECORD").open("w", newline="") as records:
                for path in (native, notice, attribution):
                    expected = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).rstrip(b"=")
                    csv.writer(records).writerow([path.relative_to(root).as_posix(), "sha256=" + expected.decode(), path.stat().st_size])
            archive = root / "notices.zip"
            with patch("tools.runtime_inventory.distribution", return_value=PathDistribution(info)):
                write_inventory(lock, archive)
                with ZipFile(archive) as packed:
                    package, = json.loads(packed.read("inventory.json"))["packages"]
                    self.assertEqual(package["native_files"][0]["sha256"], hashlib.sha256(b"library").hexdigest())
                    self.assertEqual({packed.read(record["archive_member"]) for record in package["notices"]},
                                     {b"License\r\n", b"Component attribution"})
                with self.assertRaises(FileExistsError):
                    write_inventory(lock, archive)
                native.write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "differs"):
                    write_inventory(lock, root / "failed.zip")
                self.assertFalse((root / "failed.zip").exists())

    def test_rejects_unpinned_or_duplicate_distributions(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "runtime.lock"
            for content in ("demo>=1", "", ("DE_MO==1 --hash=sha256:" + "a" * 64 + "\n") * 2):
                lock.write_text(content)
                with self.assertRaises(ValueError):
                    locked_packages(lock)
