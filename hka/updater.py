"""Check GitHub releases and stage updates for the Windows portable launcher."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from http.client import HTTPException
import json
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile

from . import __version__
from .update_worker import PACKAGE_ITEMS, STAGING_PREFIX, message


REPO = "lolineet/Honkai2Automation"
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
PROXY = "https://gh-proxy.com/"
ARCHIVE = "HKA-Windows-x64"
MAX_DOWNLOAD = 512 * 1024 * 1024
MAX_METADATA = 1024 * 1024
CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class Release:
    version: str
    asset_url: str
    sha256: str
    size: int
    via_proxy: bool


def version_parts(text: str) -> tuple[int, ...]:
    match = re.fullmatch(r"v?(\d{1,8})\.(\d{1,8})\.(\d{1,8})", text)
    if not match:
        raise ValueError("版本号格式错误")
    return tuple(map(int, match.groups()))


def open_url(url: str, *, proxy: bool, timeout: float, accept: str):
    request = Request(PROXY + url if proxy else url,
                      headers={"User-Agent": f"HKA/{__version__}", "Accept": accept})
    return urlopen(request, timeout=timeout)


def check_release(current: str = __version__) -> Release | None:
    for proxy in (False, True):
        try:
            with open_url(LATEST, proxy=proxy, timeout=3, accept="application/vnd.github+json") as response:
                body = response.read(MAX_METADATA + 1)
                if len(body) > MAX_METADATA:
                    raise ValueError("GitHub 发布信息过大")
                data = json.loads(body)
                if not isinstance(data, dict) or not isinstance(data.get("tag_name"), str):
                    raise ValueError("未收到 GitHub 发布信息")
                if not isinstance(data.get("assets"), list):
                    raise ValueError("GitHub 发布信息缺少下载文件列表")
        except (OSError, ValueError, HTTPException) as exc:
            if proxy:
                raise RuntimeError("GitHub 和加速代理均无法获取版本信息") from exc
            continue
        if data.get("draft") or data.get("prerelease"):
            return None
        tag = data["tag_name"]
        if version_parts(tag) <= version_parts(current):
            return None
        expected_url = f"https://github.com/{REPO}/releases/download/{tag}/{ARCHIVE}.zip"
        for asset in data["assets"]:
            if not isinstance(asset, dict) or asset.get("browser_download_url") != expected_url:
                continue
            checksum = re.fullmatch(r"sha256:([a-fA-F0-9]{64})", str(asset.get("digest", "")))
            size = asset.get("size")
            if checksum and type(size) is int and 0 < size <= MAX_DOWNLOAD and asset.get("state") == "uploaded":
                return Release(tag.removeprefix("v"), expected_url, checksum[1].lower(), size, proxy)
        raise ValueError("新版缺少可校验的 Windows 免安装包")
    return None


def download(release: Release, target: Path) -> None:
    routes = (True, False) if release.via_proxy else (False, True)
    for proxy in routes:
        try:
            response = open_url(release.asset_url, proxy=proxy, timeout=12, accept="application/octet-stream")
        except (OSError, HTTPException) as exc:
            last_error = exc
            continue
        checksum = hashlib.sha256()
        size = 0
        try:
            with response, target.open("wb") as output:
                while chunk := response.read(CHUNK_SIZE):
                    size += len(chunk)
                    if size > release.size:
                        raise ValueError("下载文件超过发布大小")
                    checksum.update(chunk)
                    output.write(chunk)
            if size != release.size or checksum.hexdigest() != release.sha256:
                raise ValueError("下载文件的大小或 SHA-256 与发布信息不符")
            return
        except (OSError, ValueError, HTTPException) as exc:
            last_error = exc
    raise RuntimeError(f"无法下载并校验新版：{last_error}") from last_error


def unpack(archive: Path, destination: Path, version: str) -> None:
    """Extract just the known portable layout after validating Windows paths."""
    with ZipFile(archive) as package:
        seen = set()
        files = set()
        items = set()
        entries = []
        expanded = 0
        for entry in package.infolist():
            name = entry.orig_filename
            parts = name.removesuffix("/").split("/")
            if name == ARCHIVE + "/" and entry.is_dir():
                continue
            is_link = stat.S_ISLNK(entry.external_attr >> 16)
            if (len(parts) < 2 or parts[0] != ARCHIVE or parts[1] not in PACKAGE_ITEMS or is_link
                    or any(invalid_windows_name(part) for part in parts)):
                raise ValueError("更新包包含未知或不安全的文件路径")
            relative = tuple(parts[1:])
            key = tuple(part.casefold() for part in relative)
            expanded += entry.file_size
            if key in seen or expanded > 4 * MAX_DOWNLOAD:
                raise ValueError("更新包中的文件重复或解压后过大")
            seen.add(key)
            if not entry.is_dir():
                files.add(key)
            items.add(relative[0])
            entries.append((entry, relative))
        required = (
            ("hka", "__init__.py"), ("runtime", "python.exe"), ("runtime", "pythonw.exe"),
            ("platform-tools", "adb.exe"), ("start_hka.pyw",), ("build.json",),
        )
        if items != PACKAGE_ITEMS or any(path not in files for path in required):
            raise ValueError("更新包缺少必要文件")
        for entry, relative in entries:
            output = destination.joinpath(*relative)
            if entry.is_dir():
                output.mkdir(parents=True, exist_ok=True)
            else:
                output.parent.mkdir(parents=True, exist_ok=True)
                with package.open(entry) as source, output.open("xb") as target:
                    shutil.copyfileobj(source, target)
    with (destination / "hka" / "__init__.py").open(encoding="utf-8") as module:
        init = module.read(4096)
    match = re.search(r"""^__version__\s*=\s*["']([^"']+)["']\s*$""", init, re.M)
    if not match or version_parts(match[1]) != version_parts(version):
        raise ValueError("更新包内的版本号与发布信息不符")


def invalid_windows_name(name: str) -> bool:
    return (not name or name[-1] in " ."
            or bool(re.search(r'[\x00-\x1f<>:"/\\|?*]', name))
            or bool(re.fullmatch(r"(?i:con|conin\$|conout\$|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])",
                                 name.split(".", 1)[0])))


def stage_update(root: Path, release: Release) -> None:
    staging = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=root))
    try:
        archive = staging / (ARCHIVE + ".zip")
        download(release, archive)
        unpack(archive, staging / "payload", release.version)
        archive.unlink()
        # Run the installer outside the runtime it is about to replace.
        worker_runtime = staging / "worker-runtime"
        worker_runtime.mkdir()
        for file in (root / "runtime").iterdir():
            if file.is_file():
                shutil.copy2(file, worker_runtime / file.name)
        pth = next(worker_runtime.glob("python*._pth"), None)
        if not pth:
            raise ValueError("当前 Python 运行环境不完整")
        pth.write_text(f"{pth.stem}.zip\n.\n", encoding="ascii")
        worker = staging / "update_worker.py"
        shutil.copy2(Path(__file__).with_name(worker.name), worker)
        subprocess.Popen([str(worker_runtime / "python.exe"), "-X", "utf8", str(worker),
                          str(root), str(staging)], cwd=staging, creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception:
        if staging.resolve().parent == root.resolve():
            shutil.rmtree(staging, ignore_errors=True)
        raise


def offer_update(root: Path) -> bool:
    """Return true when the caller should exit and let the updater take over."""
    if not ((root / "BUILD.json").is_file() and (root / "runtime" / "python.exe").is_file()):
        return False
    try:
        release = check_release()
    except (RuntimeError, ValueError) as exc:
        print(f"更新检查未完成：{exc}", flush=True)
        return False
    if not release:
        return False
    source = "\n本次版本信息通过 gh-proxy.com 获取。" if release.via_proxy else ""
    if not message(f"发现新版本 v{release.version}（当前 v{__version__}）。{source}\n\n"
                   "是否下载并更新？更新后会自动重新打开助手。", confirm=True):
        return False
    print(f"正在下载并校验 v{release.version}，请稍候。", flush=True)
    try:
        stage_update(root, release)
    except (OSError, RuntimeError, ValueError, BadZipFile) as exc:
        message(f"更新失败：{exc}\n将继续打开当前版本。")
        return False
    return True
