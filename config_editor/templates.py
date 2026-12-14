# encoding: utf8
"""新建受支持配置文件时使用的默认骨架。

骨架必须能通过项目现有加载器的校验；否则用户点“新建”后无法保存。
"""

from __future__ import annotations

import json
from typing import Any

from config_editor.types import FileSpec


def _json5_text(value: Any) -> str:
    """JSON 是 JSON5 的子集；统一用 4 空格缩进和 LF 换行。"""
    return json.dumps(value, ensure_ascii=False, indent=4) + "\n"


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


def template_text(spec: FileSpec) -> str:
    """返回该槽位的默认正文；prompt 默认空正文。"""
    if spec.kind == "split":
        return _json5_text(_SPLIT_TEMPLATE)
    if spec.kind == "dependency":
        return _json5_text(_dependency_template())
    if spec.kind == "lexeme":
        return _json5_text(_lexeme_template())
    if spec.kind == "prompt":
        return ""
    raise ValueError(f"未知配置类型：{spec.kind!r}")
