# encoding: utf8

"""语料构造阶段的 LLM 筛选：判断「这个句子 + 这个方位词/趋向动词」是否值得被提取。

分工：
    extract/runner.py
        规则筛选命中后写 v3 候选记录，再由 candidate_screening 就地按候选送本模块筛选。
    sentence_screening.py（本文件）
        筛选器入口与兼容导出；具体实现按职责拆在同目录模块：
        ``screening_contract.py``（状态常量、结构化输出模型、预算与准入汇总）、
        ``screening_prompts.py``（提示语读取、判据文本与消息拼接）、
        ``screening_runtime.py``（模型调用、缓存与并发组批）、
        ``screening_records.py``（行/v3 候选筛选、补判与落盘状态）。

为什么按词类型注入不同的 extractable 判据：
    方位词（上/里/旁/东…）要看的是「是不是在说一处位置、是不是方位短语/处所成分」；
    趋向动词（上/下/进/出来…）要看的是「是不是真的表示位移方向，还是时体/结果/引申用法」。
    句法语义（grammar_semantic）判据写在
        system_prompt/extract/judgement_criteria.txt
    的模板里；按词类不同的 extractable 判据由占位符注入：
        {{extractable}}    ← config_files/<类型>/extractable.txt（本类语料的提取判据片段）
    all_in_one 注入的是同一份模板与同一份配置，因此筛选、agent 与一次性调用不会各写一套判据。文件为空时本模块**不建模型、不发请求**，记录原样通过——这样默认行为
    与加筛选之前完全一致，填好提示语后自动生效。

    两项的分工（研究口径）：
        grammar_semantic  整句的句法语义是否合理：语法通顺 + 一般语义完整/自洽
                          （内容混杂、内容残缺等），不含句子里的空间关系是否合理；
        extractable       本类语料认定的空间信息，以及空间语义是否自洽（内容不变）。
    两项允许重叠：空间关系不合理只影响 extractable，不影响 grammar_semantic；这是
    有意保留的设计，不要在程序或提示语里加互斥、蕴含或自动纠正。

输出的形式化：
    每个目标词一条判定：``{"index", "word", "extractable": True/False,
    "grammar_semantic": True/False/None, "extractable_reason", "grammar_semantic_reason", "source"}``；
    ``extractable_reason`` 说明 extractable 的依据，``grammar_semantic_reason`` 说明句法语义的依据。
    旧语料与旧提示语的 ``grammatical`` + ``semantic``/``spatial_coherent`` 仍用旧键，
    读取统一走 :func:`grammar_semantic_value` / :func:`grammar_semantic_reason`
    （实现见 :mod:`extract.records`）。
    一条记录汇总在 ``record["screening"]`` 里：
        status       true = LLM 判真（进入判定工作流）
                     false = LLM 判假（落盘，但不进入判定）
                     error = LLM 调用/输出异常（落盘，不进入判定）
                     limit = 超出 LLM 发送上限、未判（落盘，不进入判定）
                     no_llm = 未使用 LLM 筛选（落盘，进入判定；旧语料也归入这一类）
                     skip = 候选前序未通过、未送 LLM（v3 候选级，落盘，不进入判定）
        extractable  true/false 时给布尔值；error/limit/no_llm/skip 时为 None
        verdicts     逐词判定明细。
    所有记录都会落盘；判定工作流按 ``screening_status`` 只取 true/no_llm。

与 agent 判定的关系：
    ``extractable`` / ``grammar_semantic`` 是**同一份实现**给 agent 链路用的两项判定。
    ``spatial_tools.pick_focus_words`` 会把本位置的 verdict 挂到关注词上（``screening``），
    ``RealityAgent`` 据此给 ``is_spatial_scene``，``SemanticAgent`` 据此给 ``is_fluent``
    （即合并后的句法语义结论），不再各自维护一套提示语与判据。旧语料没有 screening 时，
    两者才回退到 ``build_item_content`` + 本模块的提示语（与筛选逐字同一实现）。

批量请求：
    一次 LLM 请求最多放入 ``config.SCREEN_BATCH_SIZE`` 条「句子 + 目标词」判定项，模型按
    ``item_id`` 返回同样数量、同样顺序无关的结果；单条的判据与逐条请求时完全一致。
    累计发送条数受 ``config.SCREEN_MAX_ITEMS`` 限制（<=0 不限）；达到上限后不再发新请求，
    未发送项按 ``source="limit"`` / ``extractable=None`` 保留，语料继续落盘。

并发与缓存：
    多个批请求由 ``screen_rows`` 用线程池并发；线程数由 ``--screen-workers`` /
    ``config.SCREEN_WORKERS`` 控制。``SCREEN_ADAPTIVE_BATCHING`` 开启时，请求数不足线程数
    的小批任务会均匀拆小，利用空闲并发；代价是请求数与重复提示词开销增加。
    相同 (句子, 词, 相关成分) 的判定按**单条**规范内容缓存
    （上限见 ``config.SCREEN_CACHE_MAX``），因此批组合方式不会影响缓存命中。模型请求的
    超时/重试沿用 agents.request_policy 与 retry.call_with_retry。
"""

import json as json
import threading
import time as time
from concurrent.futures import ThreadPoolExecutor as ThreadPoolExecutor
from collections.abc import Callable as Callable
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pydantic import Field as Field

from extract.llm_screen import screening_metrics
from extract.llm_screen.screening_contract import (
    GRAMMAR_SEMANTIC_KEY as GRAMMAR_SEMANTIC_KEY,
    GRAMMAR_SEMANTIC_REASON_KEY as GRAMMAR_SEMANTIC_REASON_KEY,
    JUDGEMENT_SCREENING_STATUSES as JUDGEMENT_SCREENING_STATUSES,
    SCREENING_ERROR as SCREENING_ERROR,
    SCREENING_FALSE as SCREENING_FALSE,
    SCREENING_LIMIT as SCREENING_LIMIT,
    SCREENING_NO_LLM as SCREENING_NO_LLM,
    SCREENING_SKIP as SCREENING_SKIP,
    SCREENING_STATUSES as SCREENING_STATUSES,
    SCREENING_TRUE as SCREENING_TRUE,
    BatchExtractionItem as BatchExtractionItem,
    BatchExtractionVerdict as BatchExtractionVerdict,
    ExtractionVerdict as ExtractionVerdict,
    ScreenItemBudget as ScreenItemBudget,
    _prune_tree as _prune_tree,
    _sentence_text as _sentence_text,
    _status_from_verdicts as _status_from_verdicts,
    _target_nodes as _target_nodes,
    annotate_no_llm as annotate_no_llm,
    is_judgement_eligible as is_judgement_eligible,
    screening_status as screening_status,
    verdict_for_target as verdict_for_target,
    verdict_passes as verdict_passes,
    verdict_status as verdict_status,
)
from extract.llm_screen.screening_prompts import (
    _ALIAS_LOOKUP as _ALIAS_LOOKUP,
    _FAMILY_HINTS as _FAMILY_HINTS,
    _normalized_kind as _normalized_kind,
    _positive_int_setting as _positive_int_setting,
    ScreeningPromptMixin,
    build_item_content as build_item_content,
    classify_family as classify_family,
    extractable_path as extractable_path,
    load_system_prompt as load_system_prompt,
    prompt_name as prompt_name,
    prompt_path as prompt_path,
)
from extract.llm_screen.screening_records import ScreeningRecordsMixin
from extract.llm_screen.screening_runtime import (
    _PROGRESS_LOCK as _PROGRESS_LOCK,
    ScreeningRuntimeMixin,
)
from extract.records import (
    extractable_reason as extractable_reason,
    grammar_semantic_reason as grammar_semantic_reason,
    grammar_semantic_value as grammar_semantic_value,
    normalize_screening_reasons as normalize_screening_reasons,
)
from utils import prompt_reading
from utils.agent import sync_cache as sync_cache
from utils.agent.structured_schema import ClosedModel as ClosedModel
from utils.corpus.corpus_metadata import (
    CORPUS_TYPE_ALIASES as CORPUS_TYPE_ALIASES,
    SCREEN_PROMPT_FILES as SCREEN_PROMPT_FILES,
    normalize_corpus_type,
)
from utils.pipeline.pipeline_utils import prune_tree as prune_tree
from utils.settings import config


class SentenceScreener(
    ScreeningPromptMixin,
    ScreeningRuntimeMixin,
    ScreeningRecordsMixin,
):
    """一条规则族（一套筛选配置）对应的 LLM 筛选器。

    构造期只读提示语、推导目标词表；**不建模型**。提示语为空或 ``llm=False`` 时
    ``enabled`` 为 False，``screen_rows`` 原样返回输入，连模型配置都不会读。
    """

    def __init__(
        self,
        *,
        family: str,
        config_path: str,
        model_key: str,
        llm: bool = True,
        workers: int | None = None,
        batch_size: int | None = None,
        kind: str | None = None,
        budget: ScreenItemBudget | None = None,
        retry_policy_overrides: dict[str, Any] | None = None,
    ):
        self.family = family
        self.config_path = str(config_path)
        self.model_key = model_key
        self.llm = bool(llm)
        # 只覆盖显式给出的传输层策略项（目前补判入口用于 --max-retries）；
        # 其余 timeout/backoff 仍以模型配置为唯一真源。
        self._retry_policy_overrides = dict(retry_policy_overrides or {})
        # CLI 显式值 > 模型配置 screen_workers/screen_batch_size > config.py 全局默认。
        # 模型配置只在筛选器真正启用后才读，提示语为空时不会触发模型配置检查。
        self._explicit_workers = workers is not None
        self._explicit_batch_size = batch_size is not None
        self.workers = max(1, int(config.SCREEN_WORKERS if workers is None else workers))
        self.batch_size = max(1, int(config.SCREEN_BATCH_SIZE if batch_size is None else batch_size))
        self.adaptive_batching = bool(config.SCREEN_ADAPTIVE_BATCHING)
        self.budget = budget if budget is not None else ScreenItemBudget(config.SCREEN_MAX_ITEMS)
        if kind is not None and str(kind).strip():
            self.kind: str | None = _normalized_kind(kind)
        else:
            # 优先从规则实际所在的、带合法元数据的配置目录推导，避免按统一文件名猜类型。
            self.kind = None
            try:
                from extract.role_extract.rule_config import profile_dir_for_rule

                profile_dir = profile_dir_for_rule(self.config_path)
                if (profile_dir / "config.json5").is_file():
                    self.kind = normalize_corpus_type(profile_dir.name)
            except Exception:  # noqa: BLE001 —— 无法推导时再兼容旧文件名提示
                self.kind = None
            if self.kind is None:
                self.kind = classify_family(family)
        self.prompt_path: Path | None = None
        self.system_prompt = ""
        self._vocab: set[str] = set()
        self._vocab_error = ""
        self._agent = None
        self._lock = threading.Lock()
        self._cache: dict[str, dict] = {}
        self._cache_lock = threading.Lock()
        self._schedule_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._usage_local = threading.local()
        self._latencies = screening_metrics.LatencyTracker()
        self._wall_started: float | None = None
        self._wall_finished: float | None = None
        self._stats = {
            "records": 0,
            "targets": 0,
            "extractable": 0,
            "not_extractable": 0,
            "failed": 0,
            "true_records": 0,
            "false_records": 0,
            "error_records": 0,
            "limit_records": 0,
            "no_llm_records": 0,
            "skip_records": 0,
            "cache_hits": 0,
            "requests": 0,
            "batches": 0,
            "items_sent": 0,
            "limit_skipped": 0,
            "invalid_items": 0,
            "failed_requests": 0,
            "invalid_batches": 0,
            "error_items": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "usage_reported_requests": 0,
            "usage_missing_requests": 0,
            "output_usage_reported_requests": 0,
            "output_usage_missing_requests": 0,
        }
        self._limit_warned = False
        self._disabled_reason = ""

        if not self.llm:
            self._disabled_reason = "未启用 LLM 筛选（--no-llm-screen）"
            return
        if self.kind is None:
            self._disabled_reason = (
                f"无法从规则配置名 {family!r} 判断配置目录名，LLM 筛选已跳过；"
                "请用 --screen-kind 指定配置目录名或历史别名"
            )
            return

        name = prompt_name(self.kind)
        self.prompt_path = prompt_reading.prompt_path(name)
        self.system_prompt = load_system_prompt(self.kind)
        if not self.system_prompt.strip():
            self._disabled_reason = f"提示语尚未填写：{self.prompt_path}，LLM 筛选已跳过"
            return

        # 目标词表仅旧记录（match_tree 路径）需要；v3 候选筛选直接传目标位置。
        # 读取失败不能静默禁用 LLM 筛选：保存原因，旧记录行按 error 说明，v3 仍正常提交。
        try:
            from extract.role_extract.rule_config import load_rule_set

            self._vocab = set(load_rule_set(self.config_path).anchors.words)
        except Exception as exc:  # noqa: BLE001
            self._vocab = set()
            self._vocab_error = f"无法读取规则 {self.config_path} 的 anchors 词表：{exc}"
        self._apply_model_screen_overrides()


def build_screeners(
    generators: Iterable[Any],
    *,
    model_key: str,
    llm: bool = True,
    workers: int | None = None,
    batch_size: int | None = None,
    kind: str | None = None,
) -> dict[str, SentenceScreener]:
    """按规则族建筛选器；键用 family_name，与输出文件一一对应

    兼容接收带 ``family_name`` / ``config_path`` 的规则族对象；新链路主入口直接按配置目录
    构造 :class:`SentenceScreener`，不复用旧 LTP 筛选器。
    """
    screeners: dict[str, SentenceScreener] = {}
    # 多套规则共用一份累计额度：上限是“本次跑批发送给 LLM 的语料条数”，不是每套规则各一份
    budget = ScreenItemBudget(config.SCREEN_MAX_ITEMS)
    for generator in generators:
        family = generator.family_name
        screeners[family] = SentenceScreener(
            family=family,
            config_path=generator.config_path,
            model_key=model_key,
            llm=llm,
            workers=workers,
            batch_size=batch_size,
            kind=kind,
            budget=budget,
        )
    return screeners
