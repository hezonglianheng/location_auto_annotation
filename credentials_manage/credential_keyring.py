# encoding: utf8

"""系统 Keyring 后端探测、跨进程写锁、命名空间索引与事务回滚辅助。

本模块只负责「系统凭据库这一层」的底层机制：后端安全判定、锁、服务名/旧命名
空间索引、单条删除确认与批量写入的回滚。面向调用方的 CRUD 与解析入口保留在
:mod:`credentials_manage.credentials` 中，并通过延迟引用读取该模块的 ``_keyring``，
以便测试或调用方替换后端时仍然生效。
"""

from __future__ import annotations

import getpass
import json
import platform
import re
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .credential_names import (
    INDEX_SERVICE,
    INDEX_USERNAME,
    LEGACY_INDEX_SERVICE,
    LEGACY_SERVICE_PREFIX,
    SERVICE_PREFIX,
    SERVICE_USERNAME,
    CredentialBackendError,
    validate_name,
)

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


# --------------------------------------------------------------------------- #
# Keyring 后端
# --------------------------------------------------------------------------- #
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
    except Exception:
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
    from . import credentials as _credentials

    keyring = _credentials._keyring()
    try:
        backend = keyring.get_keyring()
    except Exception as exc:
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
        from filelock import FileLock, Timeout
    except ImportError as exc:  # pragma: no cover —— 依赖缺失时给一句能看懂的错
        raise CredentialBackendError(
            "缺少 filelock 依赖，无法安全串行化凭据写入；请执行 `uv sync` 或 "
            "`python -m pip install filelock`"
        ) from exc

    try:
        user = getpass.getuser()
    except Exception:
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


# --------------------------------------------------------------------------- #
# 服务名、旧命名空间与索引
# --------------------------------------------------------------------------- #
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
    except Exception:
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


def _adopt_legacy(backend, name: str) -> str | None:
    """把旧命名空间里的同名凭据搬到新命名空间；读不到返回 None。"""
    try:
        legacy = (backend.get_password(_legacy_service(name), SERVICE_USERNAME) or "").strip()
    except Exception:
        return None
    if not legacy:
        return None
    with credential_lock():
        _warn_legacy_namespace_once()
        try:
            backend.set_password(_service(name), SERVICE_USERNAME, legacy)
        except Exception:
            return legacy
        _update_index(add=[name])
        _update_legacy_index(remove=[name])
        # 搬完删掉旧的，避免两处副本长期并存、轮换时只改一处。
        try:
            backend.delete_password(_legacy_service(name), SERVICE_USERNAME)
        except Exception:
            pass
        return legacy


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
    except Exception:
        return []
    names: set[str] = set()
    for service in (INDEX_SERVICE, LEGACY_INDEX_SERVICE):
        try:
            raw = backend.get_password(service, INDEX_USERNAME)
        except Exception:
            continue
        names.update(_parse_index(raw))
    return sorted(names)


def _write_index(names: list[str]) -> None:
    """写回索引；失败静默（索引丢了只是 list 少显示几项）。"""
    try:
        backend = _current_backend()
        backend.set_password(INDEX_SERVICE, INDEX_USERNAME, json.dumps(sorted(set(names))))
    except Exception:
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
    except Exception:
        return
    names = set(_parse_index(raw))
    if not names:
        return
    names.difference_update(remove)
    try:
        backend.set_password(
            LEGACY_INDEX_SERVICE, INDEX_USERNAME, json.dumps(sorted(names))
        )
    except Exception:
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
    except Exception as exc:
        try:
            remaining = backend.get_password(service, username)
        except Exception:
            raise exc from None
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
        except (Exception, KeyboardInterrupt):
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
        except (Exception, KeyboardInterrupt):
            # 索引恢复失败会影响本次所有名字在 list/check 里的可见性。
            failed.update(names)
    return sorted(failed)
