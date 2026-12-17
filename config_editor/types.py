# encoding: utf8
"""配置编辑器共享的轻量数据类型。

本模块只依赖标准库：``--help`` 与文件仓库不应因导入类型而加载 NiceGUI、spaCy
或任何 NLP 依赖。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class FileSpec:
    """一个受支持的配置文件槽位（与配置目录无关）。"""

    module: str
    """逻辑归属模块：extract / annotate。"""

    filename: str
    """实际文件名。"""

    kind: str
    """编辑器类型：JSON5 表单 / JSON5 源码 / 纯文本 / CSV 矩阵。"""

    at_type_root: bool = False
    """为 True 时实际路径在 ``config_files/<配置目录>/`` 根部，而不是模块子目录。"""


@dataclass(frozen=True)
class FileKey:
    """配置目录标识 + 文件槽位，构成一个可编辑文件的唯一键。"""

    corpus_type: str
    """配置目录名（config_files 下的目录名）；旧中文/英文别名由仓库层规范化。"""

    spec: FileSpec

    @property
    def module(self) -> str:
        return self.spec.module

    @property
    def filename(self) -> str:
        return self.spec.filename

    @property
    def kind(self) -> str:
        return self.spec.kind

    @property
    def at_type_root(self) -> bool:
        return self.spec.at_type_root


@dataclass(frozen=True)
class FileEntry:
    """目录树中展示的一个文件槽位。"""

    key: FileKey
    path: Path
    exists: bool


SUPPORTED_SPECS: tuple[FileSpec, ...] = (
    FileSpec("root", "config.json5", "config", at_type_root=True),
    FileSpec("root", "alter_rules.json5", "alter", at_type_root=True),
    FileSpec("extract", "extractable.txt", "prompt", at_type_root=True),
    FileSpec("extract", "vocab.json5", "vocab"),
    FileSpec("extract", "dependency_rules.json5", "dependency"),
    FileSpec("extract", "role_lexeme.json5", "lexeme"),
    FileSpec("extract", "split_rules.json5", "split"),
    FileSpec("annotate", "feature_classes.json5", "annotate_json"),
    FileSpec("annotate", "feature_examples.json5", "annotate_json"),
    FileSpec("annotate", "schema_table.json5", "annotate_json"),
    FileSpec("annotate", "schema_examples.json5", "annotate_json"),
    FileSpec("annotate", "judge_examples.json5", "annotate_json"),
    FileSpec("annotate", "judge_table.csv", "csv"),
)
"""本期支持编辑的文件白名单；顺序即前端树中的展示顺序。

共享的 ``system_prompt/`` 位于配置目录之外，不属于单个配置，因此不在白名单内。
"""

JSON5_KINDS = frozenset(
    {"config", "alter", "vocab", "split", "dependency", "lexeme", "annotate_json"}
)
"""需要按 JSON5 解析、校验与注释预览的文件类型。"""

CSV_KINDS = frozenset({"csv"})
"""按 CSV 矩阵编辑、同时保留原文结构的文件类型。"""

SOURCE_ONLY_KINDS = frozenset({"config", "alter", "vocab", "annotate_json"})
"""只提供源码入口（不提供表单）的 JSON5 文件类型。"""

MODULES: tuple[str, ...] = ("root", "extract", "annotate")
"""前端展示的模块层级。"""
