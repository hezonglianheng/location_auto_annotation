#!/usr/bin/env python3
# encoding: utf8
"""extract 判定对比的输入发现、文件读取与输出目录发布辅助。"""

from __future__ import annotations

from datetime import datetime
import errno
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Sequence

if __package__:
    from .candidate_stats import CandidateStatsAccumulator
    from .verdict_compare_common import (
        ANALYZE_RESULTS_DIR,
        COMPARISON_DIR_NAME,
        CSV_GLOB,
        DATE_RE,
        LABEL_PREFIX_RE,
        RESULTS_DIR,
        SUMMARY_FILENAME,
    )
    from .verdict_compare_jsonl import SentenceRecord, read_jsonl_rows
    from .verdict_compare_models import LoadedFile, VerdictRow
    from .verdict_compare_rows import read_csv_rows
else:
    from candidate_stats import CandidateStatsAccumulator
    from verdict_compare_common import (
        ANALYZE_RESULTS_DIR,
        COMPARISON_DIR_NAME,
        CSV_GLOB,
        DATE_RE,
        LABEL_PREFIX_RE,
        RESULTS_DIR,
        SUMMARY_FILENAME,
    )
    from verdict_compare_jsonl import SentenceRecord, read_jsonl_rows
    from verdict_compare_models import LoadedFile, VerdictRow
    from verdict_compare_rows import read_csv_rows

def _same_file(left: Path, right: Path) -> bool:
    try:
        if left.resolve() == right.resolve():
            return True
        return left.samefile(right)
    except (FileNotFoundError, OSError, RuntimeError):
        # resolve() 可能遇到符号链接环（RuntimeError），samefile 可能遇到悬空链接。
        return False


def latest_two_csv(results_dir: str | Path | None = None) -> tuple[Path, Path]:
    """按文件名日期取最新两份 CSV；日期相同再按文件名兜底。"""
    directory = Path(results_dir) if results_dir is not None else RESULTS_DIR
    candidates = list(directory.glob(CSV_GLOB))

    def sort_key(path: Path) -> tuple[str, str]:
        match = DATE_RE.search(path.name)
        return (match.group(1) if match else "", path.name)

    candidates.sort(key=sort_key)
    if len(candidates) < 2:
        raise FileNotFoundError(
            f"在 {directory} 下找到 {len(candidates)} 份 {CSV_GLOB}，至少需要两份；"
            "请显式传入左右两个结果文件"
        )
    return candidates[-2], candidates[-1]


def discover_csv_files(results_dir: str | Path | None = None) -> list[Path]:
    """发现结果目录下全部筛选 CSV，按文件名日期、再按文件名排序。"""
    directory = Path(results_dir) if results_dir is not None else RESULTS_DIR
    candidates = list(directory.glob(CSV_GLOB))

    def sort_key(path: Path) -> tuple[str, str]:
        match = DATE_RE.search(path.name)
        return (match.group(1) if match else "", path.name)

    return sorted(candidates, key=sort_key)


def select_latest_csvs(
    count: int, results_dir: str | Path | None = None
) -> list[Path]:
    """取最新 ``count`` 份 CSV；不足时报错而不是静默少选。"""
    if count < 2:
        raise ValueError("--latest 至少为 2")
    candidates = discover_csv_files(results_dir)
    if len(candidates) < count:
        raise FileNotFoundError(
            f"只找到 {len(candidates)} 份 {CSV_GLOB}，少于 --latest {count}"
        )
    return candidates[-count:]


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节数截断，且不切断多字节字符。"""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    raw = raw[:max_bytes]
    while raw:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raw = raw[:-1]
    return ""


def _file_label(path: Path, index: int) -> str:
    """生成稳定、可读、可作为文件名的输入标签。

    标签按 UTF-8 字节数截断：文件名上限是 255 字节而不是 255 个字符，中文
    文件名按字符截断仍可能让 ``pair_csv_name()`` 超过上限。
    """
    name = path.name
    for suffix in (".screening_verdicts.csv", ".jsonl", ".csv"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    name = LABEL_PREFIX_RE.sub("", name)
    name = re.sub(r"[^\w.-]+", "_", name, flags=re.UNICODE).strip("._-")
    # 左右标签 + "__vs__" + ".csv" 控制在 220 字节以内，给文件系统留足余量。
    name = _truncate_utf8(name, 100)
    if not name:
        name = f"file_{index:02d}"
    return f"{index:02d}_{name}"
def _unique_default_output_dir() -> Path:
    base = ANALYZE_RESULTS_DIR / COMPARISON_DIR_NAME
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = base / stamp
    suffix = 1
    while target.exists():
        target = base / f"{stamp}_{suffix:02d}"
        suffix += 1
    return target


def plan_output_dir(output_dir: str | Path | None) -> Path:
    """确定输出目录；显式目录必须尚不存在，避免覆盖已有结果。"""
    target = Path(output_dir) if output_dir else _unique_default_output_dir()
    if target.exists() or target.is_symlink():
        raise ValueError(f"输出目录已存在：{target}；请换一个新目录或删除旧目录")
    return target


def make_staging_dir(target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    return Path(
        tempfile.mkdtemp(prefix=f".{target.name}.", dir=target.parent)
    )


def _rename_noreplace(staging_dir: Path, target_dir: Path) -> bool:
    """Linux 下用 renameat2(RENAME_NOREPLACE) 原子发布目录。

    返回 False 表示当前平台/文件系统不支持该标志，调用方需走降级路径。
    目标已存在（包括空目录、悬空符号链接）时原子失败，不会替换。
    """
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is None:
            return False
        renameat2.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameat2.restype = ctypes.c_int
        result = renameat2(
            -100,  # AT_FDCWD
            os.fsencode(staging_dir),
            -100,
            os.fsencode(target_dir),
            1,  # RENAME_NOREPLACE
        )
        if result == 0:
            return True
        error = ctypes.get_errno()
        if error in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            return False
        if error == errno.EEXIST:
            raise FileExistsError(
                error, os.strerror(error), str(target_dir)
            )
        raise OSError(error, os.strerror(error), str(target_dir))
    except OSError:
        raise
    except Exception:
        # ctypes 不可用或平台差异：退回可移植路径。
        return False


def publish_output_dir(staging_dir: Path, target_dir: Path) -> None:
    """发布输出目录，确保不会替换已有目录。

    优先使用 Linux ``renameat2(RENAME_NOREPLACE)`` 一次原子重命名。平台不支持时
    降级为：先用 ``os.mkdir(target)`` 占位，再逐个移入文件，最后移动
    ``summary.md`` 作为完成标志；中途失败会删除本次创建的目标目录和暂存目录。
    """
    if _rename_noreplace(staging_dir, target_dir):
        return
    os.mkdir(target_dir)
    try:
        entries = sorted(staging_dir.iterdir(), key=lambda item: item.name)
        # summary.md 最后移动：外部看到它时，其余 pair CSV 已经就位。
        entries.sort(key=lambda item: item.name == SUMMARY_FILENAME)
        for entry in entries:
            os.replace(entry, target_dir / entry.name)
        staging_dir.rmdir()
    except BaseException:
        shutil.rmtree(target_dir, ignore_errors=True)
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def resolve_input_paths(
    inputs: Sequence[str],
    latest: int | None,
    max_files: int,
) -> tuple[list[Path], str]:
    if inputs:
        if latest is not None:
            raise ValueError("--latest 只能与“不传位置参数”的自动发现模式一起使用")
        paths = [Path(item) for item in inputs]
    elif latest is not None:
        paths = select_latest_csvs(latest)
    else:
        paths = discover_csv_files()

    if len(paths) < 2:
        raise ValueError(
            f"至少需要两个输入文件；当前只有 {len(paths)} 个"
            "（不传位置参数时会自动发现 results/extract_result 下的全部 CSV）"
        )
    if max_files and len(paths) > max_files:
        raise ValueError(
            f"输入文件数为 {len(paths)}，超过 --max-files {max_files}；"
            "请显式提高上限或改为分批比较"
        )
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(f"找不到输入文件：{path}")
    formats = {detect_format(path) for path in paths}
    if len(formats) != 1:
        raise ValueError(
            "输入格式不一致："
            + ", ".join(f"{path.suffix}={detect_format(path)}" for path in paths)
            + "；请比较同一种结果文件"
        )
    for index, left in enumerate(paths):
        for right in paths[index + 1 :]:
            if _same_file(left, right):
                raise ValueError(f"存在重复输入文件：{left} 与 {right}")
    return paths, formats.pop()


def load_input_files(
    paths: Sequence[Path],
    fmt: str,
    *,
    progress_every: int = 50_000,
) -> list[LoadedFile]:
    files: list[LoadedFile] = []
    for index, path in enumerate(paths, 1):
        rows, _, strict_available, sentences, stats = load_rows_with_stats(
            path, progress_every=progress_every
        )
        files.append(
            LoadedFile(
                index=index,
                path=path,
                fmt=fmt,
                label=_file_label(path, index),
                rows=rows,
                strict_available=strict_available,
                sentences=sentences,
                stats=stats,
            )
        )
    return files
def detect_format(path: str | Path) -> str:
    suffix = Path(path).suffix.lower()
    if suffix == ".csv":
        return "csv"
    if suffix == ".jsonl":
        return "jsonl"
    raise ValueError(f"无法识别输入格式（只支持 .csv / .jsonl）：{path}")


def load_rows_with_stats(
    path: str | Path,
    *,
    progress_every: int = 50_000,
    progress_stream=None,
) -> tuple[
    list[VerdictRow],
    str,
    bool,
    dict[tuple[str, str, int], SentenceRecord] | None,
    dict[str, Any],
]:
    """读一个输入文件，返回 ``(rows, fmt, strict_available, sentences, stats)``。

    ``sentences`` 只有 JSONL 才非 None；CSV 会漏掉 ``verdicts=[]`` 的记录，
    无法还原全量句级指标，因此不能用词行反推句级统计。``stats`` 是
    ``candidate_stats`` 的候选级统计，与逐词 CSV 使用同一口径。
    """
    fmt = detect_format(path)
    accumulator = CandidateStatsAccumulator(fmt, source=path)
    if fmt == "csv":
        capabilities: dict = {}
        rows = read_csv_rows(
            path,
            progress_every=progress_every,
            progress_stream=progress_stream,
            capabilities=capabilities,
            stats_accumulator=accumulator,
        )
        return (
            rows,
            fmt,
            bool(capabilities.get("strict_available")),
            None,
            accumulator.build(),
        )
    sentences: dict[tuple[str, str, int], SentenceRecord] = {}
    rows = read_jsonl_rows(
        path,
        progress_every=progress_every,
        progress_stream=progress_stream,
        sentence_index=sentences,
        stats_accumulator=accumulator,
    )
    return rows, fmt, True, sentences, accumulator.build()


def load_rows(
    path: str | Path,
    *,
    progress_every: int = 50_000,
    progress_stream=None,
) -> tuple[
    list[VerdictRow],
    str,
    bool,
    dict[tuple[str, str, int], SentenceRecord] | None,
]:
    """兼容旧调用：返回 ``(rows, fmt, strict_available, sentences)``。"""
    rows, fmt, strict_available, sentences, _ = load_rows_with_stats(
        path,
        progress_every=progress_every,
        progress_stream=progress_stream,
    )
    return rows, fmt, strict_available, sentences
