"""用 spaCy 对中文做分词、词性标注和依存句法分析，输出文本、CSV 与 SVG。

输入为单个句子（``--sentence``）或文本文件（``--input-file``，UTF-8，每行一句）。
输出目录默认 ``analyze_results/spacy_analysis/<时间戳>/``；显式指定时沿用
``analyze_tools`` 其他板块的约定：目标目录必须尚不存在，成功后再整体发布。

本工具只做离线句法分析，不调用任何 LLM。推理固定使用 CPU（``spacy.require_cpu``），
既不会因为机器有 GPU 而自动上卡，也不读取 ``LTP_DEVICE`` 环境变量。常规分析只加载
本地模型目录，不会联网；只有 ``--download-model`` 才委托根目录共享下载实现。

示例：
    python analyze_tools/spacy_analysis/analyze_spacy.py --download-model
    python analyze_tools/spacy_analysis/analyze_spacy.py --sentence "他从屋里走出来。"
    python analyze_tools/spacy_analysis/analyze_spacy.py --input-file sentences.txt
"""

from __future__ import annotations

import argparse
import csv
import ctypes
import errno
import importlib.metadata
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
ANALYZE_RESULT_DIR = ROOT_DIR / "analyze_results"
DEFAULT_MODEL_HINT = str(ROOT_DIR / "spacy_models")
PROJECT_CONFIG = None
BOARD_DIR_NAME = "spacy_analysis"
DEFAULT_MODEL = "zh_core_web_sm"
DEVICE = "cpu"
"""与 config.LTP_DEVICE 保持一致：本工具固定使用 CPU。"""

TEXT_FILENAME = "analysis.txt"
JSONL_FILENAME = "analysis.jsonl"
CSV_FILENAME = "tokens.csv"
METADATA_FILENAME = "metadata.json"
POS_PLOT_FILENAME = "pos_distribution.svg"
DEPREL_PLOT_FILENAME = "deprel_distribution.svg"
SENTENCE_PLOT_DIR = "sentences"


@dataclass(frozen=True)
class InputSentence:
    text: str
    line_no: int | None = None


@dataclass
class Token:
    id: int
    text: str
    lemma: str
    upos: str
    xpos: str
    head: int
    deprel: str


@dataclass
class SentenceResult:
    index: int
    line_no: int | None
    text: str
    tokens: list[Token]
    part: int | None = None


def _local_now() -> datetime:
    return datetime.now(UTC).astimezone()


def _now_stamp() -> str:
    return _local_now().strftime("%Y%m%d_%H%M%S")


def _unique_default_output_dir() -> Path:
    base = ANALYZE_RESULT_DIR / BOARD_DIR_NAME
    stamp = _now_stamp()
    target = base / stamp
    suffix = 1
    while target.exists() or target.is_symlink():
        target = base / f"{stamp}_{suffix:02d}"
        suffix += 1
    return target


def plan_output_dir(value: str | None) -> Path:
    """显式指定时拒绝已存在的目录；默认在 analyze_results 下取时间戳目录。"""
    target = Path(value).expanduser() if value else _unique_default_output_dir()
    if target.exists() or target.is_symlink():
        raise ValueError(f"输出目录已存在：{target}；请换一个新目录或删除旧目录")
    return target


def read_sentences(
    *,
    sentence: str | None = None,
    input_file: str | None = None,
    limit: int = 0,
) -> list[InputSentence]:
    """读取输入；文本文件按物理行号记录，空行跳过。"""
    if (sentence is None) == (input_file is None):
        raise ValueError("--sentence 与 --input-file 必须且只能指定一个")
    if limit < 0:
        raise ValueError("--limit 不能为负数")

    if sentence is not None:
        text = sentence.strip()
        if not text:
            raise ValueError("--sentence 不能为空")
        return [InputSentence(text=text)]

    path = Path(input_file).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"找不到输入文件：{path}")

    items: list[InputSentence] = []
    with path.open("r", encoding="utf-8-sig", newline=None) as handle:
        for line_no, raw in enumerate(handle, 1):
            text = raw.strip()
            if not text:
                continue
            items.append(InputSentence(text=text, line_no=line_no))
            if limit and len(items) >= limit:
                break
    if not items:
        raise ValueError(f"输入文件没有非空句子：{path}")
    return items


def _sentence_tokens(sentence) -> list:
    """兼容 spaCy ``Span`` 与测试用的轻量对象。"""
    tokens = getattr(sentence, "tokens", None)
    if tokens is not None:
        return list(tokens)
    return list(sentence)


def extract_tokens(sentence) -> list[Token]:
    """把 spaCy ``Span`` 转成稳定字段，并把 head 映射为句内 1 基编号。

    spaCy 的 ``token.head.i`` 是整篇 Doc 的 0 基索引；本工具按句输出，
    因此先建立 ``全局索引 -> 句内 1 基编号`` 映射，再转换 head。自指词是
    依存根，记为 ``HEAD=0``；跨句或非法 head 会提示并按 ROOT 处理。
    """
    words = _sentence_tokens(sentence)
    if not words:
        return []

    id_by_index: dict[int, int] = {}
    indices: list[int] = []
    for position, word in enumerate(words, 1):
        raw_index = getattr(word, "i", position - 1)
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            index = position - 1
        indices.append(index)
        id_by_index.setdefault(index, position)

    tokens: list[Token] = []
    for position, (word, index) in enumerate(zip(words, indices), 1):
        head_ref = getattr(word, "head", None)
        raw_head = getattr(head_ref, "i", None)
        try:
            head_index = None if raw_head is None else int(raw_head)
        except (TypeError, ValueError):
            head_index = None

        if head_index is None or head_index == index:
            head = 0
        elif head_index in id_by_index:
            head = id_by_index[head_index]
        else:
            print(
                f"警告：词 {position} 的 head={head_index} 不在当前句内，按 ROOT 处理",
                file=sys.stderr,
            )
            head = 0

        tokens.append(
            Token(
                id=position,
                text=str(getattr(word, "text", "") or ""),
                lemma=str(getattr(word, "lemma_", "") or ""),
                upos=str(getattr(word, "pos_", "") or ""),
                xpos=str(getattr(word, "tag_", "") or ""),
                head=head,
                deprel=str(getattr(word, "dep_", "") or ""),
            )
        )
    return tokens


def sentence_to_result(
    sentence,
    *,
    index: int,
    fallback_text: str,
    line_no: int | None,
    part: int | None = None,
) -> SentenceResult | None:
    tokens = extract_tokens(sentence)
    if not tokens:
        return None
    text = str(getattr(sentence, "text", "") or fallback_text)
    return SentenceResult(
        index=index, line_no=line_no, text=text, tokens=tokens, part=part
    )


def document_to_results(
    doc, item: InputSentence, *, index_start: int
) -> list[SentenceResult]:
    """一个输入行通常只产生一句；若模型仍切出多句，按出现顺序全部保留。"""
    sentences = list(getattr(doc, "sents", ()) or ())
    results: list[SentenceResult] = []
    for part, sentence in enumerate(sentences, 1):
        result = sentence_to_result(
            sentence,
            index=index_start + len(results),
            fallback_text=item.text,
            line_no=item.line_no,
            part=part if len(sentences) > 1 else None,
        )
        if result is not None:
            results.append(result)
    return results


def _require_annotations(doc) -> None:
    """缺少分句或依存标注时明确报错，不把“未分析”伪装成“结果为空”。"""
    has_annotation = getattr(doc, "has_annotation", None)
    if has_annotation is None:
        return
    if not has_annotation("SENT_START"):
        raise RuntimeError(
            "spaCy 模型没有提供分句标注（SENT_START），无法按句输出；"
            "请使用带 parser 或 senter 的模型"
        )
    if not has_annotation("DEP"):
        raise RuntimeError(
            "spaCy 模型没有提供依存句法标注（DEP），无法做依存分析；"
            "请使用带 parser 的模型"
        )


def analyze_inputs(pipeline, items: Sequence[InputSentence]) -> list[SentenceResult]:
    results: list[SentenceResult] = []
    for item in items:
        doc = pipeline(item.text)
        _require_annotations(doc)
        produced = document_to_results(doc, item, index_start=len(results) + 1)
        if not produced:
            print(f"警告：句子没有产生词：{item.text}", file=sys.stderr)
            continue
        results.extend(produced)
    return results


def _project_config():
    """延迟导入项目 config；``--help`` 不触发任何 config/外部库加载。"""
    global PROJECT_CONFIG
    if PROJECT_CONFIG is None:
        if str(ROOT_DIR) not in sys.path:
            # 直接执行脚本时 sys.path[0] 是板块目录，需要把仓库根目录加入。
            sys.path.insert(0, str(ROOT_DIR))
        from utils.settings import config
        PROJECT_CONFIG = config
    return PROJECT_CONFIG


def _default_model_dir() -> str:
    """返回 config.SPACY_MODEL_DIR 解析后的模型目录。"""
    return str(Path(_project_config().SPACY_MODEL_DIR).expanduser())


def _default_model() -> str:
    """返回 config.SPACY_MODEL；config 缺失时回落到内置默认值。"""
    return str(getattr(_project_config(), "SPACY_MODEL", DEFAULT_MODEL))


def _is_model_dir(path: Path) -> bool:
    return (path / "config.cfg").is_file() and (path / "meta.json").is_file()


def resolve_model_path(model: str, model_dir: str | Path) -> Path:
    """解析本地模型目录；只读检查，不下载、不创建目录。"""
    raw = Path(model).expanduser()
    if raw.is_dir():
        candidate = raw.resolve()
    elif len(raw.parts) == 1:
        candidate = (Path(model_dir).expanduser() / model).resolve()
    else:
        raise ValueError(f"spaCy 模型参数应为模型名或本地模型目录：{model!r}")

    if not _is_model_dir(candidate):
        raise RuntimeError(
            "spaCy 模型未就绪：\n"
            f"模型：{model}\n"
            f"模型目录：{candidate.parent}\n"
            f"缺少：{candidate}\n"
            "请先下载模型：\n"
            f'  python -m utils.download.download_spacy_models --model "{model}" '
            f'--model-dir "{Path(model_dir).expanduser()}"'
        )
    return candidate


def build_pipeline(
    model: str, model_dir: str | Path, *, model_path: Path | None = None
):
    try:
        import spacy
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给出可操作提示
        raise RuntimeError(
            "未安装 spacy；请先在项目环境中执行 "
            "`uv sync --locked --extra llm` 或 `pip install spacy>=3.8,<3.9`"
        ) from exc

    resolved = (
        Path(model_path)
        if model_path is not None
        else resolve_model_path(model, model_dir)
    )
    spacy.require_cpu()
    try:
        pipeline = spacy.load(str(resolved), disable=["ner"])
    except Exception as exc:  # 统一转成带下载提示的错误
        raise RuntimeError(
            f"无法加载 spaCy 模型（{model}）。\n"
            f"模型目录：{resolved}\n"
            f"原始错误：{type(exc).__name__}: {exc}\n"
            "请确认模型完整，或重新下载：\n"
            f'  python -m utils.download.download_spacy_models --model "{model}" '
            f'--model-dir "{Path(model_dir).expanduser()}" --force'
        ) from exc

    print(f"[spaCy] 推理设备：{DEVICE}；模型：{model}；路径：{resolved}")
    return pipeline


def download_model(
    model: str,
    model_dir: str | Path,
    *,
    force: bool = False,
    version: str | None = None,
    wheel: str | None = None,
) -> str:
    """委托根目录共享下载实现，避免维护第二套 spaCy 下载逻辑。"""
    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))
    from syntax_backend.model_downloads import ensure_spacy_model

    directory = ensure_spacy_model(
        model,
        Path(model_dir).expanduser(),
        force=force,
        version=version,
        wheel=wheel,
    )
    return str(directory)


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _pipeline_info(pipeline, *, model: str, model_path: Path) -> dict:
    meta = getattr(pipeline, "meta", {}) or {}
    return {
        "model": model,
        "model_path": str(model_path),
        "model_lang": str(meta.get("lang") or meta.get("language") or ""),
        "model_name": str(meta.get("name") or ""),
        "pipeline": [str(name) for name in getattr(pipeline, "pipe_names", []) or []],
        "spacy_version": _package_version("spacy"),
    }


def _write_text_report(
    path: Path,
    results: Sequence[SentenceResult],
    *,
    model_dir: str,
    info: dict,
    input_kind: str,
    input_value: str,
) -> None:
    lines = [
        "spaCy 句法分析报告",
        f"生成时间：{_local_now().isoformat(timespec='seconds')}",
        f"模型：{info['model']}",
        f"模型路径：{info['model_path']}",
        f"模型目录：{model_dir}",
        f"推理设备：{DEVICE}",
        f"模型语言：{info['model_lang'] or '未知'}",
        f"管道组件：{', '.join(info['pipeline']) or '未知'}",
        f"输入方式：{input_kind}",
        f"输入：{input_value}",
        f"句子数：{len(results)}",
        f"词数：{sum(len(result.tokens) for result in results)}",
        "",
        "字段说明：ID=词编号；HEAD=支配词编号（0 表示 ROOT）；DEPREL=依存关系。",
        f"逐词 CSV：{CSV_FILENAME}",
        "图片：sentences/sentence_001.svg 起按句子编号保存。",
    ]
    for result in results:
        lines.append("")
        lines.append("=" * 78)
        label = f"句子 {result.index:03d}"
        if result.part:
            label += f"（同一输入行第 {result.part} 句）"
        if result.line_no is not None:
            label += f"（输入行 {result.line_no}）"
        lines.append(label)
        lines.append(f"原句：{result.text}")
        lines.append(f"词数：{len(result.tokens)}")
        lines.append("ID\tTOKEN\tLEMMA\tUPOS\tXPOS\tHEAD\tDEPREL")
        for token in result.tokens:
            lines.append(
                "\t".join(
                    (
                        str(token.id),
                        token.text,
                        token.lemma,
                        token.upos,
                        token.xpos,
                        str(token.head),
                        token.deprel,
                    )
                )
            )
        lines.append(f"图片：{SENTENCE_PLOT_DIR}/sentence_{result.index:03d}.svg")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, results: Sequence[SentenceResult]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for result in results:
            payload = {
                "sentence_index": result.index,
                "line_no": result.line_no,
                "part": result.part,
                "text": result.text,
                "tokens": [asdict(token) for token in result.tokens],
            }
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _write_csv(path: Path, results: Sequence[SentenceResult]) -> None:
    columns = [
        "句子序号",
        "输入行号",
        "词编号",
        "词形",
        "词元",
        "UPOS",
        "XPOS",
        "支配词编号",
        "依存关系",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=",", lineterminator="\n")
        writer.writerow(columns)
        for result in results:
            for token in result.tokens:
                writer.writerow(
                    [
                        result.index,
                        "" if result.line_no is None else result.line_no,
                        token.id,
                        token.text,
                        token.lemma,
                        token.upos,
                        token.xpos,
                        token.head,
                        token.deprel,
                    ]
                )


def _write_metadata(
    path: Path,
    results: Sequence[SentenceResult],
    *,
    model_dir: str,
    info: dict,
    input_kind: str,
    input_value: str,
) -> None:
    payload = {
        "tool": "analyze_tools/spacy_analysis/analyze_spacy.py",
        "generated_at": _local_now().isoformat(timespec="seconds"),
        "model": info["model"],
        "model_path": info["model_path"],
        "model_dir": model_dir,
        "model_lang": info["model_lang"],
        "model_name": info["model_name"],
        "pipeline": info["pipeline"],
        "device": DEVICE,
        "spacy_version": info["spacy_version"],
        "input": {"type": input_kind, "value": input_value},
        "sentence_count": len(results),
        "token_count": sum(len(result.tokens) for result in results),
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


_PLOT_MODULE_NAME = "_spacy_analysis_plot"
_PLOT_MODULE = None


def _load_plot_module():
    """延迟导入 matplotlib；``--help`` 和参数错误不加载绘图栈。

    直接执行脚本时 ``__package__`` 为空，若沿用 ``import _plot`` 会把通用模块名
    ``_plot`` 写入 ``sys.modules``。同一进程随后加载 Stanza 板块的 ``_plot`` 时会
    直接命中这里的模块，导致两个板块串用绘图实现。这里按文件路径加载到唯一模块名
    并缓存，使两个 ``_plot.py`` 可以在同一进程共存。
    """
    global _PLOT_MODULE
    if _PLOT_MODULE is not None:
        return _PLOT_MODULE

    cached = sys.modules.get(_PLOT_MODULE_NAME)
    if cached is not None:
        _PLOT_MODULE = cached
        return cached

    path = Path(__file__).with_name("_plot.py")
    spec = importlib.util.spec_from_file_location(_PLOT_MODULE_NAME, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载绘图模块：{path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_PLOT_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(_PLOT_MODULE_NAME, None)
        raise
    _PLOT_MODULE = module
    return module


def write_outputs(
    staging: Path,
    results: Sequence[SentenceResult],
    *,
    model_dir: str,
    info: dict,
    input_kind: str,
    input_value: str,
    font_path: str | None,
) -> None:
    plot = _load_plot_module()
    font = plot.resolve_cjk_font(font_path)
    if font is None:
        print(
            "警告：未找到可绘制中文的字体，SVG 中的中文可能显示为方框；"
            "可用 --font 指定 .ttf/.ttc 字体文件。",
            file=sys.stderr,
        )

    (staging / SENTENCE_PLOT_DIR).mkdir(parents=True, exist_ok=True)
    for result in results:
        plot.render_dependency_tree(
            result,
            staging / SENTENCE_PLOT_DIR / f"sentence_{result.index:03d}.svg",
            title=f"#{result.index:03d} {result.text}",
            font=font,
        )

    if results:
        plot.render_pos_distribution(results, staging / POS_PLOT_FILENAME, font=font)
        plot.render_deprel_distribution(
            results, staging / DEPREL_PLOT_FILENAME, font=font
        )

    _write_text_report(
        staging / TEXT_FILENAME,
        results,
        model_dir=model_dir,
        info=info,
        input_kind=input_kind,
        input_value=input_value,
    )
    _write_jsonl(staging / JSONL_FILENAME, results)
    _write_csv(staging / CSV_FILENAME, results)
    _write_metadata(
        staging / METADATA_FILENAME,
        results,
        model_dir=model_dir,
        info=info,
        input_kind=input_kind,
        input_value=input_value,
    )


_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_RENAME_EXCL = 0x00000004


def _rename_noreplace(source: Path, target: Path) -> None:
    """原子地把目录重命名为 target，且绝不覆盖已存在的 target。

    - Windows：``os.rename`` 对已存在目标直接失败；
    - Linux：``renameat2(..., RENAME_NOREPLACE)``；
    - macOS：``renamex_np(..., RENAME_EXCL)``；
    - 其他平台，或 Linux/macOS 缺少对应 libc 符号时，拒绝发布并抛出
      ``ENOTSUP``，不使用“检查后 rename”的降级路径，避免并发创建目标时覆盖。
    """
    if os.name == "nt":
        os.rename(source, target)
        return

    source_bytes = os.fsencode(source)
    target_bytes = os.fsencode(target)

    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is not None:
            renameat2.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            renameat2.restype = ctypes.c_int
            if (
                renameat2(
                    _AT_FDCWD,
                    source_bytes,
                    _AT_FDCWD,
                    target_bytes,
                    _RENAME_NOREPLACE,
                )
                == 0
            ):
                return
            error = ctypes.get_errno()
            if error in (errno.EEXIST, errno.ENOTEMPTY):
                raise FileExistsError(error, os.strerror(error), str(target))
            raise OSError(error, os.strerror(error), str(target))
    elif sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        renamex_np = getattr(libc, "renamex_np", None)
        if renamex_np is not None:
            renamex_np.argtypes = [
                ctypes.c_char_p,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            renamex_np.restype = ctypes.c_int
            if renamex_np(source_bytes, target_bytes, _RENAME_EXCL) == 0:
                return
            error = ctypes.get_errno()
            if error in (errno.EEXIST, errno.ENOTEMPTY):
                raise FileExistsError(error, os.strerror(error), str(target))
            raise OSError(error, os.strerror(error), str(target))

    raise OSError(
        errno.ENOTSUP,
        "当前平台缺少原子 no-replace 目录重命名接口；为避免覆盖已存在目录，已拒绝发布",
        str(target),
    )


def publish_output_dir(staging: Path, target: Path) -> None:
    """把完整 staging 目录单次重命名到 target，避免暴露半成品。

    staging 建在 target 的父目录中，保证同一文件系统；成功时 target 一次性出现，
    失败时保留 staging 供外层清理。目标已存在时由 ``_rename_noreplace`` 原子拒绝，
    不依赖“先检查再重命名”的竞态窗口。
    """
    if target.exists() or target.is_symlink():
        raise ValueError(f"输出目录已存在：{target}；请换一个新目录或删除旧目录")
    try:
        _rename_noreplace(staging, target)
    except FileExistsError as exc:
        raise ValueError(
            f"输出目录已存在：{target}；请换一个新目录或删除旧目录"
        ) from exc


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--sentence", help="单个句子，例如：他从屋里走出来。")
    parser.add_argument("--input-file", help="UTF-8 文本文件，每行一个句子；空行跳过")
    parser.add_argument(
        "-o",
        "--output-dir",
        help="尚不存在的输出目录；默认 analyze_results/spacy_analysis/<时间戳>",
    )
    parser.add_argument(
        "--model",
        default=None,
        help=(
            f"spaCy 模型名或本地模型目录；默认 config.SPACY_MODEL（{DEFAULT_MODEL}）"
        ),
    )
    parser.add_argument(
        "--model-dir",
        default=None,
        help=(f"spaCy 模型目录；默认 config.SPACY_MODEL_DIR（{DEFAULT_MODEL_HINT}）"),
    )
    parser.add_argument(
        "--font",
        help="SVG 中文使用的 .ttf/.ttc 字体文件；默认自动探测系统中文字体",
    )
    parser.add_argument(
        "--download-model",
        action="store_true",
        help="只下载/检查当前模型，然后退出（不分析句子）",
    )
    parser.add_argument(
        "--version",
        dest="model_version",
        default=None,
        help="下载模型时指定版本；省略时查询官方兼容表（仅限 --download-model）",
    )
    parser.add_argument(
        "--wheel",
        default=None,
        help="本地模型 wheel 路径，用于离线下载（仅限 --download-model）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="即使模型目录已存在也重新下载/替换（仅限 --download-model）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="只处理文本文件的前 N 个非空句子；0 表示不限制",
    )
    args = parser.parse_args(argv)
    if not args.download_model:
        extras = []
        if args.model_version:
            extras.append("--version")
        if args.wheel:
            extras.append("--wheel")
        if args.force:
            extras.append("--force")
        if extras:
            parser.error(f"{', '.join(extras)} 只能与 --download-model 一起使用")
    elif args.model_version and args.wheel:
        parser.error("--version 与 --wheel 只能二选一")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.model_dir is None:
        try:
            args.model_dir = _default_model_dir()
        except (ImportError, AttributeError, OSError, ValueError) as exc:
            print(f"错误：无法读取 config.SPACY_MODEL_DIR：{exc}", file=sys.stderr)
            return 2
    if args.model is None:
        try:
            args.model = _default_model()
        except (ImportError, AttributeError, OSError, ValueError) as exc:
            print(f"错误：无法读取 config.SPACY_MODEL：{exc}", file=sys.stderr)
            return 2

    if args.download_model:
        try:
            directory = download_model(
                args.model,
                args.model_dir,
                force=args.force,
                version=args.model_version,
                wheel=args.wheel,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 2
        print(f"spaCy 模型已就绪：{directory}")
        return 0

    try:
        items = read_sentences(
            sentence=args.sentence,
            input_file=args.input_file,
            limit=args.limit,
        )
        target = plan_output_dir(args.output_dir)
        model_path = resolve_model_path(args.model, args.model_dir)
        pipeline = build_pipeline(args.model, args.model_dir, model_path=model_path)
        results = analyze_inputs(pipeline, items)
        if not results:
            raise ValueError("没有可分析的非空句子")

        model_dir = str(Path(args.model_dir).expanduser())
        info = _pipeline_info(pipeline, model=args.model, model_path=model_path)
        input_kind = "sentence" if args.sentence is not None else "file"
        input_value = (
            args.sentence if args.sentence is not None else str(Path(args.input_file))
        )

        target.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=target.parent, prefix=f".{target.name}."))
        try:
            write_outputs(
                staging,
                results,
                model_dir=model_dir,
                info=info,
                input_kind=input_kind,
                input_value=input_value,
                font_path=args.font,
            )
            publish_output_dir(staging, target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    print(f"输出目录：{target}")
    print(f"文本报告：{target / TEXT_FILENAME}")
    print(f"结构化结果：{target / JSONL_FILENAME}")
    print(f"依存树图片：{target / SENTENCE_PLOT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
