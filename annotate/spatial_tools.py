# encoding: utf8

"""空间语义改写-判定流水线（spatial_agents.py）用到的工具。

内容分三类：

1. 配置读取：config_files/ 下的四张表——改写规则（alter_rules.json5）、语义特征类别
   （feature_classes.json5）、schema 表（schema_table.json5）、判定表（judge_table.csv，
   唯一一张 CSV：首行首列是 schema 名、格子是结论符号，格式见 load_judge_table）。
   四张表**按语料类型两组、按使用方分属**（见 CORPUS_TYPE_DIRS）：改写规则在
   config_files/<类型>/annotate/，跨模块的 alter_rules.json5 在 config_files/<类型>/ 根部；
   两组里文件名相同，路径一律由 config_path 解析。
   跑哪种类型由 spatial_runner.py 的 --corpus-type 指定（默认方位词），构造期注入 agent。
   哪一组文件缺了或内容为空都按空表跑，对应环节退化为 LLM 兜底或原样返回，并在结果记录的
   source 字段里如实标记来源；跑批入口启动时会逐张打印实际路径与内容摘要，绝不静默降级。
   这两组目录下还各有一份提取判据片段（extractable.txt，见 CONFIG_PROMPT_FILES），由
   system_prompt/extract/judgement_criteria.txt 的 {{extractable}} 注入；reality/semantic 诊断 agent 与语料筛选共用这一份。
   正式三条标注链路不重筛或注入此片段。路径与读法见 config_prompt_path / prompt_reading.read_prompt_path。
2. 纯规则工具：切片改写 alter_sentence（一个原句按命中的规则组产出多个待选句）、词组定位
   find_word_groups、schema 查表 lookup_schema（先按关注词收窄、再按语义特征匹配）、
   判定查表 lookup_judgement、结果落盘 write_jsonl、成对记录拍平 write_pairs_csv —— 不调 LLM，
   可脱离 agent 单独测试
   （.venv/bin/python spatial_tools.py）。收窄那一步的口径见 _narrowed_groups：一个词条能用
   words 声明它覆盖哪些关注词词形（外面/外边/外头 都归「外」这一类），schema 名仍用组名。
3. 供 LLM agent 调用的 @tool：parse_sentence 提供分词/词性/依存句法证据，让模型基于
   结构判断而不是仅凭语感。

另有一处贯穿全流程的口径：**本次需要重点关注的词**（pick_focus_word / pick_focus_words）。
一条语料是为哪个方位词/趋向动词抽出来的，改写与五个 LLM agent 都要知道，逐级向下传的只有
三样——index、词本身、属方位词还是趋向动词。取词口径见这两个函数；词表真源是两张筛选配置，
与抽样（word_sampler.py）共用同一个 derive_vocab。

句内**每个**目标词位置都要参与改写（见 pick_focus_words）：一句「他从山上掉到山谷里」里
「上」与「里」各出一个位置，改写时逐位置各出一批待选句，但**一条记录仍只改一个位置**——
所以 pick_focus_word（= pick_focus_words 的首元素）仍是下游读的那个单值关注词。
例外是抽样产物：带 `sampled_words` 的记录只展开**被抽中的词**的位置，免得同一句在
两个词层各抽一次就重复生成同一批句对（D1）。

一对句子里的两侧各有各的关注词：a 侧（原句）看的是记录里那个词，b 侧（改写句）看的是规则表
换上去的那个词（见 replacement_focus_word，来源记 FOCUS_SOURCE_ALTER）。所以 b 侧的 schema
收窄到的是替换词所属的词条，判定表里 上12 × 里1 这样的格子才对得上——两侧共用一个词的话，
b 侧会收窄回原词那一组，判定表就永远只在自己那一组里打转。
"""


import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils.settings import config
from utils.corpus import filter_funcs
from utils.corpus.corpus_metadata import (
    CORPUS_TYPE_ALIASES,
    CORPUS_TYPE_DIRS,
    DEFAULT_CORPUS_TYPE,
    default_corpus_filename,
    normalize_corpus_type,
)
from extract.llm_screen import sentence_screening
from extract import word_sampler
from extract.role_extract.sentenceTable import SentenceTaskCache

from annotate import spatial_identity as _spatial_identity
from annotate import spatial_syntax as _spatial_syntax
from annotate.spatial_config import (
    ALTER_RULES_FILE,
    CONFIG_DIR,
    CONFIG_PROMPT_FILES,
    CORPUS_TYPE_CORPORA,
    FEATURE_CLASSES_FILE,
    JUDGE_TABLE_FILE,
    SCHEMA_TABLE_FILE,
    TABLE_FILES,
    _PROJECT_ROOT,
    _config_dir,
    _table_path,
    config_path,
    config_prompt_path,
    focus_vocab_spec,
    load_alter_rules,
    load_feature_classes,
    load_json5,
    load_schema_table,
)
from annotate.spatial_focus import (
    ALTER_REPLACEMENTS_KEY,
    ALTER_WORDS_KEY,
    FOCUS_SOURCE_ALTER,
    GROUNDING_BLOCK_KEY,
    GROUNDING_BLOCK_KEYS,
    _focus_entry,
    _focus_vocab_cached_for,
    _live_load_focus_vocab,
    _method_family,
    _pick_focus_words,
    _record_family,
    _sampled_words,
    _validate_rule_words,
    _with_grounding,
    alter_sentence,
    find_word_groups,
    focus_kind,
    load_focus_vocab,
    pick_focus_word,
    pick_focus_words,
    replacement_focus_word,
    select_grounding,
    select_screening,
    v3_focus_words,
    validate_alter_rules,
)
from annotate.spatial_identity import (
    _CONFIG_METADATA_CACHE,
    _CONFIG_METADATA_CACHE_MAX,
    _CONFIG_METADATA_LOCK,
    _caches,
    _caches_lock,
    _clear_config_identity_cache,
    _config_identity,
    _evict_profile_metadata,
    _evict_profile_metadata_locked,
    _profile_language,
    clear_config_identity_cache,
)
from annotate.spatial_judge_csv import (
    JUDGE_CELL_ALIASES,
    JUDGE_CELL_DIFFERENT,
    JUDGE_CELL_LLM,
    JUDGE_CELL_SAME,
    JUDGE_CELLS,
    JUDGE_ILLEGAL_SHOWN,
    JUDGE_NO_SCHEMA,
    PAIR_CSV_COLUMNS,
    _csv_cell,
    _dig,
    _judge_cell_symbol,
    _judge_diagonal,
    _judge_label,
    _judge_table_from_rows,
    load_judge_table,
    lookup_judgement,
    write_pairs_csv,
)
from annotate.spatial_records import (
    RESULT_REQUIRED_FIELDS,
    SOURCE_DOCUMENT_KEYS,
    _raw_span_pair,
    _record_source_blocks,
    append_jsonl,
    build_output_path,
    candidate_key,
    collect_span,
    content_hash,
    iter_jsonl,
    join_slice,
    normalize,
    pair_raw_consistency,
    pair_raw_sentence,
    pairs_csv_path,
    pick_word_info,
    prepare_corpus_record,
    prepare_selected_records,
    raw_sentence,
    raw_span_for_focus,
    read_corpus,
    read_jsonl,
    record_document_no,
    record_line_no,
    record_tokens,
    replace_raw,
    sentence_id,
    sentence_span,
    source_document_id,
    source_value,
    validate_result_record,
    write_jsonl,
)
from annotate.spatial_schema import (
    FEATURE_VALUE_ALIASES,
    WORDS_KEY,
    _as_list,
    _expand_feature_value,
    _group_words,
    _match_features,
    _narrowed_groups,
    _numbered_entries,
    _schema_alternatives,
    _schema_count,
    _validate_group_words,
    _validate_schema_match,
    format_match,
    is_schema_name,
    lookup_schema,
    render_schema_candidates,
    schema_candidates,
    schema_forms,
    schema_group_key,
    validate_schema_table,
)
from annotate.spatial_syntax import (
    _SYNTAX_EVIDENCE,
    _SYNTAX_LOCK,
    _render_cached_syntax,
    _syntax_evidence_key,
    _syntax_kind,
    cache_ready,
    make_parse_sentence_tool,
    parse_sentence,
    parse_sentence_text,
    prefill_ltp,
    prepare_syntax,
    render_syntax,
    reset_syntax_evidence,
    syntax_error,
    syntax_ready,
    syntax_text,
    lookup_schema_tool,
)


RESULT_SCHEMA_VERSION = "1.3"
"""结果 jsonl 的 schema 版本号（与 spatial_records.RESULT_SCHEMA_VERSION 保持一致）。

正式产物一律带版本号：读取侧据此判断这份文件能不能直接解析，旧格式走一次性迁移并有异常
清单，**不在正式读取链路里长期靠猜字段**（D3）。改记录形状就升版本号。
1.1：顶层 id 由 `sentence_id-位置-替换` 改为 `源行号-第几个目标词位置-第几个替换句`。
1.2：id 最前面加来源文档编号，变成
`来源文档编号-源行号-第几个目标词位置-第几个替换句`；source 块新增 source_document_no。
（迁移脚本见 migrate_result_ids.py）。
1.3：正式 pair / synonym / all_in_one 共用身份与来源字段，必有 annotation_mode；
synonym 的特征与图式准入为 not_applicable。仅迁移 id 不会升级结果契约版本。"""


__all__ = [
    "ALTER_REPLACEMENTS_KEY",
    "ALTER_RULES_FILE",
    "ALTER_WORDS_KEY",
    "CONFIG_DIR",
    "CONFIG_PROMPT_FILES",
    "CORPUS_TYPE_ALIASES",
    "CORPUS_TYPE_CORPORA",
    "CORPUS_TYPE_DIRS",
    "DEFAULT_CORPUS_TYPE",
    "FEATURE_CLASSES_FILE",
    "FEATURE_VALUE_ALIASES",
    "FOCUS_SOURCE_ALTER",
    "GROUNDING_BLOCK_KEY",
    "GROUNDING_BLOCK_KEYS",
    "JUDGE_CELLS",
    "JUDGE_CELL_ALIASES",
    "JUDGE_CELL_DIFFERENT",
    "JUDGE_CELL_LLM",
    "JUDGE_CELL_SAME",
    "JUDGE_ILLEGAL_SHOWN",
    "JUDGE_NO_SCHEMA",
    "JUDGE_TABLE_FILE",
    "PAIR_CSV_COLUMNS",
    "RESULT_REQUIRED_FIELDS",
    "RESULT_SCHEMA_VERSION",
    "SCHEMA_TABLE_FILE",
    "SOURCE_DOCUMENT_KEYS",
    "TABLE_FILES",
    "WORDS_KEY",
    "_CONFIG_METADATA_CACHE",
    "_CONFIG_METADATA_CACHE_MAX",
    "_CONFIG_METADATA_LOCK",
    "_PROJECT_ROOT",
    "_SYNTAX_EVIDENCE",
    "_SYNTAX_LOCK",
    "_as_list",
    "_cache_for",
    "_caches",
    "_caches_lock",
    "_clear_config_identity_cache",
    "_config_dir",
    "_config_identity",
    "_csv_cell",
    "_dig",
    "_evict_profile_metadata",
    "_evict_profile_metadata_locked",
    "_expand_feature_value",
    "_focus_entry",
    "_focus_vocab_cached_for",
    "_group_words",
    "_judge_cell_symbol",
    "_judge_diagonal",
    "_judge_label",
    "_judge_table_from_rows",
    "_live_load_focus_vocab",
    "_match_features",
    "_method_family",
    "_narrowed_groups",
    "_numbered_entries",
    "_pick_focus_words",
    "_profile_language",
    "_raw_span_pair",
    "_record_family",
    "_record_source_blocks",
    "_render_cached_syntax",
    "_sampled_words",
    "_schema_alternatives",
    "_schema_count",
    "_syntax_evidence_key",
    "_syntax_kind",
    "_table_path",
    "_validate_group_words",
    "_validate_rule_words",
    "_validate_schema_match",
    "_with_grounding",
    "alter_sentence",
    "append_jsonl",
    "build_output_path",
    "cache_ready",
    "candidate_key",
    "clear_config_identity_cache",
    "collect_span",
    "config",
    "config_path",
    "config_prompt_path",
    "content_hash",
    "default_corpus_filename",
    "filter_funcs",
    "find_word_groups",
    "focus_kind",
    "focus_vocab_spec",
    "format_match",
    "is_schema_name",
    "iter_jsonl",
    "join_slice",
    "load_alter_rules",
    "load_feature_classes",
    "load_focus_vocab",
    "load_json5",
    "load_judge_table",
    "load_schema_table",
    "lookup_judgement",
    "lookup_schema",
    "lookup_schema_tool",
    "make_parse_sentence_tool",
    "normalize",
    "normalize_corpus_type",
    "pair_raw_consistency",
    "pair_raw_sentence",
    "pairs_csv_path",
    "parse_sentence",
    "parse_sentence_text",
    "pick_focus_word",
    "pick_focus_words",
    "pick_word_info",
    "prefill_ltp",
    "prepare_corpus_record",
    "prepare_selected_records",
    "prepare_syntax",
    "raw_sentence",
    "raw_span_for_focus",
    "read_corpus",
    "read_jsonl",
    "record_document_no",
    "record_line_no",
    "record_tokens",
    "render_schema_candidates",
    "render_syntax",
    "replace_raw",
    "replacement_focus_word",
    "reset_syntax_evidence",
    "schema_candidates",
    "schema_forms",
    "schema_group_key",
    "select_grounding",
    "select_screening",
    "sentence_id",
    "sentence_screening",
    "sentence_span",
    "source_document_id",
    "source_value",
    "syntax_error",
    "syntax_ready",
    "syntax_text",
    "v3_focus_words",
    "validate_alter_rules",
    "validate_result_record",
    "validate_schema_table",
    "word_sampler",
    "write_jsonl",
    "write_pairs_csv",
]


def _cache_for(corpus_type: str | None = None) -> SentenceTaskCache:
    """按配置身份取句法缓存（兼容原入口，尊重对 SentenceTaskCache 的 monkeypatch）。"""
    return _spatial_identity._cache_for(corpus_type, cache_cls=SentenceTaskCache)


def __getattr__(name: str):
    """兼容旧代码的 `st._cache`：真正取用时才建默认（方位词）缓存

    不在模块导入期实例化，避免只跑趋向动词的进程也去读方位词的 split_rules.json5。
    """
    if name == "_cache":
        return _cache_for(DEFAULT_CORPUS_TYPE)
    if name == "_SYNTAX_WARNED":
        return _spatial_syntax._SYNTAX_WARNED
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    # 纯规则部分的冒烟测试：不调 LLM，也不需要 GPU
    demo_slice = ["在", "硬件", "上", "说", ",", "它", "将", "涉及", "到", "参数", "设置", "。"]
    demo_info = {"index": 2, "word": "上", "children": [{"index": 1, "word": "硬件"}]}
    demo_rules = {
        "groups": [
            {"words": ["上", "中", "里"], "replacements": ["上", "中", "里"]},
            {"words": ["前", "后"], "replacements": ["前", "后"]},
        ]
    }

    # 关注词：两份词表 + 三级回落（sampled_word -> 按词表 walk match_tree -> match_tree[0]）
    print(f"关注词表：{ {kind: len(words) for kind, words in load_focus_vocab().items()} }")
    demo_records = [
        # 抽样的语料：sampled_word 直接给答案（趋向动词在子节点里，根节点是搭配动词 走）
        {
            "sentence": ["他", "走", "进", "村子", "。"],
            "filter_methods": ["root", "manner_verb_one_complement"],
            "match_tree": [{"index": 1, "word": "走", "children": [{"index": 2, "word": "进"}]}],
            "sampled_word": "进",
        },
        # 未抽样的语料：按词表 walk（方位词就是根节点）
        {
            "sentence": ["在", "硬件", "上", "说", "。"],
            "filter_methods": ["root", "locality_phrase"],
            "match_tree": [{"index": 2, "word": "上", "children": [{"index": 1, "word": "硬件"}]}],
        },
        # 一个目标词都没匹配上：回落到 match_tree[0] 的搭配动词，此时 kind 是空串（不猜）
        {
            "sentence": ["他", "带", "着", "书", "。"],
            "filter_methods": ["root", "accompany_verb_two_complement"],
            "match_tree": [{"index": 1, "word": "带", "children": [{"index": 3, "word": "书"}]}],
        },
        # 同一个词在搭配动词前后各出现一次：取排在动词之后的那个（族收窄挡不住这一类）
        {
            "sentence": ["然后", "我们", "在", "上", "撒", "上", "盐", "。"],
            "filter_methods": ["root", "cause_verb_one_complement"],
            "match_tree": [{"index": 4, "word": "撒", "children": [{"index": 3, "word": "上"}, {"index": 5, "word": "上"}]}],
        },
    ]
    for record in demo_records:
        print(f"  {join_slice(record['sentence'])} -> {pick_focus_word(record)}")
    print(f"  破平局（「上」两张表都收）：locality 规则 {focus_kind('上', ['locality_phrase'])}；"
          f"direction 规则 {focus_kind('上', ['direction_verb_as_center'])}")

    print(f"原句: {join_slice(demo_slice)}")
    print(f"收「上」的组: {json.dumps(find_word_groups('上', demo_rules), ensure_ascii=False)}")
    print(f"收「里面」的组: {find_word_groups('里面', demo_rules)}")

    new_slices, detail = alter_sentence(demo_slice, demo_info, demo_rules)
    print(f"待选句 {len(new_slices)} 个：")
    for index, (candidate, new_slice) in enumerate(zip(detail["candidates"], new_slices, strict=False)):
        print(
            f"  [{index}] {join_slice(new_slice)}"
            f"（{candidate['replacement']}，来自 {candidate['source']}：{'、'.join(candidate['group'])}）"
        )

    # 显式指定替换词时只出一个待选句，便于验证规则表外的用法
    new_slices, detail = alter_sentence(demo_slice, {**demo_info, "replacement": "里"}, demo_rules)
    print(f"指定替换词后: {[join_slice(s) for s in new_slices]}（applied={detail['applied']}）")

    # 空表（显式传入）不得凭空造出待选句——默认那张表读的是 config_files/localization/
    # alter_rules.json5，本地已填内容，跑它验不出空表行为
    new_slices, detail = alter_sentence(demo_slice, demo_info, {})
    print(f"空表（显式传入）: 待选句 {len(new_slices)} 个（applied={detail['applied']}）：{detail['reason']}")

    # schema 查表：先按关注词收窄、再按特征匹配（多组条件是「或」，多值特征是「任一」）
    configured = load_schema_table()
    print(
        f"  实际配置（{SCHEMA_TABLE_FILE.parent.name}/{SCHEMA_TABLE_FILE.name}）："
        f"{len(schema_candidates(configured))} 条图式，"
        f"{len(configured.get('schemas') or {})} 个词条"
    )
    demo_table = {
        "schemas": {
            "外": {
                # 词形写在自己这一组的 words 里（与编号同级）：外面/外边/外头 都归「外」这一类，
                # 名字仍用组名（外1），判定表因此只需按类写一份
                "words": ["外", "外面", "外边", "外头"],
                "1": {
                    "description": "目标物在参照物外部、与之贴近或邻近",
                    "match": [
                        {"area": ["[-容器内]"], "distance": ["[+紧连]"]},
                        {"area": ["[-容器内]"], "distance": ["[+近]"]},
                    ],
                },
                "2": {
                    "description": "目标物在参照物外部、相距很远",
                    "match": [{"area": ["[-容器内]"], "distance": ["[+远]"]}],
                },
            },
            "上": {"1": {"description": "方位短语表处所", "match": {"area": ["[+边界内]"]}}},
        }
    }
    near = {"area": ["[-容器内]"], "distance": ["[+近]"]}
    multi = {**near, "distance": ["[+近]", "[+远]"]}
    print(f"  「外」+ 距离[+近] -> {lookup_schema(near, demo_table, {'word': '外'})[0]}")
    print(f"  「外」+ 多值特征 距离[+近,+远] -> {lookup_schema(multi, demo_table, {'word': '外'})[0]}")
    print(f"  「上」+ 同一组特征（被关注词排除）-> {lookup_schema(near, demo_table, {'word': '上'})[1]}")
    print(f"  「外面」经 words 归入「外」-> {sorted(schema_candidates(demo_table, {'word': '外面'}))}"
          f"，组名 {schema_group_key(demo_table, {'word': '外面'})}")
    print(f"  「桌面」不在任何 words 里 -> {schema_candidates(demo_table, {'word': '桌面'})}"
          f"，组名 {schema_group_key(demo_table, {'word': '桌面'})}")
    print(f"  没有关注词时不收窄 -> {lookup_schema({**near, 'area': ['[+边界内]']}, demo_table)[0]}")
    judge_rows = [
        ["", "位移-进入", "位移-离开", "未判出"],
        ["位移-进入", "", "", "○"],
        ["位移-离开", "", "", ""],
        ["未判出", "", "○", ""],
    ]
    judge_table = _judge_table_from_rows(judge_rows)
    print(f"  判定表：{judge_table['labels']}，已填 {judge_table['filled']} 格，问题 {judge_table['problems']}")
    for a, b in (("位移-进入", "位移-进入"), ("位移-进入", "位移-离开"), ("未判出", "未判出"), ("位移-离开", "未判出"), ("位移-离开", "位移-离开")):
        same, detail = lookup_judgement(a, b, judge_table)
        print(f"    {a} × {b} -> same={same} source={detail['source']} cell={detail['cell']!r}")
