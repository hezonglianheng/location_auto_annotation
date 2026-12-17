# encoding: utf8

"""空间语义标注跑批：读取合格句对 → feature → schema → judge → 落盘汇总。

语料提取见 extract/sentence_extract.py，机械替换及两侧检查见 replace/sentence_replace.py。
正式 pair/synonym/all_in_one 图只消费替换阶段的句对，不展开候选、不重新筛选、不准备句法证据。
原句和替换句各用自己的关注词与三元组，特征/图式示例从 config_files/<语料类型>/annotate/<步骤>_examples.json5 按词选择。
single/alter_check 保留为显式诊断图，不是正式句对标注入口。

默认输入：results/location_pairs.jsonl（方位词）、results/direction_pairs.jsonl（趋向动词）。
--limit/--offset 按通过两侧检查的句对计数。结果为 JSONL、同名 CSV（可关闭）及 summary.json，
收尾按 (line_no, candidate.index) 排序，可与 all_in_one.py 对账。模型执行日志见 log/。

--limit 的抽取方式由 --limit-mode 决定（与 replace 的四种模式平行）：
sequential（默认，按文件顺序）、random（随机 X 条，需 --seed）、proportional
（按无向关注词对的比例分层，上-下 与 下-上 同层，需 --seed）、aligned（用
--reference-file 指定一份 annotate 结果文件，读取其中全部句对并逐条对回当前 pairs）。三种抽样模式
流式读取，不把整份语料放进内存；aligned 只为 reference 的句对身份保留一份索引。

用法：
    python annotate --corpus results/location_pairs.jsonl --limit 5
    python annotate --corpus results/direction_pairs.jsonl --corpus-type 趋向动词 --limit 20
    python annotate --workers 4 --limit 200
    python annotate --limit 200 --limit-mode random --seed 0
    python annotate --limit 200 --limit-mode proportional --seed 0
    python annotate --reference-file results/location_annotated.jsonl
    python annotate --no-llm --batch off --limit 5
    python annotate --models model-a model-b --workers 4
    python annotate --batch native --batch-resume --batch-cache results/run.batch-cache.jsonl
    python annotate --list-graphs
    python annotate --engine all-in-one --limit 1
    python annotate --graph all_in_one --models model-a model-b
    python annotate --graph pair --print-prompt

--models 保留模型独立执行与加权投票，缺票及平票转人工复核。--batch auto 优先使用原生 Batch，
不可用时明确回退同步；native 不允许回退。批处理仅包含特征、图式和判定波次，查表优先级不变。
完整命令与服务器迁移注意事项见 instructions/archive/stage-migration.md。
"""

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if __name__ == "__main__":
    # 直接运行实现模块时也先走轻量 CLI，--help 不会触发下面的 LTP/torch 导入。
    from annotate import cli
    raise SystemExit(cli.main())


from utils.agent import agent_log
from utils.agent import agents as agent_factory
from utils.agent import batch_inference as bi
from utils.agent import sync_cache
from utils.settings import config
from annotate import limit_sampler as ls
from annotate import material_paths
from annotate import spatial_agents as sa
from annotate import spatial_graphs as sg
from annotate import spatial_tools as st
from annotate import token_usage as tu
from annotate import voting
from annotate.cli_constants import DEFAULT_MODEL, FORMAL_GRAPHS
from utils.agent import temperature_policy as tp
from replace import corpus_pairs as cp
from utils.pipeline import file_paths
from utils.corpus.corpus_metadata import (
    ProfileError,
    default_annotated_filename,
    default_corpus_filename,
    default_pairs_filename,
    load_profile_metadata,
)

from .spatial_runner_io import (
    ResultWriter,
    _validate_multi_model_outputs,
    _validate_run_outputs,
)
from .spatial_runner_display import (
    _config_reports,
    _config_tables,
    _print_admission,
    _print_agent_stats,
    _print_config_tables,
    _print_graphs,
    _print_numbered,
    _print_prompt,
    _print_selection,
    _warn_corpus_type_mismatch,
)
from .spatial_runner_setup import (
    _attach_agent_log,
    _batch_cache_path,
    _build_model_agents,
    _build_overrides,
    _material_inputs,
    _order_states_for_run,
    _prefill,
    _prefill_reality,
    _reference_inputs,
    _start_agent_log,
    _sync_cache_path,
    _sync_identity,
    _sync_sanitizer,
)
from .spatial_runner_exec import (
    _execute_run,
    _model_agent_stats,
    _model_summary_entry,
    _run_multi_model_impl,
    _voting_extra_summary,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CORPUS = _PROJECT_ROOT / "results" / default_corpus_filename(st.DEFAULT_CORPUS_TYPE)
"""默认语料：默认配置目录（localization）的那一份。按目录取用见 default_corpus_filename"""


def parse_args(argv: list[str] | None = None):
    """兼容入口：实际解析在 annotate.cli。"""
    from annotate import cli

    return cli.parse_args(argv)


def add_batch_args(parser) -> None:
    """兼容入口：批量推理参数的实际定义在 annotate.cli。"""
    from annotate import cli

    return cli.add_batch_args(parser)

def _run_single_model(args, spec, corpus_type, corpus_path, records, out_path: Path, model_key: str) -> dict:
    """原有单模型路径：行为、输出文件与汇总形状保持不变"""
    csv_columns = spec.csv_columns if not args.no_pairs_csv else ()
    cache_path = _batch_cache_path(args, out_path, model_key)
    sidecars = list(
        bi.sidecar_paths(cache_path)
        if not args.no_llm and getattr(args, "batch", "off") != "off"
        else ()
    )
    sync_path = _sync_cache_path(args, out_path, model_key) if not args.no_llm else None
    if sync_path is not None:
        sidecars.extend(sync_cache.validate_sidecar_paths(sync_path))
    # 先做无副作用的路径检查，再建模型/写任何文件：参数错了不该先花启动成本，
    # 更不能让 BatchSession 在检查前截断恰好被 --batch-cache 指到的语料。
    _validate_run_outputs(
        corpus_path,
        out_path,
        csv_columns=csv_columns,
        overwrite=args.overwrite,
        extra_outputs=sidecars,
        extra_inputs=(*_reference_inputs(args), *_material_inputs(args, corpus_type)),
    )
    overrides = _build_overrides(args, spec)
    agents = _build_model_agents(args, spec, corpus_type, model_key, overrides)
    log = _start_agent_log(args, spec, corpus_type, corpus_path, out_path, model_key=model_key)
    result = None
    try:
        _attach_agent_log(agents, log)
        log.agents_ready(agents)
        result = _execute_run(
            args,
            spec,
            corpus_type,
            corpus_path,
            records,
            agents,
            out_path,
            model_key=model_key,
            # 这个分支允许预填充；是否真的执行由 args.batch_inference 决定（见 _execute_run）。
            prefill_ltp=True,
            verbose=True,
            log=log,
        )
        return result
    except BaseException as exc:
        log.event("run_error", stage="single", error=repr(exc))
        raise
    finally:
        # 跑批中途异常时 result 为 None，但已经建好的 agent 仍持有失败前的调用账
        # （含已观测的 token）。不能只从成功返回的 writer 取，否则这批用量会整笔丢失。
        stats = (
            result["writer"].agent_stats
            if result is not None
            else {name: agent.stats() for name, agent in agents.items()}
        )
        summary = log.finish(
            agent_stats=stats,
            extra={"usage_totals": tu.totals(stats.values())} if stats else None,
        )
        if summary.get("log_file"):
            print(f"[Agent日志] 已写入 {summary['log_file']}（同名 .jsonl 为机器可读版本）")


def _run_multi_model(
    args,
    spec,
    corpus_type,
    corpus_path,
    records: list[dict],
    out_path: Path,
    model_names: list[str],
    weights: dict[str, int],
) -> dict:
    """多模型投票的日志外壳：建一份共享日志，跑完（或失败）都把汇总收尾。

    每个模型的原始输出、投票结果都写在同一份 annotate-log 里，记录用 model 字段与
    stage_start 的 output_file 区分；这样一次 --models 只会留下一个时间戳、两份文件，
    不必在 log/ 里按模型再拼文件名。
    """
    _validate_multi_model_outputs(args, spec, corpus_path, Path(out_path), model_names, corpus_type)
    log = _start_agent_log(
        args,
        spec,
        corpus_type,
        corpus_path,
        Path(out_path),
        model_key="、".join(model_names),
        extra={"models": list(model_names), "voting_weights": dict(weights)},
    )
    results: dict[str, dict] = {}
    # 已建 agent 的注册表。某个模型失败时 results 里没有它，但 agents_by_model
    # 仍持有它失败前累计的 stats；收尾据此补账，避免整轮 token 被少算。
    agents_by_model: dict[str, dict] = {}
    try:
        return _run_multi_model_impl(
            args,
            spec,
            corpus_type,
            corpus_path,
            records,
            out_path,
            model_names,
            weights,
            log=log,
            results=results,
            agents_by_model=agents_by_model,
        )
    except BaseException as exc:
        log.event("run_error", stage="multi", error=repr(exc))
        raise
    finally:
        merged = {
            f"{name}.{agent_name}": item
            for name in model_names
            for agent_name, item in _model_agent_stats(
                name, results, agents_by_model
            ).items()
        }
        summary = log.finish(
            agent_stats=merged,
            extra={"usage_totals": tu.totals(merged.values())} if merged else None,
        )
        if summary.get("log_file"):
            print(f"[Agent日志] 已写入 {summary['log_file']}（同名 .jsonl 为机器可读版本）")

def main(argv: list[str] | None = None) -> None:
    """兼容入口：解析仍走轻量 annotate.cli。"""
    from annotate import cli

    return cli.main(argv)


def run(args) -> None:
    """执行已解析的参数；只在真正跑批时调用（此时重依赖已导入）。"""
    if args.list_graphs:
        _print_graphs()
        return

    # 配置目录必须存在且元数据合法：在解析语料、读取模型配置、写任何文件之前校验。
    # --print-prompt 也走这里，缺失或别名冲突不会回退到其他配置。
    project_root = Path(config._PROJECT_ROOT)
    raw_corpus_type = args.corpus_type
    corpus_type = st.normalize_corpus_type(raw_corpus_type)
    try:
        # 用原始输入校验，保留 resolve_profile 对旧别名冲突目录的拒绝（不回退到其他配置）。
        load_profile_metadata(project_root, raw_corpus_type if raw_corpus_type else corpus_type)
    except (ProfileError, ValueError) as exc:
        raise SystemExit(f"错误：{exc}") from exc

    selected_models = list(args.models) if args.models else [args.model]
    if len(set(selected_models)) != len(selected_models):
        raise SystemExit("错误：--models 里有重复的模型配置名")
    multi_model = len(selected_models) > 1
    if args.models and not multi_model:
        print(f"提示：--models 只给了一个模型（{selected_models[0]}），按单模型模式运行")
    if multi_model and args.no_llm and not args.print_prompt:
        raise SystemExit("错误：--models 多模型投票必须有模型判定，不能与 --no-llm 同用")
    # args.corpus_type 已被 argparse 规范化（None 仍是 None），这里才落默认值：
    # 落到 None 上就分不清「没指定」与「显式指定」，启动打印要说出类型是哪来的
    spec = sg.get_graph(args.graph)
    if args.corpus:
        corpus_path = Path(args.corpus)
    else:
        default_name = (
            default_pairs_filename(corpus_type)
            if spec.name in FORMAL_GRAPHS
            else default_corpus_filename(corpus_type)
        )
        corpus_path = project_root / "results" / default_name
    print(f"语料类型：{corpus_type}（{'--corpus-type' if args.corpus_type else '默认'}）")
    print(f"配置目录：config_files/{corpus_type}/")
    _warn_corpus_type_mismatch(corpus_path, corpus_type)

    if spec.name in FORMAL_GRAPHS:
        if args.all_candidates:
            print("提示：--all-candidates 为旧命令兼容参数；现在一行一个合格句对，不再展开候选。")
        if args.no_syntax or args.batch_inference:
            print("提示：正式标注不准备句法；--no-syntax / --batch-inference 不改变本次输入或执行。")
        reference = Path(args.reference_file) if args.reference_file else None
        if reference is not None and not reference.is_file():
            raise FileNotFoundError(f"找不到 reference 文件 {reference}")
        selection = ls.select_pairs(
            corpus_path,
            limit=args.limit,
            mode=args.limit_mode,
            seed=args.seed,
            corpus_type=corpus_type,
            offset=args.offset,
            reference_file=reference,
        )
        records = st.prepare_selected_records(selection.records)
        args.filter_stats = selection.stats
        _print_selection(selection.stats)
    else:
        records = st.read_corpus(corpus_path, limit=args.limit, offset=args.offset, judge_only=True)
        if args.limit is not None and len(records) < args.limit:
            print(
                f"警告：可用判定语料只有 {len(records)} 条，少于计数限制 {args.limit} 条；"
                "已按实际数量运行"
                + (f"（已跳过 offset={args.offset} 条可用语料）" if args.offset else "")
            )
    if not records:
        print(f"没有从 {corpus_path} 读到可用于判定的记录")
        return

    if args.feature_deep and "feature" not in spec.needs:
        # 图不建 feature agent，这个开关就无从生效；静默忽略会让人以为 deep 跑过了
        print(f"提示：--feature-deep 对本图（{spec.name}）无效——它不建 feature agent")

    # 必须早于路径生成、模型配置/权重读取、预热、日志及任何写入。多模型也只预览共同输入。
    if args.print_prompt:
        _print_prompt(args, spec, corpus_type, records)
        return
    weights: dict[str, int] = {}
    if multi_model:
        for name in selected_models:
            cfg = agent_factory.load_model_config(name)
            weights[name] = voting.normalize_weight(cfg.get(voting.VOTING_WEIGHT_FIELD), model_name=name)

    if args.out_file:
        out_path = Path(args.out_file)
    else:
        out_dir = Path(args.out_dir) if args.out_dir else project_root / "results"
        out_path = out_dir / default_annotated_filename(corpus_type)

    if multi_model:
        _run_multi_model(args, spec, corpus_type, corpus_path, records, out_path, selected_models, weights)
    else:
        _run_single_model(args, spec, corpus_type, corpus_path, records, out_path, selected_models[0])


__all__ = [
    'DEFAULT_CORPUS',
    'DEFAULT_MODEL',
    'FORMAL_GRAPHS',
    'ProfileError',
    'ResultWriter',
    '_PROJECT_ROOT',
    '_attach_agent_log',
    '_batch_cache_path',
    '_build_model_agents',
    '_build_overrides',
    '_config_reports',
    '_config_tables',
    '_execute_run',
    '_material_inputs',
    '_model_agent_stats',
    '_model_summary_entry',
    '_order_states_for_run',
    '_prefill',
    '_prefill_reality',
    '_print_admission',
    '_print_agent_stats',
    '_print_config_tables',
    '_print_graphs',
    '_print_numbered',
    '_print_prompt',
    '_print_selection',
    '_reference_inputs',
    '_run_multi_model',
    '_run_multi_model_impl',
    '_run_single_model',
    '_start_agent_log',
    '_sync_cache_path',
    '_sync_identity',
    '_sync_sanitizer',
    '_validate_multi_model_outputs',
    '_validate_run_outputs',
    '_voting_extra_summary',
    '_warn_corpus_type_mismatch',
    'add_batch_args',
    'agent_factory',
    'agent_log',
    'bi',
    'config',
    'cp',
    'default_annotated_filename',
    'default_corpus_filename',
    'default_pairs_filename',
    'file_paths',
    'load_profile_metadata',
    'ls',
    'main',
    'material_paths',
    'parse_args',
    'run',
    'sa',
    'sg',
    'st',
    'sync_cache',
    'tp',
    'tu',
    'voting',
]
