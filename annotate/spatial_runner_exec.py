# encoding: utf8

"""执行一张图、多模型投票运行与投票汇总。"""

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from annotate import spatial_graphs as sg
from annotate import spatial_tools as st
from annotate import voting
from annotate.cli_constants import FORMAL_GRAPHS
from utils.agent import agent_log
from utils.agent import batch_inference as bi
from utils.agent import sync_cache
from utils.settings import config


def _sr():
    from annotate import spatial_runner as sr

    return sr


def _execute_run(
    args,
    spec: sg.GraphSpec,
    corpus_type: str,
    corpus_path,
    records: list[dict],
    agents,
    out_path: str | Path,
    *,
    model_key: str,
    prefill_ltp: bool = False,
    verbose: bool = True,
    log: agent_log.AgentLog | None = None,
) -> dict:
    """用一套已建好的 agent 跑完整张图并落盘

    单模型与多模型的单模型分支共用这一段。``prefill_ltp`` 只表示**这个分支是否负责**
    准备 LTP 句法证据；批大小由 ``--batch-inference`` 决定。多模型模式下协调层统一
    准备一次，各模型分支传 False。
    ``log`` 是跑批入口建好的 agent 日志；本函数补阶段与策略事件，逐 agent 的记录由图节点写。
    """
    out_path = Path(out_path)
    if log is not None:
        log.event(
            "stage_start",
            stage="annotation",
            model=model_key,
            output_file=str(out_path),
            input_records=len(records),
            workers=max(1, int(args.workers)),
        )
    csv_columns = spec.csv_columns if not args.no_pairs_csv else ()
    # 同步 sidecar 的身份/锁校验必须先于 ResultWriter：--overwrite --sync-resume
    # 身份不匹配或锁冲突时，旧结果文件此刻还不能被截断。
    sync_store = None
    writer = None
    try:
        sync_path = _sr()._sync_cache_path(args, out_path, model_key)
        if sync_path is not None and not getattr(args, "no_llm", False):
            sync_store = sync_cache.SyncResultStore(
                sync_path,
                _sr()._sync_identity(model_key, agents),
                resume=bool(getattr(args, "sync_resume", False)),
                logger=lambda message: print(f"[{model_key}] {message}", flush=True),
                sanitize=_sr()._sync_sanitizer(model_key),
            )
            for agent in agents.values():
                agent.sync_store = sync_store
        writer = _sr().ResultWriter(
            out_path,
            counter_names=spec.counter_names,
            tally=spec.tally,
            corpus_type=corpus_type,
            config_tables=_sr()._config_tables(agents),
            # 成对信息 csv：三条正式图默认导出（--no-pairs-csv 关），列序由图给。
            csv_columns=csv_columns,
            model_name=model_key if not args.no_llm else None,
            overwrite=args.overwrite,
            progress_prefix="" if verbose else f"[{model_key}] ",
        )
        if sync_store is not None:
            writer.extra_summary["sync_cache"] = sync_store.summary()
        graph = spec.build(agents, writer)
        if spec.name in FORMAL_GRAPHS:
            writer.extra_summary["annotation_mode"] = spec.name
        writer.extra_summary["structured_retry"] = {
            name: agent.allow_structured_retry for name, agent in agents.items()
        }
        # 限额筛选口径进汇总：事后拿到结果能直接看出这轮是顺序/随机/比例/对齐、种子多少。
        if getattr(args, "filter_stats", None):
            writer.extra_summary["selection"] = dict(args.filter_stats)
        # 实际生效的请求策略（超时/重试/退避）写进汇总：事后看到某轮特别慢，
        # 能直接判断是模型慢还是重试多，不必翻 config.py 与模型配置去猜
        first_agent = next(iter(agents.values()), None)
        policy = getattr(first_agent, "retry_policy", None)
        if policy:
            writer.extra_summary["request_policy"] = dict(policy)
        # 启动信息与汇总共用已解析的实际值，不重读模型配置；多模型分支也不能因 verbose=False 漏报。
        retry_settings = {
            name: writer.extra_summary[name]
            for name in ("structured_retry", "request_policy")
            if name in writer.extra_summary
        }
        print(
            f"{writer.progress_prefix}重试策略："
            + "；".join(
                f"{name}={json.dumps(value, ensure_ascii=False)}"
                for name, value in retry_settings.items()
            ),
            flush=True,
        )
        if log is not None:
            log.event(
                "retry_policy", stage="annotation", model=model_key, **retry_settings
            )
            # 把本轮 agent 日志的路径写进 .summary.json：事后拿到一份结果，能顺着汇总直接找到
            # 它是哪一轮跑出来的、每个 agent 当时怎么判的，不必在 log/ 里按时间猜。
            if getattr(log, "path", None) is not None:
                writer.extra_summary["agent_log_file"] = str(log.path)
            if getattr(log, "jsonl_path", None) is not None:
                writer.extra_summary["agent_log_jsonl"] = str(log.jsonl_path)

        if verbose:
            print(f"输入语料：{corpus_path}（{len(records)} 条）")
            print(f"输出文件：{out_path}")
            print(f"图：{spec.name}（{spec.doc}）")
            print("agent：" + "；".join(agent.describe() for agent in agents.values()))
            # 逐张打印本次实际读的配置表（含 --alter-rules 换过的那张）：缺表/空表当场说清楚。
            # 「表为空 → 一条都不改写却不提示」曾是最容易误读成「代码没接上」的情形，这一块就是
            # 把「配置缺内容」与「代码有问题」分开的地方
            _sr()._print_config_tables(agents)
            # 关注词表推得出来吗：推不出来（筛选配置改名、取词表的前缀对不上）就该在这里报，
            # 而不是等每条记录都静默回落成 match_tree[0]
            print(
                "关注词表："
                + "；".join(
                    f"{kind} {len(words)} 个"
                    for kind, words in st.load_focus_vocab(corpus_type).items()
                )
            )
            if args.no_pairs_csv:
                print("成对信息 csv：本次不导出（--no-pairs-csv）")
            elif spec.csv_columns:
                print(
                    f"成对信息 csv：收尾导出到 {st.pairs_csv_path(out_path)}（--no-pairs-csv 可关）"
                )
            else:
                # 非 pair 图的记录里没有成对字段：默认开着也导不出东西，说清楚而不是静悄悄少一个产物
                print(
                    f"提示：本图（{spec.name}）的记录不是成对形状，没有可导出的成对列，本次不导 csv"
                )

        batch_session = None
        if (
            not args.no_llm
            and getattr(args, "batch", "off") == "native"
            and getattr(args, "feature_deep", False)
            and "feature" in spec.needs
        ):
            raise SystemExit(
                "错误：--batch native 不能与 --feature-deep 同用（deep agent 的工具回合无法交给原生 Batch）"
            )
        if not args.no_llm and getattr(args, "batch", "off") != "off":
            profile = bi.batch_profile(model_key)
            if profile.enabled:
                # 多模型投票时每个模型必须各用一份 sidecar，否则会把别的模型的结果回放进来。
                # 推导与启动前路径检查共用 _batch_cache_path，避免两处算出不同路径。
                cache_path = _sr()._batch_cache_path(args, out_path, model_key)
                batch_session = bi.BatchSession(
                    profile,
                    cache_path=cache_path,
                    poll_seconds=getattr(
                        args, "batch_poll_seconds", config.BATCH_POLL_SECONDS
                    ),
                    timeout_seconds=getattr(
                        args, "batch_timeout_seconds", config.BATCH_TIMEOUT_SECONDS
                    ),
                    chunk_size=getattr(
                        args, "batch_chunk_size", config.BATCH_CHUNK_SIZE
                    ),
                    retry_policy=policy,
                    resume=bool(getattr(args, "batch_resume", False)),
                    strict_native=getattr(args, "batch", "auto") == "native",
                )
                if verbose:
                    print(f"批处理：{profile.describe()}")
                    if getattr(args, "feature_deep", False) and "feature" in spec.needs:
                        print(
                            "批处理：--feature-deep 的特征子 agent 只能同步回退（原生 Batch 跑不了工具回合）"
                        )
            elif getattr(args, "batch", "auto") == "native":
                raise SystemExit(f"错误：--batch native 不可用 —— {profile.describe()}")
            elif verbose:
                print(f"批处理：{profile.describe()}（回退同步执行）")

        if not args.no_llm:
            if prefill_ltp:
                # 句法证据必须在 worker 前准备好；--batch-inference 只决定 LTP 批大小。
                _sr()._prefill(
                    records,
                    agents,
                    spec,
                    batch=args.batch_inference,
                    corpus_type=corpus_type,
                )
            if batch_session is None:
                # 闸门的原句在这里一次判完（去重）。图已经建好——接线错在花钱之前就报出来，于是这份
                # 去重账补写到 writer 上，与语料类型、配置表一并进汇总（见 ResultWriter.reality_prefill）
                writer.reality_prefill = _sr()._prefill_reality(
                    records, agents, spec, args.workers, verbose=verbose
                )
            elif verbose and "reality" in spec.needs:
                print(
                    "reality 预填充：批处理模式下由第一波批量请求统一提交（按 user message 去重）"
                )

        # 一条语料的每个目标词位置各能改出好几个待选句，每个待选句一个状态、一条记录，
        # 所以状态数一般多于语料条数
        states = spec.init_states(records, agents, str(out_path))
        # 发送次序：同关注词的记录连续提交，让同一条稳定前缀在 5 分钟缓存窗口内
        # 连续命中。最终落盘顺序仍由 ResultWriter.finish() 按行号/候选重排。
        scheduled_states = _sr()._order_states_for_run(states, agents)
        if verbose:
            print(
                f"处理状态：{len(records)} 条输入 → {len(states)} 个状态（正式标注不再展开句对）"
            )
            if scheduled_states is not states:
                print("缓存调度：按两侧关注词分组发送；最终输出顺序不变")
        # 转化链的两个分母（D5）补写到 writer 上、进汇总（与 reality_prefill / agent_stats 同一套路）
        writer.input_records = len(records)
        writer.expanded_states = len(states)
        started = time.time()

        if batch_session is not None:
            if verbose:
                strategy = (
                    "原生严格模式，不回退同步"
                    if getattr(args, "batch", "auto") == "native"
                    else "原生优先，失败回退同步"
                )
                print(f"批处理：{len(states)} 个状态进入波次执行（{strategy}）")
            # 批量波次会把同一条候选重放多次；候选预算必须跨波次保留同一份，
            # 否则每条候选每波都会拿到一份新预算，max_requests 形同虚设。
            scopes = {
                id(state): agents.new_budget_scope() for state in scheduled_states
            }

            def run_batch_state(state):
                with agents.use_budget_scope(scopes[id(state)]):
                    return graph.invoke(state, {"recursion_limit": 60})

            bi.run_waves(
                scheduled_states,
                run_batch_state,
                batch_session,
                fallback_workers=max(1, args.workers),
            )
            writer.extra_summary["batch"] = batch_session.summary()
            if verbose:
                batch_summary = batch_session.summary()
                print(
                    f"批处理账：{batch_summary['waves']} 波／{batch_summary['items_collected']} 项"
                    f"／成功 {batch_summary['items_completed']}／失败 {batch_summary['items_failed']}"
                    f"／回退同步 {batch_summary['fallback_items']}／缓存回放 {batch_summary['cache_hits']}"
                )
        else:

            def run_state(state):
                # 一条状态 = 一条候选，候选预算在这个作用域内累计（见 AgentSet.budget_scope）；
                # 作用域按线程隔离，--workers N 下各条候选互不串账
                with agents.budget_scope():
                    return graph.invoke(state, {"recursion_limit": 60})

            with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
                # 结果已在 save 节点落盘，这里只需驱动跑完；map 按输入顺序产出，异常会在此处抛出
                for _ in pool.map(run_state, scheduled_states):
                    pass

        # 各 agent 的调用账（往返数、重试数与缓存命中数）：跑完才齐，收尾补写到 writer 上、进汇总
        writer.agent_stats = {name: agent.stats() for name, agent in agents.items()}
        if spec.name == "all_in_one":
            stats = writer.agent_stats["all_in_one"]
            # 旧字段保留，但只从同步统计取得；原生提交成本只看 BatchSession.summary。
            logical, actual = stats.get("requests", 0), stats.get("actual_requests", 0)
            writer.extra_summary["all_in_one_calls"] = {
                "rounds": logical,
                "requests": actual,
                "retried": max(0, actual - logical),
                "transport_retries": stats.get("retries", 0),
                "internal_requests": stats.get("internal_requests", 0),
                "counting": "rounds=同步逻辑执行；requests=回调观测的同步模型开始；retried=开始数超出逻辑执行数部分，"
                "不等于结构补发次数；原生 Batch 另见 batch；pair_llm_calls 仅旧诊断，不是请求数",
            }
        if sync_store is not None:
            writer.extra_summary["sync_cache"] = sync_store.summary()
        summary = writer.finish()
        if verbose:
            print(
                f"\n完成 {summary['count']} 条记录（{len(records)} 条语料），用时 {summary['elapsed_seconds']} 秒"
                f"（总耗时 {round(time.time() - started, 1)} 秒）"
            )
            for name in spec.counter_names:
                print(f"{name}：{summary[name]}")
            _sr()._print_admission(summary)
            _sr()._print_agent_stats(writer.agent_stats)
            print(f"汇总文件：{summary['summary_file']}")
        if log is not None:
            log.event(
                "stage_end",
                stage="annotation",
                model=model_key,
                output_file=str(out_path),
                count=summary.get("count", 0),
                elapsed_seconds=summary.get("elapsed_seconds", 0),
            )
        return {"summary": summary, "writer": writer, "states": states}
    finally:
        if sync_store is not None:
            sync_store.close()
        if writer is not None:
            writer._close()


def _model_agent_stats(
    name: str,
    results: dict[str, dict],
    agents_by_model: dict | None,
) -> dict:
    """取一个模型的 agent 调用账：成功用 writer 快照，失败用现存活 agent 的快照

    成功模型的 writer.agent_stats 是收尾时写进结果汇总的那一份，必须沿用它；
    失败模型没有 result，只能读它失败前已经累计在 agent 实例上的 stats。
    两条路各自只取一份，不能相加，否则会把同一批调用重复记账。
    """
    result = results.get(name)
    if result is not None:
        return result["writer"].agent_stats
    return {
        agent_name: agent.stats()
        for agent_name, agent in ((agents_by_model or {}).get(name) or {}).items()
    }


def _model_summary_entry(
    name: str,
    weights: dict[str, int],
    raw_paths: dict[str, Path],
    results: dict[str, dict],
    failed: dict[str, BaseException],
    model_records: dict[str, list[dict]],
    *,
    agents_by_model: dict | None = None,
) -> dict:
    """汇总里每个模型一条：跑成功的照旧，失败的标 status=failed 并留下错误与已参与票数

    失败模型也占一条，是为了让事后拿到 .summary.json 的人能一眼区分
    “这个模型没票”是它整轮都没跑起来，还是它跑了但一直弃权。若失败前已经
    建好 agent 并产生过调用，也把那份 stats 附上，避免汇总里看不到已花的 token。
    """
    result = results.get(name)
    if result is not None:
        writer = result["writer"]
        return {
            "name": name,
            "weight": weights[name],
            "output_file": str(raw_paths[name]),
            "status": "ok",
            "count": result["summary"]["count"],
            "elapsed_seconds": result["summary"]["elapsed_seconds"],
            "agent_stats": writer.agent_stats,
            "reality_prefill": writer.reality_prefill,
            "request_policy": writer.extra_summary.get("request_policy"),
            "structured_retry": writer.extra_summary.get("structured_retry"),
            "selection": writer.extra_summary.get("selection"),
            **(
                {"all_in_one_calls": writer.extra_summary["all_in_one_calls"]}
                if "all_in_one_calls" in writer.extra_summary
                else {}
            ),
            "batch": writer.extra_summary.get("batch"),
        }
    exc = failed.get(name)
    entry = {
        "name": name,
        "weight": weights[name],
        "output_file": str(raw_paths[name]),
        "status": "failed",
        "error": repr(exc) if exc is not None else "未运行",
        "count": len(model_records.get(name) or []),
    }
    # 模型在构造/预填充/生成本身就失败时，可能仍有已发出的请求；有就补上，
    # 没有（如构建阶段就抛错）不写空块，保持旧汇总形状。
    stats = _sr()._model_agent_stats(name, results, agents_by_model)
    if stats:
        entry["agent_stats"] = stats
    return entry


def _voting_extra_summary(
    args,
    spec,
    weights,
    final_records,
    model_names,
    results,
    failed,
    model_records,
    log,
    raw_paths,
    *,
    agents_by_model: dict | None = None,
) -> dict:
    """最终投票 writer 的汇总块；独立成函数，便于核对它与各模型 summary 的口径一致。"""
    return {
        **({"annotation_mode": spec.name} if spec.name in FORMAL_GRAPHS else {}),
        "voting": voting.summarize_voting(final_records),
        "model_names": list(model_names),
        "voting_weights": dict(weights),
        **(
            {"selection": dict(args.filter_stats)}
            if getattr(args, "filter_stats", None)
            else {}
        ),
        **(
            {"failed_models": {name: repr(exc) for name, exc in failed.items()}}
            if failed
            else {}
        ),
        **(
            {"agent_log_file": str(log.path), "agent_log_jsonl": str(log.jsonl_path)}
            if log.path is not None and log.jsonl_path is not None
            else {}
        ),
        # 失败模型也留一条（status=failed + error）：事后看汇总能直接分辨
        # “这个模型没票”是设计如此，还是它那一轮炸了
        "models": [
            _sr()._model_summary_entry(
                name,
                weights,
                raw_paths,
                results,
                failed,
                model_records,
                agents_by_model=agents_by_model,
            )
            for name in model_names
        ],
    }


def _run_multi_model_impl(
    args,
    spec,
    corpus_type,
    corpus_path,
    records: list[dict],
    out_path: Path,
    model_names: list[str],
    weights: dict[str, int],
    *,
    log: agent_log.AgentLog,
    results: dict[str, dict],
    agents_by_model: dict | None = None,
) -> dict:
    """多模型投票：每个模型独立跑完整张图，再逐候选加权投票

    并行边界在**模型**这一层：模型之间互不共享 agent、缓存与 writer；
    每个模型内部仍按 --workers 并发跑候选。原始结果各写自己的文件，
    最终投票结果写用户 --out-file 指定的那一个，下游读取方式与单模型一致。

    **单个模型失败不作废整轮**：失败模型已落盘的记录照常参与投票，没落盘的按缺票
    计（见 voting.aggregate_votes 的 missing_models / incomplete），受影响记录转人工
    复核；只有全部模型都失败、没有可投的票时才抛错。
    """
    if args.model_workers < 0:
        raise SystemExit("错误：--model-workers 不能为负数")
    model_workers = args.model_workers or len(model_names)
    raw_dir, raw_paths = voting.model_output_paths(out_path, model_names)
    csv_columns = spec.csv_columns if not args.no_pairs_csv else ()
    voting_csv_columns = csv_columns
    if csv_columns:
        # 最终 csv 在原有的成对列后追加投票审计列；原始各模型的 csv 仍用原列序
        voting_csv_columns = csv_columns + (
            ("投票状态", "voting.status"),
            ("获胜标签", "voting.winner_label"),
            ("获胜模型", "voting.winner_model"),
            ("有效权重", "voting.valid_weight"),
            ("配置权重", "voting.configured_weight"),
            ("缺票模型", "voting.missing_models"),
        )

    print(
        f"多模型投票：{len(model_names)} 个模型（权重 "
        + "，".join(f"{n}={weights[n]}" for n in model_names)
        + "）"
    )
    print(f"最终输出：{out_path}")
    print(f"各模型原始结果：{raw_dir}/")
    print(f"模型并发：{model_workers}；每个模型内部 --workers={max(1, args.workers)}")

    overrides = _sr()._build_overrides(args, spec)
    # 注册表由外层传入：某个模型中途失败时，外层 finally 仍能读到已建 agent
    # 的调用账，把失败前已消耗的 token 记进运行日志。直接调用本函数时可省略。
    if agents_by_model is None:
        agents_by_model = {}
    for name in model_names:
        print(f"  准备模型 {name}（voting_weight={weights[name]}）")
        agents_by_model[name] = _sr()._build_model_agents(
            args, spec, corpus_type, name, overrides
        )
        _sr()._attach_agent_log(agents_by_model[name], log)

    # 清单按「模型.agent」命名，同一个 agent 名在不同模型下各有一条，事后能看出
    # 这一轮到底建了几套、各自读哪份提示语与配置表。
    log.agents_ready(
        {
            f"{model_name}.{agent_name}": agent
            for model_name, model_agents in agents_by_model.items()
            for agent_name, agent in model_agents.items()
        }
    )

    first_agents = agents_by_model[model_names[0]]
    _sr()._print_config_tables(first_agents)
    print(
        "关注词表："
        + "；".join(
            f"{kind} {len(words)} 个"
            for kind, words in st.load_focus_vocab(corpus_type).items()
        )
    )
    if args.no_pairs_csv:
        print("成对信息 csv：本次不导出（--no-pairs-csv）")
    elif spec.csv_columns:
        print(
            f"成对信息 csv：收尾导出到 {st.pairs_csv_path(out_path)}（--no-pairs-csv 可关）"
        )
    else:
        print(
            f"提示：本图（{spec.name}）的记录不是成对形状，没有可导出的成对列，本次不导 csv"
        )

    # LTP 是模型无关的：整批只准备一次，避免几个模型线程重复做同一批句法分析。
    # 证据必须在模型线程开跑前准备好（消息侧只读 st.syntax_text）；--batch-inference
    # 只决定 LTP 一次前向的批大小，关闭时逐句准备（chunk_size=1）。
    if not args.no_llm:
        _sr()._prefill(
            records,
            first_agents,
            spec,
            batch=args.batch_inference,
            corpus_type=corpus_type,
        )

    started = time.time()
    results.clear()
    errors: list[tuple[str, BaseException]] = []
    log.event("voting_start", models=list(model_names), weights=dict(weights))
    with ThreadPoolExecutor(max_workers=max(1, model_workers)) as pool:
        futures = {
            pool.submit(
                _sr()._execute_run,
                args,
                spec,
                corpus_type,
                corpus_path,
                records,
                agents_by_model[name],
                raw_paths[name],
                model_key=name,
                prefill_ltp=False,
                verbose=False,
                log=log,
            ): name
            for name in model_names
        }
        for future in as_completed(futures):
            name = futures[future]
            try:
                results[name] = future.result()
                print(
                    f"[{name}] 完成 {results[name]['summary']['count']} 条，"
                    f"用时 {results[name]['summary']['elapsed_seconds']} 秒"
                )
            except BaseException as exc:  # 先收集，等其余模型收尾后再抛
                errors.append((name, exc))
                print(f"[{name}] 失败：{exc!r}")
    # 单个模型失败不再作废整轮：它的票按“缺票”记在 voting.missing_models 上，
    # 其余模型照常投票，受影响的记录由 aggregate_votes 标 incomplete 并转人工复核。
    # 只有**全部**模型都失败时才没有可投的票，那时才报错。
    failed: dict[str, BaseException] = dict(errors)
    if failed:
        if len(failed) == len(model_names):
            first_name, first_exc = errors[0]
            raise RuntimeError(
                f"多模型投票中全部模型运行失败（首个：{first_name}）：{first_exc!r}"
            ) from first_exc
        print(
            f"警告：{len(failed)}/{len(model_names)} 个模型失败，按缺票继续投票 —— "
            + "；".join(f"{name}: {exc!r}" for name, exc in errors)
        )
        log.event(
            "model_failed",
            models=list(failed),
            errors={name: repr(exc) for name, exc in errors},
            note="失败模型按缺票参与投票，其余模型继续",
        )

    model_records: dict[str, list[dict]] = {}
    for name in model_names:
        path = raw_paths[name]
        if not path.exists():
            if name in failed:
                # 还没开始落盘就失败了：整份缺票，aggregate_votes 会把它记进 missing_models
                continue
            raise RuntimeError(f"模型 {name} 没有产出结果文件：{path}")
        try:
            model_records[name] = st.read_jsonl(path)
        except (OSError, json.JSONDecodeError) as exc:
            if name in failed:
                # 失败那次的收尾可能留下一行半截记录：读不全就整份按缺票处理，
                # 不能因为一行坏数据把其余四个模型的成果一起扔掉
                print(
                    f"警告：模型 {name} 的部分结果读不出来（{exc!r}），整份按缺票处理"
                )
                continue
            raise
        if name in failed:
            print(
                f"模型 {name} 失败前已落盘 {len(model_records[name])} 条，按现有记录参与投票"
            )

    final_records = voting.combine_model_records(
        spec.name,
        model_records,
        weights,
        model_names,
        output_file=out_path,
    )
    if not final_records:
        print("警告：所有模型都没有产出可投票的记录，未生成最终结果")
        log.event(
            "voting_end",
            status="empty",
            models=list(model_names),
            **(
                {"failed_models": {name: repr(exc) for name, exc in failed.items()}}
                if failed
                else {}
            ),
        )
        return {}

    # 状态数取第一个**跑成功**的模型：失败模型的 results 条目不存在（也可能恰好是 model_names[0]）
    first_states = next(
        (results[name]["states"] for name in model_names if name in results), []
    )
    voting_writer = _sr().ResultWriter(
        out_path,
        counter_names=spec.counter_names,
        tally=spec.tally,
        corpus_type=corpus_type,
        config_tables=_sr()._config_tables(first_agents),
        csv_columns=voting_csv_columns,
        model_name="voting",
        overwrite=args.overwrite,
        input_records=len(records),
        expanded_states=len(first_states),
        progress_prefix="[voting] ",
    )
    voting_writer.extra_summary = _sr()._voting_extra_summary(
        args,
        spec,
        weights,
        final_records,
        model_names,
        results,
        failed,
        model_records,
        log,
        raw_paths,
        agents_by_model=agents_by_model,
    )
    for record in final_records:
        voting_writer.write(record)
    summary = voting_writer.finish()
    log.event(
        "voting_end",
        status="ok",
        models=list(model_names),
        count=summary.get("count", 0),
        voting=summary.get("voting"),
        output_file=str(out_path),
    )

    print(
        f"\n完成 {summary['count']} 条最终记录（{len(records)} 条语料），"
        f"用时 {summary['elapsed_seconds']} 秒（总耗时 {round(time.time() - started, 1)} 秒）"
    )
    for name in model_names:
        result = results.get(name)
        if result is None:
            print(
                f"  模型 {name}（权重 {weights[name]}）：运行失败，按缺票处理"
                f"（已落盘 {len(model_records.get(name) or [])} 条参与投票）"
            )
            continue
        stats = result["writer"].agent_stats
        logical = sum(item.get("requests", 0) for item in stats.values())
        actual = sum(item.get("actual_requests", 0) for item in stats.values())
        call_failed = sum(item.get("failed", 0) for item in stats.values())
        retries = sum(item.get("retries", 0) for item in stats.values())
        print(
            f"  模型 {name}（权重 {weights[name]}）：同步逻辑执行 {logical} 次／同步模型开始 {actual} 次（原生 Batch 另计）"
            + (f"／{call_failed} 次失败" if call_failed else "")
            + (f"／{retries} 次重试" if retries else "")
        )
    vote_stats = summary["voting"]
    print(
        f"投票：采纳 {vote_stats['accepted']} 条，舍弃 {vote_stats['discarded']} 条"
        f"（平票 {vote_stats['tie']}，无有效票 {vote_stats['no_valid_votes']}）；"
        f"不完整 {vote_stats['incomplete']} 条"
    )
    if vote_stats["labels"]:
        print(
            "  采纳标签："
            + "，".join(f"{k} {v}" for k, v in vote_stats["labels"].items())
        )
    if vote_stats["missing_by_model"]:
        print(
            "  缺票模型："
            + "，".join(
                f"{k} {v} 条" for k, v in vote_stats["missing_by_model"].items()
            )
        )
    for name in spec.counter_names:
        print(f"{name}：{summary[name]}")
    _sr()._print_admission(summary)
    print(f"汇总文件：{summary['summary_file']}")
    return summary
