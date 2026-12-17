# encoding: utf8

"""跨平台的 API 密钥管理：环境变量优先，其次操作系统凭据管理器（Keyring）。

设计要点
--------
1. **配置与密钥分离**：模型配置（model_config/models.json）里只写凭据名
   （``"credential": "deepseek_main"``），真实密钥由本模块在**创建客户端时**才解析。
2. **跨平台**：底层用 ``keyring`` 库，Windows 走凭据管理器、macOS 走钥匙串、
   Linux 桌面走 Secret Service / KWallet。无桌面服务器、Docker 这类没有可用
   后端的环境一律通过环境变量注入，不需要修改任何代码。
3. **不安全后端直接拒绝**：``keyrings.alt`` 的明文/加密文件后端、Null / Fail
   后端都视为「没有安全存储」，宁可报错也不悄悄把密钥写成明文文件。
4. **不落盘、不进日志**：解析结果只在内存里传给 SDK；运行期解析过的值会被
   记进 :func:`known_secrets`，供 sync_cache 等脱敏逻辑兜底，避免供应商在错误
   信息里回显密钥时把它写进结果文件。:func:`known_secrets` 只在本进程内有效，
   不序列化、不写文件。

命名约定
--------
- 凭据名：小写字母开头，`[a-z0-9_]`，长度 1-64（如 ``deepseek_main``）
- 环境变量：``LOCATION_AUTO_ANNOTATION_LLM_KEY_<大写凭据名>``
  （如 ``LOCATION_AUTO_ANNOTATION_LLM_KEY_DEEPSEEK_MAIN``）；旧前缀
  ``SPACE_LLM_KEY_`` 仍可读到，读到时会提示改名
- Keyring 服务名：``location_auto_annotation/llm/<凭据名>``，用户名固定 ``api_key``
- Keyring 只暴露「按名读写删」，没有统一的跨平台枚举接口，所以另存一个
  **只含名字**的索引项（``location_auto_annotation/credentials`` / ``__index__``），
  供 list/check 使用；索引丢失不影响按名读写。
- 旧命名空间 ``direction-verb-extraction/`` 仍会被读取：读到即就地搬到新命名空间，
  所以改名前存下的密钥不会「凭空消失」。

实现拆分为三部分：名称/环境变量/状态模型与运行期记忆在
:mod:`credentials_manage.credential_names`；Keyring 后端、锁、索引与回滚在
:mod:`credentials_manage.credential_keyring`；本模块保留全部公开入口与兼容导出。
"""

from __future__ import annotations

import json
import platform
from collections.abc import Mapping

from . import model_config
from .credential_keyring import (
    _INSECURE_CLASSES,
    _INSECURE_MODULES,
    _LOCK_TIMEOUT_SECONDS,
    _adopt_legacy,
    _backend_hint,
    _backend_identity,
    _chained_backends,
    _current_backend,
    _delete_if_present,
    _drop_compound_shadow,
    _is_chainer_backend,
    _legacy_service,
    _parse_index,
    _read_index,
    _rollback_applied,
    _service,
    _short_error,
    _update_index,
    _update_legacy_index,
    _warn_legacy_namespace_once,
    _write_index,
    credential_lock,
    is_secure_backend,
)
from .credential_names import (
    _MAX_SECRET_LENGTH,
    _NAME_PATTERN,
    ANONYMOUS_KEY,
    ENV_PREFIX,
    INDEX_SERVICE,
    INDEX_USERNAME,
    LEGACY_ENV_PREFIXES,
    LEGACY_INDEX_SERVICE,
    LEGACY_SERVICE_PREFIX,
    SERVICE_PREFIX,
    SERVICE_USERNAME,
    BackendInfo,
    CredentialBackendError,
    CredentialConflict,
    CredentialError,
    CredentialInvalid,
    CredentialMissing,
    CredentialRollbackError,
    CredentialStatus,
    _env_warned,
    backend_available,
    config_references,
    env_name,
    forget_secrets,
    is_credential_env_var,
    known_secrets,
    legacy_env_names,
    read_env,
    remember,
    status,
    validate_name,
    validate_secret,
)

__all__ = [
    "ANONYMOUS_KEY",
    "ENV_PREFIX",
    "INDEX_SERVICE",
    "INDEX_USERNAME",
    "LEGACY_ENV_PREFIXES",
    "LEGACY_INDEX_SERVICE",
    "LEGACY_SERVICE_PREFIX",
    "SERVICE_PREFIX",
    "SERVICE_USERNAME",
    "_INSECURE_CLASSES",
    "_INSECURE_MODULES",
    "_LOCK_TIMEOUT_SECONDS",
    "_MAX_SECRET_LENGTH",
    "_NAME_PATTERN",
    "BackendInfo",
    "CredentialBackendError",
    "CredentialConflict",
    "CredentialError",
    "CredentialInvalid",
    "CredentialMissing",
    "CredentialRollbackError",
    "CredentialStatus",
    "_adopt_legacy",
    "_apply_credentials_unlocked",
    "_backend_hint",
    "_backend_identity",
    "_chained_backends",
    "_current_backend",
    "_delete_credential_unlocked",
    "_delete_if_present",
    "_drop_compound_shadow",
    "_env_warned",
    "_is_chainer_backend",
    "_keyring",
    "_keyring_module",
    "_legacy_key",
    "_legacy_service",
    "_parse_index",
    "_read_index",
    "_rollback_applied",
    "_service",
    "_set_credential_unlocked",
    "_short_error",
    "_update_index",
    "_update_legacy_index",
    "_warn_legacy_namespace_once",
    "_write_index",
    "apply_credentials",
    "backend_available",
    "backend_info",
    "config_references",
    "credential_lock",
    "delete_credential",
    "env_name",
    "forget_secrets",
    "has_stored",
    "is_credential_env_var",
    "is_secure_backend",
    "known_secrets",
    "legacy_env_names",
    "peek_stored",
    "peek_stored_layers",
    "read_env",
    "read_stored",
    "remember",
    "resolve",
    "resolve_for_config",
    "set_credential",
    "status",
    "stored_names",
    "validate_name",
    "validate_secret",
]

_keyring_module = None
"""缓存的 keyring 模块（导入一次即可；导入失败时给出可读的错误）"""


def _keyring():
    global _keyring_module
    if _keyring_module is None:
        try:
            import keyring
        except ImportError as exc:  # pragma: no cover —— 依赖缺失时给一句能看懂的错
            raise CredentialBackendError(
                "当前 Python 环境没有安装 keyring；请先执行 `uv add keyring`（或 `uv sync`）"
            ) from exc
        _keyring_module = keyring
    return _keyring_module


def read_stored(name: str) -> str | None:
    """从系统 Keyring 读取密钥；没有存过返回 None。

    命名空间改过名（direction-verb-extraction -> location_auto_annotation），
    这里对新名字读不到时回退读旧名字，并把值**就地搬到新命名空间**：否则改名前
    存过的密钥会静默失效，用户只看到「没有找到凭据」。搬迁是幂等的，失败也不
    影响本次读取（最坏情况是下次再搬一次）。

    Raises:
        CredentialBackendError: 后端不可用、被锁定或拒绝访问。
    """
    backend = _current_backend()
    try:
        value = backend.get_password(_service(name), SERVICE_USERNAME)
    except Exception as exc:
        raise CredentialBackendError(
            f"读取凭据 {name!r} 失败：{_short_error(exc)}。{_backend_hint()}"
        ) from exc
    value = (value or "").strip()
    if value:
        return value
    return _adopt_legacy(backend, name)


def peek_stored_layers(name: str) -> tuple[str | None, str | None]:
    """只读地查看新、旧命名空间里的值（新值, 旧值）。

    不搬迁、不写索引、不打印迁移提示。导入计划需要它来比较「实际生效值」，
    并在执行前复检两个命名空间是否被其他进程改动。
    """
    name = validate_name(name)
    backend = _current_backend()
    try:
        new_value = (backend.get_password(_service(name), SERVICE_USERNAME) or "").strip()
        legacy_value = (
            backend.get_password(_legacy_service(name), SERVICE_USERNAME) or ""
        ).strip()
    except Exception as exc:
        raise CredentialBackendError(
            f"读取凭据 {name!r} 失败：{_short_error(exc)}。{_backend_hint()}"
        ) from exc
    return new_value or None, legacy_value or None


def peek_stored(name: str) -> str | None:
    """只读地查看 Keyring 里的密钥；没有存过返回 None。

    与 :func:`read_stored` 不同：这里**绝不**搬迁旧命名空间里的条目、不写索引、
    也不打印迁移提示。导入/导出需要在真正写之前预检现状，预演阶段不能产生任何
    写入副作用。

    Raises:
        CredentialBackendError: 后端不可用、被锁定或拒绝访问。
    """
    new_value, legacy_value = peek_stored_layers(name)
    return new_value or legacy_value


def set_credential(name: str, value: str) -> None:
    """把密钥写入系统 Keyring（同名覆盖）。"""
    name = validate_name(name)
    text = validate_secret(value, name=name)
    with credential_lock():
        _set_credential_unlocked(name, text)


def _set_credential_unlocked(name: str, text: str) -> None:
    backend = _current_backend()
    # 先记进运行期已知密钥：写入失败的异常可能把值带出来，之后任何日志/异常
    # 文本都会被 redact_text 兜底替换掉。
    remember(text)
    try:
        had_existing = bool((backend.get_password(_service(name), SERVICE_USERNAME) or "").strip())
    except Exception:
        had_existing = False
    try:
        backend.set_password(_service(name), SERVICE_USERNAME, text)
    except Exception as exc:
        raise CredentialBackendError(
            f"写入凭据 {name!r} 失败：{_short_error(exc, text)}。{_backend_hint()}"
        ) from exc
    # 写后回读：有的后端（尤其链式后端里只有只读后端时）会「成功返回但什么也没存」。
    # 不验证就报成功，会让用户以为密钥已经安全保存，等到跑批时才失败。
    try:
        stored = backend.get_password(_service(name), SERVICE_USERNAME)
    except Exception as exc:
        _drop_compound_shadow(backend, _service(name))
        raise CredentialBackendError(
            f"凭据 {name!r} 写入后无法回读验证：{_short_error(exc, text)}。{_backend_hint()}"
        ) from exc
    if (stored or "").strip() != text:
        _drop_compound_shadow(backend, _service(name))
        raise CredentialBackendError(
            f"凭据 {name!r} 写入后回读结果不一致，系统凭据后端可能拒绝或未真正保存。"
            f"{_backend_hint()}"
        )
    if had_existing:
        _drop_compound_shadow(backend, _service(name))
    _update_index(add=[name])


def delete_credential(name: str) -> bool:
    """删除 Keyring 里的凭据；原本不存在时返回 False。

    新、旧命名空间的同名条目**都**要删：只删新的会让旧条目在下次读取时被自动
    搬回来，用户会看到「删了又复活」。删除失败必须报错，不能静默当作成功。
    """
    name = validate_name(name)
    with credential_lock():
        return _delete_credential_unlocked(name)


def _delete_credential_unlocked(name: str) -> bool:
    backend = _current_backend()
    try:
        # 先删旧命名空间：旧条目删除失败时新条目还没动，不会出现「新的没了、
        # 旧的又复活」；成功后再删新条目。
        removed = _delete_if_present(backend, _legacy_service(name))
        removed = _delete_if_present(backend, _service(name)) or removed
    except CredentialError:
        raise
    except Exception as exc:
        raise CredentialBackendError(
            f"删除凭据 {name!r} 失败：{_short_error(exc)}。{_backend_hint()}"
        ) from exc
    _update_index(remove=[name])
    _update_legacy_index(remove=[name])
    return removed


def has_stored(name: str) -> bool:
    """Keyring 里是否已有该凭据（后端不可用时抛 CredentialBackendError）。"""
    return read_stored(name) is not None


def apply_credentials(
    values: Mapping[str, str],
    *,
    expected: Mapping[str, str | None] | None = None,
) -> None:
    """批量写入系统 Keyring（只写新命名空间），用于导入。

    导入是「要么写成、要么恢复原状」的多步操作：逐条写入并回读，最后更新索引
    并回读；任何一步失败（包括 Ctrl-C）都会把已经动过的条目和索引恢复到调用前
    的状态。

    与 :func:`_write_index` 不同，这里不吞异常：索引写坏时调用方必须知道导入
    没有真正完成。索引只写新命名空间 ``INDEX_SERVICE``，旧索引保持原样。

    Args:
        values: 凭据名 -> 新值。
        expected: 可选的「计划阶段看到的实际生效值」快照（``None`` 表示当时不
            存在）。写入前会重新读取新、旧命名空间并比对；若用户在确认界面停留
            期间有其他进程改了同名凭据，整批拒绝，避免未经 ``--force`` 覆盖。

    Raises:
        CredentialInvalid: 任一凭据名或密钥值不合法（此时尚未写入任何东西）。
        CredentialConflict: 预检之后状态发生变化（此时尚未写入任何东西）。
        CredentialBackendError: 后端失败；回滚也失败时抛
            :class:`CredentialRollbackError`，信息里只列受影响的凭据名。
    """
    prepared: dict[str, str] = {}
    for raw_name, raw_value in values.items():
        name = validate_name(raw_name)
        text = validate_secret(raw_value, name=name)
        if name in prepared:
            raise CredentialInvalid(f"凭据名 {name!r} 在导入内容里重复（规范化后相同）")
        prepared[name] = text
    if not prepared and expected is None:
        return
    with credential_lock():
        _apply_credentials_unlocked(prepared, expected)


def _apply_credentials_unlocked(
    prepared: dict[str, str],
    expected: Mapping[str, str | None] | None,
) -> None:
    backend = _current_backend()
    # 先把待写值记进运行期已知密钥：后端异常可能把值带出来，之后任何日志/异常
    # 文本都会被 redact_text 兜底替换掉。
    remember(*prepared.values())

    old_values: dict[str, str | None] = {}
    old_legacy: dict[str, str | None] = {}
    checked_values: dict[str, tuple[str | None, str | None]] = {}
    check_names = list(prepared)
    if expected is not None:
        for name in expected:
            if name not in check_names:
                check_names.append(name)
    try:
        for name in check_names:
            new_value = backend.get_password(_service(name), SERVICE_USERNAME)
            legacy_value = backend.get_password(_legacy_service(name), SERVICE_USERNAME)
            if name in prepared:
                old_values[name] = new_value
                old_legacy[name] = legacy_value
            if expected is not None and name in expected:
                checked_values[name] = (new_value, legacy_value)
        raw_index = backend.get_password(INDEX_SERVICE, INDEX_USERNAME)
    except Exception as exc:
        raise CredentialBackendError(
            f"导入凭据前读取现有状态失败：{_short_error(exc, *prepared.values())}。"
            f"{_backend_hint()}"
        ) from exc

    if expected is not None:
        changed = []
        for name, wanted in expected.items():
            new_value, legacy_value = checked_values.get(name, (None, None))
            current = (new_value or "").strip() or (legacy_value or "").strip() or None
            wanted = (str(wanted).strip() or None) if wanted is not None else None
            if current != wanted:
                changed.append(name)
        if changed:
            raise CredentialConflict(
                "凭据状态在确认后发生变化，已取消导入："
                + "、".join(repr(name) for name in sorted(changed))
            )

    if not prepared:
        return

    old_secrets = tuple(value for value in old_values.values() if value)
    old_secrets += tuple(value for value in old_legacy.values() if value)
    remember(*old_secrets)
    expected_index = sorted(set(_parse_index(raw_index)) | set(prepared))
    secrets_to_hide = (*prepared.values(), *old_secrets)
    attempted: list[str] = []
    index_attempted = False
    try:
        for name, text in prepared.items():
            attempted.append(name)
            try:
                backend.set_password(_service(name), SERVICE_USERNAME, text)
            except Exception as exc:
                raise CredentialBackendError(
                    f"写入凭据 {name!r} 失败：{_short_error(exc, *secrets_to_hide)}。"
                    f"{_backend_hint()}"
                ) from exc
            try:
                stored = backend.get_password(_service(name), SERVICE_USERNAME)
            except Exception as exc:
                raise CredentialBackendError(
                    f"凭据 {name!r} 写入后无法回读验证："
                    f"{_short_error(exc, *secrets_to_hide)}。{_backend_hint()}"
                ) from exc
            if (stored or "").strip() != text:
                raise CredentialBackendError(
                    f"凭据 {name!r} 写入后回读结果不一致，系统凭据后端可能拒绝或未真正保存。"
                    f"{_backend_hint()}"
                )
            if old_values.get(name) is not None:
                _drop_compound_shadow(backend, _service(name))
        index_attempted = True
        try:
            backend.set_password(INDEX_SERVICE, INDEX_USERNAME, json.dumps(expected_index))
            stored_index = backend.get_password(INDEX_SERVICE, INDEX_USERNAME)
        except Exception as exc:
            raise CredentialBackendError(
                f"更新凭据索引失败：{_short_error(exc, *secrets_to_hide)}。{_backend_hint()}"
            ) from exc
        if _parse_index(stored_index) != expected_index:
            raise CredentialBackendError(
                "凭据索引写入后回读结果不一致，系统凭据后端可能拒绝或未真正保存。"
                f"{_backend_hint()}"
            )
    except (Exception, KeyboardInterrupt) as exc:
        failed = _rollback_applied(
            backend,
            names=attempted,
            old_values=old_values,
            raw_index=raw_index,
            index_attempted=index_attempted,
        )
        if failed:
            raise CredentialRollbackError(
                "批量导入凭据失败后回滚失败，受影响的凭据："
                + "、".join(repr(name) for name in failed)
                + "；请手动检查这些凭据在系统凭据管理器里的状态"
            ) from exc
        raise


def stored_names() -> list[str]:
    """索引中的凭据名；可再并入配置里引用到的名字，得到完整视图。"""
    return _read_index()


def backend_info() -> BackendInfo:
    """探测当前平台可用的凭据后端（只读，不改任何东西）。"""
    platform_name = platform.system()
    try:
        keyring = _keyring()
        backend = keyring.get_keyring()
    except CredentialError as exc:
        return BackendInfo(
            platform_name=platform_name,
            backend="",
            module="",
            available=False,
            secure=False,
            error=_short_error(exc),
            hint=_backend_hint(),
        )
    except Exception as exc:
        return BackendInfo(
            platform_name=platform_name,
            backend="",
            module="",
            available=False,
            secure=False,
            error=_short_error(exc),
            hint=_backend_hint(),
        )
    name, module = _backend_identity(backend)
    secure = is_secure_backend(backend)
    return BackendInfo(
        platform_name=platform_name,
        backend=name,
        module=module,
        available=secure,
        secure=secure,
        error="" if secure else "当前后端不是安全的系统凭据库",
        hint=_backend_hint(),
    )


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
def resolve(name: str) -> str:
    """按「环境变量 > 系统 Keyring > 报错」解析凭据。"""
    name = validate_name(name)
    from_env = read_env(name)
    if from_env is not None:
        remember(from_env)
        return from_env
    try:
        stored = read_stored(name)
    except CredentialBackendError as exc:
        raise CredentialMissing(
            f"凭据 {name!r} 没有可用的系统凭据后端，也没有设置环境变量 {env_name(name)}：{exc}"
        ) from exc
    if stored is not None:
        remember(stored)
        return stored
    raise CredentialMissing(
        f"没有找到凭据 {name!r}；请执行 `python credentials_manage set {name}` 保存到系统凭据管理器，"
        f"或设置环境变量 {env_name(name)}"
    )


def _legacy_key(cfg: dict, *, batch: bool) -> str | None:
    """旧配置里的明文密钥（过渡期兼容）。"""
    if batch:
        batch_cfg = cfg.get("batch")
        if isinstance(batch_cfg, dict):
            value = batch_cfg.get("api_key")
            if isinstance(value, str) and value.strip():
                return value.strip()
    value = cfg.get("api_key")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def resolve_for_config(cfg: dict, *, batch: bool = False, model_key: str = "") -> str:
    """按模型条目解析这次请求要用的密钥。

    规则：
        1. ``credential``（或批处理的 ``batch.credential``）给了名字：走 :func:`resolve`
        2. 显式 ``"credential": null``：仅本地免认证端点，返回占位值 ``"EMPTY"``
        3. 只有旧的 ``api_key``：兼容返回它，并在 stderr 提示迁移
        4. 都没有：抛错，而不是静默用空串发请求

    Args:
        cfg: 模型配置条目
        batch: True 表示这次是原生批处理请求（优先 ``batch.credential``）
        model_key: 只用于错误信息
    """
    where = f"模型 {model_key!r} 的批处理" if (batch and model_key) else (
        f"模型 {model_key!r}" if model_key else "该模型"
    )
    ref = model_config.credential_ref(cfg, batch=batch)
    if isinstance(ref, str):
        return resolve(ref)

    legacy = _legacy_key(cfg, batch=batch)
    if legacy is not None:
        if ref is model_config.UNSET:
            model_config._warn_once(
                f"legacy-key:{model_key}",
                f"{where}仍在使用明文 api_key；建议运行 "
                "`python credentials_manage migrate --apply` 改由 Keyring 管理",
            )
        remember(legacy)
        return legacy

    if ref is None:
        if not model_config.is_anonymous_target(cfg):
            raise CredentialMissing(
                f"{where}写了 \"credential\": null，但 {cfg.get('base_url')!r} 不是本机端点；"
                "非本机端点必须配置凭据名"
            )
        return ANONYMOUS_KEY

    raise CredentialMissing(
        f"{where}没有可用的凭据配置；请在 model_config/models.json 里写 "
        f"\"credential\": \"<凭据名>\"，并用 `python credentials_manage set <凭据名>` 保存密钥"
    )
