# encoding: utf8
"""config_files 的文件发现与安全读写。

只允许编辑 ``SUPPORTED_SPECS`` 白名单中的文件；所有路径都由配置目录名 + 槽位推导，
不接受前端传入任意路径。配置标识可由旧中文/英文别名规范化，但目标目录必须真实
存在且带有合法 ``config.json5``，否则明确失败，不回退到其他目录。写入使用同目录
临时文件 + ``os.replace``，避免写一半时留下损坏的配置。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from config_editor.types import (
    SUPPORTED_SPECS,
    FileEntry,
    FileKey,
    FileSpec,
)
from utils.corpus.corpus_metadata import (
    ProfileError,
    discover_profiles,
    normalize_corpus_type,
    resolve_profile,
)


class ExternalChangeError(RuntimeError):
    """磁盘上的文件在编辑期间被其他程序改过。"""


@dataclass(frozen=True)
class FileSnapshot:
    """一次读取的完整快照；sha256 覆盖原始字节（含 BOM/换行）。

    ``text`` 统一为 LF，避免 NiceGUI CodeMirror 前端把 CRLF 当成一个换行、
    后端却按原始字符串偏移切割，导致源码编辑错位。``newline`` 记录原换行风格，
    写盘时恢复。
    """

    text: str
    sha256: str
    had_bom: bool
    exists: bool
    newline: str = "\n"


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class Workspace:
    """一个项目根目录下的 config_files 工作区。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        raw_config_root = self.root / "config_files"
        resolved_config_root = raw_config_root.resolve()
        if (
            resolved_config_root != raw_config_root.absolute()
            or not resolved_config_root.is_relative_to(self.root)
        ):
            raise ValueError(
                "config_files 不能是符号链接/目录联接，且必须位于项目根目录内"
            )
        self.config_root = resolved_config_root
        self._locks: dict[Path, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, path: Path) -> threading.RLock:
        """同一文件的保存/删除在 Workspace 级串行化（多标签页共享同一实例）。"""
        resolved = path.resolve()
        with self._locks_guard:
            return self._locks.setdefault(resolved, threading.RLock())

    @property
    def corpus_types(self) -> tuple[str, ...]:
        """动态发现当前工作区中带合法元数据的配置目录名。"""
        return discover_profiles(self.root)

    def canonical_corpus_type(self, corpus_type: str) -> str:
        """把标识规范成目录名，并要求它属于当前有效配置目录。"""
        if not isinstance(corpus_type, str):
            raise ValueError(f"未知语料类型：{corpus_type!r}")
        try:
            canonical = normalize_corpus_type(corpus_type)
        except ValueError as exc:
            raise ValueError(f"非法语料类型 {corpus_type!r}：{exc}") from exc
        profiles = discover_profiles(self.root)
        if canonical not in profiles:
            raise ValueError(
                f"未知或无效的配置目录：{corpus_type!r}（可用：{', '.join(profiles) or '无'}）"
            )
        # 旧别名与同名真实目录冲突时必须报错，不能回退到别名目标目录。
        try:
            resolve_profile(self.root, corpus_type)
        except ProfileError as exc:
            raise ValueError(str(exc)) from exc
        return canonical

    def entries(self, corpus_types: tuple[str, ...] | None = None) -> list[FileEntry]:
        selected = corpus_types or self.corpus_types
        result: list[FileEntry] = []
        for corpus_type in selected:
            canonical = self.canonical_corpus_type(corpus_type)
            for spec in SUPPORTED_SPECS:
                key = FileKey(corpus_type=canonical, spec=spec)
                path = self._path_for_spec(canonical, spec)
                result.append(FileEntry(key=key, path=path, exists=path.is_file()))
        return result

    def specs_for_module(self, module: str) -> tuple[FileSpec, ...]:
        return tuple(spec for spec in SUPPORTED_SPECS if spec.module == module)

    def _path_for_spec(self, canonical: str, spec: FileSpec) -> Path:
        if spec not in SUPPORTED_SPECS:
            raise ValueError(f"不支持编辑该文件槽位：{spec.filename!r}")
        base = self.config_root / canonical
        path = (base / spec.filename) if spec.at_type_root else (base / spec.module / spec.filename)
        resolved = path.resolve()
        if not resolved.is_relative_to(self.config_root):
            raise ValueError(f"配置文件路径越界：{path}")
        if resolved != path.absolute():
            raise ValueError(f"配置文件路径包含符号链接/目录联接：{path}")
        return path

    def path_for(self, key: FileKey) -> Path:
        if key.spec not in SUPPORTED_SPECS:
            raise ValueError(f"不支持编辑该文件槽位：{key.filename!r}")
        canonical = self.canonical_corpus_type(key.corpus_type)
        return self._path_for_spec(canonical, key.spec)

    def display_path(self, key: FileKey) -> str:
        """给前端展示的相对路径，统一用正斜杠。"""
        path = self.path_for(key)
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return path.as_posix()

    def read_snapshot(self, key: FileKey) -> FileSnapshot:
        path = self.path_for(key)
        with self._lock_for(path):
            if not path.is_file():
                return FileSnapshot(text="", sha256="", had_bom=False, exists=False)
            raw = path.read_bytes()
        had_bom = raw.startswith(b"\xef\xbb\xbf")
        text = raw.decode("utf-8-sig")
        newline = "\r\n" if "\r\n" in text else "\n"
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        return FileSnapshot(
            text=text,
            sha256=_sha256(raw),
            had_bom=had_bom,
            exists=True,
            newline=newline,
        )

    def write(
        self,
        key: FileKey,
        text: str,
        *,
        expected_sha256: str | None = None,
        had_bom: bool = False,
        newline: str = "\n",
        expect_missing: bool = False,
    ) -> FileSnapshot:
        """原子写入；``expected_sha256`` 用于检测外部修改。

        ``text`` 按 LF 传入；``newline`` 为 ``"\\r\\n"`` 时写盘恢复 CRLF。
        ``expect_missing=True`` 表示新建文件，若目标已存在则拒绝覆盖。
        """
        path = self.path_for(key)
        with self._lock_for(path):
            if expected_sha256 is not None:
                current = self.read_snapshot(key)
                if not current.exists or current.sha256 != expected_sha256:
                    raise ExternalChangeError(
                        f"文件已被其他程序修改：{self.display_path(key)}；请先重新加载再保存。"
                    )
            elif expect_missing and path.exists():
                raise ExternalChangeError(
                    f"文件已被其他程序创建：{self.display_path(key)}；请先重新加载。"
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            encoding = "utf-8-sig" if had_bom else "utf-8"
            lf_text = text.replace("\r\n", "\n").replace("\r", "\n")
            write_text = lf_text.replace("\n", "\r\n") if newline == "\r\n" else lf_text
            data = write_text.encode(encoding)
            temp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=path.parent,
                    prefix=f".{path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    temp_path = Path(handle.name)
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_path, path)
            finally:
                if temp_path is not None and temp_path.exists():
                    temp_path.unlink(missing_ok=True)
        return FileSnapshot(
            text=lf_text,
            sha256=_sha256(data),
            had_bom=had_bom,
            exists=True,
            newline=newline,
        )

    def delete(self, key: FileKey, *, expected_sha256: str | None = None) -> Path | None:
        """删除文件前先备份到 ``config_files/.config_editor_backups/``。

        ``expected_sha256`` 用于检测编辑期间的外部修改；与保存使用同一口径。
        """
        path = self.path_for(key)
        with self._lock_for(path):
            if not path.is_file():
                if expected_sha256 is not None:
                    raise ExternalChangeError(
                        f"文件已被其他程序删除：{self.display_path(key)}；请先重新加载。"
                    )
                return None
            if expected_sha256 is not None:
                current = self.read_snapshot(key)
                if not current.exists or current.sha256 != expected_sha256:
                    raise ExternalChangeError(
                        f"文件已被其他程序修改：{self.display_path(key)}；请先重新加载再删除。"
                    )
            stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
            relative = path.relative_to(self.config_root)
            backup_root = self.config_root / ".config_editor_backups"
            backup = backup_root / relative.with_name(
                f"{relative.name}.{stamp}.{uuid4().hex[:8]}.bak"
            )
            resolved_backup = backup.resolve()
            if (
                not resolved_backup.is_relative_to(backup_root.resolve())
                or resolved_backup != backup.absolute()
            ):
                raise ValueError(f"备份路径越界或包含符号链接：{backup}")
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)
            path.unlink()
        return backup
