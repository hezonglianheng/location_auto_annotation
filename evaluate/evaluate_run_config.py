# encoding: utf8

"""五档同义判断评测：以 annotate/ 既有标注为参考，逐模型独立报告。

step 0：直接同义判断（默认）；1/2：一次完整标注，禁用/启用查表；
3/4：特征、图式、判定分步标注，禁用/启用查表。语料类型使用配置目录名
（config_files/<目录名>），默认 localization；旧别名（方位词/location/loc、
趋向动词/direction/dir/direction_verb）仍会映射到内置目录，不从文件名推断。

用法：

    python evaluate --step 0 --corpus results/location_annotated.jsonl --models deepseek-flash
    python evaluate --step 3 --corpus results/direction_annotated.jsonl --corpus-type direction --models deepseek-flash qwen3.8-max
    python -m evaluate --step 4 --corpus results/location_annotated.jsonl --print-prompt

原始 SpaCE 句对（context1/context2/judge）先转成评测用 JSONL（样例文件不随仓库
分发，请把下面的路径换成你本地的原始句对文件）：

    python -m evaluate.import_sentence_pairs <原始句对文件>.json \\
        --output results/evaluate/sample_sentence_pairs.jsonl

只补跑某份明细里失败的条（默认同步，可临时调大请求超时）：

    python -m evaluate.rerun --details results/evaluate/<模型名>_step<N>_<时间>.details.jsonl \\
        --timeout-seconds 240

每个模型独立写 ``results/evaluate/<模型名>_step<N>_<YYYYMMDDTHHMMSSZ>.json``；
时间戳为 UTC（ISO 8601 基本格式，精确到秒），同一天可多次运行。默认另写同名
``.details.jsonl`` 逐条预测（``--no-details`` 可关）。模型之间并行、单模型内部
按 ``--workers`` 并发；``--batch auto/native/off`` 与 annotate 同一套语义。
auto 只在原生 Batch **受理前**不可用时回退同步；一旦受理，失败/缺失项只记
错误，不在评测层偷偷同步重发（避免改变口径和重复计费）。

注意：参考答案来自 annotate/ 的既有标注，不是人工金标准；报告里称「与参考标注
的一致率」，不把准确率表述成真实语言能力。待测模型可能参与过参考投票，解读时
应保留这一点。
"""

from __future__ import annotations

import argparse
import json

from utils.settings import config
from utils.agent import temperature_policy as tp
from utils.corpus.corpus_metadata import (
    DEFAULT_CORPUS_TYPE,
    CorpusTypeValue,
    ProfileError,
    normalize_corpus_type,
    raw_corpus_type,
    resolve_profile,
)
from evaluate import data
from evaluate.inference import (
    ModelSpec,
    actual_mode,
    public_model_info,
    public_reproducibility,
    sanitize_exception,
)


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"需要整数，收到 {value!r}") from None
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"不能为负数，收到 {parsed}")
    return parsed


def _positive_int(value: str) -> int:
    parsed = _non_negative_int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("必须 >= 1")
    return parsed


def _canonical_corpus_type(value: object) -> object:
    """把已知的旧标识/别名规范成目录名；无法识别时原样返回（不抛错）。"""
    try:
        return normalize_corpus_type(value)  # type: ignore[arg-type]
    except ValueError:
        return value


def _corpus_type(value: str) -> CorpusTypeValue:
    # 只依赖 corpus_metadata 的纯函数，不导入 annotate.spatial_tools 及其 LTP/torch 链。
    try:
        return CorpusTypeValue(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"非法语料类型 {value!r}：{exc}") from None


def add_batch_args(parser: argparse.ArgumentParser) -> None:
    """与 annotate 相同的 --batch 参数族。

    这里刻意不 import annotate.spatial_runner：那条导入链会加载 LTP/torch
    （实测约 100 秒），仅仅为了取一个 argparse 辅助函数不值得。
    """
    group = parser.add_argument_group("批量推理")
    group.add_argument(
        "--batch",
        choices=("off", "auto", "native"),
        default=config.BATCH_MODE,
        help=f"批量推理：auto（默认 {config.BATCH_MODE}，受理前原生入口不可用则同步回退；"
        "受理后失败/缺失不再重发）／native（必须用原生，不可用即报错）／off（完全走同步链路）",
    )
    group.add_argument(
        "--batch-cache",
        default=None,
        help="批量结果 sidecar 路径（默认 <报告文件>.batch-cache.jsonl）；"
        "--batch-resume 时必须显式指定旧缓存路径",
    )
    group.add_argument(
        "--batch-resume",
        action="store_true",
        help="复用显式 --batch-cache 里的旧结果，并继续收 .jobs.json 里未终结的 batch；生成新时间戳报告",
    )
    group.add_argument(
        "--batch-poll-seconds",
        type=float,
        default=config.BATCH_POLL_SECONDS,
        help=f"轮询原生 batch 状态的间隔秒数（默认 {config.BATCH_POLL_SECONDS}）",
    )
    group.add_argument(
        "--batch-timeout-seconds",
        type=float,
        default=config.BATCH_TIMEOUT_SECONDS,
        help=f"等待单个原生 batch 完成的上限秒数（默认 {config.BATCH_TIMEOUT_SECONDS}，0 = 不限）",
    )
    group.add_argument(
        "--batch-chunk-size",
        type=int,
        default=config.BATCH_CHUNK_SIZE,
        help=f"一个原生 batch 最多包含多少条请求（默认 {config.BATCH_CHUNK_SIZE}）",
    )
    group.add_argument(
        "--sync-cache",
        default=None,
        help="可选的同步成功节点结果 sidecar 路径（默认不写）。与 --batch-cache 分开，"
        "只保存已通过业务校验的成功结果；配合 --sync-resume 可在中断后只补缺失节点。"
        "原生 Batch 成功结果不会写入本 sidecar，请继续用 --batch-resume",
    )
    group.add_argument(
        "--sync-resume",
        action="store_true",
        help="复用 --sync-cache 的旧成功结果并继续本轮；必须显式指定 --sync-cache",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m evaluate",
        description="五档同义判断评测：用 annotate/ 的既有标注作参考，逐模型独立报告",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("用法：")[-1],
    )
    parser.add_argument(
        "--corpus",
        "--input",
        dest="corpus",
        required=True,
        help="annotate/ 输出的 JSONL 文件或目录（传目录时读取其中 *.jsonl；"
        "单模型结果、多模型投票结果均可）",
    )
    parser.add_argument(
        "--models",
        "--model",
        dest="models",
        nargs="+",
        metavar="模型",
        default=None,
        help="待测模型配置名（model_config/models.json 里的键），可给多个分别评测；"
        "除 --print-prompt 外必填",
    )
    parser.add_argument(
        "--step", type=int, choices=(0, 1, 2, 3, 4), default=0,
        help="0=直接同义判断（默认）；1/2=一次完整标注（禁用/启用查表）；"
             "3/4=分步特征/图式/判定（禁用/启用查表）",
    )
    parser.add_argument(
        "--corpus-type", default=DEFAULT_CORPUS_TYPE, metavar="配置目录",
        help="config_files 下的配置目录名（如 localization / direction / 自定义目录），"
             f"默认 {DEFAULT_CORPUS_TYPE}；旧别名 方位词/location/loc 与 "
             "趋向动词/direction/dir/direction_verb 仍可用；不按文件名推断",
    )
    parser.add_argument("--workers", type=_positive_int, default=config.EVALUATE_WORKERS,
                        help=f"单个模型内部的并发数（默认 {config.EVALUATE_WORKERS}）")
    parser.add_argument(
        "--model-workers",
        type=_non_negative_int,
        default=config.EVALUATE_MODEL_WORKERS,
        help=f"同时评测几个模型；0 = 有几个跑几个（默认 {config.EVALUATE_MODEL_WORKERS}）",
    )
    parser.add_argument("--limit", type=_non_negative_int, default=None,
                        help="只评测筛选后有效记录的前多少条（默认全部；0 表示一条都不选）")
    parser.add_argument("--offset", type=_non_negative_int, default=0,
                        help="跳过筛选后有效记录的前多少条（默认 0）")
    parser.add_argument("--out-dir", default=None, help=f"报告目录（默认 {config._PROJECT_ROOT / 'results' / 'evaluate'}）")
    parser.add_argument("--overwrite", action="store_true", help="允许覆盖同名已有报告（默认拒绝）")
    parser.add_argument(
        "--details",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="是否另写同名 .details.jsonl 逐条预测（默认写；--no-details 关闭）",
    )
    parser.add_argument(
        "--progress",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="是否显示每个模型的推理进度（默认显示；--no-progress 关闭，"
             "不影响报告和诊断日志）",
    )
    parser.add_argument("--prompt-dir", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--print-prompt", action="store_true",
                        help="离线打印本 step 的 agent 提示语与可渲染消息；"
                             "下游动态依赖只作说明，不读模型配置、不调用模型、不写文件")
    add_batch_args(parser)
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.prompt_dir is not None:
        parser.error("--prompt-dir 已停用：五档评测复用 annotate 的 agent 提示语/配置；"
                     "请用 --step、--corpus-type 和 --print-prompt 检查，不再加载旧 evaluate 模板")
    if not args.print_prompt and not args.models:
        parser.error("--models 至少需要一个模型；只有 --print-prompt 时可以省略")
    if args.batch_resume and not args.batch_cache:
        parser.error(
            "--batch-resume 必须显式指定 --batch-cache 的旧缓存路径；"
            "每次运行生成新时间戳，不能用新默认缓存代替续跑"
        )
    if args.sync_resume and not args.sync_cache:
        parser.error("--sync-resume 必须显式指定 --sync-cache 的旧缓存路径")
    try:
        raw_type = raw_corpus_type(args.corpus_type)
        args.corpus_type = _corpus_type(raw_type)
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))
    try:
        resolve_profile(config._PROJECT_ROOT, raw_type)
    except ProfileError as exc:
        parser.error(f"语料类型 {raw_type!r} 不可用：{exc}")
    return args


def build_spec(model: str, *, batch_mode: str) -> ModelSpec:
    """读取一个模型的配置/重试策略/批处理能力；配置错误在花钱前抛出。"""
    from utils.agent.agents import (
        disable_thinking_kwargs, load_model_config, proxy_policy, request_policy,
    )

    cfg = load_model_config(model)
    try:
        # 生成参数在创建报告占位和调用模型之前校验。畸形 disable_thinking
        # 若拖到报告阶段才报，会留下 0 字节报告并中止后续模型。
        disable_thinking_kwargs(cfg)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"模型 {model!r} 的生成参数配置非法：{exc}") from None
    policy = request_policy(model)
    proxy_mode, _ = proxy_policy(cfg, model)
    profile = None
    if batch_mode != "off":
        from utils.agent import batch_inference as bi
        profile = bi.batch_profile(model)
        if batch_mode == "native" and not profile.enabled:
            raise ValueError(f"模型 {model!r} 的 --batch native 不可用：{profile.describe()}")
    return ModelSpec(key=model, cfg=cfg, policy=policy, proxy_mode=proxy_mode, batch=profile)


def model_info(spec: ModelSpec, *, batch_mode: str, actual_mode: str | None = None) -> dict:
    """报告里的模型信息固定白名单：只给复现所需，不复制配置字典。"""
    return public_model_info(spec, batch_mode=batch_mode, actual_mode=actual_mode)


def _fallback_model_info(spec: ModelSpec, error: str) -> dict:
    """模型元数据无法生成时仍保留固定白名单结构，不重试失败的配置辅助函数。"""
    return {
        "config_key": spec.key,
        "provider": None,
        "model_name": None,
        "endpoint": None,
        "temperature": None,
        "temperature_enabled": tp.enabled(),
        "proxy_mode": spec.proxy_mode,
        "request": {},
        "batch": {"enabled": False, "protocol": None, "endpoint": None, "disabled_reason": ""},
        "summary_error": error,
    }


def _safe_model_info(spec: ModelSpec, *, batch_mode: str, actual_mode: str | None = None) -> dict:
    """构造模型信息；失败时降级为最小白名单，绝不阻止错误报告落盘。"""
    try:
        return model_info(spec, batch_mode=batch_mode, actual_mode=actual_mode)
    except Exception as exc:  # noqa: BLE001 —— 元数据失败不能吞掉整份报告
        return _fallback_model_info(spec, sanitize_exception(exc, spec.cfg))


def _safe_reproducibility(
    spec: ModelSpec, pipeline: dict | None, *, batch_mode: str, workers: int,
    poll_seconds: float, timeout_seconds: float, chunk_size: int, outcome,
) -> dict:
    """构造复现信息；配置畸形或序列化失败时保留最小执行账，不阻塞报告。"""
    try:
        return public_reproducibility(
            spec, pipeline, batch_mode=batch_mode, workers=workers,
            poll_seconds=poll_seconds, timeout_seconds=timeout_seconds,
            chunk_size=chunk_size, outcome=outcome,
        )
    except Exception as exc:  # noqa: BLE001 —— 同 _safe_model_info
        error = sanitize_exception(exc, spec.cfg)
        try:
            actual = actual_mode(batch_mode, outcome)
        except Exception:  # noqa: BLE001 —— 只影响诊断字段
            actual = None
        return {
            "execution": {
                "requested_batch_mode": batch_mode,
                "actual_mode": actual,
                "fallback_reason": None,
                "workers": workers,
                "batch_poll_seconds": poll_seconds,
                "batch_timeout_seconds": timeout_seconds,
                "batch_chunk_size": chunk_size,
                "summary_error": error,
            },
            "invocation": {},
            "generation": {
                "thinking_policy_source": "unknown",
                "has_unpublished_parameters": True,
                "error": error,
            },
            "configuration_fingerprint": None,
        }


def print_numbered(title: str, text: str, write=print) -> None:
    write(f"\n===== {title}（共 {len(text.splitlines())} 行）=====")
    for index, line in enumerate(text.splitlines(), 1):
        write(f"{index:>4}| {line}")


def _print_prompt(args: argparse.Namespace, sample: data.EvalSample, write=print) -> None:
    from evaluate.annotation import build_pipeline

    def numbered(title: str, text: str) -> None:
        print_numbered(title, text, write)

    pipeline = build_pipeline(
        args.step, (args.models or ["preview"])[0], args.corpus_type, llm=False)
    state = pipeline.initial_state(sample)
    numbered("pipeline metadata（离线预览，不执行标注）",
             json.dumps(pipeline.metadata(), ensure_ascii=False, indent=2))
    for name, agent in pipeline.agents.items():
        numbered(f"{name} system prompt", agent.system_prompt)
        numbered(f"{name} 提示语/配置路径", json.dumps({
            "templates": agent.prompt_paths,
            "config": getattr(agent, "table_paths", None) or getattr(agent, "table_path", ""),
        }, ensure_ascii=False, indent=2))
        if name in ("synonym", "all_in_one"):
            content = agent._content(
                state["sentence_a"], state["sentence_b"], state["focus_word"], state["focus_word_b"])
            numbered(f"{name} user message（输入第 {sample.input_line_no} 行）", content)
        elif name == "feature":
            for side, focus_key in (("a", "focus_word"), ("b", "focus_word_b")):
                numbered(f"feature user message（{side} 侧）",
                         agent._content(state[f"sentence_{side}"], state[focus_key]))
        elif name == "schema":
            numbered("schema 动态依赖",
                     "两侧 user message 依赖本次 feature 生成的真实语义特征；"
                     "按本侧关注词选择示例和图式候选。离线预览不构造上游输出，不渲染此消息。"
                     + ("启用查表，命中时不调用模型。" if pipeline.allow_lookup
                        else "禁用特征匹配查表，采用模型结论并校验。"))
        elif name == "judge":
            numbered("judge 动态依赖",
                     "user message 依赖两侧真实 feature/schema 结果，示例按生成的图式对动态选择。"
                     "离线预览不构造上游输出，不渲染此消息。"
                     + ("启用判定查表，命中时不调用模型。" if pipeline.allow_lookup
                        else "禁用判定查表，采用模型结论并校验。"))
