"""下载当前 Stanza 模型到项目内的 ``stanza_models/``。

默认语言取 ``config.STANZA_LANG``（``zh-hans``），目录取
``config.STANZA_MODEL_DIR``（``stanza_models/``），处理器与 ``extract`` 新链路一致
（tokenize/pos/lemma/depparse）。模型已齐全时不会重复下载；``--refresh-resources``
会先刷新共享的 resources.json，再补齐/校验当前语言模型。

示例：
    python download_stanza_models.py
    python download_stanza_models.py --lang zh-hans --model-dir stanza_models
    python download_stanza_models.py --refresh-resources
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
        "--lang",
        default=config.STANZA_LANG,
        help=f"Stanza 语言代码，默认 {config.STANZA_LANG}",
    )
    parser.add_argument(
        "--model-dir",
        default=config.STANZA_MODEL_DIR,
        help=f"模型存放目录，默认 {config.STANZA_MODEL_DIR}",
    )
    parser.add_argument(
        "--package",
        default=config.STANZA_PACKAGE,
        help=f"Stanza package 名称，默认 {config.STANZA_PACKAGE}",
    )
    parser.add_argument(
        "--refresh-resources",
        action="store_true",
        help="下载前刷新模型目录共享的 resources.json",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from syntax_backend.model_downloads import ensure_stanza_models

    try:
        directory = ensure_stanza_models(
            args.lang,
            args.model_dir,
            args.package,
            refresh_resources=args.refresh_resources,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(f"Stanza 模型已就绪：{directory}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
