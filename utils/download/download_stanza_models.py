"""下载当前 Stanza 模型到项目内的 ``stanza_models/``。

默认语言取 ``config.STANZA_LANG``（``zh-hans``），目录取
``config.STANZA_MODEL_DIR``（``stanza_models/``），处理器与 ``extract`` 新链路一致
（tokenize/pos/lemma/depparse）。模型已齐全时不会重复下载；``--refresh-resources``
会先刷新共享的 resources.json，再补齐/校验当前语言模型。

示例：
    python -m utils.download.download_stanza_models
    python -m utils.download.download_stanza_models --lang zh-hans --model-dir stanza_models
    python -m utils.download.download_stanza_models --refresh-resources
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if __package__ in (None, "") and str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from utils.settings import config
from utils.corpus import language_check
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m utils.download.download_stanza_models",
        description=__doc__.split("\n\n")[0],
    )
    parser.add_argument(
        "--lang",
        default=None,
        help="Stanza 语言代码（如 zh-hans、ja）；给出时同样启用下载前语言校验。"
        f"省略时取 --language 的语言，二者都省略则取 {config.STANZA_LANG}",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="语料语言（ISO 639-1/2/3、BCP 47 或项目别名，如 cmn、zho、chi、zh-Hant、en、ja）；"
        "据此确定 Stanza 语言并启用下载前校验。与 --lang 同时给出时必须一致，"
        "不一致直接报错",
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
        language = args.lang
        expected_language = None
        if args.language:
            expected = language_check.stanza_language_code(args.language)
            if args.lang:
                try:
                    requested = language_check.stanza_language_code(args.lang)
                except ValueError:
                    requested = None
                if requested is None or requested != expected:
                    raise ValueError(
                        f"--language {args.language!r} 与 --lang {args.lang!r} "
                        f"指向不同语言（{expected} / {args.lang}）；请只保留一个，或让二者一致"
                    )
            language = expected
        elif language:
            # --lang 也接受项目已知别名；未知代码交给清单校验。
            try:
                language = language_check.stanza_language_code(language)
            except ValueError:
                pass
        else:
            # 未给任何语言参数时沿用 config.STANZA_LANG；此时不启用显式语言校验。
            language = config.STANZA_LANG
        if args.language or args.lang:
            expected_language = language
        directory = ensure_stanza_models(
            language,
            args.model_dir,
            args.package,
            refresh_resources=args.refresh_resources,
            expected_language=expected_language,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(f"Stanza 模型已就绪：{directory}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
