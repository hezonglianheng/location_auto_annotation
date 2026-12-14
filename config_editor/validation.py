# encoding: utf8
"""保存前的配置校验。

复用项目现有的加载器，而不是在编辑器里另写一套规则：

- ``load_split_config``：分词修正表；
- ``load_rule_set`` + ``DependencyRuleEngine``：依存规则的结构校验与 spaCy 编译；
- ``load_role_lexeme``：语义角色/词网概念配置。

依存规则会从**规则文件同目录**自动发现唯一的 ``*_vocab.json5``，所以候选文本必须
写到目标目录的临时文件里校验，不能放到系统临时目录。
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

    try:
        _parse_json5(text)
    except Exception as exc:  # noqa: BLE001 —— 解析错误原样展示
        return ValidationResult.failure(f"JSON5 解析失败：{exc}")

    target_path = Path(target_path)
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
