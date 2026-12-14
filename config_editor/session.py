# encoding: utf8
"""单个配置文件的编辑会话：原文、结构化数据、注释、保存与校验状态。"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config_editor.json5_document import Json5Document, Json5DocumentError
from config_editor.repository import ExternalChangeError, FileSnapshot, Workspace
from config_editor.templates import template_text
from config_editor.types import JSON5_KINDS, FileKey
from config_editor.validation import ValidationResult, validate_text


@dataclass(frozen=True)
class SaveResult:
    ok: bool
    message: str
    validation: ValidationResult | None = None


class EditorSession:
    """一个文件的编辑状态；UI 只通过本类读写，不直接碰磁盘。"""

    def __init__(self, workspace: Workspace, key: FileKey) -> None:
        self.workspace = workspace
        self.key = key
        self.snapshot: FileSnapshot = workspace.read_snapshot(key)
        self.exists = self.snapshot.exists
        self.had_bom = self.snapshot.had_bom
        self.newline = self.snapshot.newline
        self.original_sha256 = self.snapshot.sha256
        self.text = self.snapshot.text if self.exists else template_text(key.spec)
        self._saved_text = self.snapshot.text
        self.document: Json5Document | None = None
        self.data: Any = None
        self.parse_error: str | None = None
        self._last_data: Any = None
        self._load_document()
        self._last_data = copy.deepcopy(self.data)

    @property
    def is_json5(self) -> bool:
        return self.key.kind in JSON5_KINDS

    @property
    def dirty(self) -> bool:
        return self.text != self._saved_text

    @property
    def display_path(self) -> str:
        return self.workspace.display_path(self.key)

    def _load_document(self) -> None:
        self.parse_error = None
        self.document = None
        self.data = None
        if not self.is_json5:
            return
        try:
            document = Json5Document.from_text(self.text)
        except Json5DocumentError as exc:
            self.parse_error = str(exc)
            return
        self.document = document
        self.data = document.data

    def set_text(self, text: str) -> ValidationResult:
        """应用源码预览中的文本；只做 JSON5 解析，不做业务校验。"""
        if not self.is_json5:
            self.text = text
            return ValidationResult.success()
        try:
            document = Json5Document.from_text(text)
        except Json5DocumentError as exc:
            return ValidationResult.failure(str(exc))
        self.text = text
        self.document = document
        self.data = document.data
        self._last_data = copy.deepcopy(self.data)
        self.parse_error = None
        return ValidationResult.success()

    def set_data(self, data: Any) -> None:
        """表单修改后重渲染；保留当前文档的注释映射。"""
        if not self.is_json5:
            raise TypeError("提示词文件没有结构化数据")
        if self.document is None:
            raise Json5DocumentError(self.parse_error or "当前文件不是有效的 JSON5，无法使用表单编辑")
        document = self.document.with_data(data, old_data=self._last_data)
        self.document = document
        self.data = data
        self._last_data = copy.deepcopy(data)
        self.text = document.text
        self.parse_error = None

    def validate_current(self) -> ValidationResult:
        return validate_text(
            self.key,
            self.text,
            target_path=self.workspace.path_for(self.key),
        )

    def save(self, text: str | None = None) -> SaveResult:
        if text is not None:
            applied = self.set_text(text)
            if not applied.ok:
                return SaveResult(False, applied.message, applied)
        validation = self.validate_current()
        if not validation.ok:
            return SaveResult(False, validation.message, validation)
        path = self.workspace.path_for(self.key)
        if not self.exists and path.exists():
            return SaveResult(
                False,
                f"文件已被其他程序创建：{self.display_path}；请先重新加载。",
                validation,
            )
        try:
            snapshot = self.workspace.write(
                self.key,
                self.text,
                expected_sha256=self.original_sha256 if self.exists else None,
                had_bom=self.had_bom,
                newline=self.newline,
                expect_missing=not self.exists,
            )
        except ExternalChangeError as exc:
            return SaveResult(False, str(exc), validation)
        except OSError as exc:
            return SaveResult(False, f"写入失败：{exc}", validation)
        self.snapshot = snapshot
        self.exists = True
        self.had_bom = snapshot.had_bom
        self.newline = snapshot.newline
        self.original_sha256 = snapshot.sha256
        self._saved_text = self.text
        return SaveResult(True, "已保存。", validation)

    def reload(self) -> None:
        self.snapshot = self.workspace.read_snapshot(self.key)
        self.exists = self.snapshot.exists
        self.had_bom = self.snapshot.had_bom
        self.newline = self.snapshot.newline
        self.original_sha256 = self.snapshot.sha256
        self.text = self.snapshot.text if self.exists else template_text(self.key.spec)
        self._saved_text = self.snapshot.text
        self._load_document()
        self._last_data = copy.deepcopy(self.data)

    def delete_file(self) -> Path | None:
        backup = self.workspace.delete(
            self.key,
            expected_sha256=self.original_sha256 if self.exists else None,
        )
        self.exists = False
        self.original_sha256 = ""
        self.newline = "\n"
        self._saved_text = ""
        self.text = template_text(self.key.spec)
        self._load_document()
        self._last_data = copy.deepcopy(self.data)
        return backup
