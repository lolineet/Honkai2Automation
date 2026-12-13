from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError
from zipfile import ZipFile

from hka import updater
from hka.update_worker import PACKAGE_ITEMS, install


def release_data(tag="v0.1.12", content=b"update"):
    return json.dumps({"tag_name": tag, "assets": [{
        "state": "uploaded", "size": len(content), "digest": f"sha256:{sha256(content).hexdigest()}",
        "browser_download_url": f"https://github.com/{updater.REPO}/releases/download/{tag}/{updater.ARCHIVE}.zip",
    }]}).encode()


def write_package(path, extra=None):
    entries = {
        "hka/__init__.py": '__version__ = "0.1.12"\n',
        "runtime/python.exe": "python", "runtime/pythonw.exe": "pythonw", "platform-tools/adb.exe": "adb",
    }
    entries.update(dict.fromkeys(PACKAGE_ITEMS - {"hka", "runtime", "platform-tools"}, "file"))
    if extra:
        entries.update(extra)
    with ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(f"{updater.ARCHIVE}/{name}", data)


class UpdaterTests(unittest.TestCase):
    def test_direct_check_prefers_github_and_skips_current_release(self):
        with patch.object(updater, "open_url", return_value=BytesIO(release_data("v0.1.11"))) as open_url:
            self.assertIsNone(updater.check_release("0.1.11"))
        self.assertFalse(open_url.call_args.kwargs["proxy"])
        open_url.assert_called_once()

    def test_check_uses_proxy_on_failure(self):
        with patch.object(updater, "open_url", side_effect=[URLError("offline"), BytesIO(release_data())]) as open_url:
            release = updater.check_release("0.1.9")
        self.assertTrue(release.via_proxy)
        self.assertEqual(release.version, "0.1.12")
        self.assertEqual([call.kwargs["proxy"] for call in open_url.call_args_list], [False, True])

    def test_download_uses_alternate_route_and_requires_matching_checksum(self):
        release = updater.Release("0.1.12", "https://example.invalid", sha256(b"valid").hexdigest(), 5, False)
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "update.zip"
            with patch.object(updater, "open_url", side_effect=[BytesIO(b"wrong"), BytesIO(b"valid")]) as open_url:
                updater.download(release, target)
            self.assertEqual([call.kwargs["proxy"] for call in open_url.call_args_list], [False, True])
            self.assertEqual(target.read_bytes(), b"valid")
            with patch.object(updater, "open_url", side_effect=[BytesIO(b"wrong"), BytesIO(b"wrong")]):
                with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                    updater.download(release, target)

    def test_unpack_rejects_traversal_before_writing_files(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            archive = base / "update.zip"
            write_package(archive, {"hka/../config.json": "malicious"})
            with self.assertRaises(ValueError):
                updater.unpack(archive, base / "payload", "0.1.12")
            self.assertFalse((base / "payload").exists())

    def test_install_preserves_user_data(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            staging = root / "staging"
            staging.mkdir()
            archive = staging / "update.zip"
            write_package(archive)
            updater.unpack(archive, staging / "payload", "0.1.12")
            (root / "config.json").write_text("user config")
            (root / "state.json").write_text("user state")
            (root / "templates").mkdir()
            (root / "runs").mkdir()
            (root / "README.md").write_text("old readme")
            install(root, staging)
            self.assertEqual((root / "config.json").read_text(), "user config")
            self.assertEqual((root / "state.json").read_text(), "user state")
            self.assertTrue((root / "templates").is_dir())
            self.assertTrue((root / "runs").is_dir())
            self.assertEqual((staging / "backup" / "README.md").read_text(), "old readme")
            self.assertEqual((root / "README.md").read_text(), "file")

    def test_failed_install_restores_previous_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            staging = root / "staging"
            payload = staging / "payload"
            payload.mkdir(parents=True)
            (root / "BUILD.json").write_text("old build")
            (payload / "BUILD.json").write_text("new build")
            # The first file move succeeds and the next staged file is missing.
            with self.assertRaises(OSError):
                install(root, staging)
            self.assertEqual((root / "BUILD.json").read_text(), "old build")
            self.assertEqual((payload / "BUILD.json").read_text(), "new build")

    def test_declining_update_never_downloads_or_installs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "BUILD.json").touch()
            (root / "runtime").mkdir()
            (root / "runtime" / "python.exe").touch()
            release = updater.Release("0.1.12", "https://example.invalid", "0" * 64, 1, False)
            with patch.object(updater, "check_release", return_value=release), \
                 patch.object(updater, "message", return_value=False) as message, \
                 patch.object(updater, "stage_update") as stage_update:
                self.assertFalse(updater.offer_update(root))
            message.assert_called_once()
            stage_update.assert_not_called()
