# encoding: utf8

"""空间语义图的状态类型、节点适配器与共享路由。

各具体图的构建见 spatial_graph_pair / spatial_graph_alter /
spatial_graph_direct，入口展开与预填充计划见 spatial_graph_flow，
结果契约与准入维度见 spatial_graph_results，注册表见 spatial_graph_registry。
"""

import operator
import time
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Callable, TypedDict, get_type_hints

from utils.agent import batch_inference as bi
from annotate import spatial_tools as st

if TYPE_CHECKING:  # 只为类型标注，避免与 spatial_runner 相互 import
    from annotate.spatial_runner import ResultWriter


def _sg():
    from annotate import spatial_graphs as sg

    return sg


class BaseState(TypedDict, total=False):
    """各图状态共用的部分

    history 用 operator.add 累加，各节点只返回自己新增的条目。

    警告：子类**不要**重新声明 history。langgraph 走 MRO 取注解，子类里再写一遍
    history: Annotated[list[dict], operator.add] 会把 Annotated 里的 reducer 覆盖掉，
    history 静默退化成整体替换（只剩最后一条）。已实测：子类只新增字段时累加正常。
    """

    record: dict
    """原始语料记录"""
    output_file: str
    """结果落盘路径，随记录一起存档"""
    focus_word: dict | None
    """本次需要重点关注的词 {"index", "word", "kind", "source"}，见 spatial_tools.pick_focus_word

    ``pick_focus_words`` 还会按位置挂上前序空间标注 ``grounding`` 与语料筛选判定
    ``screening``（extractable/grammar_semantic）；reality / semantic 两步直接读
    ``screening``，不再各自调用模型。

    它是 record 的纯函数，各图都要用（single 图也拿它标注这一句是为哪个词抽的），
    所以由 init_state 统一写入；alter_node / single_entry_node 再按 record 复算一次写回，
    图被单独 invoke（状态里没这个字段）时也不会退化成 None。

    pair / alter_check 里它是**本记录要改的那个位置**上的词：句内每个目标词各展开一批候选，
    alter_node 按选中的候选把它换成那一批对应的词（改写没命中时仍是最靠前的那个位置）。
    """

    focus_words: list[dict]
    """句内要参与改写的**全部**位置，按改写顺序排列（见 spatial_tools.pick_focus_words）

    focus_word 是它的首元素。由 init_state 写入、alter_node 取用，为的是不让每个状态都重算
    一遍取词（一条语料展开成多个状态，取词是 record 的纯函数）。**不落进记录**：每条记录只改
    一个位置，记录里的 focus_word 就够说明改的是哪个词了。
    """

    reality: dict
    """第一道闸门的判定 {"is_spatial_scene", "reason", "source"}，见 spatial_agents.RealityAgent

    各图都有它，位置也一致：各自的入口节点之后、后续 LLM agent 之前。
    没走到这一步的记录（bad_record、改写未命中）里是空的。
    """

    stage: str
    """走到哪一步停下，供条件边路由"""
    status_reason: str
    """停下或判定异常的原因"""
    history: Annotated[list[dict], operator.add]
    """逐节点的上下文记录，按发生顺序追加"""

    # 以下三个字段由跑批前的展开写入（见 alter_init_states）：一段语料能改出好几个待选句，
    # 就展开成几个状态，每个状态负责其中一个。不改写的图（single）不会写它们。
    candidate: dict
    """本状态负责的待选句（AlterAgent.expand 的一项）；没展开出待选句时为 None"""
    candidates: list[dict]
    """该语料展开出的全部待选句，供留档对照"""
    candidate_index: int
    """本状态是第几个待选句，与 candidate 里的 candidate_index 一致"""


class PairState(BaseState):
    """一条记录走完全流程的状态，也是结果记录的主体"""

    slice_a: list[str]
    sentence_a: str
    slice_b: list[str]
    sentence_b: str
    alter: dict
    """改写详情：index、原词、选中的替换词、它的来源词组，以及全部待选词（candidates）"""
    focus_word_b: dict | None
    """改写句那一侧的关注词 {"index", "word", "kind", "source"}

    由 alter_node 用 spatial_tools.replacement_focus_word 从 focus_word 与选中的替换词算出
    （index 不变、kind 按替换词重算、source 记 "alter"）。改写没命中时为 None。

    focus_word（a 侧，来自语料记录）仍在 BaseState 里，两侧分开存是为了让 b 侧的 schema
    收窄到替换词所属的词组——合用一个词的话收窄回去的仍是原词那一组，判定表就白写了。
    """

    semantic: dict
    """{"a": {...}, "b": {...}}"""
    features: dict
    """{"a": {特征对象}, "b": {特征对象}}"""
    features_source: str
    """兼容旧记录的汇总来源；任一侧失败为 error，两侧来源不同时为 mixed"""
    features_detail: dict
    """{"a": {status, source, reason}, "b": {status, source, reason}}"""
    schema: dict
    """{"a": {...}, "b": {...}}"""
    judge: dict
    """{"same_meaning": bool, "source": ..., "lookup": ..., "reason": ...}

    lookup 记的是判定表那一查落在哪一类：same/different（表里写了 √/×，直接出结论）、
    llm（表里写了 ○，交 LLM）、miss（表里没这一对）、illegal（这一格非法留空）。
    """


class AllInOneState(PairState):
    """完整标注沿用 PairState；另存单次 agent 的诊断，不另建执行路径。"""

    all_in_one: dict


class SingleSentenceState(BaseState):
    """单句走一遍语义闸门与抽取，看单个句子抽出来的东西是否合理"""

    slice: list[str]
    sentence: str
    semantic: dict
    """{is_fluent, reason, source}；is_fluent 即整句的句法语义判定（grammar_semantic）"""
    features: dict
    features_source: str
    features_detail: dict
    """{status, source, reason}，与成对图每侧的元数据同形"""
    schema: dict
    """{name, source, reason}"""


class AlterCheckState(BaseState):
    """只关心改写本身：改写句与原句各自是否通顺

    状态里的字段与 PairState 的前半段相同（有 a/b 两句），后面的特征/schema/判定都不需要。
    """

    slice_a: list[str]
    sentence_a: str
    slice_b: list[str]
    sentence_b: str
    alter: dict
    focus_word_b: dict | None
    """改写句那一侧的关注词，口径同 PairState：这张图的语义节点也按侧取词（见 alter_node）"""
    semantic: dict
    """{"a": {...}, "b": {...}}"""


class SynonymState(AlterCheckState):
    """原句与改写句通过既有检查后，直接保存独立 agent 的同义判定。"""

    synonym: dict
    """{same_meaning: bool | None, reason: str, source: str}，不依赖特征或 schema。"""


def _step(node: str, **fields) -> dict:
    """构造一条 history 记录"""
    return {"node": node, "at": datetime.now().isoformat(timespec="seconds"), **fields}


def init_state(record: dict, output_file: str) -> BaseState:
    """把一条语料记录转成图的初始状态（各图通用，各自的字段由节点自己写）"""
    return {
        "record": record,
        "output_file": str(output_file),
        "focus_word": st.pick_focus_word(record),
        "focus_words": st.pick_focus_words(record),
        "stage": "unknown",
        "status_reason": "",
        "history": [],
    }


def _state_keys(state_type) -> set[str]:
    """状态类型接受的全部字段名（含从 BaseState 继承来的）"""
    try:
        return set(get_type_hints(state_type))
    except Exception:  # 注解里有解析不了的名字时退回到本类自己的注解
        return set(getattr(state_type, "__annotations__", {}))


def _resolve(state: dict, path, side: str | None):
    """按状态路径取值，取不到给 None

    路径支持点分与 {side} 占位："sentence_{side}"、"features.{side}"、"schema.a"。

    也可以写成按侧取的字典 {"a": 路径, "b": 路径}：同一个 agent 形参在两侧喂不同的字段，
    改写句那侧单看一个关注词就是这么接的（见 pair_semantic_node）。
    形态在 agent_node 建图时就校验过（sides 与字典的键必须对得上），这里只管按 side 取。

    取不到就给 None 而不是抛异常：图里提前收尾是常态（比如没走到 schema 就落盘），
    agent 侧对 None 做兜底（见 SchemaAgent.run / JudgeAgent.run）。
    """
    if isinstance(path, dict):
        path = path.get(side)
        if path is None:
            return None
    parts = (path.replace("{side}", side) if side is not None else path).split(".")
    value: Any = state
    for part in parts:
        if isinstance(value, dict):
            value = value.get(part)
        else:
            return None
    return value


def _log_context(state: dict) -> dict:
    """从图状态里取日志用的记录级上下文（行号、候选、来源文档）。

    只读状态里已经有的字段，不调用 spatial_tools 的 ID/哈希函数：日志不该为了记一个
    标识而改变节点的计算量，也不该依赖测试桩里未必存在的工具函数。
    """
    record = state.get("record") if isinstance(state, dict) else None
    record = record if isinstance(record, dict) else {}
    source = record.get("source") if isinstance(record.get("source"), dict) else {}
    candidate = state.get("candidate") if isinstance(state, dict) else None
    candidate = candidate if isinstance(candidate, dict) else {}
    index = state.get("candidate_index") if isinstance(state, dict) else None
    # alter 节点执行时状态里还没有 candidate（它正是本节点要选出来的那一条），
    # 但跑批入口已经把整份候选表放进了 state["candidates"]；按 index 取一份来记日志，
    # 免得每条 alter 记录的 word/replacement 都是 null。
    candidates = state.get("candidates") if isinstance(state, dict) else None
    if not candidate and isinstance(candidates, list) and isinstance(index, int):
        if 0 <= index < len(candidates) and isinstance(candidates[index], dict):
            candidate = candidates[index]
    context = {
        "line_no": record.get("line_no")
        if record.get("line_no") is not None
        else source.get("line_no"),
        "source_document_id": record.get("source_document_id")
        or source.get("source_document_id"),
    }
    if index is None and candidate.get("candidate_index") is not None:
        index = candidate.get("candidate_index")
    if index is not None or candidate:
        context["candidate"] = {
            "index": index,
            "total": candidate.get("candidate_total"),
            "word": candidate.get("word"),
            "replacement": candidate.get("replacement"),
        }
    return {key: value for key, value in context.items() if value is not None}


def _log_agent_run(
    agent,
    *,
    node: str,
    side: str | None,
    state: dict,
    result=None,
    inputs=None,
    elapsed_seconds: float = 0.0,
    status: str | None = None,
    source: str | None = None,
    output=None,
    error: str | None = None,
) -> None:
    """把一次 agent 执行交给挂在 agent 上的日志写入器；任何失败都不影响标注主流程。

    图节点是「一次 agent 执行」的唯一公共边界（alter 节点不走 agent_node，单独调用本函数）：
    agent.run 一返回就在这里落一条，调用方不需要自己拼日志字段。
    """
    log = getattr(agent, "log", None)
    if log is None:
        return
    try:
        log.agent_finished(
            agent=getattr(agent, "NAME", None) or agent.__class__.__name__,
            node=node,
            side=side,
            result=result,
            status=status,
            source=source,
            elapsed_seconds=elapsed_seconds,
            model=getattr(agent, "model_key", None),
            llm=bool(getattr(agent, "llm", False)),
            inputs=inputs,
            output=output,
            error=error,
            context=_sg()._log_context(state),
        )
    except Exception:  # noqa: BLE001 —— 日志写不了不能反过来中断标注
        pass


def agent_node(
    agent,
    *,
    node: str,
    inputs: dict,
    output: str | None = None,
    sides: tuple[str, ...] | None = None,
    update: Callable[[dict, Any], dict] | None = None,
    detail: Callable[[dict, Any, dict | None], dict] | None = None,
    state_type=None,
) -> Callable[[dict], dict]:
    """把 agent 包成节点：取状态里的输入 → 跑 agent → 写回状态并记一条 history

    Args:
        agent: spatial_agents 里的 agent 实例
        node (str): 节点名，同时也是 history 里的 node 名
        inputs (dict): agent 的形参名 -> 状态路径。路径可以是字符串（支持 {side} 占位与点分路径），
            也可以是按侧取的字典 {"a": 路径, "b": 路径}——键必须与 sides 一致。声明了 sides 时
            字符串路径必须含 {side}（两侧同源的值也要走字典形式写两遍），否则建图即报错
        output (str, optional): 把 agent 的返回值写进哪个状态字段。给了 sides 时
            写成 {"a": ..., "b": ...}；不给则由 update 自己写
        sides (tuple, optional): 给了就按 ("a", "b") 各跑一次
        update (callable, optional): (state, value) -> 额外写回的状态字段。
            value 是 agent 的返回值（两侧是 {side: 返回值}）
        detail (callable, optional): (state, value, update 结果) -> 这条 history 记什么
        state_type (optional): 用于在建图时校验 output 字段确实存在

    建图时就对账 agent 的输入契约与接线，少接一条线立即报错，
    而不是等跑到那条记录才 TypeError（见 spatial_agents.BaseAgent.INPUTS）。
    """
    expected, given = set(agent.INPUTS), set(inputs)
    if expected != given:
        diff = []
        if expected - given:
            diff.append(f"缺少 {sorted(expected - given)}")
        if given - expected:
            diff.append(f"多出 {sorted(given - expected)}")
        raise ValueError(
            f"{node} 节点的接线与 {agent.NAME}_agent 的输入不匹配：" + "，".join(diff)
        )
    if sides:
        sides = tuple(sides)
    elif any("{side}" in path for path in inputs.values() if isinstance(path, str)):
        raise ValueError(f"{node} 节点的状态路径用了 {{side}} 占位，但没声明 sides")
    # 声明了 sides 就得两侧真的分开取值：一个不含 {side} 的字符串路径会让 a/b 两侧拿到同一个值，
    # 那正是「b 侧悄悄用回原词」这类错误的样子（改了关注词却漏改一条线），建图时就拦下来。
    # 确实是两侧同源的值（跑批级常量之类）就走按侧字典写两遍，明确写下「两侧取同一处」。
    if sides:
        for name, path in inputs.items():
            if isinstance(path, str) and "{side}" not in path:
                raise ValueError(
                    f"{node} 节点的 {name} 路径 {path!r} 不含 {{side}}，"
                    f"但节点声明了 sides {list(sides)}——两侧会取到同一个值；"
                    f'两侧确实同源就写成 {{"a": {path!r}, "b": {path!r}}}'
                )
    # 按侧取的路径（{"a": ..., "b": ...}）与 sides 必须一一对上：少一侧就取到 None，
    # 那正是「b 侧悄悄用回原词」这类错误的样子，建图时就拦下来，别等跑到记录才发现
    for name, path in inputs.items():
        if not isinstance(path, dict):
            continue
        if not sides:
            raise ValueError(
                f"{node} 节点的 {name} 按侧取值（{sorted(path)}），但没声明 sides"
            )
        if set(path) != set(sides):
            raise ValueError(
                f"{node} 节点的 {name} 按侧取值的键 {sorted(path)} 与 sides {list(sides)} 对不上"
            )
    if (
        output is not None
        and state_type is not None
        and output not in _sg()._state_keys(state_type)
    ):
        raise ValueError(
            f"{node} 节点的输出字段 {output!r} 不在 {state_type.__name__} 里"
        )
    # 输入路径同样要对得上状态字段：写错一个字段名（sentence_{side} 写成 sentences_{side}）
    # 既不报错也不影响落盘，_resolve 取到 None 就喂进 agent，模型那边只看到「…：None」，
    # 直到语义层结果被污染才看得出来。这里只查路径的**首段**是不是状态字段，
    # 往下的形状（dict 里有没有那个键）交给运行期——状态是逐节点长出来的，建图时看不全。
    if state_type is not None:
        for name, path in inputs.items():
            for one in path.values() if isinstance(path, dict) else [path]:
                first = one.split(".")[0]
                for side in sides or (None,):
                    field = first.replace("{side}", side) if side is not None else first
                    if "{" in field:
                        continue  # 还剩别的占位符：形态本身已经在上面校验过，这里不猜
                    if field not in _sg()._state_keys(state_type):
                        raise ValueError(
                            f"{node} 节点的输入 {name} 路径 {one!r} 的首段 {field!r} "
                            f"不是 {state_type.__name__} 的字段"
                        )

    def node_fn(state: dict) -> dict:
        started = time.perf_counter()
        if sides:
            # 批处理波次里两侧都可能待发：先把两侧都跑一遍、把待发请求都登记下来，
            # 再一起抛出去。否则第一个 pending 会把第二侧挡住，每个节点都要多花一波。
            value = {}
            pending: list[bi.BatchPending] = []
            for side in sides:
                side_inputs = {
                    name: _sg()._resolve(state, path, side)
                    for name, path in inputs.items()
                }
                side_started = time.perf_counter()
                try:
                    result = agent.run(**side_inputs)
                except bi.BatchPending as exc:
                    # 登记待发请求不是失败：不写 error 日志，等这一波结果回来后重放再记。
                    pending.append(exc)
                    continue
                except BaseException as exc:
                    # 先记下这次失败再原样抛出：图该失败还是失败，但日志里要能查到是哪条记录、
                    # 哪一侧、什么异常，而不是只留下一个从线程池里冒出来的 traceback。
                    _sg()._log_agent_run(
                        agent,
                        node=node,
                        side=side,
                        state=state,
                        inputs=side_inputs,
                        elapsed_seconds=time.perf_counter() - side_started,
                        status="error",
                        source="error",
                        error=repr(exc),
                    )
                    raise
                value[side] = result
                _sg()._log_agent_run(
                    agent,
                    node=node,
                    side=side,
                    state=state,
                    result=result,
                    inputs=side_inputs,
                    elapsed_seconds=time.perf_counter() - side_started,
                )
            if pending:
                raise bi.BatchPendingGroup(pending)
        else:
            side_inputs = {
                name: _sg()._resolve(state, path, None) for name, path in inputs.items()
            }
            side_started = time.perf_counter()
            try:
                value = agent.run(**side_inputs)
            except bi.BatchPending:
                # 单侧同样只是登记待发请求，原样抛给波次执行器，不记成失败。
                raise
            except BaseException as exc:
                _sg()._log_agent_run(
                    agent,
                    node=node,
                    side=None,
                    state=state,
                    inputs=side_inputs,
                    elapsed_seconds=time.perf_counter() - side_started,
                    status="error",
                    source="error",
                    error=repr(exc),
                )
                raise
            _sg()._log_agent_run(
                agent,
                node=node,
                side=None,
                state=state,
                result=value,
                inputs=side_inputs,
                elapsed_seconds=time.perf_counter() - side_started,
            )

        wrote = update(state, value) if update else None
        fields: dict = {"elapsed": round(time.perf_counter() - started, 2)}
        if detail:
            fields.update(detail(state, value, wrote))

        changes = dict(wrote or {})
        if output is not None:
            changes[output] = value
        changes["history"] = [_sg()._step(node, **fields)]
        return changes

    return node_fn


def route_after_alter(state: dict) -> str:
    """改写成功才往下走（进 reality 闸门）；没命中规则直接去落盘"""
    return "reality" if state.get("stage") == "altered" else "save"


def route_after_semantic(state: dict) -> str:
    """两句都通顺才继续抽特征、定 schema、做判定；否则指向 END（经 save 落盘后结束）"""
    return (
        "feature"
        if state.get("stage") in ("semantic_ok", "semantic_skipped")
        else "save"
    )


def _save_node(serialize, writer: "ResultWriter") -> Callable[[dict], dict]:
    """save 节点：把结果记录写进 jsonl。这是走完全程的终点，也是提前收尾时的落点"""

    def node(state: dict) -> dict:
        record = serialize(state)
        writer.write(record)
        return {
            "history": [
                _sg()._step(
                    "save", status=record["status"], output_file=str(writer.path)
                )
            ]
        }

    return node
