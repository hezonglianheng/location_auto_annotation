# encoding: utf8
"""extract 阶段 CLI 与实现共用的常量（只依赖标准库，供 --help 轻量加载）。"""

DEFAULT_FILTER_CONFIG = ""
"""筛选配置文件默认路径（留空表示交给 --corpus-type 解析）

旧默认值 filter_config.json5 在仓库里并不存在。现行规则文件位于
config_files/<配置目录>/extract/dependency_rules.json5；--corpus-type 与 -f 都省略时
sentence_extract 默认使用内置 localization 配置目录。"""

LEGACY_OUTPUT_NAME = "filtered_sentences.jsonl"
"""内置配置只运行一套规则、且未指定 -o 时的输出文件名（与历史行为一致）"""
