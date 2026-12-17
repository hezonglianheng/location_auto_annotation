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
import stat
import tempfile
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from config_editor.templates import blank_profile_files, profile_config_text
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
    validate_profile_name,
)


class ExternalChangeError(RuntimeError):
    """磁盘上的文件在编辑期间被其他程序改过。"""


class ProfileCreateError(ProfileError):
    """新建配置目录失败（名称、语言、来源或发布冲突）。"""


class ProfileExistsError(ProfileCreateError, FileExistsError):
    """目标配置目录已存在（拒绝覆盖）。"""


def _is_link_like(path: Path) -> bool:
    """判断路径是否符号链接/目录联接（Windows 上同时检查 reparse point）。"""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return False
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            if is_junction():
                return True
        except OSError:
            pass
    if os.name == "nt":
        try:
            info = os.lstat(path)
        except OSError:
            return False
        attrs = getattr(info, "st_file_attributes", 0)
        if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
            return True
    return False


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

    # ------------------------------------------------------------------ 新建配置

    def _existing_target(self, name: str) -> Path | None:
        """按大小写不敏感查找 config_files 下同名条目（含链接/文件）。"""
        if not self.config_root.is_dir():
            return None
        folded = name.casefold()
        try:
            for entry in self.config_root.iterdir():
                if entry.name.casefold() == folded:
                    return entry
        except OSError:
            return None
        return None

    def _profile_relative_path(self, spec: FileSpec) -> Path:
        if spec.at_type_root:
            return Path(spec.filename)
        return Path(spec.module) / spec.filename

    def create_profile(
        self,
        name: str,
        *,
        language: str,
        source: str | None = None,
    ) -> Path:
        """在 ``config_files`` 下新建一个独立配置目录。

        - 名称、别名冲突与 Windows 保留名复用 ``validate_profile_name`` /
          ``normalize_corpus_type``；语言复用 ``language_check.parse_language``；
        - 在 ``config_files`` 内的隐藏临时目录准备全部文件，校验元数据后通过
          ``os.rename`` 无覆盖发布；任何失败只清理本次临时目录，不改动已有目录；
        - 复制来源时只复制 ``SUPPORTED_SPECS`` 白名单内实际存在的文件，缺少可选
          ``extract/split_rules.json5`` 不算错误；不复制目录外的 ``system_prompt/``；
        - 空白创建写入未填写的空模板（不伪造可运行的锚点词/规则）。
        """
        from utils.corpus import corpus_metadata as cm
        from utils.corpus import language_check

        if not isinstance(name, str):
            raise ProfileCreateError(f"非法配置目录名：{name!r}")
        try:
            validated = validate_profile_name(name)
            canonical = normalize_corpus_type(validated)
            if canonical != validated:
                raise ProfileCreateError(
                    f"配置目录名 {name!r} 与历史别名冲突，不能用作新目录名"
                )
        except ProfileCreateError:
            raise
        except (ProfileError, ValueError) as exc:
            raise ProfileCreateError(str(exc)) from exc
        name = validated

        if not isinstance(language, str) or not language.strip():
            raise ProfileCreateError("语言不能为空；可用：cmn、eng、jpn")
        language_text = language.strip()
        try:
            language_check.parse_language(language_text)
        except ValueError as exc:
            raise ProfileCreateError(f"语言不受支持：{exc}") from exc

        source_canonical: str | None = None
        if source is not None and str(source).strip():
            try:
                source_canonical = self.canonical_corpus_type(str(source))
            except ValueError as exc:
                raise ProfileCreateError(f"复制源配置无效：{exc}") from exc

        target = self.config_root / name
        if os.path.lexists(target) or _is_link_like(target):
            raise ProfileExistsError(f"配置目录已存在，拒绝覆盖：config_files/{name}")
        existing = self._existing_target(name)
        if existing is not None:
            if _is_link_like(existing):
                raise ProfileCreateError(
                    f"目标名称已被符号链接/目录联接占用：{existing}"
                )
            raise ProfileExistsError(
                f"配置目录已存在，拒绝覆盖：config_files/{existing.name}"
            )

        if not self.config_root.exists():
            self.config_root.mkdir(parents=True, exist_ok=True)
        if not self.config_root.is_dir() or _is_link_like(self.config_root):
            raise ProfileCreateError(f"config_files 不是有效目录：{self.config_root}")

        temp_dir: Path | None = None
        published = False
        try:
            with self._lock_for(target):
                # 持锁后再检查一次，避免同一进程并发创建同名目录。
                existing = self._existing_target(name)
                if existing is not None or os.path.lexists(target):
                    raise ProfileExistsError(
                        f"配置目录已存在，拒绝覆盖：config_files/{name}"
                    )
                temp_dir = Path(
                    tempfile.mkdtemp(
                        prefix=f".{name}.",
                        suffix=".tmp",
                        dir=self.config_root,
                    )
                )
                if _is_link_like(temp_dir) or temp_dir.parent.resolve() != self.config_root:
                    raise ProfileCreateError(f"临时目录不安全：{temp_dir}")

                if source_canonical is None:
                    for relative, text in blank_profile_files(name, language_text).items():
                        destination = temp_dir / relative
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        destination.write_bytes(text.encode("utf-8"))
                else:
                    source_extract = self.config_root / source_canonical / "extract"
                    new_vocab = source_extract / "vocab.json5"
                    legacy_vocab = sorted(
                        path
                        for path in source_extract.glob("*_vocab.json5")
                        if path.is_file()
                    )
                    if new_vocab.is_file() and legacy_vocab:
                        raise ProfileCreateError(
                            "复制源配置新旧词表并存（vocab.json5 与 "
                            f"{[path.name for path in legacy_vocab]}）；请先只保留一份 vocab.json5"
                        )
                    if len(legacy_vocab) > 1:
                        raise ProfileCreateError(
                            "复制源配置有多份旧版 *_vocab.json5："
                            f"{[path.name for path in legacy_vocab]}；请先迁移为唯一 vocab.json5"
                        )
                    if new_vocab.is_file():
                        chosen_vocab = new_vocab
                    elif legacy_vocab:
                        chosen_vocab = legacy_vocab[0]
                    else:
                        chosen_vocab = None
                    for spec in SUPPORTED_SPECS:
                        if spec.filename == "config.json5":
                            continue
                        if spec.filename == "vocab.json5":
                            if chosen_vocab is None:
                                continue
                            if _is_link_like(chosen_vocab):
                                raise ProfileCreateError(
                                    f"复制源文件不能是链接：{chosen_vocab}"
                                )
                            destination = temp_dir / "extract" / "vocab.json5"
                            destination.parent.mkdir(parents=True, exist_ok=True)
                            # 唯一旧词表安全迁移到新文件名，目标目录不再保留旧名。
                            shutil.copyfile(chosen_vocab, destination)
                            continue
                        source_path = self._path_for_spec(source_canonical, spec)
                        if not source_path.is_file():
                            # 缺少可选 split_rules.json5 等文件不报错。
                            continue
                        if _is_link_like(source_path):
                            raise ProfileCreateError(
                                f"复制源文件不能是链接：{source_path}"
                            )
                        relative = self._profile_relative_path(spec)
                        destination = temp_dir / relative
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(source_path, destination)
                    config_path = temp_dir / "config.json5"
                    config_path.write_bytes(
                        profile_config_text(name, language_text).encode("utf-8")
                    )

                # 先把临时目录里的元数据按项目加载器完整校验，再发布。
                config_path = temp_dir / "config.json5"
                if not config_path.is_file():
                    raise ProfileCreateError("新建配置缺少 config.json5")
                cm._parse_profile_metadata(config_path, name, temp_dir)  # noqa: SLF001

                if os.path.lexists(target) or self._existing_target(name) is not None:
                    raise ProfileExistsError(
                        f"配置目录已存在，拒绝覆盖：config_files/{name}"
                    )
                os.rename(temp_dir, target)
                temp_dir = None
                published = True
                return target
        except ProfileExistsError:
            raise
        except ProfileCreateError:
            raise
        except FileExistsError as exc:
            raise ProfileExistsError(
                f"配置目录已存在，拒绝覆盖：config_files/{name}"
            ) from exc
        except (OSError, ValueError) as exc:
            raise ProfileCreateError(f"新建配置目录失败：{exc}") from exc
        finally:
            if not published and temp_dir is not None and os.path.lexists(temp_dir):
                shutil.rmtree(temp_dir, ignore_errors=True)

    def profile_readiness(self, corpus_type: str) -> tuple[bool, tuple[str, ...]]:
        """检查配置是否已填写基本锚点与业务规则，返回 ``(是否就绪, 提示列表)``。

        只读取轻量 JSON5 结构，不加载模型；用于新建后提示“尚未就绪”。
        """
        import json5

        canonical = self.canonical_corpus_type(corpus_type)
        base = self.config_root / canonical
        warnings: list[str] = []

        vocab_path = base / "extract" / "vocab.json5"
        legacy_vocabs = sorted(
            path.name for path in (base / "extract").glob("*_vocab.json5") if path.is_file()
        )
        if vocab_path.is_file() and legacy_vocabs:
            warnings.append(
                f"新旧词表并存：extract/vocab.json5 与 {legacy_vocabs}；必须只保留一份"
            )
        elif len(legacy_vocabs) > 1:
            warnings.append(
                f"目录有多份旧版 *_vocab.json5：{legacy_vocabs}；请迁移为唯一 vocab.json5"
            )
        vocab_words: list[object] = []
        vocab_file = vocab_path
        if not vocab_file.is_file() and len(legacy_vocabs) == 1:
            vocab_file = base / "extract" / legacy_vocabs[0]
        if not vocab_file.is_file():
            warnings.append("锚点词表缺失：extract/vocab.json5")
        else:
            try:
                vocab_data = json5.loads(vocab_file.read_text(encoding="utf-8-sig"))
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"锚点词表无法解析（{vocab_file.name}）：{exc}")
            else:
                if isinstance(vocab_data, list):
                    vocab_words = vocab_data
                    if not vocab_data:
                        warnings.append("锚点词表为空：extract/vocab.json5 尚未填写")
                    elif any(
                        not isinstance(item, str) or not item for item in vocab_data
                    ):
                        warnings.append(
                            "锚点词表包含非字符串或空项：extract/vocab.json5"
                        )
                else:
                    warnings.append("锚点词表必须是字符串数组：extract/vocab.json5")

        rules_path = base / "extract" / "dependency_rules.json5"
        has_rules = False
        if not rules_path.is_file():
            warnings.append("依存规则缺失：extract/dependency_rules.json5")
        else:
            try:
                rules_data = json5.loads(rules_path.read_text(encoding="utf-8-sig"))
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"依存规则无法解析（extract/dependency_rules.json5）：{exc}")
            else:
                if not isinstance(rules_data, dict):
                    warnings.append("依存规则顶层必须是对象：extract/dependency_rules.json5")
                else:
                    anchors = rules_data.get("anchors")
                    if not isinstance(anchors, dict):
                        warnings.append("依存规则尚未填写 anchors：extract/dependency_rules.json5")
                    backends = rules_data.get("backends")
                    if not isinstance(backends, dict) or not backends:
                        warnings.append(
                            "业务规则尚未填写：extract/dependency_rules.json5 的 backends 为空"
                        )
                    else:
                        for backend_name, backend in backends.items():
                            if (
                                isinstance(backend, dict)
                                and isinstance(backend.get("rules"), list)
                                and backend["rules"]
                            ):
                                has_rules = True
                                break
                        if not has_rules:
                            warnings.append(
                                "业务规则尚未填写：extract/dependency_rules.json5 没有规则"
                            )
        valid_vocab = bool(vocab_words) and all(
            isinstance(item, str) and bool(item) for item in vocab_words
        )
        if vocab_words and not any(isinstance(item, str) and item for item in vocab_words):
            warnings.append("锚点词表没有有效字符串：extract/vocab.json5")
        if valid_vocab and has_rules and len(warnings) == 0:
            return True, ()
        if not warnings:
            warnings.append("当前配置尚未填写必要的锚点与业务规则")
        return False, tuple(warnings)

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
        if "\r\n" in text:
            newline = "\r\n"
        elif "\n" not in text and "\r" in text:
            newline = "\r"
        else:
            newline = "\n"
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
            if newline == "\r\n":
                write_text = lf_text.replace("\n", "\r\n")
            elif newline == "\r":
                write_text = lf_text.replace("\n", "\r")
            else:
                write_text = lf_text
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
        根元数据 ``config.json5`` 是配置目录可发现性的前提，禁止通过普通文件删除。
        """
        if key.at_type_root and key.filename == "config.json5":
            raise ValueError(
                f"config.json5 是配置目录元数据，不能删除：{self.display_path(key)}；"
                "请编辑内容，而不是删除该文件"
            )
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
