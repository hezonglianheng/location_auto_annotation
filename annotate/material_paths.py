# encoding: utf8

"""标注阶段实际读取的材料路径（轻量、无 LTP/torch 依赖）。

只做路径枚举，不加载配置内容。annotate、pipeline 与路径预检共用这一份口径，
防止 --sync-cache / --batch-cache 指到配置表或提示语时把它们当成可清空的缓存。
"""

from pathlib import Path

from utils.corpus.corpus_metadata import PROFILE_METADATA_FILENAME, normalize_corpus_type

_PROJECT_ROOT = Path(__file__).resolve().parents[1]

MODEL_CONFIG_DIRNAME = "model_config"
"""模型配置所在目录名（本文件保持轻量：只拼路径，不导入 keyring / agents）"""

MODEL_CONFIG_FILENAMES = ("models.json", "api_keys.json")
"""要保护的模型配置文件名：新的公开配置 + 迁移前的旧明文配置"""


def annotation_material_paths(
    corpus_type: str | None, *, root: str | Path | None = None
) -> tuple[Path, ...]:
    """返回本语料类型标注会读取的配置表、示例与提示语文件。

    目录不存在时返回空表；只列**现存文件**，避免把不存在的路径误报成输入。
    """
    base = Path(root) if root is not None else _PROJECT_ROOT
    suffix = normalize_corpus_type(corpus_type)
    type_dir = base / "config_files" / suffix
    paths: list[Path] = []

    # 本类型下的标注表与提取配置各占一个模块子目录。
    for module in ("annotate", "extract"):
        module_dir = type_dir / module
        if module_dir.is_dir():
            paths.extend(sorted(item for item in module_dir.iterdir() if item.is_file()))

    # 类型目录根部的跨模块文件与配置元数据：config.json5 说明该配置目录的身份，
    # alter_rules.json5 供 replace+annotate、extractable.txt 供 extract+annotate，
    # 同样是只读输入；显式点名，避免把无关备份一起保护。
    for name in (PROFILE_METADATA_FILENAME, "alter_rules.json5", "extractable.txt"):
        candidate = type_dir / name
        if candidate.is_file():
            paths.append(candidate)

    prompt_dir = base / "system_prompt" / "annotate"
    if prompt_dir.is_dir():
        paths.extend(sorted(prompt_dir.rglob("*.txt")))

    extract_dir = base / "system_prompt" / "extract"
    if extract_dir.is_dir():
        paths.extend(sorted(extract_dir.glob("judgement_criteria.txt")))

    # 模型配置文件同样是只读输入：`--batch-cache` / `--sync-cache` 指到它时必须
    # 在截断前被识别出来（实际是否配置由 load_model_config 决定，这里只列现存文件）。
    # 新配置不含密钥、可入库；旧的 api_keys.json 只在迁移前存在，同样要保护。
    for name in MODEL_CONFIG_FILENAMES:
        candidate = base / MODEL_CONFIG_DIRNAME / name
        if candidate.is_file():
            paths.append(candidate)

    return tuple(dict.fromkeys(paths))
