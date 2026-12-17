# encoding: utf8
"""schema 表查表与校验。

包含按关注词收窄词条、按语义特征匹配图式、候选渲染和 schema 表校验。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Iterable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from annotate.spatial_config import load_schema_table


def _live_load_schema_table() -> dict:
    """优先转调 ``spatial_tools`` 门面上的 load_schema_table（兼容 monkeypatch）。"""
    tools = sys.modules.get("annotate.spatial_tools")
    loader = getattr(tools, "load_schema_table", None) if tools is not None else None
    if loader is None:
        loader = load_schema_table
    return loader()


# --------------------------------------------------------------------------
# 五、查表：语义特征 -> schema，schema 对 -> 判定
# --------------------------------------------------------------------------

WORDS_KEY = "words"
"""词条下声明「这一类还覆盖哪些关注词词形」的保留键（与编号同级）

存在的理由：表的一级键只能写一个词形（「外」），而语料里的关注词还有 外面/外边/外头
（词表见 load_focus_vocab，实测 location 语料 41 个词形里 26 个是双音节）。没有它，
关注词是 外面 的句子在表里取不到「外」那一组，只能落到 LLM 自由命名出「外面1」，
与「外1」成了两类，判定表就得为每个词形各写一遍。

编号一律是数字（见 validate_schema_table），所以这个键不会与编号撞名。
"""


def _numbered_entries(entries: dict) -> dict:
    """一个词条下真正是图式的那部分：摘掉 words 键

    words 与编号同级，是本组的元信息、不是一条图式。凡是「遍历某组的编号条目」的地方
    （收窄、数条数、校验）都必须走这里，否则它会被当成一条编号条目——数条数会把它数进去，
    校验会报出「编号 'words' 要写数字」这种指错方向的错。
    """
    return {key: value for key, value in (entries or {}).items() if str(key) != WORDS_KEY}


def _group_words(group_word: str, entries: dict) -> list[str]:
    """一个词条覆盖的全部关注词词形：组名本身 + words 里列的（组名排在最前）

    组名总在其中，两条理由：schema 名就是「组名 + 编号」，一个不覆盖自己名字的组自相矛盾；
    取并集还保证「给一组补 words」是**纯增量**——原本能命中这组的关注词不会因为漏写了组名
    而静默掉进自由命名（那是配置层面的回归，不报错，只改名）。
    """
    listed = [form for form in (entries or {}).get(WORDS_KEY) or [] if isinstance(form, str)]
    return [group_word, *(form for form in listed if form != group_word)]


def schema_forms(table: dict | None = None) -> list[str]:
    """表里被声明过、因而**可能**当上关注词的全部词形（按表里的书写顺序，去重）

    「这个词形到底存在吗」只能靠语料类型的词表核对（见 load_focus_vocab）：words 里写了错字
    （「外靣」）不会报错，只是那个词形永远当不成关注词、那一条静默失效。跑批入口用它对一次账。
    """
    table = _live_load_schema_table() if table is None else table
    forms: list[str] = []
    for group_word, entries in (table.get("schemas") or {}).items():
        forms.extend(form for form in _group_words(group_word, entries) if form not in forms)
    return forms


def _narrowed_groups(table: dict | None = None, focus_word: dict | None = None) -> dict[str, dict]:
    """按关注词收窄后的词条：{组名: 该组的编号条目}，保持表里的书写顺序

    收窄口径：

    - 关注词落在某组的 {组名} ∪ words 里，就取该组（见 _group_words）。没写 words 的组只有
      组名一个词形，于是逐字相等——与旧版一致：不看词形、不做前缀匹配，不会把「上」的图式
      算给「上面」，反之亦然。
    - 关注词缺失或词形为空时给出表中**全部**词条：这一层要排除的是「与关注词无关的格式」，
      没有关注词就没有可排除的判据；此时宁可不排除（详情里把 focus_word 记成 None），
      也不凭空认定某一族。

    这是收窄的**唯一**实现：候选名单（schema_candidates）与命名前缀（schema_group_key）都基于
    它，两者才不会各算各的——前缀与名单一旦分家，别名那一路的自由命名会被自己的校验全否掉。
    """
    table = _live_load_schema_table() if table is None else table
    schemas = table.get("schemas") or {}
    word = (focus_word or {}).get("word") or ""
    groups = (
        schemas
        if not word
        else {w: entries for w, entries in schemas.items() if word in _group_words(w, entries)}
    )
    return {w: _numbered_entries(entries) for w, entries in groups.items()}


def _schema_count(table: dict) -> int:
    """表里一共有多少条图式（收窄前后各数一次，用来记录被关注词排除了几条）

    只数编号条目：words 是同级的元信息，不是一条图式（漏掉的后果是 excluded 虚高）。
    """
    return sum(len(_numbered_entries(entries)) for entries in (table.get("schemas") or {}).values())


def schema_candidates(table: dict | None = None, focus_word: dict | None = None) -> dict[str, dict]:
    """按关注词收窄后的候选图式：{schema 名: 条目}，保持表里的书写顺序

    schema 名是「组名 + 编号」（如「上12」「下1」）。组名是这一类的代表词形：词条写了 words 时，
    关注词是它列出的任一词形（外面/外邊/外头）都归进同一个名字空间（外1），判定表因此只需
    按类写一遍，不必为每个词形各写一条。

    收窄口径（哪些组算命中）见 _narrowed_groups。
    """
    return {
        f"{group_word}{number}": entry or {}
        for group_word, entries in _narrowed_groups(table, focus_word).items()
        for number, entry in entries.items()
    }


def schema_group_key(table: dict | None = None, focus_word: dict | None = None) -> str | None:
    """关注词归属的**组名**——这一类的图式共用的名字前缀；没有归属时给 None

    自由命名（关注词有归属但那一类还没收图式）那条路要用它：关注词是「里面」而归入「里」这一类
    时，名字必须是「里 + 编号」，命名成「里面1」与判定表里按类写的那套对不上，这一次抽取就白抽了。

    关注词缺失时**直接**给 None，不能写成 next(iter(_narrowed_groups(...)), None)——没有关注词时
    那一层刻意返回全部词条，取第一个会把每一句都钉到表里第一类上。
    """
    if not ((focus_word or {}).get("word") or ""):
        return None
    return next(iter(_narrowed_groups(table, focus_word)), None)


def _as_list(value: Any) -> list:
    """把特征取值统一成列表，便于多值特征（一个类别取多个标签）参与匹配"""
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple, set)) else [value]


FEATURE_VALUE_ALIASES: dict[str, tuple[str, ...]] = {
    # 一个取值代表一组取值的「合称」：语义上它蕴含括号里每一个单值同时成立。只在**句子**那一侧
    # 展开（见 _expand_feature_value），于是 schema 表里只写了某个单方向的图式也会被它命中，
    # 不必在表里给每条含方向值的 match 都补一遍这个合称。
    #
    # [+四周] 表示目标物环绕参照物、四个水平方向同时成立（feature_classes.json5 的水平方向
    # 一类里列了这个取值）。因此前1（[+前方]）、后1（[+后方]）、旁1（四个方向任一）、旁2
    # （[+左方]/[+右方]）这些只覆盖部分方向的图式，对「环绕」句同样算命中——这是语言学上的
    # 蕴含（四周 ⊃ 前/后/左/右），不是把 [+四周] 当成第五个并列方向。
    "[+四周]": ("[+前方]", "[+后方]", "[+左方]", "[+右方]"),
}
"""取值别名：合称 -> 它蕴含的单值。改这张表等于改下游匹配口径，与配置里列的取值配套。"""


def _expand_feature_value(value: Any) -> set[str]:
    """把一个特征取值展开成它等价的取值集合（至少含它自己）

    只对**句子**一侧的取值调用（见 _match_features）：表里 match 一侧不展开——表写什么就是
    什么，免得「表里写了一组合称、又被自己展开」绕圈。别名见 FEATURE_VALUE_ALIASES。
    """
    text = str(value)
    return {text, *FEATURE_VALUE_ALIASES.get(text, ())}


def _match_features(match: dict, features: dict) -> bool:
    """判断**一组** match 条件是否被 features 满足：match 里的每个键都要在 features 里命中取值

    两侧都统一成集合作交集判断：上游一个特征可能传来多个备选值（feature_agent 每类返回的
    就是列表），有交集即算这个键命中。因此一个键写多个值是「该键取其中任一」，多键时就是
    各自取任一的组合；要精确控制组合就写多组条件（见 _schema_alternatives）。

    句子一侧的取值先按 FEATURE_VALUE_ALIASES 展开（句子侧才展开，表侧不展开）：一个合称
    （如 [+四周]）会被展开成它蕴含的各单值，于是表里只列了其中某个单值的条件也命中。
    """
    for key, expected in (match or {}).items():
        if key not in features:
            return False
        actual_values = {expanded for v in _as_list(features[key]) for expanded in _expand_feature_value(v)}
        expected_values = {str(v) for v in _as_list(expected)}
        if not actual_values & expected_values:
            return False
    return True


def _schema_alternatives(entry: dict) -> tuple[list[dict], bool]:
    """把一个条目的 match 拆成 (备选条件组列表, 是不是兜底条目)

    match 允许三种写法：一组条件的对象（{"area": [...]}）、多组条件的列表
    （[{"area": [...]}, {"area": [...], "distance": [...]}]）、省略或为空。
    列表里组与组之间是「或」——一个图式往往对应许多组特征值，如「外」的距离特征可以是
    [+紧连] 也可以是 [+近]，就写多组条件，不必为每一组单开一个编号。

    省略、为空、或列出的组全是空对象（{}）时返回 ([], True)：这是兜底条目，
    只有同词的其他图式都没命中时才采用（想让 LLM 去挑最接近的就别写兜底条目）。
    """
    match = (entry or {}).get("match")
    if isinstance(match, dict):
        groups = [match]
    elif isinstance(match, (list, tuple)):
        groups = [g for g in match if isinstance(g, dict)]
    else:
        groups = []
    groups = [g for g in groups if g]
    return groups, not groups


def format_match(match: Any) -> str:
    """把一组 match 条件渲染成一行说明（落盘 reason 与提示语共用这一处措辞）"""
    if isinstance(match, dict):
        if not match:
            return "（兜底条件：同词的其他图式都没命中时才是它）"
        return " 且 ".join(
            f"{key}={'、'.join(str(v) for v in _as_list(value))}" for key, value in match.items()
        )
    return str(match)


def render_schema_candidates(candidates: dict[str, dict]) -> str:
    """把候选图式渲染成 LLM 提示语里的一段：名字、说明、命中条件、例句

    名字、条件、例句都给全，模型才有依据在「一组都没命中」时挑一个最接近的——
    这正是「不命中就让它挑」的前提，条件给不全它就只能在名字上猜。
    """
    lines = []
    for name, entry in candidates.items():
        entry = entry or {}
        groups, is_fallback = _schema_alternatives(entry)
        if is_fallback:
            condition = format_match({})
        else:
            condition = " ／ ".join(format_match(group) for group in groups)
        parts = [f"  {name}：{entry.get('description') or '（未写说明）'}"]
        parts.append(f"      命中条件：{condition}")
        # 示例单独由 config_files/<语料类型>/annotate/<步骤>_examples.json5 按关注词选择，不夹带表内旧例句。
        lines.append("\n".join(parts))
    return "\n".join(lines)


def is_schema_name(name: str, word: str = "") -> bool:
    """名字是不是「前缀 + 编号」的格式（LLM 自由命名那条路上用来兜住名字的格式）

    word 这里是**前缀**：一般是关注词，关注词归属某个词条（如「里面」归「里」）时传组名，
    否则同一个名字空间会被词形切碎（里1 与 里面1 分成两类）。传空串时只要求非空：
    没有可核对的前半段，此时不硬套格式。
    """
    if not isinstance(name, str) or not name:
        return False
    if not word:
        return True
    return name.startswith(word) and name[len(word) :].isdigit()


def validate_schema_table(
    table: dict,
    feature_keys: Iterable[str] | None = None,
    *,
    source: str | None = None,
    feature_source: str | None = None,
) -> None:
    """校验 schema 表填得能用；写错当场抛 ValueError

    与特征类别表的校验同一口径：表填错属于配置问题，应该在构造 agent（启动）时就报，
    而不是等跑到某条记录才吞掉、把错误混进结果里。

    校验项：
    1. 一级键是组名（非空字符串，且不含数字——schema 名是「组名 + 编号」，
       词里带数字会与别人的编号撞名）；二级键是编号（数字或它的字符串形式，同组内不重复）。
    2. 词条下可选的 words 是「这一类还覆盖哪些词形」的字符串列表（见 WORDS_KEY）：
       非空、无重复、每项都是非空且不含空白的字符串。
    3. **一个词形只能归一个词条**（按 {组名} ∪ words 反查，见 _group_words）：
       两组都收同一个词形时，收窄结果取决于表里的书写顺序，那不是判据。
       这一条对没写 words 的表是空操作（字典键本就不重复），不会影响既有配置。
    4. match 必须是「一组条件的对象」或「多组条件的列表」，取值是字符串或字符串列表。
    5. 给了 feature_keys（本次跑批的特征类别表里已填的类别）时，match 里的特征键必须
       都在其中：写错一个键不会报错，只会让这条图式永远匹配不上（整条静默失效），
       所以在这里挡住。

    words 与 match 一样是「写错了不报错、只是静默失效」的那类配置（词形写错就永远当不成
    关注词），所以与 match 同一口径，全部在这里挡住。

    Args:
        table (dict): 待校验的 schema 表
        feature_keys (Iterable[str] | None): 已填的特征类别 key；None 或空 = 不校验键
        source (str | None): 这张表的路径，只用于报错信息
        feature_source (str | None): 特征类别表的路径，只用于报错信息
    """
    if not isinstance(table, dict):
        raise ValueError('schema 表必须是一个对象，形如 {"schemas": {...}}')
    schemas = table.get("schemas") or {}
    if not isinstance(schemas, dict):
        raise ValueError('schema 表的 schemas 必须是对象：{"<关注词>": {"<编号>": {...}}}')
    known = {str(key) for key in (feature_keys or [])}
    owners: dict[str, list[str]] = {}

    for word, entries in schemas.items():
        if not isinstance(word, str) or not word:
            raise ValueError(f"schema 表的组名 {word!r} 必须是非空字符串（它是 schema 名的前一半）")
        if any(ch.isdigit() for ch in word):
            raise ValueError(
                f"组名 {word!r} 里不能有数字：schema 名是「组名 + 编号」，"
                f"「{word}1」会与编号撞名、也和别的词分不开"
            )
        if not isinstance(entries, dict):
            raise ValueError(f"组名 {word!r} 下要写成 {{编号: 条目}} 的对象（words 与编号同级）")
        for form in _validate_group_words(word, entries):
            owners.setdefault(form, []).append(word)
        numbers: set[str] = set()
        for number, entry in _numbered_entries(entries).items():
            num = str(number)
            if not num.isdigit():
                raise ValueError(f"图式 {word}{num} 的编号 {number!r} 要写数字（如 1、12）")
            if num in numbers:
                # json5 里 1 与 "1" 是两个不同的键，却指向同一个 schema 名
                raise ValueError(f"组名 {word!r} 下有重复编号 {num}（一个写成了数字、另一个写成了字符串？）")
            numbers.add(num)
            name = f"{word}{num}"
            if not isinstance(entry, dict):
                raise ValueError(f"图式 {name} 的条目要写成对象（description / match / examples）")
            if WORDS_KEY in entry:
                raise ValueError(
                    f"图式 {name} 里不该有 {WORDS_KEY}：它要写在组下、与编号同级，"
                    f"写在图式里没人读，等于没写"
                )
            _validate_schema_match(name, entry.get("match"), known, feature_source=feature_source)
            examples = entry.get("examples")
            if examples is not None and not isinstance(examples, (list, tuple)):
                raise ValueError(f"图式 {name} 的 examples 要写成列表（一个例句一项）")

    for form, groups in owners.items():
        if len(groups) > 1:
            raise ValueError(
                f"关注词词形 {form!r} 被多个词条同时收（{'、'.join(groups)}）："
                f"收窄时该取哪一组取决于表里的书写顺序，那不是判据；"
                f"请让它只出现在其中一组的 {WORDS_KEY} 里（组名本身恒属于该组）"
            )


def _validate_group_words(word: str, entries: dict) -> list[str]:
    """校验一个词条的 words（可省略），返回该组覆盖的全部词形（含组名本身）

    写成空列表与不写等价（两者都只覆盖组名），是徒增一处要维护的配置，所以也报出来——
    本仓库对「写了等于没写」的配置一律当场说清，不留给它静默躺着。
    """
    if WORDS_KEY not in entries:
        return _group_words(word, entries)
    listed = entries[WORDS_KEY]
    if not isinstance(listed, (list, tuple)):
        raise ValueError(
            f"组名 {word!r} 的 {WORDS_KEY} 要写成词形的列表（与编号同级），实际是 {listed!r}"
        )
    if not listed:
        raise ValueError(
            f"组名 {word!r} 的 {WORDS_KEY} 是空列表，与不写它等价（只覆盖组名自己），请删掉或填词"
        )
    seen: set[str] = set()
    for form in listed:
        if not isinstance(form, str) or not form or any(ch.isspace() for ch in form):
            raise ValueError(
                f"组名 {word!r} 的 {WORDS_KEY} 里每一项都要是非空且不含空白的字符串，实际有 {form!r}"
            )
        if form in seen:
            raise ValueError(f"组名 {word!r} 的 {WORDS_KEY} 里有重复词形 {form!r}")
        seen.add(form)
    return _group_words(word, entries)


def _validate_schema_match(name: str, match: Any, known: set[str], *, feature_source: str | None = None) -> None:
    """校验一个条目的 match（拆组刻意不共用 _schema_alternatives：那个函数会把写坏的项静默丢掉）"""
    if match is None:
        return
    if isinstance(match, dict):
        groups: list = [match]
    elif isinstance(match, (list, tuple)):
        groups = list(match)
    else:
        raise ValueError(f"图式 {name} 的 match 要写成「一组条件的对象」或「多组条件的列表」，实际是 {match!r}")
    for group in groups:
        if not isinstance(group, dict):
            raise ValueError(f"图式 {name} 的 match 里每一项都要是一组条件（对象），实际是 {group!r}")
        for key, value in group.items():
            if known and str(key) not in known:
                raise ValueError(
                    f"图式 {name} 的 match 用了特征键 {key!r}，但它不在特征类别表"
                    f"（{feature_source or 'feature_classes.json5'}）的类别里"
                    f"（已有：{'、'.join(sorted(known))}）：这个键永远匹配不上，整条图式会静默失效"
                )
            if isinstance(value, str):
                continue
            if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
                continue
            raise ValueError(f"图式 {name} 的 match.{key} 取值要写字符串或字符串列表，实际是 {value!r}")


def lookup_schema(
    features: dict, table: dict | None = None, focus_word: dict | None = None
) -> tuple[str | None, dict]:
    """按关注词 + 语义特征查 schema 表。

    schema 名是「组名 + 编号」（如「上12」「下1」），表按词条分组：
        {"schemas": {"<组名>": {"words": ["<词形>", ...],
                                "<编号>": {"description": "...", "match": [...]}}}}

    两级收窄，顺序固定：

    1. **先按关注词排除**别的词条的图式（见 _narrowed_groups）：「上12」与「下1」是两种不同的
       空间结构，别的词条的图式结构上就不可能是答案。词条写了 words 时，关注词是它列出的任一
       词形（外面/外边/外头）都算命中该词条，名字仍用组名（外1）——同一个名字空间，判定表
       因此只需按类写。关注词缺失时不排除。
    2. **再按特征匹配**：条目的 match 是**一组备选条件**，组内是「与」（列出的键都要命中，
       没列出的键不参与判断），组间是「或」。取收窄后第一条命中的图式（按表中书写顺序，
       所以特殊用法写在前面、宽泛的写在后面）。
    3. match 省略或为空的条目是兜底，只有同组其他图式都没命中时才采用。

    Args:
        features (dict): 该句的语义特征
        table (dict, optional): schema 表，默认读 config_path("schema_table") 解析出的那张
            （默认类型方位词，即 config_files/localization/annotate/schema_table.json5）
        focus_word (dict, optional): 上游传下来的关注词 {"index", "word", "kind", "source"}

    Returns:
        tuple[str | None, dict]: (schema 名或 None, 命中详情)。详情里始终带着
            candidates（本词的候选名单，未命中时正交给 LLM 从中挑）与 excluded
            （被关注词排除了几条，排查「收窄是不是收错了」的第一现场——经 words 归并进来的
            关注词这里会是 0：图式不是被排除，是经别名够到的）。
    """
    table = _live_load_schema_table() if table is None else table
    candidates = schema_candidates(table, focus_word)
    detail: dict[str, Any] = {
        "focus_word": (focus_word or {}).get("word") or None,
        "candidates": list(candidates),
        "excluded": _schema_count(table) - len(candidates),
    }

    fallback: str | None = None
    for name, entry in candidates.items():
        groups, is_fallback = _schema_alternatives(entry)
        if is_fallback:
            fallback = fallback or name
            continue
        for group in groups:
            if _match_features(group, features):
                return name, {**detail, "source": "table", "matched": name, "match": group}
    if fallback:
        return fallback, {**detail, "source": "fallback", "matched": fallback, "match": {}}
    return None, {**detail, "source": "miss", "matched": None, "match": None}
