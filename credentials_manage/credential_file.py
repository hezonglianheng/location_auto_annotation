# encoding: utf8

"""导出文件的 JSON 读写：只负责格式与安全落盘，不解析业务规则。

文件格式（版本 1）
------------------
::

    {
      "version": 1,
      "credentials": [
        {"name": "deepseek_main", "value": "sk-...", "source": "keyring"}
      ]
    }

UTF-8、缩进 2、末尾换行、``ensure_ascii=False``。``source`` 只是元数据
（``env`` / ``keyring``），导入时不决定写入哪里，读取时缺省为 ``file``。

安全策略
--------
导出文件含明文密钥，因此写入目标必须是**不存在**的普通文件，并且：

1. 拒绝 ``-``、已存在的路径、目录、符号链接、特殊文件、父目录不存在；
2. 拒绝写回模型配置文件（当前 ``models.json`` / ``api_keys.json`` 的位置）；
3. 在同目录创建随机临时文件，POSIX 立即 ``chmod 0600``；Windows 尽力用
   ``icacls`` 去掉继承并只授权当前用户 / SYSTEM / Administrators，失败会告警；
4. 写入后 ``flush`` + ``fsync``，再用 POSIX ``os.link`` / Windows ``os.rename``
   以**不覆盖**的方式原子发布。任何一步失败都会删除临时文件。

本模块的异常消息只含路径与条目序号/名称，**从不包含密钥值**；名称正则与密钥
长度等业务规则由 :mod:`credentials_manage.credentials` 的校验函数负责。
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path

from . import model_config

EXPORT_FORMAT_VERSION = 1
"""导出文件格式版本；读取时只接受这个整数。"""

MAX_EXPORT_BYTES = 1024 * 1024
"""导入文件的大小上限（1 MiB）。超过它的文件在解析前就拒绝。"""

_DEFAULT_SOURCE = "file"
"""条目缺少 ``source`` 时使用的来源标记。"""

_ALLOWED_SOURCES = frozenset({"env", "keyring", "file"})
"""``source`` 只是元数据；限制取值，避免导入时把任意文本（可能含密钥）打印出来。"""

_TOP_LEVEL_KEYS = frozenset({"version", "credentials"})
"""导出文件顶层允许出现的键。"""

_ENTRY_KEYS = frozenset({"name", "value", "source"})
"""每个凭据条目允许出现的键。"""


class CredentialFileError(ValueError):
    """格式、权限或文件 I/O 错误；消息不包含密钥值。"""


# --------------------------------------------------------------------------- #
# 路径与目标检查
# --------------------------------------------------------------------------- #
def _absolute_path(path: str | Path) -> Path:
    """把参数转成绝对路径（不解析目标本身的符号链接）。"""
    if isinstance(path, str) and path == "-":
        raise CredentialFileError("不能使用 '-' 作为导出文件；请提供实际的文件路径")
    try:
        candidate = Path(path)
    except TypeError as exc:
        raise CredentialFileError(
            f"导出文件路径必须是字符串或 Path，收到 {type(path).__name__}"
        ) from exc
    if str(candidate) == "-":
        raise CredentialFileError("不能使用 '-' 作为导出文件；请提供实际的文件路径")
    try:
        expanded = candidate.expanduser()
        return Path(os.path.abspath(os.fspath(expanded)))
    except (OSError, RuntimeError, ValueError) as exc:
        raise CredentialFileError(
            f"无法解析导出文件路径 {candidate}：{_os_detail(exc)}"
        ) from exc


def _canonical(path: Path) -> str:
    """用于比较路径的规范形式：解析符号链接并统一大小写（Windows）。"""
    try:
        return os.path.normcase(os.path.realpath(os.fspath(path)))
    except (OSError, ValueError) as exc:
        raise CredentialFileError(f"无法解析路径 {path}：{_os_detail(exc)}") from exc


def _reject_protected_target(target: Path) -> None:
    """拒绝把明文密钥写回模型配置的位置。"""
    protected = [
        ("当前模型配置文件", Path(model_config.model_config_path())),
        (
            f"模型配置目录中的 {model_config.MODEL_CONFIG_NAME}",
            Path(model_config.MODEL_CONFIG_DIR) / model_config.MODEL_CONFIG_NAME,
        ),
        (
            f"模型配置目录中的 {model_config.LEGACY_CONFIG_NAME}",
            Path(model_config.MODEL_CONFIG_DIR) / model_config.LEGACY_CONFIG_NAME,
        ),
    ]
    target_key = _canonical(target)
    for label, candidate in protected:
        if target_key == _canonical(candidate):
            raise CredentialFileError(
                f"拒绝写入 {target}：这是{label}的位置；明文密钥只能导出到其他文件"
            )


def _reject_existing_target(target: Path) -> None:
    """目标必须完全不存在；已存在的文件一律不覆盖。"""
    try:
        info = os.lstat(target)
    except (FileNotFoundError, NotADirectoryError):
        return
    except (OSError, ValueError) as exc:
        raise CredentialFileError(f"无法检查目标 {target}：{_os_detail(exc)}") from exc

    if stat.S_ISLNK(info.st_mode):
        raise CredentialFileError(f"拒绝写入 {target}：目标是符号链接")
    if stat.S_ISDIR(info.st_mode):
        raise CredentialFileError(f"拒绝写入 {target}：目标是目录")
    if stat.S_ISREG(info.st_mode):
        raise CredentialFileError(
            f"目标已存在：{target}；为安全起见不会覆盖已有文件"
        )
    raise CredentialFileError(
        f"拒绝写入 {target}：目标已存在且不是普通文件（可能是特殊文件）"
    )


def _check_parent_directory(target: Path) -> None:
    """父目录必须已经存在且是目录（不自动创建）。"""
    parent = target.parent
    try:
        info = os.stat(parent)
    except FileNotFoundError:
        raise CredentialFileError(
            f"目标父目录不存在：{parent}；请先创建目录"
        ) from None
    except NotADirectoryError:
        raise CredentialFileError(f"目标父目录不是目录：{parent}") from None
    except (OSError, ValueError) as exc:
        raise CredentialFileError(
            f"无法访问目标父目录 {parent}：{_os_detail(exc)}"
        ) from exc
    if not stat.S_ISDIR(info.st_mode):
        raise CredentialFileError(f"目标父目录不是目录：{parent}")


def _check_read_target(target: Path) -> None:
    """读取前检查目标：普通文件、非符号链接、大小不超限。"""
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        raise CredentialFileError(f"找不到导出文件 {target}（文件不存在）") from None
    except (OSError, ValueError) as exc:
        raise CredentialFileError(f"无法访问导出文件 {target}：{_os_detail(exc)}") from exc

    if stat.S_ISLNK(info.st_mode):
        raise CredentialFileError(f"拒绝读取 {target}：目标是符号链接")
    if stat.S_ISDIR(info.st_mode):
        raise CredentialFileError(f"拒绝读取 {target}：目标是目录")
    if not stat.S_ISREG(info.st_mode):
        raise CredentialFileError(
            f"拒绝读取 {target}：目标不是普通文件（可能是特殊文件）"
        )
    if info.st_size > MAX_EXPORT_BYTES:
        raise CredentialFileError(
            f"导出文件过大：{target}（上限 {MAX_EXPORT_BYTES} 字节）"
        )


def _os_detail(exc: BaseException) -> str:
    """OSError 的安全描述：不拼接可能包含任意内容的 ``str(exc)``。"""
    strerror = getattr(exc, "strerror", None)
    if strerror:
        return str(strerror)
    errno = getattr(exc, "errno", None)
    if errno is not None:
        return f"错误码 {errno}"
    return type(exc).__name__


# --------------------------------------------------------------------------- #
# 临时文件权限
# --------------------------------------------------------------------------- #
def _harden_temp_file(path: Path) -> bool:
    """创建后立即收紧临时文件权限；返回是否确认权限已收紧。"""
    if sys.platform == "win32":
        return _harden_windows_acl(path)
    os.chmod(path, 0o600)
    return True


def _harden_windows_acl(path: Path) -> bool:
    """尽力移除继承 ACL，只授权当前用户、SYSTEM、Administrators。

    返回是否确认执行成功。不同 Windows 安装、网络盘与 FAT32 上的 ACL 支持差异
    很大，``icacls`` 也可能不存在；失败不阻断导出，但调用方必须把「权限未确认」
    告警到 stderr，不能静默。
    """
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if not user:
        return False
    domain = os.environ.get("USERDOMAIN", "")
    account = user if "\\" in user or not domain else f"{domain}\\{user}"
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    trusted = Path(system_root) / "System32" / "icacls.exe"
    if not trusted.is_file():
        return False
    executable = str(trusted)
    command = [
        executable,
        str(path),
        "/inheritance:r",
        "/grant:r",
        f"{account}:F",
        "SYSTEM:F",
        "Administrators:F",
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001 —— 权限收紧是纵深防御，不阻断导出
        return False
    return result.returncode == 0


# --------------------------------------------------------------------------- #
# 序列化与校验
# --------------------------------------------------------------------------- #
def _build_payload(entries: Iterable[tuple[str, str, str]]) -> dict:
    """把 (name, value, source) 序列整理成待写出的 JSON 对象。"""
    if isinstance(entries, (str, bytes, bytearray)):
        raise CredentialFileError("entries 必须是 (name, value, source) 的条目序列")
    try:
        iterator = iter(entries)
    except TypeError as exc:
        raise CredentialFileError("entries 必须是 (name, value, source) 的条目序列") from exc

    items: list[dict] = []
    seen: set[str] = set()
    for index, entry in enumerate(iterator, 1):
        if (
            isinstance(entry, (str, bytes, bytearray))
            or not isinstance(entry, (tuple, list))
            or len(entry) != 3
        ):
            raise CredentialFileError(
                f"第 {index} 个条目必须是 (name, value, source) 三元组"
            )
        name, value, source = entry
        if not isinstance(name, str) or not name:
            raise CredentialFileError(f"第 {index} 个条目的 name 必须是非空字符串")
        if not isinstance(value, str) or not value:
            raise CredentialFileError(f"第 {index} 个条目的 value 必须是非空字符串")
        if not isinstance(source, str) or source not in _ALLOWED_SOURCES:
            raise CredentialFileError(
                f"第 {index} 个条目的 source 只能是 "
                f"{'、'.join(sorted(_ALLOWED_SOURCES))}"
            )
        if name in seen:
            raise CredentialFileError(f"第 {index} 个条目的名称重复")
        seen.add(name)
        items.append({"name": name, "value": value, "source": source})

    if not items:
        raise CredentialFileError("没有可导出的条目")
    return {"version": EXPORT_FORMAT_VERSION, "credentials": items}


def _render_payload(payload: dict) -> bytes:
    """渲染成 UTF-8 字节串；编码失败时只报告异常类型，不回显内容。"""
    try:
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        return text.encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise CredentialFileError(
            f"导出内容无法编码为 UTF-8 JSON：{type(exc).__name__}"
        ) from exc


def _no_duplicate_keys(pairs):
    """``json`` 解码钩子：任意层级的重复键都直接报错（不回显键名）。"""
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise CredentialFileError(
                "导出文件里有重复的键；JSON 对象不允许重复键"
            )
        result[key] = value
    return result


def _validate_payload(data, target: Path) -> list[dict]:
    """严格校验顶层与每个条目，返回只含公开字段的条目列表。"""
    if not isinstance(data, dict):
        raise CredentialFileError(f"导出文件 {target} 的顶层必须是对象")

    unknown = sorted(set(data) - _TOP_LEVEL_KEYS)
    if unknown:
        raise CredentialFileError(
            f"导出文件 {target} 的顶层包含未知字段；只允许 version 和 credentials"
        )
    if "version" not in data:
        raise CredentialFileError(f"导出文件 {target} 缺少 version 字段")
    version = data["version"]
    if type(version) is not int or version != EXPORT_FORMAT_VERSION:
        raise CredentialFileError(
            f"导出文件 {target} 的 version 必须是整数 {EXPORT_FORMAT_VERSION}，"
            f"收到 {type(version).__name__}"
        )
    if "credentials" not in data:
        raise CredentialFileError(f"导出文件 {target} 缺少 credentials 字段")
    raw_entries = data["credentials"]
    if not isinstance(raw_entries, list):
        raise CredentialFileError(
            f"导出文件 {target} 的 credentials 必须是列表，"
            f"收到 {type(raw_entries).__name__}"
        )
    if not raw_entries:
        raise CredentialFileError(f"导出文件 {target} 的 credentials 不能为空列表")

    entries: list[dict] = []
    seen: dict[str, int] = {}
    for index, item in enumerate(raw_entries, 1):
        entries.append(_validate_entry(item, index, target, seen))
    return entries


def _validate_entry(item, index: int, target: Path, seen: dict[str, int]) -> dict:
    """校验单个条目；``index`` 从 1 开始，用于错误消息。"""
    where = f"第 {index} 个条目"
    if not isinstance(item, dict):
        raise CredentialFileError(
            f"导出文件 {target} 的{where}必须是对象，收到 {type(item).__name__}"
        )

    unknown = sorted(set(item) - _ENTRY_KEYS)
    if unknown:
        raise CredentialFileError(
            f"导出文件 {target} 的{where}包含未知字段；"
            "只允许 name、value、source"
        )
    if "name" not in item:
        raise CredentialFileError(f"导出文件 {target} 的{where}缺少 name 字段")
    name = item["name"]
    if not isinstance(name, str) or not name:
        raise CredentialFileError(
            f"导出文件 {target} 的{where}的 name 必须是非空字符串"
        )
    if "value" not in item:
        raise CredentialFileError(f"导出文件 {target} 的{where}缺少 value 字段")
    value = item["value"]
    if not isinstance(value, str) or not value:
        # 不把 value 放进消息：即使是类型错误，也可能有人把密钥放进了非字符串结构。
        raise CredentialFileError(
            f"导出文件 {target} 的{where}的 value 必须是非空字符串，"
            f"收到 {type(value).__name__}"
        )
    source = item.get("source", _DEFAULT_SOURCE)
    if not isinstance(source, str):
        raise CredentialFileError(
            f"导出文件 {target} 的{where}的 source 必须是字符串，"
            f"收到 {type(source).__name__}"
        )
    if source not in _ALLOWED_SOURCES:
        raise CredentialFileError(
            f"导出文件 {target} 的{where}的 source 只能是 "
            f"{'、'.join(sorted(_ALLOWED_SOURCES))}，收到未知值"
        )
    if name in seen:
        raise CredentialFileError(
            f"导出文件 {target} 的{where}的名称与第 {seen[name]} 个条目重复"
        )
    seen[name] = index
    return {"name": name, "value": value, "source": source}


# --------------------------------------------------------------------------- #
# 写入与发布
# --------------------------------------------------------------------------- #
def _publish_no_overwrite(temp_name: str, target: Path) -> None:
    """把已写好的临时文件发布到目标，且**绝不覆盖**已存在的目标。

    POSIX 用 ``os.link``：创建硬链接是原子的，目标已存在时直接 ``FileExistsError``；
    Windows 用 ``os.rename``：目标已存在时同样失败。两者都不需要先创建占位文件，
    因此不存在「占位与 replace 之间被别人替换」的窗口。
    """
    if sys.platform == "win32":
        os.rename(temp_name, target)
    else:
        os.link(temp_name, target)


def _publish(target: Path, data: bytes) -> Path:
    """临时文件 + 不覆盖发布；失败时清理临时文件。"""
    temp_name: str | None = None
    temp_fd: int | None = None
    try:
        temp_fd, temp_name = tempfile.mkstemp(
            dir=str(target.parent),
            prefix=f"{target.name}.",
            suffix=".tmp",
        )
        if not _harden_temp_file(Path(temp_name)):
            print(
                "警告：无法确认导出文件的 Windows 权限已收紧；"
                "请把它保存在仅本人可访问的目录，并尽快导入后删除",
                file=sys.stderr,
            )

        handle = os.fdopen(temp_fd, "wb")
        temp_fd = None
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())

        try:
            _publish_no_overwrite(temp_name, target)
        except FileExistsError as exc:
            raise CredentialFileError(
                f"目标已存在：{target}；为安全起见不会覆盖已有文件"
            ) from exc
        except OSError as exc:
            raise CredentialFileError(
                f"无法安全写入目标文件 {target}：{_os_detail(exc)}"
            ) from exc

        if sys.platform == "win32":
            # os.rename 已经把临时名称移走。
            temp_name = None
        else:
            # os.link 成功后目标已独立存在；临时名称只是残留，删除它。
            try:
                os.unlink(temp_name)
            except OSError:
                pass  # 留给 finally 重试并在仍失败时告警
            else:
                temp_name = None
        return target
    except CredentialFileError:
        raise
    except OSError as exc:
        raise CredentialFileError(
            f"无法写入导出文件 {target}：{_os_detail(exc)}"
        ) from exc
    finally:
        if temp_fd is not None:
            try:
                os.close(temp_fd)
            except OSError:
                pass
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                print(
                    f"警告：临时文件可能残留：{temp_name}；请手动删除",
                    file=sys.stderr,
                )


def write_export(path: str | Path, entries: Iterable[tuple[str, str, str]]) -> Path:
    """把 ``(name, value, source)`` 条目安全写入新的 JSON 文件。

    Args:
        path: 目标文件；必须不存在，且不能是 ``-``、目录、符号链接、特殊文件或
            模型配置文件。
        entries: 条目序列，顺序原样保留。名称与密钥的业务校验由调用方完成。

    Returns:
        Path: 目标文件的绝对路径。

    Raises:
        CredentialFileError: 路径不安全、目标已存在、权限不足、序列化或写入失败。
    """
    target = _absolute_path(path)
    _reject_protected_target(target)
    _reject_existing_target(target)
    _check_parent_directory(target)
    data = _render_payload(_build_payload(entries))
    if len(data) > MAX_EXPORT_BYTES:
        raise CredentialFileError(
            f"导出内容过大（{len(data)} 字节，上限 {MAX_EXPORT_BYTES}）；"
            "请拆分或减少条目，否则生成的备份无法被导入"
        )
    return _publish(target, data)


def read_export(path: str | Path) -> list[dict]:
    """读取并严格校验导出文件。

    Args:
        path: 导出文件；必须是普通文件（不能是 ``-``、目录或符号链接），
            且不超过 1 MiB。

    Returns:
        list[dict]: ``[{"name": ..., "value": ..., "source": ...}]``，顺序与文件
        一致；``value`` 不做 strip，``source`` 缺省为 ``"file"``。

    Raises:
        CredentialFileError: 文件不可读、不是 UTF-8/合法 JSON、结构不符合版本 1。
    """
    target = _absolute_path(path)
    _check_read_target(target)

    try:
        with open(target, "rb") as handle:
            raw = handle.read(MAX_EXPORT_BYTES + 1)
    except OSError as exc:
        raise CredentialFileError(f"无法读取导出文件 {target}：{_os_detail(exc)}") from exc
    if len(raw) > MAX_EXPORT_BYTES:
        raise CredentialFileError(
            f"导出文件过大：{target}（上限 {MAX_EXPORT_BYTES} 字节）"
        )

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CredentialFileError(f"导出文件 {target} 不是 UTF-8 编码的文本") from exc

    try:
        data = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except CredentialFileError:
        raise
    except json.JSONDecodeError as exc:
        raise CredentialFileError(
            f"导出文件 {target} 不是合法 JSON：第 {exc.lineno} 行第 {exc.colno} 列："
            f"{exc.msg}"
        ) from exc
    except (ValueError, RecursionError) as exc:
        # 超长整数（Python 3.11 的 int 字符串转换限制）或过深嵌套会从 json 模块
        # 抛出这两个异常；它们仍是「文件格式错误」，不能落到通用异常退出码 4。
        raise CredentialFileError(
            f"导出文件 {target} 不是合法 JSON（{type(exc).__name__}）"
        ) from exc
    return _validate_payload(data, target)
