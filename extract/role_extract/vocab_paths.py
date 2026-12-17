# encoding: utf8
"""初筛词表路径解析：加载端与流水线预检共用同一份优先级。

只依赖标准库与 JSON5，不读取模型、不创建文件，也不导入 LTP/torch 等重依赖。
``load_vocab_file`` 与实际读取走这里，``pipeline`` 的只读输入预检也走这里——
否则预检保护的是一个候选，extract 实际读的却是另一个，输出冲突检查会误报或漏报。

规则目录的新词表统一为 ``vocab.json5``。为兼容尚未迁移的自定义配置，若目录里
只有唯一一份旧的 ``*_vocab.json5`` 仍可读取；新旧词表并存或旧词表超过一份时
直接报错，绝不静默择一。
"""

from __future__ import annotations

import json5
import stat
from pathlib import Path

RULE_VOCAB_FILENAME = "vocab.json5"
RULE_VOCAB_GLOB = "*_vocab.json5"
"""旧版词表文件名通配符；仅用于检测冲突/未迁移配置。"""


class VocabDiscoveryError(ValueError):
    """规则配置同目录词表缺失或有歧义。"""


class VocabNotFoundError(VocabDiscoveryError):
    """规则文件同目录确实没有可用词表（区别于冲突、权限等发现错误）。"""


def _regular_file_or_error(path: Path, *, where: str) -> bool:
    """检查词表候选是否为普通文件；路径存在但不是普通文件时明确报错。

    返回 False 表示路径确实不存在（含普通文件缺失），True 表示存在且为普通文件。
    权限错误等异常不会被当作“不存在”：``lstat``/``stat`` 只把 ``FileNotFoundError``
    视为缺失，其余 ``OSError`` 一律转为 ``VocabDiscoveryError``。
    """
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise VocabDiscoveryError(f"{where} 无法读取：{path}（{exc}）") from exc
    try:
        info = path.stat()
    except FileNotFoundError as exc:
        raise VocabDiscoveryError(f"{where} 是失效的符号链接：{path}") from exc
    except OSError as exc:
        raise VocabDiscoveryError(f"{where} 无法读取：{path}（{exc}）") from exc
    if not stat.S_ISREG(info.st_mode):
        raise VocabDiscoveryError(f"{where} 不是普通文件：{path}")
    return True


def discover_rule_vocab(rule_path: str | Path) -> Path:
    """返回规则文件同目录下唯一的词表。

    只扫描规则文件的直接父目录，不递归、不回退项目根或当前工作目录。
    新文件名 ``vocab.json5`` 优先；若它与任何 ``*_vocab.json5`` 并存，说明迁移
    未完成或存在冲突，直接报错。没有新文件时仅接受唯一的旧版 ``*_vocab.json5``。
    词表候选存在但不是普通文件、或目录无法扫描时属于配置异常，明确报错而非当作缺失。
    """
    rule = Path(rule_path)
    base_dir = rule.parent
    new_path = base_dir / RULE_VOCAB_FILENAME
    has_new = _regular_file_or_error(new_path, where=f"词表 {new_path}")

    try:
        entries = sorted(base_dir.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        raise VocabDiscoveryError(
            f"无法扫描规则 {rule} 所在目录的词表：{base_dir}（{exc}）"
        ) from exc

    legacy: list[Path] = []
    for entry in entries:
        if not entry.match(RULE_VOCAB_GLOB):
            continue
        if not _regular_file_or_error(entry, where=f"词表 {entry}"):
            continue
        legacy.append(entry)

    if has_new and legacy:
        names = [new_path.name, *(path.name for path in legacy)]
        raise VocabDiscoveryError(
            f"规则 {rule} 所在目录新旧词表并存：{RULE_VOCAB_FILENAME} 与旧版 *_vocab.json5 "
            f"同时存在 {names}；请只保留一份 {RULE_VOCAB_FILENAME}，不要盲目合并覆盖"
        )
    if has_new:
        return new_path
    if not legacy:
        raise VocabNotFoundError(
            f"规则 {rule} 所在目录没有 {RULE_VOCAB_FILENAME} 词表：{base_dir}"
        )
    if len(legacy) > 1:
        names = [path.name for path in legacy]
        raise VocabDiscoveryError(
            f"规则 {rule} 所在目录有多个 {RULE_VOCAB_GLOB} 词表：{names}；"
            f"必须恰好一个（建议迁移为 {RULE_VOCAB_FILENAME}）"
        )
    return legacy[0]


def vocab_path_candidates(
    path: str | Path, *, project_root: str | Path, base_dir: str | Path | None = None
) -> tuple[Path, ...]:
    """按加载顺序列出词表候选路径（不检查存在性）。

    1. 给了 ``base_dir`` 时先试 ``base_dir / path``；
    2. ``path`` 是绝对路径时只认它；
    3. 相对路径先试项目根，再试当前工作目录。
    """
    candidate = Path(path)
    candidates: list[Path] = []
    if base_dir is not None:
        candidates.append(Path(base_dir) / candidate)
    if candidate.is_absolute():
        candidates.append(candidate)
    else:
        candidates.append(Path(project_root) / candidate)
        candidates.append(Path.cwd() / candidate)
    return tuple(candidates)


def resolve_vocab_path(
    path: str | Path, *, project_root: str | Path, base_dir: str | Path | None = None
) -> Path:
    """返回第一个实际存在的词表文件；都不存在时抛 ``FileNotFoundError``。"""
    candidates = vocab_path_candidates(path, project_root=project_root, base_dir=base_dir)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"找不到词表文件 {path}，已尝试：{[str(c) for c in candidates]}")


def load_vocab_file(
    path: str | Path, base_dir: str | Path | None = None
) -> set[str]:
    """加载 JSON5 词表文件（内容为字符串数组），返回去重后的集合。

    路径解析优先级与 :func:`resolve_vocab_path` 一致；相对路径以项目根优先，
    再回退当前工作目录。
    """
    from utils.settings import config

    candidate = resolve_vocab_path(
        path, project_root=config._PROJECT_ROOT, base_dir=base_dir
    )
    with open(candidate, "r", encoding="utf-8-sig") as handle:
        words = json5.load(handle)
    if not isinstance(words, list) or not all(isinstance(word, str) and word for word in words):
        raise ValueError(
            f"词表文件 {candidate} 的内容必须是非空字符串列表（JSON5 数组），"
            f"实际是 {type(words).__name__}"
        )
    return set(words)
