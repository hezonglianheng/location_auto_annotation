# encoding: utf8

"""补判入口的配置解析与命令行参数：规则归属校验、筛选器构造、输入与输出路径。

筛选器构造会校验词类型与规则配置目录一致，并拒绝把未启用的筛选器用于补判；
实际读取的只读输入会交给输出路径校验，避免覆盖规则、元数据、提示语或模型配置。
--error-type 与 --error-keyword 也在这里解析成选择器参数：类型支持逗号分隔与 all，
未知类型在启动参数解析阶段就报错，不进入读写主循环；
本地模型服务的启动参数同样由 CLI 入口统一提供。
自定义目录名与历史别名在 --screen-kind 中统一归一化为规范配置目录名。
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from utils.corpus.corpus_metadata import (
    ProfileError,
    load_profile_metadata,
    normalize_corpus_type,
    resolve_profile,
    resolve_profile_file,
)
from utils.settings import config

from extract.llm_screen import sentence_screening
from extract.llm_screen.rescreen_state import DEFAULT_ERROR_TYPES, ERROR_RULES


def _parse_error_types(values: list[str] | None) -> tuple[str, ...]:
    raw: list[str] = []
    for value in values or ():
        raw.extend(part.strip() for part in str(value).split(",") if part.strip())
    if not raw:
        return DEFAULT_ERROR_TYPES
    unknown = [name for name in raw if name != "all" and name not in ERROR_RULES]
    if unknown:
        raise ValueError(
            f"未知错误类型：{'、'.join(unknown)}；可用：{'、'.join(ERROR_RULES)} 或 all"
        )
    if "all" in raw:
        return tuple(ERROR_RULES)
    return tuple(sorted(set(raw)))


def _parse_error_keywords(values: list[str] | None) -> tuple[str, ...]:
    result: list[str] = []
    for value in values or ():
        keyword = str(value).strip()
        if keyword and keyword not in result:
            result.append(keyword)
    return tuple(result)


def _normalize_screen_kind(value: str | None) -> str | None:
    """--screen-kind 兼容别名与配置目录名，统一返回规范目录名。"""
    if value is None or not str(value).strip():
        return None
    try:
        return normalize_corpus_type(value)
    except ValueError as exc:
        raise ValueError(f"非法的 --screen-kind {value!r}：{exc}") from exc


def _validate_project_rule_profile(config_path: Path) -> tuple[Path | None, Any]:
    """项目 config_files/<目录>/ 内的规则必须通过配置目录/元数据/链接归属校验。"""
    project_root = Path(config._PROJECT_ROOT).resolve()
    config_root = project_root / "config_files"
    lexical = Path(os.path.abspath(config_path))
    try:
        relative = lexical.relative_to(config_root)
    except ValueError:
        return None, None
    if not relative.parts:
        raise ValueError(f"规则文件不能在 config_files 根目录：{config_path}")
    if relative.parts[0].casefold() == "extract":
        raise ValueError(
            f"不支持旧布局 config_files/extract/<配置目录>/：{config_path}；"
            "请迁移到 config_files/<配置目录>/extract/"
        )
    profile_name = relative.parts[0]
    profile_dir = resolve_profile(project_root, profile_name)
    resolve_profile_file(project_root, profile_name, config_path)
    metadata = load_profile_metadata(project_root, profile_name)
    return profile_dir, metadata


def _rule_kind_from_config(config_path: Path, family: str) -> str | None:
    try:
        from extract.role_extract.rule_config import load_rule_set

        return normalize_corpus_type(load_rule_set(str(config_path)).kind)
    except Exception:  # noqa: BLE001 —— 旧格式再按文件名推断
        return sentence_screening.classify_family(family)


def _build_screener(args: argparse.Namespace) -> sentence_screening.SentenceScreener:
    config_path = Path(args.filter_config_path)
    if not config_path.is_file():
        raise FileNotFoundError(f"找不到筛选配置文件：{config_path}")
    _validate_project_rule_profile(config_path)
    family = config_path.stem
    rule_kind = _rule_kind_from_config(config_path, family)
    raw_screen_kind = (
        str(args.screen_kind).strip()
        if args.screen_kind is not None and str(args.screen_kind).strip()
        else None
    )
    explicit_kind = _normalize_screen_kind(raw_screen_kind)
    if explicit_kind is not None:
        try:
            resolve_profile(Path(config._PROJECT_ROOT), raw_screen_kind)
        except ProfileError as exc:
            raise ValueError(f"--screen-kind {raw_screen_kind!r} 不可用：{exc}") from exc
    if rule_kind is not None and explicit_kind is not None and explicit_kind != rule_kind:
        raise ValueError(
            f"--screen-kind {raw_screen_kind!r}（{explicit_kind}）与规则所属配置目录 "
            f"{rule_kind!r} 不一致，拒绝混用词表与判据"
        )
    kind = explicit_kind or rule_kind
    if kind is None:
        raise ValueError(
            f"无法从配置文件名 {family!r} 判断配置目录名；请用 --screen-kind 指定"
            f"（{'、'.join(sorted(sentence_screening.SCREEN_PROMPT_FILES))} 或自定义目录名）"
        )
    overrides = None
    if args.max_retries is not None:
        overrides = {"max_retries": args.max_retries}
    screener = sentence_screening.SentenceScreener(
        family=family,
        config_path=str(config_path),
        model_key=args.screen_model,
        llm=True,
        workers=args.screen_workers,
        batch_size=args.screen_batch_size,
        kind=kind,
        budget=sentence_screening.ScreenItemBudget(0),
        retry_policy_overrides=overrides,
    )
    if not screener.enabled:
        raise RuntimeError(f"筛选器未启用，拒绝把未判记录写成 no_llm：{screener.disabled_reason}")
    return screener


def _rescreen_input_paths(
    args: argparse.Namespace, input_path: Path, screen_kind: str
) -> list[Path]:
    """补筛实际读取的只读输入（规则、词表、元数据、判据/提示语、模型配置）."""
    config_path = Path(args.filter_config_path)
    inputs: list[Path] = [input_path, config_path]
    profile_dir, _metadata = _validate_project_rule_profile(config_path)
    if profile_dir is not None:
        metadata_path = profile_dir / "config.json5"
        if metadata_path.is_file():
            inputs.append(metadata_path)
    elif (config_path.parent / "config.json5").is_file():
        inputs.append(config_path.parent / "config.json5")
    try:
        from extract.role_extract.rule_config import load_rule_set

        inputs.extend(Path(path) for path in load_rule_set(str(config_path)).referenced_paths)
    except Exception:  # noqa: BLE001 —— 规则配置加载失败时仍保护同目录可定位的词表
        from extract.role_extract.vocab_paths import VocabDiscoveryError, discover_rule_vocab

        try:
            inputs.append(discover_rule_vocab(config_path))
        except VocabDiscoveryError:
            pass
    try:
        extractable = sentence_screening.extractable_path(screen_kind)
        if extractable.is_file():
            inputs.append(extractable)
        prompt_file = sentence_screening.prompt_path(screen_kind)
        if prompt_file.is_file():
            inputs.append(prompt_file)
    except Exception:  # noqa: BLE001 —— 提示语路径无法确定时仍保护规则本身
        pass
    project_root = Path(config._PROJECT_ROOT)
    for name in ("models.json", "api_keys.json"):
        candidate = project_root / "model_config" / name
        if candidate.is_file():
            inputs.append(candidate)
    return list(dict.fromkeys(path.resolve() for path in inputs if Path(path).exists()))


def _checkpoint_path(output: Path) -> Path:
    return output.with_name(output.name + ".checkpoint.json")


def _partial_path(output: Path) -> Path:
    return output.with_name(output.name + ".partial")


def _default_summary_path(output: Path) -> Path:
    return output.with_suffix(".summary.json")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="补判 extract 标准输出中指定错误类型的未完成记录"
    )
    parser.add_argument("input", type=str, help="extract 标准输出 JSONL")
    parser.add_argument(
        "-f",
        "--filter-config-path",
        required=True,
        type=str,
        help="筛选规则配置，用来推导目标词表和配置目录名；例如 "
        "config_files/localization/extract/dependency_rules.json5",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=str,
        default=None,
        help="输出 JSONL；默认在输入旁生成 <文件名>.rescreened.jsonl",
    )
    parser.add_argument(
        "--summary",
        type=str,
        default=None,
        help="统计 JSON；默认 <输出文件名>.summary.json",
    )
    parser.add_argument(
        "--error-type",
        action="append",
        default=None,
        metavar="NAME",
        help="要补判的错误类型，可重复或逗号分隔；默认 insufficient_balance。可用："
        + "、".join(ERROR_RULES)
        + "；all 表示全部内置类型",
    )
    parser.add_argument(
        "--error-keyword",
        action="append",
        default=None,
        metavar="TEXT",
        help="额外按 extractable_reason（兼容旧 reason）中的字面关键词选择错误，可重复；与 --error-type 取并集",
    )
    parser.add_argument(
        "--screen-model",
        default=config.SCREEN_MODEL,
        help=f"LLM 筛选使用的模型配置名，默认 {config.SCREEN_MODEL}",
    )
    parser.add_argument(
        "--screen-workers",
        type=int,
        default=None,
        help="并发线程数；不传时用模型配置或全局默认",
    )
    parser.add_argument(
        "--screen-batch-size",
        type=int,
        default=None,
        help="每次请求包含多少条判定项；不传时用模型配置或全局默认",
    )
    parser.add_argument(
        "--screen-kind",
        default=None,
        help="强制指定配置目录名（支持历史别名与自定义目录名）；默认按规则配置目录/文件名推断",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=None,
        help="覆盖模型配置里的传输层重试次数（0 表示不重试）；"
        "具体错误是否自动重试仍由 retry policy 决定",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="本次最多尝试多少条选中记录，0=不限；适合先小样本验证",
    )
    parser.add_argument(
        "--io-batch-size",
        type=int,
        default=500,
        help="每次读入并写出的行数，默认 500（避免把 1.1GB 文件整体读进内存）",
    )
    parser.add_argument(
        "--progress-every",
        type=int,
        default=10,
        help="每处理多少个 I/O chunk 打印一次进度，0=关闭，默认 10",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="从 <输出>.checkpoint.json 和 <输出>.partial 续跑；签名不一致会拒绝",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="显式允许覆盖已有输出、partial、checkpoint 和 summary",
    )
    return parser
