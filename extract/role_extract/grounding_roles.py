# encoding: utf8

"""被定位物体（目标物）角色提取。

在前序结构规则给出的参照物/谓词基础上提取 EXP/PAT/AGT/CONT/SELF/REL 目标物候选，
包括并列项（eCOO）与同角色兄弟的消歧。
"""

from typing import Any

from extract.role_extract.grounding_structure import (
    COORDINATED_LINK_LABELS,
    LOCATED_POS,
    LOCATED_ROLES,
    _allows_content_object,
    _is_dep_ancestor,
    _is_located_head,
    _is_nominal,
    _is_placement_predicate,
)

def _located_candidates(
    predicate_index: int,
    target_index: int,
    reference_index: int,
    context: dict[str, Any],
    exclude: set[int],
) -> list[dict[str, Any]]:
    """在一个共同 SDP 中心语下找被定位物体，返回按优先级排列的候选。

    同一角色可能有多个并列目标物（「书和证据」里一个标 PAT、一个标 eCOO，
    或两个都标 EXP）。这里把**同一角色**下的候选都返回，而不是只取 index 最小的那个：
    后续目标物语义检查可以逐个尝试，避免“先选到抽象词就误杀整条记录”。
    `SELF/REL` 分支也会带上其 eCOO 并列成员；`eSUCC` 是后续子句连接，不当并列。
    不跨优先级角色回退——例如 PAT 存在时不会退而取 AGT（主语不是被放置物）。
    """
    predicate_word = context["words"][predicate_index]
    placement = _is_placement_predicate(predicate_word)
    predicate_label = context["sdp_labels"][predicate_index]
    predicate_head = context["sdp_heads"][predicate_index]

    def make(index: int, role: str) -> dict[str, Any]:
        return {"index": index, "word": context["words"][index], "role": role}

    all_children = context["sdp_children"]

    def coordinated_related(start_indices: list[int]) -> list[int]:
        """收集 eCOO 并列组里的其他名词（双向）。

        LTP 可能把并列中心语标成 `eCOO`、也可能把它作为别的成员的 `eCOO` 子节点：
          - 「证据(EXP) + 书(eCOO)」：从中心语向下找子节点；
          - 「证据(eCOO) + 书」：从 eCOO 成员沿 SDP head 向上找中心语。
        两个方向都走，避免「先拿到抽象成员就误杀」。
        """
        found: set[int] = set()
        stack = list(start_indices)
        seen: set[int] = set()
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            if node not in (target_index, reference_index) and _is_nominal(node, context, LOCATED_POS):
                if context["sdp_labels"][node] in COORDINATED_LINK_LABELS:
                    found.add(node)
                    parent = context["sdp_heads"][node]
                    if (
                        parent is not None
                        and parent not in exclude
                        and parent not in (target_index, reference_index)
                        and _is_nominal(parent, context, LOCATED_POS)
                    ):
                        # eCOO 成员向上找并列中心语（LTP 可能把中心语标成 EXP/PAT）。
                        found.add(parent)
                        stack.append(parent)
            for child, label in all_children.get(node, []):
                if (
                    label in COORDINATED_LINK_LABELS
                    and child not in exclude
                    and child not in (target_index, reference_index)
                    and _is_nominal(child, context, LOCATED_POS)
                ):
                    found.add(child)
                    stack.append(child)
        return sorted(found)

    def same_role_siblings(candidate: int) -> list[int]:
        """同一 SDP 中心语下、与 candidate 同角色的其他名词。

        LTP 对三个以上并列项可能把首尾都标成直接角色（EXP），中间项标 eCOO：
        「证据(EXP) + 资料(eCOO) + 书(EXP)」。只沿 eCOO 走不到末尾的「书」，
        因此 SELF/REL 还要在共同 SDP 中心语下补同角色兄弟。
        """
        anchor = context["sdp_heads"][candidate]
        if anchor is None:
            return []
        label = context["sdp_labels"][candidate]
        role = context["sdp_labels"][anchor] if label in COORDINATED_LINK_LABELS else label
        return sorted(
            child
            for child, child_label in all_children.get(anchor, [])
            if child_label == role
            and child != candidate
            and child not in exclude
            and child not in (target_index, reference_index)
            and _is_nominal(child, context, LOCATED_POS)
        )

    if predicate_label.startswith("r"):
        allowed = {"rEXP", "rPAT", "rCONT", "rAGT"} if placement else {"rAGT", "rEXP"}
        if predicate_label in allowed:
            if (
                predicate_head is not None
                and predicate_head not in exclude
                and predicate_head not in (target_index, reference_index)
                and _is_located_head(predicate_head, context)
            ):
                related = {
                    child for child in coordinated_related([predicate_head]) if child != predicate_head
                } | set(same_role_siblings(predicate_head))
                return [make(predicate_head, "REL")] + [
                    make(child, context["sdp_labels"][child]) for child in sorted(related)
                ]
            if placement:
                return []
        elif placement:
            return []

    if _is_nominal(predicate_index, context, LOCATED_POS):
        if (
            _is_located_head(predicate_index, context)
            and _is_dep_ancestor(target_index, predicate_index, context)
            and predicate_index not in exclude
            and predicate_index not in (target_index, reference_index)
        ):
            related = {
                child for child in coordinated_related([predicate_index]) if child != predicate_index
            } | set(same_role_siblings(predicate_index))
            return [make(predicate_index, "SELF")] + [
                make(child, context["sdp_labels"][child]) for child in sorted(related)
            ]
        return []

    if placement:
        roles = list(LOCATED_ROLES[:2])
        if _allows_content_object(predicate_word):
            roles += ["CONT"]
        roles += ["AGT"]
    else:
        roles = ["EXP", "AGT"]

    children = context["sdp_children"].get(predicate_index, [])

    def allowed_child(child: int, label: str, role: str) -> bool:
        return (
            label == role
            and child not in exclude
            and child not in (target_index, reference_index)
            and _is_nominal(child, context, LOCATED_POS)
        )

    for role in roles:
        found = sorted(child for child, label in children if allowed_child(child, label, role))
        if found:
            # 同一角色下的并列项（书和证据）也参与目标物检查；
            # 放在直接角色候选之后，优先保留直接标注为目标物的那个。
            coordinated = [
                child
                for child in coordinated_related([predicate_index] + found)
                if child not in found
            ]
            return [make(child, role) for child in found] + [
                make(child, context["sdp_labels"][child]) for child in coordinated
            ]

    # 没有直接角色标注、只剩并列连接时，仍把它们作为候选交给语义检查。
    coordinated = coordinated_related([predicate_index])
    return [make(child, context["sdp_labels"][child]) for child in coordinated]


def _located_for(
    predicate_index: int,
    target_index: int,
    reference_index: int,
    context: dict[str, Any],
    exclude: set[int],
) -> dict[str, Any] | None:
    """兼容旧调用：返回第一个目标物候选；找不到返回 None。"""
    candidates = _located_candidates(predicate_index, target_index, reference_index, context, exclude)
    return candidates[0] if candidates else None


def _verb_for(
    predicate_index: int | None,
    target_index: int,
    reference_index: int,
    context: dict[str, Any],
) -> dict[str, Any] | None:
    """谓词：优先取 SDP 中心语里的动词；SDP 给不出时沿目标词的 DEP 祖先链找动词。

    「桌子上的书」这类没有谓词的定中结构返回 None，而不是把中心名词当动词。
    """
    if predicate_index is not None and context["pos"][predicate_index].startswith("v"):
        return {"index": predicate_index, "word": context["words"][predicate_index]}

    current = context["dep_heads"][target_index]
    seen: set[int] = set()
    while current is not None and current not in seen:
        seen.add(current)
        if current not in (target_index, reference_index) and context["pos"][current].startswith("v"):
            return {"index": current, "word": context["words"][current]}
        current = context["dep_heads"][current]
    return None
