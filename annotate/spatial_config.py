# encoding: utf8
"""空间语义流水线的配置路径与规则表读取。

本模块只负责配置根路径、按语料类型解析表路径，以及三张 JSON5 规则表
（替换规则、语义特征类别、schema 表）的读取；判定表（CSV）在
spatial_judge_csv，schema 匹配与校验在 spatial_schema。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import json5

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils.settings import config
from utils.corpus.corpus_metadata import (
    CORPUS_TYPE_DIRS,
    default_corpus_filename,
    normalize_corpus_type,
)
from extract import word_sampler


_PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = _PROJECT_ROOT / "config_files"


def _config_dir() -> Path:
    """当前项目根的 config_files（支持测试或嵌入时切换 config._PROJECT_ROOT）。"""
    return Path(config._PROJECT_ROOT) / "config_files"
"""四张规则表的根目录；每类语料一张同名子目录（见 CORPUS_TYPE_DIRS）"""

TABLE_FILES: dict[str, tuple[str, str]] = {
    # 逻辑表名 -> (模块子目录, 文件名)。"" 表示放在语料类型目录根部（跨模块共用）。
    # 替换规则同时被 replace 与 annotate 读取，因此上移为跨模块文件；
    # 其余三张标注表只属 annotate。
    "alter_rules": ("", "alter_rules.json5"),
    "feature_classes": ("annotate", "feature_classes.json5"),
    "schema_table": ("annotate", "schema_table.json5"),
    "judge_table": ("annotate", "judge_table.csv"),
}
"""本流水线读的四张表；值是「模块子目录 + 文件名」（单一真源）"""

CORPUS_TYPE_CORPORA: dict[str, str] = {
    # 配置目录名 -> 该目录的默认语料文件名（results/ 下）；键是规范目录名。
    "localization": default_corpus_filename("localization"),
    "direction": default_corpus_filename("direction"),
}
"""内置配置目录的默认输入文件（spatial_runner 不给 --corpus 时用）"""

# 内置目录的两处真源必须一致；自定义配置目录不要求登记在这两张表里。
assert set(CORPUS_TYPE_CORPORA) == set(CORPUS_TYPE_DIRS), (
    "语料类型两处真源对不上：CORPUS_TYPE_CORPORA 与 CORPUS_TYPE_DIRS"
)
assert set(CORPUS_TYPE_CORPORA.values()) <= set(word_sampler.CORPUS_SPECS), (
    "CORPUS_TYPE_CORPORA 里的语料名不在 word_sampler.CORPUS_SPECS 里（文件名写错了？）"
)


def focus_vocab_spec(corpus_type: str | None = None) -> tuple[Path, tuple[str, ...] | None]:
    """返回配置目录自己的筛选规则路径与兼容取词表前缀。

    只解析该配置目录下的 ``extract/dependency_rules.json5``，绝不读取其他配置目录
    或旧 ``*_expressions.json5``。
    """
    kind = normalize_corpus_type(corpus_type)
    path = _config_dir() / kind / "extract" / "dependency_rules.json5"
    return Path(path), None


def config_path(table: str, corpus_type: str | None = None) -> Path:
    """四张规则表的路径：config_files/<语料类型目录>/<模块子目录>/<文件名>

    Args:
        table (str): TABLE_FILES 的键（alter_rules / feature_classes / schema_table / judge_table）
        corpus_type (str | None): 语料类型（中文名或别名）；None/空 = DEFAULT_CORPUS_TYPE

    Returns:
        Path: 只拼路径、不检查存在性——缺表按空表跑，由跑批入口在启动时逐张打印并告警
    """
    if table not in TABLE_FILES:
        raise ValueError(f"没有名为 {table!r} 的表；可用：{'、'.join(TABLE_FILES)}")
    module_dir, filename = TABLE_FILES[table]
    base = _config_dir() / normalize_corpus_type(corpus_type)
    return base / module_dir / filename if module_dir else base / filename


CONFIG_PROMPT_FILES: dict[str, str] = {
    # 逻辑名 -> 文件名。与提取判据同为跨模块文件，放在语料类型目录根部（见 CORPUS_TYPE_DIRS）
    "reality": "extractable.txt",
}
"""与提取判据同放在 config_files/<语料类型>/ 根部的**提示语**（目前只有 reality_agent 这一份）

为什么不进 system_prompt/annotate/（其余标注提示语都在那儿）：判据随词类不同——方位词要挡的是
「会上/意义上/三天内」这类引申与时间用法，趋向动词要挡的是「笑起来/看出来/走出困境」
这类时体、结果与比喻用法，两类词的判据不是一回事。与四张表同一个目录、同一套按类型分组的
口径，改一类的标准碰不到另一类。它同时是筛选模板 ``{{extractable}}`` 的注入源，
文件名的含义就是「这个待提取的词能不能被提取」。读与报错见 prompt_reading.read_prompt_path。
"""


def config_prompt_path(name: str, corpus_type: str | None = None) -> Path:
    """config_files/<语料类型目录>/ 根部的提示语路径（口径与 config_path 一致：只拼路径、不查存在性）

    Args:
        name (str): CONFIG_PROMPT_FILES 的键
        corpus_type (str | None): 语料类型（中文名或别名）；None/空 = DEFAULT_CORPUS_TYPE

    Returns:
        Path: 文件不在时的报错由 utils.prompt_reading.read_prompt_path 负责（它会列出同目录下现有哪些 .txt）
    """
    if name not in CONFIG_PROMPT_FILES:
        raise ValueError(f"没有名为 {name!r} 的配置目录提示语；可用：{'、'.join(CONFIG_PROMPT_FILES)}")
    return _config_dir() / normalize_corpus_type(corpus_type) / CONFIG_PROMPT_FILES[name]


ALTER_RULES_FILE = config_path("alter_rules")
"""替换规则表：原词 -> 候选替换词（默认类型即方位词那张）

注意它**不再是 load_alter_rules 的默认值**（那个函数的默认值在调用时按语料类型解析，见 config_path）。
保留这个名字只为文档、命令行 help 与外部引用；路径真源是 config_path。
语义与旧版不同：过去它指向一个不存在的根文件（等价于不改写），现在指向方位词的实表。
"""
FEATURE_CLASSES_FILE = config_path("feature_classes")
"""语义特征类别表：特征类别的定义（默认类型即方位词那张，同上不再作 load_* 的默认值）"""
SCHEMA_TABLE_FILE = config_path("schema_table")
"""schema 表：语义特征组合 -> schema（默认类型即方位词那张）"""
JUDGE_TABLE_FILE = config_path("judge_table")
"""判定表：两个 schema -> 意义是否相同（默认类型即方位词那张）

四张表里唯一的 CSV（judge_table.csv）：首行首列是 schema 名、格子写结论符号，格式与匹配
规则见 load_judge_table。改成矩阵是为了能逐格声明「这一对手工裁定」还是「交 LLM」——
旧版 JSON5 的 same: true/false 只有两档，想表达「交 LLM」只能不写，与「忘了写」分不开。
"""


def load_json5(path: str | Path) -> Any:
    """读 json5 配置文件（支持注释与尾逗号）"""
    with open(path, "r", encoding="utf-8") as f:
        return json5.load(f)


def _table_path(path: str | Path | None, table: str, corpus_type: str | None) -> Path:
    """四张表的路径：显式给的 path 优先，否则按语料类型解析（见 config_path）

    默认值刻意不写成 `path=常量`：那样在 import 时就把路径绑死成方位词那张，忘了传类型的
    趋向动词调用会静默读错表——正是「按类型分组」要消灭的东西。
    """
    return Path(path) if path is not None else config_path(table, corpus_type)


def load_alter_rules(path: str | Path | None = None, *, corpus_type: str | None = None) -> dict:
    """读替换规则表，文件不存在时返回空表（等价于“不改写”）

    表形如 {"groups": [{"words": ["上", "中", "里"], "replacements": ["中", "里"]}, ...]}：
    groups 是一串组，每组是一个对象，两个字段各管一件事——

    - words：命中这一组的关注词（关注词是其中之一，本组的规则才生效）；
    - replacements：要换成的词，逐个替换原句 index 处的 token，**排除关注词本身**。

    一个词可以出现在多组里，各组产出的替换词并集去重（先出现的组优先）。
    表填得不对由 validate_alter_rules 在构造 agent 时当场报（见 AlterAgent）。

    Args:
        path (str | Path | None): 显式表路径；None 时按 corpus_type 解析
        corpus_type (str | None): 语料类型（中文名或别名）；None = DEFAULT_CORPUS_TYPE
    """
    path = _table_path(path, "alter_rules", corpus_type)
    if not path.exists():
        return {"groups": []}
    return load_json5(path) or {"groups": []}


def load_feature_classes(path: str | Path | None = None, *, corpus_type: str | None = None) -> list[dict]:
    """读语义特征类别表，返回其中已填写 key 的类别列表。

    返回空列表表示该类语料的特征类别尚未定义，此时 feature_agent 退化为让模型自由抽取特征。
    """
    path = _table_path(path, "feature_classes", corpus_type)
    if not path.exists():
        return []
    classes = (load_json5(path) or {}).get("classes", [])
    return [c for c in classes if isinstance(c, dict) and c.get("key")]


def load_schema_table(path: str | Path | None = None, *, corpus_type: str | None = None) -> dict:
    """读 schema 表，文件不存在时返回空表（查表必然未命中，走 LLM 兜底）

    表按**词条**分组，一个词条下挂若干编号的图式，schema 名就是「组名 + 编号」：
        {"schemas": {"<组名>": {"words": ["<词形>", ...],
                                "<编号>": {"description": "...", "match": [...]}}}}
    组名是这一类的代表词形；words（可省，与编号同级）列出这一类还覆盖哪些词形，两者合起来
    决定收窄（见 _narrowed_groups）：关注词落在 {组名} ∪ words 里就归这一组。没写 words 的
    词条只认与组名逐字相等的关注词。同形词（「上」既是方位词也是趋向动词）在各自的类型目录里
    各收各的词条，靠 match 与 description 区分用法——这是把表按语料类型分组的另一个理由。
    """
    path = _table_path(path, "schema_table", corpus_type)
    if not path.exists():
        return {"schemas": {}}
    return load_json5(path) or {"schemas": {}}
