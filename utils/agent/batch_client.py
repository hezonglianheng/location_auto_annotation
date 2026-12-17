# encoding: utf8

"""原生 Batch HTTP 客户端：OpenAI 文件式与 OpenRouter 内联两套协议、重试与恢复。

职责边界：
    - 只负责单批的提交、轮询、下载与响应解析，不维护跨波次会话状态；
    - 凭据按 profile 声明在第一次发请求时解析，不在预检/日志里接触密钥；
    - 匿名 loopback profile 使用独立的 requests.Session，禁止跨源重定向与代理。
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Callable

import requests

from credentials_manage import credentials
from utils.agent import agents as agent_factory
from utils.agent import retry
from utils.agent import sync_cache
from utils.settings import config
from utils.agent.batch_profile import BatchProfile, _is_loopback_http_url, _url_origin
from utils.agent.batch_types import (
    AnonymousBatchRedirectBlocked,
    BatchItem,
    BatchJob,
    BatchTimeout,
    BatchUnavailable,
    resolve_public,
)

_TERMINAL_OK = frozenset({"completed"})
_TERMINAL_BAD = frozenset({"failed", "expired", "cancelled"})
"""cancelling 不算终态：取消请求还在处理时远端可能继续产出结果，继续轮询到 cancelled"""


class _AnonymousLoopbackSession(requests.Session):
    """已验证匿名的 loopback Batch 专用会话。

    匿名端点没有可外发的凭据，但 307/308 重定向会把 POST 请求体（批量语料与
    提示词）原样发到下一跳；因此不仅不能跨源携带 Authorization，还必须禁止跨源
    重定向本身。这里在 requests 真正发送下一跳之前（rebuild_auth 位于
    resolve_redirects 调用 send 之前）校验目标 origin：只允许同一 origin 的
    loopback http(s) 地址，跨源直接抛 AnonymousBatchRedirectBlocked。
    环境/显式代理在客户端初始化阶段就已排除。
    """

    def rebuild_auth(self, prepared_request, response) -> None:
        original = getattr(response, "request", None)
        original_url = getattr(original, "url", "") or ""
        target_url = getattr(prepared_request, "url", "") or ""
        original_origin = _url_origin(original_url)
        target_origin = _url_origin(target_url)
        if (
            original_origin is None
            or target_origin is None
            or original_origin != target_origin
            or not _is_loopback_http_url(target_url)
        ):
            prepared_request.headers.pop("Authorization", None)
            status = getattr(response, "status_code", "?")
            raise AnonymousBatchRedirectBlocked(
                f"匿名 Batch 只允许同源 loopback 重定向，拒绝跨源跳转："
                f"HTTP {status} {original_origin!r} -> {target_origin!r}"
            )
        super().rebuild_auth(prepared_request, response)


class NativeBatchClient:
    """原生批量接口的最小客户端（不引入额外 SDK，复用 requests）

    两套协议（见 BatchProfile.protocol）：

    openai（OpenAI 及兼容网关）：
        POST {base}/files                 上传 JSONL（purpose=batch）
        POST {base}/batches               建批（input_file_id + endpoint）
        GET  {base}/batches/{id}          轮询
        GET  {base}/files/{id}/content    下载结果/错误文件

    openrouter：
        POST {base}/batches               内联 {endpoint, model, requests:[{custom_id, body}]}
        GET  {base}/batches/{id}          轮询；完成后 results 直接返回，没有文件下载

    路径不通（404/405）会抛 BatchUnavailable，由会话层回退同步执行。
    """

    def __init__(
        self,
        profile: BatchProfile,
        *,
        poll_seconds: float = 30,
        timeout_seconds: float = 86400,
        chunk_size: int = 5000,
        retry_policy: dict | None = None,
        logger: Callable[[str], None] = print,
    ):
        self.profile = profile
        self._resolved_key: str | None = None
        """首次发请求时解析的密钥（仅内存；不在 profile / 日志 / 身份里）"""
        self.poll_seconds = max(1.0, float(poll_seconds))
        self.timeout_seconds = max(0.0, float(timeout_seconds))
        self.chunk_size = max(1, int(chunk_size))
        self.retry_policy = dict(retry_policy or {"max_retries": 0})
        self.logger = logger
        # 原生 Batch 走裸 requests；这里复刻 agents.get_model 的 proxy 口径：
        # env 交给 requests 自己读环境变量，direct/url 则关掉环境代理、显式设置。
        if profile.anonymous:
            if profile.proxy_mode == "url":
                raise ValueError(
                    "免认证匿名 Batch 只允许直连本机端点，不支持配置代理；"
                    "请去掉 proxy，或将端点改为带凭据的远端配置"
                )
            self.session = _AnonymousLoopbackSession()
            # 匿名请求直接发往本机，不能经环境代理把 Authorization 头带到代理主机。
            self.session.trust_env = False
            self.session.proxies.clear()
        else:
            self.session = requests.Session()
            if profile.proxy_mode == "direct":
                self.session.trust_env = False
                self.session.proxies.clear()
            elif profile.proxy_mode == "url":
                if not profile.proxy_url:
                    raise ValueError("原生 Batch 的 proxy_mode=url 但 proxy_url 为空")
                self.session.trust_env = False
                self.session.proxies.update(
                    {"http": profile.proxy_url, "https": profile.proxy_url}
                )

    # -- HTTP --------------------------------------------------------------
    def _api_key(self) -> str:
        """这次请求要用的密钥；首次用到时才解析，之后复用。

        认证方式以 **profile 为准**，不重新读配置文件：否则预检之后用户改了配置，
        会出现「profile 里是端点 A、凭据却按新配置解析成 B 的密钥」，把密钥发给
        另一家供应商。已由 ``batch_profile`` 验证过的匿名 profile 直接返回占位值
        ``ANONYMOUS_KEY``，不解析凭据也不接触 Keyring；之后新增的凭据不会改变它。
        只有非匿名且 profile 既没有凭据引用也没有旧明文时，才回读一次配置。

        失败信息由 credentials_manage.credentials 给出（含 ``set`` 命令与环境变量名），
        不会回显任何密钥。
        """
        if self.profile.anonymous:
            return credentials.ANONYMOUS_KEY
        if self.profile.api_key:
            # 过渡期旧配置里的明文密钥：先记住它，便于之后任何日志/异常脱敏兜底。
            credentials.remember(self.profile.api_key)
            return self.profile.api_key
        if self._resolved_key is None:
            if self.profile.credential:
                self._resolved_key = credentials.resolve(self.profile.credential)
            else:
                factory = resolve_public("agent_factory", agent_factory)
                cfg = factory.load_model_config(self.profile.model_key)
                self._resolved_key = credentials.resolve_for_config(
                    cfg, batch=True, model_key=self.profile.model_key
                )
        return self._resolved_key

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._api_key()}"}

    def _request(self, method: str, path: str, *, idempotent: bool = True, **kwargs) -> requests.Response:
        url = f"{self.profile.base_url}{path}"
        timeout = float(self.retry_policy.get("timeout", config.REQUEST_TIMEOUT_SECONDS))
        kwargs.setdefault("timeout", timeout)
        extra_headers = kwargs.pop("headers", {}) or {}
        headers = {**self._headers(), **extra_headers}
        policy = self.retry_policy if idempotent else {**self.retry_policy, "max_retries": 0}

        def call():
            response = self.session.request(method, url, headers=headers, **kwargs)
            if response.status_code in (404, 405):
                raise BatchUnavailable(f"{method} {url} 不是可用的批量接口（HTTP {response.status_code}）")
            if response.status_code >= 400:
                # 供应商的 4xx/5xx 正文常把请求头或密钥原样回显；这里先脱敏再截断，
                # 错误文本会一路进 logger、disabled_reason 与 .summary.json。
                detail = sync_cache.redact_text(response.text)[:500]
                error = requests.HTTPError(
                    f"{method} {url} 失败：HTTP {response.status_code} {detail}",
                    response=response,
                )
                raise error
            return response

        return retry.call_with_retry(call, policy=policy)

    # -- 生命周期 ----------------------------------------------------------
    def submit(self, items: list[BatchItem]) -> BatchJob:
        if not items:
            raise ValueError("没有待提交的批量请求")
        if self.profile.protocol == "openrouter":
            return self._submit_openrouter(items)
        return self._submit_openai(items)

    def _submit_openrouter(self, items: list[BatchItem]) -> BatchJob:
        """OpenRouter：内联 requests 数组，上传文件与结果下载都不存在

        字段顺序有要求（docs：endpoint/model/provider/completion_window 必须在 requests
        之前），Python dict 保插入序，所以这里按顺序构造。每条 request 的 body 与同步
        chat.completions 完全一致，结构化输出仍靠 tools/tool_choice。
        """
        payload = {
            "endpoint": "/v1/chat/completions",
            "model": self.profile.model,
            "completion_window": self.profile.completion_window,
            "requests": [
                {"custom_id": item.key, "body": item.request_body(self.profile)} for item in items
            ],
        }
        # 创建 batch 不是幂等操作：响应丢了也不能自动重发，否则可能重复计费。
        # 同时带一个由请求内容算出的 Idempotency-Key，支持该头的网关会返回同一个批。
        idem = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        try:
            response = self._request(
                "POST",
                "/batches",
                json=payload,
                idempotent=False,
                headers={"Idempotency-Key": idem},
            )
        except Exception as exc:
            if retry.is_retryable_error(exc):
                raise BatchTimeout(
                    "OpenRouter 建批请求可能已被受理，但响应没有收全；为避免重复计费，本轮停止。"
                    "请先在 OpenRouter 控制台确认，再决定是否重跑",
                ) from exc
            raise
        # HTTP 成功但响应体坏掉/缺 id 时，远端很可能已经受理：归入 BatchTimeout，
        # 让调用方按「受理状态不确定」处理，而不是当成未受理去同步重发。
        try:
            body = response.json()
        except ValueError as exc:
            raise BatchTimeout(
                "OpenRouter 建批请求已返回成功，但响应体不是有效 JSON；可能已被受理。"
                "为避免重复计费，本轮停止，请先在控制台确认",
            ) from exc
        batch_id = body.get("id") if isinstance(body, dict) else None
        if not batch_id:
            raise BatchTimeout(
                f"创建 OpenRouter batch 后没有拿到 id（可能已被受理）：{response.text[:500]}"
            )
        job = BatchJob(
            batch_id=str(batch_id),
            keys=[item.key for item in items],
            status=str(body.get("status") or "submitted"),
            created_at=time.time(),
            protocol="openrouter",
            results=body.get("results"),
        )
        self.logger(f"  OpenRouter batch 已提交：{batch_id}（{len(items)} 项）")
        return job

    def _submit_openai(self, items: list[BatchItem]) -> BatchJob:
        """OpenAI 兼容文件式 Batch：上传 JSONL -> 建批 -> 结果从 files 下载"""
        lines = [
            json.dumps(
                {
                    "custom_id": item.key,
                    "method": "POST",
                    "url": "/v1/chat/completions",
                    "body": item.request_body(self.profile),
                },
                ensure_ascii=False,
            )
            for item in items
        ]
        data = ("\n".join(lines) + "\n").encode("utf-8")
        upload = self._request(
            "POST",
            "/files",
            data={"purpose": "batch"},
            files={"file": ("batch.jsonl", data, "application/jsonl")},
        )
        file_id = upload.json().get("id")
        if not file_id:
            raise RuntimeError(f"上传批量文件后没有拿到 id：{upload.text[:500]}")
        create_body = {
            "input_file_id": file_id,
            "endpoint": "/v1/chat/completions",
            "completion_window": self.profile.completion_window,
        }
        try:
            created = self._request(
                "POST",
                "/batches",
                idempotent=False,
                json=create_body,
                headers={
                    "Idempotency-Key": hashlib.sha256(
                        json.dumps(create_body, ensure_ascii=False, sort_keys=True).encode("utf-8")
                    ).hexdigest()
                },
            )
        except Exception as exc:
            if retry.is_retryable_error(exc):
                raise BatchTimeout(
                    "输入文件已上传，但建批请求可能已被受理、只是响应没收到；为避免重复计费，"
                    "本轮停止。请先在供应商控制台确认，再决定是否重跑",
                ) from exc
            raise
        # 与 OpenRouter 同理：建批 HTTP 成功但响应坏掉/缺 id 时，不能假设未受理。
        try:
            payload = created.json()
        except ValueError as exc:
            raise BatchTimeout(
                "建批请求已返回成功，但响应体不是有效 JSON；可能已被受理。"
                "为避免重复计费，本轮停止，请先在供应商控制台确认",
            ) from exc
        batch_id = payload.get("id") if isinstance(payload, dict) else None
        if not batch_id:
            raise BatchTimeout(
                f"创建 batch 后没有拿到 id（可能已被受理）：{created.text[:500]}"
            )
        job = BatchJob(
            batch_id=str(batch_id),
            keys=[item.key for item in items],
            input_file_id=str(file_id),
            status=str(payload.get("status") or "submitted"),
            created_at=time.time(),
            protocol="openai",
        )
        self.logger(f"  原生 batch 已提交：{batch_id}（{len(items)} 项）")
        return job

    def _with_transient_retry(self, action: str, job: BatchJob, started: float, call):
        """执行一次查询/下载；网络或服务端短暂故障时继续等，而不是立刻丢掉整批

        `_request` 内部已有有限次退避重试，但代理重启、DNS 抖动这类故障常超过
        一分钟，只靠单次请求的重试仍会让已经受理的 batch 在本地被误判成失败。
        这里把「重试」限制在**只读**的轮询/下载上；建批本身仍然只发一次，绝不
        因为网络错误重复提交、重复计费。

        非可重试错误（401/403/404 等）原样抛出；持续故障超过 timeout_seconds
        才转成 BatchTimeout，并把 batch ID 留进 jobs 文件供 --batch-resume 续收。
        """
        while True:
            try:
                return call()
            except Exception as exc:  # noqa: BLE001 —— 只对可重试错误放行
                if not retry.is_retryable_error(exc):
                    raise
                elapsed = time.time() - started
                if self.timeout_seconds and elapsed > self.timeout_seconds:
                    raise BatchTimeout(
                        f"{action} batch {job.batch_id} 连续失败（{exc!r}），"
                        f"已超过 {self.timeout_seconds:.0f} 秒；batch ID 已记入 "
                        ".batch-jobs.json，可加 --batch-resume 继续收。"
                        "如果是代理故障，请先确认代理可用或去掉 HTTP(S)_PROXY 后重试",
                        job=job,
                    ) from exc
                delay = self.poll_seconds
                if self.timeout_seconds:
                    delay = max(0.0, min(delay, self.timeout_seconds - elapsed))
                self.logger(
                    f"  警告：{action} batch {job.batch_id} 暂时失败"
                    f"（{sync_cache.redact_text(repr(exc))}）；"
                    f"{delay:.0f} 秒后继续，不会重新提交"
                )
                time.sleep(delay)

    def wait(self, job: BatchJob) -> BatchJob:
        started = time.time()
        while True:
            payload = self._with_transient_retry(
                "查询",
                job,
                started,
                lambda: self._request("GET", f"/batches/{job.batch_id}").json(),
            )
            job.status = str(payload.get("status") or job.status)
            job.output_file_id = str(payload.get("output_file_id") or job.output_file_id or "")
            job.error_file_id = str(payload.get("error_file_id") or job.error_file_id or "")
            if job.protocol == "openrouter":
                job.results = payload.get("results")
                # completed 但 results 还没挂上（列表接口或竞态）时继续等，不能提前收
                if job.status in _TERMINAL_OK and job.results is None:
                    if self.timeout_seconds and time.time() - started > self.timeout_seconds:
                        raise BatchTimeout(
                            f"batch {job.batch_id} 已 completed 但一直没返回 results，"
                            f"等待超过 {self.timeout_seconds:.0f} 秒；可加 --batch-resume 继续收",
                            job=job,
                        )
                    time.sleep(self.poll_seconds)
                    continue
            if job.status in _TERMINAL_OK or job.status in _TERMINAL_BAD:
                return job
            if self.timeout_seconds and time.time() - started > self.timeout_seconds:
                raise BatchTimeout(
                    f"等待 batch {job.batch_id} 超过 {self.timeout_seconds:.0f} 秒仍未结束"
                    f"（当前状态 {job.status}）；batch ID 已记入 .batch-jobs.json，可加 --batch-resume 继续收",
                    job=job,
                )
            time.sleep(self.poll_seconds)

    def collect(self, job: BatchJob) -> dict[str, tuple[dict | None, str | None]]:
        """取回结果，返回 {key: (body, error)}；缺项按错误处理，不猜答案"""
        started = time.time()
        if job.protocol == "openrouter":
            return self._with_transient_retry(
                "读取", job, started, lambda: self._collect_openrouter(job)
            )
        return self._with_transient_retry(
            "下载", job, started, lambda: self._collect_openai(job)
        )

    def _collect_openrouter(self, job: BatchJob) -> dict[str, tuple[dict | None, str | None]]:
        """OpenRouter 的 results 直接在 GET /batches/{id} 里，没有文件下载"""
        raws: dict[str, dict] = {}
        errors: dict[str, str] = {}
        for result in job.results or []:
            if not isinstance(result, dict):
                continue
            custom_id = str(result.get("custom_id") or "")
            if not custom_id:
                continue
            response = result.get("response")
            if isinstance(response, dict) and isinstance(response.get("body"), dict):
                raws[custom_id] = response["body"]
            elif result.get("error"):
                errors[custom_id] = str(result["error"])
        result_map = {
            key: (raws.get(key), errors.get(key) if key not in raws else None) for key in job.keys
        }
        if job.status in _TERMINAL_BAD:
            for key in job.keys:
                if key not in raws and key not in errors:
                    result_map[key] = (None, f"batch 状态为 {job.status}")
        return result_map

    def _collect_openai(self, job: BatchJob) -> dict[str, tuple[dict | None, str | None]]:
        """OpenAI 兼容文件式结果：下载 output/error 文件"""
        raws: dict[str, dict] = {}
        errors: dict[str, str] = {}
        if job.output_file_id:
            content = self._request("GET", f"/files/{job.output_file_id}/content").text
            # 只按物理换行切分：合法响应正文可能含字面 U+2028/U+2029。
            for line in content.split("\n"):
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                custom_id = str(item.get("custom_id") or "")
                if not custom_id:
                    continue
                response = item.get("response")
                if isinstance(response, dict) and isinstance(response.get("body"), dict):
                    raws[custom_id] = response["body"]
                elif item.get("error"):
                    errors[custom_id] = str(item["error"])
        if job.error_file_id:
            content = self._request("GET", f"/files/{job.error_file_id}/content").text
            for line in content.split("\n"):
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                custom_id = str(item.get("custom_id") or "")
                if custom_id:
                    errors[custom_id] = str(item.get("error") or item.get("response") or line[:500])
        result = {
            key: (raws.get(key), errors.get(key) if key not in raws else None) for key in job.keys
        }
        if job.status in _TERMINAL_BAD:
            for key in job.keys:
                if key not in raws and key not in errors:
                    result[key] = (None, f"batch 状态为 {job.status}")
        return result

    def run(
        self,
        items: list[BatchItem],
        *,
        on_job: Callable[[BatchJob], None] | None = None,
        on_status: Callable[[BatchJob], None] | None = None,
        on_results: Callable[[dict[str, tuple[dict | None, str | None]]], None] | None = None,
    ) -> dict[str, tuple[dict | None, str | None]]:
        """提交 + 等待 + 收集（按 chunk_size 分片，逐片串行）

        on_results 在**每一片收完后立即**回调，调用方据此落缓存：后面某一分片失败时，
        前面的结果不会因为异常而丢失、被整批重跑。
        """
        results: dict[str, tuple[dict | None, str | None]] = {}
        for start in range(0, len(items), self.chunk_size):
            chunk = items[start : start + self.chunk_size]
            job = self.submit(chunk)
            if on_job is not None:
                on_job(job)
            try:
                job = self.wait(job)
                if on_status is not None:
                    on_status(job)
                raw = self.collect(job)
            except BatchTimeout:
                raise
            except Exception as exc:  # noqa: BLE001 —— 已受理后不能当作没发生，交给续跑
                raise BatchTimeout(
                    f"batch {job.batch_id} 已受理，但等待/下载结果失败：{exc!r}；"
                    "不会自动重新提交，可加 --batch-resume 继续收",
                    job=job,
                ) from exc
            chunk_results: dict[str, tuple[dict | None, str | None]] = {}
            for item in chunk:
                body, error = raw.get(item.key, (None, "批量结果里缺少这一项"))
                if body is None:
                    chunk_results[item.key] = (None, error or "批量结果为空")
                    continue
                try:
                    chunk_results[item.key] = (item.parse_response(body), None)
                except Exception as exc:  # noqa: BLE001 —— 单条解析失败只影响这一条
                    chunk_results[item.key] = (None, f"批量结果解析失败：{exc!r}")
            results.update(chunk_results)
            if on_results is not None:
                on_results(chunk_results)
        return results
