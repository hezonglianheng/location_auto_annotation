"""OMW 词网资源准备：下载、离线导入、来源清单与就绪校验。

设计要点（对应 2026 年 Open Multilingual Wordnet / Cygnet 调研结论）：

- **版本固定**：语言与词网的对应关系只来自 ``language_check.LANGUAGE_PROFILES``，全部写成
  ``omw-cmn:2.0`` / ``omw-en:2.0`` 这类带版本号的 spec，不使用 ``latest``；
  跨语言索引固定为 ``config.WORDNET_CILI_RESOURCE``（``cili:1.0``）。
- **只依赖 wn 客户端**：``wn.download`` 会把原始归档缓存到 ``<data_dir>/downloads/``
  再导入 ``<data_dir>/wn.db``。缓存归档既是离线重放的输入，也是各子词网 LICENSE
  的载体，脚本不额外解压或改写它们。
- **可离线**：有外网的机器下载完 ``downloads/`` 后整目录拷到无外网服务器，
  用 ``import_archives()`` / ``--archive`` 导入即可，不需要再次联网；清单会为每个
  spec 记录**实际导入的归档路径与 SHA-256**（与官方候选 URL 分开记录）。
- **不引入 Cygnet / NLTK**：Cygnet 是另一套 SQLite schema（需要重写查询层），
  NLTK 只到 OMW 1.4；本仓库语义链路依赖 ``wn.Wordnet`` 的 ILI 与上位关系 API。
- **状态查询无副作用**：``status_of()`` 不建库、不创建 ``downloads/``，因此
  ``--check-only`` 在只读或空目录上不会改变现场。
- **断点续传**：``wn`` 只做「完整缓存复用 + 失败重下」，没有字节级续传；
  这里只对可恢复的网络错误做有限次退避重试，不假装支持 Range 续传。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from utils.settings import config
from utils.corpus import language_check
MANIFEST_NAME = "resources.json"
"""来源清单文件名，位于词网数据目录根部。"""

LOCK_NAME = ".wn-download.lock"
"""与 Stanza/spaCy 下载共用的跨进程锁文件名。"""

DATABASE_NAME = "wn.db"
"""wn 客户端在本目录生成的 SQLite 数据库文件名。"""

_CILI_MIN_ENTRIES = 100_000
"""判定 ``cili:1.0`` 已完整导入的最低 active ILI 数。

CILI 1.0 有 11.7 万条左右；只导入零散几条（或只有词网自带的 PRESUPPOSED 记录）
时不能声称固定发行版已就位，因此用数量下限做完整性校验，而不是「有一条就算」。
"""

_TRANSIENT_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_TRANSIENT_NAMES = frozenset(
    {
        "RequestError",
        "ConnectError",
        "ReadError",
        "WriteError",
        "TimeoutException",
        "ConnectTimeout",
        "ReadTimeout",
        "PoolTimeout",
        "URLError",
        "IncompleteRead",
        "RemoteDisconnected",
        "ConnectionResetError",
        "ConnectionAbortedError",
    }
)

_SMOKE_LEMMAS: dict[str, tuple[str, ...]] = {
    "cmn": ("学校",),
    "eng": ("school",),
    "jpn": ("犬",),
}
"""各语言的就绪冒烟词：必须是词网里有义项、且能上溯到根概念的实义名词。

只用来说明「下载到的数据真的能跑通 ILI + 上位链」，不参与语料筛选。
"""


class WordNetResourceError(RuntimeError):
    """词网资源缺失、导入失败或数据库不可用；属于工程故障，必须中止。"""


@dataclass(frozen=True)
class ResourceStatus:
    """一个词网/索引资源的就绪状态。"""

    spec: str
    type: str
    ready: bool
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "spec": self.spec,
            "type": self.type,
            "ready": self.ready,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ImportedArchive:
    """一次离线导入：归档本体 + 它实际带进来的 spec。"""

    path: Path
    sha256: str
    specs: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path.as_posix(),
            "sha256": self.sha256,
            "specs": list(self.specs),
        }


# ----------------------------------------------------------------------
# 计划与目录
# ----------------------------------------------------------------------


def resolve_data_dir(value: str | Path | None = None) -> Path:
    """确定词网数据目录：显式参数 > ``WN_DATA_DIR`` > 项目默认。"""
    raw = value or os.environ.get("WN_DATA_DIR") or config.WORDNET_DATA_DIR
    return Path(raw).expanduser().resolve()


def build_plan(
    profile: language_check.LanguageProfile, *, include_ili: bool = True
) -> tuple[str, ...]:
    """按语言生成资源计划：目标语言词网 + 英文锚定词网 + CILI。"""
    specs: list[str] = [profile.wn_lexicon, profile.wn_expand]
    if include_ili:
        specs.append(config.WORDNET_CILI_RESOURCE)
    return tuple(dict.fromkeys(spec for spec in specs if spec))


def bundle_spec(profile: language_check.LanguageProfile) -> str:
    """整包下载的 OMW spec（如 ``omw:2.0``），版本取自语言词网 spec。"""
    version = profile.wn_lexicon.partition(":")[2] or "2.0"
    return f"omw:{version}"


def smoke_lemmas(iso3: str) -> tuple[str, ...]:
    """该语言的冒烟词；未登记的语言返回空元组（跳过冒烟检查）。"""
    return _SMOKE_LEMMAS.get(iso3, ())


# ----------------------------------------------------------------------
# wn 客户端与状态查询
# ----------------------------------------------------------------------


def import_wn() -> Any:
    """导入 wn 客户端；缺失时转成资源错误，而不是裸 ImportError。"""
    try:
        import wn
    except Exception as exc:
        raise WordNetResourceError(
            f"无法导入 wn（Open Multilingual Wordnet 客户端）：{exc!r}\n"
            "请先安装依赖：pip install -U 'wn>=1.1,<2'"
        ) from exc
    return wn


def configure(wn_module: Any, data_dir: str | Path, *, create: bool = True) -> Path:
    """在访问数据库前统一设置 wn 数据目录。

    ``create=False`` 用于只检查场景：目录不存在时也不创建。
    """
    directory = Path(data_dir).expanduser().resolve()
    try:
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        wn_module.config.data_directory = directory
    except Exception as exc:
        raise WordNetResourceError(
            f"无法设置词网数据目录 {directory}：{exc!r}"
        ) from exc
    return directory


def database_path(wn_module: Any) -> Path | None:
    """当前数据目录下的 ``wn.db`` 路径；老版本没有该属性时返回 None。"""
    path = getattr(getattr(wn_module, "config", None), "database_path", None)
    return Path(path) if path else None


def project_info(wn_module: Any, spec: str) -> dict[str, Any]:
    """读取 wn 项目索引中的资源信息（会解析下载缓存路径）。

    注意：真实 ``wn`` 在解析缓存时会创建 ``downloads/``，只应在写入场景调用；
    状态查询请用无副作用的 :func:`project_type`。
    """
    try:
        info = wn_module.config.get_project_info(spec)
    except Exception:  # noqa: BLE001 —— 老版本/桩模块没有该接口属正常情况
        return {}
    return dict(info) if isinstance(info, dict) else {}


def project_type(wn_module: Any, spec: str) -> str:
    """资源类型：``wordnet`` 或 ``ili``（只读索引，不触碰数据库与缓存目录）。"""
    project_id = spec.partition(":")[0]
    index = getattr(getattr(wn_module, "config", None), "index", None)
    if isinstance(index, dict):
        project = index.get(project_id)
        if isinstance(project, dict):
            value = project.get("type")
            value = getattr(value, "value", value)
            if isinstance(value, str) and value:
                return value
    return "ili" if project_id == "cili" else "wordnet"


def is_bundle(spec: str) -> bool:
    """是否为 OMW 整包发行版（如 ``omw:2.0``）。

    整包不是单个 lexicon，``wn.lexicons(lexicon="omw:2.0")`` 永远是空；
    它只是分发方式，成员是否齐全由调用方的资源计划单独校验。
    """
    return spec.partition(":")[0] == "omw"


def _database_ready(wn_module: Any) -> bool:
    """数据库文件是否已存在；不存在时不应触发 wn 建库的副作用。"""
    path = database_path(wn_module)
    return path is None or path.is_file()


def _sqlite_lexicon_rows(wn_module: Any) -> int | None:
    """只读查询库里 ``lexicons`` 表的行数；无库返回 None，坏库抛资源错误。"""
    path = database_path(wn_module)
    if path is None or not path.is_file():
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        row = conn.execute("SELECT count(*) FROM lexicons").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error as exc:
        raise WordNetResourceError(
            f"词网数据库 {path} 不可用（可能损坏）：{exc}"
        ) from exc
    finally:
        if conn is not None:
            conn.close()


def _assert_database_healthy(wn_module: Any, spec: str) -> None:
    """空结果可能是「库损坏/与 wn 版本不兼容」而不是「未安装」。

    ``wn.lexicons()`` 会吞掉 ``wn.Error`` 返回空列表，所以这里先确认数据库里到底
    有没有词网：库里有记录但当前 wn 一个都读不到，说明 schema 不兼容，必须报错。
    """
    rows = _sqlite_lexicon_rows(wn_module)
    if not rows:
        return
    try:
        visible = wn_module.lexicons()
    except Exception as exc:
        raise WordNetResourceError(
            f"词网数据库 {database_path(wn_module)} 读取失败：{exc!r}"
        ) from exc
    if not visible:
        raise WordNetResourceError(
            f"词网数据库 {database_path(wn_module)} 里有 {rows} 个词网，但当前 wn 读取不到："
            "数据库结构与已安装的 wn 版本不兼容，请升级/降级 wn 或重建数据目录。"
        )


def status_of(wn_module: Any, spec: str) -> ResourceStatus:
    """查询单个资源是否就绪；不建库、不写文件，数据库故障抛资源错误。"""
    kind = project_type(wn_module, spec)

    if is_bundle(spec):
        # 整包本身不可校验，只报告数据库里已导入多少词网，供人工判断。
        if not _database_ready(wn_module):
            return ResourceStatus(spec, kind, False, "未初始化数据库")
        installed = wn_module.lexicons()
        if installed:
            return ResourceStatus(
                spec, kind, True, f"已导入 {len(installed)} 个词网（整包分发）"
            )
        return ResourceStatus(spec, kind, False, "整包未下载")

    if kind == "ili":
        if not _database_ready(wn_module):
            return ResourceStatus(spec, kind, False, "未初始化数据库")
        try:
            active = wn_module.ili.get_all(status="active")
        except Exception as exc:
            raise WordNetResourceError(
                f"读取 ILI（{spec}）失败，词网数据库可能损坏：{exc!r}"
            ) from exc
        if len(active) < _CILI_MIN_ENTRIES:
            if active:
                return ResourceStatus(
                    spec,
                    kind,
                    False,
                    f"只有 {len(active)} 个 active ILI，未达到 cili:1.0 完整性下限"
                    f"（{_CILI_MIN_ENTRIES}）",
                )
            return ResourceStatus(
                spec, kind, False, "未导入 ILI 文件（仅有词网预设的 ILI）"
            )
        # 数量够了还要确认没有「词网引用但 ILI 文件缺失」的条目：完整导入 CILI 后，
        # 已安装词网引用的 ILI 应全部为 active，PRESUPPOSED 为 0。
        try:
            presupposed = wn_module.ili.get_all(status="presupposed")
        except Exception as exc:
            raise WordNetResourceError(
                f"读取 ILI 状态（{spec}）失败，词网数据库可能损坏：{exc!r}"
            ) from exc
        if presupposed:
            return ResourceStatus(
                spec,
                kind,
                False,
                f"{len(presupposed)} 个词网引用的 ILI 仍未收录，CILI 数据不完整",
            )
        return ResourceStatus(spec, kind, True, f"已激活 {len(active)} 个 ILI")

    if not _database_ready(wn_module):
        return ResourceStatus(spec, kind, False, "未初始化数据库")
    try:
        lexicons = wn_module.lexicons(lexicon=spec)
    except Exception as exc:
        raise WordNetResourceError(
            f"读取词网数据库（{spec}）失败，可能已损坏：{exc!r}"
        ) from exc
    if not lexicons:
        # wn.lexicons() 会吞掉 wn.Error 后返回空，先排除损坏/不兼容再判缺包。
        _assert_database_healthy(wn_module, spec)
        return ResourceStatus(spec, kind, False, "未安装")
    lexicon = lexicons[0]
    label = str(getattr(lexicon, "label", "") or "")
    language = str(getattr(lexicon, "language", "") or "")
    detail = " ".join(part for part in (label, f"({language})" if language else "") if part)
    return ResourceStatus(spec, kind, True, detail.strip())


# ----------------------------------------------------------------------
# 下载与导入
# ----------------------------------------------------------------------


def _exception_chain(exc: BaseException) -> Iterable[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _is_transient(exc: BaseException) -> bool:
    """是否属于值得重试的网络类错误；404、坏包、配置错误一律不重试。"""
    for item in _exception_chain(exc):
        response = getattr(item, "response", None)
        code = getattr(response, "status_code", None)
        if isinstance(code, int) and code in _TRANSIENT_STATUS:
            return True
        if type(item).__name__ in _TRANSIENT_NAMES:
            return True
        if isinstance(item, (TimeoutError, ConnectionError)):
            return True
    return False


def _download_one(
    wn_module: Any,
    spec: str,
    *,
    retries: int,
    log: Callable[[str], None],
    sleeper: Callable[[float], None],
) -> Path | None:
    attempts = max(0, int(retries)) + 1
    for attempt in range(1, attempts + 1):
        try:
            path = wn_module.download(spec)
        except Exception as exc:
            if attempt >= attempts or not _is_transient(exc):
                raise WordNetResourceError(
                    f"下载词网 {spec!r} 失败：{type(exc).__name__}: {exc}\n"
                    "离线环境请把已下载的归档放到本机后用 --archive 导入，"
                    "或用 WN_DATA_DIR 指向已有数据目录。"
                ) from exc
            delay = min(2 ** (attempt - 1), 8)
            log(f"[重试] {spec} 第 {attempt} 次失败（{type(exc).__name__}），{delay}s 后重试")
            sleeper(float(delay))
        else:
            log(f"[缓存] {spec} <- {path}")
            return Path(path) if path else None
    return None  # pragma: no cover —— 循环必在 return/raise 中结束


def _acquire_lock(directory: Path):
    from syntax_backend.model_downloads import _file_lock

    return _file_lock(directory / LOCK_NAME)


def ensure(
    specs: Sequence[str],
    data_dir: str | Path | None = None,
    *,
    offline: bool = False,
    allow_download: bool = True,
    retries: int = 2,
    log: Callable[[str], None] | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    wn_module: Any | None = None,
) -> list[ResourceStatus]:
    """确保给定资源已安装；返回最终状态列表。

    ``offline`` 或 ``allow_download=False`` 时绝不联网，缺资源直接抛
    ``WordNetResourceError``。跨进程锁保证多 worker 同时准备时每包只导入一次。
    整包（``omw:2.0``）请用 :func:`ensure_bundle`。
    """
    wn = wn_module or import_wn()
    directory = configure(wn, resolve_data_dir(data_dir))
    emit = log or (lambda _message: None)
    wanted = tuple(dict.fromkeys(spec for spec in specs if spec))
    if not wanted:
        return []
    bundles = [spec for spec in wanted if is_bundle(spec)]
    if bundles:
        raise WordNetResourceError(
            f"整包 {bundles[0]!r} 不能作为单个资源校验；请用 --bundle / ensure_bundle()。"
        )

    # 锁外快速检查：数据库尚未初始化时不要先触发建库，避免与另一进程的初始化竞态。
    # 另一进程可能正在初始化（半个库），因此锁外失败要落到锁内复核，而不是直接报错。
    if _database_ready(wn):
        try:
            statuses = [status_of(wn, spec) for spec in wanted]
        except WordNetResourceError:
            statuses = []
        else:
            if all(item.ready for item in statuses):
                return statuses

    with _acquire_lock(directory):
        statuses = [status_of(wn, spec) for spec in wanted]
        missing = [item.spec for item in statuses if not item.ready]
        if missing and (offline or not allow_download):
            raise _missing_error(missing, directory, offline=offline)
        for spec in missing:
            emit(f"[下载] {spec} ...")
            _download_one(wn, spec, retries=retries, log=emit, sleeper=sleeper)
            if not status_of(wn, spec).ready:
                raise WordNetResourceError(
                    f"词网 {spec!r} 下载后仍不可用，请检查数据目录 {directory}"
                )
            # 重新下载的内容不再是当初那份导入归档，别让旧来源继续冒充。
            _drop_source_locked(directory, spec)
        statuses = [status_of(wn, spec) for spec in wanted]
    return statuses


def ensure_bundle(
    spec: str,
    data_dir: str | Path | None = None,
    *,
    offline: bool = False,
    allow_download: bool = True,
    retries: int = 2,
    log: Callable[[str], None] | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    wn_module: Any | None = None,
) -> tuple[ResourceStatus, ImportedArchive | None]:
    """准备 OMW 整包（``omw:2.0``）：把归档取回并导入，返回状态与来源记录。

    整包的成员清单只有归档本身知道，无法可靠地当作「单个资源」判就绪；
    成员是否够用由调用方的资源计划（目标语言 + 锚定词网）单独校验。
    缓存的整包每次都重放一遍（``wn.add`` 会跳过已导入成员），这样才能把用户
    明确要求的整包成员真正补齐，而不是看到库里「有一些词网」就跳过。
    ``offline`` 且整包未缓存时返回未就绪状态而不是报错——离线场景通常是用
    ``--archive`` 导入成员，不需要整包归档。
    """
    if not is_bundle(spec):
        raise WordNetResourceError(f"{spec!r} 不是整包 spec（形如 omw:2.0）")
    wn = wn_module or import_wn()
    directory = configure(wn, resolve_data_dir(data_dir))
    emit = log or (lambda _message: None)
    info = project_info(wn, spec)
    cache = info.get("cache")
    cached = bool(cache) and Path(cache).is_file()

    if not cached and (offline or not allow_download):
        installed = wn.lexicons() if _database_ready(wn) else []
        return (
            ResourceStatus(
                spec,
                "wordnet",
                False,
                f"整包归档未缓存；当前已导入 {len(installed)} 个词网",
            ),
            None,
        )

    # 差分必须和导入在同一把锁内完成：否则另一进程期间装的词网会被整包冒认。
    with _acquire_lock(directory):
        before = _installed_specs(wn) if _database_ready(wn) else set()
        if not cached:
            emit(f"[下载] {spec} ...")
            _download_one(wn, spec, retries=retries, log=emit, sleeper=sleeper)
            info = project_info(wn, spec)
            cache = info.get("cache")
            if not cache or not Path(cache).is_file():
                raise WordNetResourceError(f"整包 {spec!r} 下载后仍找不到缓存归档")
        else:
            try:
                wn.add(str(cache))
            except Exception as exc:
                raise WordNetResourceError(
                    f"重新导入整包缓存失败 {cache}：{type(exc).__name__}: {exc}\n"
                    "可删除该缓存归档后重新下载。"
                ) from exc
        path = Path(cache)
        installed = wn.lexicons()
        record = ImportedArchive(
            path=path,
            sha256=_sha256(path),
            specs=tuple(sorted(_installed_specs(wn) - before)),
        )
        _record_archive_locked(directory, record)

    return (
        ResourceStatus(
            spec, "wordnet", bool(installed), f"整包已导入 {len(installed)} 个词网"
        ),
        record,
    )


def import_archives(
    archives: Sequence[str | Path],
    data_dir: str | Path | None = None,
    *,
    log: Callable[[str], None] | None = None,
    wn_module: Any | None = None,
) -> list[ImportedArchive]:
    """离线导入本地归档（``.tar.xz`` / ``.xml`` / ``cili.tsv.xz``）。

    返回每个归档的实际路径、SHA-256，以及它**新带进来**的 spec，供来源清单留痕；
    ``wn.add`` 对已导入的 lexicon 会自动跳过，因此重复执行是安全的。
    """
    # 先校验归档路径，避免失败时留下空的数据目录。
    paths = [Path(item).expanduser().resolve() for item in archives]
    for path in paths:
        if not path.is_file():
            raise WordNetResourceError(f"找不到词网归档：{path}")

    wn = wn_module or import_wn()
    directory = configure(wn, resolve_data_dir(data_dir))
    emit = log or (lambda _message: None)
    imported: list[ImportedArchive] = []

    with _acquire_lock(directory):
        for path in paths:
            before = _installed_specs(wn)
            ili_before = _ili_complete(wn)
            emit(f"[导入] {path.name} -> {directory}")
            try:
                wn.add(str(path))
            except Exception as exc:
                raise WordNetResourceError(
                    f"导入词网归档失败 {path}：{type(exc).__name__}: {exc}"
                ) from exc
            specs = _installed_specs(wn) - before
            # 只有把 ILI 带到达标状态的那份归档才认领 cili:1.0；残缺包不认领。
            if _ili_complete(wn) and not ili_before:
                specs.add(config.WORDNET_CILI_RESOURCE)
            record = ImportedArchive(
                path=path, sha256=_sha256(path), specs=tuple(sorted(specs))
            )
            # 立刻落盘：即使本轮后面因缺资源/探针失败，来源也不会丢。
            _record_archive_locked(directory, record)
            imported.append(record)
    return imported


def _installed_specs(wn_module: Any) -> set[str]:
    try:
        lexicons = wn_module.lexicons()
    except Exception:  # noqa: BLE001 —— 仅用于差分，失败按空集处理
        return set()
    return {f"{item.id}:{item.version}" for item in lexicons}


def _ili_complete(wn_module: Any) -> bool:
    """ILI 数据是否达到 ``cili:1.0`` 的完整性标准（与 ``status_of`` 同一口径）。

    只有真正达到完整性的那次导入才配认领 ``cili:1.0``，否则「先导入残缺包、
    再导入正式包」会把来源永远记在残缺包上。
    """
    if not _database_ready(wn_module):
        return False
    try:
        if len(wn_module.ili.get_all(status="active")) < _CILI_MIN_ENTRIES:
            return False
        return not wn_module.ili.get_all(status="presupposed")
    except Exception:  # noqa: BLE001 —— 仅用于差分，失败按未完成处理
        return False


def _missing_error(
    missing: Sequence[str], directory: Path, *, offline: bool
) -> WordNetResourceError:
    reason = "离线模式" if offline else "禁止下载"
    specs = "、".join(missing)
    return WordNetResourceError(
        f"{reason}下缺少词网资源：{specs}（数据目录 {directory}）\n"
        "请联网运行 python -m utils.download.download_wn_models 下载，"
        "或用 --archive 导入已下载的归档后重试。"
    )


# ----------------------------------------------------------------------
# 来源清单
# ----------------------------------------------------------------------


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def manifest_path(data_dir: str | Path | None = None) -> Path:
    return resolve_data_dir(data_dir) / MANIFEST_NAME


def read_manifest(data_dir: str | Path | None = None) -> dict[str, Any]:
    """读取来源清单；不存在或损坏时返回空字典（不阻断下载）。"""
    path = manifest_path(data_dir)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


_MANIFEST_NOTES = (
    "各子词网的许可协议随原始归档分发，见 downloads/ 中的 .tar.xz/.xz；"
    "版本固定，不使用 latest。import_source 记录实际导入的本地归档，"
    "urls 只是该发行版的官方候选地址。"
)


def _path_key(value: Any) -> str:
    """归档路径的稳定比较键（统一成正斜杠，兼容 Windows 反斜杠）。"""
    return str(value or "").replace("\\", "/")


def _merge_archive_records(
    existing: Sequence[dict[str, Any]],
    new_records: Sequence[ImportedArchive | dict[str, Any]],
) -> list[dict[str, Any]]:
    """按「路径 + 内容哈希」合并导入记录（顺序保持首次导入先后）。

    同一份归档（同路径同哈希）重复导入时合并成员并保留第一次的 ``imported_at``；
    同路径但内容变了视为另一份凭据，绝不覆盖旧记录。
    「哪个归档是某 spec 的来源」不靠这个顺序判断，而是 ``resources.json`` 里
    单独的 ``sources`` 映射（只有真正新增了该 spec 的那次导入才会更新）。
    """
    merged: list[dict[str, Any]] = []
    for item in existing:
        record = dict(item)
        record["path"] = _path_key(record.get("path"))
        duplicate = next(
            (
                old
                for old in merged
                if (old["path"], old.get("sha256"))
                == (record["path"], record.get("sha256"))
            ),
            None,
        )
        if duplicate is None:
            merged.append(record)
        else:
            duplicate["specs"] = list(
                dict.fromkeys([*(duplicate.get("specs") or []), *(record.get("specs") or [])])
            )

    for new in new_records:
        data = new.as_dict() if isinstance(new, ImportedArchive) else dict(new)
        data["path"] = _path_key(data.get("path"))
        current = next(
            (
                old
                for old in merged
                if (old["path"], old.get("sha256"))
                == (data["path"], data.get("sha256"))
            ),
            None,
        )
        if current is None:
            data.setdefault("imported_at", _now())
            merged.append(data)
            continue
        current["specs"] = list(
            dict.fromkeys([*(current.get("specs") or []), *(data.get("specs") or [])])
        )
        current.setdefault("imported_at", _now())
    return merged


def _source_map(previous: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """读取「spec → 实际来源」映射；旧清单没有该字段时返回空字典。"""
    raw = previous.get("sources")
    if not isinstance(raw, dict):
        return {}
    return {
        str(spec): dict(value)
        for spec, value in raw.items()
        if isinstance(value, dict) and value.get("path")
    }


def _merge_sources(
    sources: dict[str, dict[str, Any]],
    records: Sequence[ImportedArchive],
) -> dict[str, dict[str, Any]]:
    """只有本次真的新增了某个 spec 的归档，才覆盖该 spec 的来源。"""
    merged = dict(sources)
    for record in records:
        for spec in record.specs or ():
            merged[spec] = {"path": record.path.as_posix(), "sha256": record.sha256}
    return merged


def _manifest_entry(
    wn_module: Any,
    status: ResourceStatus,
    previous: dict[str, Any] | None,
    sources: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """把单个资源状态转成清单条目，补上候选 URL、缓存路径与哈希。"""
    entry: dict[str, Any] = status.as_dict()
    info = project_info(wn_module, status.spec)
    if info:
        entry["label"] = info.get("label")
        entry["language"] = info.get("language")
        entry["license"] = info.get("license")
        entry["urls"] = list(info.get("resource_urls") or [])
        cache = info.get("cache")
        if cache and Path(cache).is_file():
            entry["cache"] = str(Path(cache).resolve())
            entry["sha256"] = _sha256(Path(cache))
    source = sources.get(status.spec)
    if source is not None:
        entry["import_source"] = {
            "path": source.get("path"),
            "sha256": source.get("sha256"),
        }
    elif (previous or {}).get("import_source"):
        # 兼容旧清单：没有 archives 历史时沿用条目里已有的来源。
        entry["import_source"] = previous["import_source"]
    # 首次记录时间：已有清单条目沿用旧值，避免每次运行都改写。
    entry["added_at"] = (previous or {}).get("added_at") or _now()
    return entry


def _previous_archives(previous: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in previous.get("archives") or []:
        if isinstance(item, dict) and item.get("path"):
            result.append(dict(item))
        elif isinstance(item, str):
            # 兼容旧格式（纯路径列表）。
            result.append({"path": item, "sha256": None, "specs": []})
    return result


def _write_payload(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _record_archive_locked(directory: Path, record: ImportedArchive) -> Path:
    """落盘一次导入凭据；调用方必须已持有资源锁（``_file_lock`` 不可重入）。"""
    path = directory / MANIFEST_NAME
    payload = read_manifest(directory)
    payload["archives"] = _merge_archive_records(
        _previous_archives(payload), [record]
    )
    payload["sources"] = _merge_sources(_source_map(payload), [record])
    payload.setdefault("resources", [])
    payload.setdefault("generated_at", _now())
    payload.setdefault("notes", _MANIFEST_NOTES)
    _write_payload(path, payload)
    return path


def _drop_source_locked(directory: Path, spec: str) -> None:
    """下载取代了旧的归档来源时，删掉该 spec 的 ``sources`` 记录。

    否则「整包装过中文 → ``wn.remove`` → 重新下载中文」会继续声称中文来自旧整包。
    调用方必须已持有资源锁。
    """
    payload = read_manifest(directory)
    sources = _source_map(payload)
    if spec not in sources:
        return
    sources.pop(spec)
    payload["sources"] = sources
    _write_payload(directory / MANIFEST_NAME, payload)


def write_manifest(
    data_dir: str | Path,
    statuses: Sequence[ResourceStatus],
    *,
    wn_module: Any | None = None,
    imported: Sequence[ImportedArchive] = (),
) -> Path:
    """原子写入 ``resources.json``（读旧值—合并—替换全程持锁）。

    清单描述的是数据目录的整体状况，而不只是本轮计划：本轮之外的既有条目会
    重新查询数据库，仍就绪的继续保留（例如先下中文、后下日语时，中文不会被抹掉）。
    ``import_source`` 来自导入历史，因此「先失败、后重跑」也能追溯到最初那份归档。
    """
    wn = wn_module or import_wn()
    directory = Path(data_dir).expanduser().resolve()

    with _acquire_lock(directory):
        path = directory / MANIFEST_NAME
        previous = read_manifest(directory)
        previous_entries = {
            item.get("spec"): item
            for item in previous.get("resources", [])
            if isinstance(item, dict) and item.get("spec")
        }
        archive_entries = _merge_archive_records(
            _previous_archives(previous), imported
        )
        sources = _merge_sources(_source_map(previous), imported)
        # 旧清单没有 sources 时不从 archive 顺序猜来源：_manifest_entry 会优先沿用
        # 条目里已有的 import_source，猜错比留空更糟。

        entries: list[dict[str, Any]] = [
            _manifest_entry(wn, status, previous_entries.get(status.spec), sources)
            for status in statuses
        ]
        covered = {status.spec for status in statuses}
        for spec in sorted(set(previous_entries) - covered):
            try:
                status = status_of(wn, spec)
            except WordNetResourceError:
                continue
            if status.ready:
                entries.append(
                    _manifest_entry(wn, status, previous_entries[spec], sources)
                )

        payload = {
            "generated_at": _now(),
            "wn_version": getattr(wn, "__version__", None),
            "data_directory": str(directory),
            "resources": entries,
            "archives": archive_entries,
            "sources": sources,
            "notes": _MANIFEST_NOTES,
        }
        _write_payload(path, payload)
    return path


__all__ = [
    "DATABASE_NAME",
    "LOCK_NAME",
    "MANIFEST_NAME",
    "ImportedArchive",
    "ResourceStatus",
    "WordNetResourceError",
    "build_plan",
    "bundle_spec",
    "configure",
    "database_path",
    "ensure",
    "ensure_bundle",
    "import_archives",
    "import_wn",
    "is_bundle",
    "manifest_path",
    "project_info",
    "project_type",
    "read_manifest",
    "resolve_data_dir",
    "smoke_lemmas",
    "status_of",
    "write_manifest",
]
