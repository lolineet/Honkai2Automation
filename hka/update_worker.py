"""Install a staged portable update from a separate copy of Python on Windows."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


PACKAGE_ITEMS = {
    "hka", "runtime", "platform-tools", "start_hka.pyw", "打开助手.bat",
    "config.example.json", "LICENSE", "README.md", "DEPENDENCIES.txt", "BUILD.json",
}
STAGING_PREFIX = ".hka-update-"


def install(root: Path, staging: Path) -> None:
    """Replace only package items, restoring the old copy if a move fails."""
    incoming = staging / "payload"
    backup = staging / "backup"
    backup.mkdir()
    moved_old = []
    moved_new = []
    try:
        for name in sorted(PACKAGE_ITEMS):
            current = root / name
            if current.exists() or current.is_symlink():
                os.replace(current, backup / name)
                moved_old.append(name)
            os.replace(incoming / name, current)
            moved_new.append(name)
    except OSError as exc:
        try:
            for name in reversed(moved_new):
                os.replace(root / name, incoming / name)
            for name in reversed(moved_old):
                os.replace(backup / name, root / name)
        except OSError as rollback:
            raise RuntimeError(f"无法完整恢复旧版本，备份位于 {backup}") from rollback
        raise OSError("替换文件失败，已恢复旧版本") from exc


def cleanup(root: Path, name: str) -> None:
    original = root / name
    staging = original.resolve()
    if (name != original.name or not name.startswith(STAGING_PREFIX)
            or staging.parent != root.resolve() or staging.name != name
            or not (staging / "cleanup-ready").is_file()):
        return
    for _ in range(8):
        try:
            shutil.rmtree(staging)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.25)


def message(text: str, *, confirm: bool = False) -> bool:
    # MB_SETFOREGROUND | MB_TOPMOST | (MB_YESNO | MB_ICONQUESTION | MB_DEFBUTTON2).
    flags = 0x50000 | (0x124 if confirm else 0x40)
    return ctypes.windll.user32.MessageBoxW(None, text, "HKA 更新", flags) == 6


def run_worker(root: Path, staging: Path) -> None:
    import msvcrt

    done = False
    recoverable = True
    locked = False
    update_log = root / "runs" / "update.log"
    try:
        with (root / "assistant.lock").open("r+b") as lock:
            for _ in range(100):
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    time.sleep(0.2)
            if not locked:
                raise OSError("助手仍在运行，无法替换文件")
            # The original interpreter is still unloading just after releasing
            # its file lock. Allow Windows to release the executable handles.
            time.sleep(0.5)
            install(root, staging)
            done = True
    except (OSError, RuntimeError) as exc:
        recoverable = not isinstance(exc, RuntimeError)
        with update_log.open("a", encoding="utf-8") as log:
            print(f"更新失败：{exc} ({exc.__cause__})", file=log)
        message(f"更新失败：{exc}")

    if recoverable:
        (staging / "cleanup-ready").touch()
    if done or (locked and recoverable):
        try:
            subprocess.Popen([str(root / "runtime" / "pythonw.exe"), "-X", "utf8",
                              str(root / "start_hka.pyw"), "--skip-update-check",
                              "--update-cleanup", staging.name], cwd=root)
        except OSError as exc:
            message(f"无法重新打开助手：{exc}\n请双击「打开助手.bat」启动。")


if __name__ == "__main__":
    run_worker(Path(sys.argv[1]), Path(sys.argv[2]))
