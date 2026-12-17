# encoding: utf8
"""跨阶段共享的配置目录标识、配置元数据与默认输出文件名。

这里只放纯数据、纯函数和轻量的文件定位逻辑，**不导入任何业务模块**：
extract/replace/annotate/evaluate 的轻量 CLI 与业务实现都从这里取同一份定义，
避免帮助文案、类型别名和默认文件名各自漂移。

配置标识统一为 ``config_files/`` 下的目录名（例如 ``localization``、
``direction`` 或用户新建的任意合法目录名）。旧中文类别和英文别名只作为
命令行过渡别名，在 :func:`normalize_corpus_type` 中映射到目录名。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_CORPUS_TYPE = "localization"
"""缺省配置目录名；与历史默认语料 results/location_corpus.jsonl 同一口径。"""

PROFILE_METADATA_FILENAME = "config.json5"
"""每个配置目录根部的元数据文件名（只放 display_name 与 language）。"""

# 兼容旧导入名：值是目录名到自身；新代码不要用它的成员关系判断目录是否合法。
CORPUS_TYPE_DIRS: dict[str, str] = {
    "localization": "localization",
    "direction": "direction",
}
"""内置配置目录（仅为兼容旧引用保留；合法配置目录由 discover_profiles 动态发现）。"""

CORPUS_TYPE_ALIASES: dict[str, str] = {
    # 旧中文类别名 / 英文别名 -> 配置目录名（英文查找不区分大小写）
    "方位词": "localization",
    "localization": "localization",
    "location": "localization",
    "loc": "localization",
    "趋向动词": "direction",
    "direction": "direction",
    "dir": "direction",
    "direction_verb": "direction",
}
"""命令行兼容别名 -> 配置目录名。"""

_ALIAS_LOOKUP: dict[str, str] = {
    alias.casefold(): target for alias, target in CORPUS_TYPE_ALIASES.items()
}
"""大小写不敏感查找表。"""

RESERVED_ALIAS_NAMES: frozenset[str] = frozenset(
    alias.casefold()
    for alias, target in CORPUS_TYPE_ALIASES.items()
    if alias.casefold() != target.casefold()
)
"""不能用作新目录名的旧别名（否则会与别名映射产生歧义）。"""

RESERVED_PROFILE_NAMES: frozenset[str] = frozenset(
    {
        "extract",
        "annotate",
        "system_prompt",
        "config_files",
        "__pycache__",
        "tmp",
        "temp",
    }
)

_WINDOWS_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)
_ILLEGAL_NAME_CHARS = set('<>:"/\\|?*')
_TEMP_NAME_PATTERN = re.compile(r"^(?:tmp(?:[_-].*)?|.*\.(?:tmp|bak))$", re.IGNORECASE)


class ProfileError(ValueError):
    """配置目录缺失、非法、歧义或元数据损坏。"""


class CorpusTypeValue(str):
    """规范目录名（str 子类），同时保留用户原始输入供别名冲突检查。"""

    raw: str

    def __new__(cls, value: str) -> "CorpusTypeValue":
        raw = str(value)
        canonical = normalize_corpus_type(raw)
        obj = super().__new__(cls, canonical)
        obj.raw = raw
        return obj


def raw_corpus_type(value: object) -> str:
    """取 CLI 参数上保留的原始输入；普通字符串原样返回。"""
    return str(getattr(value, "raw", value))


@dataclass(frozen=True)
class ProfileMetadata:
    """一个 ``config.json5`` 的解析结果。"""

    name: str
    path: Path
    display_name: str
    language: str
    """规范化后的 ISO 639-3 语言代码。"""
    language_raw: str
    """配置里的原始语言写法（用于保留 zh-Hant 等书写系统信息）。"""
    language_tag: str
    """语言输入对应的规范 BCP 47 标签。"""


def _is_ignored_profile_name(name: str) -> bool:
    if not name or name.startswith(".") or name.startswith("~"):
        return True
    if name.casefold() in RESERVED_PROFILE_NAMES:
        return True
    return bool(_TEMP_NAME_PATTERN.match(name))


def validate_profile_name(name: str) -> str:
    """校验一个新配置目录名；合法时原样返回，非法时抛 ``ValueError``。

    该函数只检查标识本身，不访问磁盘。它拒绝路径分隔符、盘符/ADS、隐藏或
    临时目录名、Windows 保留名，以及与旧别名冲突的保留名。
    """
    if not isinstance(name, str) or not name:
        raise ValueError("配置目录名必须是非空字符串")
    if name != name.strip() or name in {".", ".."}:
        raise ValueError(f"非法的配置目录名：{name!r}")
    if any(char in _ILLEGAL_NAME_CHARS or ord(char) < 32 for char in name):
        raise ValueError(f"配置目录名不能包含路径分隔符或非法字符：{name!r}")
    if name.endswith(".") or name.endswith(" "):
        raise ValueError(f"配置目录名不能以点或空格结尾：{name!r}")
    folded = name.casefold()
    if folded in RESERVED_ALIAS_NAMES:
        raise ValueError(
            f"配置目录名 {name!r} 与历史别名冲突，不能用作目录名；"
            "请换一个名称（内置目录仍为 localization / direction）"
        )
    if folded in RESERVED_PROFILE_NAMES or _is_ignored_profile_name(name):
        raise ValueError(f"配置目录名 {name!r} 是保留名或临时/隐藏目录名")
    stem = folded.split(".", 1)[0]
    if stem in _WINDOWS_RESERVED_STEMS:
        raise ValueError(f"配置目录名 {name!r} 是 Windows 保留设备名")
    if len(name) > 128:
        raise ValueError("配置目录名过长（最多 128 个字符）")
    return name


def normalize_corpus_type(value: str | None) -> str:
    """规范化配置标识：旧别名 -> 配置目录名；合法自定义名原样保留。

    该函数是纯函数，**不检查目录是否存在**；实际运行前由
    :func:`resolve_profile` 检查目录、元数据与安全边界。

    Raises:
        ValueError: 标识为空值以外但包含非法路径、保留名或与旧别名冲突。
    """
    if value is None or not str(value).strip():
        return DEFAULT_CORPUS_TYPE
    text = str(value).strip()
    alias = _ALIAS_LOOKUP.get(text.casefold())
    if alias is not None:
        return alias
    return validate_profile_name(text)


def corpus_type_dir_name(path: str | Path) -> str:
    """从配置文件路径推断其配置目录名；认不出时原样返回直接父目录名。

    现行布局是 ``config_files/<配置目录>/extract/<文件>``，规则/词网配置的直接
    父目录是 ``extract``；只有这种情况才向上再取一层。旧布局
    ``config_files/extract/<目录>/`` 与自定义副本 ``tmp/<目录>/`` 仍按父目录名命中。
    """
    parent = Path(path).resolve().parent
    if parent.name.casefold() == "extract" and parent.parent.name:
        return parent.parent.name
    return parent.name


def _config_root_for(root: Path) -> Path:
    """返回项目根下 config_files 的安全解析路径。"""
    project_root = Path(root).resolve()
    raw = project_root / "config_files"
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:
        raise ProfileError(f"找不到配置目录 {raw}：{exc}") from exc
    if not resolved.is_dir():
        raise ProfileError(f"配置路径不是目录：{raw}")
    if not resolved.is_relative_to(project_root):
        raise ProfileError(f"config_files 越出项目根目录：{raw} -> {resolved}")
    if raw.is_symlink() or resolved != raw.absolute():
        raise ProfileError(f"config_files 不能是符号链接/目录联接：{raw}")
    return resolved


def _find_entry_casefold(directory: Path, name: str) -> Path | None:
    target = name.casefold()
    try:
        for entry in directory.iterdir():
            if entry.name.casefold() == target:
                return entry
    except OSError:
        return None
    return None


def _validate_profile_dir_paths(
    root: Path, canonical: str, raw_input: str
) -> tuple[Path, Path]:
    """校验配置目录与元数据文件路径合法性（不做内容解析）。

    返回 (解析后的配置目录, 元数据文件路径)。链接/目录联接、越界、别名冲突、
    缺失等校验与 :func:`resolve_profile` 完全共用。
    """
    config_root = _config_root_for(root)
    # 目录别名冲突：用户输入的是旧别名，但 config_files 下确实存在同名目录，
    # 不能静默回退到别名目标目录。
    folded_alias = raw_input.casefold()
    if folded_alias in RESERVED_ALIAS_NAMES or (
        folded_alias in _ALIAS_LOOKUP
        and folded_alias != canonical.casefold()
        and _find_entry_casefold(config_root, raw_input) is not None
    ):
        conflict = _find_entry_casefold(config_root, raw_input)
        if conflict is not None:
            raise ProfileError(
                f"配置目录名 {conflict.name!r} 与历史别名冲突，拒绝回退到 "
                f"{canonical!r}；请重命名该目录后重试"
            )
    candidate = config_root / canonical
    if candidate.is_symlink():
        raise ProfileError(f"配置目录不能是符号链接：{candidate}")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ProfileError(
            f"找不到配置目录 {canonical!r}：{candidate}；可用配置请查看 config_files/"
        ) from exc
    if not resolved.is_dir():
        raise ProfileError(f"配置路径不是目录：{candidate}")
    if not resolved.is_relative_to(config_root) or resolved != candidate.absolute():
        raise ProfileError(f"配置目录越出 config_files 或包含链接：{candidate}")
    if resolved == config_root:
        raise ProfileError("配置目录不能是 config_files 根目录本身")
    metadata_path = resolved / PROFILE_METADATA_FILENAME
    if metadata_path.is_symlink():
        raise ProfileError(f"配置文件不能是符号链接：{metadata_path}")
    if not metadata_path.is_file():
        raise ProfileError(
            f"配置目录 {canonical!r} 缺少元数据文件 {PROFILE_METADATA_FILENAME}：{metadata_path}"
        )
    resolved_meta = metadata_path.resolve(strict=True)
    if not resolved_meta.is_relative_to(resolved):
        raise ProfileError(f"元数据文件越出配置目录：{metadata_path}")
    return resolved, metadata_path


def _validate_profile_dir(root: Path, canonical: str, raw_input: str) -> Path:
    resolved, metadata_path = _validate_profile_dir_paths(root, canonical, raw_input)
    # 内容本身也必须合法：损坏/缺字段/不支持语言的配置不能通过存在性检查。
    _parse_profile_metadata(metadata_path, canonical, resolved)
    return resolved


def resolve_profile_file(root: Path, name: str, path: str | Path) -> Path:
    """校验 ``path`` 实际属于已解析的配置目录（拒绝链接/联接越界）。"""
    profile_dir = resolve_profile(root, name)
    target = Path(path)
    try:
        resolved = target.resolve(strict=True)
    except OSError as exc:
        raise ProfileError(f"无法定位配置目录内文件 {target}：{exc}") from exc
    if not resolved.is_file() or not resolved.is_relative_to(profile_dir):
        raise ProfileError(
            f"配置文件 {target} 不属于配置目录 {profile_dir.name!r}（越出目录或包含链接）"
        )
    return resolved


def _profile_request(name: str) -> tuple[str, str]:
    raw = "" if name is None else str(name).strip()
    if not raw:
        raw = DEFAULT_CORPUS_TYPE
    return normalize_corpus_type(raw), raw


def resolve_profile_metadata_path(root: Path, name: str) -> tuple[Path, Path]:
    """校验配置目录与元数据文件路径合法性，返回 ``(配置目录, 元数据文件)``。

    不解析 ``config.json5`` 内容；与 :func:`resolve_profile` 共用同一套符号链接/
    目录联接/越界/别名冲突校验，供需要基于原始字节快照缓存解析结果的调用方在
    每次命中缓存前复用。
    """
    canonical, raw = _profile_request(name)
    return _validate_profile_dir_paths(Path(root), canonical, raw)


def resolve_profile(root: Path, name: str) -> Path:
    """项目根下定位并校验一个配置目录，返回其绝对路径。

    检查目录存在、不是符号链接/越界、包含合法 ``config.json5``；缺失、
    别名冲突或非法标识都明确失败，**不会回退到其他配置**。
    """
    canonical, raw = _profile_request(name)
    return _validate_profile_dir(Path(root), canonical, raw)


def _load_json5_mapping_text(path: Path, text: str) -> dict[str, Any]:
    try:
        import json5
    except Exception as exc:  # pragma: no cover - 依赖缺失时给出清晰错误
        raise ProfileError(f"读取 {path} 需要 json5：{exc}") from exc
    try:
        data = json5.loads(text, allow_duplicate_keys=False)
    except Exception as exc:  # noqa: BLE001 - 统一转成配置错误
        raise ProfileError(f"解析 JSON5 失败 {path}：{exc}") from exc
    if not isinstance(data, dict):
        raise ProfileError(f"{path} 必须是 JSON5 对象")
    unknown = set(data) - {"display_name", "language"}
    if unknown:
        raise ProfileError(
            f"{path} 含未知字段 {sorted(unknown)}；只允许 display_name 与 language"
        )
    return data


def _load_json5_mapping_bytes(path: Path, raw: bytes) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError as exc:
        raise ProfileError(f"无法读取配置文件 {path}：{exc}") from exc
    return _load_json5_mapping_text(path, text)


def _load_json5_mapping(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ProfileError(f"无法读取配置文件 {path}：{exc}") from exc
    return _load_json5_mapping_bytes(path, raw)


def _profile_metadata_from_mapping(
    data: dict[str, Any], metadata_path: Path, canonical: str, profile_dir: Path
) -> ProfileMetadata:
    display_name = data.get("display_name")
    if not isinstance(display_name, str) or not display_name.strip():
        raise ProfileError(f"{metadata_path}.display_name 必须是非空字符串")
    language_raw = data.get("language")
    if not isinstance(language_raw, str) or not language_raw.strip():
        raise ProfileError(f"{metadata_path}.language 必须是非空字符串")
    from utils.corpus import language_check

    try:
        parsed = language_check.parse_language(language_raw)
    except ValueError as exc:
        raise ProfileError(f"{metadata_path}.language 不受支持：{exc}") from exc
    return ProfileMetadata(
        name=canonical,
        path=profile_dir,
        display_name=display_name.strip(),
        language=parsed.iso3,
        language_raw=language_raw.strip(),
        language_tag=parsed.tag,
    )


def _parse_profile_metadata(
    metadata_path: Path, canonical: str, profile_dir: Path
) -> ProfileMetadata:
    data = _load_json5_mapping(metadata_path)
    return _profile_metadata_from_mapping(data, metadata_path, canonical, profile_dir)


def parse_profile_metadata_bytes(
    raw: bytes, metadata_path: Path, canonical: str, profile_dir: Path
) -> ProfileMetadata:
    """用调用方已读取的 ``config.json5`` 原始字节解析并校验元数据（不重新读盘）。

    与 :func:`load_profile_metadata` 共用 JSON5 解码与字段/语言校验；路径合法性
    由调用方先用 :func:`resolve_profile_metadata_path` 校验。
    """
    data = _load_json5_mapping_bytes(metadata_path, raw)
    return _profile_metadata_from_mapping(data, metadata_path, canonical, profile_dir)


def load_profile_metadata(root: Path, name: str) -> ProfileMetadata:
    """读取并校验配置目录的 ``config.json5``。"""
    # 先复用 resolve_profile 的同一套路径校验，再只读盘解析一次（原实现经
    # resolve_profile 与这里各解析一次，同一份内容会重复跑 JSON5）。
    profile_dir, metadata_path = resolve_profile_metadata_path(root, name)
    return _parse_profile_metadata(metadata_path, profile_dir.name, profile_dir)


def discover_profiles(root: Path) -> tuple[str, ...]:
    """枚举项目根下安全有效的配置目录名（确定性排序）。

    只包含：非隐藏/临时目录、不是别名冲突名、不是符号链接/越界链接、
    含合法 ``config.json5`` 的目录。目录有效不等于业务规则已经填好。
    """
    root_path = Path(root).resolve()
    raw_config_root = root_path / "config_files"
    if not raw_config_root.exists():
        return ()
    try:
        config_root = _config_root_for(root_path)
    except ProfileError:
        return ()
    result: list[str] = []
    try:
        entries = sorted(raw_config_root.iterdir(), key=lambda item: item.name)
    except OSError:
        return ()
    for entry in entries:
        name = entry.name
        if _is_ignored_profile_name(name):
            continue
        folded = name.casefold()
        if folded in RESERVED_ALIAS_NAMES:
            continue
        if folded in _ALIAS_LOOKUP and name != _ALIAS_LOOKUP[folded]:
            # 大小写变体或别名形式的真实目录与旧别名歧义，不枚举。
            continue
        try:
            canonical = normalize_corpus_type(name)
        except ValueError:
            continue
        if canonical != name:
            continue
        if entry.is_symlink():
            continue
        try:
            resolved = entry.resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_dir() or not resolved.is_relative_to(config_root):
            continue
        if resolved != entry.absolute():
            continue
        try:
            load_profile_metadata(root_path, name)
        except (ProfileError, UnicodeError):
            continue
        result.append(name)
    return tuple(result)


def corpus_output_prefix(name: str | None) -> str:
    """配置目录名 -> 默认语料/句对/标注文件名前缀。

    两个内置配置保留历史文件名前缀（localization -> location，direction ->
    direction）；新配置目录按目录名生成独立输出前缀，避免互相覆盖。
    """
    canonical = normalize_corpus_type(name)
    if canonical == "localization":
        return "location"
    return canonical


def default_corpus_filename(name: str | None) -> str:
    return f"{corpus_output_prefix(name)}_corpus.jsonl"


def default_pairs_filename(name: str | None) -> str:
    return f"{corpus_output_prefix(name)}_pairs.jsonl"


def default_annotated_filename(name: str | None) -> str:
    return f"{corpus_output_prefix(name)}_annotated.jsonl"


def default_extract_filename(name: str | None) -> str:
    """extract 单套规则未给 -o 时的默认输出文件名。

    两个内置配置保留既有 ``filtered_sentences.jsonl``；新配置目录按目录名生成
    独立文件名，避免与内置输出混在一起。
    """
    canonical = normalize_corpus_type(name)
    if canonical in CORPUS_TYPE_DIRS:
        return "filtered_sentences.jsonl"
    return f"filtered_sentences_{canonical}.jsonl"


SCREEN_PROMPT_FILES: dict[str, str] = {
    "localization": "extract/judgement_criteria",
    "direction": "extract/judgement_criteria",
}
"""内置配置 -> system_prompt/ 下的共享筛选提示语（不含 .txt）。"""

PAIR_CORPORA: dict[str, str] = {
    "localization": "location_pairs.jsonl",
    "direction": "direction_pairs.jsonl",
}
"""内置配置目录 -> 替换阶段的默认句对文件名（results/ 下）。"""


def profile_language(value: str | None) -> str:
    """把语言写法规范成 ISO 639-3；空值报错（供配置元数据与 CLI 共用）。"""
    from utils.corpus import language_check

    return language_check.normalize_language(value)
