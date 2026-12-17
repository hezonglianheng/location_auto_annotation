# encoding: utf8
"""逐锚点规则回退与语义确认。

选择顺序固定为：规则顺序 → 变体顺序 → figure/ground/event head → token 下标。
第一个结构合法且通过全部适用语义检查的候选被选中，之后不再尝试。

语义检查由 ``role_lexeme.json5`` 驱动：哪些角色需要校验、允许哪些词网根概念、
哪些词性跳过，都不在本模块写死。查询使用角色 head token 的 lemma（而不是原词），
并把 upos 一并传给闸门；``PROPN`` / ``PRON`` 按配置跳过。词网查不到词条时记
``uncertain``（疑惑）并放行；只有查到义项但未命中根概念才拒绝。
"""

from __future__ import annotations

from typing import Any

from extract.lexeme_check import semantic_gate
from extract.role_extract.dependency_rules import DependencyRuleEngine
from extract.lexeme_check.semantic_gate import RoleQuery, SemanticGateUnavailable
from syntax_backend.types import Anchor, Candidate, SelectionResult


def _role_policy(gate: Any, kind: str, role: str):
    """优先使用闸门自带政策；测试桩没有时回退到该语料类型的 role_lexeme。"""
    resolver = getattr(gate, "role_policy", None)
    if callable(resolver):
        try:
            policy = resolver(role)
        except Exception:  # noqa: BLE001 —— 测试桩/旧闸门没有该能力
            policy = None
        if policy is not None:
            return policy
    try:
        return semantic_gate.default_role_policy(kind, role)
    except Exception:  # noqa: BLE001 —— 配置缺失时由闸门自身报错，这里不拦截
        return None


def _invoke_gate(gate: Any, role: str, query: RoleQuery, kind: str) -> dict[str, Any]:
    """统一调用协议；兼容只有 check/check_located/check_target 的旧闸门。"""
    checker = getattr(gate, "check_role", None)
    if callable(checker):
        return checker(role, query)
    if role == "figure":
        target_checker = getattr(gate, "check_target", None)
        if kind == "direction" and callable(target_checker):
            return target_checker(query)
        located = getattr(gate, "check_located", None)
        if callable(located):
            return located(query)
        return gate.check(query)
    if role == "ground":
        return gate.check(query)
    raise RuntimeError(f"角色 {role} 没有可用的语义检查方法")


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

    if gate is None:
        raise RuntimeError(
            f"角色 {role} 的语义闸门未初始化；工程异常不得计作语义失败"
        )

    policy = _role_policy(gate, kind, role)
    if policy is not None and not policy.enabled:
        return {
            "role": role,
            "required": required,
            "ok": None,
            "reason": "not_checked",
            "word": value.word,
            "lemma": value.lemma or value.word,
            "upos": value.upos or "",
        }

    # 传给闸门的是 lemma，而不是原词；表面词只用于输出证据与对齐。
    query = RoleQuery(
        value.lemma or value.word,
        lemma=value.lemma or value.word,
        upos=value.upos,
        language=getattr(gate, "language", None),
    )
    skip_upos = getattr(policy, "skip_upos", None)
    if skip_upos is None:
        skip_upos = frozenset()
    if query.upos and query.upos in {item.upper() for item in skip_upos}:
        return {
            "role": role,
            "required": required,
            "ok": True,
            "reason": "upos_exempt",
            "word": value.word,
            "lemma": query.lemma,
            "upos": query.upos,
            "provider": getattr(gate, "provider_name", "unknown"),
            "skipped": True,
            "uncertain": False,
        }

    check = _invoke_gate(gate, role, query, kind)
    ok_value = check.get("ok")
    return {
        "role": role,
        "required": required,
        "ok": None if ok_value is None else bool(ok_value),
        "reason": check.get("reason"),
        "word": value.word,
        "lemma": check.get("lemma") or query.lemma,
        "upos": check.get("upos") or query.upos,
        "provider": check.get("provider") or getattr(gate, "provider_name", "unknown"),
        "uncertain": bool(check.get("uncertain", False)),
        "skipped": bool(check.get("skipped", False)),
        "lexeme": check.get("lexeme") or check.get("sememe"),
        "sense_id": check.get("sense_id"),
        "synset_id": check.get("synset_id"),
        "ili": check.get("ili"),
        "path": list(check.get("path") or ()),
    }


def confirm_candidate(candidate: Candidate, gate: Any, kind: str) -> dict[str, Any]:
    """检查一个候选的适用角色；工程异常原样抛出。"""
    try:
        checks = {
            role: _check_role(role, candidate, gate, kind)
            for role in ("figure", "ground", "event")
        }
    except SemanticGateUnavailable:
        raise
    except Exception:
        # 未知异常属于工程故障，不能当作普通语义不通过继续尝试。
        raise

    # 任一实际执行的语义检查失败都必须拒绝：optional 角色一旦存在，
    # 其检查与 required 角色同样具有否决权。optional 缺失、未启用角色的
    # not_checked 结果为 None，不算失败；uncertain（词网查不到）放行。
    failed = [
        result for result in checks.values() if result.get("ok") is False
    ]
    passed = not failed
    reasons = [result["reason"] for result in failed]
    uncertain = any(result.get("uncertain") for result in checks.values())
    return {
        "candidate_id": candidate.candidate_id,
        "rule_id": candidate.rule_id,
        "variant_id": candidate.variant_id,
        "status": "selected" if passed else "rejected",
        "ok": passed,
        "reason": "ok" if passed else (reasons[0] if reasons else "role_check_failed"),
        "uncertain": uncertain,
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
    attempt_candidates: list[Candidate | None] = []
    for rule in engine.rule_set.rules_for(engine.backend):
        candidates = engine.candidates_for_rule(doc, rule.id, anchor_index=anchor.index)
        if not candidates:
            attempts.append(
                {
                    "rule_id": rule.id,
                    "status": "no_structural_match",
                }
            )
            attempt_candidates.append(None)
            continue
        for candidate in candidates:
            try:
                verdict = confirm_candidate(candidate, gate, kind)
            except SemanticGateUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001 —— 单候选工程故障保留已完成证据
                attempts.append(
                    {
                        "candidate_id": candidate.candidate_id,
                        "rule_id": candidate.rule_id,
                        "variant_id": candidate.variant_id,
                        "stage": "lexeme_check",
                        "status": "error",
                        "reason": repr(exc),
                    }
                )
                attempt_candidates.append(candidate)
                return SelectionResult(
                    anchor=anchor,
                    status="error",
                    selected=None,
                    attempts=tuple(attempts),
                    attempt_candidates=tuple(attempt_candidates),
                )
            attempts.append(verdict)
            attempt_candidates.append(candidate)
            if verdict["ok"]:
                return SelectionResult(
                    anchor=anchor,
                    status="selected",
                    selected=candidate,
                    attempts=tuple(attempts),
                    attempt_candidates=tuple(attempt_candidates),
                )
    return SelectionResult(
        anchor=anchor,
        status="rejected",
        selected=None,
        attempts=tuple(attempts),
        attempt_candidates=tuple(attempt_candidates),
    )
