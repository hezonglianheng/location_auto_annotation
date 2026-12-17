# encoding: utf8
"""extract 新链路调度：预分块 → 后端分析 → 规则选择 → 拒绝/主文件发布。"""

from __future__ import annotations

import json
from collections import OrderedDict
from pathlib import Path
from typing import Any, Iterable

import jsonlines

from utils.settings import config
from utils.corpus import language_check
from utils.corpus.corpus_metadata import normalize_corpus_type
from extract.llm_screen import candidate_screening
from extract import records as record_schema
from extract.role_extract.dependency_rules import DependencyRuleEngine
from extract.lexeme_check.semantic_gate import HowNetUnavailable
from extract.record_limit import RecordBudget, iter_with_budget
from extract.rejection_report import (
    JsonlTempWriter,
    RejectedEvent,
    TextTempWriter,
    file_sha256,
    new_run_id,
    plan_extract_artifacts,
)
from extract.role_extract.rule_config import (
    RuleConfigError,
    RuleSet,
    SplitConfig,
    load_rule_set,
    load_split_config_for,
    profile_dir_for_rule,
)
from extract.role_extract.spatial_selection import select_for_anchor
from utils.pipeline.file_paths import collect_jsonl_inputs
from syntax_backend.cache import SyntaxService
from syntax_backend.spacy_bridge import to_spacy_doc
from syntax_backend.types import (
    BackendSettings,
    ParsedSentence,
    SelectionResult,
    TextBlock,
    TokenizedSentence,
)


def _settings_from_config(overrides: dict[str, Any] | None = None) -> BackendSettings:
    values = {
        "backend": config.NLP_BACKEND,
        "device": config.NLP_DEVICE,
        "language": config.STANZA_LANG,
        "model_dir": config.STANZA_MODEL_DIR,
        "model_name": config.SPACY_MODEL,
        "spacy_model_dir": config.SPACY_MODEL_DIR,
        "package": config.STANZA_PACKAGE,
        "batch_size": config.NLP_BATCH_SIZE,
        "language_tag": None,
        "language_explicit": False,
    }
    explicit = {
        key: value for key, value in (overrides or {}).items() if value is not None
    }
    values.update(explicit)
    raw_iso = explicit.get("iso_language")
    if raw_iso:
        iso3 = language_check.normalize_language(raw_iso)
        profile = language_check.language_profile(iso3)
        values["iso_language"] = iso3
        # 语言是资源选择的主键：未显式覆盖后端语言/模型时按语言档案取默认值。
        if "language" not in explicit:
            values["language"] = profile.stanza_code
        if str(values.get("backend") or "").lower() == "spacy" and "model_name" not in explicit:
            values["model_name"] = profile.spacy_model
    else:
        try:
            values["iso_language"] = language_check.normalize_language(values.get("language"))
        except ValueError:
            values["iso_language"] = None
    return BackendSettings(**values)


def _has_new_rules(path: Path) -> bool:
    return path.name.endswith("dependency_rules.json5")


def _kind_key(kind: str | None) -> str:
    """把规则/命令行里的语料配置标识统一成规范目录名（支持自定义目录）。"""
    return normalize_corpus_type(kind)


def _validate_rule_kinds(rule_sets: list[RuleSet]) -> None:
    """执行入口拒绝空标识或非法目录名；自定义配置目录名是合法标识。"""
    for rule_set in rule_sets:
        kind = getattr(rule_set, "kind", None)
        if not isinstance(kind, str) or not kind.strip():
            raise RuleConfigError(
                f"规则 {getattr(rule_set, 'path', '?')} 缺少非空的语料配置标识"
            )
        try:
            _kind_key(kind)
        except ValueError as exc:
            raise RuleConfigError(
                f"规则 {getattr(rule_set, 'path', '?')} 的语料配置目录名非法："
                f"{kind!r}（{exc}）"
            ) from exc


def _split_configs_by_kind(
    rule_sets: list[RuleSet],
    *,
    split_cfgs: dict[str, SplitConfig] | None = None,
    split_cfg: SplitConfig | None = None,
) -> dict[str, SplitConfig]:
    """确定每类语料实际使用的切分配置

    优先级为「类型映射项 > 旧单对象回退 > 类型默认表」。显式映射项对两类语料都生效；
    旧 ``split_cfg`` 单对象在混合运行时只覆盖 localization，避免旧调用把方位词切分规则
    带进趋向动词。类型默认表缺失时返回空配置（见 load_split_config_for）。
    规则文件位于项目外配置目录时使用该目录自身的 split_rules.json5，避免混用当前项目材料。
    """
    kinds = list(dict.fromkeys(_kind_key(rule_set.kind) for rule_set in rule_sets))
    explicit: dict[str, SplitConfig] = {}
    for key, value in (split_cfgs or {}).items():
        canonical_key = _kind_key(key)
        if canonical_key in explicit:
            raise ValueError(f"split_cfgs 在规范化后出现重复配置标识：{canonical_key!r}")
        explicit[canonical_key] = value
    profile_dirs: dict[str, Path] = {}
    for rule_set in rule_sets:
        rule_path = getattr(rule_set, "path", None)
        if rule_path is not None:
            profile_dirs.setdefault(_kind_key(rule_set.kind), profile_dir_for_rule(rule_path))
    result: dict[str, SplitConfig] = {}

    def load_default(kind: str) -> SplitConfig:
        profile_dir = profile_dirs.get(kind)
        if profile_dir is not None and not is_profile_in_project(profile_dir):
            return load_split_config_for(kind, profile_dir=profile_dir)
        return load_split_config_for(kind)

    for kind in kinds:
        if kind in explicit:
            result[kind] = explicit[kind]
        elif split_cfg is not None:
            if len(kinds) == 1 or kind == "localization":
                result[kind] = split_cfg
            else:
                result[kind] = load_default(kind)
        else:
            result[kind] = load_default(kind)
    return result


def is_profile_in_project(profile_dir: Path) -> bool:
    """该配置目录是否位于当前项目根的 config_files/ 下。"""
    from utils.settings import config

    root = Path(config._PROJECT_ROOT).resolve()
    try:
        resolved = Path(profile_dir).resolve()
        resolved.relative_to(root / "config_files")
    except (OSError, ValueError):
        return False
    return True


def _service_split_hash(service) -> str | None:
    """注入服务的实际切分配置 hash；没有该契约（测试桩）时返回 None"""
    split_cfg = getattr(service, "split_cfg", None)
    return getattr(split_cfg, "split_hash", None)


def _family_names(rule_sets: list[RuleSet], paths: list[Path], kind: str | None) -> list[str]:
    if kind:
        if len(rule_sets) != 1:
            raise RuleConfigError("--screen-kind 只能用于单套规则")
        try:
            normalized = _kind_key(kind)
        except ValueError as exc:
            raise RuleConfigError(f"非法的语料配置标识 {kind!r}：{exc}") from exc
        rule_kind = _kind_key(rule_sets[0].kind)
        if normalized != rule_kind:
            raise RuleConfigError(
                f"--screen-kind {kind!r}（{normalized}）与规则所属配置目录 "
                f"{rule_kind!r} 不一致"
            )
        return [normalized]
    names: list[str] = []
    for rule_set, path in zip(rule_sets, paths):
        try:
            names.append(_kind_key(rule_set.kind))
        except ValueError as exc:
            raise RuleConfigError(
                f"规则 {path} 的语料配置目录名非法：{rule_set.kind!r}（{exc}）"
            ) from exc
    if len(set(names)) != len(names):
        raise RuleConfigError(
            f"多套规则产生重复 family 名 {names}；请分别指定不同 --out-name 或只运行一类"
        )
    return names


def _default_gate(
    kind: str, *, language: str | None = None, profile_dir: Path | None = None
):
    from extract.lexeme_check import semantic_gate

    normalized = language_check.normalize_language(language or language_check.DEFAULT_LANGUAGE)
    return semantic_gate.WordNetGate(
        kind, language=normalized, profile_dir=profile_dir
    )


def _jsonable_event(payload: dict) -> dict:
    """把预分块拒绝事件里的 SourceRef 转成可写 JSON 的字典。"""
    result = dict(payload)
    source = result.get("source")
    if not isinstance(source, (dict, type(None))):
        from dataclasses import asdict

        result["source"] = asdict(source)
    return result


def _role_record(role, index_map: dict[int, int] | None = None) -> dict | None:
    """兼容旧调用名；实现收归 ``extract.records.role_record``。"""
    return record_schema.role_record(role, index_map)


def _candidate_record(
    candidate, index_map: dict[int, int] | None = None
) -> dict:
    """旧 v2 候选字典，仅供历史调用方；v3 由 ``_sentence_record`` 生成。"""
    event_optional = candidate.requirements.get("event", False) is False
    anchor_index = candidate.anchor.index
    if index_map is not None:
        anchor_index = index_map[anchor_index]
    return {
        "index": anchor_index,
        "word": candidate.anchor.word,
        "keep": True,
        "status": "selected",
        "figure": _role_record(candidate.figure, index_map),
        "ground": _role_record(candidate.ground, index_map),
        "event": _role_record(candidate.event, index_map),
        "verb_optional": event_optional,
        "requirements": dict(candidate.requirements),
        "selected_rule": candidate.rule_id,
        "selected_variant": candidate.variant_id,
        "candidate_id": candidate.candidate_id,
    }


def _candidate_error(result, backend: str) -> dict | None:
    for attempt in result.attempts:
        stage = attempt.get("stage")
        reason = attempt.get("reason")
        if isinstance(stage, str) and isinstance(reason, str):
            return {"stage": stage, "reason": reason}
    return None


def _sentence_record(
    unit: TokenizedSentence,
    parsed: ParsedSentence,
    rule_set: RuleSet,
    selections,
    backend: str = "stanza",
) -> dict:
    """把一次句法分析的全部锚点写成一条 v3 记录（含未通过前序的候选）。"""
    lexical = [token for token in parsed.tokens if not token.is_space]
    index_map = {token.i: index for index, token in enumerate(lexical)}
    filter_methods: list[str] = []
    candidates: list[dict] = []
    for result in selections:
        token_index = index_map[result.anchor.index]
        token = parsed.tokens[result.anchor.index]
        if result.status == "error":
            evidence = record_schema.stage_evidence(result, index_map, backend)
            structured = any("candidate_id" in attempt for attempt in result.attempts)
            role_extract = evidence["role_extract"] if structured else {
                "status": "skip",
                "tools": backend,
                "roles": {},
                "rule": {},
            }
            candidate = {
                "index": len(candidates) + 1,
                "word": result.anchor.word,
                "token_index": token_index,
                "span": [token.start, token.end],
                "role_extract": role_extract,
                "lexeme_check": evidence["lexeme_check"],
                "screening": candidate_screening.new_screening(
                    status="skip", reason="前序步骤发生工程异常，未送 LLM"
                ),
                "attempts": evidence["attempts"],
            }
            error = _candidate_error(result, backend)
            if error is not None:
                candidate["error"] = error
            candidates.append(candidate)
            continue
        evidence = record_schema.stage_evidence(result, index_map, backend)
        if evidence["role_extract"]["status"] == "pass" and evidence["lexeme_check"]["status"] == "pass":
            screening = candidate_screening.new_screening(status="no_llm")
        else:
            screening = candidate_screening.new_screening(
                status="skip", reason="前序步骤未通过，未送 LLM"
            )
        candidates.append(
            {
                "index": len(candidates) + 1,
                "word": result.anchor.word,
                "token_index": token_index,
                "span": [token.start, token.end],
                "role_extract": evidence["role_extract"],
                "lexeme_check": evidence["lexeme_check"],
                "screening": screening,
                "attempts": evidence["attempts"],
            }
        )
        if result.status == "selected" and result.selected is not None:
            if result.selected.rule_id not in filter_methods:
                filter_methods.append(result.selected.rule_id)

    candidates.sort(key=lambda item: item["token_index"])
    for order, candidate in enumerate(candidates, start=1):
        candidate["index"] = order
    source_file = unit.source.source_file
    if not Path(source_file).is_absolute():
        source_file = str(Path(source_file).resolve())
    try:
        record_kind = normalize_corpus_type(rule_set.kind)
    except ValueError:
        record_kind = rule_set.kind
    return {
        "version": record_schema.program_version(),
        "schema_version": record_schema.SCHEMA_VERSION,
        "kind": record_kind,
        "sentence": unit.text,
        "tokens": [token.text for token in lexical],
        "sources": {
            "source_file": source_file,
            "source_line_no": unit.source.source_line_no,
            "source_document_no": unit.source.source_document_no,
            "sentence_span": list(unit.article_span),
        },
        "filter_methods": filter_methods,
        "candidates": candidates,
    }


def _sentence_rejection(unit: TokenizedSentence, attempts: list[dict], reason: str) -> dict:
    return RejectedEvent(
        scope="sentence",
        status="rejected",
        reason=reason,
        source=unit.source,
        article_span=unit.article_span,
        sentence_no=unit.sentence_no,
        attempts=attempts,
        detail="所有锚点均未通过规则/语义检查",
    ).to_dict()


def run_extraction(
    src_path: str,
    filter_config_paths: list[str],
    output_paths: list[str],
    vocabs: Iterable[str] | None = None,
    *,
    settings: BackendSettings | None = None,
    split_cfg: SplitConfig | None = None,
    split_cfgs: dict[str, SplitConfig] | None = None,
    service: SyntaxService | None = None,
    services: dict[str, Any] | None = None,
    gates: dict[str, Any] | None = None,
    screeners: dict[str, Any] | None = None,
    kind: str | None = None,
    dedup_window: int | None = None,
    input_max_chars: int | None = None,
    record_limit: int | None = None,
    length_lower: int | None = None,
    length_upper: int | None = None,
    extra_inputs: Iterable[str | Path] | None = None,
    stats: dict[str, Any] | None = None,
) -> dict:
    """运行新链路；调用方负责 LLM 筛选器与语义闸门注入。"""
    if len(filter_config_paths) != len(output_paths):
        raise ValueError("规则配置数与输出路径数不一致")
    paths = [Path(path) for path in filter_config_paths]
    for path in paths:
        if not _has_new_rules(path):
            raise RuleConfigError(
                f"{path} 是旧 LTP/SDP 规则文件；旧 LTP 链路已移除，"
                "请使用 dependency_rules.json5 与 stanza/spacy 后端。"
            )
    rule_sets = [load_rule_set(path) for path in paths]
    _validate_rule_kinds(rule_sets)
    families = _family_names(rule_sets, paths, kind)
    normalized_screeners = None
    if screeners is not None:
        normalized_screeners = {}
        for key, value in screeners.items():
            canonical_key = _kind_key(key)
            if canonical_key in normalized_screeners:
                raise ValueError(f"screeners 在规范化后出现重复配置标识：{canonical_key!r}")
            normalized_screeners[canonical_key] = value
    screeners = normalized_screeners

    settings = settings or _settings_from_config()
    split_by_kind = _split_configs_by_kind(
        rule_sets, split_cfgs=split_cfgs, split_cfg=split_cfg
    )

    if services is not None:
        injected = {}
        for key, value in services.items():
            canonical_key = _kind_key(key)
            if canonical_key in injected:
                raise ValueError(f"services 在规范化后出现重复配置标识：{canonical_key!r}")
            injected[canonical_key] = value
        missing = [kind for kind in split_by_kind if kind not in injected]
        if missing:
            raise ValueError(f"services 缺少语料类型 {missing} 的句法服务")
        for kind, expected in split_by_kind.items():
            actual = _service_split_hash(injected[kind])
            if actual is None:
                raise ValueError(
                    f"services[{kind!r}] 必须通过 split_cfg 声明实际切分配置，"
                    "否则无法确认注入服务与本次切分配置一致"
                )
            if actual != expected.split_hash:
                raise ValueError(
                    f"services[{kind!r}] 的切分配置与本次规则不一致："
                    f"实际 {actual}，预期 {expected.split_hash}"
                )
        family_services = [injected[_kind_key(rule_set.kind)] for rule_set in rule_sets]
        unique_services = list({id(item): item for item in family_services}.values())
    elif service is not None:
        # 旧调用形状：单类型（或所有类型恰好共用同一份切分配置）时继续复用注入的服务。
        expected_hashes = {cfg.split_hash for cfg in split_by_kind.values()}
        if len(expected_hashes) > 1:
            raise ValueError(
                "混合语料类型需要不同的分词修正配置；请用 services=... 分别注入每类服务，"
                "不要把同一个 service 同时用于方位词与趋向动词"
            )
        actual = _service_split_hash(service)
        if actual is not None and actual not in expected_hashes:
            raise ValueError(
                "注入 service 的切分配置与本次语料类型不一致："
                f"实际 {actual}，预期 {next(iter(expected_hashes))}"
            )
        family_services = [service for _ in rule_sets]
        unique_services = [service]
    else:
        # 同一份切分配置可共用一个服务；不同配置各自缓存。后端只建一份、按顺序复用。
        unique_cfgs: dict[str, SplitConfig] = {}
        for rule_set in rule_sets:
            cfg = split_by_kind[_kind_key(rule_set.kind)]
            unique_cfgs.setdefault(cfg.split_hash, cfg)
        service_by_hash: dict[str, SyntaxService] = {}
        shared_backend = None
        for split_hash, cfg in unique_cfgs.items():
            if shared_backend is None:
                svc = SyntaxService(settings, cfg)
                if len(unique_cfgs) > 1:
                    shared_backend = svc.backend
            else:
                svc = SyntaxService(settings, cfg, backend=shared_backend)
            service_by_hash[split_hash] = svc
        family_services = [
            service_by_hash[split_by_kind[_kind_key(rule_set.kind)].split_hash]
            for rule_set in rule_sets
        ]
        unique_services = list(service_by_hash.values())

    artifact_plans = [plan_extract_artifacts(path) for path in output_paths]
    all_outputs = [item for plan in artifact_plans for item in plan]
    input_files = collect_jsonl_inputs(src_path, all_outputs)
    from utils.pipeline.file_paths import validate_output_paths

    split_paths = sorted(
        {cfg.path for cfg in split_by_kind.values() if cfg.path is not None},
        key=str,
    )
    metadata_paths = []
    for rule_path in paths:
        candidate = profile_dir_for_rule(rule_path) / "config.json5"
        if candidate.is_file():
            metadata_paths.append(candidate)
    validate_output_paths(
        list(input_files)
        + paths
        + metadata_paths
        + [Path(p) for p in _referenced_inputs(rule_sets)]
        + [Path(path) for path in split_paths]
        + [Path(path) for path in (extra_inputs or ())],
        all_outputs,
    )

    stats = stats if stats is not None else {}
    for key, default in {
        "input_blocks": 0,
        "oversized_blocks": 0,
        "sentences": 0,
        "anchors": 0,
        "rules_attempted": 0,
        "candidates_checked": 0,
        "selected_anchors": 0,
        "rejected_anchors": 0,
        "error_units": 0,
        "written_sentences": 0,
        "program_selected": 0,
        "duplicate_sentences": 0,
        "filtered_sentences": 0,
        "zero_anchor_sentences": 0,
    }.items():
        stats.setdefault(key, default)

    main_writers = [JsonlTempWriter(plan[0]) for plan in artifact_plans]
    rejected_writers = [JsonlTempWriter(plan[1]) for plan in artifact_plans]
    manifest_writers = [TextTempWriter(plan[2]) for plan in artifact_plans]
    run_id = new_run_id()
    gate_cache: dict[str, Any] = {}
    normalized_gates = None
    if gates is not None:
        normalized_gates = {}
        for key, value in gates.items():
            canonical_key = _kind_key(key)
            if canonical_key in normalized_gates:
                raise ValueError(f"gates 在规范化后出现重复配置标识：{canonical_key!r}")
            normalized_gates[canonical_key] = value
    try:
        engines = []
        spacy_lang = language_check.language_profile(
            settings.iso_language or settings.language
        ).spacy_lang
        for rule_set in rule_sets:
            try:
                import spacy

                vocab = spacy.blank(spacy_lang).vocab
            except Exception:
                from spacy.vocab import Vocab

                vocab = Vocab()
            engines.append(DependencyRuleEngine(rule_set, settings.backend, vocab))

        dedup: OrderedDict[str, None] = OrderedDict()
        window = (
            int(config.SENTENCE_DEDUP_WINDOW if dedup_window is None else dedup_window)
        )
        batch: list[TextBlock] = []
        family_candidate_counts = [
            {"total": 0, "sentences": 0, "by_screening_status": {}} for _ in rule_sets
        ]

        def gate_for(rule_set: RuleSet):
            kind = _kind_key(rule_set.kind)
            if normalized_gates is not None and kind in normalized_gates:
                return normalized_gates[kind]
            if kind not in gate_cache:
                profile_dir = profile_dir_for_rule(rule_set.path)
                gate_cache[kind] = _default_gate(
                    rule_set.kind,
                    language=settings.iso_language or settings.language,
                    profile_dir=None if is_profile_in_project(profile_dir) else profile_dir,
                )
            return gate_cache[kind]

        # 启动阶段就准备语义资源（缺词网会在这里下载），避免处理到一半才失败。
        # 注入闸门的测试/离线运行不会触发下载。
        for rule_set in rule_sets:
            gate_for(rule_set)

        def emit_rejection(payload: dict, family_index: int | None = None) -> None:
            if family_index is not None:
                rejected_writers[family_index].write(payload)
                return
            for writer in rejected_writers:
                writer.write(payload)

        def flush_blocks(blocks: list[TextBlock]) -> None:
            if not blocks:
                return
            from extract.sentence_split import sentence_allowed

            units = unique_services[0].backend.segment(blocks)
            allowed_units: list[TokenizedSentence] = []
            for unit in units:
                allowed, length_reason = sentence_allowed(
                    unit.text,
                    int(config.SENTENCE_LEN_LOWER_BOUND if length_lower is None else length_lower),
                    int(config.SENTENCE_LEN_UPPER_BOUND if length_upper is None else length_upper),
                    language=settings.iso_language,
                )
                if not allowed:
                    stats["filtered_sentences"] += 1
                    emit_rejection(
                        RejectedEvent(
                            scope="sentence",
                            status="rejected",
                            reason=str(length_reason or "sentence_filtered"),
                            source=unit.source,
                            article_span=unit.article_span,
                            sentence_no=unit.sentence_no,
                            detail=f"最终句长/字符过滤未通过：{length_reason}",
                        ).to_dict()
                    )
                    continue
                allowed_units.append(unit)
            parsed_by_service: dict[int, list] = {}
            if allowed_units:
                for svc in unique_services:
                    parsed_by_service[id(svc)] = svc.analyze_units(allowed_units)
            for unit_index, unit in enumerate(allowed_units):
                if window > 0:
                    key = unit.text.strip()
                    if key in dedup:
                        stats["duplicate_sentences"] += 1
                        dedup.move_to_end(key)
                        continue
                    dedup[key] = None
                    while len(dedup) > window:
                        dedup.popitem(last=False)
                stats["sentences"] += 1
                for family_index, (rule_set, engine, family) in enumerate(
                    zip(rule_sets, engines, families)
                ):
                    parsed = parsed_by_service[id(family_services[family_index])][unit_index]
                    try:
                        doc = to_spacy_doc(parsed, engine.vocab)
                        anchors = engine.find_anchors(doc)
                        stats["anchors"] += len(anchors)
                    except HowNetUnavailable:
                        raise
                    except Exception as exc:  # noqa: BLE001 —— 发现锚点前的整句失败
                        stats["error_units"] += 1
                        emit_rejection(
                            RejectedEvent(
                                scope="sentence",
                                status="error",
                                reason="analysis_error",
                                source=unit.source,
                                article_span=unit.article_span,
                                sentence_no=unit.sentence_no,
                                detail=repr(exc),
                            ).to_dict(),
                            family_index,
                        )
                        continue
                    selections = []
                    for anchor in anchors:
                        try:
                            result = select_for_anchor(
                                anchor,
                                engine,
                                doc,
                                gate_for(rule_set),
                                kind=_kind_key(rule_set.kind),
                            )
                        except HowNetUnavailable:
                            raise
                        except Exception as exc:  # noqa: BLE001 —— 单锚点故障隔离
                            stats["error_units"] += 1
                            result = SelectionResult(
                                anchor=anchor,
                                status="error",
                                attempts=({"stage": "role_extract", "reason": repr(exc)},),
                            )
                            emit_rejection(
                                RejectedEvent(
                                    scope="anchor",
                                    status="error",
                                    reason="analysis_error",
                                    source=unit.source,
                                    article_span=unit.article_span,
                                    sentence_no=unit.sentence_no,
                                    anchor={
                                        "index": anchor.index,
                                        "word": anchor.word,
                                        "kind": anchor.kind,
                                    },
                                    detail=repr(exc),
                                ).to_dict(),
                                family_index,
                            )
                        selections.append(result)
                        stats["rules_attempted"] += len(result.attempts)
                        stats["candidates_checked"] += sum(
                            1 for attempt in result.attempts if "candidate_id" in attempt
                        )
                    if not selections:
                        stats["zero_anchor_sentences"] += 1
                        emit_rejection(
                            RejectedEvent(
                                scope="sentence",
                                status="rejected",
                                reason="no_anchor",
                                source=unit.source,
                                article_span=unit.article_span,
                                sentence_no=unit.sentence_no,
                                detail="句中未发现词表锚点",
                            ).to_dict(),
                            family_index,
                        )
                        continue

                    selected = [item for item in selections if item.status == "selected"]
                    failed = [item for item in selections if item.status == "rejected"]
                    stats["selected_anchors"] += len(selected)
                    stats["rejected_anchors"] += len(failed)
                    if not selected and failed:
                        emit_rejection(
                            _sentence_rejection(
                                unit,
                                [attempt for item in selections for attempt in item.attempts],
                                "no_selected_anchor",
                            ),
                            family_index,
                        )
                    elif selected:
                        for result in failed:
                            emit_rejection(
                                RejectedEvent(
                                    scope="anchor",
                                    status="rejected",
                                    reason="no_candidate_passed",
                                    source=unit.source,
                                    article_span=unit.article_span,
                                    sentence_no=unit.sentence_no,
                                    anchor={
                                        "index": result.anchor.index,
                                        "word": result.anchor.word,
                                        "kind": result.anchor.kind,
                                    },
                                    attempts=list(result.attempts),
                                ).to_dict(),
                                family_index,
                            )
                    record = _sentence_record(
                        unit,
                        parsed,
                        rule_set,
                        selections,
                        backend=str(settings.backend).strip().lower(),
                    )
                    record_schema.validate_record(record)
                    screener = screeners.get(family) if screeners else None
                    candidate_screening.screen_candidates([record], screener)
                    record_schema.validate_record(record)
                    counts = family_candidate_counts[family_index]
                    counts["sentences"] += 1
                    for candidate in record["candidates"]:
                        counts["total"] += 1
                        status = candidate["screening"]["status"]
                        counts["by_screening_status"][status] = (
                            counts["by_screening_status"].get(status, 0) + 1
                        )
                    if selected:
                        stats["program_selected"] += 1
                    main_writers[family_index].write(record)
                    stats["written_sentences"] += 1

        record_budget = RecordBudget(record_limit)
        for input_file in input_files:
            if record_budget.exhausted:
                break
            with jsonlines.open(input_file) as reader:
                for line_no, obj in enumerate(
                    iter_with_budget(reader, record_budget), start=1
                ):
                    content = obj.get("content", "") if isinstance(obj, dict) else ""
                    from syntax_backend.types import SourceRef

                    source = SourceRef(
                        source_file=str(input_file.resolve()),
                        source_line_no=line_no,
                        source_document_no=None,
                    )
                    from extract.sentence_split import iter_preblocks

                    for block in iter_preblocks(content, source, max_chars=input_max_chars):
                        stats["input_blocks"] += 1
                        if isinstance(block, dict):
                            stats["oversized_blocks"] += 1
                            emit_rejection(_jsonable_event(block))
                            continue
                        if vocabs and not any(vocab in block.text for vocab in vocabs):
                            continue
                        batch.append(block)
                        if len(batch) >= max(1, int(config.FILTER_BATCH_SIZE)):
                            flush_blocks(batch)
                            batch = []
        flush_blocks(batch)

        for writer in main_writers + rejected_writers:
            writer.close()

        # 先发布主文件与拒绝明细，manifest 最后发布并记录哈希。
        for main_writer, rejected_writer in zip(main_writers, rejected_writers):
            main_writer.publish()
            rejected_writer.publish()

        for index, (plan, main_writer, rejected_writer, manifest_writer, rule_set) in enumerate(
            zip(artifact_plans, main_writers, rejected_writers, manifest_writers, rule_sets)
        ):
            family_split = split_by_kind[_kind_key(rule_set.kind)]
            family_service = family_services[index]
            manifest = {
                "run_id": run_id,
                "schema_version": record_schema.SCHEMA_VERSION,
                "backend": settings.backend,
                "settings": settings.fingerprint_payload(),
                "analysis_signature": getattr(family_service, "namespace", None),
                "family": families[index],
                "candidate_counts": family_candidate_counts[index],
                "rules": [
                    {
                        "path": str(path),
                        "kind": _kind_key(rule_set.kind),
                        "hash": rule_set.rule_hash,
                    }
                    for path, rule_set in zip(paths, rule_sets)
                ],
                "split_hash": family_split.split_hash,
                "split_config": str(family_split.path) if family_split.path is not None else None,
                "stats": dict(stats),
                "main": str(plan[0]),
                "main_sha256": file_sha256(plan[0]),
                "rejected": str(plan[1]),
                "rejected_sha256": file_sha256(plan[1]),
            }
            manifest_writer.write(json.dumps(manifest, ensure_ascii=False, indent=2))
            manifest_writer.publish()
        stats["manifest_paths"] = [str(plan[2]) for plan in artifact_plans]
        stats["run_id"] = run_id
        return stats
    except Exception:
        for writer in main_writers + rejected_writers:
            writer.abort()
        for writer in manifest_writers:
            writer.abort()
        raise


def _referenced_inputs(rule_sets: list[RuleSet]) -> list[Path]:
    result: list[Path] = []
    for rule_set in rule_sets:
        result.extend(rule_set.referenced_paths)
    return result
