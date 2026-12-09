# encoding: utf8
"""逐锚点规则回退与 HowNet 确认。

选择顺序固定为：规则顺序 → 变体顺序 → figure/ground/event head → token 下标。
第一个结构合法且通过全部适用 HowNet 检查的候选被选中，之后不再尝试。
"""

from __future__ import annotations

from typing import Any

from extract.dependency_rules import DependencyRuleEngine
from extract.localization_grounding import HowNetUnavailable
from syntax_backend.types import Anchor, Candidate, SelectionResult


def _check_role(
    role: str,
    candidate: Candidate,
    gate: Any,
    kind: str,
) -> dict[str, Any]:
    value = candidate.role(role)
    required = bool(candidate.requirements.get(role, False))
    if value is None:
        if required:
            return {
                "role": role,
                "required": True,
                "ok": False,
                "reason": "missing_required_role",
                "word": None,
            }
        return {
            "role": role,
            "required": False,
            "ok": None,
            "reason": "optional_absent",
            "word": None,
        }

    if role == "event":
        return {
            "role": role,
            "required": required,
            "ok": None,
            "reason": "not_checked",
            "word": value.word,
        }
    if gate is None:
        raise RuntimeError(
            f"角色 {role} 的 HowNet 闸门未初始化；工程异常不得计作语义失败"
        )

    if kind == "localization":
        if role == "figure":
            check = gate.check_located(value.word)
        else:
            check = gate.check(value.word)
    elif kind == "direction":
        if role == "figure":
            check = (
                gate.check_target(value.word)
                if hasattr(gate, "check_target")
                else gate.check_located(value.word)
            )
        else:
            # 旧政策不检查趋向动词的 ground/event 义原。
            return {
                "role": role,
                "required": required,
                "ok": None,
                "reason": "not_checked",
                "word": value.word,
            }
    else:
        raise ValueError(f"未知语料类型：{kind!r}")

    return {
        "role": role,
        "required": required,
        "ok": bool(check.get("ok")),
        "reason": check.get("reason"),
        "word": value.word,
        "sememe": check.get("sememe"),
        "sense_id": check.get("sense_id"),
        "path": list(check.get("path") or ()),
    }


def confirm_candidate(candidate: Candidate, gate: Any, kind: str) -> dict[str, Any]:
    """检查一个候选的适用角色；工程异常原样抛出。"""
    try:
        checks = {
            role: _check_role(role, candidate, gate, kind)
            for role in ("figure", "ground", "event")
        }
    except HowNetUnavailable:
        raise
    except Exception:
        # 未知异常属于工程故障，不能当作普通语义不通过继续尝试。
        raise

    # 任一实际执行的 HowNet 检查失败都必须拒绝：optional 角色一旦存在，
    # 其语义检查与 required 角色同样具有否决权。optional 缺失、event 的
    # not_checked 结果为 None，不算失败。
    failed = [
        result for result in checks.values() if result.get("ok") is False
    ]
    passed = not failed
    reasons = [result["reason"] for result in failed]
    return {
        "candidate_id": candidate.candidate_id,
        "rule_id": candidate.rule_id,
        "variant_id": candidate.variant_id,
        "status": "selected" if passed else "rejected",
        "ok": passed,
        "reason": "ok" if passed else (reasons[0] if reasons else "role_check_failed"),
        "role_checks": checks,
    }


def select_for_anchor(
    anchor: Anchor,
    engine: DependencyRuleEngine,
    doc,
    gate: Any,
    *,
    kind: str | None = None,
) -> SelectionResult:
    """按规则顺序尝试，首次通过即停止该锚点后续规则/候选。"""
    kind = kind or engine.rule_set.kind
    attempts: list[dict[str, Any]] = []
    for rule in engine.rule_set.rules_for(engine.backend):
        candidates = engine.candidates_for_rule(doc, rule.id, anchor_index=anchor.index)
        if not candidates:
            attempts.append(
                {
                    "rule_id": rule.id,
                    "status": "no_structural_match",
                    "reason": "no_structural_match",
                }
            )
            continue
        for candidate in candidates:
            confirmation = confirm_candidate(candidate, gate, kind)
            attempts.append(confirmation)
            if confirmation["ok"]:
                return SelectionResult(
                    anchor=anchor,
                    status="selected",
                    selected=candidate,
                    attempts=tuple(attempts),
                )
    return SelectionResult(
        anchor=anchor,
        status="rejected",
        selected=None,
        attempts=tuple(attempts),
    )
