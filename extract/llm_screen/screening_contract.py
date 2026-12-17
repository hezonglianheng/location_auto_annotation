# encoding: utf8

"""筛选契约：状态常量、结构化输出模型、发送预算与判定/准入汇总。

本模块集中定义筛选结果的数据口径，供行级筛选、v3 候选筛选、补判与下游消费方
共用同一份实现。这里不读模型、不发请求，也不依赖运行期并发状态。
"""

from collections.abc import Iterable
import threading

from pydantic import Field

from extract.records import (
    extractable_reason,
    grammar_semantic_reason,
    grammar_semantic_value,
)
from utils.agent.structured_schema import ClosedModel
from utils.corpus.corpus_metadata import normalize_corpus_type
from utils.pipeline.pipeline_utils import prune_tree

SCREENING_TRUE = "true"
"""LLM 明确判为可提取"""
SCREENING_FALSE = "false"
"""LLM 明确判为不可提取（仍落盘，但不进入判定工作流）"""
SCREENING_ERROR = "error"
"""LLM 调用/输出异常（仍落盘，但不进入判定工作流）"""
SCREENING_LIMIT = "limit"
"""达到 LLM 发送条数上限、未送模型（仍落盘，但不进入判定工作流）"""
SCREENING_NO_LLM = "no_llm"
"""未使用 LLM 筛选（提示语为空、--no-llm-screen，或旧语料无 screening 字段）"""
SCREENING_SKIP = "skip"
"""候选未送筛（前序步骤未通过）；v3 记录按候选汇总时保留，不折成 false"""

SCREENING_STATUSES = frozenset(
    {
        SCREENING_TRUE,
        SCREENING_FALSE,
        SCREENING_ERROR,
        SCREENING_LIMIT,
        SCREENING_NO_LLM,
        SCREENING_SKIP,
    }
)
JUDGEMENT_SCREENING_STATUSES = frozenset({SCREENING_TRUE, SCREENING_NO_LLM})
"""判定工作流只接受这两类语料"""


GRAMMAR_SEMANTIC_KEY = "grammar_semantic"
"""合并后的句法语义判定键名（原 ``grammatical`` + ``semantic``）。

新模型输出、新落盘判定只用这个键；旧语料/旧提示语里的 ``grammatical`` + ``semantic``
（或 ``spatial_coherent``）仍要能读，统一走 :func:`grammar_semantic_value` /
:func:`grammar_semantic_reason`，不要在各处另写回退。
"""
GRAMMAR_SEMANTIC_REASON_KEY = "grammar_semantic_reason"
"""句法语义理由的规范键名（原 ``grammar_reason`` + ``semantic_reason``）"""


def verdict_status(verdict: dict | None) -> str:
    """逐位置严格准入：空间可提取性与句法语义均明确为真才通过。

    旧 verdict 的 ``grammatical`` + ``semantic``/``spatial_coherent`` 由
    :func:`grammar_semantic_value` 按原口径合并（任一明确为假即假），因此旧语料的
    true/false 状态不变。
    """
    verdict = verdict or {}
    source = verdict.get("source")
    if source in (SCREENING_ERROR, SCREENING_LIMIT, SCREENING_NO_LLM):
        return source
    values = [
        verdict.get("extractable"),
        grammar_semantic_value(verdict),
    ]
    if any(value is False for value in values):
        return SCREENING_FALSE
    if all(value is True for value in values):
        return SCREENING_TRUE
    return SCREENING_ERROR


def verdict_passes(verdict: dict | None) -> bool:
    return verdict_status(verdict) == SCREENING_TRUE


class ExtractionVerdict(ClosedModel):
    """单条判定结果：空间可提取性、句法语义两项分开判（批处理里的每个 item 仍是这个形状）

    两项在**同一次调用**里给出，agent 链路直接读这份结果，不再各问一遍：
        extractable       这个句子里的这个待提取词是否表达本类语料认定的空间信息、
                          空间语义是否自洽、是否值得提取
                          （即筛选的 true/false，RealityAgent 用它当 is_spatial_scene）
        grammar_semantic  整句的句法语义是否合理：语法通顺 + 一般语义完整/自洽
                          （内容混杂、内容残缺等），不含空间关系是否合理
                          （SemanticAgent 用它当 is_fluent）
    合并项允许为 None：旧提示语/旧模型没给时按“未判出”处理，不默认成 true。
    """

    extractable: bool = Field(
        description="这个句子里的这个待提取词是否表达了本类语料认定的空间信息、空间语义是否自洽："
        "能提取为 true，不能为 false"
    )
    grammar_semantic: bool | None = Field(
        default=None,
        description="该句的句法语义是否合理：语法不通顺（成分残缺、搭配不当、语序错乱、虚词误用、"
        "结构杂糅）或语义不完整/不自洽（内容混杂、内容残缺）为 false；"
        "这一项只看句子本身，与句中空间关系合不合理无关",
    )
    extractable_reason: str = Field(
        description="extractable 这一项的判断依据，需结合句子中该词的用法与前序步骤提取到的相关成分"
    )
    grammar_semantic_reason: str = Field(default="", description="句法语义这一项的判断依据")


class BatchExtractionItem(ExtractionVerdict):
    """批量结果中的一条：item_id 对应 user message 里“### 语料 <id>”的编号"""

    item_id: int = Field(
        description="输入里该条语料的 item_id，原样照抄；每个输入 item_id 恰好返回一条"
    )


class BatchExtractionVerdict(ClosedModel):
    """一次请求返回多条判定；条数与 item_id 必须和输入对得上"""

    results: list[BatchExtractionItem] = Field(
        description="逐条判定结果；每条输入语料一个 item，item_id 必须原样对应，不能漏项或重复"
    )


class ScreenItemBudget:
    """LLM 筛选的累计发送额度（多套规则共用一份）

    只在**首次发送**缓存未命中的判定项时扣减；缓存命中与失败重试不重复扣。
    ``max_items`` 为 None 表示不限。
    """

    def __init__(self, max_items: int | None = None):
        self.max_items = None if not max_items or int(max_items) <= 0 else int(max_items)
        self.sent = 0
        self._lock = threading.Lock()

    def reserve(self, count: int) -> int:
        """占 count 个名额，返回实际允许发送的数量（可能被剩余额度截短）"""
        count = max(0, int(count))
        with self._lock:
            if self.max_items is None:
                self.sent += count
                return count
            allowed = min(count, max(0, self.max_items - self.sent))
            self.sent += allowed
            return allowed

    def stats(self) -> dict:
        with self._lock:
            return {"max_items": self.max_items, "items_sent": self.sent}


def verdict_for_target(record: dict, index, word: str | None = None) -> dict | None:
    """从记录里取**本目标位置**的 screening 判定（没有就返回 None）

    只按 index（给了 word 时再核对词形）精确匹配，不回落：同一句里同一个词可能出现两次，
    拿另一个位置的判定当自己的会把 agent 闸门带偏。
    """
    block = record.get("screening")
    if not isinstance(block, dict):
        return None
    verdicts = block.get("verdicts")
    if not isinstance(verdicts, list):
        return None
    for verdict in verdicts:
        if not isinstance(verdict, dict):
            continue
        if verdict.get("index") != index:
            continue
        if word and verdict.get("word") and verdict.get("word") != word:
            continue
        return {
            "index": verdict.get("index"),
            "word": verdict.get("word"),
            "extractable": verdict.get("extractable"),
            "grammar_semantic": grammar_semantic_value(verdict),
            "extractable_reason": extractable_reason(verdict),
            "grammar_semantic_reason": grammar_semantic_reason(verdict),
            "source": verdict.get("source") or "screening",
        }
    return None


def _sentence_text(record: dict) -> str:
    sentence = record.get("sentence")
    if isinstance(sentence, (list, tuple)):
        return "".join(str(token) for token in sentence)
    return str(sentence or "")


def screening_status(record: dict) -> str:
    """一条语料的筛选状态（true/false/error/limit/no_llm/skip），兼容旧语料

    v3 记录按候选汇总：pass→true、fail→false，其余状态（error/limit/no_llm/skip）
    原样返回；skip 表示候选未送筛，不等于模型判假。
    新记录以 ``screening.status`` 为准；旧记录（本轮改造前产出）没有 status，
    按 ``extractable`` 与 ``source`` 推导。只有**完全没有 screening 字段**的旧语料才视为
    no_llm；screening 存在但形状/状态无法识别时一律按 error，避免把元数据损坏的语料放进
    判定工作流。
    """
    from extract import records as record_schema

    if record_schema.is_v3_record(record):
        status = record_schema.summary_status(record)
        return {"pass": SCREENING_TRUE, "fail": SCREENING_FALSE}.get(status, status)
    if "screening" not in record:
        return SCREENING_NO_LLM
    block = record.get("screening")
    if not isinstance(block, dict):
        return SCREENING_ERROR
    if "status" in block:
        status = block.get("status")
        if isinstance(status, str) and status in SCREENING_STATUSES:
            return status
        return SCREENING_ERROR
    extractable = block.get("extractable")
    if extractable is True:
        return SCREENING_TRUE
    if extractable is False:
        return SCREENING_FALSE
    source = block.get("source")
    if source in ("no_llm", "unfilled_prompt"):
        return SCREENING_NO_LLM
    if source == "limit":
        return SCREENING_LIMIT
    if source in ("error", "no_target"):
        return SCREENING_ERROR
    return SCREENING_ERROR


def is_judgement_eligible(record: dict) -> bool:
    """判定工作流是否可以使用这条语料：只接受 true 与 no_llm

    v3 按候选独立准入：至少一个候选通过前两阶段且筛选为 pass/no_llm。
    """
    from extract import records as record_schema

    if record_schema.is_v3_record(record):
        return bool(record_schema.eligible_candidates(record))
    return screening_status(record) in JUDGEMENT_SCREENING_STATUSES


def annotate_no_llm(
    rows: Iterable[dict],
    *,
    kind: str | None = None,
    reason: str = "未使用 LLM 筛选（--no-llm-screen、提示语为空或未提供筛选器）",
) -> list[dict]:
    """给未经过 LLM 的语料补上 no_llm 标注（原地修改并返回同一批对象）"""
    rows = list(rows)
    reason = reason or "未使用 LLM 筛选（--no-llm-screen、提示语为空或未提供筛选器）"
    if kind is not None:
        try:
            kind = normalize_corpus_type(kind)
        except ValueError:
            pass
    for row in rows:
        row["screening"] = {
            "kind": kind,
            "source": "no_llm",
            "status": SCREENING_NO_LLM,
            "extractable": None,
            "verdicts": [],
            "extractable_reason": reason,
        }
    return rows


def _status_from_verdicts(verdicts: list[dict], aggregate: bool | None) -> str:
    """行级状态优先级：error > limit > true > false

    多目标句里只要有一个词的调用/输出出错，整条记录不进入判定工作流；有词因额度未判，
    同样不进入。true 与 false 混合时按 true 处理（false 的节点会被裁掉）。
    """
    sources = {verdict.get("source") for verdict in verdicts}
    if "error" in sources:
        return SCREENING_ERROR
    if "limit" in sources:
        return SCREENING_LIMIT
    if aggregate is True:
        return SCREENING_TRUE
    if aggregate is False:
        return SCREENING_FALSE
    return SCREENING_ERROR


def _target_nodes(record: dict, vocab: set[str]) -> list[dict]:
    """这条记录里真正被规则提取出来的目标词节点（口径见 word_sampler.target_nodes）"""
    try:
        # 延迟 import：入口模块的轻量测试会把 sentenceFilters 换成桩，顶层 import 会连带失败
        from extract import word_sampler

        return word_sampler.target_nodes(record, vocab)
    except Exception:  # noqa: BLE001 —— 单条记录形状异常只降级，不带走整批
        return []


def _prune_tree(tree: Iterable[dict], false_indices: set[int], keep_indices: set[int]) -> list[dict]:
    """把被明确判为不可提取的目标词从 match_tree 里摘掉

    实现已收归 pipeline_utils.prune_tree：两个 grounding 模块与本模块共用同一份递归语义。
    保留这个私有名作为薄包装，避免外部测试/旧调用方按名字导入时断掉。
    """
    return prune_tree(tree, false_indices, keep_indices)
