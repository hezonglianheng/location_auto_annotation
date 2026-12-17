# encoding: utf8

"""评测推理核心：请求模型、结果脱敏、请求规划与同步执行。

这里保留被身份、Batch 和入口共用的基础类型与纯函数，不读取模型配置，
也不在原生 Batch 受理后同步补发请求；结果错误统一脱敏为固定字段结构，
并保持请求逻辑键只依赖干净句对输入。
"""

from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

from utils.pipeline import file_paths
from utils.agent import sync_cache
from evaluate.data import EvalSample


@dataclass(frozen=True)
class ModelSpec:
    """一个待测模型的配置快照（含密钥，只在本进程内使用，绝不进报告）。"""

    key: str
    cfg: dict
    policy: dict
    proxy_mode: str
    batch: Any | None = None


@dataclass(frozen=True)
class RequestSpec:
    """一条逻辑句对；state 只含 pipeline.initial_state 清理后的输入。"""

    key: str
    state: dict


@dataclass
class RequestPlan:
    requests: dict[str, RequestSpec]
    sample_to_request: dict[str, str]


@dataclass
class ModelOutcome:
    plan: RequestPlan
    predictions: dict[str, dict]
    unique_requests: int = 0
    sync_retries: int = 0
    batch: dict | None = None
    batch_error: str | None = None
    elapsed_seconds: float = 0.0
    pipeline: dict = field(default_factory=dict)
    agent_stats: dict = field(default_factory=dict)
    sync_cache: dict | None = None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _error(kind: str, message: str) -> dict:
    return {
        "same_meaning": None,
        "label": None,
        "reason": message or kind,
        "source": "error",
        "error": message or kind,
        "error_kind": kind,
        "features": {},
        "schema": {},
        "history": [],
    }


def sanitize_text(text: str, cfg: dict | None = None) -> str:
    """日志/缓存/报告统一脱敏：API key、嵌套认证值、Bearer、URL 账号与查询参数。"""
    cfg = cfg or {}
    text = str(text or "")
    secrets = sync_cache.sensitive_values(cfg)
    proxy = cfg.get("proxy")
    if isinstance(proxy, str) and "://" in proxy:
        text = text.replace(proxy, redact_url(proxy))
    # 与 sync sidecar 共用同一套 URL/Bearer/sk-/已知秘密脱敏，避免两套正则漂移。
    text = sync_cache.redact_text(text, secrets)
    text = re.sub(r"(?i)\b(api[_-]?key|token|secret)=([^&\s,;]+)", r"\1=***", text)
    return text


def sanitize_exception(exc: BaseException, cfg: dict | None = None) -> str:
    return sanitize_text(f"{type(exc).__name__}: {exc}", cfg)[:2000]


def redact_url(value: object) -> str:
    """去掉 URL 里的账号、密码与查询参数，只保留协议/主机/端口/路径。"""
    text = str(value or "")
    try:
        parts = urlsplit(text)
    except ValueError:
        return "<invalid-url>"
    if not parts.scheme or not parts.hostname:
        return text.split("?", 1)[0]
    netloc = parts.hostname
    try:
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
    except ValueError:
        pass
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _sanitize_value(value, cfg: dict | None):
    """节点 reason/history、agent first_error 与 Batch summary 也可能携带异常。"""
    if isinstance(value, str):
        return sanitize_text(value, cfg)
    if isinstance(value, dict):
        return {key: _sanitize_value(item, cfg) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, cfg) for item in value]
    return value


def _batch_error_kind(message: str | None) -> str:
    text = (message or "").lower()
    if "timeout" in text or "超时" in text:
        return "batch_timeout"
    return "batch_error"


def _sanitize_batch_cache(cache_path: str | Path, cfg: dict | None) -> bool:
    """对 Batch 缓存里的错误文本与结果 dumps 做统一脱敏，返回 False 表示读不到文件。

    新结果的错误已在 ``BatchSession`` 落盘前脱敏（sanitize_error 钩子）；这里
    同时兜底旧缓存和本轮写入：再次清洗 ``error``，并递归脱敏 ``dumps`` 中的字符串
    值（成功结果也可能带 URL 或凭据）。条目的 ``key``、嵌套字典键与其他字段值保持
    不变；只有内容变化时才原子重写整个文件（空行会被略去，JSON 会重新序列化）。
    文件不存在或不是普通文件时返回 True；读取发生 ``OSError`` 时返回 False，写入
    异常向上传播。
    """
    path = Path(cache_path)
    if not path.exists() or not path.is_file():
        return True
    try:
        # 只按物理换行切分：JSON 字符串里允许出现 U+2028/U+2029，splitlines()
        # 会把它们当成记录边界，从而把一条合法记录误判成损坏。
        lines = path.read_text(encoding="utf-8").split("\n")
    except OSError:
        return False
    cleaned: list[str] = []
    changed = False
    for line in lines:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            cleaned.append(line)
            continue
        if isinstance(entry, dict):
            if entry.get("error"):
                new_error = sanitize_text(entry["error"], cfg)
                if new_error != entry["error"]:
                    entry["error"] = new_error
                    changed = True
            if "dumps" in entry:
                cleaned_dumps = _sanitize_value(entry["dumps"], cfg)
                if cleaned_dumps != entry["dumps"]:
                    entry["dumps"] = cleaned_dumps
                    changed = True
        cleaned.append(json.dumps(entry, ensure_ascii=False))
    if changed:
        with file_paths.atomic_write_text(path) as handle:
            for line in cleaned:
                handle.write(line + "\n")
    return True


def _canonical(value):
    """稳定序列化有效配置（判定表有 tuple 键；特征键有 set）。"""
    if isinstance(value, dict):
        if all(isinstance(key, str) for key in value):
            return {key: _canonical(item) for key, item in value.items()}
        pairs = [[_canonical(key), _canonical(item)] for key, item in value.items()]
        return {"entries": sorted(pairs, key=lambda pair: _json(pair[0]))}
    if isinstance(value, (set, frozenset)):
        return sorted((_canonical(item) for item in value), key=_json)
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    return value


def _json(value) -> str:
    return json.dumps(_canonical(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value) -> str:
    return _sha256(_json(value))


def prepare_requests(samples: list[EvalSample], pipeline) -> RequestPlan:
    """只按干净句对输入去重；来源身份/参考标注/中间结果均不参与逻辑键。"""
    requests, sample_to_request = {}, {}
    for sample in samples:
        state = pipeline.initial_state(sample)
        key = _digest({"pipeline": pipeline.metadata(), "input": state})[:32]
        requests.setdefault(key, RequestSpec(key, state))
        sample_to_request[sample.key] = key
    return RequestPlan(requests, sample_to_request)


def _focus_word(state: dict, key: str) -> str:
    focus = state.get(key) if isinstance(state, dict) else None
    word = focus.get("word") if isinstance(focus, dict) else None
    return word if isinstance(word, str) else ""


def ordered_requests(items: Iterable[RequestSpec]) -> list[RequestSpec]:
    """按两侧关注词稳定排序的调度视图；不改变逻辑键、去重与最终预测映射。

    evaluate step 0 的 SynonymAgent 没有 user 稳定段，排序通常保持原序；step 1/2
    的 all_in_one 与 step 3/4 的 feature/schema 则会按关注词复用示例前缀。真正让
    同前缀请求不要同时冷启动的，是 BaseAgent._invoke_sync 的前缀门控；这里只负责
    让同组请求在队列里连续出现。
    """
    indexed = list(enumerate(items))
    indexed.sort(
        key=lambda pair: (
            _focus_word(pair[1].state, "focus_word"),
            _focus_word(pair[1].state, "focus_word_b"),
            pair[0],
            pair[1].key,
        )
    )
    return [item for _, item in indexed]


def _request_sample(item: RequestSpec) -> EvalSample:
    # pipeline 的公共契约接收 EvalSample；来源/参考字段不给它真实值。
    return EvalSample(
        key=item.key, input_file="", input_line_no=0, record_id=None, line_no=None,
        sentence_a=item.state["sentence_a"], sentence_b=item.state["sentence_b"],
        focus_word=item.state["focus_word"], focus_word_b=item.state["focus_word_b"],
        reference_label="", reference_source="", reference_model=None, annotation_status=None,
        voting_status=None, candidate=None,
    )


def _notify_progress(on_progress, done: int, total: int) -> None:
    """进度回调是附属输出；回调异常不得改变推理、缓存或报告。"""
    if on_progress is None:
        return
    try:
        on_progress(done, total)
    except Exception:
        pass


def _record_prediction(outcome, key, prediction, cfg, *, on_progress=None):
    """统一记录预测并通知「本轮唯一请求」进度；重复键不重复计数。"""
    is_new = key not in outcome.predictions
    outcome.predictions[key] = _sanitize_value(prediction, cfg)
    if is_new:
        _notify_progress(on_progress, len(outcome.predictions), len(outcome.plan.requests))


def _run_sync(pipeline, outcome, *, workers, cfg, items=None, session=None, scopes=None,
              on_progress=None):
    todo = (
        ordered_requests(outcome.plan.requests.values())
        if items is None else list(items)
    )

    def work(item):
        def invoke():
            if scopes is None:
                return pipeline.run(_request_sample(item))
            with pipeline.agents.use_budget_scope(scopes[item.key]):
                return pipeline.run(_request_sample(item))
        if session is None:
            return invoke()
        # 保留 active session：消费原先登记的预算预留，不能另建 agent 或直接 _invoke_sync。
        with session.active():
            return invoke()

    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        futures = {pool.submit(work, item): item.key for item in todo}
        for future in as_completed(futures):
            key = futures[future]
            try:
                prediction = future.result()
            except Exception as exc:
                prediction = _error("internal_error", sanitize_exception(exc, cfg))
            _record_prediction(outcome, key, prediction, cfg, on_progress=on_progress)
