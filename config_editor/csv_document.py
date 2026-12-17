# encoding: utf8
"""判定表 ``judge_table.csv`` 的原文保真文档层。

本模块只处理 CSV 的结构与单元格替换，不重新序列化整份文件：

- 注释行、空格、引号、换行风格、BOM（由 ``EditorSession``/``Workspace`` 处理）
  以及末尾空行都保留在原始文本里；
- 提交矩阵编辑时只替换目标单元格对应的一段字符，不动其他行/列；
- 判定符号、标签规范化与对角线规则直接复用
  :mod:`annotate.spatial_tools` 的 ``_judge_table_from_rows`` /
  ``_judge_cell_symbol`` / ``_judge_diagonal``，不另造一套规则；
- 对称冲突只报告，不静默改写对侧单元格。

``annotate.spatial_tools`` 顶层会导入较重的 NLP 依赖；这里按需延迟导入，保证
``python -m config_editor --help`` 与不涉及 CSV 的流程保持轻量。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

_SPATIAL_TOOLS: Any = None


def _spatial() -> Any:
    """延迟导入判定表规则所在的模块，并在进程内复用。"""
    global _SPATIAL_TOOLS
    if _SPATIAL_TOOLS is None:
        from annotate import spatial_tools as module

        _SPATIAL_TOOLS = module
    return _SPATIAL_TOOLS


@dataclass(frozen=True)
class CsvCell:
    """一个 CSV 单元格在原文中的位置与原文内容。"""

    start: int
    end: int
    raw: str
    value: str
    quoted: bool = False


@dataclass(frozen=True)
class CsvRecord:
    """一条 CSV 记录（含它在原文中的行终止符）。"""

    cells: tuple[CsvCell, ...]
    start: int
    end: int
    terminator: str
    blank: bool = False

    def values(self) -> list[str]:
        return [cell.value for cell in self.cells]


@dataclass(frozen=True)
class SymmetryConflict:
    """一对对称物理格写了不同的结论。"""

    label_a: str
    label_b: str
    raw_a: str
    raw_b: str
    symbol_a: str | None
    symbol_b: str | None

    def describe(self) -> str:
        left = self.symbol_a or self.raw_a.strip()
        right = self.symbol_b or self.raw_b.strip()
        return (
            f"{self.label_a}×{self.label_b}={left!r} 与对侧 "
            f"{self.label_b}×{self.label_a}={right!r} 不一致"
        )


def _scan_records(text: str) -> list[CsvRecord]:
    """把 CSV 切成保留原文偏移的记录与单元格。

    字段语义与生产侧 ``csv.reader`` 默认口径一致：只有位于单元格开头的 ``"``
    才开启引号字段，引号内 ``""`` 解码为一个 ``"``；未加引号时其它位置的引号按
    普通字符处理，避免注释行里的引号影响后续记录偏移。支持 ``\\n`` / ``\\r\\n`` /
    ``\\r`` 与带引号的多行字段；空行保留，BOM 不计入首格但保留原文偏移。
    """
    records: list[CsvRecord] = []
    length = len(text)
    i = 1 if text.startswith("\ufeff") else 0
    while i < length:
        rec_start = i
        if text[i] == "\n":
            records.append(CsvRecord((), i, i, "\n", blank=True))
            i += 1
            continue
        if text[i] == "\r":
            term = "\r\n" if i + 1 < length and text[i + 1] == "\n" else "\r"
            records.append(CsvRecord((), i, i, term, blank=True))
            i += len(term)
            continue
        cells: list[CsvCell] = []
        cell_start = i
        in_quotes = False
        quoted = False
        started = False
        chars: list[str] = []
        terminated = False
        while i < length:
            ch = text[i]
            if not started:
                started = True
                if ch == '"':
                    in_quotes = True
                    quoted = True
                    i += 1
                    continue
            if in_quotes:
                if ch == '"':
                    if i + 1 < length and text[i + 1] == '"':
                        chars.append('"')
                        i += 2
                        continue
                    in_quotes = False
                    i += 1
                    continue
                chars.append(ch)
                i += 1
                continue
            if ch == ",":
                raw = text[cell_start:i]
                cells.append(CsvCell(cell_start, i, raw, "".join(chars), quoted))
                i += 1
                cell_start = i
                started = False
                quoted = False
                chars = []
                continue
            if ch in "\r\n":
                raw = text[cell_start:i]
                cells.append(CsvCell(cell_start, i, raw, "".join(chars), quoted))
                term = "\r\n" if ch == "\r" and i + 1 < length and text[i + 1] == "\n" else ch
                records.append(CsvRecord(tuple(cells), rec_start, i, term))
                i += len(term)
                terminated = True
                break
            chars.append(ch)
            i += 1
        if not terminated:
            raw = text[cell_start:i]
            cells.append(CsvCell(cell_start, i, raw, "".join(chars), quoted))
            records.append(CsvRecord(tuple(cells), rec_start, i, ""))
    return records


def _encode_cell(old_raw: str, value: str, *, quoted: bool = False) -> str:
    """只改写单元格内容，尽量保留其两侧空格和原有引号风格。"""
    value = "" if value is None else str(value).strip()
    stripped = old_raw.strip()
    if not stripped:
        return value
    leading = old_raw[: len(old_raw) - len(old_raw.lstrip())]
    trailing = old_raw[len(old_raw.rstrip()) :]
    if quoted:
        escaped = value.replace('"', '""')
        return f'{leading}"{escaped}"{trailing}'
    return f"{leading}{value}{trailing}"


def _is_comment_record(record: CsvRecord) -> bool:
    if not record.cells:
        return False
    return _spatial().normalize(record.cells[0].value).startswith("#")


class CsvJudgeTableDocument:
    """判定表 CSV 的不可变快照与保真编辑入口。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.records = _scan_records(text)
        self.raw_rows: list[list[str]] = [
            record.values() for record in self.records
        ]
        # 与 spatial_tools._judge_table_from_rows 的过滤口径一致：
        # 空行（[]）与首格以 # 开头的注释行不参与表结构。
        self._table_records: list[CsvRecord] = [
            record
            for record in self.records
            if record.cells
            and not _spatial().normalize(record.cells[0].value).startswith("#")
        ]
        self.table: dict[str, Any] = _spatial()._judge_table_from_rows(self.raw_rows)
        self._analyze_structure()

    @classmethod
    def from_text(cls, text: str) -> "CsvJudgeTableDocument":
        return cls(text)

    # ------------------------------------------------------------------ 结构

    def _analyze_structure(self) -> None:
        spatial = _spatial()
        self.structural_warnings: list[str] = []
        self.header_record: CsvRecord | None = None
        self.body_records: list[CsvRecord] = []
        self.column_labels: list[tuple[str, str]] = []
        self.row_labels: list[tuple[str, str]] = []
        self._column_index: dict[str, int] = {}
        self._column_label_at_index: dict[int, str] = {}
        self._row_index: dict[str, int] = {}
        # (row_label, col_label) -> (record_index, cell_index)
        self._cell_positions: dict[tuple[str, str], tuple[int, int]] = {}

        if not self._table_records:
            return
        self.header_record = self._table_records[0]
        self.body_records = self._table_records[1:]
        expected_columns = len(self.header_record.cells)

        seen_columns: set[str] = set()
        for index, cell in enumerate(self.header_record.cells):
            if index == 0:
                continue
            label = spatial.normalize(cell.value)
            if not label or label in seen_columns:
                continue
            seen_columns.add(label)
            self._column_index[label] = index
            self._column_label_at_index[index] = label
            self.column_labels.append((label, cell.value.strip() or label))

        seen_rows: set[str] = set()
        for record_index, record in enumerate(self.body_records):
            if record.cells:
                label = spatial.normalize(record.cells[0].value)
            else:
                label = ""
            if not label or label in seen_rows:
                continue
            seen_rows.add(label)
            self._row_index[label] = record_index
            self.row_labels.append((label, record.cells[0].value.strip() or label))
            if expected_columns and len(record.cells) > expected_columns:
                extra = [
                    cell.value for cell in record.cells[expected_columns:]
                ]
                self.structural_warnings.append(
                    f"第 {self._record_line_number(record)} 行有多余单元格超出表头"
                    f"（坐标越界）：{extra!r}；超出部分不参与矩阵取格"
                )
            if expected_columns and 0 < len(record.cells) < expected_columns:
                missing = [
                    self._column_label_at_index.get(index)
                    for index in range(max(1, len(record.cells)), expected_columns)
                    if self._column_label_at_index.get(index)
                ]
                if missing:
                    self.structural_warnings.append(
                        f"第 {self._record_line_number(record)} 行缺少列 "
                        f"{'、'.join(missing)} 的单元格（坐标不完整/越界）"
                    )
            for col_index, col_label in self._column_label_at_index.items():
                if col_index < len(record.cells):
                    self._cell_positions[(label, col_label)] = (record_index, col_index)

        only_columns = [label for label, _ in self.column_labels if label not in seen_rows]
        only_rows = [label for label, _ in self.row_labels if label not in seen_columns]
        if (only_columns or only_rows) and self.body_records:
            parts: list[str] = []
            if only_columns:
                parts.append("仅列：" + "、".join(only_columns))
            if only_rows:
                parts.append("仅行：" + "、".join(only_rows))
            self.structural_warnings.append(
                "行标签与列标签不完全一致（" + "；".join(parts) + "）"
            )
    def _record_line_number(self, record: CsvRecord) -> int:
        """记录在原文件中的物理起始行号（1 起，用于诊断）。"""
        try:
            return self.text.count("\n", 0, record.start) + 1
        except Exception:  # noqa: BLE001
            return 1

    # ------------------------------------------------------------------ 查询

    @property
    def labels(self) -> list[str]:
        return list(self.table.get("labels") or [])

    @property
    def problems(self) -> list[str]:
        """spatial_tools 判定表解析器给出的问题（保持原文，不另造判定）。"""
        return list(self.table.get("problems") or [])

    def diagonal_symbol(self, label: str) -> str:
        return _spatial()._judge_diagonal(_spatial().normalize(label))

    def cell_symbol(self, row_label: str, col_label: str) -> str | None:
        raw = self.cell_raw(row_label, col_label)
        if raw is None or not raw.strip():
            return None
        return _spatial()._judge_cell_symbol(self._cell_decoded(row_label, col_label))

    def _cell_decoded(self, row_label: str, col_label: str) -> str:
        position = self.cell_position(row_label, col_label)
        if position is None:
            return ""
        record_index, cell_index = position
        return self.body_records[record_index].cells[cell_index].value

    def cell_raw(self, row_label: str, col_label: str) -> str | None:
        position = self.cell_position(row_label, col_label)
        if position is None:
            return None
        record_index, cell_index = position
        record = self.body_records[record_index]
        return record.cells[cell_index].raw

    def cell_position(self, row_label: str, col_label: str) -> tuple[int, int] | None:
        spatial = _spatial()
        row = spatial.normalize(row_label)
        col = spatial.normalize(col_label)
        return self._cell_positions.get((row, col))

    def cell_value(self, row_label: str, col_label: str) -> str:
        """给矩阵控件显示的值：空白/规范符号/原样返回认不出的原文。"""
        row = _spatial().normalize(row_label)
        col = _spatial().normalize(col_label)
        if row == col:
            return self.diagonal_symbol(row)
        decoded = self._cell_decoded(row, col)
        if not decoded.strip():
            return ""
        symbol = _spatial()._judge_cell_symbol(decoded)
        return symbol if symbol is not None else decoded.strip()

    def counterpart(self, row_label: str, col_label: str) -> tuple[str, str] | None:
        """返回对侧 ``(col_label, row_label)`` 的显示值与原文（不存在时 None）。"""
        row = _spatial().normalize(row_label)
        col = _spatial().normalize(col_label)
        raw = self.cell_raw(col, row)
        if raw is None or not raw.strip():
            return None
        return self.cell_value(col, row), raw

    def conflicts(self) -> list[SymmetryConflict]:
        """列出物理上两侧都写了、但结论不一致的对称格；只报告不改写。"""
        spatial = _spatial()
        conflicts: list[SymmetryConflict] = []
        seen: set[tuple[str, str]] = set()
        for (row_label, col_label), (record_index, cell_index) in sorted(
            self._cell_positions.items()
        ):
            if row_label == col_label:
                continue
            pair = (row_label, col_label) if row_label <= col_label else (col_label, row_label)
            if pair in seen:
                continue
            seen.add(pair)
            left = self._cell_positions.get(pair)
            right = self._cell_positions.get((pair[1], pair[0]))
            if left is None or right is None:
                continue
            cell_left = self.body_records[left[0]].cells[left[1]]
            cell_right = self.body_records[right[0]].cells[right[1]]
            left_text = cell_left.value
            right_text = cell_right.value
            if not left_text.strip() or not right_text.strip():
                continue
            sym_left = spatial._judge_cell_symbol(left_text)
            sym_right = spatial._judge_cell_symbol(right_text)
            if sym_left != sym_right or (
                sym_left is None and left_text.strip() != right_text.strip()
            ):
                conflicts.append(
                    SymmetryConflict(
                        label_a=pair[0],
                        label_b=pair[1],
                        raw_a=left_text,
                        raw_b=right_text,
                        symbol_a=sym_left,
                        symbol_b=sym_right,
                    )
                )
        return conflicts

    def warnings(self) -> list[str]:
        """综合诊断：结构警告 + spatial_tools problems + 对称冲突说明。"""
        messages = [
            *self.structural_warnings,
            *self.problems,
            *(f"对称冲突：{conflict.describe()}" for conflict in self.conflicts()),
        ]
        return messages

    # ------------------------------------------------------------------ 编辑

    def with_cell(self, row_label: str, col_label: str, value: str) -> "CsvJudgeTableDocument":
        """返回仅更新目标单元格后的新文档；不修改对侧单元格。"""
        spatial = _spatial()
        row = spatial.normalize(row_label)
        col = spatial.normalize(col_label)
        if not row or not col:
            raise ValueError("行标签和列标签不能为空")
        if row == col:
            raise ValueError("对角线格自动生成且只读，不能编辑")
        if row not in self._row_index:
            raise ValueError(f"判定表中不存在行标签：{row!r}")
        if col not in self._column_index:
            raise ValueError(f"判定表中不存在列标签：{col!r}")
        position = self._cell_positions.get((row, col))
        if position is not None:
            record_index, cell_index = position
            record = self.body_records[record_index]
            cell = record.cells[cell_index]
            new_raw = _encode_cell(cell.raw, value, quoted=cell.quoted)
            new_text = self.text[: cell.start] + new_raw + self.text[cell.end :]
            return type(self)(new_text)

        # 标签存在但该行短于此列：只在目标行末尾补逗号与该单元格，不动其他行。
        record_index = self._row_index[row]
        record = self.body_records[record_index]
        col_index = self._column_index[col]
        if not record.cells:
            # 理论上不会出现（有行标签意味着至少一格）；保守处理为插入整行单元格。
            insert_at = record.end
            new_raw = _encode_cell("", value)
            comma_count = col_index
            insertion = "," * comma_count + new_raw
        else:
            insert_at = record.end
            existing_cells = len(record.cells)
            comma_count = col_index - existing_cells + 1
            new_raw = value.strip()
            insertion = "," * comma_count + new_raw
        new_text = self.text[:insert_at] + insertion + self.text[insert_at:]
        return type(self)(new_text)


def analyze_judge_table_text(text: str) -> dict[str, Any]:
    """供保存校验使用：复用 spatial_tools 解析规则并返回诊断。"""
    document = CsvJudgeTableDocument.from_text(text)
    return {
        "table": document.table,
        "warnings": document.warnings(),
        "conflicts": document.conflicts(),
    }


def judge_table_from_rows(raw_rows: Iterable[list[str]]) -> dict[str, Any]:
    """薄封装：直接复用 spatial_tools 的判定表行解析。"""
    return _spatial()._judge_table_from_rows(raw_rows)
