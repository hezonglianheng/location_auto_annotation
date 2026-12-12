# encoding: utf8
"""extract 新链路调度：预分块 → 后端分析 → 规则选择 → 拒绝/主文件发布。"""

from __future__ import annotations

import json
from collections import OrderedDict
from pathlib import Path
from typing import Any, Iterable

import jsonlines

import config
from extract.dependency_rules import DependencyRuleEngine
from extract.localization_grounding import HowNetUnavailable
from extract.record_limit import RecordBudget, iter_with_budget
from extract.rejection_report import (
    JsonlTempWriter,
    RejectedEvent,
    TextTempWriter,
    file_sha256,
    new_run_id,
    plan_extract_artifacts,
)
from extract.rule_config import (
    RuleConfigError,
    RuleSet,
    SplitConfig,
    load_rule_set,
    load_split_config_for,
)
from extract.spatial_selection import select_for_anchor
from file_paths import collect_jsonl_inputs
from syntax_backend.cache import SyntaxService
from syntax_backend.spacy_bridge import to_spacy_doc
from syntax_backend.types import BackendSettings, ParsedSentence, TextBlock, TokenizedSentence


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
    }
    explicit = {
        key: value for key, value in (overrides or {}).items() if value is not None
    }
    values.update(explicit)
    raw_iso = explicit.get("iso_language")
    if raw_iso:
        iso3 = config.normalize_language(raw_iso)
        profile = config.language_profile(iso3)
        values["iso_language"] = iso3
        # 语言是资源选择的主键：未显式覆盖后端语言/模型时按语言档案取默认值。
        if "language" not in explicit:
            values["language"] = profile.stanza_code
        if str(values.get("backend") or "").lower() == "spacy" and "model_name" not in explicit:
            values["model_name"] = profile.spacy_model
    else:
        try:
            values["iso_language"] = config.normalize_language(values.get("language"))
        except ValueError:
            values["iso_language"] = None
    return BackendSettings(**values)


def _has_new_rules(path: Path) -> bool:
    return path.name.endswith("dependency_rules.json5")


def _kind_key(kind: str | None) -> str:
    """把规则/命令行里的语料类型统一成配置目录名（localization/direction）。"""
    from corpus_metadata import CORPUS_TYPE_DIRS, normalize_corpus_type

    return CORPUS_TYPE_DIRS[normalize_corpus_type(kind)]


def _validate_rule_kinds(rule_sets: list[RuleSet]) -> None:
    """加载器不校验类型目录，执行入口在这里拒绝无法识别的规则目录。"""
    for rule_set in rule_sets:
        try:
            _kind_key(rule_set.kind)
        except ValueError as exc:
            raise RuleConfigError(
                f"规则 {rule_set.path} 的语料类型无法从所在目录识别："
                f"{rule_set.kind!r}；请把规则放到 localization/ 或 direction/ 目录下"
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
    """
    kinds = list(dict.fromkeys(_kind_key(rule_set.kind) for rule_set in rule_sets))
    explicit = {_kind_key(key): value for key, value in (split_cfgs or {}).items()}
    result: dict[str, SplitConfig] = {}
    for kind in kinds:
        if kind in explicit:
            result[kind] = explicit[kind]
        elif split_cfg is not None:
            if len(kinds) == 1 or kind == "localization":
                result[kind] = split_cfg
            else:
                result[kind] = load_split_config_for(kind)
        else:
            result[kind] = load_split_config_for(kind)
    return result


def _service_split_hash(service) -> str | None:
    """注入服务的实际切分配置 hash；没有该契约（测试桩）时返回 None"""
    split_cfg = getattr(service, "split_cfg", None)
    return getattr(split_cfg, "split_hash", None)


def _family_names(rule_sets: list[RuleSet], paths: list[Path], kind: str | None) -> list[str]:
    if kind:
        if len(rule_sets) != 1:
            raise RuleConfigError("--nlp-kind 只能用于单套规则")
        return [kind]
    names: list[str] = []
    for rule_set, path in zip(rule_sets, paths):
        names.append(rule_set.kind)
    if len(set(names)) != len(names):
        raise RuleConfigError(
            f"多套规则产生重复 family 名 {names}；请分别指定不同 --out-name 或只运行一类"
        )
    return names


def _default_gate(kind: str, *, language: str | None = None):
    from extract import semantic_gate

    normalized = config.normalize_language(language or config.DEFAULT_LANGUAGE)
    return semantic_gate.WordNetGate(kind, language=normalized)


def _jsonable_event(payload: dict) -> dict:
    """把预分块拒绝事件里的 SourceRef 转成可写 JSON 的字典。"""
    result = dict(payload)
    source = result.get("source")
    if not isinstance(source, (dict, type(None))):
        from dataclasses import asdict

        result["source"] = asdict(source)
    return result


def _role_record(role, index_map: dict[int, int] | None = None) -> dict | None:
    if role is None:
        return None
    indices = list(role.token_indices)
    head = role.head_index
    if index_map is not None:
        indices = [index_map[index] for index in indices]
        head = index_map[head]
    return {
        "index": head,
        "head_index": head,
        "word": role.word,
        "lemma": getattr(role, "lemma", None) or role.word,
        "upos": getattr(role, "upos", None) or "",
        "token_indices": indices,
        "char_spans": [list(span) for span in role.char_spans],
        "phrase": role.phrase,
    }


def _candidate_record(candidate, index_map: dict[int, int] | None = None) -> dict:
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


def _selected_record(
    unit: TokenizedSentence,
    parsed: ParsedSentence,
    rule_set: RuleSet,
    selections,
    gate_used: bool,
) -> dict:
    anchor_nodes = []
    candidates = []
    filter_methods: list[str] = []
    attempts = []
    lexical = [token for token in parsed.tokens if not token.is_space]
    index_map = {token.i: index for index, token in enumerate(lexical)}
    for result in selections:
        attempts.extend(result.attempts)
        if result.status != "selected" or result.selected is None:
            continue
        anchor_nodes.append(
            {
                "index": index_map[result.anchor.index],
                "word": result.anchor.word,
                "children": [],
                "char_spans": [
                    [
                        parsed.tokens[result.anchor.index].start,
                        parsed.tokens[result.anchor.index].end,
                    ]
                ],
            }
        )
        candidates.append(_candidate_record(result.selected, index_map))
        if result.selected.rule_id not in filter_methods:
            filter_methods.append(result.selected.rule_id)
    block_key = (
        "direction_grounding"
        if rule_set.kind == "direction"
        else "localization_grounding"
    )
    provider = getattr(gate_used, "provider_name", None) or (
        "semantic" if gate_used else "structural"
    )
    uncertain = any(
        attempt.get("uncertain")
        for result in selections
        for attempt in result.attempts
        if attempt.get("ok")
    )
    record = {
        "extract_schema_version": config.EXTRACT_SCHEMA_VERSION,
        "sentence": [token.text for token in lexical],
        "raw_sentence": unit.text,
        "source_file": unit.source.source_file,
        "source_line_no": unit.source.source_line_no,
        "source_document_no": unit.source.source_document_no,
        "sentence_span": list(unit.article_span),
        "filter_methods": filter_methods,
        "match_tree": anchor_nodes,
        block_key: {
            "source": provider,
            "valid": True,
            "uncertain": uncertain,
            "candidates": candidates,
        },
        "extraction": {
            "schema_version": config.EXTRACT_SCHEMA_VERSION,
            "attempts": attempts,
            "anchors": len(selections),
            "selected": len(candidates),
        },
    }
    return record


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
    stats: dict[str, Any] | None = None,
) -> dict:
    """运行新链路；调用方负责 LLM 筛选器与语义闸门注入。"""
    if len(filter_config_paths) != len(output_paths):
        raise ValueError("规则配置数与输出路径数不一致")
    paths = [Path(path) for path in filter_config_paths]
    for path in paths:
        if not _has_new_rules(path):
            raise RuleConfigError(
                f"{path} 是旧 LTP/SDP 规则文件；新链路需要 dependency_rules.json5。"
                "若确实要跑旧链路，请显式使用 --nlp-backend ltp。"
            )
    rule_sets = [load_rule_set(path) for path in paths]
    _validate_rule_kinds(rule_sets)
    families = _family_names(rule_sets, paths, kind)

    settings = settings or _settings_from_config()
    split_by_kind = _split_configs_by_kind(
        rule_sets, split_cfgs=split_cfgs, split_cfg=split_cfg
    )

    if services is not None:
        injected = {_kind_key(key): value for key, value in services.items()}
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
    from file_paths import validate_output_paths

    split_paths = sorted(
        {cfg.path for cfg in split_by_kind.values() if cfg.path is not None},
        key=str,
    )
    validate_output_paths(
        list(input_files)
        + paths
        + [Path(p) for p in _referenced_inputs(rule_sets)]
        + [Path(path) for path in split_paths],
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
    }.items():
        stats.setdefault(key, default)

    main_writers = [JsonlTempWriter(plan[0]) for plan in artifact_plans]
    rejected_writers = [JsonlTempWriter(plan[1]) for plan in artifact_plans]
    manifest_writers = [TextTempWriter(plan[2]) for plan in artifact_plans]
    run_id = new_run_id()
    gate_cache: dict[str, Any] = {}

    try:
        engines = []
        spacy_lang = config.language_profile(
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

        def gate_for(rule_set: RuleSet):
            if gates is not None and rule_set.kind in gates:
                return gates[rule_set.kind]
            if rule_set.kind not in gate_cache:
                gate_cache[rule_set.kind] = _default_gate(
                    rule_set.kind,
                    language=settings.iso_language or settings.language,
                )
            return gate_cache[rule_set.kind]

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
                    if unit.text in dedup:
                        stats["duplicate_sentences"] += 1
                        dedup.move_to_end(unit.text)
                        continue
                    dedup[unit.text] = None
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
                        selections = []
                        for anchor in anchors:
                            result = select_for_anchor(
                                anchor,
                                engine,
                                doc,
                                gate_for(rule_set),
                                kind=rule_set.kind,
                            )
                            selections.append(result)
                            stats["rules_attempted"] += len(result.attempts)
                            stats["candidates_checked"] += sum(
                                1 for attempt in result.attempts if "candidate_id" in attempt
                            )
                    except HowNetUnavailable:
                        raise
                    except Exception as exc:  # noqa: BLE001 —— 工程错误单独审计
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

                    selected = [item for item in selections if item.status == "selected"]
                    failed = [item for item in selections if item.status != "selected"]
                    stats["selected_anchors"] += len(selected)
                    stats["rejected_anchors"] += len(failed)
                    if not selected:
                        emit_rejection(
                            _sentence_rejection(
                                unit,
                                [attempt for item in selections for attempt in item.attempts],
                                "no_selected_anchor",
                            ),
                            family_index,
                        )
                        continue
                    record = _selected_record(
                        unit,
                        parsed,
                        rule_set,
                        selections,
                        gate_used=rule_set.kind in gate_cache
                        or (gates is not None and rule_set.kind in gates),
                    )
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
                    stats["program_selected"] += 1
                    screener = screeners.get(family) if screeners else None
                    if screener is None:
                        from extract import sentence_screening

                        rows = sentence_screening.annotate_no_llm([record])
                    else:
                        rows = screener.screen_rows([record])
                    for row in rows:
                        main_writers[family_index].write(row)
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
                        source_file=str(input_file),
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
                "schema_version": config.EXTRACT_SCHEMA_VERSION,
                "backend": settings.backend,
                "settings": settings.fingerprint_payload(),
                "analysis_signature": getattr(family_service, "namespace", None),
                "family": families[index],
                "rules": [
                    {
                        "path": str(path),
                        "kind": rule_set.kind,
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
