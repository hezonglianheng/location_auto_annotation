# encoding: utf8

"""标注结果落盘（ResultWriter）与运行输出路径校验。"""

import json
import os
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

from annotate import spatial_graphs as sg
from annotate import spatial_tools as st
from annotate import token_usage as tu
from annotate import voting
from utils.agent import batch_inference as bi
from utils.agent import sync_cache
from utils.pipeline import file_paths
from utils.settings import config


def _sr():
    from annotate import spatial_runner as sr

    return sr


class ResultWriter:
    """结果落盘器：加锁追加 jsonl，并按各图自己的口径统计计数。

    多线程跑图时 save 节点会并发调用，故用锁串起"写文件 + 计数"；
    每条写完即关文件，长跑中途 tail 也能看到完整行。

    收尾（finish）会把文件按 (line_no, candidate.index) 重排（见 _sort_records）：
    并发下写进来的顺序是完成顺序，重排后才与 all_in_one.py 的输出同序、可逐行对账。
    同一份排好序的记录再顺手导出一份同名 .csv（见 __init__ 的 csv_columns），行序与 jsonl 一致。

    统计口径由图决定（spatial_graphs.GraphSpec.counter_names / tally）：
    pair 图统计两侧的 schema 来源，单句图只有一句——写死成 pair 的形状会让单句图
    静默统计出一堆 "none"。
    """

    def __init__(
        self,
        path: str | Path,
        *,
        counter_names: tuple[str, ...],
        tally,
        corpus_type: str | None = None,
        config_tables: dict[str, str] | None = None,
        reality_prefill: dict | None = None,
        csv_columns: tuple[tuple[str, str], ...] = (),
        model_name: str | None = None,
        overwrite: bool = False,
        input_records: int = 0,
        expanded_states: int = 0,
        progress_prefix: str = "",
    ):
        self.model_name = model_name
        self.progress_prefix = progress_prefix
        """进度行的前缀；多模型并行时各 writer 用它区分 [模型名]，单模型保持空串"""
        self.overwrite = bool(overwrite)
        """本次是否显式允许覆盖已有输出（--overwrite）；默认**拒绝**（见 __init__ 里的检查）"""
        self.input_records = int(input_records)
        """本次读进来的原句数（语料条数），只在汇总里用"""
        self.expanded_states = int(expanded_states)
        """本次展开出的候选状态数（= 落盘记录数的分母），只在汇总里用

        与 input_records 一起构成「原句 → 位置 → 候选」的转化链（D5）：光看 count 看不出
        一条原句展开成了几条、又卡在哪一步。"""
        """本次 --model 指定的模型配置名，追加到结果与汇总末尾；--no-llm 模式下为 None"""
        self.corpus_type = corpus_type
        """本次跑批的语料类型；只写进汇总，不进记录（记录形状不随本次改动变）"""
        self.config_tables = dict(config_tables or {})
        """本次实际读的四张配置表：{逻辑表名: 路径}，同样只进汇总（--alter-rules 换过表时很关键）"""
        self.reality_prefill = dict(reality_prefill or {})
        """闸门预填充的去重账（见 _prefill_reality）；同样只进汇总

        它解释的是「这一轮 reality 为什么比记录数少很多」——没有这项，事后看到调用数与记录数
        对不上只能靠猜。跑批是在**建好 writer 之后**才预填充的（图的接线校验要先跑，配置错不该
        等到花完预填充的钱才发现），所以这项由 main 在预填充之后补写到属性上。
        """
        self.agent_stats: dict[str, dict] = {}
        """收尾保存 BaseAgent.stats 原值：requests=同步逻辑执行，actual_requests=回调观测的同步开始。

        roundtrips 是可见回复数，failed 是失败的逻辑执行，不可相加推算实际请求。
        原生 Batch 的提交、回放与续跑指标单列在 batch；缓存和回放不冒充模型开始。
        """
        self.csv_columns = tuple(csv_columns)
        """成对记录拍平 csv 的列序（见 spatial_graphs.GraphSpec.csv_columns）；空 = 本次不导

        由驱动按图与开关传入（--no-pairs-csv 关掉，非 pair 图本就传空）——writer 不认识图，
        也不该认识，收尾只照这份列序把已排序的记录导成同名 .csv（见 finish）。
        """
        self.extra_summary: dict = {}
        """调用方补写的汇总字段（多模型投票的 voting / models 块）

        由 main 在收尾前写入；finish 把它并进 .summary.json。单模型时为空，
        所以原有汇总形状与字段顺序不变。
        """
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 拒绝覆盖已有输出（E1）：判断发生在**首次写入之前**——本构造是跑批里第一个碰输出
        # 文件的动作，等 write() 第一次追加时再查，文件里已经混进本轮的记录了。
        # 旧行为是不拒绝直接追加：显式 --out-file 指向旧结果时，旧记录、重复 id 与不同配置的
        # 结果会混在同一份文件里，收尾还会按 (line_no, candidate.index) 把整份重排，
        # 而 summary 的 count 只统计本轮写入，两份口径对不上。
        if not self.overwrite:
            with file_paths.open_exclusive(self.path):
                pass  # 只做独占创建：拿到一个空文件，之后的 append 都落在本轮自己的文件里
        else:
            self.path.write_text(
                "", encoding="utf-8"
            )  # 显式覆盖：先清空，免得混入历史记录
        self.lock = threading.Lock()
        # 常开追加句柄：write() 是长跑里的高频路径，每条都 open/close 在 Windows 上会
        # 把文件系统开销放大到与模型调用同量级。buffering=1 是行缓冲，写一行即 flush，
        # 保留「中途 tail 得到进度」的原行为；收尾排序前由 _close() 关闭。
        self._handle = self.path.open("a", encoding="utf-8", buffering=1)
        self.count = 0
        self.counter_names = tuple(counter_names)
        self.counters: dict[str, Counter] = {
            name: Counter() for name in self.counter_names
        }
        self.tally = tally
        self.started_at = time.time()

    def _close(self) -> None:
        """关闭常开追加句柄；可重复调用（已关闭时什么也不做）"""
        handle = getattr(self, "_handle", None)
        if handle is None:
            return
        with self.lock:
            if self._handle is not None:
                self._handle.close()
                self._handle = None

    def __del__(self):
        # 正常路径由 finish() -> _sort_records() 关闭；这里兜住异常退出或调用方中途放弃，
        # 免得 Windows 上留下一个占用结果文件的句柄。
        try:
            self._close()
        except Exception:
            pass

    def write(self, record: dict) -> None:
        record = {**record, "model_name": self.model_name}
        with self.lock:
            self._handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            self.count += 1
            self.tally(record, self.counters)
            if self.count % 10 == 0:
                print(f"  {self.progress_prefix}已写出 {self.count} 条", flush=True)

    def _sort_records(self) -> list[dict]:
        """把已落盘的 jsonl 按 (line_no, candidate.index) 重排（键见 sg.record_order_key）

        write() 是各 worker 在 save 节点并发追加（见模块 docstring），落盘顺序 = 完成顺序，
        与输入顺序无关。三条正式图（含旧 all_in_one 入口）共用这里的收尾排序，
        相同输入的不同链路/模型产物因此可逐行对账。

        流式落盘照旧：跑的过程中文件仍是完成顺序，tail 得到进度；只收尾重排一次。
        先写临时文件再原子替换，重排途中被打断也不会把结果文件截断。

        返回排好序的记录（没有文件或文件为空时返回空表）：收尾导 csv 就在这之后、直接拿这份
        内存里的记录写（见 finish）——csv 的行序于是**必然**等于重排后 jsonl 的行序，不必再读一遍
        文件，也不会有「两份文件次序不一致」的窗口。
        """
        # 必须先关闭写入句柄，Windows 上文件仍被打开时 rename 会失败；也保证缓冲全部落盘。
        self._close()
        if not self.path.exists():
            return []
        records = st.read_jsonl(self.path)
        if not records:
            return []
        if len(records) != self.count:
            # 条数对不上说明文件被中途截断或人工拼接改过；仍照常排，只当场说清楚
            print(
                f"警告：输出文件里有 {len(records)} 条，本次记录数为 {self.count}，请核对该文件"
            )
        records.sort(key=sg.record_order_key)  # 稳定排序；键由构造保证唯一
        # 临时文件用 mkstemp 生成唯一名字，不再用确定的 `<输出>.sorting`：
        # 那个名字理论上可能正好是输入文件（或输入文件的别名），直接写会覆盖原始语料，
        # 且不受 --overwrite 控制。mkstemp 在目标同目录创建，replace 仍是原子的。
        fd, temp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".sorting.tmp"
        )
        os.close(fd)
        tmp = Path(temp_name)
        try:
            st.write_jsonl(records, tmp)  # 复用唯一一份 jsonl 写法
            tmp.replace(self.path)  # Path.replace = os.replace，原子替换
        finally:
            tmp.unlink(missing_ok=True)
        print(
            f"  输出已按 (line_no, candidate.index) 排序（{len(records)} 条）",
            flush=True,
        )
        return records

    def finish(self) -> dict:
        records = self._sort_records()
        csv_path = None
        if self.csv_columns and records:
            # 成对信息另导一份 csv 供 Excel 看（默认开；--no-pairs-csv 关）：拿刚排好的记录写，
            # 于是 csv 行序与 jsonl 行序同一份来源（见 _sort_records）
            # 路径走 st.pairs_csv_path 而不是 with_suffix(".csv")：后者在 --out-file result.csv
            # 这类路径上换出来还是它自己，收尾导 csv 会把刚写好的 jsonl 覆盖掉（E1）
            csv_path = st.pairs_csv_path(self.path)
            total, judged = st.write_pairs_csv(records, csv_path, self.csv_columns)
            print(
                f"  成对信息 csv：{csv_path}（{total} 行，其中 {judged} 行有同义判断）",
                flush=True,
            )
        # corpus_type / config_tables 是这次跑批「读的是哪一组表」的唯一凭据：user message
        # 不落盘（记录里只有 node 与耗时），事后要复现或核对口径就得靠这两项
        provenance = {"corpus_type": self.corpus_type} if self.corpus_type else {}
        if self.config_tables:
            provenance["config_tables"] = self.config_tables
        if self.reality_prefill:
            provenance["reality_prefill"] = self.reality_prefill
        if self.agent_stats:
            provenance["agent_stats"] = self.agent_stats
            # token 账单独给一份合计：逐 agent 的明细在 agent_stats 里，这里只回答
            # 「这一轮一共花了多少输入/输出、其中多少命中缓存」。
            provenance["usage_totals"] = tu.totals(self.agent_stats.values())
        summary = {
            "output_file": str(self.path),
            # csv 也是这次跑批的产物，与 output_file 并列记进汇总；没导（--no-pairs-csv 或非 pair 图）就不写
            **({"csv_file": str(csv_path)} if csv_path else {}),
            **provenance,
            # 数据契约（D3）：读取侧据此判断这份产物能不能直接解析，不必猜字段
            "schema_version": st.RESULT_SCHEMA_VERSION,
            # 分词口径（D4）：切分配置改了下标会位移，旧产物能不能复用就看这一项
            "segmentation": config.segmentation_signature(),
            # 「原句 → 候选 → 落盘记录」的转化链（D5）：count 只是最后一环，
            # 少了前两个数就看不出一条原句展开成了几条、中间掉了多少
            "input_records": self.input_records,
            "expanded_states": self.expanded_states,
            "count": self.count,
            "elapsed_seconds": round(time.time() - self.started_at, 1),
            **{name: dict(counter) for name, counter in self.counters.items()},
            "model_name": self.model_name,
            **self.extra_summary,
        }
        summary_path = self.path.with_suffix(".summary.json")
        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        summary["summary_file"] = str(summary_path)
        return summary


def _validate_run_outputs(
    corpus_path: str | Path,
    out_path: str | Path,
    *,
    csv_columns: tuple[tuple[str, str], ...] = (),
    overwrite: bool = False,
    extra_outputs: tuple[str | Path, ...] = (),
    extra_inputs: tuple[str | Path, ...] = (),
) -> None:
    """在**首次写入之前**把这次跑批要写的几个路径一起查一遍（E1）

    查三件事，任一件不成立就在写盘之前退出：
      1. 输入与任何一个输出（jsonl / 成对 csv / summary / batch sidecar）不能是同一个文件——
         显式 `--out-file` 或 `--batch-cache` 与输入相同时，旧行为会把原始语料截断或混入结果。
      2. 几个输出之间不能互撞：`--out-file result.csv` 时 `with_suffix(".csv")` 换出来还是
         它自己，收尾导 csv 会覆盖刚写好的 jsonl（路径已由 st.pairs_csv_path 错开，这里复查）。
      3. 已有主产物默认拒绝（--overwrite 才允许），且拒绝发生在建文件之前；sidecar 允许复用。

    扩展名也在这里规定：jsonl 结果、csv 视图、summary.json 各归各位，不靠调用方自觉。
    """
    out_path = Path(out_path)
    # 真正的检查在 file_paths.validate_run_outputs：两个跑批入口共用同一份口径
    # 识别相对路径、符号链接与硬链接别名（见 file_paths.same_file_path）
    file_paths.validate_run_outputs(
        corpus_path,
        out_path,
        st.pairs_csv_path(out_path) if csv_columns else None,
        overwrite=overwrite,
        extra_outputs=extra_outputs,
        extra_inputs=extra_inputs,
    )


def _validate_multi_model_outputs(
    args,
    spec,
    corpus_path,
    out_path: Path,
    model_names: list[str],
    corpus_type: str | None = None,
) -> None:
    """在日志/模型/文件创建之前，同表检查最终结果、所有原始结果及其附属路径。"""
    corpus_type = st.normalize_corpus_type(
        corpus_type if corpus_type is not None else args.corpus_type
    )
    raw_paths = voting.model_output_paths(out_path, model_names)[1]
    main_outputs = []
    for path in (out_path, *raw_paths.values()):
        main_outputs.append(path)
        if spec.csv_columns and not args.no_pairs_csv:
            main_outputs.append(st.pairs_csv_path(path))
        main_outputs.append(path.with_suffix(".summary.json"))
    sidecars = []
    if not args.no_llm and getattr(args, "batch", "off") != "off":
        for name, path in raw_paths.items():
            sidecars.extend(bi.sidecar_paths(_sr()._batch_cache_path(args, path, name)))
    if getattr(args, "sync_cache", None) and not args.no_llm:
        for name, path in raw_paths.items():
            sync_path = _sr()._sync_cache_path(args, path, name)
            if sync_path is not None:
                sidecars.extend(sync_cache.sidecar_paths(sync_path))
    file_paths.validate_output_paths(
        [
            corpus_path,
            *_sr()._reference_inputs(args),
            *_sr()._material_inputs(args, corpus_type),
        ],
        main_outputs + sidecars,
    )
    for path in main_outputs + sidecars:
        if path.exists() and not path.is_file():
            raise ValueError(f"输出路径不是文件：{path}")
    if not args.overwrite:
        for path in main_outputs:
            if path.exists():
                raise ValueError(
                    f"输出文件 {path} 已存在；请换一个输出路径，或显式加 --overwrite 覆盖它"
                )
