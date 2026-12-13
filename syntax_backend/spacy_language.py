# encoding: utf8
"""spaCy 模型语言探测与校验工具。

从本地模型目录的 ``config.cfg``（spaCy 实际加载依据）与 ``meta.json``
（交叉验证）读取语言标识，并支持与调用方期望语言、官方模型元数据进行比对。
模块顶层不导入 ``spacy``，仅用 ``configparser`` / ``json`` 读取文件，
避免为了确认模型语言而触发重型依赖或模型加载。
"""

from __future__ import annotations

import configparser
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from syntax_backend.language_errors import ModelLanguageMismatch

OFFICIAL_META_URL = (
    "https://raw.githubusercontent.com/explosion/spacy-models/master/meta/{model}-{version}.json"
)

# 注入式下载函数：传入 URL，返回 bytes 或 str；测试用它替代真实网络请求。
FetchFunction = Callable[[str], bytes | str]


class RemoteMetadataUnavailable(RuntimeError):
    """因网络不可达/超时/连接错误而无法读取官方 spaCy 模型元数据。

    仅用于确实“连不上”的场景（``urllib.error.URLError``、``TimeoutError``、
    ``ConnectionError``）：``ensure_spacy_model`` 在下载权重的预检中捕获它并
    降级为警告。HTTP 错误、官方 meta 虽已取回但损坏（JSON 解析失败、顶层不是
    对象、缺少 ``lang``、``fetch`` 返回值非法），以及 PermissionError /
    FileNotFoundError 等非网络 OSError 均不在此列，会在下载前直接失败，绝不降级。
    """


def _clean_language(value: object) -> str | None:
    """去掉引号与空白，空值返回 None。"""
    if value is None:
        return None
    text = str(value).strip().strip("\"'").strip()
    return text or None


def _read_url(url: str) -> bytes:
    """默认下载实现：urllib 请求官方 meta，超时 30 秒。"""
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read()


def read_config_language(model_dir: str | Path) -> str | None:
    """读取 ``<model_dir>/config.cfg`` 中 ``[nlp].lang`` 并去除引号/空白。

    文件缺失、解析失败、缺少 ``[nlp]`` 段或 ``lang`` 项时返回 ``None``。
    不使用 ``spacy``，用 ``configparser`` 直接读取（不启用插值、容忍重复项）。
    """
    path = Path(model_dir) / "config.cfg"
    if not path.is_file():
        return None
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path, encoding="utf8")
    except (configparser.Error, OSError, UnicodeDecodeError):
        return None
    if not parser.has_section("nlp"):
        return None
    return _clean_language(parser.get("nlp", "lang", fallback=None))


def read_meta_language(model_dir: str | Path) -> str | None:
    """读取 ``<model_dir>/meta.json`` 的 ``lang`` 字段。

    文件缺失、JSON 损坏、顶层不是对象或缺少 ``lang`` 时返回 ``None``。
    """
    path = Path(model_dir) / "meta.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return _clean_language(data.get("lang"))


def read_model_language(model_dir: str | Path) -> str:
    """综合 ``config.cfg`` 与 ``meta.json`` 得出模型语言。

    - 两者都有且不一致：抛 ``ModelLanguageMismatch``，信息包含两个值；
    - 只有一个有：返回它；
    - 都没有：抛 ``ModelLanguageMismatch``，说明无法确认模型语言并给出目录。
    """
    config_language = read_config_language(model_dir)
    meta_language = read_meta_language(model_dir)
    if config_language and meta_language:
        if config_language.casefold() != meta_language.casefold():
            raise ModelLanguageMismatch(
                f"模型目录 {Path(model_dir)} 的语言声明冲突："
                f"config.cfg 为 {config_language}，meta.json 为 {meta_language}"
            )
        return config_language
    if config_language:
        return config_language
    if meta_language:
        return meta_language
    raise ModelLanguageMismatch(
        f"无法确认模型语言：目录 {Path(model_dir)} 下既没有可用的 "
        "config.cfg [nlp].lang，也没有 meta.json 的 lang 字段"
    )


def check_model_language(model_dir: str | Path, expected: str) -> str:
    """校验本地模型语言与 ``expected`` 是否一致（大小写不敏感）。

    不一致时抛 ``ModelLanguageMismatch``，信息包含模型目录、模型语言与输入语言；
    一致时返回实际模型语言。
    """
    actual = read_model_language(model_dir)
    if actual.casefold() != expected.strip().casefold():
        raise ModelLanguageMismatch(
            f"模型支持的语言与输入语言不一致：模型目录 {Path(model_dir)} 声明语言为 "
            f"{actual}，输入语言为 {expected}"
        )
    return actual


def fetch_official_language(
    model_name: str,
    version: str,
    *,
    fetch: FetchFunction | None = None,
) -> str:
    """查询官方模型 meta 中声明的 ``lang``。

    ``fetch`` 为 ``None`` 时用 ``urllib.request`` 请求 ``OFFICIAL_META_URL``，
    超时 30 秒；测试可注入返回 ``bytes`` / ``str`` 的函数以避免联网。

    网络不可达/超时/连接错误（``urllib.error.URLError``、``TimeoutError``、
    ``ConnectionError``）抛 ``RemoteMetadataUnavailable``（保留原异常为
    ``__cause__``），供下载前预检降级；HTTP 错误、解码/JSON 损坏、顶层不是
    对象、缺少 ``lang`` 或 ``fetch`` 返回值非法时抛 ``ModelLanguageMismatch``，
    不触发降级；PermissionError / FileNotFoundError 等非网络 OSError 原样抛出，
    同样不触发降级。
    """
    url = OFFICIAL_META_URL.format(model=model_name, version=version)
    download = fetch or _read_url
    try:
        payload = download(url)
    except urllib.error.HTTPError as exc:
        # 服务器有响应但该模型/版本没有可用 meta：属于配置问题，不能降级。
        raise ModelLanguageMismatch(
            f"官方模型 {model_name}-{version} 的元数据不可用（{url}）："
            f"HTTP {exc.code} {exc.reason}。请检查模型名/版本，"
            "或改用本地 wheel / 已安装模型"
        ) from exc
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        # 只降级明确的网络不可达/超时/连接错误（__cause__ 保留原异常）。
        # socket.timeout 在 Python 3.10+ 就是 TimeoutError，无需单列。
        # PermissionError、FileNotFoundError 等非网络 OSError 不在此列，
        # 会原样向上抛，确保 ensure_spacy_model 不会降级继续下载。
        raise RemoteMetadataUnavailable(
            f"无法连接官方模型 {model_name}-{version} 的元数据（{url}）：{exc}。"
            "请检查网络后重试，或改用本地 wheel / 已安装模型"
        ) from exc
    try:
        if isinstance(payload, bytes):
            text = payload.decode("utf8")
        elif isinstance(payload, str):
            text = payload
        else:
            raise TypeError(f"fetch 必须返回 bytes 或 str，实际为 {type(payload).__name__}")
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelLanguageMismatch(
            f"官方模型 {model_name}-{version} 的元数据损坏（{url}）：{exc}。"
            "无法确认模型语言，已中止"
        ) from exc
    except TypeError as exc:
        raise ModelLanguageMismatch(
            f"官方模型 {model_name}-{version} 的元数据读取失败（{url}）：{exc}"
        ) from exc
    if not isinstance(data, dict):
        raise ModelLanguageMismatch(
            f"官方模型 {model_name}-{version} 的元数据格式异常（{url}）："
            f"顶层不是 JSON 对象（{type(data).__name__}）；无法确认模型语言"
        )
    language = _clean_language(data.get("lang"))
    if not language:
        raise ModelLanguageMismatch(
            f"官方模型 {model_name}-{version} 的元数据缺少 lang 字段（{url}）；"
            "无法确认模型语言"
        )
    return language


def check_remote_model_language(
    model_name: str,
    expected: str,
    *,
    version: str,
    fetch: FetchFunction | None = None,
) -> str:
    """比对官方模型声明语言与 ``expected``（大小写不敏感）。

    不一致时抛 ``ModelLanguageMismatch``（立即失败，不降级），信息包含模型名、
    版本与两个语言码；官方元数据损坏/缺字段时同样抛 ``ModelLanguageMismatch``；
    仅网络不可达/超时/连接错误抛 ``RemoteMetadataUnavailable``；
    一致时返回官方声明语言。
    """
    actual = fetch_official_language(model_name, version, fetch=fetch)
    if actual.casefold() != expected.strip().casefold():
        raise ModelLanguageMismatch(
            f"官方模型 {model_name}-{version} 声明语言为 {actual}，"
            f"与输入语言 {expected} 不一致：模型支持的语言与输入语言不一致"
        )
    return actual
