# encoding: utf8
"""保存前的配置校验。

复用项目现有的加载器，而不是在编辑器里另写一套规则：

- ``load_split_config``：分词修正表；
- ``load_rule_set`` + ``DependencyRuleEngine``：依存规则的结构校验与 spaCy 编译；
- ``load_role_lexeme``：语义角色/词网概念配置；
- ``config.json5`` / ``vocab.json5``：元数据与词表复用
  ``corpus_metadata`` / ``language_check`` 的字段限制；
- ``judge_table.csv``：符号、对角线、部分 schema 与问题诊断复用
  ``annotate.spatial_tools`` 的判定表解析规则。

依存规则会从**规则文件同目录**自动发现唯一的 ``vocab.json5``（旧目录兼容唯一
``*_vocab.json5``；新旧并存会报错），所以候选文本必须写到目标目录的临时文件里
校验，不能放到系统临时目录。
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import json5

from config_editor.types import FileKey
from utils.corpus.corpus_metadata import load_profile_metadata, normalize_corpus_type


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    message: str = ""
    warnings: tuple[str, ...] = ()

    @classmethod
    def success(cls, message: str = "", warnings: tuple[str, ...] = ()) -> ValidationResult:
        return cls(True, message, warnings)

    @classmethod
    def failure(cls, message: str) -> ValidationResult:
        return cls(False, message)


def _reject_constant(value: str) -> Any:
    raise ValueError(f"配置中不允许 NaN/Infinity：{value}")


def _parse_json5(text: str) -> Any:
    return json5.loads(
        text,
        allow_duplicate_keys=False,
        parse_constant=_reject_constant,
    )


def validate_json5_syntax(text: str) -> ValidationResult:
    """只做 JSON5 基本语法/结构解析检查，不加载业务校验器、不写盘。"""
    try:
        _parse_json5(text)
    except Exception as exc:  # noqa: BLE001 —— 解析错误原样展示
        return ValidationResult.failure(f"JSON5 解析失败：{exc}")
    return ValidationResult.success("JSON5 基本语法检查通过。")


def _format_error(exc: Exception, *, temp_path: Path, display_path: Path) -> str:
    message = str(exc).strip() or exc.__class__.__name__
    return message.replace(str(temp_path), str(display_path))


def _profile_spacy_language(target_path: Path, corpus_type: str) -> str:
    """按目标文件所属配置目录的 ``config.json5`` 选择 spaCy 语言类标识。"""
    from utils.corpus import language_check

    canonical = normalize_corpus_type(corpus_type)
    resolved = Path(target_path).resolve()
    root: Path | None = None
    for parent in resolved.parents:
        if parent.name.casefold() == "config_files":
            root = parent.parent
            break
    if root is None:
        raise ValueError(f"无法从目标路径定位 config_files：{target_path}")
    metadata = load_profile_metadata(root, canonical)
    return language_check.spacy_language_code(metadata.language)


def _validate_config_metadata(data: Any) -> ValidationResult:
    """校验 ``config.json5``：只允许 display_name / language，且复用语言解析。"""
    from utils.corpus import language_check

    if not isinstance(data, dict):
        return ValidationResult.failure("config.json5 顶层必须是 JSON5 对象")
    unknown = set(data) - {"display_name", "language"}
    if unknown:
        return ValidationResult.failure(
            f"config.json5 含未知字段 {sorted(unknown)}；只允许 display_name 与 language"
        )
    display_name = data.get("display_name")
    if not isinstance(display_name, str) or not display_name.strip():
        return ValidationResult.failure("config.json5.display_name 必须是非空字符串")
    language = data.get("language")
    if not isinstance(language, str) or not language.strip():
        return ValidationResult.failure("config.json5.language 必须是非空字符串")
    try:
        language_check.parse_language(language)
    except ValueError as exc:
        return ValidationResult.failure(f"config.json5.language 不受支持：{exc}")
    return ValidationResult.success("配置元数据校验通过。")


def _validate_vocab(data: Any, target_path: Path) -> ValidationResult:
    """校验 ``vocab.json5``：非空字符串数组，并拒绝与旧词表并存。"""
    if not isinstance(data, list):
        return ValidationResult.failure("vocab.json5 顶层必须是 JSON5 数组")
    for index, item in enumerate(data):
        if not isinstance(item, str) or not item:
            return ValidationResult.failure(
                f"vocab.json5[{index}] 必须是非空字符串"
            )
    if target_path.name == "vocab.json5":
        legacy = sorted(
            path.name
            for path in target_path.parent.glob("*_vocab.json5")
            if path.is_file()
        )
        if legacy:
            return ValidationResult.failure(
                f"新旧词表并存：目录中已有旧版 *_vocab.json5 {legacy}；"
                "请先把旧词表迁移为唯一的 vocab.json5，再保存新词表"
            )
    warnings: tuple[str, ...] = ("empty_vocab",) if not data else ()
    return ValidationResult.success("词表校验通过。", warnings=warnings)


def validate_text(
    key: FileKey,
    text: str,
    *,
    target_path: Path,
) -> ValidationResult:
    """校验候选正文；不写入目标文件。"""
    if key.kind == "prompt":
        if not text.strip():
            return ValidationResult.success(
                "提示词正文为空；提取阶段会跳过 LLM 筛选。",
                warnings=("empty_prompt",),
            )
        return ValidationResult.success()

    if key.kind == "csv":
        try:
            from config_editor.csv_document import analyze_judge_table_text

            analysis = analyze_judge_table_text(text)
        except Exception as exc:  # noqa: BLE001 —— 解析器错误原样展示
            return ValidationResult.failure(f"判定表解析失败：{exc}")
        warnings = tuple(analysis.get("warnings") or ())
        return ValidationResult.success(
            "判定表解析完成；对称冲突需保存前确认或显式编辑对侧。",
            warnings=warnings,
        )

    try:
        data = _parse_json5(text)
    except Exception as exc:  # noqa: BLE001 —— 解析错误原样展示
        return ValidationResult.failure(f"JSON5 解析失败：{exc}")

    target_path = Path(target_path)
    if key.kind == "config":
        return _validate_config_metadata(data)
    if key.kind == "vocab":
        return _validate_vocab(data, target_path)
    if key.kind == "alter":
        try:
            from annotate.spatial_tools import validate_alter_rules

            validate_alter_rules(data, source=str(target_path))
        except Exception as exc:  # noqa: BLE001
            return ValidationResult.failure(
                str(exc).strip() or exc.__class__.__name__
            )
        return ValidationResult.success("替换规则校验通过。")
    if key.kind == "annotate_json":
        return ValidationResult.success("JSON5 解析通过。")

    if not target_path.parent.is_dir():
        return ValidationResult.failure(f"目标目录不存在：{target_path.parent}")

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_path.parent,
            prefix=f".{target_path.name}.",
            suffix=".json5",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(text)
        if key.kind == "split":
            from extract.role_extract.rule_config import load_split_config

            load_split_config(temp_path)
        elif key.kind == "lexeme":
            from extract.lexeme_check.semantic_gate import load_role_lexeme

            load_role_lexeme(temp_path, kind=normalize_corpus_type(key.corpus_type))
        elif key.kind == "dependency":
            from extract.role_extract.dependency_rules import DependencyRuleEngine
            from extract.role_extract.rule_config import load_rule_set

            rule_set = load_rule_set(temp_path)
            import spacy

            language_code = _profile_spacy_language(target_path, key.corpus_type)
            vocab = spacy.blank(language_code).vocab
            for backend in rule_set.backends:
                DependencyRuleEngine(rule_set, backend, vocab)
        else:
            return ValidationResult.failure(f"未知配置类型：{key.kind!r}")
    except Exception as exc:  # noqa: BLE001 —— 加载器的错误已经是给人看的
        message = (
            _format_error(exc, temp_path=temp_path, display_path=target_path)
            if temp_path is not None
            else (str(exc).strip() or exc.__class__.__name__)
        )
        return ValidationResult.failure(message)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)

    warnings: tuple[str, ...] = ()
    if key.kind == "dependency":
        warnings = ("compile_checked",)
    return ValidationResult.success("校验通过。", warnings=warnings)
