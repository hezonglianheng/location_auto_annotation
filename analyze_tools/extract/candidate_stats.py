# encoding: utf8

"""extract 候选级统计的统一口径（仅标准库）。

本模块同时服务 ``export_extract_verdicts_csv.py`` 与
``compare_extract_verdicts.py``，保证 JSONL 主文件和导出的逐候选 CSV 使用同一套
统计定义。统计输入 **不经过** consumer_view / ``eligible_candidates`` 过滤：
主文件里的每一条有效记录、每一个 ``candidates[]`` 都进入候选分母，包括
fail / skip / error / no_llm / limit 与迁移不完整的候选。

核心口径
--------

- **sentences**：有效记录数。JSONL 指每个非空、能解析为 JSON 对象的行；
  CSV 优先按 ``JSONL行号`` 分组，缺行号时按 ``(源文件, 原句)`` 分组。
- **candidates**：所有记录候选数之和。v3 读取主文件全部 ``candidates[]``；
  旧格式沿用 ``grounding_fields.iter_candidate_rows`` 的 selected-only 语义，
  并在统计结果里标记 ``legacy=true``。
- **最终三态**（只用于统计，不改变生产准入）：
  * candidate final pass = ``role_extract.status=pass`` 且
    ``lexeme_check.status=pass`` 且 ``screening.status=pass``，且没有
    ``candidate.error``、没有 ``migration.incomplete``；
  * candidate final fail = 任一阶段 ``status=fail``；
  * 其余 = skip（no_llm / limit / error / skip、前序 skip、迁移不完整、工程错误）。
  * sentence final pass = 至少一个 candidate final pass；
    fail = 没有 pass 且至少一个 candidate final fail；其余 skip。
- **stages**：role_extract / lexeme_check / screening 分别统计
  pass / fail / skip；screening 另列原始六态。没有阶段证据的旧格式计入 ``na``，
  不伪造成 pass 或 skip。
- **screening_fields**：grammar_semantic / extractable 的 true / false /
  unknown；``grammar_semantic`` 由契约合并读取（新键优先，旧格式回退
  ``grammatical`` / ``semantic`` / ``spatial_coherent``）。null 或缺失 = unknown。
- **eligible**：生产准入候选数（与 ``extract.records.eligible_candidates`` /
  ``verdict_status.judgement_eligible`` 同口径）以及至少一个 eligible 候选的句数。
  旧格式没有候选级准入证据时，按旧逐词严格状态 true/no_llm 近似；旧 JSONL 的
  选中候选使用整句生产准入。

``flatten_stats`` 输出 long-format 行：``scope``（overall/word）、``word``、
``metric``、``count``、``denominator``、``pct``。百分比固定两位小数；分母为 0
写 ``N/A``。组装比较差值时请使用 ``count`` / ``denominator`` 的未舍入值。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
import sys
from typing import Any, Iterable, Iterator, Mapping

if __package__:
    from .grounding_fields import (
        grammar_semantic_value,
        grounding_block_key,
        is_v3_record,
        iter_candidate_rows,
    )
    from .verdict_status import judgement_eligible, strict_verdict_state
else:  # pragma: no cover - 直接执行/测试时的兼容导入
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from grounding_fields import (  # noqa: E402
        grammar_semantic_value,
        grounding_block_key,
        is_v3_record,
        iter_candidate_rows,
    )
    from verdict_status import (  # noqa: E402
        judgement_eligible,
        strict_verdict_state,
    )

STATS_SCHEMA = "extract_candidate_stats"
STATS_SCHEMA_VERSION = "2.0"
"""统计结构版本。

1.0 → 2.0：``screening_fields`` 由 ``grammar`` / ``semantic`` / ``extractable``
三项改为 ``grammar_semantic`` / ``extractable`` 两项，合并列取自
:func:`extract.records.grammar_semantic_value`。自定义解析 ``summary.json`` /
``file_stats.csv`` 的调用方需同步。
"""

FINAL_STATES = ("pass", "fail", "skip")
STAGE_NAMES = ("role_extract", "lexeme_check", "screening")
STAGE_BUCKETS = ("pass", "fail", "skip", "na")
SCREENING_RAW_STATES = ("pass", "fail", "skip", "no_llm", "limit", "error")
SCREENING_FIELD_NAMES = ("grammar_semantic", "extractable")
FIELD_BUCKETS = ("true", "false", "unknown")
ELIGIBLE_SCREENING_STATUSES = frozenset({"pass", "no_llm"})
STAGE_STATUSES = frozenset({"pass", "fail", "skip"})


def validate_v3_record(record: dict[str, Any], where: str) -> None:
    """调用生产 v3 记录契约校验，并把错误包上来源/行号。"""
    try:
        from extract.records import validate_record
    except ImportError:  # 直接运行脚本且仓库根不在 sys.path 时补上
        root = Path(__file__).resolve().parents[2]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from extract.records import validate_record
    try:
        validate_record(record)
    except ValueError as exc:
        raise ValueError(f"{where} v3 记录不满足生产契约：{exc}") from exc


def validate_csv_candidate_row(row: Mapping[str, Any]) -> None:
    """校验一行逐候选 CSV；旧格式行不抛错，v3 行复用统计事实校验。"""
    candidate_fact_from_csv(row)


def _status(value: Any) -> str | None:
    """阶段状态；缺失/非法值 = 无证据（None），不伪造成 skip。"""
    return value if isinstance(value, str) and value in STAGE_STATUSES else None


def _screening_status(value: Any) -> str | None:
    return value if isinstance(value, str) and value in SCREENING_RAW_STATES else None


def _tri(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def candidate_final_state(
    role_status: str | None,
    lexeme_status: str | None,
    screening_status: str | None,
    *,
    error: bool = False,
    migration_incomplete: bool = False,
) -> str:
    """候选最终三态；fail 优先于 pass，其余一律 skip。"""
    if "fail" in (role_status, lexeme_status, screening_status):
        return "fail"
    if (
        role_status == "pass"
        and lexeme_status == "pass"
        and screening_status == "pass"
        and not error
        and not migration_incomplete
    ):
        return "pass"
    return "skip"


def candidate_is_eligible(
    role_status: str | None,
    lexeme_status: str | None,
    screening_status: str | None,
    *,
    error: bool = False,
    migration_incomplete: bool = False,
) -> bool:
    """生产准入口径：前两阶段 pass，筛选 pass/no_llm，且不是错误/迁移不完整。"""
    if error or migration_incomplete:
        return False
    return (
        role_status == "pass"
        and lexeme_status == "pass"
        and screening_status in ELIGIBLE_SCREENING_STATUSES
    )


def sentence_final_state(final_states: Iterable[str]) -> str:
    """整句最终三态：有 pass 即 pass；否则有 fail 即 fail；否则 skip。"""
    states = list(final_states)
    if any(state == "pass" for state in states):
        return "pass"
    if any(state == "fail" for state in states):
        return "fail"
    return "skip"


def stage_bucket(status: str | None) -> str:
    """把阶段原始状态归入 pass/fail/skip/na；no_llm/limit/error 归 skip。"""
    if status == "pass":
        return "pass"
    if status == "fail":
        return "fail"
    if status in {"skip", "no_llm", "limit", "error"}:
        return "skip"
    return "na"


def _bucket(value: bool | None) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return "unknown"


@dataclass
class CandidateFact:
    """一个候选的只读统计事实；已经完成三态/字段/准入归一化。"""

    word: str
    final: str
    role_status: str | None
    lexeme_status: str | None
    screening_status: str | None
    grammar_semantic: bool | None
    extractable: bool | None
    eligible: bool
    legacy: bool = False


@dataclass
class SentenceFact:
    """一条原句的候选事实集合。"""

    key: tuple[Any, ...]
    candidates: list[CandidateFact] = field(default_factory=list)


def candidate_fact_from_v3(candidate: Mapping[str, Any]) -> CandidateFact:
    role = candidate.get("role_extract")
    lexeme = candidate.get("lexeme_check")
    screening = candidate.get("screening")
    role_status = _status(role.get("status")) if isinstance(role, Mapping) else None
    lexeme_status = _status(lexeme.get("status")) if isinstance(lexeme, Mapping) else None
    screening_status = (
        _screening_status(screening.get("status")) if isinstance(screening, Mapping) else None
    )
    error = isinstance(candidate.get("error"), dict)
    migration = candidate.get("migration")
    migration_incomplete = (
        isinstance(migration, Mapping) and migration.get("incomplete") is True
    )
    grammar_semantic = grammar_semantic_value(screening)
    extractable = (
        _tri(screening.get("extractable")) if isinstance(screening, Mapping) else None
    )
    return CandidateFact(
        word=_text(candidate.get("word")),
        final=candidate_final_state(
            role_status,
            lexeme_status,
            screening_status,
            error=error,
            migration_incomplete=migration_incomplete,
        ),
        role_status=role_status,
        lexeme_status=lexeme_status,
        screening_status=screening_status,
        grammar_semantic=grammar_semantic,
        extractable=extractable,
        eligible=candidate_is_eligible(
            role_status,
            lexeme_status,
            screening_status,
            error=error,
            migration_incomplete=migration_incomplete,
        ),
        legacy=False,
    )


def _legacy_verdict_by_index(record: Mapping[str, Any]) -> dict[Any, dict]:
    screening = record.get("screening")
    verdicts = screening.get("verdicts") if isinstance(screening, Mapping) else None
    result: dict[Any, dict] = {}
    if not isinstance(verdicts, list):
        return result
    for verdict in verdicts:
        if not isinstance(verdict, dict):
            continue
        index = verdict.get("index")
        if isinstance(index, bool):
            continue
        if index not in result:
            result[index] = verdict
    return result


def _legacy_fact_from_verdict(
    word: str, verdict: Mapping[str, Any] | None, *, sentence_eligible: bool
) -> CandidateFact:
    """旧格式候选：阶段证据 N/A，final 由旧逐词严格状态近似。"""
    if isinstance(verdict, Mapping):
        strict = strict_verdict_state(dict(verdict))
        grammar_semantic = grammar_semantic_value(verdict)
        extractable = _tri(verdict.get("extractable"))
    else:
        strict = "unknown"
        grammar_semantic = extractable = None
    final = {"true": "pass", "false": "fail"}.get(strict, "skip")
    # 旧 JSONL 没有候选级准入：选中的候选沿用整句生产准入。
    eligible = bool(sentence_eligible)
    return CandidateFact(
        word=word,
        final=final,
        role_status=None,
        lexeme_status=None,
        screening_status=None,
        grammar_semantic=grammar_semantic,
        extractable=extractable,
        eligible=eligible,
        legacy=True,
    )


def _csv_value(row: Mapping[str, Any], name: str) -> str:
    value = row.get(name)
    return value.strip() if isinstance(value, str) else ""


def _csv_faithful_text(row: Mapping[str, Any], name: str) -> str:
    """按原样读取一个字符串单元格，不做 strip。

    与生产 ``verdict_status`` / 比较器的口径一致：``source`` 按精确字符串判断
    ``error`` / ``limit`` / ``no_llm``，``" limit "`` 与 ``limit`` 不是同一状态。
    只用于这类逐词判定来源列；其余字段仍走 :func:`_csv_value`（去空白）。
    """
    value = row.get(name)
    return value if isinstance(value, str) else ""


def _csv_bool(value: Any) -> bool | None:
    text = _csv_value({"value": value}, "value").lower()
    if text == "true":
        return True
    if text == "false":
        return False
    return None


def _csv_bool_strict(value: Any, field: str, where: str) -> bool | None:
    text = _csv_value({"value": value}, "value").lower()
    if not text:
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    raise ValueError(f"{where} 的 {field} 非法：{text!r}（只接受 true/false/空串）")


_CSV_LEGACY_GRAMMAR_FIELDS = ("grammar", "grammatical")
"""旧 CSV 的语法列：v3 候选级导出用 ``grammar``，更早的逐词导出用 ``grammatical``。"""
_CSV_LEGACY_SEMANTIC_FIELDS = ("semantic", "spatial_coherent")
"""旧 CSV 的语义列：v3 候选级导出用 ``semantic``，更早的逐词导出用 ``spatial_coherent``。"""


def _csv_legacy_side(
    row: Mapping[str, Any], names: tuple[str, ...], where: str
) -> tuple[bool | None, bool]:
    """读取一组同义旧列；返回 ``(值, 是否出现)``，同义列冲突直接报错。"""
    present = [name for name in names if name in row]
    if not present:
        return None, False
    value = _csv_bool_strict(row.get(present[0]), present[0], where)
    for name in present[1:]:
        other = _csv_bool_strict(row.get(name), name, where)
        if other != value:
            raise ValueError(
                f"{where} 的 {present[0]} 与 {name} 冲突：{value!r} != {other!r}"
            )
    return value, True


def grammar_semantic_from_csv(row: Mapping[str, Any], where: str) -> bool | None:
    """从 CSV 行恢复合并后的句法语义判定。

    - 新导出的 ``grammar_semantic`` 列优先，且不能与旧列同时出现（混用无法判断
      以哪组为准）；
    - 旧 CSV 读取成对的 ``grammar`` / ``semantic`` 或 ``grammatical`` /
      ``spatial_coherent``，按契约合并：任一明确 False → False，两者都 True →
      True，其余（含空串）→ None；
    - 只出现一组旧列中的一半属于导出损坏，直接报错，不静默降级成 unknown；
    - 新旧句法语义列都不存在（更早的 CSV）→ None。
    """
    legacy_present = any(
        name in row
        for name in _CSV_LEGACY_GRAMMAR_FIELDS + _CSV_LEGACY_SEMANTIC_FIELDS
    )
    if "grammar_semantic" in row:
        if legacy_present:
            raise ValueError(
                f"{where} 同时含 grammar_semantic 与旧 grammar/semantic 列，"
                "新旧列组不能混用；请重新导出或删除其中一组"
            )
        return _csv_bool_strict(row.get("grammar_semantic"), "grammar_semantic", where)
    grammar, has_grammar = _csv_legacy_side(row, _CSV_LEGACY_GRAMMAR_FIELDS, where)
    semantic, has_semantic = _csv_legacy_side(row, _CSV_LEGACY_SEMANTIC_FIELDS, where)
    if not has_grammar and not has_semantic:
        return None
    if not has_grammar or not has_semantic:
        present = sorted(
            name
            for name in _CSV_LEGACY_GRAMMAR_FIELDS + _CSV_LEGACY_SEMANTIC_FIELDS
            if name in row
        )
        raise ValueError(
            f"{where} 的旧句法语义列不完整：只出现 {', '.join(present)}；"
            "需要 grammar + semantic 或 grammatical + spatial_coherent 成对出现"
        )
    grammar_name = next(
        name for name in _CSV_LEGACY_GRAMMAR_FIELDS if name in row
    )
    semantic_name = next(
        name for name in _CSV_LEGACY_SEMANTIC_FIELDS if name in row
    )
    # 合并语义只保留一份实现：与 JSONL / 生产共用共享契约。
    return grammar_semantic_value({grammar_name: grammar, semantic_name: semantic})


def _csv_stage_status(value: Any, field: str, where: str) -> str:
    text = _csv_value({"value": value}, "value")
    if text not in STAGE_STATUSES:
        raise ValueError(f"{where} 的 {field} 非法：{text!r}（只接受 pass/fail/skip）")
    return text


def candidate_fact_from_csv(row: Mapping[str, Any]) -> CandidateFact:
    """从逐候选 CSV 行恢复统计事实。

    v3 行需带 ``candidate_index`` / ``role_status`` / ``lexeme_status`` /
    ``screening_status``；旧版 CSV 没有这些列，阶段记 N/A，final 由旧严格状态近似。
    v3 行会校验状态枚举与 pass/fail 字段矛盾，错误信息带行号和候选序号。
    """
    candidate_index = _csv_value(row, "candidate_index")
    role_raw = _csv_value(row, "role_status")
    lexeme_raw = _csv_value(row, "lexeme_status")
    screening_raw = _csv_value(row, "screening_status")
    schema_marker = (
        _csv_value(row, "extract_schema_version")
        or _csv_value(row, "schema_version")
    )
    is_v3 = schema_marker == "3.0" or bool(
        candidate_index or role_raw or lexeme_raw or screening_raw
    )
    word = _csv_value(row, "方位词")
    if is_v3:
        line_no = _csv_value(row, "JSONL行号") or _csv_value(row, "源文件") or "?"
        candidate_no = candidate_index or "?"
        where = f"CSV 第 {line_no} 行候选 {candidate_no}"
        if not candidate_index:
            raise ValueError(
                f"{where} 的 candidate_index 缺失；v3 行的 candidate_index 必须是正整数"
            )
        try:
            parsed_index = int(candidate_index)
        except ValueError:
            parsed_index = 0
        if parsed_index <= 0:
            raise ValueError(
                f"{where} 的 candidate_index 非法：{candidate_index!r}"
                "（v3 行必须是正整数，CSV 字符串数字允许）"
            )
        role_status = _csv_stage_status(role_raw, "role_status", where)
        lexeme_status = _csv_stage_status(lexeme_raw, "lexeme_status", where)
        screening_status = _screening_status(screening_raw)
        if screening_status is None:
            raise ValueError(
                f"{where} 的 screening_status 非法：{screening_raw!r}"
                "（只接受 pass/fail/skip/no_llm/limit/error）"
            )
        grammar_semantic = grammar_semantic_from_csv(row, where)
        extractable = _csv_bool_strict(row.get("extractable"), "extractable", where)
        if screening_status in {"pass", "fail"}:
            if any(value is None for value in (grammar_semantic, extractable)):
                raise ValueError(
                    f"{where} 的 screening_status={screening_status} 但 "
                    "grammar_semantic/extractable 存在 null/空串；"
                    "pass/fail 行两项都必须是布尔"
                )
            if screening_status == "pass" and not all(
                value is True for value in (grammar_semantic, extractable)
            ):
                raise ValueError(
                    f"{where} 的 screening_status=pass 但 grammar_semantic/extractable"
                    f" 未全部为 true：{grammar_semantic!r}/{extractable!r}"
                )
            if screening_status == "fail" and not any(
                value is False for value in (grammar_semantic, extractable)
            ):
                raise ValueError(
                    f"{where} 的 screening_status=fail 但 grammar_semantic/extractable"
                    f" 没有 false：{grammar_semantic!r}/{extractable!r}"
                )
        error_stage = _csv_value(row, "candidate_error_stage")
        error_reason = _csv_value(row, "candidate_error_reason")
        if bool(error_stage) != bool(error_reason):
            raise ValueError(
                f"{where} 的 candidate_error_stage / candidate_error_reason "
                "必须同时为空或同时非空"
            )
        error = bool(error_stage and error_reason)
        migration_incomplete = (
            _csv_bool_strict(
                row.get("migration_incomplete"), "migration_incomplete", where
            )
            is True
        )
        if not migration_incomplete:
            if screening_status in {"pass", "fail", "no_llm"} and (
                role_status != "pass" or lexeme_status != "pass"
            ):
                raise ValueError(
                    f"{where} 的 screening_status={screening_status} 要求 "
                    f"role_status/lexeme_status 均为 pass，实际为 "
                    f"{role_status!r}/{lexeme_status!r}"
                )
            if role_status == "fail" and lexeme_status != "skip":
                raise ValueError(
                    f"{where} 的 role_status=fail 时 lexeme_status 必须为 skip，"
                    f"实际为 {lexeme_status!r}"
                )
            if lexeme_status == "fail" and role_status != "pass":
                raise ValueError(
                    f"{where} 的 lexeme_status=fail 时 role_status 必须为 pass，"
                    f"实际为 {role_status!r}"
                )
            if (
                role_status == "pass"
                and lexeme_status == "pass"
                and screening_status == "skip"
                and not error
            ):
                raise ValueError(
                    f"{where} 的 role/extract 与 lexeme 均 pass 时不能把 "
                    "screening_status 留成 skip（且无 candidate_error）"
                )
        return CandidateFact(
            word=word,
            final=candidate_final_state(
                role_status,
                lexeme_status,
                screening_status,
                error=error,
                migration_incomplete=migration_incomplete,
            ),
            role_status=role_status,
            lexeme_status=lexeme_status,
            screening_status=screening_status,
            grammar_semantic=grammar_semantic,
            extractable=extractable,
            eligible=candidate_is_eligible(
                role_status,
                lexeme_status,
                screening_status,
                error=error,
                migration_incomplete=migration_incomplete,
            ),
            legacy=False,
        )

    line_no = _csv_value(row, "JSONL行号") or _csv_value(row, "源文件") or "?"
    where = f"CSV 第 {line_no} 行候选 ?"
    grammar_semantic = grammar_semantic_from_csv(row, where)
    verdict = {
        "extractable": _csv_bool(row.get("extractable")),
        "grammar_semantic": grammar_semantic,
        # 来源按原样保留：strip 会把 " limit " 误读成 limit，与比较器/生产冲突。
        "source": _csv_faithful_text(row, "逐词判定来源") or None,
    }
    strict = strict_verdict_state(verdict)
    final = {"true": "pass", "false": "fail"}.get(strict, "skip")
    sentence_eligible = _csv_bool(row.get("整句准入"))
    if sentence_eligible is None:
        sentence_eligible = strict in {"true", "no_llm"}
    return CandidateFact(
        word=word,
        final=final,
        role_status=None,
        lexeme_status=None,
        screening_status=None,
        grammar_semantic=grammar_semantic,
        extractable=_csv_bool(row.get("extractable")),
        eligible=bool(sentence_eligible),
        legacy=True,
    )


def _record_sentence_key(line_no: int | None) -> tuple[Any, ...]:
    return ("line", line_no if line_no is not None else 0)


def csv_sentence_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """CSV 句键：优先 JSONL行号，缺失时用 (源文件, 原句)。"""
    line_no = _csv_value(row, "JSONL行号")
    if line_no:
        return ("line", line_no)
    return (
        "sentence",
        _csv_value(row, "源文件"),
        _csv_value(row, "原句"),
    )


class CandidateStatsAccumulator:
    """一次流式读取中的候选统计累加器。

    JSONL 按记录立即并入 overall / by_word 桶，不保存句子或候选对象；
    只有 CSV 输入保留按句分组的缓冲，因为同一句的多行可能分散在流中。
    """

    def __init__(
        self,
        fmt: str,
        *,
        source: str | Path | None = None,
        validate_v3: bool = True,
    ) -> None:
        self.fmt = fmt
        self.source = str(source) if source is not None else ""
        self.validate_v3 = validate_v3
        self.sentences: dict[tuple[Any, ...], SentenceFact] = {}
        self._overall = _Aggregate()
        self._by_word: dict[str, _Aggregate] = {}
        self.records = 0
        self.v3_records = 0
        self.legacy_records = 0
        self.legacy_rows = 0

    def _where(self, line_no: int | None) -> str:
        location = f"第 {line_no} 行" if line_no is not None else "未知行"
        return f"{self.source} {location}" if self.source else location

    def add_record(
        self, record: Mapping[str, Any], *, line_no: int | None = None
    ) -> None:
        """加入一条 JSONL 记录；旧格式按实际 grounding 块统计 selected candidates。"""
        if not isinstance(record, Mapping):
            return
        record_dict = dict(record)
        declared_v3 = record_dict.get("schema_version") == "3.0"
        v3_record = is_v3_record(record_dict)
        where = self._where(line_no)
        if declared_v3 and not v3_record:
            raise ValueError(
                f"{where} 声明 schema_version=3.0 但结构不完整："
                "需要 sentence/tokens/sources/candidates[] 字段"
            )
        self.records += 1
        facts: list[CandidateFact] = []
        if v3_record:
            if self.validate_v3:
                validate_v3_record(record_dict, where)
            self.v3_records += 1
            candidates = record_dict.get("candidates")
            if isinstance(candidates, list):
                for candidate in candidates:
                    if isinstance(candidate, Mapping):
                        facts.append(candidate_fact_from_v3(candidate))
            _accumulate_facts(self._overall, self._by_word, facts)
            return

        self.legacy_records += 1
        try:
            record_eligible = judgement_eligible(record_dict)
        except Exception:  # pragma: no cover - 旧数据形状异常时不影响统计
            record_eligible = False
        verdict_by_index = _legacy_verdict_by_index(record_dict)
        block_key = grounding_block_key(record_dict)
        try:
            items = list(iter_candidate_rows(record_dict, block_key=block_key))
        except (TypeError, ValueError):
            items = []
        for item in items:
            index = item.get("index")
            verdict = verdict_by_index.get(index)
            facts.append(
                _legacy_fact_from_verdict(
                    _text(item.get("word")),
                    verdict,
                    sentence_eligible=record_eligible,
                )
            )
        _accumulate_facts(self._overall, self._by_word, facts)

    def add_csv_row(
        self, row: Mapping[str, Any], *, line_no: int | None = None
    ) -> None:
        """加入一行逐候选 CSV；句键优先 JSONL行号。"""
        key = csv_sentence_key(row)
        sentence = self.sentences.setdefault(key, SentenceFact(key))
        fact = candidate_fact_from_csv(row)
        sentence.candidates.append(fact)
        if fact.legacy:
            self.legacy_rows += 1
        self.records += 1

    @property
    def legacy(self) -> bool:
        return self.legacy_records > 0 or self.legacy_rows > 0

    def build(self) -> dict[str, Any]:
        if self.fmt == "csv":
            return build_stats(self.sentences.values(), fmt=self.fmt, legacy=self.legacy)
        return _stats_payload(
            self._overall, self._by_word, fmt=self.fmt, legacy=self.legacy
        )


@dataclass
class _Aggregate:
    sentences: int = 0
    candidates: int = 0
    eligible_sentences: int = 0
    candidate_final: Counter[str] = field(default_factory=Counter)
    sentence_final: Counter[str] = field(default_factory=Counter)
    stages: dict[str, Counter[str]] = field(
        default_factory=lambda: {name: Counter() for name in STAGE_NAMES}
    )
    screening_raw: Counter[str] = field(default_factory=Counter)
    fields: dict[str, Counter[str]] = field(
        default_factory=lambda: {name: Counter() for name in SCREENING_FIELD_NAMES}
    )
    eligible_candidates: int = 0

    def add_sentence(self, final: str) -> None:
        self.sentences += 1
        self.sentence_final[final] += 1

    def add_candidate(self, fact: CandidateFact) -> None:
        self.candidates += 1
        self.candidate_final[fact.final] += 1
        for name, status in (
            ("role_extract", fact.role_status),
            ("lexeme_check", fact.lexeme_status),
            ("screening", fact.screening_status),
        ):
            self.stages[name][stage_bucket(status)] += 1
        raw = fact.screening_status if fact.screening_status else "na"
        self.screening_raw[raw] += 1
        for name, value in (
            ("grammar_semantic", fact.grammar_semantic),
            ("extractable", fact.extractable),
        ):
            self.fields[name][_bucket(value)] += 1
        if fact.eligible:
            self.eligible_candidates += 1

    def add_eligible_sentence(self) -> None:
        self.eligible_sentences += 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "sentences": self.sentences,
            "candidates": self.candidates,
            "candidate_final": {
                state: self.candidate_final.get(state, 0) for state in FINAL_STATES
            },
            "sentence_final": {
                state: self.sentence_final.get(state, 0) for state in FINAL_STATES
            },
            "stages": {
                name: {
                    **{bucket: self.stages[name].get(bucket, 0) for bucket in STAGE_BUCKETS[:3]},
                    "na": self.stages[name].get("na", 0),
                    **(
                        {
                            "raw": {
                                state: self.screening_raw.get(state, 0)
                                for state in SCREENING_RAW_STATES
                            },
                            "raw_na": self.screening_raw.get("na", 0),
                        }
                        if name == "screening"
                        else {}
                    ),
                }
                for name in STAGE_NAMES
            },
            "screening_fields": {
                name: {
                    bucket: self.fields[name].get(bucket, 0)
                    for bucket in FIELD_BUCKETS
                }
                for name in SCREENING_FIELD_NAMES
            },
            "eligible": {
                "candidates": self.eligible_candidates,
                "sentences": self.eligible_sentences,
            },
        }


def _accumulate_facts(
    overall: _Aggregate,
    by_word: dict[str, _Aggregate],
    facts: list[CandidateFact],
) -> None:
    """把一条句子的候选事实并入 overall 与 by_word；不保存句子对象。"""
    overall.add_sentence(sentence_final_state(fact.final for fact in facts))
    if any(fact.eligible for fact in facts):
        overall.add_eligible_sentence()
    groups: dict[str, list[CandidateFact]] = {}
    for fact in facts:
        groups.setdefault(fact.word, []).append(fact)
    for word, word_facts in groups.items():
        aggregate = by_word.setdefault(word, _Aggregate())
        aggregate.add_sentence(sentence_final_state(fact.final for fact in word_facts))
        if any(fact.eligible for fact in word_facts):
            aggregate.add_eligible_sentence()
        for fact in word_facts:
            aggregate.add_candidate(fact)
    for fact in facts:
        overall.add_candidate(fact)


def _stats_payload(
    overall: _Aggregate,
    by_word: dict[str, _Aggregate],
    *,
    fmt: str,
    legacy: bool,
) -> dict[str, Any]:
    return {
        "schema": STATS_SCHEMA,
        "schema_version": STATS_SCHEMA_VERSION,
        "corpus_schema_version": "3.0",
        "format": fmt,
        "legacy": bool(legacy),
        "overall": overall.to_dict(),
        "by_word": {
            word: by_word[word].to_dict() for word in sorted(by_word)
        },
    }


def build_stats(
    sentences: Iterable[SentenceFact], *, fmt: str, legacy: bool
) -> dict[str, Any]:
    """把句级事实聚合为 JSON 可序列化统计。"""
    overall = _Aggregate()
    by_word: dict[str, _Aggregate] = {}
    for sentence in sentences:
        _accumulate_facts(overall, by_word, sentence.candidates)
    return _stats_payload(overall, by_word, fmt=fmt, legacy=legacy)


def _pct(count: int, denominator: int) -> str:
    if not denominator:
        return "N/A"
    return f"{count / denominator * 100:.2f}%"


def flatten_stats(stats: Mapping[str, Any]) -> list[dict[str, Any]]:
    """生成 long-format 统计行：scope/word/metric/count/denominator/pct。"""
    rows: list[dict[str, Any]] = []
    overall = stats.get("overall") or {}
    rows.extend(_flatten_block("overall", "", overall))
    by_word = stats.get("by_word") or {}
    for word in sorted(by_word):
        rows.extend(_flatten_block("word", word, by_word[word]))
    return rows


def _flatten_block(scope: str, word: str, block: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    sentences = int(block.get("sentences") or 0)
    candidates = int(block.get("candidates") or 0)

    def emit(metric: str, count: int, denominator: int) -> dict[str, Any]:
        return {
            "scope": scope,
            "word": word,
            "metric": metric,
            "count": count,
            "denominator": denominator,
            "pct": _pct(count, denominator),
        }

    yield emit("sentences", sentences, sentences)
    yield emit("candidates", candidates, candidates)
    for state in FINAL_STATES:
        yield emit(
            f"candidate_final.{state}",
            int((block.get("candidate_final") or {}).get(state, 0)),
            candidates,
        )
    for state in FINAL_STATES:
        yield emit(
            f"sentence_final.{state}",
            int((block.get("sentence_final") or {}).get(state, 0)),
            sentences,
        )
    stages = block.get("stages") or {}
    for name in STAGE_NAMES:
        stage = stages.get(name) or {}
        for bucket in STAGE_BUCKETS:
            yield emit(
                f"stage.{name}.{bucket}",
                int(stage.get(bucket, 0)),
                candidates,
            )
    screening = (stages.get("screening") or {}).get("raw") or {}
    for state in SCREENING_RAW_STATES:
        yield emit(
            f"stage.screening.raw.{state}",
            int(screening.get(state, 0)),
            candidates,
        )
    yield emit(
        "stage.screening.raw.na",
        int((stages.get("screening") or {}).get("raw_na", 0)),
        candidates,
    )
    fields = block.get("screening_fields") or {}
    for name in SCREENING_FIELD_NAMES:
        values = fields.get(name) or {}
        for bucket in FIELD_BUCKETS:
            yield emit(
                f"field.{name}.{bucket}",
                int(values.get(bucket, 0)),
                candidates,
            )
    eligible = block.get("eligible") or {}
    yield emit("eligible.candidates", int(eligible.get("candidates", 0)), candidates)
    yield emit("eligible.sentences", int(eligible.get("sentences", 0)), sentences)


def raw_pct(count: int, denominator: int) -> float | None:
    """未舍入比例；分母为 0 返回 None，供比较计算百分点差。"""
    return count / denominator if denominator else None


def format_pp_delta(delta: float | None) -> str:
    """百分点差：两位小数并带 ``pp``；任一极缺分母时 N/A。"""
    if delta is None:
        return "N/A"
    sign = "+" if delta >= 0 else ""
    return f"{sign}{delta * 100:.2f}pp"
