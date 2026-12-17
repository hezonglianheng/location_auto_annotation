# encoding: utf8

"""空间语义 agent 的结构化输出模型、语义判定结果与特征校验工具。

从 spatial_agents.py 拆出；输出模型字段、校验口径与动态特征模型保持原样。
"""

from pydantic import Field, create_model

from utils.agent.structured_schema import ClosedModel, FeatureMap


# --------------------------------------------------------------------------
# 一、结构化输出的结果模型
# --------------------------------------------------------------------------


class SemanticVerdict(ClosedModel):
    """句法语义**合并**判：一项判定、一段理由

    SemanticAgent 已改为直接复用语料筛选的 ``grammar_semantic``；本模型保留供
    旧诊断接口使用，正式 all_in_one 不再输出或重判这一项。判定在同一次筛选调用里给出。
    is_fluent 不在这里：那是代码直接取的（见 semantic_verdict_result）
    ——让模型再多吐一个能从前一项推出的布尔，只会多一处自相矛盾的可能，
    还要再定谁权威。

    “句法语义”= 语法通顺 + 一般语义完整/自洽，**不含**空间关系合不合理：
    空间义与空间自洽由筛选阶段的 extractable 两侧把关。
    """

    grammar_semantic: bool = Field(
        description="整句的句法语义是否合理：成分是否完整、搭配与语序是否合法、虚词是否用得对、"
        "是否属于现代汉语的规范表达，且一般语义完整、自洽（没有内容混杂/内容残缺）。"
        "这一项**只看句法语义本身**，与句子表达的空间关系合不合理无关"
        "——空间再离谱，只要句法语义没问题即为 true"
    )
    grammar_semantic_reason: str = Field(
        description="这一项的判断依据：哪里不合语法或语义不自洽，或为什么没问题"
    )


def semantic_verdict_result(
    grammar_semantic: bool,
    grammar_semantic_reason: str,
    *,
    source: str = "llm",
) -> dict:
    """一次成功的句法语义判定 → 返回 dict（SemanticAgent 的筛选结果适配与诊断回退共用）

    is_fluent 直接取合并判定，算式只写在这里；正式三条标注链路复用已完成的句对筛选结果，
    不在 all_in_one 或其他正式标注步骤里重复筛选。
    空间义与空间自洽不在这一步重判，由筛选阶段的 extractable 两侧把关。

    reason 就是这一项的理由，供闸门措辞与人工阅读用。
    """
    return {
        "is_fluent": bool(grammar_semantic),
        "reason": grammar_semantic_reason,
        "source": source,
    }


def semantic_blank(source: str, reason: str) -> dict:
    """没判出来时的同形返回（--no-llm / 调用失败 / 模型没给出字段）

    键集与 semantic_verdict_result 一致，只是判定与理由留空：落盘形状不随「判没判出来」
    而变，汇总与对账才能按同一套键去读（图里的闸门只看 is_fluent 为 None 这一种）。
    """
    return {
        "is_fluent": None,
        "reason": reason,
        "source": source,
    }


class RealityVerdict(ClosedModel):
    """reality_agent 的输出：关注词在这一句里是不是在表达本类语料认定的空间语义"""

    is_spatial_scene: bool = Field(
        description="句中的关注词（方位词/趋向动词）是否用于表达本类语料认定的空间语义；"
        "引申（会上/理论上）、时间（三天内）、时体与结果（笑起来/看出来）、比喻（走出困境）"
        "等用法一律为 false"
    )
    reason: str = Field(description="判断依据，需说清关注词在这一句里的意思，以及为什么算（或不算）现实空间")


class SchemaVerdict(ClosedModel):
    """schema_agent 查表未命中时的输出"""

    schema_name: str = Field(
        description="该句所属的 schema 名。给了候选名单时必须从名单里原样照抄一个，不许自己造名字、"
        "也不许改编号（名单为空、即这一类还没收录图式时，按「组名 + 编号」的格式自行命名："
        "消息里给组名就用组名，没给才用关注词本身）"
    )
    reason: str = Field(description="选择依据，需说明关注词表达的空间关系，以及依据语感理解的空间语义特征与所选 schema 的命中条件如何对应")


class JudgeVerdict(ClosedModel):
    """judge_agent 交 LLM 判断时的输出（表里没给结论才是这条路：格子标了 ○、留空非法、或这一对没收录）"""

    same_meaning: bool = Field(description="两句话的意义是否相同")
    reason: str = Field(description="判断依据，需说明替换词带来的语义差别")


class SynonymVerdict(ClosedModel):
    """synonym_agent 的独立结构化输出；判断标准由用户填写的提示语决定。"""

    same_meaning: bool = Field(description="两句话是否同义")
    reason: str = Field(description="判断理由")


class FreeFeatures(ClosedModel):
    """特征类别表未填写时 feature_agent 的兜底输出

    ``features`` 业务上仍是 ``dict[str, Any]``；出站时由 FeatureMap 编成闭合的
    ``{key, value_json}`` 条目数组，验证时还原（原因见 structured_schema）。
    """

    features: FeatureMap = Field(
        default_factory=dict,
        description="从句子中读出的空间语义特征，键为特征名，值为该特征上的取值",
    )


# --------------------------------------------------------------------------
# 特征类别表校验与动态特征模型
# --------------------------------------------------------------------------


def _validate_feature_classes(feature_classes: list[dict], *, source: str | None = None) -> None:
    """校验特征类别表填得能用

    校验刻意留在构造期（而不是等跑到模型）：表填错属于配置问题，应该在启动时就报，
    而不是每条记录吞一次、把错误混进结果里。

    source 是这张表的实际路径，只用于报错信息（表按语料类型分组，写死路径会指错文件）。
    """
    where = source or "feature_classes.json5"
    for feature_class in feature_classes:
        key = feature_class.get("key") or ""
        if not key.isidentifier():
            raise ValueError(
                f"特征类别的 key {key!r} 不是合法的字段名（不能含空格/连字符等），"
                f"请修改 {where}。"
            )
    if len({c["key"] for c in feature_classes}) != len(feature_classes):
        raise ValueError(f"特征类别表里有重复的 key，请修改 {where}。")


def validate_feature_values(features: dict, feature_classes: list[dict]) -> dict:
    """结构化输出**之后**的业务校验（A2）：闭集取值、缺失、未定义标签

    _feature_model 建的模型只约束了形状（每类一个 list[str]），**没有**把配置里的闭集 values
    变成枚举约束。于是格式完全合法的输出仍可能含未定义标签、近义拼写或不符合该维度约定的
    取值，后果是 schema 查表静默未命中、或整条记录意外降级到 LLM 兜底——看起来却一切正常。
    这类问题不能只靠提示语约束，必须在产出之后查一遍。

    闭集与开放分开处理：
      - 类别表里 `values` 非空的按**闭集**查：取值必须在里面，否则记进 undefined；
      - 没写 values 的是**开放**类，只查取值本身是不是非空字符串（没有可对照的清单）。

    空列表**不判失败**：某维度在这一句里确实可能不适用（现有测试也把空特征当合法），
    所以只在闭集类里记 missing，由调用方决定要不要复核——不把合法空值误伤成错误。

    Args:
        features (dict): 模型给出的特征对象 {key: [取值, ...]}
        feature_classes (list[dict]): 特征类别表（键与取值清单的真源）

    Returns:
        dict: {"ok": bool, "undefined": {key: [越界取值, ...]}, "missing": [闭集但没取值的 key, ...],
               "open": [开放类的 key, ...], "unfilled": [类别表里没定义的 key, ...]}
               —— flat、deep、all_in_one 三条路共用同一份口径，对同一个特征对象给出同一个结果。
    """
    declared = {str(c.get("key")): c for c in feature_classes or [] if isinstance(c, dict) and c.get("key")}
    closed: dict[str, set[str]] = {}
    for key, feature_class in declared.items():
        values = [str(v) for v in (feature_class.get("values") or []) if str(v)]
        if values:
            closed[key] = set(values)

    undefined: dict[str, list[str]] = {}
    missing: list[str] = []
    unfilled: list[str] = []
    open_keys: list[str] = []

    for key, values in (features or {}).items():
        key = str(key)
        if key not in declared:
            unfilled.append(key)
            continue
        items = [v for v in (values or []) if isinstance(v, str) and v.strip()]
        if key not in closed:
            open_keys.append(key)
            continue
        allowed = closed[key]
        outside = sorted({v for v in items if v not in allowed})
        if outside:
            undefined[key] = outside
        elif not items:
            missing.append(key)

    return {
        "ok": not undefined and not missing and not unfilled,
        "undefined": undefined,
        "missing": sorted(missing),
        "open": sorted(open_keys),
        "unfilled": sorted(unfilled),
    }


def _feature_model(feature_classes: list[dict]):
    """按类别表建结构化输出模型：每类一个列表字段（flat 与 deep 共用同一个形状）

    key 是汉语也是合法的 Python 标识符，可以直接当 pydantic 字段名（合法性由调用方先校验）；
    含空格、连字符之类的键不行（见 _validate_feature_classes）。
    """
    fields = {
        feature_class["key"]: (
            list[str],
            Field(
                default_factory=list,
                description=f"{feature_class.get('name') or feature_class['key']}："
                f"{feature_class.get('description') or ''}".strip(),
            ),
        )
        for feature_class in feature_classes
    }
    return create_model("SemanticFeatures", __config__=ClosedModel.model_config, **fields)
