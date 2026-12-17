# encoding: utf8

"""补判的错误选择器、记录格式校验、签名与检查点读写。

错误类型只匹配筛选理由，不扫描句子正文；同一输入文件不允许混合 v3 与旧格式。
检查点与补判输入/模型/规则/提示语/选择器签名绑定，签名不一致时拒绝续跑。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from extract import records as record_schema
from extract.llm_screen import sentence_screening
from utils.pipeline.file_paths import atomic_write_text


@dataclass(frozen=True)
class ErrorRule:
    """一种可补判的错误类型：只匹配筛选理由，不扫描句子正文。"""

    name: str
    description: str
    pattern: re.Pattern[str]


ERROR_RULES: dict[str, ErrorRule] = {
    "insufficient_balance": ErrorRule(
        "insufficient_balance",
        "402 / Insufficient Balance / 余额不足",
        re.compile(r"(?<!\d)402(?!\d)|insufficient\s+balance|余额不足", re.IGNORECASE),
    ),
    "timeout": ErrorRule(
        "timeout",
        "timeout / timed out / 超时",
        re.compile(r"timeout|timed\s*out|超时", re.IGNORECASE),
    ),
    "http_5xx": ErrorRule(
        "http_5xx",
        "HTTP 5xx / Internal Server Error / Service Unavailable 等",
        re.compile(
            r"(?:error\s*code|http(?:\s*status)?|status(?:\s*code)?|错误码|状态码)"
            r"[^\n]{0,40}\b5\d{2}\b"
            r"|internal\s+server\s+error|service\s+unavailable|bad\s+gateway|gateway\s+timeout",
            re.IGNORECASE,
        ),
    ),
    "incomplete_batch": ErrorRule(
        "incomplete_batch",
        "批量响应不完整",
        re.compile(r"批量响应不完整"),
    ),
    "missing_fields": ErrorRule(
        "missing_fields",
        "模型未完整给出句法语义判定（旧记录为语法和空间自洽判定）",
        re.compile(r"模型未(?:完整)?给出(?:句法语义|语法和空间(?:自洽|语义))判定"),
    ),
}
"""内置错误类型。默认只用 insufficient_balance；新增类型只需在这里加一项。"""

DEFAULT_ERROR_TYPES: tuple[str, ...] = ("insufficient_balance",)
"""不传 --error-type 时仅处理 402 / Insufficient Balance / 余额不足。"""


@dataclass(frozen=True)
class ErrorSelector:
    """按类型和自定义关键词选择要补判的记录/verdict。"""

    types: tuple[str, ...]
    keywords: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        unknown = [name for name in self.types if name not in ERROR_RULES]
        if unknown:
            raise ValueError(
                f"未知错误类型：{'、'.join(unknown)}；可用：{'、'.join(ERROR_RULES)}"
            )

    def matches_reason(self, reason: Any) -> bool:
        if not isinstance(reason, str) or not reason.strip():
            return False
        if any(ERROR_RULES[name].pattern.search(reason) for name in self.types):
            return True
        lowered = reason.casefold()
        return any(keyword.casefold() in lowered for keyword in self.keywords if keyword)

    def matches_verdict(self, verdict: Any) -> bool:
        if not isinstance(verdict, dict):
            return False
        if "status" in verdict:
            # v3 screening 块（逐词 verdict 没有 status）：只有 error 才是可补判目标；
            # 已 pass/fail 不重跑。
            if verdict.get("status") != sentence_screening.SCREENING_ERROR:
                return False
            return self.matches_reason(record_schema.extractable_reason(verdict))
        if verdict.get("source") == "llm":
            return False
        if sentence_screening.verdict_status(verdict) != sentence_screening.SCREENING_ERROR:
            return False
        return self.matches_reason(record_schema.extractable_reason(verdict))

    def matches_record(self, record: dict) -> bool:
        if record_schema.is_v3_record(record):
            if record_schema.summary_status(record) != sentence_screening.SCREENING_ERROR:
                return False
            for candidate in record.get("candidates") or ():
                if not isinstance(candidate, dict):
                    continue
                if isinstance(candidate.get("error"), dict):
                    continue
                if isinstance(candidate.get("migration"), dict):
                    if candidate["migration"].get("incomplete") is True:
                        continue
                role = (candidate.get("role_extract") or {}).get("status")
                lexeme = (candidate.get("lexeme_check") or {}).get("status")
                if role != "pass" or lexeme != "pass":
                    continue
                if self.matches_verdict(candidate.get("screening")):
                    return True
            return False
        if sentence_screening.screening_status(record) != sentence_screening.SCREENING_ERROR:
            return False
        block = record.get("screening")
        if not isinstance(block, dict):
            return False
        if self.matches_reason(record_schema.extractable_reason(block)):
            return True
        verdicts = block.get("verdicts")
        if isinstance(verdicts, list):
            for verdict in verdicts:
                if self.matches_verdict(verdict):
                    return True
        return False

    def signature(self) -> dict[str, Any]:
        return {
            "types": sorted(set(self.types)),
            "keywords": sorted(set(self.keywords)),
        }

    def describe(self) -> str:
        types = "、".join(sorted(set(self.types)))
        if self.keywords:
            keywords = "、".join(sorted(set(self.keywords)))
            return f"{types}；自定义关键词：{keywords}"
        return types


_CHECKPOINT_VERSION = 1
"""checkpoint 结构版本；错误选择器不同或未知版本 checkpoint 都要求重跑。

只新增可选字段时不升版本，旧 checkpoint 缺少 ``record_format`` 仍可续跑。
"""


def _line_ending(raw: bytes) -> bytes:
    if raw.endswith(b"\r\n"):
        return b"\r\n"
    if raw.endswith(b"\n"):
        return b"\n"
    return b""


def _encode_record(record: dict, original: bytes) -> bytes:
    """改写记录时保留原行的换行风格；未命中行则完全不重新序列化。"""
    return json.dumps(record, ensure_ascii=False).encode("utf-8") + _line_ending(original)


def _validate_v3_record(
    record: dict, input_path: Path, line_no: int, *, stage: str
) -> None:
    """声明为 v3 或形如 v3 的记录必须通过数据契约，不能降级成旧格式。"""
    declared_v3 = record.get("schema_version") == record_schema.SCHEMA_VERSION
    if not (declared_v3 or record_schema.is_v3_record(record)):
        return
    try:
        record_schema.validate_record(record)
    except ValueError as exc:
        raise ValueError(
            f"输入文件 {input_path} 第 {line_no} 行{stage}的 v3 记录不通过 validate_record：{exc}"
        ) from exc


def _record_format(record: dict) -> str:
    """单条记录的文件级格式：声明 3.0 或形如 v3 即 v3，其余按旧格式。"""
    if record.get("schema_version") == record_schema.SCHEMA_VERSION:
        return "v3"
    return "v3" if record_schema.is_v3_record(record) else "legacy"


def _format_mismatch_error(
    input_path: Path, line_no: int, current_format: str, known_format: str
) -> ValueError:
    return ValueError(
        f"输入文件 {input_path} 第 {line_no} 行是 {current_format} 记录，"
        f"但同一文件此前已出现 {known_format} 记录；请先统一格式再补判"
    )


def _note_record_format(
    stats: dict[str, Any], record: dict, input_path: Path, line_no: int
) -> None:
    """维护文件级格式标记；同一文件出现两种格式时立即拒绝。"""
    current_format = _record_format(record)
    known_format = stats.get("record_format")
    if known_format is None:
        stats["record_format"] = current_format
    elif known_format != current_format:
        raise _format_mismatch_error(
            input_path, line_no, current_format, known_format
        )


def _scan_prefix_format(
    input_path: Path, input_offset: int
) -> tuple[str | None, int]:
    """扫描旧 checkpoint 已处理前缀的格式；返回 (格式, 已扫描物理行数)。

    只有 checkpoint 缺少 ``record_format`` 时才会调用；空行跳过，前缀内部
    混合格式按与正常读取相同的错误拒绝。返回值用于让续跑后的行号仍指向
    原文件中的实际行。
    """
    with input_path.open("rb") as handle:
        prefix = handle.read(input_offset)
    prefix_stats: dict[str, Any] = {"record_format": None}
    line_no = 0
    for line_no, raw in enumerate(prefix.splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except Exception as exc:  # noqa: BLE001 —— 前缀无法解析时不能猜格式
            raise ValueError(
                f"输入文件 {input_path} 第 {line_no} 行前缀不是合法 JSON：{exc!r}"
            ) from exc
        if not isinstance(record, dict):
            raise ValueError(f"输入文件 {input_path} 第 {line_no} 行前缀不是 JSON 对象")
        _note_record_format(prefix_stats, record, input_path, line_no)
    return prefix_stats["record_format"], line_no


def _new_stats() -> dict[str, Any]:
    return {
        "input_records": 0,
        "output_records": 0,
        "selected_records": 0,
        "unselected_records": 0,
        "processed_selected_records": 0,
        "attempted_records": 0,
        "repaired_true": 0,
        "repaired_false": 0,
        "still_error": 0,
        "still_error_non_matching": 0,
        "still_limit": 0,
        "still_other": 0,
        "still_matching_records": 0,
        "unresolved_records": 0,
        "limit_skipped": 0,
        "verdicts_retried": 0,
        "verdicts_updated": 0,
        "unmappable_verdicts": 0,
        "unmappable_records": 0,
        "rows_rescreened": 0,
        "resumed_from_input_offset": 0,
        "resumed_from_output_offset": 0,
        "record_format": None,
    }


def _input_signature(
    input_path: Path,
    model: str,
    config_path: Path,
    kind: str,
    system_prompt: str,
    selection: dict[str, Any],
) -> dict:
    stat = input_path.stat()
    config_bytes = config_path.read_bytes()
    return {
        "input_path": str(input_path.resolve()),
        "input_size": stat.st_size,
        "input_mtime_ns": stat.st_mtime_ns,
        "model": model,
        "filter_config": str(config_path.resolve()),
        "filter_config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "kind": kind,
        "system_prompt_sha256": hashlib.sha256(system_prompt.encode("utf-8")).hexdigest(),
        "selection": selection,
    }


def _checkpoint_path(output: Path) -> Path:
    return output.with_name(output.name + ".checkpoint.json")


def _partial_path(output: Path) -> Path:
    return output.with_name(output.name + ".partial")


def _default_summary_path(output: Path) -> Path:
    return output.with_suffix(".summary.json")


def _load_checkpoint(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 —— 损坏的 checkpoint 不能猜着续跑
        raise ValueError(f"checkpoint 无法读取或不是合法 JSON：{path}（{exc!r}）") from exc
    if not isinstance(data, dict) or data.get("version") != _CHECKPOINT_VERSION:
        raise ValueError(f"checkpoint 版本不兼容：{path}；请加 --overwrite 重新开始")
    return data


def _save_checkpoint(path: Path, data: dict) -> None:
    with atomic_write_text(path) as handle:
        handle.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
