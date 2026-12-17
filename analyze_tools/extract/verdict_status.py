# encoding: utf8

"""逐词/整句筛选状态的只读镜像（仅标准库）。

分析脚本不导入 ``extract.llm_screen.sentence_screening``：那条导入会连带加载 pydantic/config，
让纯离线比较工具多花约 2 秒启动，也破坏“只依赖标准库”的定位。这里按生产口径
复刻三个判据：

- ``strict_verdict_state`` 对应 ``sentence_screening.verdict_status``；
- ``record_screening_status`` 对应 ``sentence_screening.screening_status``；
- ``judgement_eligible`` 对应 ``sentence_screening.is_judgement_eligible``。

复刻不是永久承诺：``tests/test_extract_analysis.py`` 有逐组合 parity 测试，生产规则
一旦变化，该测试会失败，提醒两边同步。

旧逐词严格五态中只有 ``true``/``false`` 是有效判定；``error``/``limit``/``no_llm`` 分别表示
调用或输出异常、额度未送、未启用 LLM，三者绝不互相等同。

v3 语料（``schema_version=3.0``）改为逐候选判定：``pass``→``true``、``fail``→``false``，
``no_llm``/``limit``/``error``/``skip`` 各自保留；缺少 screening 证据时返回 ``unknown``，
不记成 ``false``。``skip``/``unknown`` 都不进入有效判定的分母。整句
``screening.status="skip"`` 与生产 ``sentence_screening`` 一致，保留为 ``skip``，
不改写成 ``error``。
"""

from __future__ import annotations

try:
    from extract.records import grammar_semantic_value
except ImportError:  # pragma: no cover - 直接执行脚本时仓库根不在 sys.path
    import sys
    from pathlib import Path

    _ROOT = Path(__file__).resolve().parents[2]
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from extract.records import grammar_semantic_value

STRICT_TRUE = "true"
STRICT_FALSE = "false"
STRICT_ERROR = "error"
STRICT_LIMIT = "limit"
STRICT_NO_LLM = "no_llm"
STRICT_SKIP = "skip"
STRICT_UNKNOWN = "unknown"

STRICT_STATES = (
    STRICT_TRUE,
    STRICT_FALSE,
    STRICT_ERROR,
    STRICT_LIMIT,
    STRICT_NO_LLM,
    STRICT_SKIP,
    STRICT_UNKNOWN,
)
"""严格状态；顺序固定，用于矩阵和表头。

前五项是旧逐词 verdict 的五态；``skip``/``unknown`` 也可由 v3 候选或旧整句
``screening.status=skip`` 产生（skip=未送筛，unknown=缺证据/状态无法识别），二者都不是有效判定。
"""

STRICT_EFFECTIVE = frozenset({STRICT_TRUE, STRICT_FALSE})
"""能算作“完成了有效判定”的状态；不包含 error/limit/no_llm/skip/unknown。"""

STRICT_BLOCKING_SOURCES = (STRICT_ERROR, STRICT_LIMIT, STRICT_NO_LLM)
"""与生产 ``verdict_status`` 一致：这些来源优先于两项布尔值。"""

SCREENING_STATUSES = frozenset(
    {STRICT_TRUE, STRICT_FALSE, STRICT_ERROR, STRICT_LIMIT, STRICT_NO_LLM, STRICT_SKIP}
)
"""旧记录整句状态的合法取值；与生产 ``sentence_screening.SCREENING_STATUSES`` 一致。

生产已把 ``skip`` 加入整句筛选状态；旧记录 ``screening.status="skip"`` 必须原样保留，
不能降级成 ``error``。
"""
JUDGEMENT_ELIGIBLE = frozenset({STRICT_TRUE, STRICT_NO_LLM})
"""与生产 ``JUDGEMENT_SCREENING_STATUSES`` 一致。"""

CANDIDATE_SCREENING_TO_STRICT = {
    "pass": STRICT_TRUE,
    "fail": STRICT_FALSE,
    "no_llm": STRICT_NO_LLM,
    "limit": STRICT_LIMIT,
    "error": STRICT_ERROR,
    "skip": STRICT_SKIP,
}
"""v3 候选 ``screening.status`` → 严格状态；skip 单独保留，不并入 fail。"""

CANDIDATE_SCREENING_STATUSES = frozenset(CANDIDATE_SCREENING_TO_STRICT)
"""v3 候选允许的原始筛选状态；缺证据（空串）在读取时投影为 unknown。"""

def is_v3_record(record: dict | None) -> bool:
    """是否为候选级 v3 记录；离线工具不导入 ``extract.records``。"""
    return (
        isinstance(record, dict)
        and record.get("schema_version") == "3.0"
        and isinstance(record.get("candidates"), list)
        and isinstance(record.get("sources"), dict)
        and isinstance(record.get("tokens"), list)
        and isinstance(record.get("sentence"), str)
    )


def _is_v3_candidate(candidate: dict | None) -> bool:
    """是否为 v3 候选对象（而不是旧逐词 verdict）。"""
    return isinstance(candidate, dict) and (
        any(
            key in candidate
            for key in ("role_extract", "lexeme_check", "token_index", "span")
        )
        and ("screening" in candidate or "index" in candidate)
    )


def _candidate_screening(candidate: dict | None) -> dict | None:
    """取出 v3 candidate 的 ``screening``；旧逐词 verdict 返回 None。"""
    if not _is_v3_candidate(candidate):
        return None
    screening = candidate.get("screening")
    return screening if isinstance(screening, dict) else None


def screening_status_state(status: object) -> str:
    """v3 候选 screening 状态 → 严格状态；缺失/无法识别为 ``unknown``。"""
    if isinstance(status, str):
        mapped = CANDIDATE_SCREENING_TO_STRICT.get(status)
        if mapped is not None:
            return mapped
    return STRICT_UNKNOWN


def candidate_strict_state(candidate: dict | None) -> str:
    """v3 候选自身的严格状态：pass→true、fail→false，skip 等各自独立。"""
    screening = _candidate_screening(candidate)
    if screening is None:
        return STRICT_UNKNOWN
    return screening_status_state(screening.get("status"))


def strict_verdict_state(verdict: dict | None) -> str:
    """一个逐词 verdict（或 v3 candidate）的严格状态。

    - 旧逐词 verdict：与生产 ``verdict_status`` 同口径：来源为 error/limit/no_llm
      时直接返回该来源；否则两项 ``extractable`` 与合并后的 ``grammar_semantic``
      中任一为 False → false，全为 True → true，其余（含缺字段、混合值）→ error。
    - v3 candidate：直接读取 ``screening.status``，pass→true、fail→false；
      no_llm/limit/error/skip 各自保留，缺证据 → unknown，绝不记成 false。

    合并后的 ``grammar_semantic`` 由 :func:`extract.records.grammar_semantic_value`
    读取：新键优先；旧 verdict 的 ``grammatical`` + ``semantic`` / ``spatial_coherent``
    按“任一明确为 False 即 False，两者都为 True 才 True，其余 None”合并。因此
    ``extractable=False`` 且合并值为 None 仍算 ``false``：生产口径先看“任一 False”，
    再看“全部 True”。
    """
    if _is_v3_candidate(verdict):
        return candidate_strict_state(verdict)
    if not isinstance(verdict, dict):
        return STRICT_ERROR
    source = verdict.get("source")
    if source in STRICT_BLOCKING_SOURCES:
        return source
    values = [
        verdict.get("extractable"),
        grammar_semantic_value(verdict),
    ]
    if any(value is False for value in values):
        return STRICT_FALSE
    if all(value is True for value in values):
        return STRICT_TRUE
    return STRICT_ERROR


def _v3_record_status(record: dict) -> str:
    """v3 整句汇总：沿用 error > limit > pass > no_llm > fail > skip 的优先级。"""
    statuses = set()
    for candidate in record.get("candidates") or ():
        if not isinstance(candidate, dict):
            continue
        screening = candidate.get("screening")
        if isinstance(screening, dict):
            statuses.add(screening.get("status"))
    for status in ("error", "limit", "pass", "no_llm", "fail", "skip"):
        if status in statuses:
            return screening_status_state(status)
    return STRICT_UNKNOWN


def record_screening_status(record: dict) -> str:
    """一条原句记录的整句筛选状态，兼容没有 screening 的旧语料。

    v3 记录逐候选汇总后映射为严格状态；旧记录与生产 ``screening_status`` 同口径：
    ``screening.status`` 有效时以它为准；旧记录没有 status 时退回
    extractable/source 推导；形状无法识别一律 error。
    """
    if not isinstance(record, dict):
        return STRICT_ERROR
    if is_v3_record(record):
        return _v3_record_status(record)
    if "screening" not in record:
        return STRICT_NO_LLM
    block = record.get("screening")
    if not isinstance(block, dict):
        return STRICT_ERROR
    if "status" in block:
        status = block.get("status")
        # 生产实现先做 isinstance(status, str)：数组/对象/数字等不可哈希或非字符串
        # 的值应归为 error，而不是让 `in frozenset` 抛 TypeError 中断整批。
        return status if isinstance(status, str) and status in SCREENING_STATUSES else STRICT_ERROR
    extractable = block.get("extractable")
    if extractable is True:
        return STRICT_TRUE
    if extractable is False:
        return STRICT_FALSE
    source = block.get("source")
    if source in ("no_llm", "unfilled_prompt"):
        return STRICT_NO_LLM
    if source == "limit":
        return STRICT_LIMIT
    # 生产把 error 与 no_target 都归为 error；其余未知来源同样按 error。
    return STRICT_ERROR


def judgement_eligible(record: dict) -> bool:
    """判定工作流是否可使用这条原句：只接受 true 与 no_llm。

    v3 与生产消费者同一口径：至少一个词位通过前两阶段且筛选为 pass/no_llm，
    且不是迁移缺失或工程错误。整句汇总状态另见 ``record_screening_status``。
    """
    if is_v3_record(record):
        for candidate in record.get("candidates") or ():
            if not isinstance(candidate, dict):
                continue
            if isinstance(candidate.get("error"), dict):
                continue
            migration = candidate.get("migration")
            if isinstance(migration, dict) and migration.get("incomplete") is True:
                continue
            role = (candidate.get("role_extract") or {}).get("status")
            lexeme = (candidate.get("lexeme_check") or {}).get("status")
            status = (candidate.get("screening") or {}).get("status")
            if role == "pass" and lexeme == "pass" and status in {"pass", "no_llm"}:
                return True
        return False
    return record_screening_status(record) in JUDGEMENT_ELIGIBLE


def raw_extractable_text(value: bool | None | dict) -> str:
    """原始 ``extractable`` 的三态文本：true / false / unknown。

    传入 v3 candidate（或记录）时读取其 ``screening.extractable``；skip/未判
    一律 unknown，不写成 false。
    """
    if isinstance(value, dict):
        screening = _candidate_screening(value)
        if screening is not None:
            value = screening.get("extractable")
        else:
            nested = value.get("screening")
            if isinstance(nested, dict):
                value = nested.get("extractable")
            else:
                value = value.get("extractable")
    if value is True:
        return "true"
    if value is False:
        return "false"
    return "unknown"
