# encoding: utf8
"""单个配置文件的编辑会话：原文、结构化数据、注释、保存与校验状态。"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config_editor.csv_document import (
    CsvJudgeTableDocument,
    SymmetryConflict,
)
from config_editor.json5_document import Json5Document, Json5DocumentError
from config_editor.repository import ExternalChangeError, FileSnapshot, Workspace
from config_editor.templates import template_text
from config_editor.types import CSV_KINDS, JSON5_KINDS, FileKey
from config_editor.validation import ValidationResult, validate_text


@dataclass(frozen=True)
class SaveResult:
    ok: bool
    message: str
    validation: ValidationResult | None = None
    needs_confirmation: bool = False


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
        self.csv_document: CsvJudgeTableDocument | None = None
        self.data: Any = None
        self.parse_error: str | None = None
        self._last_data: Any = None
        self._load_document()
        self._last_data = copy.deepcopy(self.data)

    @property
    def is_json5(self) -> bool:
        return self.key.kind in JSON5_KINDS

    @property
    def is_csv(self) -> bool:
        return self.key.kind in CSV_KINDS

    @property
    def dirty(self) -> bool:
        return self.text != self._saved_text

    @property
    def display_path(self) -> str:
        return self.workspace.display_path(self.key)

    def _load_document(self) -> None:
        self.parse_error = None
        self.document = None
        self.csv_document = None
        self.data = None
        if self.is_csv:
            try:
                self.csv_document = CsvJudgeTableDocument.from_text(self.text)
            except Exception as exc:  # noqa: BLE001 —— CSV 诊断错误给出提示但不崩溃
                self.parse_error = str(exc)
            return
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
        """应用源码预览中的文本；只做 JSON5/CSV 解析，不做业务校验。"""
        if self.is_csv:
            try:
                document = CsvJudgeTableDocument.from_text(text)
            except Exception as exc:  # noqa: BLE001
                return ValidationResult.failure(str(exc))
            self.text = text
            self.csv_document = document
            self.parse_error = None
            return ValidationResult.success()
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

    # ------------------------------------------------------------------ CSV

    def csv_document_or_raise(self) -> CsvJudgeTableDocument:
        if not self.is_csv:
            raise TypeError("当前文件不是判定表 CSV")
        if self.csv_document is None:
            self.csv_document = CsvJudgeTableDocument.from_text(self.text)
        return self.csv_document

    def csv_conflicts(self, text: str | None = None) -> list[SymmetryConflict]:
        """指定文本（默认当前会话文本）的判定表对称格冲突列表；只读不改写对侧。"""
        if not self.is_csv:
            return []
        if text is None:
            return self.csv_document_or_raise().conflicts()
        return CsvJudgeTableDocument.from_text(text).conflicts()

    def set_csv_cell(self, row_label: str, col_label: str, value: str) -> ValidationResult:
        """即时更新矩阵中的一个单元格；只替换原文对应片段并同步 ``text``。"""
        if not self.is_csv:
            raise TypeError("当前文件不是判定表 CSV")
        try:
            document = self.csv_document_or_raise().with_cell(
                row_label, col_label, value
            )
        except ValueError as exc:
            return ValidationResult.failure(str(exc))
        self.csv_document = document
        self.text = document.text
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

    def save(
        self,
        text: str | None = None,
        *,
        confirm_conflicts: bool = False,
        snapshot_text: str | None = None,
    ) -> SaveResult:
        """保存当前（或 ``snapshot_text`` 指定的不可变快照）文本。

        保存可能在后台线程执行；期间 UI 对 CSV 矩阵或表单的后续修改不得丢失，
        因此写盘与校验使用同一份快照，且 ``_saved_text`` 只记录实际写入的文本，
        若会话在保存期间继续变化则保持 dirty 状态。
        """
        if text is not None:
            applied = self.set_text(text)
            if not applied.ok:
                return SaveResult(False, applied.message, applied)
        text_to_save = self.text if snapshot_text is None else snapshot_text
        path = self.workspace.path_for(self.key)
        validation = validate_text(self.key, text_to_save, target_path=path)
        if not validation.ok:
            return SaveResult(False, validation.message, validation)
        if self.is_csv and not confirm_conflicts:
            conflicts = self.csv_conflicts(text_to_save)
            if conflicts:
                detail = "；".join(conflict.describe() for conflict in conflicts[:5])
                more = f"（另有 {len(conflicts) - 5} 处）" if len(conflicts) > 5 else ""
                return SaveResult(
                    False,
                    "判定表存在对称冲突，未保存："
                    f"{detail}{more}。请显式编辑对侧，或确认保留当前内容后再保存。",
                    validation,
                    needs_confirmation=True,
                )
        if not self.exists and path.exists():
            return SaveResult(
                False,
                f"文件已被其他程序创建：{self.display_path}；请先重新加载。",
                validation,
            )
        try:
            snapshot = self.workspace.write(
                self.key,
                text_to_save,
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
        # 关键：只把实际写入的快照标记为已保存；保存期间的后续编辑继续保持 dirty。
        self._saved_text = snapshot.text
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
