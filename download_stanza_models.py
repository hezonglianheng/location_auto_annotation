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
        default=None,
        help=f"Stanza 语言代码，默认按 --language 或 {config.STANZA_LANG} 推断",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="语料语言（ISO 639-3：cmn/eng/jpn，也接受 zh/en/ja）；给出时覆盖 --lang",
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

    language = args.lang
    if args.language:
        language = config.language_profile(args.language).stanza_code
    language = language or config.language_profile(None).stanza_code
    try:
        directory = ensure_stanza_models(
            language,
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
