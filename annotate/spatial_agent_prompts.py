# encoding: utf8

"""空间语义 agent 的提示语常量、user message 片段与特征提示语渲染。

从 spatial_agents.py 拆出；所有提示语措辞与行序均保持原样。
"""

from annotate import spatial_tools as st
from utils import prompt_reading


# --------------------------------------------------------------------------
# 二、提示语
#
# 正文全部外置在 system_prompt/<模块>/ 下（标注链路在 system_prompt/annotate/；按链路/步骤命名，
# 共享片段只保留一份，维护索引见 instructions/system_prompt/README.md），
# 由 BaseAgent 在构造期读入，见 prompt_reading.read_prompt / prompt_reading.render_prompt。
# 含变动的提示语用 {{占位符}} 标注——不是 {}：正文里有 JSON 花括号，str.format() 会炸。
# --------------------------------------------------------------------------

PROMPT_SOURCE_SYSTEM = "system"
"""提示语在 system_prompt/<模块>/ 下（默认，见 BaseAgent.PROMPT_SOURCE）

模块目录与代码目录一一对应：extract/、annotate/、evaluate/；replace 目前没有独占提示语。
标注链路只读 annotate/。"""
PROMPT_SOURCE_CONFIG = "config"
"""提示语放在 config_files/<语料类型>/ 根部（唯一一份 reality_agent 的判据源）

它按语料类型分两份、判据随词类不同（方位词挡的是引申与时间用法，趋向动词挡的是时体、结果与
比喻用法），所以与提取判据同目录、同一套按语料类型分组的口径，见 spatial_tools.CONFIG_PROMPT_FILES。
"""

REALITY_PROMPT_FILE = "reality"
"""reality_agent 的判据片段逻辑名（实际文件是 config_files/<语料类型>/extractable.txt，
见 spatial_tools.CONFIG_PROMPT_FILES）；它同时由筛选模板的 {{extractable}} 注入"""
FEATURE_PROMPT_FILE = "annotate/pair/annotate_pair_feature_deep"
"""feature_agent deep 模式（每类一个 subagent）的主提示语（含 {{n}} 与 {{roster}}）"""
FEATURE_FLAT_PROMPT_FILE = "annotate/pair/annotate_pair_feature_flat"
"""feature_agent 默认（单次调用）的主提示语（含 {{n}} 与 {{classes}}）"""
FEATURE_UNFILLED_PROMPT_FILE = "annotate/pair/annotate_pair_feature_unfilled"
"""feature_agent 类别表为空时的兜底提示语"""
FEATURE_CLASS_PROMPT_FILE = "annotate/annotate_shared_feature_class"
"""每类特征的提示语模板（含 {{name}}/{{description}}/{{values}}/{{examples}}/{{usage}}）

{{usage}} 是两种模式的分岔处：deep 那套（句子、关注词和选中示例由主 agent 转述）见
annotate_shared_feature_usage_deep.txt，flat 那套（直接读取句子、关注词和选中示例）见
annotate_shared_feature_usage_flat.txt——判据与逐字照抄规则留在本模板一份，两种模式共用。
"""
FEATURE_CLASS_USAGE_FILE = "annotate/annotate_shared_feature_usage_deep"
"""deep 模式下共享类别模板里 {{usage}} 的取值（subagent 的工作方式与输出格式）"""
FEATURE_CLASS_USAGE_FLAT_FILE = "annotate/annotate_shared_feature_usage_flat"
"""flat/all_in_one 模式下共享类别模板里 {{usage}} 的取值（各类的工作方式与输出说明）"""
SCHEMA_PROMPT_FILE = "annotate/pair/annotate_pair_schema"
"""pair 的 schema 查表未命中时使用的主提示语（single 诊断图复用）"""
JUDGE_PROMPT_FILE = "annotate/pair/annotate_pair_judgement"
"""pair 的判定表没有直接结论时使用的主提示语"""
SYNONYM_PROMPT_FILE = "annotate/synonym/annotate_synonym_judgement"
"""synonym 独立同义判断的主提示语，不查特征、图式或判定表"""


FOCUS_ROLE_RECORD = "record"
"""关注词的角色：这条语料按筛选规则提取出来的词（single 图，以及 pair / alter_check 图的 a 侧）"""
FOCUS_ROLE_ORIGINAL = "original"
"""关注词的角色：一对句子里**原句**那一侧的词（judge 专用：它同时拿着原句与改写句）"""
FOCUS_ROLE_REPLACEMENT = "replacement"
"""关注词的角色：改写句那一侧换上去的词（pair / alter_check 图的 b 侧，见 st.replacement_focus_word）"""

_FOCUS_WHERE = {
    # 角色 -> 「在哪儿、第几个词」那句的措辞。judge 同时拿着两句，所以它那一版必须说清是哪一句的。
    # 三个角色都只说**原句**（record / original）或**本句且不经改写**（record，single 图）的分词结果，
    # 绝不说「在改写句的分词结果里是第 N 个词」：这个下标是原句分词切片上的位置，而改写句是
    # join 成字符串后**重新分词**的，替换点附近可能与相邻字并作一个词，那样下标就不再指着替换词
    # ——措辞不能替它担保（见 FOCUS_ROLE_REPLACEMENT 的第二行）。a 侧没有这个问题：
    # st.parse_sentence_text(原句) 与语料切片逐 token 相同（实测 2000/2000）。
    FOCUS_ROLE_RECORD: "在分词结果里是第 {index} 个词",
    FOCUS_ROLE_ORIGINAL: "在原句的分词结果里是第 {index} 个词",
    FOCUS_ROLE_REPLACEMENT: "占的是原句分词结果里第 {index} 个词的位置",
}

_FOCUS_TAIL = {
    # 角色 -> 第二行（以哪个词为准、要判什么）。提示语里那些「紧接着的下一行」就指着它
    FOCUS_ROLE_RECORD: (
        "它是这条语料按筛选规则提取出来的词；本句若经过同义词替换，"
        "该位置上的词已换成规则表里的另一个词，一律以句子中实际的用词为准。"
    ),
    FOCUS_ROLE_ORIGINAL: (
        "它是本次改写在原句里替换掉的那个词，本次要判的就是把它换成改写句里那个词之后"
        "两句意义是否相同；改写句换成了哪个词见下一行，判断以原句这个词为参照。"
    ),
    # 这一行必须把「下标不适用于改写句」讲明白：b 侧的下标是从 a 侧原样搬过去的
    # （见 st.replacement_focus_word），而改写句的 parse_sentence 会重新分词，
    # 替换点附近可能与相邻的字并成一个词（实测 2000 条改写句样本里 98 条，4.9%：
    # 「对焦点下移」的 下+移 并成 token「下移」，下标 13 于是指到「下移」上），
    # 此时按下标去数会数到别的 token。定位靠词本身是稳的：实测这 98 条里替换词一个不落地
    # 都在改写句字符串里（规则只把 index 处的 token 换成它，逐字仍在原处）。
    FOCUS_ROLE_REPLACEMENT: (
        "它是本次改写替换上去的那个词，改写句里那个位置上写的就是它；"
        "下标只记录上游提取的位置，不要求重新分词，请按这个词本身在改写句里定位它"
        "（句中若不止一处出现这个词，仍以那个位置上的为准）。"
        "这一句的空间特征与图式都围绕它展开。"
    ),
}

FOCUS_INDEX_NOTE = "（下标从 0 起，仅为上游提取位置，不提供分词或句法分析）"
"""上游提取坐标，不是要求模型读取的句法证据。"""

FOCUS_INDEX_NOTE_ALTER = "（下标从 0 起，仅记录原句中的替换位置，请按替换词在句中定位）"
"""改写句那一侧的下标注：同一个数，但说的是**原句**的分词

与 FOCUS_INDEX_NOTE 只差半句，差别却是要紧的：b 侧的下标是从 a 侧搬过去的（见
st.replacement_focus_word），模型手上只有改写句，照 FOCUS_INDEX_NOTE 去数改写句的分词行、
再数第 index 个 token，替换点并词时就会对到别的词上。

实测（把改写句字符串重新喂给 LTP 分词，2000 条样本）：4.9% 的记录下标对不上，形态都是替换点
并词——「对焦点下移」里 下+移 并成 token「下移」，原下标 13 指到「下移」而非「下」。
同一个测法下 a 侧 2000/2000 全对得上（原句未被改写，切片就是它自己的分词）：

    st.prefill_ltp(sentences); st._cache.get_task_value(sentence, config.CWS)

这两条正是「a 侧沿用 FOCUS_INDEX_NOTE、b 侧另给一条」的依据。
"""

FOCUS_A_ABSENT = (
    "原句那一侧没有可用的关注词（这条记录里没取到关注词），请按句子中实际的用词判断。\n"
    "这一侧的 schema 与语义特征按句子中实际的用词理解。"
)
"""judge 消息里原句那一份关注词缺席时的占位（见 pair_head_block）

与 FOCUS_B_ABSENT 一样是**两行**：focus_line 取不到词时只给一行中性说明，会让后面的行整体上移
一行，而 annotate_pair_judgement.txt 是按行号指的（第 1 行 / 第 3 行）。judge 那句「相应那一行会明说没有可用的
关注词」也认这个措辞——两份占位都用「没有可用的关注词」，四种缺席组合下行长都是 5。
"""

FOCUS_B_ABSENT = (
    "改写句那一侧没有可用的关注词（本次没记录换上去的词），请按句子中实际的用词判断。\n"
    "这一侧的 schema 与语义特征按句子中实际的用词理解。"
)
"""judge 消息里改写句那一份关注词缺席时的占位（见 pair_head_block）

**两行**：与 focus_line 的产物同高。judge 的消息是「原句那份（2 行）+ 改写句那份（2 行）+ 类型行」，
行数一变，类型行与后面「原句：…」那些行的位置就都跟着挪，而提示语里是按行号指的
（annotate_pair_judgement.txt 说「第 1 行 / 第 3 行」）。缺席是少见情形，更不该让它成为提示语措辞对不上的那一档。
"""


def focus_role(focus_word: dict | None) -> str:
    """这份关注词是哪一侧的：由它的 source 判——改写句那一侧的来源固定是 alter

    角色只决定措辞（见 focus_line）。由数据自己推、而不是让各个 agent 各接一个形参：同一份
    关注词在各个 agent 的 user message 里必须说成同一回事，而 agent 手上就只有这个 dict。
    手写的关注词（没有 source）一律按 record 算。
    """
    if (focus_word or {}).get("source") == st.FOCUS_SOURCE_ALTER:
        return FOCUS_ROLE_REPLACEMENT
    return FOCUS_ROLE_RECORD


def focus_line(focus_word: dict | None, *, role: str = FOCUS_ROLE_RECORD) -> str:
    """把关注词渲染成 user message 的首行（LLM agent 共用这一处措辞）

    focus_word 是关注词（{"index", "word", "kind", "source"}，见 spatial_tools.pick_focus_word
    与 replacement_focus_word）；没有关注词（None 或取不到词）时给一句中性说明，让 agent 按整句判断。
    role 决定后面两句怎么说（默认按 focus_role 由 source 推）：

    - record：这条语料提取出来的词——single 图，以及 pair / alter_check 图的 a 侧（原句）；
    - replacement：改写句里换上去的那个词——pair / alter_check 图的 b 侧，下标是它**顶替掉的那个词
      在原句**里的位置（不是它在改写句里的位置：改写句要重新分词，下标不保证搬得过去，见 _FOCUS_TAIL）；
    - original：一对句子里原句那一侧的词——judge 专用（它同时拿着原句与改写句，另外那句由
      pair_head_block 的下一行交代），下标是它在**原句**里的位置。

    措辞为什么这么绕，两条都要照顾到：

    - 各个 agent 的 system_prompt 在几张图之间共用，所以措辞里不能出现只对某一张图成立的说法，
      只能用条件句交代。index 只记录上游提取位置，不伴随句法证据；改写句按词本身定位。
    - 按 side 生成两套措辞会让 a/b 两侧的特征失去可比性——可比性正是这两个 agent 存在的意义。
      两侧的关注词虽不同（原词与替换词），说法与结构却完全一样，正是为了保住这一点。
    """
    if role not in _FOCUS_WHERE:
        raise ValueError(f"认不出的关注词角色 {role!r}；可用：{'、'.join(_FOCUS_WHERE)}")
    if not isinstance(focus_word, dict) or not focus_word.get("word"):
        return "本次没有需要特别关注的方位词/趋向动词，请按整句判断。"
    kind_value = focus_word.get("kind")
    if kind_value:
        try:
            kind_value = st.normalize_corpus_type(kind_value)
        except ValueError:
            kind_value = str(kind_value)
    kind = f"（{kind_value}）" if kind_value else ""
    index = focus_word.get("index")
    if isinstance(index, int):
        note = FOCUS_INDEX_NOTE_ALTER if role == FOCUS_ROLE_REPLACEMENT else FOCUS_INDEX_NOTE
        where = _FOCUS_WHERE[role].format(index=index) + note
    else:
        where = "在句中的位置未能定位"
    if role == FOCUS_ROLE_REPLACEMENT:
        lead = f"它是本次改写替换上去的那个词，{where}。"
    elif role == FOCUS_ROLE_ORIGINAL:
        lead = f"它是本次改写在原句里替换掉的那个词，{where}。"
    else:
        lead = f"{where}。"
    return f"本次需要重点关注的词：「{focus_word['word']}」{kind}，{lead}\n{_FOCUS_TAIL[role]}"


CORPUS_TYPE_LABEL = "本次跑批的语料类型"
"""类型那一行的开头；verify_focus_wiring.py 按它定位（改文案要同步改那边）"""


def corpus_type_line(corpus_type: str | None) -> str:
    """user message 里交代本次跑批语料类型的那一行；没有类型（None）时给空串

    语料类型是跑批级常量，它决定的是读哪一组配置表（见 spatial_tools.config_path）；
    写进消息里是让模型知道自己看的是哪一类词的表（schema 名、特征类别都与之对应）。
    """
    if not corpus_type:
        return ""
    try:
        corpus_type = st.normalize_corpus_type(corpus_type)
    except ValueError:
        corpus_type = str(corpus_type)
    return f"{CORPUS_TYPE_LABEL}：{corpus_type}。"


GROUNDING_LABEL = "前序步骤整理的空间角色"
"""user message 里三元组提示那一行的开头（verify 脚本按它定位）"""


def grounding_block(focus_word: dict | None, *, side: str = "a") -> str:
    """把前序「目标物／参照物／动词」三元组渲染成**独立一行**（没有就返回空串）

    数据来自 `spatial_tools.select_grounding`，由 `pick_focus_words` 挂在关注词上，
    所以各标注 agent 只要走 head_block / pair_head_block 就自动带上，
    不需要每个 `_content()` 各接一个参数。

    几个口径：
    - 只在本位置确实有标注时出现，**不在下游推断**；方位词与趋向动词语料都会带这个块，
      哪一条没有就整行省略。
    - 趋向动词可以合法地没有依附动词（独立作谓语）；此时用 ``verb_optional`` 说明
      「无」而不是「未识别」，避免模型把它当成抽取失败。
    - keep=False/None 也照原样带上，并写明标注状态：它是「前序已经整理出的标注」，
      不是「已确认的事实」，让模型自己判断可信度。
    - b 侧（改写句）照带同一份，但明确说它属于原句、改写后未重新验证；下标也属于原句。
    - 这一行追加在 head_block 已有的关注词行与语料类型行**之后**：提示语里
      「第一行/紧接的下一行」「第三行是语料类型」这些锚点都不会移动。
    """
    grounding = (focus_word or {}).get("grounding")
    if not isinstance(grounding, dict):
        return ""
    target = grounding.get("target") or {}
    reference = grounding.get("reference") or {}
    verb = grounding.get("verb") or {}
    target_word = target.get("word") if isinstance(target, dict) else None
    reference_word = reference.get("word") if isinstance(reference, dict) else None
    verb_word = verb.get("word") if isinstance(verb, dict) else None
    if not (target_word or reference_word):
        return ""
    if verb_word:
        verb_text = verb_word
    elif grounding.get("verb_optional"):
        verb_text = "无（趋向动词独立作谓语，允许为空）"
    else:
        verb_text = "未识别"
    keep = grounding.get("keep")
    status = "keep=true" if keep is True else "keep=false" if keep is False else "keep=未判定"
    note = ("（属于替换句；按规则同步更新）" if grounding.get("source") == "mechanical_replacement"
            else "（属于原句；改写后未重新验证）" if side == "b" else "（属于原句）")
    ambiguous = "；同一位置有多条标注，此处取第一条" if grounding.get("ambiguous") else ""
    return (
        f"{GROUNDING_LABEL}{note}：目标物「{target_word or '未识别'}」、"
        f"参照物「{reference_word or '未识别'}」、"
        f"动词「{verb_text}」；标注状态 {status}{ambiguous}。"
    )


def head_block(focus_word: dict | None, *, corpus_type: str | None = None) -> str:
    """user message 的开头块：关注词那段（1~2 行）+ 语料类型行（有类型时）+ 三元组行（有标注时）

    关注词那句按 source 自动选措辞（见 focus_role）：语料里取来的词与改写句里换上去的词，
    在 semantic / feature / schema 三个 agent 那里都要说成对应的一侧。

    类型行只排在关注词整段**之后**（该段第 3 行），三处约束逼出来的：

    - 提示语正文（pair 的 feature/schema 系列）的条件句都写作「关注词那一段的第 **1 行**
      若点名了本次需要重点关注的词」，该段第 1 行必须仍是关注词行；
    - annotate_pair_feature_deep.txt 要求「紧接的下一行」交代同义替换以哪个词为准，第 1、2 行之间不能插东西；
    - 外部接线检查按「本次需要重点关注的词：」定位这一段。

    注意这里说的是**段内**行号：提示词缓存（见 annotate/prompt_cache.py）把按关注词选出的
    示例与候选表排在整段之前，所以它不再是 user message 的首行，而是稳定前缀之后的输入段。

    corpus_type=None 时逐字节等于 focus_line(...)：离线接线测试的既有断言靠这条成立。
    judge 那张图不在这里拼——它同时拿着两句的关注词，走 pair_head_block。
    """
    return "\n".join(
        part
        for part in (
            focus_line(focus_word, role=focus_role(focus_word)),
            corpus_type_line(corpus_type),
            # 三元组固定排在既有两行之后：第 1 行仍是关注词、第 3 行仍是语料类型
            grounding_block(
                focus_word,
                side="b" if focus_role(focus_word) == FOCUS_ROLE_REPLACEMENT else "a",
            ),
        )
        if part
    )


def pair_head_block(
    focus_word: dict | None,
    focus_word_b: dict | None,
    *,
    corpus_type: str | None = None,
    role_a: str = FOCUS_ROLE_ORIGINAL,
) -> str:
    """两侧关注词的开头块：a 侧那份 + b 侧那份 + 语料类型行（有类型时）+ 三元组行（有标注时）

    比其余三个 agent 多一段（各 2 行 + 类型行）：这里同时拿着原句与改写句的两份关注词——原句里
    被替换掉的那个，与改写句里换上去的那个（见 st.replacement_focus_word）。该段第 1 行仍是
    关注词那一行：四份提示语的条件句都按「关注词那一段的第 1 行点名了本次要关注的词」写。
    这一段在 user message 中排在稳定前缀（示例与候选）之后，段内行号不受影响。

    role_a 决定 a 侧那句怎么说，默认 FOCUS_ROLE_ORIGINAL——judge 走这条：它同时拿着两句，
    第 2 行要点明「本次要判的就是把原句这个词换成改写句那个词之后是否同义」。all_in_one 也
    使用默认角色，只标注特征、图式与同义关系，不注入筛选判据或重筛。诊断调用可显式选择
    FOCUS_ROLE_RECORD；b 侧恒为 FOCUS_ROLE_REPLACEMENT：两侧的关注词是两个词，
    一侧说错措辞就丢掉可比性。

    两侧各自没有关注词时用 FOCUS_A_ABSENT / FOCUS_B_ABSENT 占位（原句取不到词、没走到改写、
    状态是手工拼的），**行数不变**：focus_line 对空关注词只回一行中性说明，让它顶上去整体就少一行，
    提示语里「第一行 / 紧接着的下一行」这些锚点全错位。两份占位都写成两行，四种组合都是 5 行；
    有前序三元组时再追加第 6 行（grounding_block），前五行不动。
    """
    return "\n".join(
        part
        for part in (
            focus_line(focus_word, role=role_a)
            if isinstance(focus_word, dict) and focus_word.get("word")
            else FOCUS_A_ABSENT,
            focus_line(focus_word_b, role=FOCUS_ROLE_REPLACEMENT)
            if isinstance(focus_word_b, dict) and focus_word_b.get("word")
            else FOCUS_B_ABSENT,
            corpus_type_line(corpus_type),
            grounding_block(focus_word, side="a"),
            grounding_block(focus_word_b, side="b"),
        )
        if part
    )


def _class_prompt(template: str, feature_class: dict, *, usage: str) -> str:
    """按模板给某一类语义特征写一段提示语（模板见 system_prompt/annotate/annotate_shared_feature_class.txt）

    usage 是模板里 {{usage}} 的取值；两种模式都直接依据句意判断，示例在运行时按关注词选择。
    """
    values = "、".join(str(v) for v in (feature_class.get("values") or [])) or "（未限定，按判据自行概括）"
    return prompt_reading.render_prompt(
        template,
        {
            "name": feature_class.get("name") or feature_class["key"],
            "description": feature_class.get("description") or "（未填写）",
            "values": values,
            "usage": usage,
            # 「示例：」这段有没有取决于有没有示例，末尾那个换行也得跟着一起消失，所以整段
            # （含标签与结尾换行）当**一个**占位符传进去，空时给空串。别把它拆成「模板里写死
            # 『示例：\n』+ 只替换行列表」——那样空示例时会多出一行「示例：」，而模板里看不出问题。
            "examples": "",  # 示例只从 config_files/<语料类型>/annotate/<步骤>_examples.json5 按本侧关注词选取
        },
        source=f"{FEATURE_CLASS_PROMPT_FILE}.txt",
    )


def _subagent_name(index: int, key: str) -> str:
    """给 subagent 起名

    subagent 的 name 会被当成工具名使用，只能含 ASCII 字母数字与 _-；
    特征 key 多为汉语（如「参照物」），这类回落到序号命名，中文名放进 description。
    """
    safe = "".join(ch for ch in key if ch.isascii() and (ch.isalnum() or ch in "_-"))
    return f"feature_{safe}" if safe else f"feature_{index}"


# --------------------------------------------------------------------------
# 特征提示语渲染
# --------------------------------------------------------------------------


def _subagent_specs(feature_classes: list[dict]) -> list[dict]:
    """每类特征对应 subagent 的 name / label / key / description，与 feature_classes 一一对应

    构造期渲染主提示语（要拼 roster）与 _build 时组装 subagents 都要这几样，放一处算，
    免得日后只改了一边、主提示语里报的名字和真正建出来的 subagent 对不上。
    """
    return [
        {
            "name": _subagent_name(index, feature_class["key"]),
            "label": feature_class.get("name") or feature_class["key"],
            "key": feature_class["key"],
            # description 是主 agent 判断何时调用它的唯一依据，要写清"什么时候用"
            "description": f"抽取句子中「{feature_class.get('name') or feature_class['key']}」类语义特征时调用",
        }
        for index, feature_class in enumerate(feature_classes, start=1)
    ]


def render_class_blocks(feature_classes: list[dict], class_template: str, *, usage: str) -> list[str]:
    """flat 提示语里的类别段：每类一段 `### 名称（key：key）` + annotate_shared_feature_class.txt 的渲染

    单次调用（flat）要把各类的判据、可选取值与逐字照抄规则一并塞进同一份系统提示语，模型靠每段
    开头这行标题把取值填进正确的字段（deep 时归属由 roster 交代，不需要这行）。

    all_in_one 的 {{roster}} 占位符也复用这一份：两处的类别段（含取值按「、」拼接的口径、
    逐字照抄规则）因此逐字一致，不会各自演化——这正是不必在那边另写一套渲染的原因。
    """
    return [
        f"### {feature_class.get('name') or feature_class['key']}（key：{feature_class['key']}）\n"
        f"{_class_prompt(class_template, feature_class, usage=usage)}"
        for feature_class in feature_classes
    ]


def _render_feature_prompts(
    feature_classes: list[dict],
    head_template: str,
    class_template: str,
    *,
    mode: str,
    usage: str,
) -> tuple[str, list[str]]:
    """渲染 feature_agent 的提示语，返回 (主提示语, [各类的提示语])

    模板由调用方读好传进来（FeatureAgent 在构造期用 system_prompt/ 下的文件渲染）。
    两种模式共用 class_template（判据与逐字照抄规则只有一份），分岔在 {{usage}}：
    mode="flat"（默认，单次调用）的主提示语用 annotate_pair_feature_flat.txt（占位符 {{n}}/{{classes}}），
    mode="deep" 用 annotate_pair_feature_deep.txt（占位符 {{n}}/{{roster}}，各类的提示语给对应 subagent）。

    flat 的类别段（{{classes}}）由 render_class_blocks 拼（每类前加一行标题），all_in_one 复用同一份。
    """
    class_prompts = [_class_prompt(class_template, feature_class, usage=usage) for feature_class in feature_classes]
    if mode == "flat":
        blocks = render_class_blocks(feature_classes, class_template, usage=usage)
        head = prompt_reading.render_prompt(
            head_template,
            {"n": len(feature_classes), "classes": "\n\n".join(blocks)},
            source=f"{FEATURE_FLAT_PROMPT_FILE}.txt",
        )
        return head, class_prompts
    roster = "\n".join(
        f"    {spec['name']}：负责「{spec['label']}」，对应特征字段 {spec['key']}"
        for spec in _subagent_specs(feature_classes)
    )
    head = prompt_reading.render_prompt(
        head_template, {"n": len(feature_classes), "roster": roster}, source=f"{FEATURE_PROMPT_FILE}.txt"
    )
    return head, class_prompts
