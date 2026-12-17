# encoding: utf8
"""语料记录字段、v3 兼容读取与结果 jsonl 落盘。

包含语料读取与三级行号/来源文档编号、稳定句子 ID 与候选键、原文 token 与
字符区间定位/替换、结果 schema 版本校验、输出路径以及 jsonl 读写。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils.corpus import filter_funcs
from extract.llm_screen import sentence_screening


# --------------------------------------------------------------------------
# 二、语料读取与切片处理
# --------------------------------------------------------------------------


def read_corpus(
    path: str | Path,
    limit: int | None = None,
    offset: int = 0,
    *,
    judge_only: bool = False,
    prepared_only: bool = False,
) -> list[dict]:
    """读 results/location_corpus.jsonl 一类语料

    每行形如：
        {"sentence": ["在", "桌子", "上", "。"], "source_file": "...",
         "filter_methods": ["locality_phrase"], "match_tree": [{"index": 2, "word": "上", "children": []}]}

    Args:
        path (str | Path): 语料文件路径
        limit (int, optional): 最多读多少行，None 表示不限；<=0 明确返回空列表
        offset (int): 跳过多少行；judge_only=True 时按**过滤后的可用语料**计数
        judge_only (bool): True 时只返回 screening_status 为 true/no_llm 的记录；
            旧语料（没有 screening 字段）按 no_llm 处理。默认 False 保持旧调用行为。

    行号分层保留（D2），三样各是各的口径，不要互相覆盖：
        source_line_no   源语料（抽样前那份）里的行号，由 word_sampler 写入，落到产物里不再变
        input_line_no    本次输入文件里的物理行号（从 1 开始）
        line_no          与 input_line_no 同值，是历史字段名：排序键按它算；
                         记录 id 的第二段现在优先用 source_line_no（见 record_line_no），
                         取不到才退回它。保留原名才能让旧产物与对账脚本继续工作

    另写 source_document_no：来源文档在**本次输入**里第几篇（1 起，按首次出现顺序）。
    它就是 id 的首段（见 record_document_no），所以 --offset 从语料中间起跑时，前面没遇到的
    文档不占号，编号会从头重排——id 本来就是文件内口径，跨文件溯源看 sentence_id。

    旧写法无条件把 line_no 覆盖成当前行号，于是抽样阶段写的源行号被吃掉：文件重排、
    重新抽样或合并之后就再也说不清这条记录原先是哪一句。现在源行号先让位给
    source_line_no，再写本次的行号——两个都有值时互不干扰。

    Returns:
        list[dict]: 每条记录原样返回，另加上述三个行号字段
    """
    if limit is not None and limit <= 0:
        # 计数限制为非正数时明确表示“取 0 条”，不能先读入一条再因 len>=limit 退出。
        return []
    records: list[dict] = []
    document_numbers: dict[str, int] = {}
    eligible_seen = 0
    with open(path, "r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            if not line.strip():
                continue
            if not (judge_only or prepared_only) and line_no <= offset:
                continue
            record = json.loads(line)
            if judge_only or prepared_only:
                if prepared_only:
                    from replace import corpus_pairs

                    if "pair_schema_version" not in record:
                        raise ValueError(
                            f"{path} 第 {line_no} 行不是替换阶段产出的句子对；"
                            "请先运行 python replace，再将其输出传给标注入口"
                        )
                    eligible = corpus_pairs.is_prepared_pair(record)
                else:
                    eligible = sentence_screening.is_judgement_eligible(record)
                    if eligible:
                        from utils.corpus.spatial_records import is_v3_record, v3_focus_words

                        if is_v3_record(record) and not v3_focus_words(record):
                            eligible = False
                if not eligible:
                    continue
                eligible_seen += 1
                if eligible_seen <= offset:
                    continue
            records.append(prepare_corpus_record(record, line_no, document_numbers))
            if limit is not None and len(records) >= limit:
                break
    return records


SOURCE_DOCUMENT_KEYS = ("source_file", "source_document_id", "source_document")
"""记录里「这条语料出自哪篇原始文章」的候选字段，按优先级取第一个非空值

筛选阶段主要写 source_file（见 entry_in_win/entry_in_linux 的记录构造），它是文件的完整
路径；同一篇文章被拆成多个输入文件时，靠它区分来源。"""


def _record_source_blocks(record: dict) -> list[dict]:
    """承载来源字段的块，优先级：落盘结果 source 块 -> 顶层（本批次）-> v3 上游 sources 块。"""
    if not isinstance(record, dict):
        return []
    blocks: list[dict] = []
    source = record.get("source")
    if isinstance(source, dict):
        blocks.append(source)
    blocks.append(record)
    sources = record.get("sources")
    if isinstance(sources, dict) and sources is not record:
        blocks.append(sources)
    return blocks


def source_value(record: dict, key: str):
    """按来源块优先级取一个来源字段（原始 v3 的 sources / 顶层 / 结果 source 块）。"""
    for block in _record_source_blocks(record):
        value = block.get(key)
        if isinstance(value, str):
            if value.strip():
                return value
        elif value is not None:
            return value
    return None


def sentence_span(record: dict) -> list[int] | None:
    """记录的原文句子区间：兼容顶层与原始 v3 sources.sentence_span。"""
    value = source_value(record, "sentence_span")
    if isinstance(value, (list, tuple)):
        return list(value)
    return None


def source_document_id(record: dict) -> str | None:
    """这条语料出自哪一篇原始文章（source_file 等字段的第一个非空值）

    稳定 ID 要有它：同一句文本可能来自多篇不同文章，**内容相同不等于来源相同**，
    去重（看内容哈希）与溯源（看来源）是两件事，不能并成一个字段。
    """
    for block in _record_source_blocks(record):
        for key in SOURCE_DOCUMENT_KEYS:
            value = block.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def prepare_corpus_record(record: dict, line_no: int, document_numbers: dict[str, int]) -> dict:
    """给一条已读入的语料补三级行号与来源文档编号（read_corpus 与限额抽样共用）。

    read_corpus 边读边补；限额抽样先选出记录、再按**选中的顺序**补，两者口径必须一致：
    记录里已带行号（抽样产物写的是源行号）就先留成 source_line_no，不用本次物理行号顶掉。
    document_numbers 由调用方持有，按首次出现顺序写 source_document_no；上游残留的旧编号
    一律重算，否则两份语料拼在一起时会出现同一编号指两篇文档。
    """
    source_line_no = record.get("source_line_no")
    if source_line_no is None and isinstance(record.get("sources"), dict):
        from utils.corpus.spatial_records import is_v3_record

        if is_v3_record(record):
            source_line_no = record["sources"].get("source_line_no")
    if source_line_no is None:
        source_line_no = record.get("line_no")
    record["source_line_no"] = source_line_no
    record["input_line_no"] = line_no
    record["line_no"] = line_no
    document = source_document_id(record)
    if document is None:
        record.pop("source_document_no", None)
    else:
        if document not in document_numbers:
            document_numbers[document] = len(document_numbers) + 1
        record["source_document_no"] = document_numbers[document]
    return record


def prepare_selected_records(rows: Iterable[tuple[int, dict]]) -> list[dict]:
    """把限额抽样选出的 (物理行号, 记录) 补成 read_corpus 同口径的记录列表。

    抽样模块为省内存只逐行产出被选中的记录；这里统一补行号与来源文档编号，避免 annotate
    入口为“抽样”与“不抽样”维护两套记录形状。
    """
    document_numbers: dict[str, int] = {}
    return [prepare_corpus_record(record, line_no, document_numbers) for line_no, record in rows]


def content_hash(text: str | Iterable[str]) -> str:
    """句子文本的指纹（查重用）：先按 normalize 规整，再取 sha1 的前 12 位

    参数是分词切片或拼好的句子都行（join_slice 后再 normalize）。它**只回答「这两句文本
    是不是一样」**，不含来源信息：同一句出现在两篇文章里哈希相同，那正是它的用途
    ——查重。要与来源区分时另看 source_document_id。
    """
    return filter_funcs.content_hash(text)


def record_document_no(record: dict) -> int | None:
    """记录 id 首段要用的来源文档编号：本次输入里第几篇来源文档（1 起）

    read_corpus 按首次出现顺序写进顶层；落盘后的结果记录把它收在 `source` 块里
    （见 spatial_graphs.serialize_pair）。两种形状都认，先看 `source` 块再看顶层。

    只接受正整数（排除 bool）、整值浮点数与纯数字字符串；取不到或不是正整数都返回
    None——0 与 "?" 不是「第几篇文档」，不能拼进 id。
    """
    containers = _record_source_blocks(record) if isinstance(record, dict) else []
    for container in containers:
        if not isinstance(container, dict):
            continue
        value = container.get("source_document_no")
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value >= 1:
            return value
        if isinstance(value, float) and value.is_integer() and value >= 1:
            return int(value)
        if isinstance(value, str) and value.strip().isdigit():
            number = int(value.strip())
            if number >= 1:
                return number
    return None


def record_line_no(record: dict) -> int | None:
    """记录 id 第二段要用的行号：源行号优先，其次输入行号，最后历史字段 line_no

    两种记录形状都认：跑批中的语料记录把行号放在顶层（见 read_corpus），
    落盘后的结果记录把它们收在 `source` 块里（见 spatial_graphs.serialize_pair）。
    每个键先看 `source` 块、再看顶层，三个键之间严格按上面的优先序。

    只接受整数（排除 bool）、整值浮点数与纯数字字符串；取不到或不是数字都返回 None，
    绝不把 "None" / "1.0" 这类字面量拼进 id。
    """
    containers = _record_source_blocks(record) if isinstance(record, dict) else []
    for key in ("source_line_no", "input_line_no", "line_no"):
        for container in containers:
            if not isinstance(container, dict):
                continue
            value = container.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                return value
            if isinstance(value, float) and value.is_integer():
                return int(value)
            if isinstance(value, str) and value.strip().isdigit():
                return int(value.strip())
    return None


def sentence_id(record: dict) -> str | None:
    """与文件顺序无关的句子稳定 ID：`来源文档#源行号#文本指纹`

    三段各管一件事，缺一段就换成占位符而不是编造：
        来源文档   source_document_id（区分同文多源；缺失记 "unknown-doc"）
        源行号     source_line_no，其次 input_line_no（缺失记 "?"）
        文本指纹   content_hash(sentence)（内容变了 ID 就变，重排不影响）

    为什么不用纯行号：文件重排、重新抽样或换一份输入后，同一个行号指的是另一句，
    两份产物的 ID 会撞在一起却说的不是同一件事（D2）。为什么不用纯内容哈希：
    同一句在多篇文章里各出现一次时它们是不同的样本，合并后会被误判成重复。

    Returns:
        str | None: 稳定 ID；记录里连句子都没有（坏记录）时返回 None，不编造。
    """
    sentence = (record or {}).get("sentence")
    if not sentence:
        return None
    from utils.corpus.spatial_records import is_v3_record

    if is_v3_record(record):
        line_no = record_line_no(record)
    else:
        line_no = (record or {}).get("source_line_no")
        if line_no is None:
            line_no = (record or {}).get("input_line_no")
    return "#".join(
        (
            source_document_id(record) or "unknown-doc",
            str(line_no) if isinstance(line_no, int) else "?",
            content_hash(sentence),
        )
    )


def candidate_key(sentence_id_: str | None, focus_index, replacement) -> str | None:
    """候选唯一键 (sentence_id, focus 位置, replacement)（D1）

    「抽样单元」「候选单元」「最终有效句对」是三个不同的口径，只有候选单元需要唯一键：
    一句抽中两个词、两个词又各有好几个替换词，(句子, 位置, 替换词) 才唯一确定一条候选。
    sentence_id 已经含来源与文本指纹，所以跨文件也不会撞。

    focus_index 是原句分词里的 token 下标（0 基），不是「第几个关注词」：同一句两处同一个
    词（上@3 与 上@5）各是一个位置，光看词分不开。

    Returns:
        str | None: 唯一键；缺 sentence_id 或替换词时返回 None（不拼出不完整的键）。
    """
    if not sentence_id_ or not isinstance(replacement, str) or not replacement:
        return None
    return f"{sentence_id_}|{focus_index if focus_index is not None else '?'}|{replacement}"


def join_slice(sentence_slice: Iterable[str]) -> str:
    """把分词切片拼回句子字符串

    语料里的标点是独立 token（有的还带尾空格，如 ": "），所以直接无缝拼接，
    不做任何再切分或补空格。
    """
    return "".join(sentence_slice)


def _raw_span_pair(value: Any) -> tuple[int, int] | None:
    """把候选里的字符区间收成 (start, end)；长度、类型或边界不对时给 None

    这里刻意只认整数：token 下标与原文的字符偏移是两套坐标，布尔值和浮点数
    都不该被当作字符位置静默转换。
    """
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    start, end = value
    if isinstance(start, bool) or isinstance(end, bool):
        return None
    if not isinstance(start, int) or not isinstance(end, int):
        return None
    return start, end


def raw_sentence(record: dict) -> str | None:
    """记录里保留空白的原文；旧记录没有原文时返回 None

    认三种形状，都是现有数据里真实存在的：

    - v3 的 consumer 视图：``sentence`` 是 token 列表，原文在 ``raw_sentence``；
    - 直接读入的 v3 记录：``sentence`` 是原文，``tokens`` 是非空白 token；
    - replace 句对：原文在顶层 ``raw_sentence``（b 侧见 pair_raw_sentence）。

    返回值是原文，**不是** ``join_slice(tokens)``：中文标点、英文句内空格、
    日文全角空格都要原样保留给模型。旧记录确实没有原文时才由调用方回退
    ``join_slice``，这里不替它造一份。
    """
    if not isinstance(record, dict):
        return None
    raw = record.get("raw_sentence")
    if isinstance(raw, str) and raw:
        return raw
    sentence = record.get("sentence")
    tokens = record.get("tokens")
    if isinstance(sentence, str) and sentence and isinstance(tokens, list):
        return sentence
    return None


def record_tokens(record: dict) -> list[str]:
    """记录的无空白 token 列表：原始 v3 取 tokens，旧记录/句对取 sentence 切片。"""
    if not isinstance(record, dict):
        return []
    tokens = record.get("tokens")
    if isinstance(tokens, list) and tokens and all(isinstance(item, str) for item in tokens):
        return tokens
    sentence = record.get("sentence")
    if isinstance(sentence, list) and sentence and all(isinstance(item, str) for item in sentence):
        return sentence
    return []


def pair_raw_sentence(record: dict, side: str) -> str | None:
    """句对某一侧的原文：a 侧是 ``raw_sentence``，b 侧是 ``replacement_raw_sentence``

    没有 raw 字段的旧句对返回 None，调用方再用 ``pair[side]["sentence"]``
    （= ``join_slice(pair[side]["slice"])``）回退。也认 ``pair.a/b.raw_sentence``
    这种按侧存放的形状，读取顺序是顶层契约字段优先。
    """
    if side not in ("a", "b"):
        raise ValueError(f"句对侧必须是 'a' 或 'b'，收到 {side!r}")
    if not isinstance(record, dict):
        return None
    if side == "a":
        raw = raw_sentence(record)
        if raw is not None:
            return raw
    else:
        replacement = record.get("replacement_raw_sentence")
        if isinstance(replacement, str) and replacement:
            return replacement
    pair = record.get("pair")
    if isinstance(pair, dict):
        side_data = pair.get(side)
        if isinstance(side_data, dict):
            value = side_data.get("raw_sentence")
            if isinstance(value, str) and value:
                return value
    return None


def raw_span_for_focus(tokens: list[str], raw: str, focus: dict) -> list[int] | None:
    """关注词在原文里的字符区间 [start, end)；定位不了返回 None（绝不拿 token 下标冒充字符偏移）

    定位分两层：

    1. 先用 ``filter_funcs.token_char_spans`` 按 token 顺序在原文里逐字定位。成功时
       以 ``focus["index"]`` 那一次出现为准——重复词（两个「上」）各对应自己的 span。
       若 focus 自带的 span 与它不一致，**直接抛 ValueError**，不猜、也不静默改用
       另一个出现位置。
    2. helper 失败（旧记录 tokens 形状不满足“token 间只有空白”）时，才退回
       ``raw == join_slice(tokens)`` 的累计 token 长度，保持旧数据兼容。

    ``focus["span"]`` 在旧版 match_tree 里可能是 token 下标列表（如 [4, 5]）；它不会
    被当作字符偏移使用。验证失败的字符区间会被拒绝，而不是把相邻两个 token 当原文
    区间替换。
    """
    if not isinstance(raw, str) or not raw or not isinstance(focus, dict):
        return None
    word = focus.get("word")
    if not isinstance(word, str) or not word:
        return None
    declared = _raw_span_pair(focus.get("span"))

    spans = filter_funcs.token_char_spans(raw, tokens) if isinstance(tokens, list) else None
    if spans is not None:
        index = focus.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(spans):
            return None
        expected = [spans[index][0], spans[index][1]]
        if spans[index][0] >= spans[index][1] or raw[expected[0]:expected[1]] != word:
            raise ValueError(
                f"focus.index={index} 处的 token 与目标词 {word!r} 不一致"
                f"（原文该区间为 {raw[expected[0]:expected[1]]!r}）"
            )
        if declared is not None and declared != tuple(expected):
            raise ValueError(
                f"focus.span={list(declared)} 与 token 位置冲突："
                f"index={index} 对应的原文区间应为 {expected}"
            )
        return expected

    # 旧记录兼容：只有原文与无空白 token 拼接完全一致时，两种坐标才可以互换。
    if not isinstance(tokens, list) or not tokens:
        return None
    if not all(isinstance(token, str) for token in tokens):
        return None
    if join_slice(tokens) != raw:
        return None
    index = focus.get("index")
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(tokens):
        return None
    if tokens[index] != word:
        return None
    start = sum(len(token) for token in tokens[:index])
    end = start + len(word)
    if raw[start:end] != word:
        return None
    if declared is not None and declared != (start, end):
        raise ValueError(
            f"focus.span={list(declared)} 与 token 位置冲突："
            f"index={index} 对应的原文区间应为 [{start}, {end}]"
        )
    return [start, end]


def replace_raw(
    raw: str, span: tuple[int, int] | list[int], replacement: str, expected_word: str
) -> str:
    """在原文的字符区间里做机械替换，保留区间外的全部空白与标点

    与 ``alter_sentence`` 的切片替换同一条约束：只动 span 覆盖的那一段。定位不符
    （区间越界、原文那一段不是 expected_word）时抛 ValueError，**不静默回退**到
    无空白拼接——那会让模型看到与原文不同的一句话，而且错位不会被任何日志发现。
    """
    if not isinstance(raw, str) or not raw:
        raise ValueError("原文必须是非空字符串，无法按 span 替换")
    pair = _raw_span_pair(span)
    if pair is None:
        raise ValueError(f"原文 span 必须是两个整数，收到 {span!r}")
    start, end = pair
    if not 0 <= start < end <= len(raw):
        raise ValueError(f"原文 span 越界：{span!r}，原文长度 {len(raw)}")
    actual = raw[start:end]
    if actual != expected_word:
        raise ValueError(
            f"原文 span 与目标词不一致：raw[{start}:{end}]={actual!r}，"
            f"期望 {expected_word!r}"
        )
    if not isinstance(replacement, str) or not replacement:
        raise ValueError(f"替换词必须是非空字符串，收到 {replacement!r}")
    return raw[:start] + replacement + raw[end:]


def pair_raw_consistency(record: dict) -> bool:
    """句对的原文与切片/目标位置是否彼此一致；旧句对没有 raw 时视为通过

    真正的校验在 ``replace.corpus_pairs.pair_raw_consistency``：它同时服务句对
    读取侧（不依赖模型）与这里。这个包装只为让图/工具侧有一个同名的入口。
    """
    from replace import corpus_pairs as cp

    return cp.pair_raw_consistency(record)


def normalize(text: str) -> str:
    """规范化句子文本，用于查表、去重和比较

    统一全角/半角、去掉所有空白，这样 "软件上 说" 与 "软件上说" 会落到同一个键上。
    """
    return filter_funcs.normalize(text)


def collect_span(node: dict) -> list[int]:
    """收集匹配树节点覆盖的所有 token 下标（含各级 children）

    match_tree 的一个节点形如 {"index": 4, "word": "上", "children": [{"index": 2, "word": "软件"}]}：
    index/word 是方位词本身，children 是它的定语等修饰成分。改写只动方位词那个 token，
    修饰成分原位保留（“硬件上” -> “硬件中”），所以这里把整个 span 记下来供结果留档。
    """
    indices = []
    if isinstance(node.get("index"), int):
        indices.append(node["index"])
    for child in node.get("children") or []:
        indices.extend(collect_span(child))
    return sorted(set(indices))


def pick_word_info(record: dict) -> dict | None:
    """从语料记录里取出待改写的词语信息

    取 match_tree 的第一个节点（该句被哪条筛选规则命中，此处就是哪个词）。
    没有 match_tree（或它不是节点列表）或节点缺 index 时返回 None，调用方据此判为改写成不了对。
    """
    tree = record.get("match_tree") or []
    if not isinstance(tree, list) or not tree:
        return None
    node = tree[0]
    if not isinstance(node, dict) or not isinstance(node.get("index"), int):
        return None
    return node


# --------------------------------------------------------------------------
# 六、结果落盘
# --------------------------------------------------------------------------


RESULT_SCHEMA_VERSION = "1.3"
"""结果 jsonl 的 schema 版本号，写进每条记录与运行汇总

正式产物一律带版本号：读取侧据此判断这份文件能不能直接解析，旧格式走一次性迁移并有异常
清单，**不在正式读取链路里长期靠猜字段**（D3）。改记录形状就升版本号。
1.1：顶层 id 由 `sentence_id-位置-替换` 改为 `源行号-第几个目标词位置-第几个替换句`。
1.2：id 最前面加来源文档编号，变成
`来源文档编号-源行号-第几个目标词位置-第几个替换句`；source 块新增 source_document_no。
（迁移脚本见 migrate_result_ids.py）。
1.3：正式 pair / synonym / all_in_one 共用身份与来源字段，必有 annotation_mode；
synonym 的特征与图式准入为 not_applicable。仅迁移 id 不会升级结果契约版本。"""

RESULT_REQUIRED_FIELDS: tuple[str, ...] = (
    "id",
    "status",
    "stage",
    "line_no",
    "sentence_id",
    "candidate_key",
    "admission",
    "schema_version",
    "annotation_mode",
)
"""一条正式结果记录必有的顶层字段（schema 检查用）

只查**键在不在**、不查取值非空：id / line_no 在坏记录上本来就是 null（见
spatial_graphs._record_id），把它们判成缺失会让 schema 检查把已知的合法形状报成错误。"""


def validate_result_record(record: dict) -> list[str]:
    """检查一条结果记录是否符合当前 schema，返回问题列表（空列表 = 通过）

    与「流程跑完了」是两件事：这里只管记录的形状够不够格当正式产物（D3），语义对不对由
    人工金标准与准入字段负责（见 spatial_graphs.pair_admission）。缺字段、字段类型不对、
    schema_version 不是当前版本都在这里报出来，供收尾打印与离线体检用。
    """
    problems: list[str] = []
    if not isinstance(record, dict):
        return [f"记录不是对象，实际是 {type(record).__name__}"]
    for field in RESULT_REQUIRED_FIELDS:
        if field not in record:
            problems.append(f"缺少顶层字段 {field!r}")
    version = record.get("schema_version")
    if version != RESULT_SCHEMA_VERSION:
        problems.append(f"schema_version 是 {version!r}，当前版本 {RESULT_SCHEMA_VERSION!r}（需迁移后再用）")
    if "annotation_mode" in record and record["annotation_mode"] not in ("pair", "synonym", "all_in_one"):
        problems.append(f"annotation_mode 是 {record['annotation_mode']!r}，应为 pair / synonym / all_in_one")
    return problems


def build_output_path(out_dir: str | Path, prefix: str = "spatial_pairs") -> Path:
    """生成带时间戳的输出文件路径，并确保目录存在

    文件名精确到秒（E1）：同秒、同前缀两次运行会撞到同一个路径，而调用方是以 "w" 打开的，
    撞上就是后一次把前一次截断。所以这里**挑一个尚不存在的名字**：已存在就往后顺延序号
    （_2、_3 …），再配合 file_paths.open_exclusive 的独占创建，双重兜住这条路径。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = out_dir / f"{prefix}_{stamp}"
    candidate = base.with_suffix(".jsonl")
    sequence = 1
    while candidate.exists():
        sequence += 1
        candidate = base.with_name(f"{base.name}_{sequence}.jsonl")
    return candidate


def pairs_csv_path(jsonl_path: str | Path) -> Path:
    """与结果 jsonl 配套的成对信息 csv 路径，**保证与 jsonl 本身不是同一个文件**

    `with_suffix(".csv")` 在 `--out-file result.csv` 这类路径上换出来还是它自己，于是收尾
    导 csv 会把刚写好的 jsonl 覆盖掉（E1）。撞上就改用 `.pairs.csv`，宁可文件名长一点，
    也不能让一份产物吃掉另一份。
    """
    path = Path(jsonl_path)
    csv_path = path.with_suffix(".csv")
    if csv_path == path:
        csv_path = path.with_suffix(".pairs.csv")
    return csv_path


def write_jsonl(records: Iterable[dict], path: str | Path) -> int:
    """把结果记录逐行写成 jsonl，返回写入的条数"""
    count = 0
    with open(path, "w", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            count += 1
    return count


def append_jsonl(record: dict, path: str | Path) -> None:
    """追加一条结果记录（流式落盘，供长跑时中途查看进度）"""
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def iter_jsonl(path: str | Path) -> Iterator[dict]:
    """流式逐条读取结果 jsonl（不把整份文件读进内存，空行跳过）

    与 read_jsonl 共用同一套解析口径。导出、过滤等只消费一遍的场景应走这里；
    需要排序或随机访问时再用 read_jsonl。
    """
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def read_jsonl(path: str | Path) -> list[dict]:
    """读一份结果 jsonl，逐行解析（空行跳过）

    与 write_jsonl / append_jsonl 并列，是仓库里唯一的 jsonl 读法：收尾排序（见
    spatial_runner.ResultWriter._sort_records）与对账脚本（compare_runs.py）都走它。
    只消费一遍的调用方优先用 iter_jsonl，避免额外一份列表内存。
    """
    return list(iter_jsonl(path))
