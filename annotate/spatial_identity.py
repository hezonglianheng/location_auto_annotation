# encoding: utf8
"""句法缓存与配置身份。

按项目根、语料类型、语言与切分规则指纹隔离 SentenceTaskCache，并缓存
未变更 config.json5 的语言元数据；供 spatial_syntax 与 spatial_tools 共用。
"""

from __future__ import annotations

import hashlib
import sys
import threading
from collections import OrderedDict
from pathlib import Path

from utils.settings import config
from utils.corpus.corpus_metadata import normalize_corpus_type
from extract.role_extract.sentenceTable import SentenceTaskCache


_caches: dict[tuple, SentenceTaskCache] = {}
_caches_lock = threading.Lock()

_CONFIG_METADATA_CACHE: OrderedDict[tuple[str, str, str], str] = OrderedDict()
"""config.json5 解析结果缓存：(项目根, 规范目录名, 元数据内容 SHA-256) -> language_raw。

键含内容摘要而不是 mtime/size：同尺寸且保留时间戳的写入也能看见。缓存有界，
遗漏/异常路径按 (项目根, 规范目录名) 清理，避免留下陈旧结果。
"""
_CONFIG_METADATA_CACHE_MAX = 64
_CONFIG_METADATA_LOCK = threading.RLock()
"""只保护本缓存；解析期间持有，但不与 _caches_lock/_SYNTAX_LOCK 嵌套。"""


def clear_config_identity_cache() -> None:
    """显式清空配置身份用的元数据解析缓存（测试与对照实验用）。"""
    with _CONFIG_METADATA_LOCK:
        _CONFIG_METADATA_CACHE.clear()


_clear_config_identity_cache = clear_config_identity_cache


def _evict_profile_metadata_locked(project_root_key: str, kind: str) -> None:
    """调用方须持有 _CONFIG_METADATA_LOCK。"""
    stale = [
        key
        for key in _CONFIG_METADATA_CACHE
        if key[0] == project_root_key and key[1] == kind
    ]
    for key in stale:
        del _CONFIG_METADATA_CACHE[key]


def _evict_profile_metadata(project_root: Path, kind: str) -> None:
    with _CONFIG_METADATA_LOCK:
        _evict_profile_metadata_locked(str(project_root), kind)


def _profile_language(project_root: Path, kind: str, profile_dir: Path) -> str:
    """读取配置语言；未变的 config.json5 只解析一次，行为与 load_profile_metadata 一致。

    每次（包括命中缓存）都先走 corpus_metadata 的同一套路径合法性校验，拒绝符号
    链接/Windows 目录联接/越界路径；读取一份原始字节快照后按它的 SHA-256 查缓存，
    未命中时也用同一份快照解析校验，绝不重新读盘。异常不缓存并清掉该 (根, 类型)
    的旧条目。
    """
    from utils.corpus.corpus_metadata import (
        load_profile_metadata,
        parse_profile_metadata_bytes,
        resolve_profile_metadata_path,
    )

    root_key = str(project_root)
    with _CONFIG_METADATA_LOCK:
        try:
            resolved_profile_dir, metadata_path = resolve_profile_metadata_path(
                project_root, kind
            )
        except BaseException:
            _evict_profile_metadata_locked(root_key, kind)
            raise
        try:
            raw = metadata_path.read_bytes()
        except OSError:
            _evict_profile_metadata_locked(root_key, kind)
            return load_profile_metadata(project_root, kind).language_raw
        digest = hashlib.sha256(raw).hexdigest()
        key = (root_key, kind, digest)
        cached = _CONFIG_METADATA_CACHE.get(key)
        if cached is not None:
            _CONFIG_METADATA_CACHE.move_to_end(key)
            return cached
        try:
            language = parse_profile_metadata_bytes(
                raw,
                metadata_path,
                resolved_profile_dir.name,
                resolved_profile_dir,
            ).language_raw
        except BaseException:
            _evict_profile_metadata_locked(root_key, kind)
            raise
        _CONFIG_METADATA_CACHE[key] = language
        _CONFIG_METADATA_CACHE.move_to_end(key)
        while len(_CONFIG_METADATA_CACHE) > _CONFIG_METADATA_CACHE_MAX:
            _CONFIG_METADATA_CACHE.popitem(last=False)
        return language


def _config_identity(corpus_type: str | None = None) -> tuple:
    """句法缓存/证据表的配置身份：项目根 + 规范目录名 + 语言 + 切分表指纹。

    同根同配置的别名与规范名共享同一身份；不同项目根、不同语言或切分规则变化
    都会得到不同身份，避免复用过期的模型或分词结果。未变的 config.json5 复用
    已解析语言，切分表每次按内容摘要核对（同尺寸/同 mtime 的改动也看得见）。
    """
    kind = normalize_corpus_type(corpus_type)
    project_root = Path(config._PROJECT_ROOT).resolve()
    profile_dir = project_root / "config_files" / kind
    language = "missing"
    if profile_dir.exists():
        language = _profile_language(project_root, kind, profile_dir)
    else:
        _evict_profile_metadata(project_root, kind)
    split_path = profile_dir / "extract" / config.TOKEN_SPLIT_CONFIG_FILENAME
    try:
        split_fp = hashlib.sha256(split_path.read_bytes()).hexdigest()
    except OSError:
        split_fp = "missing"
    return (str(project_root), kind, language, split_fp)


def _resolve_cache_class():
    """取当前生效的 SentenceTaskCache 类。

    兼容层：测试可能 monkeypatch ``annotate.spatial_tools.SentenceTaskCache``；
    只要 spatial_tools 已加载且挂着该类，就用它，否则回退本模块导入的默认实现。
    """
    tools = sys.modules.get("annotate.spatial_tools")
    candidate = getattr(tools, "SentenceTaskCache", None) if tools is not None else None
    return candidate if candidate is not None else SentenceTaskCache


def _cache_for(corpus_type: str | None = None, *, cache_cls=None) -> SentenceTaskCache:
    """按配置身份取句法缓存

    每类语料读取自己目录下的 split_rules.json5；没有表时用空配置，不能复用另一类
    已经切好的 token。类型规范化走 corpus_metadata，`loc`/`location` 与中文名共享，
    不同项目根/语言/切分规则指纹各自隔离。
    """
    kind = normalize_corpus_type(corpus_type)
    identity = _config_identity(kind)
    cls = cache_cls if cache_cls is not None else _resolve_cache_class()
    with _caches_lock:
        cache = _caches.get(identity)
        if cache is None:
            cache = cls(max_size=config.CACHE_MAX_SIZE, corpus_type=kind)
            _caches[identity] = cache
        return cache
