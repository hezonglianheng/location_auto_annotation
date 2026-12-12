"""下载 spaCy 中文模型到项目内的 ``spacy_models/``。

默认下载 ``zh_core_web_sm``。脚本把官方 wheel 中的模型数据目录解压到
``spacy_models/<模型名>/``，再交给 ``spacy.load(目录)`` 使用；不会把模型安装进
当前 Python 环境。已存在完整模型时直接复用，``--force`` 可强制重下。

示例：
    python download_spacy_models.py
    python download_spacy_models.py --model zh_core_web_sm --model-dir spacy_models
    python download_spacy_models.py --wheel ./zh_core_web_sm-3.8.0-py3-none-any.whl
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import config


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--model",
        default=None,
        help=f"spaCy 模型名，默认按 --language 或 {config.SPACY_MODEL} 推断",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="语料语言（ISO 639-3：cmn/eng/jpn，也接受 zh/en/ja）；用于选择默认模型",
    )
    parser.add_argument(
        "--model-dir",
        default=config.SPACY_MODEL_DIR,
        help=f"模型存放目录，默认 {config.SPACY_MODEL_DIR}",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="模型版本；省略时按当前 spaCy 版本查询官方兼容表",
    )
    parser.add_argument(
        "--wheel",
        default=None,
        help="本地模型 wheel 路径（离线安装时使用，跳过版本查询和联网下载）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="即使目标目录已存在完整模型也重新下载/替换",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from syntax_backend.model_downloads import ensure_spacy_model

    model = args.model
    if not model:
        model = (
            config.language_profile(args.language).spacy_model
            if args.language
            else config.SPACY_MODEL
        )
    try:
        directory = ensure_spacy_model(
            model,
            args.model_dir,
            force=args.force,
            version=args.version,
            wheel=args.wheel,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(f"spaCy 模型已就绪：{directory}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
