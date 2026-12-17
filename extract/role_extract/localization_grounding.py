# encoding: utf8

"""方位词结构整理与参照物语义闸门。

规则筛选只回答「这个方位词像不像方位短语」，并不保证句子里真的出现了参照物、
被定位物体（目标物）和谓词。本模块在规则命中之后、LLM 筛选与落盘之前补两步：

1. **结构整理**（纯规则，不调模型）
   参照物      方位词在 DEP 里的名词性 ATT 定语（「桌子＋上」的「桌子」），
               并要求它在 SDP 里确实承担 LOC/DATV/FEAT（时间成分是 TIME/rTIME，不是空间）。
   目标物      与参照物共享同一个 SDP 中心语的 EXP/PAT/AGT 子节点。
               「书在桌子上」是 EXP 书；「他把书放到桌子上」是 PAT 书；
               「小鸟站在树上」只有 AGT 小鸟时才取 AGT。绝不固定取主语：
               「他把书放到桌子上」的主语是「他」，被定位物体是「书」。
               普通活动谓词（批评/讲课/查/做…）的 PAT 只是动作对象，不能证明它位于该处，
               因此只认 EXP/AGT；只有放置/位移/姿势类谓词才允许 PAT（见 PLACEMENT_PREDICATES）。
               放置类里的 CONT 也只在「张贴/悬挂/陈列…」等以内容为附着物的谓词下才认。
               「X 上的 Y」里参照物的 LOC 直接指向 Y（桌子 LOC→书），
               且 Y 在目标方位词的 DEP 祖先链上时，Y 本身就是被定位物体，记作 SELF；
               「他放在桌子上的书」这类关系从句的中心语按 rPAT/rAGT/rEXP 记作 REL。
   动词        SDP 中心语或其 SDP 祖先中的谓词；SDP 给不出时回退到目标词的 DEP 动词祖先，
               仍找不到时置 null（动词不是结构必需项）。
               **目标物是结构必需项**：参照物语义合格但找不到目标物时，该方位词位置仍会被剔除。

3. **语义闸门**（Open Multilingual Wordnet）
   需要校验哪些角色、允许哪些词网根概念，由 ``config_files/localization/extract/
   role_lexeme.json5`` 控制；本模块不再写死角色或义原类型。
   - 参照物：默认放宽到 physical + place + institution_place。
   - 目标物：默认只认 physical。
   查询使用句法后端给出的 lemma；``PROPN`` / ``PRON`` 直接跳过。词网查不到词条时
   记为 ``uncertain``（疑惑）并放行；只有查到义项但未命中允许的根概念才剔除。

为什么参照物还含 place 与 institution_place：
   学校/图书馆/公司这类地标在 HowNet 里归入 InstitutePlace（organization 分支），
   并不在 physical 子树下；但它们是现实空间里的可指称参照物，按「实际物体」处理。
   目标物不额外接受 institution_place：学校、公司这类只有该分支义项的目标物会被
   ``target_not_physical`` 剔除；place 本身在 physical 子树下，因此城市、国家仍可通过。
   抽象组织（organization）、时间（time）、精神（mental）、事情（fact）等均不通过。

异常口径：
   没取到目标词、DEP/SDP 长度不一致、下标越界等**工程问题**一律 fail-open（保留记录、
   记 error），与 sentence_screening 的失败放行政策一致；只有结构明确缺失、参照物
   或目标物语义明确不合格才 fail-closed。
"""
from typing import Any

from extract.lexeme_check import semantic_gate
from extract.role_extract import grounding_roles as _roles
from extract.role_extract import grounding_structure as _structure
from utils.pipeline.pipeline_utils import prune_tree

# 兼容旧导入：常量与结构规则全部从 grounding_structure 暴露到本模块。
REFERENCE_POS = _structure.REFERENCE_POS
LOCATED_POS = _structure.LOCATED_POS
REFERENCE_LINK_LABELS = _structure.REFERENCE_LINK_LABELS
REFERENCE_SDP_LABELS = _structure.REFERENCE_SDP_LABELS
LOCATED_ROLES = _structure.LOCATED_ROLES
COORDINATED_LINK_LABELS = _structure.COORDINATED_LINK_LABELS
CONTENT_OBJECT_PREDICATES = _structure.CONTENT_OBJECT_PREDICATES
PLACEMENT_PREDICATES = _structure.PLACEMENT_PREDICATES
PLACEMENT_SUFFIXES = _structure.PLACEMENT_SUFFIXES
NON_PLACEMENT_COMPOUNDS = _structure.NON_PLACEMENT_COMPOUNDS
NON_PHYSICAL_NOUNS = _structure.NON_PHYSICAL_NOUNS
STAT_KEYS = _structure.STAT_KEYS
_is_reference_nominal = _structure._is_reference_nominal
_is_located_head = _structure._is_located_head
_allows_content_object = _structure._allows_content_object
empty_stats = _structure.empty_stats
merge_stats = _structure.merge_stats
_head_index = _structure._head_index
_children_map = _structure._children_map
_validate_heads = _structure._validate_heads
build_context = _structure.build_context
_is_nominal = _structure._is_nominal
_is_dep_ancestor = _structure._is_dep_ancestor
_is_placement_predicate = _structure._is_placement_predicate
_reference_candidates = _structure._reference_candidates
_is_spatial_reference = _structure._is_spatial_reference
_resolve_predicate = _structure._resolve_predicate

# 兼容旧导入：目标物角色提取从 grounding_roles 暴露到本模块。
_located_candidates = _roles._located_candidates
_located_for = _roles._located_for
_verb_for = _roles._verb_for

# --------------------------------------------------------------------------
# 五、语义闸门（Open Multilingual Wordnet）
# --------------------------------------------------------------------------


HowNetUnavailable = semantic_gate.SemanticGateUnavailable


class PhysicalGate(semantic_gate.WordNetGate):
    """兼容旧名的语义闸门：默认检查方位词链路的 figure / ground。

    语义类型不再写死在本模块：读取 ``config_files/localization/extract/role_lexeme.json5``。
    旧调用方可以继续传 ``hownet=`` 参数（已忽略），便于平滑迁移到 OMW。
    """

    def __init__(
        self,
        hownet: Any = None,
        *,
        kind: str = "localization",
        language: str | None = None,
        policy=None,
        lexicon: str | None = None,
        anchor_lexicon: str | None = None,
        data_dir=None,
        wn_module=None,
        ensure_resources: bool = True,
        allow_download: bool = True,
    ) -> None:
        del hownet  # 旧参数：语义后端已迁移到 Open Multilingual Wordnet
        super().__init__(
            kind,
            language=language,
            policy=policy,
            lexicon=lexicon,
            anchor_lexicon=anchor_lexicon,
            data_dir=data_dir,
            wn_module=wn_module,
            ensure_resources=ensure_resources,
            allow_download=allow_download,
        )


# --------------------------------------------------------------------------
# 六、单候选校验与批量落盘
# --------------------------------------------------------------------------


def _role_enabled(gate: Any, role: str) -> bool:
    """旧链路也遵守 role_lexeme 的角色开关；没有该能力的测试桩按启用处理。"""
    resolver = getattr(gate, "role_policy", None)
    if not callable(resolver):
        return True
    try:
        spec = resolver(role)
    except Exception:  # noqa: BLE001
        return True
    return True if spec is None else bool(getattr(spec, "enabled", True))


def _ltp_upos(context: dict[str, Any], index: int) -> str:
    """把 LTP 中文词性近似映射为 UD UPOS，供旧链路做 PROPN/PRON 豁免。"""
    pos = context.get("pos") or []
    if not (0 <= index < len(pos)):
        return ""
    tag = str(pos[index]).lower()
    if tag == "r":
        return "PRON"
    if tag in {"nh", "ni", "ns", "nz"}:
        return "PROPN"
    if tag.startswith("n"):
        return "NOUN"
    if tag.startswith("v"):
        return "VERB"
    if tag.startswith("a"):
        return "ADJ"
    return ""


def _check_configured_role(
    gate: Any,
    role: str,
    word: Any,
    *,
    upos: str = "",
    prefer_target: bool = False,
) -> dict[str, Any]:
    """按角色政策检查；禁用角色返回三态 ``ok=None``（不是失败）。"""
    if gate is None:
        return {"ok": True, "reason": "ok"}
    if not _role_enabled(gate, role):
        return {"ok": None, "reason": "not_checked"}
    query = semantic_gate.RoleQuery(word, lemma=str(word), upos=upos)
    checker = getattr(gate, "check_role", None)
    if callable(checker):
        return checker(role, query)
    if role == "figure":
        if prefer_target:
            target_checker = getattr(gate, "check_target", None)
            if callable(target_checker):
                return target_checker(query)
        located = getattr(gate, "check_located", None)
        if callable(located):
            return located(query)
        return gate.check(query)
    return gate.check(query)


def check_target(
    target: dict[str, Any],
    context: dict[str, Any],
    exclude: set[int] | None = None,
    *,
    gate: PhysicalGate | None = None,
) -> dict[str, Any]:
    """整理一个候选方位词，并用语义闸门检查参照物语义。

    keep:
        True  参照物和目标物都通过语义检查
        False 结构缺失（没有参照物 / 参照物不是空间角色 / 找不到目标物）、参照物不合格，
              或目标物没有允许的义项（默认 physical）
        None  工程异常，调用方应保留记录待复核

    目标物是结构必需项：参照物即使通过语义检查，只要同一 SDP 中心语下找不到
    可用的目标物，该方位词位置仍会被剔除。目标物还必须至少有一个义项的义原/词网概念
    到达允许的根概念；参照物的地点类放宽不适用于目标物。动词不是必需项，找不到时允许为 null。

    Returns:
        dict: 可 JSON 序列化的判定明细，含
            index/word/reference/target/verb/semantic/target_semantic/keep/reason/detail。
    """
    exclude = set(exclude or ())
    index = target.get("index")
    word = target.get("word")
    size = len(context["words"])
    base = {
        "index": index,
        "word": word,
        "keep": None,
        "reference": None,
        "target": None,
        "verb": None,
        "semantic": None,
        "target_semantic": None,
    }
    if not isinstance(index, int) or isinstance(index, bool) or not (0 <= index < size):
        return base | {"reason": "error", "detail": f"目标词下标非法：{index!r}"}

    candidates = _reference_candidates(index, context)
    spatial = [(candidate, priority) for candidate, priority in candidates if _is_spatial_reference(candidate, context)]
    if not spatial:
        reason = "reference_not_loc" if candidates else "no_reference"
        if reason == "reference_not_loc":
            detail = "参照物候选没有 SDP LOC/DATV/FEAT（多为时间/范围成分）：" + "、".join(
                f"{context['words'][candidate]}/{context['sdp_labels'][candidate]}"
                for candidate, _ in candidates
            )
        else:
            detail = "方位词没有名词性定语/依附名词"
        return base | {"keep": False, "reason": reason, "detail": detail}

    fallback: dict[str, Any] | None = None
    target_fallback: dict[str, Any] | None = None
    failures: list[tuple[dict[str, Any], Any, str]] = []
    for reference_index, _priority in spatial:
        reference = {
            "index": reference_index,
            "word": context["words"][reference_index],
            "sdp": context["sdp_labels"][reference_index],
        }
        semantic = _check_configured_role(
            gate,
            "ground",
            reference["word"],
            upos=_ltp_upos(context, reference_index),
        )
        if semantic.get("ok") is False:
            failures.append((reference, semantic, str(semantic.get("reason") or "reference_not_physical")))
            continue

        predicate_index = _resolve_predicate(reference_index, index, context)
        located_candidates = (
            _located_candidates(predicate_index, index, reference_index, context, exclude)
            if predicate_index is not None
            else []
        )
        verb = _verb_for(predicate_index, index, reference_index, context)
        if located_candidates:
            # 同一角色可能有并列目标物；逐个检查，取第一个通过 physical 的。
            for located in located_candidates:
                target_semantic = _check_configured_role(
                    gate,
                    "figure",
                    located["word"],
                    upos=_ltp_upos(context, located["index"]),
                )
                if target_semantic.get("ok") is not False:
                    if (
                        gate is not None
                        and verb is not None
                        and _role_enabled(gate, "event")
                        and callable(getattr(gate, "check_role", None))
                    ):
                        event_check = gate.check_role(
                            "event",
                            semantic_gate.RoleQuery(
                                verb["word"],
                                lemma=str(verb["word"]),
                                upos=_ltp_upos(context, verb["index"]),
                            ),
                        )
                        if event_check.get("ok") is False:
                            if target_fallback is None:
                                target_fallback = base | {
                                    "keep": False,
                                    "reference": reference,
                                    "target": located,
                                    "verb": verb,
                                    "semantic": semantic,
                                    "target_semantic": target_semantic,
                                    "reason": str(
                                        event_check.get("reason") or "event_not_checked"
                                    ),
                                    "detail": (
                                        f"动词「{verb['word']}」有词网义项，"
                                        "但没有义项到达允许的根概念"
                                    ),
                                }
                            continue
                    return base | {
                        "keep": True,
                        "reference": reference,
                        "target": located,
                        "verb": verb,
                        "semantic": semantic,
                        "target_semantic": target_semantic,
                        "reason": "ok",
                        "detail": (
                            f"参照物「{reference['word']}」"
                            + (
                                "未启用语义校验；"
                                if semantic.get("ok") is None
                                else "命中允许的词网根概念"
                                f"（{semantic.get('lexeme') or semantic.get('sememe')}）；"
                            )
                            + f"目标物「{located['word']}」以 {located['role']} 角色出现，"
                            + (
                                "未启用语义校验"
                                if target_semantic.get("ok") is None
                                else "词网概念 "
                                f"{target_semantic.get('lexeme') or target_semantic.get('sememe')}"
                                " 命中允许的根概念"
                            )
                        ),
                    }
                # 目标物找到了但语义不合格：先记下，继续试并列目标物/其他参照物候选。
                if target_fallback is None:
                    target_reason = str(target_semantic.get("reason") or "target_not_physical")
                    target_fallback = base | {
                        "keep": False,
                        "reference": reference,
                        "target": located,
                        "verb": verb,
                        "semantic": semantic,
                        "target_semantic": target_semantic,
                        "reason": target_reason,
                        "detail": (
                            f"目标物「{located['word']}」在词网中没有可用义项"
                            if target_reason in ("target_no_sense", "uncertain_no_lexeme")
                            else f"目标物「{located['word']}」有词网义项，但没有义项到达 "
                            "允许的根概念（参照物的地点类放宽不适用于目标物）"
                        ),
                    }
            continue

        # 参照物合格但找不到目标物：目标物是结构必需项，该候选位置要剔除。
        # 先记下这个更具体的失败原因，继续试其他参照物候选；若另有候选两端齐全，仍优先保留。
        if fallback is None:
            fallback = base | {
                "keep": False,
                "reference": reference,
                "target": None,
                "verb": verb,
                "semantic": semantic,
                "reason": "no_located",
                "detail": (
                    f"参照物「{reference['word']}」属于实际物体，但同一 SDP 中心语下"
                    "找不到可用的目标物（EXP/PAT/AGT，或该谓词允许的 CONT/SELF/REL）"
                ),
            }

    # 目标物“找到了但语义不合格”比“根本没找到”更具体，优先作为失败原因。
    if target_fallback is not None:
        return target_fallback
    if fallback is not None:
        return fallback
    failures.sort(key=lambda item: 0 if item[2] == "reference_not_physical" else 1)
    reference, semantic, reason = failures[0]
    detail = (
        "参照物有词网义项，但没有义项到达允许的根概念"
        if reason == "reference_not_physical"
        else "参照物在词网中没有可用义项"
    )
    return base | {
        "keep": False,
        "reference": reference,
        "semantic": semantic,
        "reason": reason,
        "detail": detail,
    }


def apply_grounding(
    record: dict[str, Any],
    vocab: set[str],
    tokens: list[str] | None = None,
    pos: list[str] | None = None,
    dep: dict | None = None,
    sdp: dict | None = None,
    *,
    gate: PhysicalGate | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """对一条规则命中记录做逐候选词整理与参照物语义闸门。

    Args:
        record: 已带 sentence/filter_methods/match_tree 的记录（match_tree 是 simplify_tree 的字典形状）
        vocab: 本规则族的方位词词表（word_sampler.derive_vocab）
        tokens/pos/dep/sdp: 该句已预填充的 LTP 结果
        gate: 语义闸门；None 时只做结构整理（测试/降级用）

    Returns:
        (保留的记录或 None, 统计块)。返回 None 表示所有候选词都不合格，整条记录不进入下一步。
        ``record["localization_grounding"]`` 会写入每个候选词的判定明细，供复核。
    """
    from extract import word_sampler

    stats = empty_stats()
    stats["records"] = 1
    try:
        targets = word_sampler.target_nodes(record, vocab)
    except Exception as exc:  # noqa: BLE001 —— 单条记录形状异常只降级，不带走整批
        stats["errors"] = 1
        stats["kept_records"] = 1
        record["localization_grounding"] = {
            "source": "error",
            "valid": None,
            "error": repr(exc),
            "candidates": [],
        }
        return record, stats

    if not targets:
        stats["no_target"] = 1
        stats["kept_records"] = 1
        record["localization_grounding"] = {"source": "no_target", "valid": None, "candidates": []}
        return record, stats

    if tokens is None:
        tokens = record.get("sentence") if isinstance(record.get("sentence"), list) else None
    try:
        context = build_context(
            list(tokens or []),
            list(pos or []),
            dep or {},
            sdp or {},
        )
    except Exception as exc:  # noqa: BLE001
        stats["errors"] = 1
        stats["kept_records"] = 1
        record["localization_grounding"] = {
            "source": "error",
            "valid": None,
            "error": repr(exc),
            "candidates": [],
        }
        return record, stats

    target_indices = {
        target["index"]
        for target in targets
        if isinstance(target, dict) and isinstance(target.get("index"), int)
    }
    verdicts: list[dict[str, Any]] = []
    for target in targets:
        try:
            verdict = check_target(
                target,
                context,
                target_indices - {target.get("index")},
                gate=gate,
            )
        except HowNetUnavailable:
            # 词典/查询故障是全局工程问题：中止本轮，不能把它降级成「这一条判不出来」。
            raise
        except Exception as exc:  # noqa: BLE001 —— 工程异常 fail-open
            verdict = {
                "index": target.get("index"),
                "word": target.get("word"),
                "keep": None,
                "reference": None,
                "target": None,
                "verb": None,
                "semantic": None,
                "target_semantic": None,
                "reason": "error",
                "detail": repr(exc),
            }
        verdicts.append(verdict)

    valid = {v["index"] for v in verdicts if v.get("keep") is True}
    invalid = {v["index"] for v in verdicts if v.get("keep") is False}
    unknown = {v["index"] for v in verdicts if v.get("keep") is None}
    stats["candidates"] = len(verdicts)
    stats["kept_candidates"] = len(valid)
    stats["dropped_candidates"] = len(invalid)
    stats["errors"] = len(unknown)
    for verdict in verdicts:
        reason = str(verdict.get("reason") or "error")
        stats["reasons"][reason] = int(stats["reasons"].get(reason, 0)) + 1

    if invalid and not valid and not unknown:
        stats["dropped_records"] = 1
        return None, stats

    if invalid:
        # unknown（工程异常）按 fail-open 保留，裁剪时也要把它当作要保留的下标，
        # 否则删掉一个 false 父节点会把它下面的 unknown 子节点一起带走。
        record["match_tree"] = prune_tree(record.get("match_tree") or [], invalid, valid | unknown)
    stats["kept_records"] = 1
    record["localization_grounding"] = {
        "source": "semantic",
        "valid": True if valid else None if unknown else False,
        "candidates": verdicts,
    }
    return record, stats


def attach_analysis(
    record: dict[str, Any],
    sentence: str,
    cache: Any,
    *,
    kind: str | None,
) -> dict[str, Any]:
    """按语料类型把该句的 POS/DEP/SDP 附到记录上，供主进程做整理与语义闸门。

    方位词写 ``_locative_analysis``，趋向动词转交 direction_grounding 写
    ``_direction_analysis``。这里不加载词网/OpenHowNet，因此可以安全地在多进程 worker 中调用。
    """
    from utils.corpus.corpus_metadata import normalize_corpus_type

    try:
        resolved_kind = normalize_corpus_type(kind) if kind is not None else None
    except ValueError:
        resolved_kind = None
    if resolved_kind == "direction":
        from extract.role_extract import direction_grounding

        return direction_grounding.attach_analysis(record, sentence, cache, kind=kind)
    if resolved_kind != "localization" or not isinstance(sentence, str) or not sentence:
        return record
    try:
        from utils.settings import config
        record["_locative_analysis"] = {
            "pos": list(cache.get_task_value(sentence, config.POS)),
            "dep": cache.get_task_value(sentence, config.DEP),
            "sdp": cache.get_task_value(sentence, config.SDP),
        }
    except Exception as exc:  # noqa: BLE001 —— 主进程按 error 记录并 fail-open
        record["_locative_analysis"] = {"error": repr(exc)}
    return record


def prepare_families(
    filter_config_paths: list[str],
    classify_family,
    *,
    kind: str | None = None,
    language: str | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """为每个规则族准备词类型/目标词表，并在需要时初始化语义闸门。

    方位词与趋向动词各有一道语义闸门；语义类型由各自的 ``role_lexeme.json5`` 控制。
    返回的第二个值是 ``{"localization": PhysicalGate|None, "direction": DirectionGate|None}``。
    ``kind`` 是命令行 ``--screen-kind`` 的显式覆盖，优先级高于按文件名推断。
    """
    from pathlib import Path

    metas: dict[str, dict[str, Any]] = {}
    need_locative = False
    need_direction = False
    from utils.corpus.corpus_metadata import normalize_corpus_type

    for path in filter_config_paths:
        family = Path(path).stem
        resolved = kind or classify_family(family)
        if resolved is not None:
            try:
                resolved = normalize_corpus_type(resolved)
            except ValueError:
                resolved = None
        vocab = None
        if resolved == "localization":
            from extract import word_sampler

            vocab = set(word_sampler.derive_vocab(str(path), None)[0])
            need_locative = True
        elif resolved == "direction":
            from extract import word_sampler

            # 与 sentence_screening/word_sampler 同一口径：只取 direction_verb_ 前缀的
            # 词表，避免把 accompany_/cause_/manner_ 里的搭配动词当成目标词。
            vocab = set(word_sampler.derive_vocab(str(path), ("direction_verb_",))[0])
            need_direction = True
        metas[family] = {"kind": resolved, "vocab": vocab}

    gates: dict[str, Any] = {"localization": None, "direction": None}
    if need_locative:
        gates["localization"] = PhysicalGate(language=language)
    if need_direction:
        from extract.role_extract import direction_grounding

        gates["direction"] = direction_grounding.DirectionGate(language=language)
    return metas, gates


def gate_rows(
    rows: list[dict[str, Any]],
    vocab: set[str],
    *,
    gate: PhysicalGate | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """对一批记录做语义闸门；没有结构分析块的记录原样保留（fail-open）。"""
    stats = empty_stats()
    kept: list[dict[str, Any]] = []
    for row in rows:
        analysis = row.pop("_locative_analysis", None)
        if not isinstance(analysis, dict):
            kept.append(row)
            continue
        if analysis.get("error"):
            stats["records"] = int(stats.get("records", 0)) + 1
            stats["errors"] = int(stats.get("errors", 0)) + 1
            stats["kept_records"] = int(stats.get("kept_records", 0)) + 1
            row["localization_grounding"] = {
                "source": "error",
                "valid": None,
                "error": analysis["error"],
                "candidates": [],
            }
            kept.append(row)
            continue
        result, delta = apply_grounding(
            row,
            vocab,
            pos=analysis.get("pos"),
            dep=analysis.get("dep"),
            sdp=analysis.get("sdp"),
            gate=gate,
        )
        merge_stats(stats, delta)
        if result is not None:
            kept.append(result)
    return kept, stats


def prune_candidates(record: dict[str, Any], false_indices: set[int], true_indices: set[int]) -> None:
    """LLM 筛选裁掉某个词后，同步裁掉它的定位整理结果。"""
    block = record.get("localization_grounding")
    if not isinstance(block, dict):
        return
    candidates = block.get("candidates")
    if not isinstance(candidates, list):
        return
    kept = [
        candidate
        for candidate in candidates
        if not (candidate.get("index") in false_indices and candidate.get("index") not in true_indices)
    ]
    block["candidates"] = kept
    keeps = [candidate.get("keep") for candidate in kept]
    block["valid"] = True if True in keeps else None if None in keeps else False


def format_stats(stats: dict[str, Any]) -> str:
    """一行日志：记录/候选词/各剔除原因，便于跑批后对账"""
    reasons = "、".join(
        f"{reason} {count}" for reason, count in sorted((stats.get("reasons") or {}).items())
    )
    text = (
        f"记录 {stats.get('records', 0)}"
        f"（保留 {stats.get('kept_records', 0)} / 剔除 {stats.get('dropped_records', 0)}），"
        f"候选词 {stats.get('candidates', 0)}"
        f"（保留 {stats.get('kept_candidates', 0)} / 剔除 {stats.get('dropped_candidates', 0)}），"
        f"no_target {stats.get('no_target', 0)}，error {stats.get('errors', 0)}"
    )
    return text + (f"；{reasons}" if reasons else "")
