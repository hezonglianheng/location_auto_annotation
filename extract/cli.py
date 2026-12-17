# encoding: utf8
"""extract 的轻量 CLI：只导入标准库与配置常量，--help 不加载 LTP/torch。

参数解析成功后才会在这里导入 extract.sentence_extract 并执行业务流程。
"""

import argparse
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils.settings import config
from utils.corpus import language_check
from utils.corpus.corpus_metadata import CorpusTypeValue, raw_corpus_type
from extract.cli_constants import DEFAULT_FILTER_CONFIG, LEGACY_OUTPUT_NAME


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m extract",
        description="句子过滤器：从原句 JSONL 中筛出包含动趋式、方位词等语言现象的句子",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python -m extract input.jsonl -f config_files/direction/extract/dependency_rules.json5 --no-llm-screen\n"
            "  python -m extract input_dir -f config_files/localization/extract/dependency_rules.json5 "
            "-f config_files/direction/extract/dependency_rules.json5 -o multi -t results\n"
        ),
    )
    parser.add_argument("src_path", type=str, help="输入文件或目录路径；传目录时读取其中的 *.jsonl")
    parser.add_argument(
        "--corpus-type",
        type=CorpusTypeValue,
        default=None,
        help="配置目录名或历史别名（localization/方位词、direction/趋向动词，或 config_files 下的自定义目录名）；"
        "省略 -f 时按它选择 config_files/<目录>/extract/dependency_rules.json5，"
        "与 -f 都省略时默认 localization；与 -f 同时给出时必须是单套规则且目录一致",
    )
    parser.add_argument(
        "-f", "--filter_config_path", action="append", type=str, default=None,
        help="筛选配置文件路径，可重复传入（也可用逗号分隔）以同时运行多套规则；"
        "旧版本必须显式指定，现已可省略（默认按 --corpus-type，缺省 localization 定位）；"
        "也可显式传入 config_files/direction/extract/dependency_rules.json5（趋向动词）或 "
        "config_files/localization/extract/dependency_rules.json5（方位词）。"
        "旧 *_expressions.json5 与 --nlp-backend ltp 已移除",
    )
    parser.add_argument(
        "-v", "--vocab_config_path", action="append", type=str, default=None,
        help="初筛词表配置文件路径，可重复传入（也可用逗号分隔，取并集）；"
        "省略时从筛选配置自动推导",
    )
    parser.add_argument(
        "-t", "--tgt_path", type=str, default=".",
        help="输出目录路径，默认为当前目录（需已存在，程序不会自动创建）",
    )
    parser.add_argument(
        "-o", "--out_name", type=str, default=None,
        help=f"输出文件名；只有一套规则时即该文件名，多套规则时作为前缀（如 -o out 得到 out_规则名.jsonl）；"
        f"文件名会自动补 .jsonl。省略时单规则内置配置写 {LEGACY_OUTPUT_NAME}、"
        f"自定义目录写 filtered_sentences_<配置目录名>.jsonl，多规则写 filtered_sentences_<配置目录名>.jsonl",
    )
    parser.add_argument(
        "--no-llm-screen",
        action="store_true",
        help="关闭规则命中后的 LLM 筛选。默认开启，但只有 system_prompt/extract/judgement_criteria.txt "
        "与 config_files/<类型>/extractable.txt 都有正文时才真正调模型；提示语为空时自动跳过、记录原样输出",
    )
    parser.add_argument(
        "--screen-model",
        default=config.SCREEN_MODEL,
        help=f"LLM 筛选使用的模型配置名（model_config/models.json 里的键），默认 {config.SCREEN_MODEL}",
    )
    parser.add_argument(
        "--screen-workers",
        type=int,
        default=None,
        help=f"LLM 筛选的并发线程数；不传时用模型配置 screen_workers，再回退到全局默认 "
        f"{config.SCREEN_WORKERS}（逐词判定是 IO 密集的）",
    )
    parser.add_argument(
        "--screen-batch-size",
        type=int,
        default=None,
        help=f"每次 LLM 请求放入多少条判定项；不传时用模型配置 screen_batch_size，"
        f"再回退到全局默认 {config.SCREEN_BATCH_SIZE}",
    )
    parser.add_argument(
        "--screen-kind",
        default=None,
        help="兼容参数：强制指定筛选使用的配置目录名（接受历史别名与自定义目录名，统一规范为目录名）；"
        "默认取规则所在配置目录；只能用于单套规则且必须与规则所属配置目录一致",
    )
    parser.add_argument(
        "--extract-workers",
        type=int,
        default=config.EXTRACT_WORKERS,
        help=f"文本切句的并发线程数，默认 {config.EXTRACT_WORKERS}（0 = 自动）",
    )
    parser.add_argument(
        "--filter-workers",
        type=int,
        default=config.FILTER_WORKERS,
        help=f"规则筛选的进程数，默认 {config.FILTER_WORKERS}（0 = 自动按 CPU 核数，1 = 串行）。"
        "多进程会各持一份 LTP 模型，单卡上通常 1 更快；需要时再调大",
    )
    parser.add_argument(
        "--sentence-dedup-window",
        type=int,
        default=config.SENTENCE_DEDUP_WINDOW,
        help=f"跨文件句子去重窗口：只记住最近多少个词表初筛后的唯一句哈希，0=关闭。"
        f"默认 {config.SENTENCE_DEDUP_WINDOW}，约 20–30MiB；窗口越大去重越彻底、内存越高",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="只读取输入文件的前 X 条记录（按 JSONL 行计，多个输入文件合计）；"
        "0 或负数表示不限制，默认读取全部",
    )
    parser.add_argument(
        "--nlp-backend", choices=("stanza", "spacy"), default=None,
        help="句法后端；默认取 config.NLP_BACKEND（stanza）。可选 stanza、spacy；旧 ltp 已移除",
    )
    parser.add_argument("--nlp-device", default=None, help="后端设备，如 cpu / cuda:0")
    parser.add_argument(
        "--split-config",
        default=None,
        help="分词修正 JSON5 配置路径；覆盖本次运行的所有语料类型（含趋向动词）。"
        "默认按类型读取各自目录下的 split_rules.json5，文件缺失时跳过切分；"
        "显式传入的路径不存在则报错；仅 stanza/spacy 链路读取，旧 ltp 链路忽略",
    )
    parser.add_argument("--input-max-chars", type=int, default=None, help="预分块字符上限，默认 5000")
    parser.add_argument("--spacy-model", default=None, help="spaCy 模型名，默认按 --language 选择（zh/en/ja_core_*_sm）；显式指定时会校验模型语言")
    parser.add_argument("--spacy-model-dir", default=None, help="spaCy 模型目录，默认 config.SPACY_MODEL_DIR")
    parser.add_argument("--stanza-model-dir", default=None, help="Stanza 模型目录")
    parser.add_argument(
        "--language",
        default=None,
        help="语料语言：ISO 639（1/2/3，如 cmn/eng/jpn、zho/chi）、BCP 47（zh-Hans、zh-Hant、zh-CN、en-US）"
        "或项目别名（zh/en/ja、中文/英语/日本語 等）；省略时默认中文（cmn）。"
        "决定句法模型与 OMW 词网包；指定后会在下载模型前校验模型声明语言。",
    )
    return parser


def parse_args(argv=None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def prompt_language() -> str | None:
    """交互终端下询问语言；非 TTY（CI/管道）直接返回 None，避免阻塞。

    回车空输入表示使用默认语言（language_check.DEFAULT_LANGUAGE，中文）。返回值保持用户
    原样输入，由下游 ``language_check.normalize_language`` 统一校验别名。
    """
    import sys

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    try:
        answer = input(
            f"请输入语料语言（ISO 639-3：cmn/eng/jpn，默认 {language_check.DEFAULT_LANGUAGE}）："
        ).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    return answer or None


def main(argv=None):
    args = parse_args(argv)
    # 解析成功后才导入业务模块：--help / 参数错误不会加载 LTP、torch 等重依赖。
    from extract import sentence_extract
    extra = {}
    for key in (
        "nlp_backend",
        "nlp_device",
        "split_config",
        "input_max_chars",
        "spacy_model",
        "spacy_model_dir",
        "stanza_model_dir",
    ):
        value = getattr(args, key)
        if value is not None:
            extra[key] = value
    if args.corpus_type is not None:
        extra["corpus_type"] = raw_corpus_type(args.corpus_type)
    language = args.language or prompt_language()
    if language is not None:
        extra["language"] = language
    return sentence_extract.main(
        args.src_path,
        args.tgt_path,
        args.filter_config_path,
        args.vocab_config_path,
        args.out_name,
        screen_llm=not args.no_llm_screen,
        screen_model=args.screen_model,
        screen_workers=args.screen_workers,
        screen_batch_size=args.screen_batch_size,
        screen_kind=args.screen_kind,
        extract_workers=args.extract_workers,
        filter_workers=args.filter_workers,
        sentence_dedup_window=args.sentence_dedup_window,
        record_limit=args.limit,
        **extra,
    )


if __name__ == "__main__":
    raise SystemExit(main())
