# encoding: utf8
"""关注词口径、前序标注挂载与纯规则改写。

包含关注词词表加载（规则文件对应的 vocab.json5，兼容唯一旧版 *_vocab.json5）、
关注词选择、grounding/screening 挂载、改写句一侧关注词重算，以及替换规则
定位、切片改写与替换规则表校验。
"""

from __future__ import annotations

import hashlib
import stat as stat_module
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from utils.corpus.corpus_metadata import DEFAULT_CORPUS_TYPE, normalize_corpus_type
from extract import word_sampler
from extract.llm_screen import sentence_screening
from extract.role_extract.rule_config import load_rule_set
from extract.role_extract.vocab_paths import (
    VocabDiscoveryError,
    VocabNotFoundError,
    discover_rule_vocab,
)

from annotate.spatial_config import focus_vocab_spec, load_alter_rules
from annotate.spatial_records import collect_span, pick_word_info


# --------------------------------------------------------------------------
# 三、关注词：这条语料是为哪个方位词/趋向动词抽出来的
# --------------------------------------------------------------------------


def _method_family(method: str) -> str:
    """筛选规则名 -> 它盯的是哪一族词（判不出来的给空串）

    direction_verb_as_center 与 *_one_complement / *_two_complement 盯的都是趋向动词
    （互补规则的目标词在子节点里，见 word_sampler 模块 docstring），locality_* 盯方位词。
    """
    if method.startswith("direction_verb") or method.endswith("_complement"):
        return "direction"
    if method.startswith("locality"):
        return "localization"
    return ""


def _file_sha256(path: Path) -> str:
    """读文件字节计算 SHA-256；读取/权限错误原样抛出，不静默吞掉。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@lru_cache(maxsize=16)
def _focus_vocab_cached_for(
    rule_path_str: str,
    rule_digest: str,
    vocab_path_str: str,
    vocab_digest: str,
) -> frozenset[str]:
    """单配置目录词表缓存；键含规则与词表的规范路径及内容摘要。

    mtime 会被「同尺寸且保留时间戳」的写入骗过，因此摘要参与缓存键；解析仍以
    word_sampler.derive_vocab 为唯一真源。解析异常不会被 lru_cache 缓存。
    """
    del rule_digest, vocab_path_str, vocab_digest
    words, _sources = word_sampler.derive_vocab(Path(rule_path_str))
    return frozenset(words)


def _live_public_attr(name: str, default: Any) -> Any:
    """优先取 ``spatial_tools`` 门面上的同名属性，保持旧入口 monkeypatch 兼容。"""
    tools = sys.modules.get("annotate.spatial_tools")
    value = getattr(tools, name, None) if tools is not None else None
    return default if value is None else value


def _live_load_focus_vocab(corpus_type: str | None = None) -> dict[str, set[str]]:
    """转调 spatial_tools 上当前的 load_focus_vocab（兼容 monkeypatch）。"""
    loader = _live_public_attr("load_focus_vocab", load_focus_vocab)
    return loader(corpus_type)


def load_focus_vocab(corpus_type: str | None = None) -> dict[str, set[str]]:
    """只返回指定配置目录自己的关注词词表（默认 DEFAULT_CORPUS_TYPE）。

    词表来自该目录 ``extract/dependency_rules.json5`` 同目录的实际词表文件
    （``extract/vocab.json5``；未迁移时兼容唯一旧版 ``*_vocab.json5``，新旧并存
    等冲突直接报错）。只有规则文件或词表确实缺失时返回空字典，绝不回退/联合
    其他配置目录；解析损坏、冲突、权限错误、空 anchors 均明确抛错。
    缓存键同时包含规则与词表文件的规范路径和内容 SHA-256，同尺寸且保留时间戳
    的修改也会失效；失败结果不缓存。
    """
    kind = normalize_corpus_type(corpus_type)
    spec_loader = _live_public_attr("focus_vocab_spec", focus_vocab_spec)
    path, _prefixes = spec_loader(kind)
    rule_path = Path(path)
    try:
        info = rule_path.stat()
    except FileNotFoundError:
        return {}
    if not stat_module.S_ISREG(info.st_mode):
        raise VocabDiscoveryError(f"规则路径不是文件：{rule_path}")
    canonical_rule = rule_path.resolve()
    try:
        vocab_path = discover_rule_vocab(canonical_rule)
    except VocabNotFoundError:
        # 词表确实缺失才返回空表；规则 JSON/结构与字段约束仍须完整校验。
        load_rule_set(canonical_rule, require_vocab=False)
        return {}
    canonical_vocab = vocab_path.resolve()
    words = _focus_vocab_cached_for(
        str(canonical_rule),
        _file_sha256(canonical_rule),
        str(canonical_vocab),
        _file_sha256(canonical_vocab),
    )
    return {kind: set(words)}


def _record_family(filter_methods: Iterable[str]) -> str:
    """这条语料是哪条规则抽出来的 -> 它盯的那一族词（判不出、或两族都沾时给空串）

    用于两处：破「上/下」两表都收时的平局，以及把 level 2 的候选限制在本族的词表里。
    两族同时出现（如一条规则的 filter_methods 里既有 locality_* 又有 *_complement）时给空串，
    不按列表顺序猜——顺序变了结论就变，那不是判据。
    """
    families = {_method_family(str(method)) for method in filter_methods or []}
    families.discard("")
    return families.pop() if len(families) == 1 else ""


def focus_kind(
    word: str, filter_methods: Iterable[str] = (), vocab: dict[str, set[str]] | None = None
) -> str:
    """这个词属方位词还是趋向动词；判不出来给空串

    以词表归属为准。只有两张表都收时才用筛选规则族破平局——实测两表交集只有「上」「下」，
    而两份语料的两族规则互斥（方位词语料 locality_*，趋向动词语料 direction_verb* / *_complement）。

    词不在任何一张表里（如回落 match_tree[0] 时取到的搭配动词 走/带）一律给空串：
    绝不能因为它所在的记录带 _complement 就标成「趋向动词」，那是假信息。
    """
    vocab = _live_load_focus_vocab() if vocab is None else vocab
    kinds = [kind for kind, words in vocab.items() if word in words]
    if len(kinds) == 1:
        return kinds[0]
    if not kinds:
        return ""
    return _record_family(filter_methods)


def _focus_entry(node: dict, source: str, filter_methods: Iterable[str], vocab: dict[str, set[str]]) -> dict:
    """把节点收成向下传的那三样：index、词本身、类别（刻意不带 children 与规则组信息）"""
    word = node.get("word")
    entry = {
        "index": node.get("index"),
        "word": word,
        "kind": focus_kind(word, filter_methods, vocab),
        "source": source,
    }
    # 只有 v3 候选的 span 才是原文字符区间；旧 match_tree 的 span 是 token 下标列表
    # （如 [4, 5]），不能混进 focus 让下游当字符偏移用。v3 投影与 word_sampler 都会
    # 带上 candidate_index，正好是区分两套坐标的稳定标记。
    span = node.get("span")
    if (
        "candidate_index" in node
        and isinstance(span, (list, tuple))
        and len(span) == 2
    ):
        entry["span"] = list(span)
    candidate_index = node.get("candidate_index")
    if isinstance(candidate_index, int) and not isinstance(candidate_index, bool):
        entry["candidate_index"] = candidate_index
    return entry


def pick_focus_word(record: dict, vocab: dict[str, set[str]] | None = None) -> dict | None:
    """这条语料「本次需要重点关注的词」——改写与五个 LLM agent 共用的一处口径

    这就是 pick_focus_words 的首元素：本函数只回答"先改哪个"，"句里还有哪些位置要改"
    见 pick_focus_words（改写逐位置展开，一条记录仍只改一个位置）。

    三级回落，取到的是哪一级记在返回值的 source 里：

    1. "sampled_word"：语料经 word_sampler.py 抽样而带上的字段（现写法是 `sampled_words`，
       一句一份记录、抽中的词全在里面；旧的 `sampled_word` 仍认），有就直接用。
       **只展开这些词命中的位置**（D1），句内其余目标词不再参与——见 pick_focus_words。
       抽样只落了词、没落位置，同一个词在句子里出现 ≥2 次时无从区分，这里取 index 最小的那个
       （实测 direction 3.3%、location 7.2% 的抽样记录如此）。实测这批记录的 index 与
       sentence[index] 100% 对齐，alter_sentence 的「index 处的词与 word 不一致」守卫不会误伤。
       抽样用的是**那份语料自己的词表**（word_sampler.CORPUS_SPECS），所以换一份 --vocab 抽出来的
       语料，这里的 sampled_word 可能一个都不在当前两张表里，此时会静默回落 level 2、source 记成
       "vocab"——汇总里的 focus_sources 就是这条的判据：抽样语料若一条 "sampled_word" 都没有，
       说明抽样词表与本配置对不上。
       这一级没有 ② 那道补语位偏好——要不要加得先看抽样语料上有没有这个形状：实测两份抽样语料里
       sampled_word 命中 ≥2 处的记录共 54（direction）/ 1274（location）条，其中取到排在搭配动词
       之前的 0 条，所以暂时不必加，加了也是空转。
    2. "vocab"：按词表在 match_tree 里递归找（口径见 word_sampler.target_nodes）。命中多个时
       **取 index 最小的目标词节点，不回落 match_tree[0]**——match_tree[0] 常常是搭配动词
       （走/带/凑），拿它顶掉一个真正的目标词与「本次关注的词」直接冲突。取 index 最小之前有
       两道收窄（顺序即下面两条，缺一不可）：

       ① **候选先按本记录的规则族收窄**：两族取并集会把「被 _complement 规则当补语收进来的
       方位词」选成关注词。实测收窄前后：direction 原始语料 156601 条里 959 条（0.61%）
       从错的方位词改回真目标词，location 原始语料 1530335 条一条都没动（本来就全对）；
       两份语料都 0 条落到「本族零命中」那条退路上。收窄后与 word_sampler 的抽样口径
       （按语料分表）也一致。只有本族一个词都没命中时才退回并集（纯防御，实测触发 0 次）。

       ② **本族候选里再优先「排在父节点之后」的那个**（口径见 word_sampler.pre_head_indices）。
       ①挡不住两种残留：同一个词在动词前后各出现一次（上/下 两张表都收，族收窄筛不掉它）、
       以及动词前那个是另一个本族词。实测 ② 在 direction 语料上改动 91 条（0.058%，含 13 条
       同词、78 条同族异词，如 撒上 取到 上@39 而不是排在「撒」前的 上@37、滚去 取到 去@12
       而不是 向下 的 下@10），location 语料 0 条改动——方位词的候选多是规则树的根（无父节点），
       这条偏好对它们不适用，所以只在本族生效，以后 locality 规则把别的结构收进子节点也不会被它误伤。
       本族候选全都排在父节点之前时退回原样（direction 语料实测 167 条，如「往下去走」的树把
       下@59 去@60 都挂在 走@61 之前——偏好无可偏好，只好按 index 最小取；location 语料 0 条）。
    3. "match_tree"：一个目标词节点都没找到（纯防御，实测两份语料触发 0 次）时，回落
       pick_word_info 的 match_tree[0]。此时词多半不在词表里，kind 会是空串。

    刻意不把 pick_word_info 合并进来：两者语义在 *_complement 规则下本就不同——一个取
    「被规则命中的待改写词」，一个取「词表命中的目标词」（见 word_sampler 模块 docstring），
    合并会同时改错改写口径与抽样口径。

    Returns:
        dict | None: {"index", "word", "kind", "source"}，另按位置挂
            ``grounding``（前序空间标注）与 ``screening``（语料筛选判定）；没有 match_tree 时返回 None。
            kind 取 "方位词" / "趋向动词" / ""（判不出来就是空串，不猜）。
    """
    entries = pick_focus_words(record, vocab)
    return entries[0] if entries else None


def v3_focus_words(record: dict) -> list[dict]:
    """原始 v3 记录的关注词（转发到 utils.corpus.spatial_records 的同一实现）。"""
    from utils.corpus.spatial_records import v3_focus_words as _v3_focus_words

    return _v3_focus_words(record)


def pick_focus_words(record: dict, vocab: dict[str, set[str]] | None = None) -> list[dict]:
    """这条语料里**全部**要参与改写的词，按"先改哪个"的优先序排列

    公开入口：在 `_pick_focus_words` 的结果上给每个位置挂一份前序空间标注
    （`grounding`，见 select_grounding）。挂在这里而不是各个 agent 里，是因为所有图
    （single / pair / alter_check / synonym）与 all_in_one 都从这一个函数取关注词；
    同一条消息的拼法因此只有一处，缓存键也自然把标注算进去。

    原始 v3 记录在 consumer_view 投影之前直接分流到 v3_focus_words：准入只看
    eligible_candidates，不依赖旧词表、filter_methods 或匹配树启发式。
    """
    from utils.corpus.spatial_records import consumer_view, is_v3_record, v3_focus_words

    if is_v3_record(record):
        return v3_focus_words(record)
    record = consumer_view(record)
    return [_with_grounding(entry, record) for entry in _pick_focus_words(record, vocab)]


def _pick_focus_words(record: dict, vocab: dict[str, set[str]] | None = None) -> list[dict]:
    """pick_focus_words 的正身（不挂前序空间标注）

    与 pick_focus_word 是同一个口径的两种读法：本函数返回全部位置（一条语料里每个目标词
    各是一个位置，改写时逐位置各出一批候选），pick_focus_word 就是本函数的首元素
    ——`pick_focus_words(r)[0] == pick_focus_word(r)` 对任何记录都成立，所以老调用点的
    行为一字不变（含 --candidate-index 0）。

    取词的三个来源（写进每一份返回值的 source 里）与逐级收窄的取舍见 pick_focus_word 的
    docstring；这里只说与"选一个"不同的两处：

    ① **两道收窄一个过滤、一个排序**，别把它们看成同一类：
       - 族收窄（_record_family）是**硬过滤**：`上面` 被 _complement 规则当补语收进趋向动词
         记录的 children 时，它不是这条记录的目标词（见 word_sampler.target_nodes 的第 1 条
         约束），因此不展开——展开等于替一个"从未按它筛出"的词造样本。本族一个都没命中时
         退回并集（纯防御，实测触发 0 次），与取一个时一致。
       - 补语位偏好是**排序**：只在趋向动词族生效，把"排在父节点之后"的位置挪到前面。
         排序而不是过滤，是为了让动词前面那个位置也照样被替换（取一个时它会被丢掉，这正是
         本函数要修的东西）；排序后首元素仍是"index 最小的补语位节点"，与取一个时逐字一致。
    ② **抽样口径：记录是为哪些词抽出来的，就只展开那些词的位置**（D1）

       `sampled_words`（word_sampler 现写法，一句一份记录、抽中的词全在里面）或旧字段
       `sampled_word`（一份记录一个词）存在时，**只**展开这些词命中的位置，不再把句内其余
       目标词追加进来。旧行为是「抽中的词排最前 + 其余本族位置照旧展开」，于是
       - 一句含「上」和「下」且两层都被抽中 → 两份记录各自展开这两个位置，相同句对重复生成；
       - 只在「上」层抽中时也会处理其中的「下」→ 下游实际展开的词层分布不再等于采样配额。

       统一成抽样口径之后：每个允许的位置按约定只展开一次，重复输入不增加唯一候选数，
       采样配额（sampled_words 里那几个词）与实际展开的词层分布可以逐词对账。
       没有抽样字段（原始语料直接跑）时行为一字不变，仍是「句内全部本族位置」。

    Args:
        record (dict): 语料记录，需含 match_tree
        vocab (dict[str, set[str]] | None): 两份词表，默认取 load_focus_vocab()

    Returns:
        list[dict]: [{"index", "word", "kind", "source"}, ...]，按改写顺序；每个位置另挂
            ``grounding`` / ``screening``（有就挂）；记录没有可用的 match_tree 时返回空表（不猜）。
    """
    filter_methods = record.get("filter_methods") or []
    if vocab is None:
        raw_kind = record.get("kind") or record.get("corpus_type")
        if not raw_kind:
            raw_kind = _record_family(filter_methods) or DEFAULT_CORPUS_TYPE
        try:
            kind_hint = normalize_corpus_type(raw_kind)
        except ValueError:
            kind_hint = normalize_corpus_type(None)
        vocab = _live_load_focus_vocab(kind_hint)
    nodes = word_sampler.target_nodes(record, set().union(*vocab.values()) if vocab else set())

    sampled_words = _sampled_words(record)
    if sampled_words is not None:
        # 抽样口径：只认被抽中的那些词的位置（同一个词的多个位置都展开，那是"该词的全部位置"）
        entries = [
            _focus_entry(node, "sampled_word", filter_methods, vocab)
            for node in nodes
            if node["word"] in sampled_words
        ]
        if entries:
            return entries
        # 一个位置都没对上（抽样用的词表与本配置的两份词表不一致）时**不静默回退**：
        # 回退到 match_tree[0] 等于替一个根本没抽过的词造样本，回退到全部位置更是把
        # "抽样口径"整个丢掉。如实返回空表——下游把它当"这条记录取不到关注词"，
        # 汇总里的 focus_sources 会把它暴露出来（见 pick_focus_word 的 level 1）。
        return []

    rest = list(nodes)

    family = _record_family(filter_methods)
    if family and family in vocab:
        preferred = [node for node in rest if node["word"] in vocab[family]]
        rest = preferred or rest
    if len(rest) > 1 and family == "direction":
        # 方向补语跟在搭配动词之后：本族候选里把排在父节点之后的挪到前面（口径见 pre_head_indices）。
        # 只在本族生效——方位词的候选多是规则树的根，这条偏好对它们没有意义。
        # 稳定分区：段内仍按 index 升序，故首元素仍是"index 最小的补语位节点"。
        before = word_sampler.pre_head_indices(record)
        after_nodes = [node for node in rest if node["index"] not in before]
        if after_nodes:
            rest = after_nodes + [node for node in rest if node["index"] in before]

    entries = [_focus_entry(node, "vocab", filter_methods, vocab) for node in rest]
    if entries:
        return entries

    node = pick_word_info(record)
    if node is None:
        return []
    return [_focus_entry(node, "match_tree", filter_methods, vocab)]


def _sampled_words(record: dict) -> set[str] | None:
    """这条记录是被哪些词抽出来的；没有抽样字段时返回 None（= 原始语料，按词表展开全部位置）

    `sampled_words` 是 word_sampler 现在的写法（一句一份记录，抽中的词全在里面）；
    `sampled_word` 是旧写法（一份记录一个词），老抽样产物仍然只带它，两条路都要认。
    """
    words = record.get("sampled_words")
    if isinstance(words, (list, tuple)):
        # 空列表当成「没有抽样信息」而不是「一个词都不许展开」：前者退回按词表展开全部位置
        # （原始语料的口径），后者会让这条记录落到 match_tree[0] 那条退路上，那不是抽样的意思
        return {str(word) for word in words if isinstance(word, str) and word} or None
    word = record.get("sampled_word")
    if isinstance(word, str) and word:
        return {word}
    return None


GROUNDING_BLOCK_KEY = "localization_grounding"
"""旧名保留：方位词语料的前序空间角色整理块（见 localization_grounding.apply_grounding）"""

GROUNDING_BLOCK_KEYS = ("grounding", "direction_grounding", "localization_grounding")
"""关注位置的前序三元组整理块；select_grounding 依次查找

新 v3 投影统一写通用 ``grounding`` 块，历史记录兼容 ``direction_grounding`` /
``localization_grounding`` 两种旧块键。块内 candidates 的每一项形如
``{"index", "word", "keep", "reference": {"index","word","sdp"},
   "target": {"index","word","role"}, "verb": {"index","word"} | None, ...}``。
它就是「目标物／参照物／动词」三元组的唯一来源；没有这个块时一律省略，不在下游推断。
"""


def select_grounding(record: dict, index, word: str | None = None) -> dict | None:
    """取这条记录里**本关注位置**的前序空间标注（目标物／参照物／动词）

    只用 ``index``（给了 word 时再核对词形）精确匹配：同一句里同一个词可能出现两次
    （上@3 与 上@5），按词形选会把另一个位置的标注带过来。找不到精确项时返回 None，
    **不回落**到第一个候选——把别人的三元组当成自己的，比没有提示更坏。

    不要求 keep=True：keep=False 的候选同样是「前序步骤已经整理出的标注」，
    照原样带上并标明 keep 状态，由模型自己判断它是否可信；下游不把它当成已确认事实。

    Returns:
        dict | None: ``{"index", "word", "keep", "target", "reference", "verb",
        "verb_optional", "ambiguous"}``；target/reference/verb 保留原 dict（含下标、角色、sdp）。
        ``ambiguous`` 为 True 表示同一位置有多条标注，调用方应如实说明。
    """
    from utils.corpus.spatial_records import (
        consumer_view,
        is_v3_record,
        v3_grounding_for,
    )

    if is_v3_record(record):
        return v3_grounding_for(record, index, word)
    record = consumer_view(record)
    matched: list[dict] = []
    for block_key in GROUNDING_BLOCK_KEYS:
        block = record.get(block_key)
        if not isinstance(block, dict):
            continue
        candidates = block.get("candidates")
        if not isinstance(candidates, list):
            continue
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            if candidate.get("index") != index:
                continue
            if word and candidate.get("word") and candidate.get("word") != word:
                continue
            matched.append(candidate)
    if not matched:
        return None
    from utils.corpus.spatial_records import normalize_grounding

    normalized = normalize_grounding(matched[0])
    figure = normalized.get("figure")
    ground = normalized.get("ground")
    event = normalized.get("event")
    rule = normalized.get("rule") if isinstance(normalized.get("rule"), dict) else {}
    result = {
        "index": normalized.get("index"),
        "word": normalized.get("word"),
        "keep": normalized.get("keep", True),
        "status": normalized.get("status", "selected"),
        "target": normalized.get("target") or figure,
        "reference": normalized.get("reference") or ground,
        "verb": normalized.get("verb") or event,
        "figure": figure,
        "ground": ground,
        "event": event,
        # 趋向动词允许独立作谓语；这里把「合法无动词」与「未识别」分开交给下游措辞。
        "verb_optional": bool(
            normalized.get("verb_optional")
            or (normalized.get("requirements") or {}).get("event") is False
        ),
        "requirements": normalized.get("requirements") or rule.get("requirement") or {},
        "selected_rule": normalized.get("selected_rule") or rule.get("name"),
        "selected_variant": normalized.get("selected_variant") or rule.get("variant"),
        "candidate_index": normalized.get("candidate_index"),
        "uncertain": normalized.get("uncertain", False),
        "ambiguous": len(matched) > 1,
    }
    if "lexeme_check" in normalized:
        result["lexeme_check"] = normalized["lexeme_check"]
    return result


def select_screening(record: dict, index, word: str | None = None) -> dict | None:
    """取这条记录里**本关注位置**的 LLM 筛选判定（没有就返回 None）

    与 select_grounding 同一套精确匹配口径：只按 index（给了 word 时再核对词形），
    不回落。agent 链路据此直接复用筛选结果，不再各问一次模型。
    """
    from utils.corpus.spatial_records import consumer_view, is_v3_record, v3_screening_for

    if is_v3_record(record):
        return v3_screening_for(record, index, word)
    record = consumer_view(record)
    return sentence_screening.verdict_for_target(record, index, word)


def _with_grounding(entry: dict, record: dict) -> dict:
    """给一份关注词挂上本位置的前序空间标注与筛选判定

    - ``grounding``：目标物/参照物/动词三元组（没有就不加这个键）；
    - ``screening``：本位置的 extractable/grammar_semantic（有筛选结果时）。

    不把整棵 match_tree / filter_methods 挂到关注词上：它们已经在本条记录里，重复携带会把
    每个候选的结果都撑大；旧语料回退时用空树也能按同一份提示语判定（判据在系统提示语里）。
    """
    grounding = select_grounding(record, entry.get("index"), entry.get("word"))
    result = {**entry}
    if grounding is not None:
        result["grounding"] = grounding
    screening = select_screening(record, entry.get("index"), entry.get("word"))
    if screening is not None:
        result["screening"] = screening
    return result


FOCUS_SOURCE_ALTER = "alter"
"""关注词的来源之一：改写句那侧的关注词，由规则表换上去的那个词重算（见 replacement_focus_word）

与 pick_focus_word 的三个来源（sampled_word / vocab / match_tree）并列，但它不在语料记录里，
是改写之后才有的——判定「这份关注词该按哪一侧的措辞说」就认这个值
（见 spatial_agents.focus_role）。
"""


def replacement_focus_word(
    focus_word: dict | None, replacement: str, filter_methods: Iterable[str] = ()
) -> dict:
    """改写句那一侧的关注词：把关注词换成替换后的词语，其余口径照旧算

    一对句子的两侧各看各的词：a 侧看语料记录里的原词，b 侧看规则表换上去的那个词。这样 b 侧的
    schema 才会收窄到替换词所属的词条（见 _narrowed_groups），判定表里按两组名字写的格子
    （如 上12 × 里1）才对得上；两侧共用一个词的话，b 侧会收窄回原词那一组，判定退化成同组自比。

    index 照搬 a 侧：改写只把切片里 index 处的那个 token 换成规则表里给的替换词（见 alter_sentence），
    改出来的候选切片长度与其余 token 都没动过，**改写句存在状态里的那份切片**（slice_b）在该下标
    处确实是替换词（实测 5310/5310）。但这个下标说的是原句的分词，不是改写句的：模型手上只有改写句
    字符串，它会自己去 parse_sentence，而重新分词在替换点附近可能并词（下+移 并成「下移」，
    实测 4.9%，见 spatial_agents.FOCUS_INDEX_NOTE_ALTER），那时同一下标指的就是别的 token。
    所以 b 侧的措辞只说「下标是原句上的位置」，并让模型按词本身在改写句里定位。

    kind 优先继承 a 侧关注词所属的配置目录名（v3 记录与自定义配置没有旧词表可重算）；只有
    a 侧没有 kind 的旧调用才按替换词词表归属 + 规则族重算（见 focus_kind）。

    Args:
        focus_word (dict | None): a 侧那份关注词（pick_focus_word 的返回值）；只为取 index
        replacement (str): 替换词，即改写句在 index 处实际用的那个词
        filter_methods (Iterable[str]): 该语料记录的筛选规则名，只用于「上」「下」两表都收时破平局

    Returns:
        dict: {"index", "word", "kind", "source"}，形状与 pick_focus_word 的返回值一致，
            source 固定是 FOCUS_SOURCE_ALTER
    """
    inherited_kind = (focus_word or {}).get("kind") if isinstance(focus_word, dict) else None
    if not isinstance(inherited_kind, str) or not inherited_kind.strip():
        inherited_kind = focus_kind(replacement, filter_methods)
    else:
        inherited_kind = inherited_kind.strip()
    result = {
        "index": (focus_word or {}).get("index"),
        "word": replacement,
        "kind": inherited_kind,
        "source": FOCUS_SOURCE_ALTER,
    }
    # 前序空间标注属于**原句**：改写句那一侧照带一份，措辞会说明它未经改写后重新验证
    # （见 spatial_agents.grounding_block）。不带的话 b 侧的 semantic/feature/schema
    # 消息就少了这条提示，与「各个输入都带」的要求不一致。
    if isinstance(focus_word, dict) and focus_word.get("grounding"):
        result["grounding"] = focus_word["grounding"]
    return result


# --------------------------------------------------------------------------
# 四、纯规则改写（alter_agent 的实现，不调 LLM）
# --------------------------------------------------------------------------


ALTER_WORDS_KEY = "words"
"""组里声明「哪些关注词命中这一组」的键（与 ALTER_REPLACEMENTS_KEY 同级，两个都必写）"""
ALTER_REPLACEMENTS_KEY = "replacements"
"""组里声明「要换成哪些词」的键；生成候选时排除关注词本身（见 alter_sentence）"""


def find_word_groups(word: str, rules: dict | None = None) -> list[dict]:
    """查出规则表里所有**收这个词**的组（“待替换的词命中哪些组”）

    规则表的 groups 是一串组，每组 {"words": [...], "replacements": [...]}：关注词落在 words 里
    就命中这一组，按该组的 replacements 替换（见 alter_sentence）。返回每组的出处与两个字段，
    形如 [{"source": "groups[0]", "words": ["上", "中", "里"], "replacements": ["中", "里"]}]。
    同一个词出现在多组里时全部返回，调用方把各组的替换词并起来用。
    """
    loader = _live_public_attr("load_alter_rules", load_alter_rules)
    rules = loader() if rules is None else rules
    found: list[dict] = []
    for index, group in enumerate(rules.get("groups") or []):
        if not isinstance(group, dict):
            continue
        words = [w for w in group.get(ALTER_WORDS_KEY) or [] if isinstance(w, str)]
        if word in words:
            found.append(
                {
                    "source": f"groups[{index}]",
                    ALTER_WORDS_KEY: words,
                    ALTER_REPLACEMENTS_KEY: [
                        w for w in group.get(ALTER_REPLACEMENTS_KEY) or [] if isinstance(w, str)
                    ],
                }
            )
    return found


def alter_sentence(
    sentence_slice: list[str],
    word_info: dict[str, Any],
    rules: dict | None = None,
) -> tuple[list[list[str]], dict]:
    """按规则替换切片中 index 处的词语，返回全部待选切片与改写记录。

    纯规则实现，不调用 LLM。替换词来源按优先级：
        1. word_info["replacement"]（调用方直接指定，便于按需组织不同改写）：只出一个待选句
        2. 规则表里收该词的所有组（见 find_word_groups）的 replacements，**排除该词本身**：
           每个词各出一个待选句
    因为一组往往能换好几个词，所以返回的是**候选切片的列表的列表**：
    一个候选切片对应一个待选句，空列表表示没命中任何替换词。

    detail["candidates"] 与返回的切片按下标一一对应，写明每个候选的替换词与它出自哪个组
    （source 是 groups[i]，group 是该组的 words 命中集，供留档核对）。

    图里传进来的 word_info 是**关注词**（见 pick_focus_word）：含 index / word / kind，
    **不含 children**。因此 detail["span"] 通常只有它自己那一个下标——旧口径传的是 match_tree
    节点，span 还会带上定语等修饰成分（见 collect_span）。改写本身只动 index 处的那个 token，
    两种口径改出来的句子没有差别，变的只是留档的 span。

    Args:
        sentence_slice (list[str]): 待改写的分词切片
        word_info (dict[str, Any]): 关注词，至少含 "index" 与 "word"（可另带 "replacement"）
        rules (dict, optional): 替换规则表，默认读 config_path("alter_rules") 解析出的那张
            （默认类型方位词，即 config_files/localization/alter_rules.json5）

    Returns:
        tuple[list[list[str]], dict]: (待选切片列表, 改写记录)
    """
    loader = _live_public_attr("load_alter_rules", load_alter_rules)
    rules = loader() if rules is None else rules
    detail: dict[str, Any] = {
        "index": word_info.get("index"),
        "word": word_info.get("word"),
        "span": [],
        "applied": False,
        "reason": "",
        "candidates": [],
    }

    index = word_info.get("index")
    if not isinstance(index, int) or not 0 <= index < len(sentence_slice):
        detail["reason"] = "index 缺失或越界，无法定位待替换的词"
        return [], detail

    original = sentence_slice[index]
    # word 与切片不一致说明上游的 index 与切片没对齐，此时改写会动错词，宁可停下
    if word_info.get("word") not in (None, original):
        detail["reason"] = (
            f"index 处的词与 word 不一致（切片为 {original!r}，word 为 {word_info.get('word')!r}）"
        )
        return [], detail
    detail["word"] = original
    detail["span"] = collect_span(word_info)

    candidates: list[dict] = []
    specified = word_info.get("replacement")
    if specified:
        candidates.append({"replacement": specified, "source": "word_info.replacement", "group": []})
    else:
        seen: set[str] = set()
        for found in find_word_groups(original, rules):
            for word in found["replacements"]:
                # 关注词本身不算替换词；同一个替换词出现在多组里时只取先出现的那组
                if word == original or word in seen:
                    continue
                seen.add(word)
                candidates.append(
                    {"replacement": word, "source": found["source"], "group": found["words"]}
                )

    if not candidates:
        # 不点名具体路径：默认那张表不存在，调用方也可能用 --alter-rules 换了别的表
        detail["reason"] = (
            f"替换规则表里没有收录 {original!r} 或它没有可用替换词的组，"
            f"请在本次使用的规则表里补上该组"
        )
        return [], detail

    new_slices: list[list[str]] = []
    for candidate in candidates:
        new_slice = list(sentence_slice)
        new_slice[index] = candidate["replacement"]
        new_slices.append(new_slice)

    detail.update(applied=True, candidates=candidates)
    return new_slices, detail


def _validate_rule_words(where: str, field: str, listed: Any) -> None:
    """校验一个组的某个词表字段（words / replacements）

    空列表与「写了等于没写」同属配置问题，一并当场报出来（口径同 _validate_group_words）：
    words 空则没人命中这一组，replacements 空则命中也没词可换，这一组都是白写。
    """
    if not isinstance(listed, (list, tuple)):
        raise ValueError(f"{where} 的 {field} 要写成词列表，实际是 {listed!r}")
    if not listed:
        raise ValueError(f"{where} 的 {field} 是空列表，这一组永远用不上，请填词或删掉这一组")
    seen: set[str] = set()
    for word in listed:
        if not isinstance(word, str) or not word or any(ch.isspace() for ch in word):
            raise ValueError(
                f"{where} 的 {field} 里每一项都要是非空且不含空白的字符串，实际有 {word!r}"
            )
        if word in seen:
            raise ValueError(f"{where} 的 {field} 里有重复词 {word!r}")


def validate_alter_rules(table: dict, *, source: str | None = None) -> None:
    """校验替换规则表填得能用；写错当场抛 ValueError

    与 validate_schema_table 同一口径：表填错属于配置问题，应该在构造 agent（启动）时就报，
    而不是等跑到某条记录才吞掉、把错误混进结果里。

    校验项：
    1. 顶层是对象，形如 {"groups": [...]}；groups 缺失/None/空都合法（等价空表，走既有降级）。
    2. 每个组是对象，且**恰好**有 words 与 replacements 两个键（见 ALTER_WORDS_KEY /
       ALTER_REPLACEMENTS_KEY）——多写一个键没人读，少写一个这一组必有一头落空，都当场报。
    3. 两个字段都是非空词列表，每项非空、不含空白、组内不重复（见 _validate_rule_words）。
    4. 组写成词表数组（旧版扁平写法）时单独给一条带迁移提示的错：旧写法早就不认了，
       只有说清「要改成什么」才不至于让人对着报错猜。

    words 与 replacements 一样是「写错了不报错、只是静默失效」的那类配置
    （词形写错就永远当不成关注词 / 永远换不出去），所以全部在这里挡住。

    Args:
        table (dict): 待校验的替换规则表
        source (str | None): 这张表的路径，只用于报错信息
    """
    if not isinstance(table, dict):
        raise ValueError('替换规则表必须是一个对象，形如 {"groups": [...]}')
    groups = table.get("groups") or []
    if not isinstance(groups, (list, tuple)):
        raise ValueError('替换规则表的 groups 要写成列表，形如 {"groups": [{"words": [...], "replacements": [...]}]}')
    for index, group in enumerate(groups):
        where = f"groups[{index}]"
        if isinstance(group, (list, tuple)):
            raise ValueError(
                f"{where} 是旧版扁平词组 {list(group)!r}；新版每组要写成对象，"
                f'形如 {{"words": ["上", "中", "里"], "replacements": ["中", "里"]}}'
            )
        if not isinstance(group, dict):
            raise ValueError(
                f'{where} 要写成对象，形如 {{"words": ["上", "中", "里"], "replacements": ["中", "里"]}}'
            )
        extra = [key for key in group if key not in (ALTER_WORDS_KEY, ALTER_REPLACEMENTS_KEY)]
        if extra:
            raise ValueError(
                f"{where} 只能有 {ALTER_WORDS_KEY} 与 {ALTER_REPLACEMENTS_KEY} 两个键，"
                f"多了 {'、'.join(map(repr, extra))}（没人读）"
            )
        for field in (ALTER_WORDS_KEY, ALTER_REPLACEMENTS_KEY):
            if field not in group:
                raise ValueError(
                    f"{where} 少了 {field} 键：{ALTER_WORDS_KEY} 定哪些关注词命中、"
                    f"{ALTER_REPLACEMENTS_KEY} 定换成什么"
                )
            _validate_rule_words(where, field, group[field])
