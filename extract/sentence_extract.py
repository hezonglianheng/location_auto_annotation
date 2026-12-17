# encoding: utf8

import contextlib
import os
from pathlib import Path
from typing import Any

import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if __name__ == "__main__":
    # 直接运行实现模块时也先走轻量 CLI，--help 不会触发下面的 LTP/torch 导入。
    from extract import cli
    raise SystemExit(cli.main())

from utils.settings import config
from utils.corpus import language_check
from utils.corpus.corpus_metadata import (
    DEFAULT_CORPUS_TYPE,
    ProfileError,
    ProfileMetadata,
    default_extract_filename,
    load_profile_metadata,
    normalize_corpus_type,
    resolve_profile,
    resolve_profile_file,
)
from extract import extraction_log
from extract.llm_screen import local_model_service
from extract.llm_screen import sentence_screening
from extract.cli_constants import DEFAULT_FILTER_CONFIG
from extract.role_extract.vocab_paths import load_vocab_file


def _normalize_paths(value: Any) -> list[str]:
    """把命令行参数统一成路径列表

    支持三种写法：单个字符串、逗号分隔的字符串、以及列表（argparse 的 append 动作会给出列表）。
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        result: list[str] = []
        for item in value:
            result.extend(_normalize_paths(item))
        return result
    return [p.strip() for p in str(value).split(",") if p.strip()]


def _rule_kind_from_path(rule_path: str | Path) -> str:
    """从规则文件所在配置目录推导规范目录名。"""
    from extract.role_extract.rule_config import profile_dir_for_rule

    return normalize_corpus_type(profile_dir_for_rule(rule_path).name)


def _load_external_profile_metadata(profile_dir: Path) -> ProfileMetadata:
    """读取项目外配置目录的 config.json5（若有），字段口径与公共契约一致。"""
    import json5

    metadata_path = profile_dir / "config.json5"
    try:
        text = metadata_path.read_text(encoding="utf-8-sig")
        data = json5.loads(text, allow_duplicate_keys=False)
    except Exception as exc:  # noqa: BLE001
        raise ProfileError(f"解析 JSON5 失败 {metadata_path}：{exc}") from exc
    if not isinstance(data, dict):
        raise ProfileError(f"{metadata_path} 必须是 JSON5 对象")
    unknown = set(data) - {"display_name", "language"}
    if unknown:
        raise ProfileError(
            f"{metadata_path} 含未知字段 {sorted(unknown)}；只允许 display_name 与 language"
        )
    display_name = data.get("display_name")
    if not isinstance(display_name, str) or not display_name.strip():
        raise ProfileError(f"{metadata_path}.display_name 必须是非空字符串")
    language_raw = data.get("language")
    if not isinstance(language_raw, str) or not language_raw.strip():
        raise ProfileError(f"{metadata_path}.language 必须是非空字符串")
    try:
        parsed = language_check.parse_language(language_raw)
    except ValueError as exc:
        raise ProfileError(f"{metadata_path}.language 不受支持：{exc}") from exc
    return ProfileMetadata(
        name=profile_dir.name,
        path=profile_dir,
        display_name=display_name.strip(),
        language=parsed.iso3,
        language_raw=language_raw.strip(),
        language_tag=parsed.tag,
    )


def _rule_profile_info(rule_path: str | Path) -> tuple[Path, ProfileMetadata | None]:
    """定位规则所属配置目录并读取元数据。

    指向项目根 ``config_files/<profile>/`` 内的规则必须通过 ``resolve_profile``
    与元数据校验（不合法直接报错，不回退）；项目外临时规则目录没有
    ``config.json5`` 时返回 None（保留旧的默认语言行为）。
    """
    project_root = Path(config._PROJECT_ROOT).resolve()
    config_root = project_root / "config_files"
    absolute = Path(os.path.abspath(rule_path))
    try:
        relative = absolute.relative_to(config_root)
    except ValueError:
        pass
    else:
        if not relative.parts:
            raise ProfileError(f"规则文件不能直接放在 config_files 根目录：{rule_path}")
        if relative.parts[0].casefold() == "extract":
            raise ProfileError(
                f"不支持旧布局 config_files/extract/<配置目录>/：{rule_path}；"
                "请迁移到 config_files/<配置目录>/extract/"
            )
        profile_name = relative.parts[0]
        profile_dir = resolve_profile(project_root, profile_name)
        # 规则文件/链接解析后也必须真实位于该配置目录内（拒绝越界链接/联接）。
        resolve_profile_file(project_root, profile_name, rule_path)
        metadata = load_profile_metadata(project_root, profile_name)
        return profile_dir, metadata
    from extract.role_extract.rule_config import profile_dir_for_rule

    resolved = Path(rule_path).resolve()
    profile_dir = profile_dir_for_rule(resolved)
    metadata_path = profile_dir / "config.json5"
    if not metadata_path.is_file():
        return profile_dir, None
    return profile_dir, _load_external_profile_metadata(profile_dir)


def _validate_project_rule_profiles(filter_configs: list[str]) -> None:
    for path in filter_configs:
        _rule_profile_info(path)


def _language_identity(parsed: language_check.ParsedLanguage) -> tuple[str, str | None]:
    script = (parsed.script or "").casefold() if parsed.iso3 == "cmn" else None
    return parsed.iso3, script


def _resolve_run_language(
    language: str | None, filter_configs: list[str]
) -> tuple[language_check.ParsedLanguage, bool]:
    """校验配置目录元数据与语言冲突，返回 (生效语言, 是否显式指定)。

    配置语言的优先级与 CLI ``--language`` 同级：二者冲突时直接报错；同一轮混跑
    不同语言配置先拒绝。项目外且没有 config.json5 的旧规则保持默认语言与
    ``language_explicit=False``。
    """
    configured: list[tuple[ProfileMetadata, language_check.ParsedLanguage]] = []
    for path in filter_configs:
        _, metadata = _rule_profile_info(path)
        if metadata is None:
            continue
        try:
            parsed = language_check.parse_language(metadata.language_raw)
        except ValueError as exc:
            raise ProfileError(f"配置目录 {metadata.name!r} 的语言不受支持：{exc}") from exc
        configured.append((metadata, parsed))

    if configured:
        identities: dict[tuple[str, str | None], list[ProfileMetadata]] = {}
        for metadata, parsed in configured:
            identities.setdefault(_language_identity(parsed), []).append(metadata)
        if len(identities) > 1:
            detail = "；".join(
                f"{identity[0]}{('/' + identity[1]) if identity[1] else ''}: "
                + "、".join(f"{meta.name}（{meta.language_raw}）" for meta in metas)
                for identity, metas in identities.items()
            )
            raise ValueError(
                f"本次运行的规则来自不同语言的配置目录：{detail}；请分别运行"
            )

    provided = language is not None and str(language).strip() != ""
    if provided:
        explicit_parsed = language_check.parse_language(language)
        if configured:
            metadata, config_parsed = configured[0]
            if _language_identity(explicit_parsed) != _language_identity(config_parsed):
                raise ValueError(
                    f"--language {language!r}（{explicit_parsed.iso3}）与配置目录 "
                    f"{metadata.name!r} 的语言 {metadata.language_raw!r}"
                    f"（{config_parsed.iso3}）不一致"
                )
        return explicit_parsed, True
    if configured:
        return configured[0][1], True
    return language_check.parse_language(language), False


def _resolve_output_paths(tgt_path: str, families: list[str], out_name: str | None) -> list[Path]:
    """按“每套规则一个输出文件”的规则确定输出路径

    - 单套规则且未传 -o：内置配置保留 filtered_sentences.jsonl；自定义目录使用
      default_extract_filename（filtered_sentences_<目录名>.jsonl）
    - 多套规则且未传 -o：filtered_sentences_<规范配置目录名>.jsonl
    - 传了 -o：单套规则即该文件名；多套规则以它作为前缀，拼上规范配置目录名
    """
    tgt = Path(tgt_path)
    if not tgt.exists():
        raise NotADirectoryError(f"输出目录 {tgt} 不存在，请先创建（程序不会自动创建目录）")
    if not tgt.is_dir():
        raise NotADirectoryError(f"输出路径 {tgt} 是一个文件，-t/--tgt_path 需要的是目录")

    canonical_families: list[str] = []
    for family in families:
        try:
            canonical_families.append(normalize_corpus_type(family))
        except ValueError:
            canonical_families.append(family)
    families = canonical_families

    if out_name:
        name = out_name if out_name.endswith(".jsonl") else out_name + ".jsonl"
        if len(families) == 1:
            paths = [tgt / name]
        else:
            stem = Path(name).stem
            paths = [tgt / f"{stem}_{family}.jsonl" for family in families]
    elif len(families) == 1:
        paths = [tgt / default_extract_filename(families[0])]
    else:
        paths = [tgt / f"filtered_sentences_{family}.jsonl" for family in families]

    seen: dict[str, Path] = {}
    for path in paths:
        key = os.path.normcase(str(path.resolve()))
        if key in seen:
            raise ValueError(
                f"多套规则的输出文件重名，拒绝混写：{seen[key]} 与 {path}；"
                "请用 -o 指定不同前缀或只运行一类"
            )
        seen[key] = path
    return paths


def _run_new_backend(
    src_path: str,
    tgt_path: str,
    filter_configs: list[str],
    vocab_configs: list[str],
    out_name: str | None,
    *,
    screen_llm: bool,
    screen_model: str,
    screen_workers: int | None,
    screen_batch_size: int | None,
    screen_kind: str | None,
    sentence_dedup_window: int | None,
    record_limit: int | None,
    nlp_backend: str | None,
    nlp_device: str | None,
    split_config: str | None,
    input_max_chars: int | None,
    log_dir: str | None,
    spacy_model: str | None,
    spacy_model_dir: str | None,
    stanza_model_dir: str | None,
    language: str | None = None,
):
    """新链路：外部依赖规则 + Stanza/spaCy 后端。"""
    from extract import runner
    from extract.role_extract.rule_config import (
        RuleConfigError,
        load_rule_set,
        load_split_config,
        load_split_config_for,
    )

    try:
        rule_sets = [load_rule_set(path) for path in filter_configs]
    except RuleConfigError as exc:
        # 配置错误在加载阶段就写日志，便于定位；然后原样抛出，不静默降级。
        extraction_log.write_config_error_log(
            exc,
            filter_configs=filter_configs,
            log_dir=log_dir,
            phase="config_load",
        )
        raise
    # 语言与配置目录元数据：先校验 profile / 语言冲突，再触碰筛选器或输出路径。
    parsed_language, explicit_language = _resolve_run_language(language, filter_configs)

    families: list[str] = []
    for rule_set, path in zip(rule_sets, filter_configs, strict=False):
        try:
            kind = normalize_corpus_type(rule_set.kind)
        except ValueError as exc:
            raise RuleConfigError(
                f"规则 {path} 的语料配置目录名非法：{rule_set.kind!r}（{exc}）"
            ) from exc
        families.append(kind)
    if len(set(families)) != len(families):
        raise RuleConfigError(
            f"多套规则产生重复 family 名 {families}；请分别指定输出或只运行一个配置目录"
        )

    normalized_screen_kind: str | None = None
    if screen_kind is not None and str(screen_kind).strip():
        if len(rule_sets) != 1:
            raise RuleConfigError("--screen-kind 只能用于单套规则")
        raw_screen_kind = str(screen_kind).strip()
        try:
            normalized_screen_kind = normalize_corpus_type(raw_screen_kind)
        except ValueError as exc:
            raise RuleConfigError(f"非法的 --screen-kind {screen_kind!r}：{exc}") from exc
        if normalized_screen_kind != families[0]:
            raise RuleConfigError(
                f"--screen-kind {screen_kind!r}（规范化为 {normalized_screen_kind!r}）"
                f"与规则 {filter_configs[0]} 所属配置目录 {families[0]!r} 不一致"
            )
        # 原始输入校验配置目录存在/别名不冲突。
        from utils.corpus.corpus_metadata import ProfileError
        try:
            resolve_profile(Path(config._PROJECT_ROOT), raw_screen_kind)
        except ProfileError as exc:
            raise RuleConfigError(f"--screen-kind {screen_kind!r} 不可用：{exc}") from exc

    loaded_vocab_inputs: list[Path] = []
    if vocab_configs:
        from extract.role_extract.vocab_paths import resolve_vocab_path

        vocab_words: set[str] = set()
        for path in vocab_configs:
            resolved_vocab = resolve_vocab_path(path, project_root=config._PROJECT_ROOT)
            loaded_vocab_inputs.append(resolved_vocab)
            vocab_words |= load_vocab_file(str(resolved_vocab))
        vocabs = sorted(vocab_words)
    else:
        vocabs = sorted({word for rule_set in rule_sets for word in rule_set.anchors.words})

    # 语言：--language 与配置目录 config.json5 的 language 同级校验；配置提供
    # 语言时 language_explicit=True，确保 language_preflight.check 同样执行。
    iso_language = parsed_language.iso3
    stanza_code = language_check.stanza_language_code(parsed_language)
    profile = parsed_language.profile
    backend_name = str(nlp_backend or config.NLP_BACKEND or "stanza").lower()
    settings = runner._settings_from_config(
        {
            "backend": nlp_backend,
            "device": nlp_device,
            "model_name": spacy_model
            or (profile.spacy_model if backend_name == "spacy" else None),
            "spacy_model_dir": spacy_model_dir,
            "model_dir": stanza_model_dir,
            "language": stanza_code,
            "iso_language": iso_language,
            "language_tag": parsed_language.tag if explicit_language else None,
            "language_explicit": explicit_language,
        }
    )
    from syntax_backend import language_preflight

    language_preflight.check(settings)
    print(
        f"[语言] {profile.label}（{profile.iso3}"
        + (f" / {parsed_language.script}" if profile.iso3 == "cmn" else "")
        + f"）：Stanza {settings.language} / 词网 {profile.wn_lexicon}"
    )

    output_paths = _resolve_output_paths(tgt_path, families, out_name)

    screeners: dict[str, Any] = {}
    # 多套规则共用一份发送额度：上限是本次跑批送 LLM 的条数，不是每套规则各一份。
    budget = sentence_screening.ScreenItemBudget(config.SCREEN_MAX_ITEMS)
    for _rule_set, path, family in zip(rule_sets, filter_configs, families, strict=False):
        kind = normalized_screen_kind or family
        screeners[family] = sentence_screening.SentenceScreener(
            family=family,
            config_path=path,
            model_key=screen_model,
            llm=screen_llm,
            workers=screen_workers,
            batch_size=screen_batch_size,
            kind=kind,
            budget=budget,
        )

    # 分词修正表按语料类型取：每类读取自己目录下的 split_rules.json5，缺失时跳过切分。
    # 显式 --split-config 覆盖本次运行的所有类型（与历史单文件用法一致）；混合两类且
    # 需要不同规则时，请分别运行或改用默认表。显式路径不存在仍报错。
    kinds = sorted(set(families))
    if split_config:
        explicit = load_split_config(split_config)
        split_cfgs = {kind: explicit for kind in kinds}
        if len(kinds) > 1:
            print(
                "[分词配置] 显式 --split-config 同时作用于 "
                + "、".join(kinds)
                + "；如需不同切分规则请分两次运行"
            )
    else:
        from extract.role_extract.rule_config import profile_dir_for_rule

        profile_by_kind: dict[str, Path] = {}
        for kind, path in zip(families, filter_configs, strict=False):
            profile_by_kind.setdefault(kind, profile_dir_for_rule(path))
        split_cfgs = {}
        for kind in kinds:
            profile_dir = profile_by_kind.get(kind)
            if profile_dir is not None:
                split_cfgs[kind] = load_split_config_for(kind, profile_dir=profile_dir)
            else:
                split_cfgs[kind] = load_split_config_for(kind)
    for kind, cfg in split_cfgs.items():
        # 默认表缺失时不做任何事（也不打印），保持“没有文件就跳过切分”的静默行为。
        if cfg.path is not None:
            print(f"[分词配置] {kind}: {cfg.path}")
    print(f"[句法后端] {settings.backend} / {settings.device}")

    # 本地小模型服务生命周期：只有至少一个筛选器真正启用 LLM 时才调用
    # for_model(enabled=True) 且只建立一次，统一包住所有族的 warm 与提取；
    # screen_llm=False、无启用族/空提示时完全不调用 for_model，也不读本地服务配置。
    screening_enabled = bool(screen_llm) and any(
        bool(getattr(screener, "enabled", False)) for screener in screeners.values()
    )
    lifecycle = (
        local_model_service.for_model(screen_model, enabled=True)
        if screening_enabled
        else contextlib.nullcontext()
    )
    with lifecycle:
        for screener in screeners.values():
            screener.warm()

        started_at = time.time()
        try:
            stats = runner.run_extraction(
                src_path,
                filter_configs,
                [str(path) for path in output_paths],
                vocabs,
                settings=settings,
                split_cfgs=split_cfgs,
                screeners=screeners,
                dedup_window=sentence_dedup_window,
                input_max_chars=input_max_chars,
                record_limit=record_limit,
                extra_inputs=loaded_vocab_inputs,
            )
        except RuleConfigError as exc:
            # 规则在 runner 内构建引擎时才暴露的拓扑/编译错误也写日志，再原样抛出。
            extraction_log.write_config_error_log(
                exc,
                filter_configs=filter_configs,
                log_dir=log_dir,
                phase="config_compile",
            )
            raise
        finished_at = time.time()
        print(
            f"[提取漏斗] 句子 {stats.get('sentences', 0)}，锚点 {stats.get('anchors', 0)}，"
            f"选中 {stats.get('selected_anchors', 0)}，拒绝 {stats.get('rejected_anchors', 0)}，"
            f"写出 {stats.get('written_sentences', 0)}"
        )
        # 仅 runner 成功返回后写一次成功日志；日志/统计读取失败只告警，不影响返回值。
        try:
            screening_stats: dict[str, Any] = {}
            for family, screener in screeners.items():
                stats_reader = getattr(screener, "stats", None)
                if not callable(stats_reader):
                    continue
                try:
                    screening_stats[family] = stats_reader()
                except Exception as exc:  # noqa: BLE001 —— 统计读取失败只警告
                    print(
                        f"[警告] 读取筛选器 {family} 统计失败：{exc!r}",
                        file=sys.stderr,
                    )
            extraction_log.write_extract_log(
                stats,
                src_path=src_path,
                filter_configs=filter_configs,
                output_paths=output_paths,
                vocab_count=len(vocabs),
                screening_stats=screening_stats,
                log_dir=log_dir,
                started_at=started_at,
                finished_at=finished_at,
            )
        except Exception as exc:  # noqa: BLE001 —— 日志写入失败不能改判提取失败
            print(
                f"[筛选日志] 写入日志失败：{exc!r}；本轮语料输出不受影响",
                file=sys.stderr,
            )
    return stats


def main(
    src_path: str,
    tgt_path: str = ".",
    filter_config_path: str | list[str] = DEFAULT_FILTER_CONFIG,
    vocab_config_path: str | list[str] | None = None,
    out_name: str | None = None,
    *,
    screen_llm: bool = True,
    screen_model: str = config.SCREEN_MODEL,
    screen_workers: int | None = None,
    screen_batch_size: int | None = None,
    screen_kind: str | None = None,
    extract_workers: int = config.EXTRACT_WORKERS,
    filter_workers: int = config.FILTER_WORKERS,
    sentence_dedup_window: int | None = None,
    record_limit: int = 0,
    log_dir: str | None = None,
    nlp_backend: str | None = None,
    nlp_device: str | None = None,
    split_config: str | None = None,
    input_max_chars: int | None = None,
    spacy_model: str | None = None,
    spacy_model_dir: str | None = None,
    stanza_model_dir: str | None = None,
    language: str | None = None,
    corpus_type: str | None = None,
):
    """提取语料中包含指定语言现象的句子

    Args:
        src_path (str): 输入文件或目录（目录则取其中的 *.jsonl）
        tgt_path (str): 输出目录，必须已存在
        filter_config_path (str | list[str]): 一套或多套筛选规则配置文件
        vocab_config_path (str | list[str] | None): 初筛词表文件，None 表示从筛选配置自动推导
        out_name (str | None): 输出文件名（多套规则时作为前缀）
        screen_llm (bool): 是否启用规则命中后的 LLM 筛选；提示语为空时自动跳过（不发请求）
        screen_model (str): LLM 筛选使用的模型配置名
        screen_workers (int | None): LLM 筛选的并发线程数；None = 模型配置 screen_workers 或全局默认
        screen_batch_size (int | None): 每次 LLM 请求的判定项数；None = 模型配置或全局默认
        screen_kind (str | None): 兼容参数：强制指定配置目录名（接受历史别名与自定义目录名）；
            None = 按规则所在配置目录。只能用于单套规则，且必须与规则所属目录一致
        corpus_type (str | None): 配置目录名或历史别名；省略 -f 时按它定位
            config_files/<目录>/extract/dependency_rules.json5，与 -f 都省略时默认 localization
        extract_workers (int): 文本切句的并发线程数
        filter_workers (int): 规则筛选的进程数（0 = 自动，1 = 串行）
        sentence_dedup_window (int | None): 跨文件句子去重窗口；None 取
            config.SENTENCE_DEDUP_WINDOW，0 表示关闭
        record_limit (int): 只读取输入文件的前 X 条记录（按 JSONL 行计，多个文件合计）；
            0 或负数表示不限制
        log_dir (str | None): 筛选日志目录；None = 项目根下的 log/（不存在会自动创建）
        spacy_model_dir (str | None): spaCy 模型目录；None 取 config.SPACY_MODEL_DIR
        language (str | None): 语料语言：ISO 639（1/2/3，如 cmn/eng/jpn、zho/chi）、
            BCP 47（zh-Hans、zh-Hant、zh-CN、en-US）或项目别名（zh/en/ja、中文/英语/日本語 等）；
            None 默认中文（cmn）。决定 Stanza/spaCy 模型与 OMW 词网包，三者自动按语言准备。
    """
    filter_configs = _normalize_paths(filter_config_path) or ([DEFAULT_FILTER_CONFIG] if DEFAULT_FILTER_CONFIG else [])
    vocab_configs = _normalize_paths(vocab_config_path)
    provided_rules = bool(filter_configs)
    raw_requested_type = (
        str(corpus_type).strip()
        if corpus_type is not None and str(corpus_type).strip()
        else None
    )
    requested_type: str | None = None
    if raw_requested_type is not None:
        requested_type = normalize_corpus_type(raw_requested_type)
    project_root = Path(config._PROJECT_ROOT)

    if not filter_configs:
        if requested_type is None:
            requested_type = DEFAULT_CORPUS_TYPE
            raw_requested_type = DEFAULT_CORPUS_TYPE
        profile_dir = resolve_profile(project_root, raw_requested_type)
        candidate = profile_dir / "extract" / "dependency_rules.json5"
        if not candidate.is_file():
            raise FileNotFoundError(
                f"配置目录 {profile_dir.name!r} 缺少规则文件：{candidate}"
            )
        filter_configs = [str(candidate)]

    for path in filter_configs:
        if not Path(path).is_file():
            candidates = sorted(
                p.relative_to(Path(config._PROJECT_ROOT) / "config_files").as_posix()
                for p in (Path(config._PROJECT_ROOT) / "config_files").glob("*/extract/*.json5")
            )
            raise FileNotFoundError(f"找不到筛选配置文件 {path}；config_files 下有：{candidates}")

    if requested_type is not None and provided_rules:
        if len(filter_configs) != 1:
            raise ValueError(
                "--corpus-type 只能与单套 -f/--filter_config_path 同时使用；"
                "多套规则请分别检查各自所属的配置目录"
            )
        # 显式 --corpus-type 必须指向真实存在的配置目录（保留原始输入检查别名冲突）。
        resolve_profile(project_root, raw_requested_type)
        rule_kind = _rule_kind_from_path(filter_configs[0])
        if rule_kind != requested_type:
            raise ValueError(
                f"--corpus-type {corpus_type!r}（规范化为 {requested_type!r}）与规则 "
                f"{filter_configs[0]} 所属配置目录 {rule_kind!r} 不一致"
            )

    # -f 指向项目 config_files/<profile>/ 内的规则必须通过目录与元数据校验。
    _validate_project_rule_profiles(filter_configs)

    normalized_screen_kind: str | None = None
    if screen_kind is not None and str(screen_kind).strip():
        if len(filter_configs) != 1:
            raise ValueError("--screen-kind 只能用于单套规则；多套规则请让程序按各自规则目录处理")
        raw_screen_kind = str(screen_kind).strip()
        try:
            normalized_screen_kind = normalize_corpus_type(raw_screen_kind)
        except ValueError as exc:
            raise ValueError(f"非法的 --screen-kind {screen_kind!r}：{exc}") from exc
        rule_kind = _rule_kind_from_path(filter_configs[0])
        if normalized_screen_kind != rule_kind:
            raise ValueError(
                f"--screen-kind {screen_kind!r}（规范化为 {normalized_screen_kind!r}）"
                f"与规则 {filter_configs[0]} 所属配置目录 {rule_kind!r} 不一致"
            )
        resolve_profile(project_root, raw_screen_kind)
    screen_kind = normalized_screen_kind

    if sentence_dedup_window is None:
        sentence_dedup_window = config.SENTENCE_DEDUP_WINDOW
    sentence_dedup_window = int(sentence_dedup_window)
    if sentence_dedup_window < 0:
        raise ValueError("--sentence-dedup-window 不能为负数；0 表示关闭句子去重")

    record_limit = int(record_limit or 0)
    if record_limit > 0:
        print(
            f"[输入限制] 只处理输入前 {record_limit} 条记录"
            "（按 JSONL 行计，多个输入文件合计）"
        )

    backend = str(nlp_backend or config.NLP_BACKEND or "stanza").lower()
    if backend == "ltp":
        raise ValueError(
            "旧 --nlp-backend ltp 链路及其 LTP/SDP 提取器已移除；"
            "请使用 --nlp-backend stanza 或 spacy，并改用 config_files/<目录>/extract/dependency_rules.json5"
        )
    if backend not in {"stanza", "spacy"}:
        raise ValueError(f"未知 --nlp-backend {backend!r}；可选 stanza、spacy")

    _run_new_backend(
        src_path,
        tgt_path,
        filter_configs,
        vocab_configs,
        out_name,
        screen_llm=screen_llm,
        screen_model=screen_model,
        screen_workers=screen_workers,
        screen_batch_size=screen_batch_size,
        screen_kind=screen_kind,
        sentence_dedup_window=sentence_dedup_window,
        record_limit=record_limit,
        nlp_backend=backend,
        nlp_device=nlp_device,
        split_config=split_config,
        input_max_chars=input_max_chars,
        log_dir=log_dir,
        spacy_model=spacy_model,
        spacy_model_dir=spacy_model_dir,
        stanza_model_dir=stanza_model_dir,
        language=language,
    )
    return None

