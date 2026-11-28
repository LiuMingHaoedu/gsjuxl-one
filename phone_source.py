#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
手机文件访问（Android / ADB）
=============================

Windows 把手机当作 MTP 便携设备，没有盘符，普通程序拿不到可用的文件系统路径。
这里改为通过 adb 访问手机：

  * 浏览手机目录；
  * 把手机文件夹里的 TXT 导入到电脑；
  * 直接读取手机里的 TXT 做违禁词检测（tar 流式传输，不落地）；
  * 把达标文件移动到手机上的隔离区（可恢复，不永久删除）。

adb 查找顺序：程序目录 platform-tools（安装包内置）/ tools\\adb /
%APPDATA%\\小工作箱\\platform-tools / PATH。
"""

from __future__ import annotations

import csv
import os
import posixpath
import shutil
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Iterator, Sequence

import word_checker as wc
from novel_merger import OperationCancelled, decode_txt

PHONE_PREFIX = "手机:"
ADB_DOWNLOAD_PAGE = "https://developer.android.com/tools/releases/platform-tools"

Progress = Callable[[int, int, str], None]
Cancel = Callable[[], bool]

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class PhoneError(RuntimeError):
    """手机相关的可读错误，界面直接展示。"""


# ----------------------------------------------------------------------
# 路径约定
# ----------------------------------------------------------------------
def is_phone_path(value: str) -> bool:
    return value.strip().startswith(PHONE_PREFIX)


def remote_of(value: str) -> str:
    return value.strip()[len(PHONE_PREFIX):].strip()


def phone_path(remote: str) -> str:
    return PHONE_PREFIX + remote


def parent_of(remote: str) -> str:
    parent = posixpath.dirname(remote.rstrip("/"))
    return parent or "/"


def join_remote(base: str, name: str) -> str:
    return posixpath.join(base.rstrip("/") or "/", name)


# 只把用户存储当作可浏览范围：手机根目录 /、/system、/vendor 等没有意义。
_SDCARD = "/sdcard"
_ALIASES = ("/storage/emulated/0", "/storage/self/primary")

_LOCATION_LABELS = {
    "/sdcard": "内部存储",
    "/sdcard/Download": "下载",
    "/sdcard/DCIM": "相机",
    "/sdcard/Pictures": "相册",
    "/sdcard/Movies": "视频",
    "/sdcard/Music": "音乐",
    "/sdcard/Documents": "文档",
}


def normalize_dir(remote: str) -> str:
    """把各种写法收敛到 /sdcard 下的用户存储路径。"""
    text = (remote or "").strip()
    if not text:
        return _SDCARD
    if not text.startswith("/"):
        text = "/" + text
    path = posixpath.normpath(text)
    for alias in _ALIASES:
        if path == alias:
            return _SDCARD
        if path.startswith(alias + "/"):
            path = _SDCARD + path[len(alias):]
            break
    if path == _SDCARD or path.startswith(_SDCARD + "/"):
        return path
    return _SDCARD


def display_label(remote: str) -> str:
    return _LOCATION_LABELS.get(remote.rstrip("/") or "/", "")


# ----------------------------------------------------------------------
# adb 定位
# ----------------------------------------------------------------------
def app_data_dir() -> Path:
    base = os.environ.get("APPDATA")
    root = Path(base) if base else Path.home() / "AppData" / "Roaming"
    return root / "小工作箱"


def adb_candidates() -> list[Path]:
    dirs: list[Path] = []
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent)
    dirs.append(Path(__file__).resolve().parent)

    found: list[Path] = []
    for base in dirs:
        found.append(base / "platform-tools" / "adb.exe")
        found.append(base / "tools" / "adb" / "adb.exe")
    found.append(app_data_dir() / "platform-tools" / "adb.exe")
    on_path = shutil.which("adb")
    if on_path:
        found.append(Path(on_path))
    return found


def find_adb() -> Path | None:
    for candidate in adb_candidates():
        if candidate.exists():
            return candidate
    return None


def adb_hint() -> str:
    return (
        "没有找到 adb。\n\n"
        "可以把 Android platform-tools 解压后放到：\n"
        f"{app_data_dir() / 'platform-tools'}\n\n"
        "下载：\n"
        f"{ADB_DOWNLOAD_PAGE}"
    )


# ----------------------------------------------------------------------
# 命令执行
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class Device:
    serial: str
    state: str
    model: str = ""
    market_name: str = ""

    @property
    def title(self) -> str:
        label = self.market_name or self.model or "Android 手机"
        if self.market_name and self.model:
            return f"{label}（{self.model}）"
        return f"{label}（{self.serial}）"


def _run(adb: Path, args: Sequence[str], *, timeout: float | None = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [str(adb), *args], capture_output=True, timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
    except FileNotFoundError as exc:
        raise PhoneError("找不到 adb.exe，请确认 platform-tools 是否完整。") from exc
    except subprocess.TimeoutExpired as exc:
        raise PhoneError("adb 响应超时，请重新插拔数据线后再试。") from exc


def _quote(path: str) -> str:
    return "'" + path.replace("'", "'\\''") + "'"


def _sh(adb: Path, command: str, *, timeout: float | None = 60) -> str:
    proc = _run(adb, ["shell", command], timeout=timeout)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        detail = detail or proc.stdout.decode("utf-8", "replace").strip()
        raise PhoneError(detail or f"adb 命令失败（返回码 {proc.returncode}）")
    return proc.stdout.decode("utf-8", "replace")


def list_devices(adb: Path) -> list[Device]:
    proc = _run(adb, ["devices", "-l"], timeout=20)
    devices: list[Device] = []
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        info: dict[str, str] = {}
        for part in parts[2:]:
            key, _, value = part.partition(":")
            if value:
                info[key] = value
        devices.append(Device(serial=parts[0], state=parts[1], model=info.get("model", "")))
    return devices


_MARKET_PROPS = (
    "ro.vivo.market.name",
    "ro.product.marketname",
    "ro.product.odm.marketname",
    "ro.product.vendor.marketname",
)


def _market_name(adb: Path, serial: str) -> str:
    for prop in _MARKET_PROPS:
        try:
            proc = _run(adb, ["-s", serial, "shell", f"getprop {prop}"], timeout=10)
        except PhoneError:
            return ""
        if proc.returncode != 0:
            continue
        value = proc.stdout.decode("utf-8", "replace").strip()
        if value:
            return value
    return ""


def require_device(adb: Path) -> Device:
    devices = list_devices(adb)
    ready = [item for item in devices if item.state == "device"]
    if len(ready) > 1:
        raise PhoneError("检测到多台手机/模拟器，请只保留一台再试。")
    if ready:
        chosen = ready[0]
        market = _market_name(adb, chosen.serial)
        return Device(chosen.serial, chosen.state, chosen.model, market)
    if any(item.state == "unauthorized" for item in devices):
        raise PhoneError(
            "手机已连上，但还没授权这台电脑。\n\n"
            "请在手机屏幕上点“允许 USB 调试”，然后重试。"
        )
    if any(item.state == "offline" for item in devices):
        raise PhoneError("手机处于离线状态，请重新插拔数据线后再试。")
    raise PhoneError(
        "没有检测到手机。\n\n"
        "1. 用数据线连接电脑；\n"
        "2. 手机通知栏选择“传输文件 (MTP)”；\n"
        "3. 开发者选项里打开“USB 调试”，并在手机上允许本电脑。"
    )


# ----------------------------------------------------------------------
# 浏览
# ----------------------------------------------------------------------
def dir_exists(adb: Path, remote: str) -> bool:
    proc = _run(adb, ["shell", f"[ -d {_quote(remote)} ]"])
    return proc.returncode == 0


_QUICK_LOCATIONS = (
    ("/sdcard", "内部存储"),
    ("/sdcard/Download", "下载"),
    ("/sdcard/DCIM", "相机"),
    ("/sdcard/我的文件", "我的文件"),
)


def quick_locations(adb: Path) -> list[tuple[str, str]]:
    """常用位置；只返回手机上真实存在的文件夹。"""
    found: list[tuple[str, str]] = []
    for path, label in _QUICK_LOCATIONS:
        try:
            if path == "/sdcard" or dir_exists(adb, path):
                found.append((path, label))
        except PhoneError:
            break
    return found


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def _name_key(name: str) -> tuple[int, str]:
    """中文（用户自己的）文件夹排在前面，系统英文目录靠后。"""
    return (0 if _has_cjk(name) else 1, name.casefold())


def list_dirs(adb: Path, remote: str) -> list[str]:
    output = _sh(adb, f"ls -p {_quote(remote)}", timeout=30)
    names: list[str] = []
    for line in output.splitlines():
        line = line.strip("\r")
        if not line or line in {".", ".."}:
            continue
        if line.endswith("/"):
            names.append(line[:-1])
    return sorted(names, key=_name_key)


def _find_expr(remote: str, recursive: bool) -> str:
    depth = "" if recursive else "-maxdepth 1 "
    return (
        f"find {_quote(remote)} {depth}-type f "
        "\\( -name '*.txt' -o -name '*.TXT' \\)"
    )


def count_txt(adb: Path, remote: str, recursive: bool) -> int:
    output = _sh(adb, f"{_find_expr(remote, recursive)} | wc -l", timeout=300)
    try:
        return int(output.strip() or 0)
    except ValueError:
        return 0


def _iter_members(adb: Path, remote: str, recursive: bool,
                  cancel: Cancel | None = None) -> Iterator[tuple[str, bytes]]:
    command = (
        f"cd {_quote(remote)} && {_find_expr('.', recursive)} -print0 "
        "| tar -cf - --null -T -"
    )
    try:
        proc = subprocess.Popen(
            [str(adb), "exec-out", "sh", "-c", command],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=_CREATE_NO_WINDOW,
        )
    except FileNotFoundError as exc:
        raise PhoneError("找不到 adb.exe，请确认 platform-tools 是否完整。") from exc
    try:
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|*") as archive:
                for member in archive:
                    if not member.isfile():
                        continue
                    if cancel and cancel():
                        raise OperationCancelled()
                    handle = archive.extractfile(member)
                    if handle is None:
                        continue
                    yield member.name, handle.read()
        except tarfile.ReadError as exc:
            raise PhoneError("读取手机文件流失败，可能是文件夹为空或连接中断。") from exc
    finally:
        try:
            proc.stdout.close()
        except Exception:  # noqa: BLE001
            pass
        if proc.poll() is None:
            proc.kill()
        try:
            proc.stderr.close()
        except Exception:  # noqa: BLE001
            pass
        proc.wait()


def iter_txt(adb: Path, remote: str, recursive: bool,
             cancel: Cancel | None = None) -> Iterator[tuple[str, str, bytes]]:
    """逐个产出 (手机绝对路径, 相对路径, 文件内容)。"""
    root = remote.rstrip("/") or "/"
    for name, data in _iter_members(adb, root, recursive, cancel):
        rel = name[2:] if name.startswith("./") else name
        yield posixpath.join(root, rel), rel, data


# ----------------------------------------------------------------------
# 检测
# ----------------------------------------------------------------------
def scan_phone(
    remote: str,
    words_file: Path,
    *,
    report_file: Path | None = None,
    summary_file: Path | None = None,
    recursive: bool = True,
    ignore_case: bool = True,
    delete_threshold: int = 1,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
) -> wc.CheckResult:
    adb = find_adb()
    if adb is None:
        raise PhoneError(adb_hint())
    require_device(adb)
    total = count_txt(adb, remote, recursive)
    if total == 0:
        raise ValueError("手机上的这个文件夹里没有找到 TXT 文件。")

    started = time.monotonic()
    words = wc.load_words(words_file)
    pattern, canonical = wc.build_pattern(words, ignore_case)

    matched: list[wc.FileHits] = []
    skipped: list[tuple[Path, str]] = []
    scanned = 0
    index = 0
    for phone_file, _rel, data in iter_txt(adb, remote, recursive, cancel):
        index += 1
        if progress:
            progress(index, total, posixpath.basename(phone_file))
        try:
            text = decode_txt(data)[0].replace("\x00", "")
            hits = wc.scan_text(text, pattern, canonical, ignore_case, cancel=cancel)
        except OperationCancelled:
            raise
        except (OSError, UnicodeError) as exc:
            skipped.append((PurePosixPath(phone_path(phone_file)), str(exc)))
            continue
        scanned += 1
        if hits:
            matched.append(wc.FileHits(path=PurePosixPath(phone_path(phone_file)), hits=hits))

    result = wc.CheckResult(
        targets=[PurePosixPath(phone_path(remote))],
        scanned=scanned,
        matched=matched,
        skipped=skipped,
        elapsed=time.monotonic() - started,
        report=report_file,
        summary=summary_file,
        threshold=delete_threshold,
    )
    if report_file:
        wc.write_report(report_file, matched)
    if summary_file:
        wc.write_summary(summary_file, result.targets, words_file, result, ignore_case)
    return result


# ----------------------------------------------------------------------
# 隔离（手机内移动）
# ----------------------------------------------------------------------
_LOG_FIELDS = (
    "处理时间", "处理方式", "是否成功", "文件名", "原文件路径",
    "隔离后路径", "命中违禁词", "命中详情", "失败原因",
)


def _row(item: wc.FileHits, status: str, remote: str, destination: str, reason: str) -> dict[str, str]:
    details = "；".join(
        f"{hit.word}：{hit.count} 次，行号：{', '.join(map(str, hit.lines))}"
        for hit in item.hits
    )
    return {
        "处理时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "处理方式": "隔离（手机）",
        "是否成功": status,
        "文件名": posixpath.basename(remote),
        "原文件路径": phone_path(remote),
        "隔离后路径": phone_path(destination) if destination else "",
        "命中违禁词": item.words,
        "命中详情": f"总命中：{item.total} 次；{details}",
        "失败原因": reason,
    }


def _remote_exists(adb: Path, remote: str) -> bool:
    proc = _run(adb, ["shell", f"[ -e {_quote(remote)} ]"])
    return proc.returncode == 0


def _unique_remote(adb: Path, remote: str) -> str:
    if not _remote_exists(adb, remote):
        return remote
    directory, name = posixpath.split(remote)
    stem, suffix = posixpath.splitext(name)
    for index in range(2, 200):
        candidate = posixpath.join(directory, f"{stem} ({index}){suffix}")
        if not _remote_exists(adb, candidate):
            return candidate
    return remote


def quarantine_candidates(
    result: wc.CheckResult,
    adb: Path,
    *,
    quarantine_root: str,
    log_file: Path | None = None,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
) -> list[dict[str, str]]:
    candidates = result.candidates()
    if not candidates:
        return []
    root = remote_of(str(result.targets[0])).rstrip("/")
    records: list[dict[str, str]] = []
    total = len(candidates)
    for index, item in enumerate(candidates, 1):
        if cancel and cancel():
            raise OperationCancelled()
        remote = remote_of(str(item.path))
        if progress:
            progress(index, total, posixpath.basename(remote))
        rel = posixpath.relpath(remote, root)
        if rel.startswith(".."):
            rel = posixpath.basename(remote)
        destination = posixpath.join(quarantine_root, rel)
        try:
            _sh(adb, f"mkdir -p {_quote(posixpath.dirname(destination))}")
            destination = _unique_remote(adb, destination)
            _sh(adb, f"mv {_quote(remote)} {_quote(destination)}")
            records.append(_row(item, "已隔离", remote, destination, ""))
        except PhoneError as exc:
            records.append(_row(item, "失败", remote, destination, str(exc)))

    if log_file and records:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        exists = log_file.exists()
        with log_file.open("a", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=_LOG_FIELDS)
            if not exists:
                writer.writeheader()
            writer.writerows(records)
    return records


# ----------------------------------------------------------------------
# 导入到电脑
# ----------------------------------------------------------------------
_ILLEGAL = '<>:"|?*\r\n\t'
_ILLEGAL_MAP = {ord(ch): "_" for ch in _ILLEGAL}
_RESERVED = {"CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5",
             "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4",
             "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"}


def safe_name(name: str) -> str:
    cleaned = name.translate(_ILLEGAL_MAP).strip().rstrip(".")
    if not cleaned:
        return "未命名"
    if cleaned.split(".")[0].upper() in _RESERVED:
        cleaned = "_" + cleaned
    return cleaned


def _unique_local(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(2, 1000):
        candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
        if not candidate.exists():
            return candidate
    return path


def pull_folder(
    adb: Path,
    remote: str,
    destination: Path,
    *,
    recursive: bool = True,
    progress: Progress | None = None,
    cancel: Cancel | None = None,
) -> int:
    total = count_txt(adb, remote, recursive)
    if total == 0:
        raise ValueError("手机上的这个文件夹里没有找到 TXT 文件。")
    destination.mkdir(parents=True, exist_ok=True)
    count = 0
    for _remote, rel, data in iter_txt(adb, remote, recursive, cancel):
        if cancel and cancel():
            raise OperationCancelled()
        target = destination
        for part in rel.split("/"):
            if part in {"", ".", ".."}:
                continue
            target = target / safe_name(part)
        target.parent.mkdir(parents=True, exist_ok=True)
        target = _unique_local(target)
        target.write_bytes(data)
        count += 1
        if progress:
            progress(count, total, target.name)
    return count


def folder_label(remote: str) -> str:
    label = posixpath.basename(remote.rstrip("/"))
    return label or "手机存储"
