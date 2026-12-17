# encoding: utf8

"""跑批启动/预览/统计的控制台打印与配置表报告。"""

from pathlib import Path

from annotate import spatial_agents as sa
from annotate import spatial_graphs as sg
from annotate import spatial_tools as st
from annotate import token_usage as tu
from utils.corpus.corpus_metadata import default_corpus_filename


def _sr():
    from annotate import spatial_runner as sr

    return sr


def _print_graphs() -> None:
    print("可用的图（--graph <名字>）：")
    for spec in sg.GRAPHS.values():
        print(f"  {spec.name:<12}需要 agent：{'、'.join(spec.needs)}")
        print(f"  {' ' * 12}{spec.doc}")
        print(f"  {' ' * 12}产出：results/{spec.prefix}/")
        print(f"  {' ' * 12}默认 limit：{spec.default_limit}")


def _warn_corpus_type_mismatch(corpus_path: Path, corpus_type: str) -> None:
    """语料文件名像**另一类**语料时提醒一句（只提醒，不改类型——类型只由 --corpus-type 决定）

    防的是 `--corpus results/direction_corpus.jsonl` 这类旧命令：不给类型就跑，四张表会静默
    按方位词那组读，结果看着像跑完了、口径却全错。这里只在文件名恰好命中另一类的默认语料名
    （含采样前缀 sampled_）时出声，不做任何推断——猜错时同样是静默读错一整组表。
    """
    name = corpus_path.name
    if name.startswith("sampled_"):
        name = name[len("sampled_") :]
    others = {
        default_corpus_filename(kind): kind
        for kind in st.CORPUS_TYPE_CORPORA
        if kind != corpus_type
    }
    other_kind = others.get(name)
    if other_kind:
        print(
            f"警告：语料文件名 {corpus_path.name} 像是 {other_kind} 目录的语料，但本次配置目录是 {corpus_type}"
            f"（只由 --corpus-type 决定，不按文件名推断）；若确实要用 {other_kind}，"
            f"请加 --corpus-type {other_kind}"
        )


def _print_selection(stats: dict) -> None:
    """打印本轮限额筛选的实际口径（在 records 消费完之后调用，统计才完整）。"""
    limit_text = "全部" if stats.get("limit") is None else stats["limit"]
    offset_text = f" 跳过={stats['offset']}" if stats.get("offset") else ""
    print(
        f"限额筛选：模式={stats['mode']} 上限={limit_text} 候选={stats['candidates']} "
        f"选中={stats['selected']} 种子={stats['seed']}{offset_text}"
    )
    if stats["mode"] == "proportional":
        layers = stats.get("pair_totals") or {}
        print(
            f"  分层：{len(layers)} 个词对；配额合计 {sum((stats.get('pair_quotas') or {}).values())} 条"
            "（上-下 与 下-上 视为同一层）"
        )
    if stats["mode"] == "aligned":
        print(
            f"  参考文件：{stats.get('reference_file')} "
            f"reference 句对={stats.get('reference_records')} "
            f"已对齐={stats.get('matched_reference_records')} "
            f"源记录={stats.get('matched_source_records')} "
            f"非句对记录={stats.get('reference_non_pairs')}"
        )
    if stats.get("skipped_no_word"):
        print(
            f"注意：{stats['skipped_no_word']} 条合格句对缺一侧关注词，未进入比例分层"
        )
    if stats.get("skipped_ineligible"):
        print(f"注意：{stats['skipped_ineligible']} 条记录不是合格句对，未参与本轮筛选")
    if stats.get("limit") is not None and stats["selected"] < stats["limit"]:
        print(
            f"注意：可用量不足，实际只选中 {stats['selected']} 条"
            f"（上限 {stats['limit']} 条）"
        )


def _config_reports(agents) -> list[dict]:
    """从已构造的业务 agent 收集全部表；all_in_one 不为打印报告另建三套 agent。"""
    reports = []
    for agent in agents.values():
        if not isinstance(agent, sa.AllInOneAgent):
            report = agent.config_report()
            if report is not None:
                reports.append(report)
            continue
        groups = agent.schema_table.get("schemas") or {}
        judge = agent.judge_table
        filled = judge.get("filled") or 0
        descriptions = (
            (
                "feature_classes",
                f"{len(agent.feature_classes)} 类特征",
                not agent.feature_classes,
                "特征自由抽取（features_source=unfilled_config）",
                [],
            ),
            (
                "schema_table",
                f"{len(st.schema_candidates(agent.schema_table))} 条图式／{len(groups)} 个词条"
                f"（覆盖 {len(st.schema_forms(agent.schema_table))} 个词形）",
                not groups,
                "图式查表未命中时采信本次完整标注给出的合法图式",
                [],
            ),
            (
                "judge_table",
                f"{len(judge.get('labels') or [])} 个标签／已填 {filled} 格",
                not filled,
                "未有本地判定的句对采信本次完整标注给出的同义关系",
                judge.get("problems") or [],
            ),
        )
        for table, summary, empty, degrade, warnings in descriptions:
            path = agent.table_paths[table]
            reports.append(
                {
                    "table": table,
                    "path": path,
                    "summary": summary,
                    "empty": empty,
                    "missing": sa._table_missing(path),
                    "degrade": degrade,
                    "warnings": warnings,
                }
            )
    return reports


def _config_tables(agents) -> dict[str, str]:
    """本次实际读的全部配置表 {逻辑表名: 路径}（写进 .summary.json 的凭据）"""
    return {report["table"]: report["path"] for report in _sr()._config_reports(agents)}


def _print_config_tables(agents) -> None:
    """启动时逐张打印本次跑批读的配置表：路径 + 内容摘要；缺表/空表当场说清楚

    由 agent 自己报（见 spatial_agents.BaseAgent.config_report），不是这里按语料类型算路径：
    --alter-rules 把改写那张表换掉时，只有 agent 知道它实际读了哪张。
    图没建那个 agent 就不读那张表，因此不打印（不是漏印）。

    空表分两级：alter_rules 空 = **警告**（这条跑批跑不出东西，全部停在 alter_missed、
    后面五个 LLM agent 一次都不调）；另三张空 = **提示**（「空表走 LLM 兜底」是各表文件里写明的
    正常态，一律报警就是对正常跑批的误报）。

    表自己报出来的问题（agent 的 warnings）一律按**警告**打印，且与空不空无关：判定表里
    留空的格子就是这类——表填了一半，那些格没人裁定，跑批会照常降级交 LLM，但不该静悄悄过去。
    """
    reports = _sr()._config_reports(agents)
    if not reports:
        return
    print("配置表：")
    for report in reports:
        if report["missing"]:
            mark = "（文件不存在，已按空表处理）"
        else:
            mark = ""
        print(f"  {report['table']:<16}{report['path']}    {report['summary']}{mark}")
        for line in report.get("warnings") or []:
            print(f"      警告：{line}")
        if not report["empty"]:
            continue
        level = "警告" if report["table"] == "alter_rules" else "提示"
        # 说「没有已填内容」而不是「为空」：判定表可能只写了表头（标签列了一排、一格没填），
        # 那文件不空、summary 里也有标签数，印「为空」会与同一行自相矛盾
        print(f"      {level}：{report['table']} 没有已填内容 —— {report['degrade']}")
        if report["table"] == "alter_rules":
            print(
                f"            请把替换规则组填进 {report['path']}，或用 --alter-rules <路径> 指定另一张表"
            )


def _print_numbered(title: str, text: str) -> None:
    print(f"\n===== {title}（共 {len(text.splitlines())} 行）=====")
    for index, line in enumerate(text.splitlines(), 1):
        print(f"{index:>4}| {line}")


def _print_prompt(
    args, spec: sg.GraphSpec, corpus_type: str, records: list[dict]
) -> None:
    """只构造离线 agent 并渲染真实可用输入；不 warm/run/invoke，不推演模型输出。"""
    agents = sa.build_agents(
        spec.needs,
        model_key=args.model,
        llm=False,
        corpus_type=corpus_type,
        overrides=_sr()._build_overrides(args, spec),
        allow_structured_retry=args.allow_retry,
    )
    print(
        f"离线提示语预览：{spec.name}；{len(records)} 条合格句对（不调用模型、不建日志或输出）"
    )
    if args.models:
        print(
            "模型选择："
            + "、".join(args.models)
            + "；这里只预览共同输入，不读取模型配置、密钥或投票权重"
        )
    _sr()._print_config_tables(agents)
    for name, agent in agents.items():
        _sr()._print_numbered(f"{name} system prompt", agent.system_prompt)
        if not agent.system_prompt.strip():
            print(f"提示：{name} 提示语尚未填写，正式执行也不会调用模型。")
        for index, prompt in enumerate(getattr(agent, "class_prompts", ()), 1):
            _sr()._print_numbered(f"{name} class {index} system prompt", prompt)
    for initial in sg.prepared_init_states(records, agents, ""):
        state = {**initial, **sg.prepared_pair_node(initial)}
        line = state["record"].get("line_no")
        print(
            f"\n输入第 {line} 行：两侧检查来自 preparation，不重复替换、筛选或准备句法。"
        )
        if spec.name == "pair":
            feature = agents.need("feature")
            for side in ("a", "b"):
                focus = state["focus_word" if side == "a" else "focus_word_b"]
                _sr()._print_numbered(
                    f"feature {side} user message",
                    feature._content(state[f"sentence_{side}"], focus),
                )
            print(
                "schema a/b 的动态 user message 依赖前序 feature 的真实输出及查表结果；"
                "judge 的动态 user message 依赖两侧真实 features/schema 及判定表。"
                "此处只展示它们的实际 system prompt，不伪造前序输出，也不假装模型已执行。"
            )
        else:
            agent = agents.need(spec.name)
            _sr()._print_numbered(
                f"{spec.name} user message",
                agent._content(
                    state["sentence_a"],
                    state["sentence_b"],
                    state["focus_word"],
                    state["focus_word_b"],
                ),
            )


def _print_agent_stats(stats: dict[str, dict]) -> None:
    """同步逻辑调用、回调观测开始、可见回复及 Batch 回放分账，绝不互相推算。"""
    if not stats:
        return
    parts = []
    budget = 0
    for name, item in stats.items():
        part = (
            f"{name} 同步逻辑执行 {item.get('requests', 0)} 次"
            f"／同步模型开始 {item.get('actual_requests', 0)} 次"
            f"／可见回复 {item.get('roundtrips', 0)} 次"
        )
        if item.get("failed"):
            part += f"／{item['failed']} 次失败"
        if item.get("budget_exceeded"):
            budget += item["budget_exceeded"]
            part += f"／{item['budget_exceeded']} 次超预算未发"
        if item.get("retries"):
            part += f"／{item['retries']} 次传输重试决定"
        if item.get("internal_requests"):
            part += f"／框架内部额外开始 {item['internal_requests']} 次"
        if item.get("batch_items") or item.get("batch_hits"):
            part += f"／批处理登记 {item.get('batch_items', 0)} 项、回放 {item.get('batch_hits', 0)} 次"
        if item.get("sync_cache_hits"):
            part += f"／跨进程同步缓存命中 {item['sync_cache_hits']} 次"
        parts.append(part + f"／本地结果复用 {item['cache_hits']} 次")
    total = sum(item.get("actual_requests", 0) for item in stats.values())
    failed = sum(item.get("failed", 0) for item in stats.values())
    hits = sum(item["cache_hits"] for item in stats.values())
    disk_hits = sum(item.get("sync_cache_hits", 0) for item in stats.values())
    tail = f"，{failed} 次失败" if failed else ""
    print(
        f"模型调用账（同步模型开始共 {total} 次{tail}，本地结果复用 {hits} 次"
        f"／跨进程同步缓存命中 {disk_hits} 次；原生 Batch 另计）：" + "；".join(parts)
    )
    total_usage = tu.totals(stats.values())
    if total_usage["usage_observed"] or total_usage["usage_missing"]:
        print(
            "token 账（只含本进程收到回复的调用）："
            f"输入 {total_usage['input_tokens']}"
            f"（未命中 {total_usage['uncached_input_tokens']}、缓存读 {total_usage['cache_read_tokens']}"
            f"／{total_usage['cache_hit_rate']:.1%}、缓存写 {total_usage['cache_write_tokens']}）"
            f"／输出 {total_usage['output_tokens']}（其中推理 {total_usage['reasoning_tokens']}）"
            f"；观测到缓存读的请求 {total_usage['cache_hit_requests']} 次"
            f"，缺用量 {total_usage['usage_missing']} 次"
        )
    if budget:
        print(
            f"提示：有 {budget} 次调用因请求预算未发出，记录里记为 source=error 并转入人工复核；"
            "需要放宽时调 --max-requests（每条候选）或 --batch-max-requests（整批）"
        )
    if any(item.get("roundtrips") for item in stats.values()) or not failed:
        return
    # 一次往返都没成却冒出失败：整批调用没一个成功的，这是最容易被误读成「没发请求」的形状
    reason = next(
        (item["first_error"] for item in stats.values() if item.get("first_error")),
        "（异常没留下可读的 repr）",
    )
    print(
        f"警告：同步逻辑执行中有 {failed} 次失败且没有成功回复；同步模型开始由回调观测共 {total} 次"
    )
    print(f"      首次失败：{reason}")
    print(
        "      逐条失败原因见各记录的 status_reason；若全部是同一条 403/超时，先查模型可达性再重跑"
    )


def _print_admission(summary: dict) -> None:
    """收尾把**处理成功率**与**数据准入率**并列打出来（A1）

    status_counts 说的是流程有没有跑完，而闸门判不出来时流程照样跑得完——那批记录会得到
    status=ok、空间性却根本没确认。两个数分开报，才不会把「跑完了」当成「能用了」。
    哪些维度卡住（reality/fluency/features/schema/judgement）也一并列出，
    review_required 那一行就是下一轮人工复核的入口。
    """
    admission = summary.get("admission_counts")
    if not admission:
        return
    total = sum(admission.get(key, 0) for key in ("admitted", "not_admitted"))
    if not total:
        return
    rate = admission.get("admitted", 0) / total
    print(
        f"数据准入：{admission.get('admitted', 0)}/{total} 条（{rate:.1%}）；"
        f"待人工复核 {admission.get('review_required', 0)} 条"
    )
    for name in ("reality", "fluency", "features", "schema", "judgement"):
        counter = summary.get(f"{name}_admission")
        if counter:
            print(
                f"    {name}："
                + "，".join(f"{key} {value}" for key, value in sorted(counter.items()))
            )
