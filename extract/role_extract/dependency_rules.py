# encoding: utf8
"""把外部 JSON5 规则编译成 spaCy DependencyMatcher 并产出 Candidate。"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from spacy.matcher import DependencyMatcher
from spacy.tokens import Doc, Token

from extract.role_extract.rule_config import (
    RuleConfigError,
    RuleSet,
    RuleSpec,
    RoleSpec,
    VariantSpec,
)
from syntax_backend.types import Anchor, Candidate, RoleValue

_SPACE_BIG = 1 << 30


@dataclass(frozen=True)
class _CompiledVariant:
    """一个已注册到 matcher 的展开模式。

    ``node_ids`` 是实际参与匹配的节点（按 pattern 顺序）；``omitted`` 是同一原始
    variant 中被省略的可选节点。候选提取必须按 ``node_ids`` 与 token_ids 对齐，
    不能回看原始 pattern。
    """

    rule: RuleSpec
    variant: VariantSpec
    node_ids: tuple[str, ...]
    omitted: tuple[str, ...]


def _span_tokens(token: Token, spec: RoleSpec) -> list[Token]:
    if spec.span_mode == "head":
        return [token]
    if spec.span_mode == "subtree":
        return list(token.subtree)
    if spec.span_mode == "filtered_subtree":
        allowed = set(spec.allow_deps)
        result: list[Token] = []

        def walk(current: Token) -> None:
            result.append(current)
            for child in current.children:
                if child.dep_ in allowed:
                    walk(child)

        walk(token)
        return result
    raise ValueError(f"未知 span_mode：{spec.span_mode!r}")


def _role_value(doc: Doc, token: Token, spec: RoleSpec) -> RoleValue | None:
    tokens = [item for item in _span_tokens(token, spec) if not item.is_space]
    if not tokens:
        return None
    tokens.sort(key=lambda item: item.i)
    indices = tuple(item.i for item in tokens)
    spans = tuple((item.idx, item.idx + len(item.text)) for item in tokens)
    contiguous = indices == tuple(range(indices[0], indices[-1] + 1))
    if contiguous:
        phrase = doc.text[spans[0][0] : spans[-1][1]]
    else:
        phrase = "".join(item.text for item in tokens)
    return RoleValue(
        head_index=token.i,
        word=token.text,
        token_indices=indices,
        char_spans=spans,
        phrase=phrase,
        lemma=str(getattr(token, "lemma_", "") or token.text),
        upos=str(getattr(token, "pos_", "") or ""),
    )


def _binding(
    compiled: _CompiledVariant, token_ids: tuple[int, ...]
) -> dict[str, int]:
    return dict(zip(compiled.node_ids, token_ids, strict=True))


def _dominates(
    complete: tuple[_CompiledVariant, tuple[int, ...], Candidate],
    partial: tuple[_CompiledVariant, tuple[int, ...], Candidate],
) -> bool:
    """complete 的节点集合严格包含 partial，且在 partial 的节点上绑定完全一致。"""
    complete_nodes = set(complete[0].node_ids)
    if not complete_nodes > set(partial[0].node_ids):
        return False
    complete_binding = _binding(complete[0], complete[1])
    partial_binding = _binding(partial[0], partial[1])
    return all(
        complete_binding[node] == token_index
        for node, token_index in partial_binding.items()
    )


def _sort_key(candidate: Candidate) -> tuple[Any, ...]:
    def head(role: RoleValue | None) -> int:
        return _SPACE_BIG if role is None else role.head_index

    return (
        candidate.rule_order,
        candidate.variant_order,
        head(candidate.figure),
        head(candidate.ground),
        head(candidate.event),
        candidate.anchor.index,
        candidate.anchor.token_indices,
    )


class DependencyRuleEngine:
    """一个后端规则集对应一个引擎；规则/变体按配置顺序编译一次。"""

    def __init__(self, rule_set: RuleSet, backend: str, vocab):
        self.rule_set = rule_set
        self.backend = backend
        self.vocab = vocab
        self._matcher = DependencyMatcher(vocab, validate=True)
        self._variants: dict[str, _CompiledVariant] = {}
        self._rules: dict[str, RuleSpec] = {}
        self._compile()

    def _compile(self) -> None:
        for rule in self.rule_set.rules_for(self.backend):
            self._rules[rule.id] = rule
            for variant in rule.variants:
                optional_nodes = self._optional_nodes(variant)
                # 完整模式先编译，再按省略数量从少到多展开，保证匹配语义稳定。
                # match_id 用 variant 内展开序号，避免与用户可选节点名（如 "full"）碰撞。
                for index, omitted in enumerate(
                    self._omission_combinations(optional_nodes)
                ):
                    kept_node_ids = tuple(
                        node["RIGHT_ID"]
                        for node in variant.pattern
                        if node["RIGHT_ID"] not in omitted
                    )
                    match_id = (
                        f"{self.backend}\x1f{rule.id}\x1f{variant.id}\x1f{index}"
                    )
                    self._variants[match_id] = _CompiledVariant(
                        rule=rule,
                        variant=variant,
                        node_ids=kept_node_ids,
                        omitted=omitted,
                    )
                    try:
                        self._matcher.add(
                            match_id,
                            [self._compile_pattern(variant.pattern, kept_node_ids)],
                        )
                    except Exception as exc:  # noqa: BLE001 —— 统一转成配置错误
                        raise RuleConfigError(
                            f"编译规则 {rule.id!r} 的 variant {variant.id!r} 失败："
                            f"{exc}；pattern={list(variant.pattern)!r}"
                        ) from exc

    @staticmethod
    def _optional_nodes(variant: VariantSpec) -> tuple[str, ...]:
        """从 roles.required 推导可选节点，保持 pattern 顺序。"""
        optional = {
            spec.node
            for spec in variant.roles.values()
            if spec.node is not None and not spec.required
        }
        return tuple(
            node["RIGHT_ID"] for node in variant.pattern if node["RIGHT_ID"] in optional
        )

    @staticmethod
    def _omission_combinations(
        optional_nodes: tuple[str, ...],
    ) -> Iterable[tuple[str, ...]]:
        """完整模式在前，再按省略数量从少到多展开；省略项保持 pattern 顺序。"""
        for omitted_count in range(len(optional_nodes) + 1):
            for subset in itertools.combinations(optional_nodes, omitted_count):
                yield subset

    def _compile_pattern(
        self,
        pattern_nodes: Sequence[dict[str, Any]],
        kept_node_ids: Sequence[str],
    ) -> list[dict[str, Any]]:
        kept = set(kept_node_ids)
        pattern: list[dict[str, Any]] = []
        for node in pattern_nodes:
            if node["RIGHT_ID"] not in kept:
                continue
            copied = dict(node)
            attrs = dict(copied.get("RIGHT_ATTRS") or {})
            if copied["RIGHT_ID"] == "anchor":
                attrs["ORTH"] = {"IN": sorted(self.rule_set.anchors.words)}
            copied["RIGHT_ATTRS"] = attrs
            pattern.append(copied)
        return pattern

    def find_anchors(self, doc: Doc, rule_set: RuleSet | None = None) -> tuple[Anchor, ...]:
        anchor_set = (rule_set or self.rule_set).anchors
        result: list[Anchor] = []
        for token in doc:
            if token.is_space or token.text not in anchor_set.words:
                continue
            if anchor_set.upos and token.pos_ not in anchor_set.upos:
                continue
            if anchor_set.xpos and token.tag_ not in anchor_set.xpos:
                continue
            result.append(
                Anchor(
                    index=token.i,
                    word=token.text,
                    kind=self.rule_set.kind,
                    token_indices=(token.i,),
                )
            )
        return tuple(result)

    def candidates_for_rule(
        self,
        doc: Doc,
        rule_id: str,
        *,
        anchor_index: int | None = None,
    ) -> tuple[Candidate, ...]:
        rule = self._rules.get(rule_id)
        if rule is None:
            raise KeyError(f"规则集 {self.rule_set.path} 中没有规则 {rule_id!r}")
        matches = self._matcher(doc)
        # 同一原始 variant 的匹配先收集，再做「完整结构优先」淘汰。
        per_variant: dict[
            tuple[str, str],
            list[tuple[_CompiledVariant, tuple[int, ...], Candidate]],
        ] = {}
        for match_id, token_ids in matches:
            compiled = self._variants[self._matcher.vocab.strings[match_id]]
            if compiled.rule.id != rule_id:
                continue
            token_ids = tuple(token_ids)
            # 展开后的模式与编译时保存的 node_ids 一一对应；不能用原始 pattern 直接 zip。
            node_to_token: dict[str, int] = dict(
                zip(compiled.node_ids, token_ids, strict=True)
            )
            anchor_token_index = node_to_token.get("anchor")
            if anchor_token_index is None:
                continue
            if anchor_index is not None and anchor_token_index != anchor_index:
                continue
            token = doc[anchor_token_index]
            if token.is_space or token.text not in self.rule_set.anchors.words:
                continue
            roles: dict[str, RoleValue | None] = {}
            requirements: dict[str, bool] = {}
            for role_name, spec in compiled.variant.roles.items():
                requirements[role_name] = spec.required
                node_name = spec.node
                if node_name is None or node_name not in node_to_token:
                    # 被省略的可选节点没有 token 绑定，对应角色为 None。
                    roles[role_name] = None
                    continue
                role_token = doc[node_to_token[node_name]]
                roles[role_name] = _role_value(doc, role_token, spec)
            if any(
                requirements.get(role_name, False) and roles.get(role_name) is None
                for role_name in requirements
            ):
                continue
            anchor = Anchor(
                index=anchor_token_index,
                word=token.text,
                kind=self.rule_set.kind,
                token_indices=(anchor_token_index,),
            )
            candidate = Candidate(
                anchor=anchor,
                rule_id=rule.id,
                rule_order=rule.order,
                variant_id=compiled.variant.id,
                variant_order=compiled.variant.order,
                figure=roles.get("figure"),
                ground=roles.get("ground"),
                event=roles.get("event"),
                requirements=requirements,
                evidence={
                    "match_id": f"{rule.id}#{compiled.variant.id}",
                    "tokens": list(token_ids),
                    "pattern_nodes": list(compiled.node_ids),
                    "omitted_optional_nodes": list(compiled.omitted),
                },
            )
            per_variant.setdefault(
                (rule.id, compiled.variant.id), []
            ).append((compiled, token_ids, candidate))

        candidates: list[Candidate] = []
        for entries in per_variant.values():
            candidates.extend(self._prefer_complete_matches(entries))
        candidates.sort(key=_sort_key)
        return tuple(candidates)

    @staticmethod
    def _prefer_complete_matches(
        entries: Sequence[tuple[_CompiledVariant, tuple[int, ...], Candidate]],
    ) -> list[Candidate]:
        """丢弃被同一 variant 内「更完整且绑定一致」的匹配严格包含的候选。"""
        ordered = sorted(
            entries,
            key=lambda item: (
                -len(item[0].node_ids),
                item[0].node_ids,
                item[1],
            ),
        )
        kept: list[tuple[_CompiledVariant, tuple[int, ...], Candidate]] = []
        seen: set[tuple[tuple[str, ...], tuple[int, ...]]] = set()
        for entry in ordered:
            compiled, token_ids, _ = entry
            binding_key = (compiled.node_ids, token_ids)
            if binding_key in seen:
                continue
            seen.add(binding_key)
            if any(_dominates(other, entry) for other in kept):
                continue
            kept.append(entry)
        return [entry[2] for entry in kept]

    def all_candidates_for_anchor(
        self, doc: Doc, anchor: Anchor
    ) -> Iterable[tuple[RuleSpec, tuple[Candidate, ...]]]:
        for rule in self.rule_set.rules_for(self.backend):
            yield rule, self.candidates_for_rule(doc, rule.id, anchor_index=anchor.index)
