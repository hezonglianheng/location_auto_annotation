# encoding: utf8
"""新建受支持配置文件时使用的默认骨架。

骨架必须能通过项目现有加载器的校验；否则用户点“新建”后无法保存。新建配置
目录的空白模板是例外：它只放入未填写的骨架，明确提示“尚未就绪”，不伪造
可直接运行的锚点词或业务规则。
"""

from __future__ import annotations

import json
from typing import Any

from config_editor.types import FileSpec


def _json5_text(value: Any) -> str:
    """JSON 是 JSON5 的子集；统一用 4 空格缩进和 LF 换行。"""
    return json.dumps(value, ensure_ascii=False, indent=4) + "\n"


def _json5_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


_SPLIT_TEMPLATE: dict[str, Any] = {
    "enabled": True,
    "exact_splits": [],
    "suffix_rules": [],
    "protected_words": [],
    "suffix_exclude": [],
}


def _dependency_template() -> dict[str, Any]:
    """一个最小但可编译的依存规则，避免“新建后立即校验失败”。"""
    return {
        "anchors": {"upos": [], "xpos": []},
        "backends": {
            "stanza": {
                "rules": [
                    {
                        "id": "new_rule",
                        "variants": [
                            {
                                "id": "new_variant",
                                "pattern": [
                                    {"RIGHT_ID": "anchor", "RIGHT_ATTRS": {}},
                                    {
                                        "LEFT_ID": "anchor",
                                        "REL_OP": ">",
                                        "RIGHT_ID": "figure",
                                        "RIGHT_ATTRS": {"DEP": "nsubj"},
                                    },
                                ],
                                "roles": {
                                    "figure": {"node": "figure", "required": True},
                                    "ground": {"node": None, "required": False},
                                    "event": {"node": None, "required": False},
                                },
                            }
                        ],
                    }
                ]
            }
        },
    }


def _lexeme_template() -> dict[str, Any]:
    return {
        "version": 1,
        "concepts": {
            "physical": {
                "omw": {"roots": [{"lemma": "physical_entity", "pos": "n"}]},
            }
        },
        "roles": {
            "figure": {"enabled": True, "any_of": ["physical"]},
            "ground": {"enabled": False},
            "event": {"enabled": False},
        },
    }


def profile_config_text(name: str, language: str) -> str:
    """生成新建配置目录的 ``config.json5`` 正文。"""
    return (
        "// 配置目录元数据：目录名是配置标识；这里只放显示名和语言。\n"
        "{\n"
        f"    display_name: {_json5_string(name)},\n"
        f"    language: {_json5_string(language)},\n"
        "}\n"
    )


def blank_profile_files(name: str, language: str) -> dict[str, str]:
    """空白配置目录的受支持文件模板（键为相对配置目录的 POSIX 路径）。

    不包含可选的 ``extract/split_rules.json5``；不复制共享 ``system_prompt/``；
    不预置任何可运行的锚点词或业务规则。
    """
    return {
        "config.json5": profile_config_text(name, language),
        "alter_rules.json5": (
            "// 替换规则空模板：请在 groups 中填写 words / replacements。\n"
            "{\n"
            "    groups: [],\n"
            "}\n"
        ),
        "extractable.txt": "",
        "extract/vocab.json5": "// 锚点词表空模板：请填入至少一个目标词形。\n[]\n",
        "extract/dependency_rules.json5": (
            "// 依存规则空模板：请先填写 anchors，再为所需后端添加规则；"
            "当前尚未就绪。\n"
            "{\n"
            "    anchors: {\n"
            "        upos: [],\n"
            "        xpos: [],\n"
            "    },\n"
            "    backends: {},\n"
            "}\n"
        ),
        "extract/role_lexeme.json5": _json5_text(
            {
                "version": 1,
                "concepts": {
                    "physical": {
                        "omw": {"roots": [{"lemma": "physical_entity", "pos": "n"}]},
                    }
                },
                "roles": {
                    "figure": {"enabled": False, "any_of": []},
                    "ground": {"enabled": False},
                    "event": {"enabled": False},
                },
            }
        ),
        "annotate/feature_classes.json5": '// 语义特征类别空模板\n{\n    classes: [],\n}\n',
        "annotate/feature_examples.json5": "// 语义特征示例空模板\n[]\n",
        "annotate/schema_table.json5": '// schema 表空模板\n{\n    schemas: {},\n}\n',
        "annotate/schema_examples.json5": "// schema 示例空模板\n[]\n",
        "annotate/judge_examples.json5": "// 判定示例空模板\n[]\n",
        "annotate/judge_table.csv": (
            "# 判定表空模板：首行首列是 schema 名，格式见 config_files/<配置目录>/annotate/judge_table.csv 说明。\n"
            ",未判出\n"
        ),
    }


def template_text(spec: FileSpec) -> str:
    """返回该槽位的默认正文；prompt 默认空正文。"""
    if spec.kind == "split":
        return _json5_text(_SPLIT_TEMPLATE)
    if spec.kind == "dependency":
        return _json5_text(_dependency_template())
    if spec.kind == "lexeme":
        return _json5_text(_lexeme_template())
    if spec.kind == "config":
        return profile_config_text("新配置", "cmn")
    if spec.kind == "vocab":
        return "[]\n"
    if spec.kind == "alter":
        return '{\n    "groups": [],\n}\n'
    if spec.kind == "annotate_json":
        if spec.filename == "feature_classes.json5":
            return '{\n    "classes": [],\n}\n'
        if spec.filename == "schema_table.json5":
            return '{\n    "schemas": {},\n}\n'
        return "[]\n"
    if spec.kind == "csv":
        return "# 判定表空模板\n,未判出\n"
    if spec.kind == "prompt":
        return ""
    raise ValueError(f"未知配置类型：{spec.kind!r}")
