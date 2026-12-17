# encoding: utf8

"""方位词结构整理的常量、统计块、DEP/SDP 上下文与参照物匹配规则。

这里只做纯规则整理：词性/放置谓词常量、可累加统计块、DEP/SDP 上下文校验，
以及参照物候选、空间角色与谓词中心语的定位。被定位物体（目标物）提取与语义闸门
适配见 ``grounding_roles.py``，逐候选校验与批处理入口见 ``localization_grounding.py``。
"""

from collections import defaultdict
from typing import Any

# --------------------------------------------------------------------------
# 一、词性与角色常量
# --------------------------------------------------------------------------

REFERENCE_POS = frozenset({"n", "r", "nh", "ni", "nl", "ns", "nz"})
"""可当参照物的词性。"""

LOCATED_POS = frozenset({"n", "r", "nh", "ni", "nl", "ns", "nz"})
"""可当目标物（被定位物体）的词性。"""

REFERENCE_LINK_LABELS = frozenset({"mDEPD", "mRang"})
"""SDP 里方位词依附参照物时使用的标记。"""

REFERENCE_SDP_LABELS = frozenset({"LOC", "DATV", "FEAT"})
"""参照物必须承担的 SDP 空间角色；时间/范围成分是 TIME/rTIME/SCO，不在此列。"""

LOCATED_ROLES = ("EXP", "PAT", "AGT")
"""目标物可承担的基础 SDP 角色（顺序即优先级）。"""

COORDINATED_LINK_LABELS = frozenset({"eCOO"})
"""并列目标物的 SDP 连接标记（「书和证据」里的并列项）。

刻意不收 `eSUCC`：它在 LTP 里更多表示「后续子句/事件」（如「…景象」），
不是同一谓词下的并列目标物；把它当并列会跨子句错选目标物。
"""

CONTENT_OBJECT_PREDICATES = frozenset({"陈列", "悬挂", "展示", "挂", "布置", "张贴", "贴"})
"""这些谓词的 CONT 可以视为被附着物（「海报贴在墙上」的海报）。"""

PLACEMENT_PREDICATES = frozenset({
    "丢", "举", "住", "倒", "停", "关", "写", "列", "刻", "包", "升", "印", "取", "困",
    "坐", "垫", "堆", "塞", "填", "存", "带", "戴", "扔", "扛", "抓", "投", "抛", "抬",
    "抱", "拉", "拖", "拿", "捆", "捡", "掉", "排", "推", "提", "插", "搁", "搬", "摆",
    "放", "晒", "晾", "栽", "沉", "泡", "泼", "洒", "流", "浮", "浸", "游", "滚", "漂",
    "灌", "爬", "画", "盖", "种", "移", "穿", "站", "系", "绑", "背", "落", "藏", "装",
    "裹", "走", "趴", "跑", "跪", "蹲", "躺", "转", "运", "送", "铺", "锁", "降", "飞",
    "位于", "停放", "储存", "坐落", "堆放", "填充", "存放", "安放", "安装", "排列",
    "搁置", "搬运", "摆放", "收藏", "放置", "种植", "移动", "覆盖", "隐藏",
    "上", "下", "出", "到", "回", "挂", "来", "贴", "起", "过", "进", "布置", "张贴",
    "悬挂", "陈列",
})
"""放置/位移/姿势类谓词；只有这类谓词才允许把 PAT/CONT 当被定位物体。"""

PLACEMENT_SUFFIXES = ("到", "在", "进", "出", "上", "下", "回", "过", "起", "来", "去", "着", "了", "给")
"""谓词后的趋向/体标记；判断前逐层剥掉。"""

NON_PLACEMENT_COMPOUNDS = frozenset({"存在", "提出", "提到", "提起"})
"""含放置字样但实际是言语/存在类谓词的词，必须先排除。"""

NON_PHYSICAL_NOUNS = frozenset({
    "世界", "义务", "事件", "事实", "事情", "价值", "价格", "任务", "作用", "信息",
    "做法", "关系", "内容", "冲突", "决定", "利益", "制度", "办法", "动作", "区别",
    "历史", "压力", "原因", "反应", "发展", "变化", "基础", "实际", "局面", "层面",
    "工作", "年代", "建议", "形势", "影响", "态度", "思想", "情况", "想法", "意义",
    "意见", "感情", "成本", "成果", "成绩", "手段", "挑战", "支出", "收入", "政策",
    "效果", "教训", "数据", "数量", "方式", "方案", "方法", "方面", "时期", "机会",
    "权利", "条件", "标准", "根据", "概念", "水平", "活动", "渠道", "状态", "现象",
    "理由", "理论", "目标", "目的", "看法", "矛盾", "知识", "研究", "社会", "程序",
    "精神", "组织", "经验", "结果", "联系", "能力", "范围", "行为", "要求", "观点",
    "规则", "角度", "计划", "语言", "说法", "责任", "质量", "趋势", "过程", "进步",
    "选择", "途径", "问题", "阶段", "需求", "领域", "风险",
})
"""常用事件/抽象名词，只用于 REL/SELF 中心语，不用于普通 EXP/PAT/AGT。

参照物本身是否「实际物体」由语义闸门（role_lexeme.json5）判定，不再依赖这份词表——
同一个词可能既有抽象义项又有实体义项（如「组织」的 tissue 义项）。
"""

# --------------------------------------------------------------------------
# 二、统计块
# --------------------------------------------------------------------------


def _is_reference_nominal(index: int, context: dict[str, Any]) -> bool:
    """可当参照物的名词：词性合适；抽象/事件名词交给 OpenHowNet 判，不按词形一刀切。"""
    return _is_nominal(index, context, REFERENCE_POS)


def _is_located_head(index: int, context: dict[str, Any]) -> bool:
    """可当 REL/SELF 中心语的名词：词性合适，且不是常用事件/抽象名词。

    普通 EXP/PAT/CONT/AGT 角色不走这个过滤器，见 NON_PHYSICAL_NOUNS 的说明。
    """
    return _is_nominal(index, context, LOCATED_POS) and context["words"][index] not in NON_PHYSICAL_NOUNS


def _allows_content_object(word: str) -> bool:
    """该谓词的 CONT 是否可当被附着物（张贴/悬挂…，不含写/画）。"""
    base = str(word)
    for _ in range(3):
        if base in CONTENT_OBJECT_PREDICATES:
            return True
        for suffix in PLACEMENT_SUFFIXES:
            if base.endswith(suffix) and len(base) > len(suffix):
                base = base[: -len(suffix)]
                break
        else:
            return False
    return False


STAT_KEYS = (
    "records",
    "kept_records",
    "dropped_records",
    "candidates",
    "kept_candidates",
    "dropped_candidates",
    "no_target",
    "errors",
)
"""可 JSON 序列化、可跨批/跨进程相加的统计键。"""


def empty_stats() -> dict[str, Any]:
    """一份可 JSON 序列化、可跨进程相加的统计块"""
    return {key: 0 for key in STAT_KEYS} | {"reasons": {}}


def merge_stats(total: dict[str, Any], delta: dict[str, Any] | None) -> dict[str, Any]:
    """把一批/一个进程的统计累加进 ``total``，返回 ``total`` 便于链式调用"""
    if not delta:
        return total
    for key in STAT_KEYS:
        total[key] = int(total.get(key, 0)) + int(delta.get(key, 0))
    reasons = total.setdefault("reasons", {})
    for reason, count in (delta.get("reasons") or {}).items():
        reasons[reason] = int(reasons.get(reason, 0)) + int(count)
    return total


# --------------------------------------------------------------------------
# 三、DEP/SDP 上下文
# --------------------------------------------------------------------------


def _head_index(head: Any, size: int) -> int | None:
    """DEP/SDP 的 1-based head -> 0-based 下标；0（根）与越界值返回 None"""
    if not isinstance(head, int) or isinstance(head, bool):
        return None
    if head <= 0 or head > size:
        return None
    return head - 1


def _children_map(heads: list[int], labels: list[str], size: int) -> dict[int, list[tuple[int, str]]]:
    mapping: dict[int, list[tuple[int, str]]] = defaultdict(list)
    for index, (head, label) in enumerate(zip(heads, labels, strict=False)):
        parent = _head_index(head, size)
        if parent is not None:
            mapping[parent].append((index, label))
    return mapping


def _validate_heads(heads: list[int], name: str, size: int) -> None:
    """head 必须是 0（根）或 1..size；非法值按工程异常处理，交给调用方 fail-open"""
    for index, head in enumerate(heads):
        if (
            not isinstance(head, int)
            or isinstance(head, bool)
            or head < 0
            or head > size
        ):
            raise ValueError(f"{name}[{index}] 非法：{head!r}（只允许 0 或 1..{size}）")


def build_context(tokens: list[str], pos: list[str], dep: dict, sdp: dict) -> dict[str, Any]:
    """把一句的 CWS/POS/DEP/SDP 收成校验用的只读上下文

    Raises:
        ValueError: 四项长度不一致、dep/sdp 缺 head/label，或 head 越界/非整数。
            调用方应 fail-open。
    """
    words = list(tokens or [])
    if not isinstance(dep, dict) or not isinstance(sdp, dict):
        raise ValueError("DEP/SDP 结果不是字典")
    heads = dep.get("head")
    dep_labels = dep.get("label")
    sdp_heads = sdp.get("head")
    sdp_labels = sdp.get("label")
    for name, value in (
        ("DEP.head", heads),
        ("DEP.label", dep_labels),
        ("SDP.head", sdp_heads),
        ("SDP.label", sdp_labels),
    ):
        if not isinstance(value, list):
            raise ValueError(f"{name} 不是列表")
    size = len(words)
    lengths = {len(pos or []), len(heads), len(dep_labels), len(sdp_heads), len(sdp_labels)}
    if lengths != {size}:
        raise ValueError(f"CWS/POS/DEP/SDP 长度不一致：words={size}, lengths={sorted(lengths)}")
    _validate_heads(heads, "DEP.head", size)
    _validate_heads(sdp_heads, "SDP.head", size)
    return {
        "words": words,
        "pos": list(pos),
        "dep_children": _children_map(heads, dep_labels, size),
        "dep_heads": [_head_index(head, size) for head in heads],
        "dep_labels": list(dep_labels),
        "sdp_children": _children_map(sdp_heads, sdp_labels, size),
        "sdp_heads": [_head_index(head, size) for head in sdp_heads],
        "sdp_labels": list(sdp_labels),
    }


def _is_nominal(index: int, context: dict[str, Any], allowed: frozenset[str]) -> bool:
    pos = context["pos"]
    return 0 <= index < len(pos) and pos[index] in allowed


def _is_dep_ancestor(target_index: int, ancestor_index: int, context: dict[str, Any]) -> bool:
    """``ancestor_index`` 是否在目标词的 DEP 祖先链上（含直接父节点）

    「桌子上的书」是直接父节点；「坐在椅子上的学生」里目标「上」的 DEP 链是
    上→在→坐→学生，中心语「学生」是更上层的祖先，也要认。
    """
    current = context["dep_heads"][target_index]
    seen: set[int] = set()
    while current is not None:
        if current in seen:
            raise ValueError(f"DEP 祖先链成环：{sorted(seen)}")
        if current == ancestor_index:
            return True
        seen.add(current)
        current = context["dep_heads"][current]
    return False


def _is_placement_predicate(word: str) -> bool:
    """谓词是否属于放置/位移/姿势类（逐层剥趋向/体标记，每层都先查排除表与词表）"""
    base = str(word)
    for _ in range(5):
        if base in NON_PLACEMENT_COMPOUNDS:
            return False
        if base in PLACEMENT_PREDICATES:
            return True
        for suffix in PLACEMENT_SUFFIXES:
            if base.endswith(suffix) and len(base) > len(suffix):
                base = base[: -len(suffix)]
                break
        else:
            return False
    return False


# --------------------------------------------------------------------------
# 四、参照物匹配与谓词定位
# --------------------------------------------------------------------------


def _reference_candidates(target_index: int, context: dict[str, Any]) -> list[tuple[int, int]]:
    """参照物候选：[(下标, 优先级)]，优先级 0 = DEP 定语，1 = SDP 依附标记

    DEP 侧「名词+方位词」是 ATT 子节点（桌子 ATT→上）；SDP 侧方位词反过来依附名词
    （上 mDEPD→桌子）。两边都收，取并集后再要求 SDP 角色是空间角色，避免只靠一棵树漏掉。
    """
    by_index: dict[int, int] = {}
    for child, label in context["dep_children"].get(target_index, []):
        if label == "ATT" and _is_reference_nominal(child, context):
            by_index[child] = min(by_index.get(child, 0), 0)
    sdp_parent = context["sdp_heads"][target_index]
    if (
        sdp_parent is not None
        and context["sdp_labels"][target_index] in REFERENCE_LINK_LABELS
        and _is_reference_nominal(sdp_parent, context)
    ):
        by_index[sdp_parent] = min(by_index.get(sdp_parent, 1), 1)
    by_index.pop(target_index, None)
    return sorted(by_index.items(), key=lambda item: (item[1], abs(item[0] - target_index), item[0]))


def _is_spatial_reference(reference_index: int, context: dict[str, Any]) -> bool:
    """参照物候选是否承担空间角色；FEAT 只认非代词参照物"""
    label = context["sdp_labels"][reference_index]
    if label not in REFERENCE_SDP_LABELS:
        return False
    if label == "FEAT" and context["pos"][reference_index] == "r":
        return False
    return True


def _resolve_predicate(reference_index: int, target_index: int, context: dict[str, Any]) -> int | None:
    """参照物的 SDP 中心语；若它正好是方位词自身/另一个方位词，沿 LOC 链再往上走一层

    实测「学校东边有一条河」：学校 LOC→东边，东边 LOC→有。参照物的中心语因此先是目标词
    「东边」，再往上一跳才是真正的谓语「有」。不跟随这一步会误判成 no_predicate。
    成环/指回自身属于工程异常，抛 ValueError 让调用方 fail-open（不是结构缺失）。
    """
    predicate = context["sdp_heads"][reference_index]
    seen: set[int] = set()
    while predicate is not None:
        if predicate in seen:
            raise ValueError(f"SDP 中心语成环：{sorted(seen)}")
        seen.add(predicate)
        if predicate == reference_index:
            raise ValueError(f"参照物 {reference_index} 的 SDP 中心语指回自身")
        if predicate == target_index or context["pos"][predicate] == "nd":
            predicate = context["sdp_heads"][predicate]
            continue
        return predicate
    return None
