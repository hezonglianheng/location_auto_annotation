# encoding: utf8

"""凭据名、环境变量与公开状态模型。

这里是凭据管理的领域基础：规范常量、异常类型、名称/密钥值校验、环境变量读写、
运行期已知密钥记忆（供脱敏兜底）、对外状态数据类以及配置引用视图。
不导入 ``keyring``，也不接触系统凭据后端。
"""

from __future__ import annotations

import os
import re
import sys
import threading

from . import model_config

SERVICE_PREFIX = "location_auto_annotation/llm/"
"""每个凭据一个服务名，避免各平台对「一个服务多个用户名」的实现差异"""

SERVICE_USERNAME = "api_key"
"""服务名里的用户名固定为这个值（凭据名已经在服务名里）"""

INDEX_SERVICE = "location_auto_annotation/credentials"
"""只存「已保存过哪些凭据名」的索引项服务名"""

LEGACY_SERVICE_PREFIX = "direction-verb-extraction/llm/"
"""改名前的服务名前缀（只读兼容，见 _adopt_legacy）"""

LEGACY_INDEX_SERVICE = "direction-verb-extraction/credentials"
"""改名前的索引项服务名（只读兼容）"""

INDEX_USERNAME = "__index__"
"""索引项的用户名；与普通凭据的服务名不同，不会撞名"""

ENV_PREFIX = "LOCATION_AUTO_ANNOTATION_LLM_KEY_"
"""环境变量前缀：``LOCATION_AUTO_ANNOTATION_LLM_KEY_`` + 大写凭据名"""

LEGACY_ENV_PREFIXES = ("SPACE_LLM_KEY_",)
"""改名前的环境变量前缀（只读兼容）。

旧前缀仍会被读取一次，并在 stderr 提示迁移到新名字；不自动改写用户的环境变量
（那需要动 shell 配置，程序不该替用户做）。写侧只用 ``ENV_PREFIX``。
"""

ANONYMOUS_KEY = "EMPTY"
"""免认证端点传给 SDK 的占位值。

OpenAI 兼容客户端要求 ``api_key`` 非空，本地 vLLM 等服务并不校验它；
沿用 extract/llm_screen/local_model_service.py 里既有写法，避免各处自造占位串。
"""

_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_MAX_SECRET_LENGTH = 4096
"""单条密钥的长度上限（Windows 凭据管理器的单条容量远小于此，仅作防呆）"""


class CredentialError(RuntimeError):
    """凭据相关错误的基类。信息里只含凭据名与修复建议，永远不含密钥本身。"""


class CredentialMissing(CredentialError):
    """该凭据既没有环境变量也没有保存到 Keyring。"""


class CredentialBackendError(CredentialError):
    """系统凭据后端不可用（未安装、被锁定、无桌面环境、后端不安全等）。"""


class CredentialConflict(CredentialError):
    """预检之后凭据状态被其他进程改变，不能按原计划覆盖。"""


class CredentialRollbackError(CredentialBackendError):
    """批量写入失败后回滚也失败；消息只含受影响的凭据名。"""


class CredentialInvalid(CredentialError, ValueError):
    """凭据名或密钥值不合法。"""


# --------------------------------------------------------------------------- #
# 名字与环境变量
# --------------------------------------------------------------------------- #
def validate_name(name: str) -> str:
    """校验并返回规范化的凭据名。

    只允许小写字母/数字/下划线，是为了让环境变量名在不同平台上都能稳定推导：
    Windows 的环境变量大小写不敏感，混入大写或连字符会让 ``LOCATION_AUTO_ANNOTATION_LLM_KEY_*``
    与配置里的名字对不上。
    """
    text = str(name or "").strip()
    if not _NAME_PATTERN.match(text):
        raise CredentialInvalid(
            f"凭据名不合法（长度 {len(text)}）；只允许小写字母开头，由小写字母、数字、"
            "下划线组成，长度 1-64（例如 deepseek_main）"
        )
    return text


def validate_secret(value: str, *, name: str = "") -> str:
    """校验并返回规范化的密钥值（去掉首尾空白）。

    写侧（:func:`set_credential` / :func:`apply_credentials`）统一走这里，
    避免两套校验规则漂移。错误信息里只带凭据名，**绝不回显密钥值本身**。
    """
    text = str(value or "").strip()
    label = f"凭据 {name!r} 的" if name else "密钥"
    if not text:
        raise CredentialInvalid(f"{label}值为空")
    if "\n" in text or "\r" in text:
        raise CredentialInvalid(f"{label}值里不能有换行")
    if len(text) > _MAX_SECRET_LENGTH:
        raise CredentialInvalid(
            f"{label}值过长（{len(text)} 字节），超过 {_MAX_SECRET_LENGTH}"
        )
    return text


def env_name(name: str) -> str:
    """该凭据对应的环境变量名（规范名字，写侧只用这个）。"""
    return ENV_PREFIX + validate_name(name).upper()


def legacy_env_names(name: str) -> tuple[str, ...]:
    """改名前的环境变量名（只读兼容用）。"""
    suffix = validate_name(name).upper()
    return tuple(prefix + suffix for prefix in LEGACY_ENV_PREFIXES)


def is_credential_env_var(key: str) -> bool:
    """这个环境变量名是否属于本程序的凭据（含旧前缀）。

    启动本地模型服务时要把它从子进程环境里剔掉：服务脚本及其 reaper 不需要、
    也不该拿到 API 密钥。
    """
    upper = str(key).upper()
    return upper.startswith(ENV_PREFIX) or any(
        upper.startswith(prefix) for prefix in LEGACY_ENV_PREFIXES
    )


_env_warned: set[str] = set()
"""已经提示过「旧环境变量名仍在使用」的凭据名（同一进程每个名字只提示一次）"""


def read_env(name: str) -> str | None:
    """读取环境变量里的密钥；未设置或为空时返回 None。

    规范名字优先；读不到时再看旧前缀（``SPACE_LLM_KEY_*``）。旧名字命中会提示
    一次改名命令：环境变量是用户自己的 shell 配置，程序只能提示，不能替他改。
    """
    name = validate_name(name)
    value = (os.environ.get(env_name(name)) or "").strip()
    if value:
        return value
    for legacy in legacy_env_names(name):
        legacy_value = (os.environ.get(legacy) or "").strip()
        if not legacy_value:
            continue
        if name not in _env_warned:
            _env_warned.add(name)
            print(
                f"提示：凭据 {name!r} 仍在使用旧环境变量名 {legacy}；"
                f"请改成 {env_name(name)}（旧名字只作兼容读取）",
                file=sys.stderr,
            )
        return legacy_value
    return None


# --------------------------------------------------------------------------- #
# 状态与后端信息
# --------------------------------------------------------------------------- #
class CredentialStatus:
    """一个凭据的公开状态（**不含密钥**）。"""

    __slots__ = ("name", "env_set", "stored", "source", "models", "backend_error")

    def __init__(
        self,
        name: str,
        *,
        env_set: bool,
        stored: bool | None,
        source: str,
        models: tuple[str, ...] = (),
        backend_error: str = "",
    ) -> None:
        self.name = name
        self.env_set = env_set
        self.stored = stored
        self.source = source
        self.models = models
        self.backend_error = backend_error

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "env_set": self.env_set,
            "stored": self.stored,
            "source": self.source,
            "models": list(self.models),
            "backend_error": self.backend_error,
        }

    def __repr__(self) -> str:  # pragma: no cover —— 仅调试用
        return f"CredentialStatus({self.as_dict()!r})"


class BackendInfo:
    """当前系统凭据后端的能力描述（**不含密钥**）。"""

    __slots__ = ("platform", "backend", "module", "available", "secure", "error", "hint")

    def __init__(
        self,
        *,
        platform_name: str,
        backend: str,
        module: str,
        available: bool,
        secure: bool,
        error: str = "",
        hint: str = "",
    ) -> None:
        self.platform = platform_name
        self.backend = backend
        self.module = module
        self.available = available
        self.secure = secure
        self.error = error
        self.hint = hint

    def as_dict(self) -> dict:
        return {
            "platform": self.platform,
            "backend": self.backend,
            "module": self.module,
            "available": self.available,
            "secure": self.secure,
            "error": self.error,
            "hint": self.hint,
        }

    def __repr__(self) -> str:  # pragma: no cover —— 仅调试用
        return f"BackendInfo({self.as_dict()!r})"


def backend_available() -> bool:
    """系统凭据后端是否可用且安全。"""
    from . import credentials as _credentials

    return _credentials.backend_info().available


def status(name: str, *, models: tuple[str, ...] = ()) -> CredentialStatus:
    """查询单个凭据的状态：环境变量是否已设置、Keyring 里是否已保存。"""
    from . import credentials as _credentials

    name = validate_name(name)
    env_set = read_env(name) is not None
    try:
        stored = _credentials.has_stored(name)
        error = ""
    except CredentialBackendError as exc:
        stored = None
        error = str(exc)
    if env_set:
        source = "env"
    elif stored:
        source = "keyring"
    elif stored is None:
        source = "unavailable"
    else:
        source = "none"
    return CredentialStatus(
        name, env_set=env_set, stored=stored, source=source, models=models, backend_error=error
    )


# --------------------------------------------------------------------------- #
# 运行期已知密钥（供脱敏兜底）
# --------------------------------------------------------------------------- #
_secrets: set[str] = set()
_secrets_lock = threading.Lock()


def remember(*values: str | None) -> None:
    """记住运行期解析过的密钥，供日志/结果脱敏兜底。只在内存里，不落盘。"""
    with _secrets_lock:
        for value in values:
            text = str(value or "")
            if len(text) >= 4:
                _secrets.add(text)


def known_secrets() -> tuple[str, ...]:
    """本进程内解析过的密钥（给 sync_cache.redact_text 兜底用）。"""
    with _secrets_lock:
        return tuple(_secrets)


def forget_secrets() -> None:
    """清空运行期记忆的密钥（测试用；正常业务流程不需要调用）。"""
    with _secrets_lock:
        _secrets.clear()


# --------------------------------------------------------------------------- #
# 配置引用视图
# --------------------------------------------------------------------------- #
def config_references(models: dict[str, dict]) -> dict[str, list[str]]:
    """配置里每个凭据名被哪些模型引用（给 list/check 用，不含密钥）。"""
    refs: dict[str, list[str]] = {}
    for model_key, cfg in (models or {}).items():
        if not isinstance(cfg, dict):
            continue
        ref = model_config.credential_ref(cfg)
        if isinstance(ref, str):
            refs.setdefault(ref, []).append(model_key)
        batch_ref = model_config.credential_ref(cfg, batch=True)
        if isinstance(batch_ref, str) and batch_ref != ref:
            refs.setdefault(batch_ref, []).append(f"{model_key}(batch)")
    return refs
