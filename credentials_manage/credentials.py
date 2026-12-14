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
"""

from __future__ import annotations

import getpass
import json
import os
import platform
import re
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from collections.abc import Mapping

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

_INSECURE_MODULES = ("keyrings.alt", "keyring.backends.fail", "keyring.backends.null")
_INSECURE_CLASSES = frozenset({
    "FailKeyring", "NullKeyring", "PlaintextKeyring", "EncryptedKeyring",
    "UncryptedKeyring", "FileKeyring",
})
"""不是「安全系统凭据库」的后端。

只拒绝两类：keyrings.alt 的文件后端（把密钥写进用户目录的普通文件，与本次改造
目的相反），以及 Null/Fail 后端（什么都不保存）。``ChainerBackend`` 不在名单里：
它只是把某个平台上多个可用后端串起来（例如 Linux 桌面同时有 Secret Service 与
KWallet），本身仍然是系统凭据库，拒绝它会误伤正常的跨平台环境。
"""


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
# Keyring 后端
# --------------------------------------------------------------------------- #
_keyring_module = None
"""缓存的 keyring 模块（导入一次即可；导入失败时给出可读的错误）"""


def _keyring():
    global _keyring_module
    if _keyring_module is None:
        try:
            import keyring  # noqa: PLC0415 —— 延迟导入：只用环境变量时不加载系统后端
        except ImportError as exc:  # pragma: no cover —— 依赖缺失时给一句能看懂的错
            raise CredentialBackendError(
                "当前 Python 环境没有安装 keyring；请先执行 `uv add keyring`（或 `uv sync`）"
            ) from exc
        _keyring_module = keyring
    return _keyring_module


def _backend_identity(backend) -> tuple[str, str]:
    """(类名, 模块名)，用于判断后端是否安全、以及展示给用户。"""
    cls = type(backend)
    return cls.__name__, getattr(cls, "__module__", "")


def _is_chainer_backend(backend) -> bool:
    """按类名/模块名判断是不是 Keyring 的多后端串联器。"""
    name, module = _backend_identity(backend)
    return name == "ChainerBackend" or "chainer" in module.lower()


def _chained_backends(backend) -> list | None:
    """Chainer 后端的子后端列表。

    返回 ``None`` 表示「这是链式后端，但无法枚举子后端」，调用方必须按不安全
    处理；非链式后端返回空列表。

    ``keyring`` 25.x 把 ``backends`` 实现成返回列表的 ``classproperty``，而旧版
    本可能是方法。这里两种都支持；属性为 ``None`` 或枚举抛错时，链式后端不能
    假设自己是安全的——否则「SecretService + 明文文件后端」会被整体放行。
    """
    try:
        children = getattr(backend, "backends", None)
        if children is None:
            return None if _is_chainer_backend(backend) else []
        values = children() if callable(children) else children
        return list(values)
    except Exception:  # noqa: BLE001 —— 探测失败按「链不可信」处理
        return None


def is_secure_backend(backend) -> bool:
    """后端是否是真正的系统密钥库（含链式后端的逐个检查）。

    ``keyrings.alt`` 的明文/加密文件后端把密钥写进用户目录的普通文件，
    Null/Fail 后端干脆不保存；这些都不算「安全存储」，与本次改造的目的相反。
    链式后端只要有一个子后端不安全、或无法枚举子后端，就整体判为不安全。
    """
    name, module = _backend_identity(backend)
    if name in _INSECURE_CLASSES:
        return False
    lowered = module.lower()
    if any(token in lowered for token in _INSECURE_MODULES):
        return False
    children = _chained_backends(backend)
    if children is None:
        return False
    if children:
        return all(is_secure_backend(child) for child in children)
    # 空链没有任何存储能力；真正的 ChainerBackend 不能算「安全可用」。
    return not _is_chainer_backend(backend)


def _current_backend():
    """取得当前生效的 Keyring 后端；不可用或不安全时抛 CredentialBackendError。"""
    keyring = _keyring()
    try:
        backend = keyring.get_keyring()
    except Exception as exc:  # noqa: BLE001 —— 后端探测异常种类因平台而异
        raise CredentialBackendError(f"无法初始化系统凭据后端：{_short_error(exc)}") from exc
    if not is_secure_backend(backend):
        name, module = _backend_identity(backend)
        raise CredentialBackendError(
            f"当前 Keyring 后端 {module + '.' + name if module else name} 不是安全的系统凭据库"
            "（明文文件 / Null / Fail 后端）；请改用系统凭据管理器，"
            "或通过环境变量注入密钥（见 credentials.env_name）"
        )
    return backend


def _short_error(exc: BaseException, *secrets: str) -> str:
    """异常的一句话描述；只保留类型名与简短信息，并剔除可能被回显的密钥。

    后端异常（例如某些平台的 D-Bus 错误）会把调用参数带进消息里，而这时待写入的
    密钥还没进 ``known_secrets``，所以这里显式按值替换。
    """
    message = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    for secret in secrets:
        text = str(secret or "")
        if text:
            message = message.replace(text, "***")
    text = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    return text[:300]


def _backend_hint() -> str:
    """按平台给出「没有后端怎么办」的一行建议。"""
    system = platform.system()
    if system == "Windows":
        return "Windows 自带凭据管理器，通常无需配置；若报错请检查是否被组策略禁用"
    if system == "Darwin":
        return "macOS 使用钥匙串；首次读写可能弹出授权对话框，允许即可"
    if system == "Linux":
        return (
            "Linux 桌面需要 Secret Service（gnome-keyring / KWallet）；"
            "无桌面服务器或容器请改用环境变量 LOCATION_AUTO_ANNOTATION_LLM_KEY_<大写凭据名>"
        )
    return "请确认系统有可用的凭据后端，或改用环境变量 LOCATION_AUTO_ANNOTATION_LLM_KEY_<大写凭据名>"


_LOCK_TIMEOUT_SECONDS = 60.0
"""等待其他凭据写入操作的最长时间；不包含用户面对确认提示的时间。"""


@contextmanager
def credential_lock():
    """跨进程串行化本工具对 Keyring 的写操作。

    Keyring 没有事务接口，索引也只有「整串覆盖写」。两个 CLI 进程同时导入时，
    只靠写入前复检无法避免检查之后的竞态，因此写、删、旧命名空间搬迁和导出/
    导入的计划读取统一经过同一把文件锁。锁文件放在系统临时目录，按当前用户
    区分；锁内不等待用户输入。

    Raises:
        CredentialBackendError: 等待锁超时（通常是另一个导入正在运行）。
    """
    try:
        from filelock import FileLock, Timeout  # noqa: PLC0415 —— 仅写操作需要
    except ImportError as exc:  # pragma: no cover —— 依赖缺失时给一句能看懂的错
        raise CredentialBackendError(
            "缺少 filelock 依赖，无法安全串行化凭据写入；请执行 `uv sync` 或 "
            "`python -m pip install filelock`"
        ) from exc

    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 —— 极端环境下没有用户名也不能阻断主流程
        user = "default"
    user = re.sub(r"[^A-Za-z0-9_.-]", "_", user or "default")
    lock_path = Path(tempfile.gettempdir()) / (
        f"location_auto_annotation-credentials-{user}.lock"
    )
    try:
        with FileLock(str(lock_path), timeout=_LOCK_TIMEOUT_SECONDS):
            yield
    except Timeout as exc:
        raise CredentialBackendError(
            f"另一个凭据写入操作正在进行（等待超过 {int(_LOCK_TIMEOUT_SECONDS)} 秒）；"
            "请等它结束后重试"
        ) from exc
    except OSError as exc:
        raise CredentialBackendError(
            f"无法获取凭据写入锁 {lock_path}：{_short_error(exc)}"
        ) from exc


def _drop_compound_shadow(backend, service: str, username: str = SERVICE_USERNAME) -> None:
    """清掉 Windows WinVault 覆盖同名凭据时留下的 ``username@service`` 副本。

    ``WinVaultKeyring.set_password`` 在覆盖已有条目时，会先把旧值另存到复合
    服务名，再写新值。这个副本不会被 ``get_password`` 优先读到，但属于明文
    残留；成功覆盖、回滚恢复后都应尽量删除。其他后端没有这些私有接口，直接
    跳过。清理失败不阻断主流程（删除凭据时 keyring 会一并清理复合条目）。
    """
    compound_name = getattr(backend, "_compound_name", None)
    read_credential = getattr(backend, "_read_credential", None)
    delete_credential = getattr(backend, "_delete_password", None)
    if not (
        callable(compound_name)
        and callable(read_credential)
        and callable(delete_credential)
    ):
        return
    try:
        target = compound_name(username, service)
        if read_credential(target):
            delete_credential(target)
    except Exception:  # noqa: BLE001 —— 清理残留是尽力而为，不能拖挂主流程
        return


def _service(name: str) -> str:
    return SERVICE_PREFIX + validate_name(name)


_legacy_warned = False
"""旧命名空间的搬迁提示是否已经打印过（同一进程只提示一次，避免刷屏）"""


def _legacy_service(name: str) -> str:
    return LEGACY_SERVICE_PREFIX + validate_name(name)


def _warn_legacy_namespace_once() -> None:
    """旧命名空间的密钥被自动搬走时提示一次（写到 stderr，不进结果文件）。"""
    global _legacy_warned
    if _legacy_warned:
        return
    _legacy_warned = True
    print(
        f"提示：检测到旧命名空间 {LEGACY_SERVICE_PREFIX}* 下的凭据，已自动搬到 "
        f"{SERVICE_PREFIX}*；无需手动处理。",
        file=sys.stderr,
    )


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
    except Exception as exc:  # noqa: BLE001 —— keyring.errors 的具体类型随后端而异
        raise CredentialBackendError(
            f"读取凭据 {name!r} 失败：{_short_error(exc)}。{_backend_hint()}"
        ) from exc
    value = (value or "").strip()
    if value:
        return value
    return _adopt_legacy(backend, name)


def _adopt_legacy(backend, name: str) -> str | None:
    """把旧命名空间里的同名凭据搬到新命名空间；读不到返回 None。"""
    try:
        legacy = (backend.get_password(_legacy_service(name), SERVICE_USERNAME) or "").strip()
    except Exception:  # noqa: BLE001 —— 兼容路径不能把正常读取一起拖挂
        return None
    if not legacy:
        return None
    with credential_lock():
        _warn_legacy_namespace_once()
        try:
            backend.set_password(_service(name), SERVICE_USERNAME, legacy)
        except Exception:  # noqa: BLE001 —— 写不进去也仍用旧值，下次启动再试
            return legacy
        _update_index(add=[name])
        _update_legacy_index(remove=[name])
        # 搬完删掉旧的，避免两处副本长期并存、轮换时只改一处。
        try:
            backend.delete_password(_legacy_service(name), SERVICE_USERNAME)
        except Exception:  # noqa: BLE001 —— 部分后端不支持删除；留着也不影响正确性
            pass
        return legacy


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
    except Exception as exc:  # noqa: BLE001 —— keyring.errors 的具体类型随后端而异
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
    except Exception:  # noqa: BLE001 —— 读不到就按不存在处理，宁可少清一次残留
        had_existing = False
    try:
        backend.set_password(_service(name), SERVICE_USERNAME, text)
    except Exception as exc:  # noqa: BLE001
        raise CredentialBackendError(
            f"写入凭据 {name!r} 失败：{_short_error(exc, text)}。{_backend_hint()}"
        ) from exc
    # 写后回读：有的后端（尤其链式后端里只有只读后端时）会「成功返回但什么也没存」。
    # 不验证就报成功，会让用户以为密钥已经安全保存，等到跑批时才失败。
    try:
        stored = backend.get_password(_service(name), SERVICE_USERNAME)
    except Exception as exc:  # noqa: BLE001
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
    except Exception as exc:  # noqa: BLE001 —— 底层异常统一包装，避免带出原始参数
        raise CredentialBackendError(
            f"删除凭据 {name!r} 失败：{_short_error(exc)}。{_backend_hint()}"
        ) from exc
    _update_index(remove=[name])
    _update_legacy_index(remove=[name])
    return removed


def has_stored(name: str) -> bool:
    """Keyring 里是否已有该凭据（后端不可用时抛 CredentialBackendError）。"""
    return read_stored(name) is not None


# --------------------------------------------------------------------------- #
# 名字索引（Keyring 没有跨平台枚举接口）
# --------------------------------------------------------------------------- #
def _parse_index(raw) -> list[str]:
    """把索引原文解析成名字表；形状不对就当「没有索引」。"""
    try:
        names = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(names, list):
        # 索引被写过别的形状（null / 数字 / 对象）时按「没有索引」处理；
        # 索引只是辅助信息，不能让它把 list/check 整个搞崩。
        return []
    return sorted({item for item in names if isinstance(item, str)})


def _read_index() -> list[str]:
    """读取索引；任何失败都当成「没有索引」，不影响按名读写。

    同时并入旧命名空间的索引：改名前存下的凭据要能被 list/check 看到，
    否则用户会以为密钥丢了。
    """
    try:
        backend = _current_backend()
    except Exception:  # noqa: BLE001 —— 索引只是辅助信息，失败不能挡住主流程
        return []
    names: set[str] = set()
    for service in (INDEX_SERVICE, LEGACY_INDEX_SERVICE):
        try:
            raw = backend.get_password(service, INDEX_USERNAME)
        except Exception:  # noqa: BLE001
            continue
        names.update(_parse_index(raw))
    return sorted(names)


def _write_index(names: list[str]) -> None:
    """写回索引；失败静默（索引丢了只是 list 少显示几项）。"""
    try:
        backend = _current_backend()
        backend.set_password(INDEX_SERVICE, INDEX_USERNAME, json.dumps(sorted(set(names))))
    except Exception:  # noqa: BLE001
        return


def _update_index(*, add: list[str] | None = None, remove: list[str] | None = None) -> None:
    names = set(_read_index())
    if add:
        names.update(add)
    if remove:
        names.difference_update(remove)
    _write_index(sorted(names))


def _update_legacy_index(*, remove: list[str]) -> None:
    """从旧命名空间的索引里删掉已经搬走/已删除的名字（尽力而为）。

    不删的话 ``list`` 会把两个索引并起来，显示出一个已经不存在于任何命名空间的
    名字，用户看到「未配置」会以为是密钥丢了。
    """
    try:
        backend = _current_backend()
        raw = backend.get_password(LEGACY_INDEX_SERVICE, INDEX_USERNAME)
    except Exception:  # noqa: BLE001
        return
    names = set(_parse_index(raw))
    if not names:
        return
    names.difference_update(remove)
    try:
        backend.set_password(
            LEGACY_INDEX_SERVICE, INDEX_USERNAME, json.dumps(sorted(names))
        )
    except Exception:  # noqa: BLE001
        return


def _delete_if_present(backend, service: str, username: str = SERVICE_USERNAME) -> bool:
    """删除一个条目；本来就不存在时视为成功并返回 False。

    部分后端对「删除不存在的条目」会抛错，而回滚时旧值为 None 的条目正是这种
    情况，不能让「已经删掉了」反过来算成回滚失败。这里直接尝试删除，失败后再
    回读确认：预检读取本身失败时也要继续删，否则回滚会静默留下新写入的条目。
    删除返回成功也要回读，防止后端静默忽略删除。
    """
    try:
        backend.delete_password(service, username)
    except Exception as exc:  # noqa: BLE001 —— 不存在或后端差异都走回读确认
        try:
            remaining = backend.get_password(service, username)
        except Exception:  # noqa: BLE001 —— 无法确认是否已经删掉，按回滚失败处理
            raise exc
        if remaining:
            raise
        return False
    remaining = backend.get_password(service, username)
    if remaining:
        raise RuntimeError("backend reported success but credential is still present")
    return True


def _rollback_applied(
    backend,
    *,
    names: list[str],
    old_values: dict[str, str | None],
    raw_index: str | None,
    index_attempted: bool,
) -> list[str]:
    """尽力恢复已尝试写入的条目与索引，返回恢复失败的凭据名。"""
    failed: set[str] = set()
    for name in reversed(names):
        old = old_values.get(name)
        try:
            if old is None:
                _delete_if_present(backend, _service(name))
                remaining = backend.get_password(_service(name), SERVICE_USERNAME)
                if (remaining or "").strip():
                    failed.add(name)
            else:
                backend.set_password(_service(name), SERVICE_USERNAME, old)
                restored = backend.get_password(_service(name), SERVICE_USERNAME)
                if restored != old:
                    failed.add(name)
                else:
                    _drop_compound_shadow(backend, _service(name))
        except (Exception, KeyboardInterrupt):  # noqa: BLE001 —— 中断也要继续恢复其余条目
            failed.add(name)
    if index_attempted:
        try:
            if raw_index is None:
                _delete_if_present(backend, INDEX_SERVICE, INDEX_USERNAME)
                remaining_index = backend.get_password(INDEX_SERVICE, INDEX_USERNAME)
                if (remaining_index or "").strip():
                    failed.update(names)
            else:
                backend.set_password(INDEX_SERVICE, INDEX_USERNAME, raw_index)
                if backend.get_password(INDEX_SERVICE, INDEX_USERNAME) != raw_index:
                    failed.update(names)
        except (Exception, KeyboardInterrupt):  # noqa: BLE001
            # 索引恢复失败会影响本次所有名字在 list/check 里的可见性。
            failed.update(names)
    return sorted(failed)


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
    except Exception as exc:  # noqa: BLE001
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
            except Exception as exc:  # noqa: BLE001
                raise CredentialBackendError(
                    f"写入凭据 {name!r} 失败：{_short_error(exc, *secrets_to_hide)}。"
                    f"{_backend_hint()}"
                ) from exc
            try:
                stored = backend.get_password(_service(name), SERVICE_USERNAME)
            except Exception as exc:  # noqa: BLE001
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
        except Exception as exc:  # noqa: BLE001
            raise CredentialBackendError(
                f"更新凭据索引失败：{_short_error(exc, *secrets_to_hide)}。{_backend_hint()}"
            ) from exc
        if _parse_index(stored_index) != expected_index:
            raise CredentialBackendError(
                "凭据索引写入后回读结果不一致，系统凭据后端可能拒绝或未真正保存。"
                f"{_backend_hint()}"
            )
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 —— 包括 Ctrl-C，必须回滚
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
    except Exception as exc:  # noqa: BLE001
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


def backend_available() -> bool:
    """系统凭据后端是否可用且安全。"""
    return backend_info().available


def status(name: str, *, models: tuple[str, ...] = ()) -> CredentialStatus:
    """查询单个凭据的状态：环境变量是否已设置、Keyring 里是否已保存。"""
    name = validate_name(name)
    env_set = read_env(name) is not None
    try:
        stored = has_stored(name)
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
            model_config._warn_once(  # noqa: SLF001 —— 同一套提示口径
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
