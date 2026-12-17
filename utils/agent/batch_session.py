# encoding: utf8

"""BatchSession：一次跑批的批量会话（状态、预算预留、结果侧车落盘与汇总）。

一个会话对应**一个模型配置**（多模型投票时每个模型各一份），但句法证据是共享的。
提交/回退/恢复旧批等执行动作由 ``BatchExecutionMixin`` 提供；本模块负责：
    - 模型身份 meta、结果缓存 `.batch-cache.jsonl`、job 记录 `.batch-jobs.json` 的
      所有权校验、兼容读取、尾部修复与追加写入；
    - 当前波次的请求登记/回放、预算预留消费；
    - 会话统计与 summary 输出。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from utils.agent.batch_client import NativeBatchClient
from utils.agent.batch_profile import BatchProfile
from utils.agent.batch_runner import BatchExecutionMixin
from utils.agent.batch_types import (
    _CURRENT_BATCH,
    BatchItem,
    BatchJob,
    agent_item_key,
    resolve_public,
)


class BatchSession(BatchExecutionMixin):
    """一次跑批的批量会话：收集、提交、回放、持久化、统计

    一个会话对应**一个模型配置**（多模型投票时每个模型各一份），但句法证据是共享的。
    """

    def __init__(
        self,
        profile: BatchProfile,
        *,
        cache_path: str | Path,
        poll_seconds: float = 30,
        timeout_seconds: float = 86400,
        chunk_size: int = 5000,
        retry_policy: dict | None = None,
        logger: Callable[[str], None] = print,
        sanitize_error: Callable[[str], str] | None = None,
        client: NativeBatchClient | None = None,
        resume: bool = False,
        strict_native: bool = False,
    ):
        self.profile = profile
        self.cache_path = Path(cache_path)
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.jobs_path = self.cache_path.with_suffix(self.cache_path.suffix + ".jobs.json")
        self.meta_path = self.cache_path.with_suffix(self.cache_path.suffix + ".meta.json")
        self.poll_seconds = poll_seconds
        self.timeout_seconds = timeout_seconds
        self.chunk_size = chunk_size
        self.retry_policy = dict(retry_policy or {"max_retries": 0})
        self.logger = logger
        self.sanitize_error = sanitize_error
        """错误文本落盘前的脱敏钩子；None = 保持原样（annotate 的既有行为）"""
        self.resume = bool(resume)
        self.strict_native = bool(strict_native)
        """True = --batch native：需要回退时直接报错，不静默走同步链路"""
        self.client = client
        if self.client is None and profile.enabled:
            client_cls = resolve_public("NativeBatchClient", NativeBatchClient)
            self.client = client_cls(
                profile,
                poll_seconds=poll_seconds,
                timeout_seconds=timeout_seconds,
                chunk_size=chunk_size,
                retry_policy=self.retry_policy,
                logger=logger,
            )
        self.results: dict[str, dict] = {}
        self.pending: dict[str, BatchItem] = {}
        self.jobs: dict[str, BatchJob] = {}
        self._seen: set[str] = set()
        """已经登记过的请求键（统计 items_collected，避免波次重放时重复计数）"""
        self._reserved: set[str] = set()
        """已扣过预算、但还没真正发出的键；同步回退首发时据此避免二次扣减"""
        self.collecting = False
        self.fallback_mode = False
        """原生批量不可用/失败后置位：下一波不再收集请求，直接走同步 _invoke_sync

        这样同步回退仍经过各 agent 的 run() → _ask 业务校验，而不是只拿裸结构化输出。
        """
        self.mode = "native" if profile.enabled else "fallback"
        self.waves = 0
        self.items_collected = 0
        self.items_completed = 0
        self.items_failed = 0
        self.cache_hits = 0
        self.fallback_items = 0
        self.batches = 0
        self.disabled_reason = profile.disabled_reason
        self._lock = threading.Lock()
        # 在任何截断、删除或覆写之前先确认整组 sidecar 属于本工具；校验结果复用，
        # 避免检查与写入之间再解析一次 meta。身份也在此刻冻结。
        self._expected_meta = self.profile.fingerprint()
        self._meta = self._preflight_sidecars()
        self._load_results()
        if not self.resume:
            # 新一轮跑批不能留下旧模型的 job：否则先退出、再以 resume 启动时，
            # 新 meta 会通过校验，却把旧 job 当成自己的收进来。
            self.jobs_path.unlink(missing_ok=True)
            self.jobs = {}
        self._check_or_write_meta()
        if self.resume:
            # 只有显式续跑才收旧 batch；新一轮跑批不能把旧 job 的结果混进来
            self._load_jobs()

    # -- 持久化 ------------------------------------------------------------
    _META_FIELDS = (
        "model_key",
        "provider",
        "model",
        "protocol",
        "completion_window",
    )
    """两种合法 meta（BatchProfile.fingerprint 与 evaluate 的 safe_batch_meta）
    都含有的稳定字段；base_url/endpoint 只要求存在其一。temperature/extra 等
    后加字段不要求存在，避免旧缓存被误判成陌生文件。"""

    def _read_meta(self) -> dict | None:
        if not self._exists(self.meta_path):
            return None
        try:
            meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError(
                f"批量 sidecar {self.meta_path} 不是可读的 JSON 身份文件；"
                "为避免覆盖，拒绝续跑或重建。请检查/删除该文件后重试"
            ) from None
        if not isinstance(meta, dict):
            raise ValueError(
                f"批量 sidecar {self.meta_path} 不是 JSON 对象；"
                "为避免覆盖，拒绝续跑或重建。请检查/删除该文件后重试"
            )
        return meta

    @staticmethod
    def _exists(path: Path) -> bool:
        """只把 FileNotFoundError 当成不存在；权限/IO 错误继续向上抛，不能据此写文件"""
        try:
            path.stat()
            return True
        except FileNotFoundError:
            return False

    @classmethod
    def _is_owned_meta(cls, meta: dict | None) -> bool:
        if not isinstance(meta, dict):
            return False
        if not all(isinstance(meta.get(name), str) for name in cls._META_FIELDS):
            return False
        # evaluate 的 meta 用脱敏 endpoint，annotate/BatchProfile 用 base_url。
        return isinstance(meta.get("base_url"), str) or isinstance(meta.get("endpoint"), str)

    def _cache_size(self) -> int:
        try:
            return self.cache_path.stat().st_size
        except FileNotFoundError:
            return 0

    def _preflight_sidecars(self) -> dict | None:
        """确认 cache/jobs/meta 这一组文件可以安全截断、删除或覆写。

        主缓存非空、已有 jobs 或已有 meta，任意一项存在都要求身份文件可识别；
        否则可能是用户把 --batch-cache 指到了配置表、语料或普通文件。resume 模式
        同样检查：不能先把陌生文件“认领”成本工具的缓存，再往里追加结果。
        续跑的身份不一致也在任何修复/追加之前拒绝，避免先改文件再报错。
        """
        meta = self._read_meta()
        if meta is None:
            if self._cache_size() > 0 or self._exists(self.jobs_path):
                raise ValueError(
                    f"批量 sidecar {self.cache_path} 已有内容但没有可识别的身份文件"
                    "（.meta.json）；拒绝截断或续跑。请换一个 --batch-cache 路径，"
                    "或确认后手工删除该文件"
                )
            return None
        if not self._is_owned_meta(meta):
            raise ValueError(
                f"批量 sidecar {self.meta_path} 不是本工具的身份文件；拒绝覆盖。"
                "请换一个 --batch-cache 路径，或确认后手工删除该文件"
            )
        if self.resume and meta != self._expected_meta:
            raise ValueError(
                f"批量 sidecar {self.cache_path} 的模型身份与本次不一致，拒绝续跑：\n"
                f"  上次 {meta}\n  本次 {self._expected_meta}\n"
                "请换一个 --batch-cache，或删掉旧 sidecar 后重跑"
            )
        return meta

    def _load_results(self) -> None:
        try:
            data = self.cache_path.read_bytes()
        except FileNotFoundError:
            return
        if not self.resume:
            # 新一轮跑批：旧 sidecar 不能混进本轮结果（与 ResultWriter 的覆盖政策同口径）。
            # 所有权已由 _preflight_sidecars 在任何写入前确认。
            self.cache_path.write_text("", encoding="utf-8")
            return
        # 按物理换行（字节 \n）解析：JSON 字符串里的 U+2028/U+2029 不是记录边界。
        # 用字节偏移记录最后一个完整记录的位置，修复时只截断文件，不重写整份缓存。
        parts = data.split(b"\n")
        offset = 0
        last_good_end = 0
        repair_tail = False
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            next_offset = offset + len(part) + (0 if last else 1)
            if not part.strip():
                offset = next_offset
                continue
            try:
                text = part.decode("utf-8")
            except UnicodeDecodeError:
                if last:
                    # 进程在追加中文结果时崩在半个多字节字符上：丢掉尾行。
                    repair_tail = True
                    break
                raise ValueError(
                    f"批量缓存 {self.cache_path} 第 {index + 1} 行不是完整 UTF-8，拒绝续跑"
                ) from None
            try:
                entry = json.loads(text.strip())
            except json.JSONDecodeError:
                if last:
                    # 中断留下的半行：丢到最后一个完整记录之后。
                    repair_tail = True
                    break
                raise ValueError(
                    f"批量缓存 {self.cache_path} 第 {index + 1} 行损坏，拒绝续跑"
                ) from None
            if not isinstance(entry, dict):
                if last:
                    repair_tail = True
                    break
                raise ValueError(
                    f"批量缓存 {self.cache_path} 第 {index + 1} 行不是 JSON 对象，拒绝续跑"
                )
            key = str(entry.get("key") or "")
            if key:
                self.results[key] = {
                    "dumps": entry.get("dumps"),
                    "error": entry.get("error"),
                }
                # 这里只装载，不记缓存命中：只有本次真正按 key 回放的 lookup 才算命中。
                # 旧 schema 的结果仍会装载但永远匹配不上新 key，提前计数会把它们报成复用。
            offset = next_offset
            last_good_end = next_offset
        if repair_tail:
            self._repair_cache_tail(data, last_good_end)
        elif data and not data.endswith(b"\n"):
            # 完整末行只补一个 LF：否则下一次追加会把它和新行黏成一条。
            self._append_cache_newline(len(data))

    def _ensure_cache_unchanged(self, handle, expected_size: int) -> None:
        """修复/补 LF 前确认文件仍是本次读到的版本；并发追加时宁可报错也不覆盖。"""
        if os.fstat(handle.fileno()).st_size != expected_size:
            raise ValueError(
                f"批量缓存 {self.cache_path} 在本次读取后被其他进程修改；"
                "拒绝自动修复，请串行运行（同一 --batch-cache 不要并发续跑）"
            )

    def _repair_cache_tail(self, data: bytes, keep: int) -> None:
        with self.cache_path.open("r+b") as handle:
            self._ensure_cache_unchanged(handle, len(data))
            handle.truncate(keep)
            handle.seek(0, os.SEEK_END)
            if keep > 0 and data[keep - 1:keep] != b"\n":
                handle.write(b"\n")
                handle.flush()
                os.fsync(handle.fileno())

    def _append_cache_newline(self, expected_size: int) -> None:
        with self.cache_path.open("ab") as handle:
            self._ensure_cache_unchanged(handle, expected_size)
            handle.write(b"\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _check_or_write_meta(self) -> None:
        """校验/写入 sidecar 的模型身份，防止换模型后续跑串结果

        缓存键只覆盖 agent/system/user，不覆盖模型名；同一条消息换一个模型重跑，
        旧结果必须作废。--batch-resume 时身份不一致直接拒绝，而不是静默回放。
        身份比较已在 _preflight_sidecars（任何文件修改之前）完成，这里只是复用。
        """
        actual = self._meta
        if self.resume and actual is not None and actual != self._expected_meta:
            raise ValueError(
                f"批量 sidecar {self.cache_path} 的模型身份与本次不一致，拒绝续跑：\n"
                f"  上次 {actual}\n  本次 {self._expected_meta}\n"
                "请换一个 --batch-cache，或删掉旧 sidecar 后重跑"
            )
        if not self.resume or actual is None:
            self.meta_path.write_text(
                json.dumps(self._expected_meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    def _load_jobs(self) -> None:
        if not self.jobs_path.exists():
            return
        try:
            data = json.loads(self.jobs_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        if not isinstance(data, list):
            return
        for item in data:
            job = BatchJob.from_dict(item)
            if job.batch_id:
                self.jobs[job.batch_id] = job

    def _save_jobs(self) -> None:
        data = [job.to_dict() for job in self.jobs.values()]
        fd, temp_name = tempfile.mkstemp(dir=self.jobs_path.parent, prefix=f".{self.jobs_path.name}.", suffix=".tmp")
        os.close(fd)
        temp = Path(temp_name)
        try:
            temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self.jobs_path)
        finally:
            temp.unlink(missing_ok=True)

    def _append_result(self, key: str, dumps: dict | None, error: str | None) -> None:
        if error is not None and self.sanitize_error is not None:
            error = self.sanitize_error(error)
        with self._lock:
            self.results[key] = {"dumps": dumps, "error": error}
            if dumps is not None:
                self.items_completed += 1
            else:
                self.items_failed += 1
            with self.cache_path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {"key": key, "dumps": dumps, "error": error},
                        ensure_ascii=False,
                    )
                    + "\n"
                )

    def _append_native_results(self, results: dict[str, tuple[dict | None, str | None]]) -> None:
        """每片结果收完立即落盘：成功项入缓存；失败项只在 strict 模式下入缓存

        非 strict 的失败项留给同步回退，不能写进结果缓存（否则续跑会永久复用错误）。
        """
        for key, (dumps, error) in results.items():
            if dumps is not None:
                self._append_result(key, dumps, None)
            elif self.strict_native:
                self._append_result(key, None, error or "批量结果为空")

    # -- 会话状态 ----------------------------------------------------------
    @contextmanager
    def active(self):
        """当前波次：spatial_agents._invoke 从这里取会话并登记/回放请求"""
        token = _CURRENT_BATCH.set(self)
        # 回退模式仍把会话挂上：已拿到的 batch 结果继续回放，缺的项由 _invoke_sync 补，
        # 业务校验（schema 候选、特征闭集等）因此与同步链路完全一致。
        self.collecting = not self.fallback_mode
        try:
            yield self
        finally:
            self.collecting = False
            _CURRENT_BATCH.reset(token)

    def begin_wave(self) -> None:
        """开始一波图重放：清空上一波收集的请求（真正提交时再计一波）"""
        self.pending.clear()

    def lookup(self, agent, content: str) -> tuple[dict | None, str | None] | None:
        """回放一条已有结果；没有返回 None（与「有结果但失败」区分开）"""
        key = agent_item_key(agent, content)
        with self._lock:
            hit = self.results.get(key)
        if hit is None:
            return None
        self.cache_hits += 1
        return hit.get("dumps"), hit.get("error")

    def add(self, agent, content: str) -> str:
        """登记一条待发请求（同一 key 只登记一次）；超整批预算时按异常抛出"""
        key = agent_item_key(agent, content)
        if key in self.results or key in self.pending:
            return key
        # 预算在登记时就扣（候选作用域 + 整批），口径见 BaseAgent.reserve_batch_request
        agent.reserve_batch_request()
        self._reserved.add(key)
        item = BatchItem(
            key=key,
            agent_name=agent.NAME,
            system_prompt=agent.system_prompt,
            content=content,
            response_model=agent.response_model(),
            sync_call=lambda: self._sync_call(agent, content),
            native=bool(agent.supports_batch()),
            # 用量在结果解析时记到所属 agent 的 _stats；替身 agent 没有这个方法就不记。
            on_usage=getattr(agent, "_note_usage", None),
        )
        self.pending[key] = item
        return key

    def remember(self, agent, content: str, dumps: dict) -> None:
        """把一条**局部同步**的结果写进 sidecar（deep feature 这类不能原生批量的请求）

        它不占 batch 名额，也不进 pending；只是让后续波次和 --batch-resume 能按同一
        key 回放，避免下游 batch 超时后把这条同步请求重跑一遍。
        """
        key = agent_item_key(agent, content)
        if key not in self.results:
            self._append_result(key, dumps, None)

    def consume_reservation(self, agent, content: str) -> bool:
        """登记时扣过预算的请求改走同步首发时，复用那次预留（返回 True）

        只在同步回退路径调用：原生批量的请求由 add 扣一次；回退首发不该再扣一次，
        否则候选预算为 1 时会在「登记后接口 404」这种路径上直接报预算耗尽。
        """
        key = agent_item_key(agent, content)
        if key in self._reserved:
            self._reserved.discard(key)
            return True
        return False

    @staticmethod
    def _sync_call(agent, content: str) -> tuple[dict | None, str | None]:
        try:
            verdict = agent._invoke_sync(content, check_budget=False)
            return verdict.model_dump(), None
        except Exception as exc:  # noqa: BLE001 —— 单条失败只影响这一条
            return None, f"{exc!r}"

    # -- 汇总 --------------------------------------------------------------
    def summary(self) -> dict:
        return {
            "mode": self.mode,
            "provider": self.profile.provider,
            "model": self.profile.model,
            "protocol": self.profile.protocol,
            "native_enabled": bool(self.profile.enabled),
            "endpoint": f"{self.profile.base_url}/batches" if self.profile.enabled else "",
            "disabled_reason": self.disabled_reason,
            "waves": self.waves,
            "items_collected": self.items_collected,
            "items_completed": self.items_completed,
            "items_failed": self.items_failed,
            "fallback_items": self.fallback_items,
            "cache_hits": self.cache_hits,
            "batches": self.batches,
            "cache_file": str(self.cache_path),
            "jobs_file": str(self.jobs_path),
        }
