# encoding: utf8
"""replace 分析的共同数据契约；不导入生产模型或读取继承的整句筛选。"""

from __future__ import annotations

from collections import Counter
from contextlib import closing, contextmanager
import csv
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from typing import Any, Iterator, Sequence

try:
    from extract.records import extractable_reason, grammar_semantic_value
except ImportError:  # 直接执行脚本且仓库根不在 sys.path 时补上
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from extract.records import extractable_reason, grammar_semantic_value  # noqa: E402


PAIR_SCHEMA_VERSION = "1.0"
PAIR_STATUSES = ("true", "false", "error", "limit", "no_llm")
PAIR_COMMON_COLUMNS = (
    "JSONL行号", "句对版本", "candidate_key", "源文件", "语料类型", "替换词", "句对状态",
)
SIDE_COLUMNS = (
    "句子", "切片", "关注词", "关注词下标", "目标物", "参照物", "动词",
    "判定", "句法语义合理", "理由", "判定来源",
)
LEGACY_SIDE_COLUMNS = (
    "句子", "切片", "关注词", "关注词下标", "目标物", "参照物", "动词",
    "判定", "语法正确", "空间自洽", "理由", "判定来源",
)
PAIR_COLUMNS = [
    *PAIR_COMMON_COLUMNS,
    *[side + column for side in ("A", "B") for column in SIDE_COLUMNS],
]
LEGACY_PAIR_COLUMNS = [
    *PAIR_COMMON_COLUMNS,
    *[side + column for side in ("A", "B") for column in LEGACY_SIDE_COLUMNS],
]
GRAMMAR_SEMANTIC_COLUMN = "句法语义合理"
LEGACY_GRAMMAR_COLUMN = "语法正确"
LEGACY_SEMANTIC_COLUMN = "空间自洽"


@dataclass(frozen=True, slots=True)
class SideRow:
    sentence: str
    tokens: tuple[str, ...] | None
    word: str
    index: int
    target: str
    reference: str
    verb: str
    extractable: bool | None
    grammar_semantic: bool | None
    extractable_reason: str
    source: str

    @property
    def triple(self) -> tuple[str, str, str]:
        return (self.target, self.reference, self.verb)


@dataclass(frozen=True, slots=True)
class PairRow:
    line_no: str
    schema_version: str
    key: str
    source_file: str
    corpus_type: str
    replacement: str
    status: str
    a: SideRow
    b: SideRow

    @property
    def signature(self) -> tuple[bool | None, bool | None, str]:
        """主比较口径；空值相同是字段相同，不代表模型已确认通过。"""
        return (self.a.extractable, self.b.extractable, self.status)


def cell(value: Any) -> str:
    return "" if value is None else str(value)


def bool_cell(value: bool | None) -> str:
    if value is None:
        return ""
    return "true" if value else "false"


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是非空字符串")
    return value


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} 必须是 JSON 对象")
    return value


def _boolean(value: Any, field: str) -> bool | None:
    if value is None or type(value) is bool:
        return value
    raise ValueError(f"{field} 非法：{value!r}（只接受 true/false/null）")


def _index(value: Any, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} 必须是非负整数 token 下标")
    return value


def _tokens(value: Any, field: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(token, str) for token in value):
        raise ValueError(f"{field} 必须是非空字符串列表或 null")
    return tuple(value)


def _word(node: Any) -> str:
    return cell(node.get("word")) if isinstance(node, dict) else ""


def _grammar_semantic(check: dict[str, Any], field: str) -> bool | None:
    """读写分开：新键优先；旧键先按原类型校验，再交给 contract 合并。

    合并口径由 :func:`extract.records.grammar_semantic_value` 统一决定：
    任一明确 False → False；两项都为 True → True；其余为 None。
    """
    if "grammar_semantic" in check:
        _boolean(check["grammar_semantic"], f"{field}.grammar_semantic")
    else:
        for key in ("grammatical", "grammar", "semantic", "spatial_coherent"):
            if key in check:
                _boolean(check[key], f"{field}.{key}")
    return grammar_semantic_value(check)


def _side_row(record: dict[str, Any], side: str) -> SideRow:
    focus_key = "focus_word" if side == "a" else "focus_word_b"
    focus = _object(record.get(focus_key), focus_key)
    data = _object(record["pair"].get(side), f"pair.{side}")
    check = _object(record["pair_screening"].get(side), f"pair_screening.{side}")
    word = _required_text(focus.get("word"), f"{focus_key}.word")
    index = _index(focus.get("index"), f"{focus_key}.index")
    tokens = _tokens(data.get("slice"), f"pair.{side}.slice")
    sentence = data.get("sentence")
    if sentence is None and tokens is not None:
        sentence = "".join(tokens)
    sentence = _required_text(sentence, f"pair.{side}.sentence")
    if tokens is not None:
        if index >= len(tokens) or tokens[index] != word:
            raise ValueError(f"{focus_key} 与 pair.{side}.slice 的关注词位置不一致")
        if sentence != "".join(tokens):
            raise ValueError(f"pair.{side}.sentence 与 slice 不一致")
    for field, expected in (("index", index), ("word", word)):
        if field in check and (type(check[field]) is not type(expected) or check[field] != expected):
            raise ValueError(f"pair_screening.{side}.{field} 与 {focus_key} 不一致")

    grounding = focus.get("grounding")
    if grounding is None:
        grounding = data.get("grounding")
    if grounding is not None:
        grounding = _object(grounding, f"{focus_key}.grounding / pair.{side}.grounding")
    grounding = grounding or {}
    return SideRow(
        sentence=sentence, tokens=tokens, word=word, index=index,
        target=_word(grounding.get("target")), reference=_word(grounding.get("reference")),
        verb=_word(grounding.get("verb")),
        extractable=_boolean(check.get("extractable"), f"pair_screening.{side}.extractable"),
        grammar_semantic=_grammar_semantic(check, f"pair_screening.{side}"),
        extractable_reason=extractable_reason(check), source=cell(check.get("source")),
    )


def pair_from_record(record: dict[str, Any], line_no: str | int) -> PairRow:
    if record.get("pair_schema_version") != PAIR_SCHEMA_VERSION:
        raise ValueError(
            f"pair_schema_version 必须是 {PAIR_SCHEMA_VERSION!r}；输入必须是 replace 句对，不是 extract 原句"
        )
    key = _required_text(record.get("candidate_key"), "candidate_key")
    corpus_type = record.get("corpus_type")
    if corpus_type not in ("方位词", "趋向动词"):
        raise ValueError(f"corpus_type 非法：{corpus_type!r}")
    candidate = _object(record.get("candidate"), "candidate")
    replacement = _required_text(candidate.get("replacement"), "candidate.replacement")
    _object(record.get("pair"), "pair")
    checks = _object(record.get("pair_screening"), "pair_screening")
    status = checks.get("status")
    if status not in PAIR_STATUSES:
        raise ValueError(f"pair_screening.status 非法：{status!r}")
    a, b = _side_row(record, "a"), _side_row(record, "b")
    if b.word != replacement or b.index != a.index:
        raise ValueError("focus_word_b 与 candidate.replacement / focus_word.index 不一致")
    if "focus_index" in candidate and _index(candidate["focus_index"], "candidate.focus_index") != a.index:
        raise ValueError("candidate.focus_index 与 focus_word.index 不一致")
    return PairRow(
        line_no=cell(line_no), schema_version=PAIR_SCHEMA_VERSION, key=key,
        source_file=cell(record.get("source_file")), corpus_type=corpus_type,
        replacement=replacement, status=status, a=a, b=b,
    )


def pair_to_csv_row(row: PairRow) -> dict[str, str]:
    result = {
        "JSONL行号": row.line_no, "句对版本": row.schema_version, "candidate_key": row.key,
        "源文件": row.source_file, "语料类型": row.corpus_type, "替换词": row.replacement,
        "句对状态": row.status,
    }
    for label, side in (("A", row.a), ("B", row.b)):
        values = {
            "句子": side.sentence,
            "切片": json.dumps(side.tokens, ensure_ascii=False) if side.tokens is not None else "",
            "关注词": side.word, "关注词下标": str(side.index),
            "目标物": side.target, "参照物": side.reference, "动词": side.verb,
            "判定": bool_cell(side.extractable), "句法语义合理": bool_cell(side.grammar_semantic),
            "理由": side.extractable_reason, "判定来源": side.source,
        }
        result.update({label + column: value for column, value in values.items()})
    return result


def _csv_boolean(value: str, field: str) -> bool | None:
    value = value.strip().lower()
    if not value:
        return None
    if value not in ("true", "false"):
        raise ValueError(f"{field} 非法：{value!r}（只接受 true/false/空串）")
    return value == "true"


def _csv_side_mode(columns: Sequence[str], label: str) -> str | None:
    """判断一侧表头是新合并列还是旧两列；混用/缺一直接报错。"""
    new_column = label + GRAMMAR_SEMANTIC_COLUMN
    grammar_column = label + LEGACY_GRAMMAR_COLUMN
    semantic_column = label + LEGACY_SEMANTIC_COLUMN
    new = new_column in columns
    grammar = grammar_column in columns
    semantic = semantic_column in columns
    if new and (grammar or semantic):
        raise ValueError(
            f"{label} 侧新旧表头混用：{new_column} 不能与 "
            f"{grammar_column} / {semantic_column} 同时出现"
        )
    if new:
        return "new"
    if grammar and semantic:
        return "legacy"
    if grammar or semantic:
        missing = semantic_column if grammar else grammar_column
        raise ValueError(
            f"{label} 侧旧表头缺列：{missing}"
            f"（{grammar_column} 与 {semantic_column} 必须同时出现）"
        )
    return None


def _expected_pair_columns(columns: Sequence[str]) -> list[str]:
    modes = {label: _csv_side_mode(columns, label) for label in ("A", "B")}
    if (modes["A"], modes["B"]) in {("new", "legacy"), ("legacy", "new")}:
        raise ValueError(
            "A/B 两侧表头新旧混用：句法语义合理 与 语法正确/空间自洽 不能分侧使用"
        )
    side_columns = LEGACY_SIDE_COLUMNS if modes["A"] == "legacy" else SIDE_COLUMNS
    return [*PAIR_COMMON_COLUMNS, *[label + column for label in ("A", "B") for column in side_columns]]


def _csv_grammar_semantic(raw: dict[str, str], label: str) -> dict[str, Any]:
    """按该行实际字段恢复原始形状；旧两列保留真值再交给 contract 合并。"""
    new_column = label + GRAMMAR_SEMANTIC_COLUMN
    grammar_column = label + LEGACY_GRAMMAR_COLUMN
    semantic_column = label + LEGACY_SEMANTIC_COLUMN
    if new_column in raw:
        if grammar_column in raw or semantic_column in raw:
            raise ValueError(
                f"{label} 侧新旧表头混用：{new_column} 不能与 "
                f"{grammar_column} / {semantic_column} 同时出现"
            )
        return {"grammar_semantic": _csv_boolean(raw[new_column], new_column)}
    if grammar_column not in raw or semantic_column not in raw:
        missing = semantic_column if grammar_column in raw else grammar_column
        raise ValueError(
            f"{label} 侧旧表头缺列：{missing}"
            f"（{grammar_column} 与 {semantic_column} 必须同时出现）"
        )
    return {
        "grammatical": _csv_boolean(raw[grammar_column], grammar_column),
        "spatial_coherent": _csv_boolean(raw[semantic_column], semantic_column),
    }


def _pair_from_csv(raw: dict[str, str]) -> PairRow:
    record: dict[str, Any] = {
        "pair_schema_version": raw["句对版本"], "candidate_key": raw["candidate_key"],
        "source_file": raw["源文件"], "corpus_type": raw["语料类型"],
        "candidate": {"replacement": raw["替换词"]},
        "pair": {}, "pair_screening": {"status": raw["句对状态"]},
    }
    for label, name, focus_key in (("A", "a", "focus_word"), ("B", "b", "focus_word_b")):
        index_text = raw[label + "关注词下标"]
        if not index_text.isascii() or not index_text.isdigit():
            raise ValueError(f"{label}关注词下标 非法：{index_text!r}")
        grounding = {role: {"word": raw[label + column]} for role, column in
                     (("target", "目标物"), ("reference", "参照物"), ("verb", "动词"))}
        record[focus_key] = {"word": raw[label + "关注词"], "index": int(index_text), "grounding": grounding}
        try:
            tokens = json.loads(raw[label + "切片"]) if raw[label + "切片"] else None
        except json.JSONDecodeError as exc:
            raise ValueError(f"{label}切片 不是合法 JSON：{exc}") from exc
        record["pair"][name] = {"sentence": raw[label + "句子"], "slice": tokens}
        record["pair_screening"][name] = {
            "extractable": _csv_boolean(raw[label + "判定"], label + "判定"),
            **_csv_grammar_semantic(raw, label),
            "extractable_reason": raw[label + "理由"], "source": raw[label + "判定来源"],
        }
    return pair_from_record(record, raw["JSONL行号"])


def _iter_jsonl(source: Path) -> Iterator[tuple[int, PairRow]]:
    with source.open(encoding="utf-8-sig") as handle:
        for line_no, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise ValueError("不是 JSON 对象")
                row = pair_from_record(record, line_no)
            except ValueError as exc:
                raise ValueError(f"{source} 第 {line_no} 行：{exc}") from exc
            yield line_no, row


@contextmanager
def _large_csv_fields():
    """标准库默认仅允许 128 KiB；C long 的 32 位上限也兼容 Windows。"""
    previous = csv.field_size_limit()
    csv.field_size_limit(max(previous, 2**31 - 1))
    try:
        yield
    finally:
        csv.field_size_limit(previous)


def _iter_csv(source: Path) -> Iterator[tuple[int, PairRow]]:
    with _large_csv_fields(), source.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, strict=True)
        try:
            columns = reader.fieldnames or []
            expected = _expected_pair_columns(columns)
            missing = [column for column in expected if column not in columns]
            if missing:
                raise ValueError(f"缺列：{', '.join(missing)}；请使用 replace 句对导出 CSV")
            if len(columns) != len(set(columns)):
                raise ValueError("CSV 列名重复")
            for raw in reader:
                if None in raw or any(raw.get(column) is None for column in expected):
                    raise ValueError("CSV 行字段数与表头不一致")
                try:
                    row = _pair_from_csv(raw)
                except ValueError as exc:
                    raise ValueError(f"{source} 第 {reader.line_num} 行：{exc}") from exc
                yield reader.line_num, row
        except csv.Error as exc:
            raise ValueError(f"{source} 第 {reader.line_num} 行 CSV 解析失败：{exc}") from exc
        except ValueError as exc:
            if str(exc).startswith(str(source)):
                raise
            raise ValueError(f"{source} 第 {reader.line_num} 行：{exc}") from exc


def iter_pair_rows(
    path: str | Path, *, limit: int | None = None,
    progress_every: int = 50_000, progress_stream=None,
) -> Iterator[PairRow]:
    """逐行读 JSONL 或本工具导出的 CSV；只为查重保留 key 与首次行号。

    ``limit`` 只产出前 ``limit`` 条非空句对记录；``None`` 表示全部，``0`` 表示
    一条也不读，达到上限后不再读取/解析后续行。JSONL 与 CSV 都按句对记录计数。
    """
    if limit is not None and limit < 0:
        raise ValueError(f"limit 不能为负数，收到 {limit}")
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"找不到输入文件：{source}")
    if source.suffix.lower() == ".jsonl":
        iterator = _iter_jsonl(source)
    elif source.suffix.lower() == ".csv":
        iterator = _iter_csv(source)
    else:
        raise ValueError(f"只支持 replace .jsonl / .csv：{source}")
    if progress_every < 0:
        raise ValueError("progress_every 不能为负数")
    seen: dict[str, int] = {}
    with closing(iterator):
        if limit == 0:
            return
        for count, (line_no, row) in enumerate(iterator, 1):
            if row.key in seen:
                raise ValueError(
                    f"{source} 第 {line_no} 行 candidate_key 重复：{row.key!r}"
                    f"（首次位于第 {seen[row.key]} 行）"
                )
            seen[row.key] = line_no
            yield row
            if progress_every and count % progress_every == 0:
                print(f"{source.name}：已读取 {count} 条句对", file=progress_stream or sys.stderr, flush=True)
            if limit is not None and count >= limit:
                return


def update_stats(stats: Counter[str], row: PairRow) -> None:
    stats["records"] += 1
    stats[f"pair_status_{row.status}"] += 1
    for label, side in (("a", row.a), ("b", row.b)):
        for field, suffix in (("extractable", ""), ("grammar_semantic", "_grammar_semantic")):
            state = bool_cell(getattr(side, field)) or "null"
            stats[f"{label}{suffix}_{state}"] += 1


def same_file(left: Path, right: Path) -> bool:
    try:
        if left.resolve() == right.resolve():
            return True
        return left.samefile(right)
    except (OSError, RuntimeError):
        return False
