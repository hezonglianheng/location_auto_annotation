"""spaCy / Stanza 模型下载的共享实现。

两个根目录下载脚本和 ``extract`` 的首次加载都复用本模块：

- spaCy：把官方模型 wheel 中的**模型数据目录**解压到 ``spacy_models/<模型名>/``，
  因此不需要把模型安装成 Python 包，也不会改写当前虚拟环境；
- Stanza：直接复用 ``stanza.download`` 的幂等检查，缺什么补什么。

导入本模块不会加载 spacy / stanza；只有真正需要下载时才延迟导入。
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import tempfile
import threading
import time
import urllib.request
import zipfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

STANZA_PROCESSORS = ("tokenize", "pos", "lemma", "depparse")
"""与 ``extract`` 新链路一致的 Stanza processor，避免下载整语言默认包。"""

_SPACY_WHEEL_SUFFIX = "-py3-none-any.whl"
_DOWNLOAD_TIMEOUT = 120
_DOWNLOAD_ATTEMPTS = 3
_PROCESS_LOCK = threading.RLock()


def default_spacy_model_dir() -> Path:
    from utils.settings import config
    return Path(config.SPACY_MODEL_DIR).expanduser()


def default_stanza_model_dir() -> Path:
    from utils.settings import config
    return Path(config.STANZA_MODEL_DIR).expanduser()


# ----------------------------------------------------------------------
# 通用下载/发布工具
# ----------------------------------------------------------------------


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """跨进程锁；进程内再加一把可重入锁。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _PROCESS_LOCK, open(path, "a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            # LK_LOCK 只重试 10 秒；大模型下载可能持续数分钟，改为轮询等待。
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.5)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _publish_dir(source: Path, target: Path) -> None:
    """把已完整写入的目录发布到 target；同名目录存在时先备份再替换。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if target.exists():
        backup = target.with_name(f".{target.name}.bak-{os.getpid()}")
        if backup.is_dir():
            shutil.rmtree(backup)
        elif backup.exists():
            backup.unlink()
        os.replace(target, backup)
    try:
        shutil.move(str(source), str(target))
    except BaseException:
        if backup is not None and backup.exists() and not target.exists():
            os.replace(backup, target)
        raise
    else:
        if backup is not None:
            if backup.is_dir():
                shutil.rmtree(backup, ignore_errors=True)
            elif backup.exists():
                backup.unlink()


def _download_file(url: str, destination: Path) -> None:
    print(f"[下载] {url}")
    last_error: Exception | None = None
    for attempt in range(1, _DOWNLOAD_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(
                url, timeout=_DOWNLOAD_TIMEOUT
            ) as response, open(destination, "wb") as out:
                shutil.copyfileobj(response, out)
            return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            destination.unlink(missing_ok=True)
            if attempt < _DOWNLOAD_ATTEMPTS:
                print(f"[下载] 第 {attempt} 次失败，重试：{exc}")
    raise RuntimeError(f"下载失败（已尝试 {_DOWNLOAD_ATTEMPTS} 次）：{last_error}") from last_error


# ----------------------------------------------------------------------
# spaCy
# ----------------------------------------------------------------------


def _is_spacy_model_dir(path: Path) -> bool:
    return (path / "config.cfg").is_file() and (path / "meta.json").is_file()


def _installed_spacy_model_dir(model_name: str) -> Path | None:
    """已安装为 Python 包时，定位包内的实际模型数据目录。"""
    try:
        import importlib.util

        spec = importlib.util.find_spec(model_name)
    except Exception:  # noqa: BLE001
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    package_dir = Path(next(iter(spec.submodule_search_locations)))
    if _is_spacy_model_dir(package_dir):
        return package_dir
    try:
        children = list(package_dir.iterdir())
    except OSError:
        return None
    for child in children:
        if child.is_dir() and _is_spacy_model_dir(child):
            return child
    return None


def _spacy_minor_version() -> str:
    from spacy.about import __version__
    from spacy.util import get_minor_version, is_prerelease_version

    if is_prerelease_version(__version__):
        return __version__
    return get_minor_version(__version__)


def _resolve_spacy_version(model_name: str) -> str:
    import spacy.about

    print(f"[spaCy] 查询 {model_name!r} 与 spaCy 兼容的模型版本")
    last_error: Exception | None = None
    table = None
    for attempt in range(1, _DOWNLOAD_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(
                spacy.about.__compatibility__, timeout=_DOWNLOAD_TIMEOUT
            ) as response:
                table = json.load(response)
            break
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt < _DOWNLOAD_ATTEMPTS:
                print(f"[spaCy] 兼容表请求第 {attempt} 次失败，重试：{exc}")
    if table is None:
        raise RuntimeError(f"获取 spaCy 兼容表失败：{last_error}") from last_error
    minor = _spacy_minor_version()
    compatible = table.get("spacy", {}).get(minor)
    if compatible is None:
        raise RuntimeError(f"spaCy {minor} 没有可用的模型兼容表")
    if model_name not in compatible:
        raise RuntimeError(
            f"没有与 spaCy {minor} 兼容的模型 {model_name!r}；"
            "请检查模型名，或用 --version/--wheel 显式指定"
        )
    return str(compatible[model_name][0])


def _extract_spacy_wheel(wheel_path: Path, model_name: str, staging: Path) -> None:
    """把 wheel 内层 ``<model>/<model>-<version>/`` 数据目录解到 staging。"""
    with zipfile.ZipFile(wheel_path) as archive:
        members = archive.infolist()
        configs = []
        for member in members:
            parts = PurePosixPath(member.filename).parts
            if (
                len(parts) == 3
                and parts[0] == model_name
                and parts[2] == "config.cfg"
            ):
                configs.append(parts[1])
        if not configs:
            raise RuntimeError(
                f"模型 wheel {wheel_path.name!r} 中找不到 {model_name}/<版本>/config.cfg"
            )
        prefix = f"{model_name}/{configs[0]}/"
        extracted = 0
        for member in members:
            if member.is_dir() or not member.filename.startswith(prefix):
                continue
            relative = PurePosixPath(member.filename[len(prefix) :])
            if relative.is_absolute() or ".." in relative.parts:
                raise RuntimeError(f"模型 wheel 含有不安全路径：{member.filename!r}")
            destination = staging.joinpath(*relative.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, open(destination, "wb") as out:
                shutil.copyfileobj(source, out)
            extracted += 1
        if extracted == 0:
            raise RuntimeError(f"模型 wheel {wheel_path.name!r} 中没有可提取的数据文件")


def _check_spacy_requirements(model_dir: Path, model_name: str) -> None:
    """按模型 meta.json 的 requirements 检查运行依赖，避免下载后才在加载时报错。"""
    meta_path = model_dir / "meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    missing: list[str] = []
    for requirement in meta.get("requirements") or []:
        name = str(requirement).split(";", 1)[0].strip()
        for separator in ("==", ">=", "<=", "!=", "~=", ">", "<", "["):
            name = name.split(separator, 1)[0]
        name = name.strip()
        if not name:
            continue
        module = name.replace("-", "_")
        try:
            import importlib.util

            found = importlib.util.find_spec(module) is not None
        except Exception:  # noqa: BLE001
            found = False
        if not found:
            missing.append(name)
    if missing:
        raise RuntimeError(
            f"spaCy 模型 {model_name!r} 需要额外依赖：{', '.join(sorted(set(missing)))}；"
            "请先在项目环境中执行 `uv sync --locked`（或安装对应包）后重试"
        )


def _validate_spacy_model(model_dir: Path, expected_language: str | None) -> None:
    """下载/加载前的语言校验；未指定期望语言时不做任何事。"""
    if not expected_language:
        return
    from syntax_backend.spacy_language import check_model_language

    check_model_language(model_dir, expected_language)


def ensure_spacy_model(
    model: str = "zh_core_web_sm",
    model_dir: str | Path | None = None,
    *,
    force: bool = False,
    version: str | None = None,
    wheel: str | Path | None = None,
    expected_language: str | None = None,
) -> Path:
    """确保 spaCy 模型位于 ``model_dir/<模型名>/``，返回可直接加载的目录。

    已存在的完整目录不会重复下载；``force`` 强制重新下载/替换。
    ``wheel`` 可指定本地 wheel，用于离线环境。
    ``expected_language`` 非空时，在下载权重或发布模型之前校验模型声明语言；
    语言不一致会抛 ``ModelLanguageMismatch``。仅当官方 meta 因网络不可达/超时/
    连接错误而无法读取时打印警告并继续下载；官方 meta 损坏/缺字段仍在下载前
    直接失败。发布前始终用解压出的 config.cfg/meta.json 强校验。
    """
    model_name = str(model or "zh_core_web_sm")
    raw = Path(model_name).expanduser()
    if raw.is_dir():
        if _is_spacy_model_dir(raw):
            _validate_spacy_model(raw, expected_language)
            _check_spacy_requirements(raw, model_name)
            return raw.resolve()
        raise RuntimeError(f"指定的 spaCy 模型目录不完整：{raw}")

    if len(raw.parts) != 1:
        raise ValueError(f"spaCy 模型参数应为模型名或本地模型目录：{model_name!r}")

    root = Path(model_dir).expanduser() if model_dir else default_spacy_model_dir()
    target = root / model_name
    if _is_spacy_model_dir(target) and not force:
        _validate_spacy_model(target, expected_language)
        _check_spacy_requirements(target, model_name)
        return target

    root.mkdir(parents=True, exist_ok=True)
    with _file_lock(root / ".spacy-download.lock"):
        # 等锁期间可能已有其他进程完成下载。
        if _is_spacy_model_dir(target) and not force:
            _validate_spacy_model(target, expected_language)
            _check_spacy_requirements(target, model_name)
            return target

        if wheel is None and not force:
            installed = _installed_spacy_model_dir(model_name)
            if installed is not None:
                _validate_spacy_model(installed, expected_language)
                _check_spacy_requirements(installed, model_name)
                print(f"[spaCy] 复用已安装模型数据：{installed}")
                with tempfile.TemporaryDirectory(
                    dir=root, prefix=f".{model_name}-copy-"
                ) as temp:
                    staging = Path(temp) / "model"
                    shutil.copytree(installed, staging)
                    _publish_dir(staging, target)
                return target

        with tempfile.TemporaryDirectory(
            dir=root, prefix=f".{model_name}-staging-"
        ) as temp:
            temp_root = Path(temp)
            resolved_version: str | None = None
            if wheel is not None:
                wheel_path = Path(wheel).expanduser()
                if not wheel_path.is_file():
                    raise FileNotFoundError(f"找不到本地模型 wheel：{wheel_path}")
            else:
                resolved_version = version or _resolve_spacy_version(model_name)
                # 下载权重之前先确认官方模型声明的语言：语言不一致或官方
                # meta 损坏都立即失败；只有网络不可达才降级为警告，且发布前的
                # 本地 config.cfg/meta.json 强校验不可跳过。
                if expected_language:
                    from syntax_backend.spacy_language import (
                        RemoteMetadataUnavailable,
                        check_remote_model_language,
                    )

                    try:
                        check_remote_model_language(
                            model_name,
                            expected_language,
                            version=resolved_version,
                        )
                    except RemoteMetadataUnavailable as exc:
                        print(
                            f"[spaCy] 警告：网络不可达，无法读取官方模型 "
                            f"{model_name}-{resolved_version} 的 meta，跳过下载前预检；"
                            "下载后将用本地 config.cfg/meta.json 强校验"
                            f"（{exc}）"
                        )
                import spacy.about

                base = spacy.about.__download_url__.rstrip("/")
                filename = f"{model_name}-{resolved_version}{_SPACY_WHEEL_SUFFIX}"
                url = f"{base}/{model_name}-{resolved_version}/{filename}"
                wheel_path = temp_root / filename
                _download_file(url, wheel_path)

            staging = temp_root / "model"
            staging.mkdir()
            try:
                _extract_spacy_wheel(wheel_path, model_name, staging)
            except (OSError, zipfile.BadZipFile) as exc:
                raise RuntimeError(
                    f"读取 spaCy 模型 wheel {wheel_path.name!r} 失败：{exc}"
                ) from exc
            if not _is_spacy_model_dir(staging):
                raise RuntimeError(
                    f"模型 wheel {wheel_path.name!r} 解压后缺少 config.cfg/meta.json"
                )
            # 本地 wheel / 刚下载的权重都在发布到缓存前再核对一次。
            _validate_spacy_model(staging, expected_language)
            _check_spacy_requirements(staging, model_name)
            _publish_dir(staging, target)
    return target


# ----------------------------------------------------------------------
# Stanza
# ----------------------------------------------------------------------


def _stanza_ready(
    lang: str,
    model_dir: Path,
    package: str,
    processors: tuple[str, ...] = STANZA_PROCESSORS,
) -> bool:
    """只读检查模型是否齐全；不联网、不计算大文件 md5。"""
    if not (model_dir / "resources.json").is_file():
        return False
    try:
        from stanza.resources.common import (
            add_dependencies,
            flatten_processor_list,
            load_resources_json,
            maintain_processor_list,
            process_pipeline_parameters,
        )

        resources = load_resources_json(str(model_dir))
        resolved_lang, _, resolved_package, processors = process_pipeline_parameters(
            lang,
            str(model_dir),
            package,
            ",".join(processors),
        )
        # 与 stanza.download 一致：先按 resources.json 解析语言别名（如 zh -> zh-hans），
        # 否则 readiness 会把齐全的模型误判为缺失。
        seen_languages: set[str] = set()
        while True:
            if resolved_lang in seen_languages:
                return False
            seen_languages.add(resolved_lang)
            language_resources = resources.get(resolved_lang)
            if not isinstance(language_resources, dict):
                return False
            alias = language_resources.get("alias")
            if not alias:
                break
            resolved_lang = str(alias)
        download_list = maintain_processor_list(
            resources,
            resolved_lang,
            resolved_package,
            processors,
            allow_pretrain=True,
        )
        download_list = add_dependencies(resources, resolved_lang, download_list)
        download_list = flatten_processor_list(download_list)
    except Exception:  # noqa: BLE001 - 结构不认识时走官方下载检查
        return False
    for key, value in download_list:
        path = model_dir / resolved_lang / str(key) / f"{value}.pt"
        if not path.is_file() or path.stat().st_size == 0:
            return False
    return True


def ensure_stanza_models(
    lang: str | None = None,
    model_dir: str | Path | None = None,
    package: str | None = None,
    *,
    refresh_resources: bool = False,
    processors: tuple[str, ...] | None = None,
    expected_language: str | None = None,
) -> Path:
    """确保当前 Stanza 语言/处理器模型位于 ``model_dir``，返回模型根目录。

    ``expected_language`` 非空时，在下载权重前读取（或在缺失时获取）资源清单，
    校验请求语言、package 与处理器；不一致会抛 ``ModelLanguageMismatch``。
    """
    from utils.settings import config
    language = str(lang or config.STANZA_LANG)
    root = Path(model_dir).expanduser() if model_dir else default_stanza_model_dir()
    package_name = str(package or config.STANZA_PACKAGE)
    processor_names = tuple(processors or STANZA_PROCESSORS)
    manifest = root / "resources.json"

    def _check_manifest() -> None:
        if not expected_language:
            return
        from syntax_backend.stanza_language import check_language

        # 清单缺失时会先获取 resources.json；这一步早于任何权重下载。
        check_language(
            expected_language,
            language,
            model_dir=root,
            package=package_name,
            processors=processor_names,
            allow_fetch=not manifest.is_file(),
        )

    root.mkdir(parents=True, exist_ok=True)
    if not refresh_resources:
        _check_manifest()
        # 只读检查：模型齐全时连锁文件都不创建，只读共享目录也能直接使用。
        if _stanza_ready(language, root, package_name, processor_names):
            return root

    with _file_lock(root / ".stanza-download.lock"):
        if refresh_resources:
            # 先刷新清单，再对刷新后的清单做校验；随后下载时不再二次刷新。
            from stanza.resources.common import download_resources_json

            try:
                download_resources_json(model_dir=str(root))
            except Exception as exc:
                raise RuntimeError(
                    f"刷新 Stanza 资源清单失败（dir={str(root)!r}）："
                    f"{type(exc).__name__}: {exc}"
                ) from exc
        _check_manifest()
        if not refresh_resources and _stanza_ready(
            language, root, package_name, processor_names
        ):
            return root

        try:
            import stanza
        except Exception as exc:
            raise RuntimeError(
                "无法导入 stanza；请先安装 stanza>=1.14,<1.15"
            ) from exc

        kwargs = {
            "lang": language,
            "model_dir": str(root),
            "package": package_name,
            "processors": ",".join(processor_names),
            # 刷新已在上方单独完成；其余路径即使清单缺失，stanza.download
            # 也会按其内部规则补取，保持既有调用语义（避免改变已注入的 fake）。
            "download_json": False,
            "verbose": False,
        }
        try:
            stanza.download(**kwargs)
        except Exception as exc:
            raise RuntimeError(
                f"下载 Stanza 模型失败（lang={language!r}, dir={str(root)!r}, "
                f"package={package_name!r}）：{type(exc).__name__}: {exc}\n"
                "若无法访问 huggingface.co，可先设置 HF_ENDPOINT=https://hf-mirror.com 后重试。"
            ) from exc
    return root
