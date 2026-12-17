# encoding: utf8
"""判定表（CSV 矩阵）解析/查表与成对记录 CSV 导出。

判定表以 CSV 为唯一格式：本模块把原始行解析成对称矩阵与诊断信息，按两个
schema 查表；同时提供成对记录拍平写 csv 的列定义与实现。
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path
from typing import Any, Iterable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from annotate.spatial_config import _table_path
from annotate.spatial_records import normalize, pair_raw_sentence


JUDGE_CELL_SAME = "√"
"""判定表格子：两句意义相同——直接出结论，不调 LLM"""
JUDGE_CELL_DIFFERENT = "×"
"""判定表格子：两句意义不同——直接出结论，不调 LLM"""
JUDGE_CELL_LLM = "○"
"""判定表格子：交大模型做进一步判断——走 LLM 兜底"""
JUDGE_NO_SCHEMA = "未判出"
"""判定表的行/列标签：schema 名为 None（没判出 schema）那一路

那一侧没有 schema，判定表也无从按 schema 断言，故它的对角格自动填 ○（见 load_judge_table）；
它与别的 schema 的组合照常由作者逐格裁定。
"""

JUDGE_CELLS: tuple[str, ...] = (JUDGE_CELL_SAME, JUDGE_CELL_DIFFERENT, JUDGE_CELL_LLM)
"""格子上合法的三种符号。第四类「留空」是非法：说明这张表没填完（见 lookup_judgement）"""

JUDGE_ILLEGAL_SHOWN = 8
"""非法格的汇总最多列出几个：一张表填了一半时非法格可能上百条，全列出来把启动打印淹掉"""

JUDGE_CELL_ALIASES: dict[str, str] = {
    # 输入法/Excel 打出来的异体与顺手敲的 ASCII 替身 -> 规范符号。
    # normalize() 是 NFKC，折不动这几组（〇 U+3007、✓ U+2713、✕ U+2715 都不在兼容区里），
    # 只能显式列；漏掉一个，Excel 里打的 ○ 就会静默变成「非法留空」。
    "✓": JUDGE_CELL_SAME,
    "✔": JUDGE_CELL_SAME,
    "v": JUDGE_CELL_SAME,
    "V": JUDGE_CELL_SAME,
    "✕": JUDGE_CELL_DIFFERENT,
    "✖": JUDGE_CELL_DIFFERENT,
    "x": JUDGE_CELL_DIFFERENT,
    "X": JUDGE_CELL_DIFFERENT,
    "〇": JUDGE_CELL_LLM,
    "◯": JUDGE_CELL_LLM,
    "o": JUDGE_CELL_LLM,
    "O": JUDGE_CELL_LLM,
}
"""格子上认的异体符号（键已规范化），值一律是 JUDGE_CELLS 里的规范符号"""


def _judge_cell_symbol(raw: str) -> str | None:
    """格子的原始文本 -> 规范符号；留空或认不出的符号返回 None（非法）

    两种 None 由调用方按原文区分：「留空」是这一侧没写（对称的另一侧写了就行），
    「写了却认不出」是要报出来的配置错（见 _judge_table_from_rows）。
    """
    text = normalize(raw)
    if text in JUDGE_CELLS:
        return text
    return JUDGE_CELL_ALIASES.get(text)


def _judge_label(name: str | None) -> str:
    """schema 名 -> 表里的标签：None 那一路用 JUDGE_NO_SCHEMA，其余与读表同一口径（normalize）

    两边都用 normalize 是为了对齐「全角/半角、夹了空格」这类手写差异；表里的标签在
    _judge_table_from_rows 里也是这么规整的，于是 (schema 名, 标签) 的比较是同一把尺子。
    """
    return normalize(JUDGE_NO_SCHEMA if name is None else str(name))


def _judge_table_from_rows(raw_rows: Iterable[list[str]]) -> dict:
    """CSV 的原始行 -> 判定表字典（格式与字段含义见 load_judge_table）"""
    # 行号按原始文件算、不按过滤后的位置算：以 # 开头的行虽然跳过，它占掉的表格行不会消失，
    # 而这张表是拿 Excel 打开填的，problems 里的行号要能直接对上所见的行。
    rows = [
        (line_no, list(row))
        for line_no, row in enumerate(raw_rows, start=1)
        if row and not normalize(row[0]).startswith("#")
    ]
    problems: list[str] = []
    if not rows:
        return {"cells": {}, "labels": [], "filled": 0, "problems": problems}

    _, header = rows[0]
    body = rows[1:]

    # 标签：空标签直接丢掉（Excel 存盘常留尾部空列），重复的只认第一次出现的位置。
    # 两张对齐表里 "" 表示「这一行/列不收数据」，后面按标签取格时一并跳过。
    columns: list[str] = [""]
    for index, cell in enumerate(header[1:], start=1):
        label = normalize(cell)
        if not label:
            columns.append("")
        elif label in columns:
            columns.append("")
            problems.append(f"表头第 {index + 1} 列的标签 {label!r} 重复，只按第一次出现的位置取数据")
        else:
            columns.append(label)

    row_labels: list[str] = []
    for line_no, row in body:
        label = normalize(row[0]) if row else ""
        if not label:
            row_labels.append("")
        elif label in row_labels:
            row_labels.append("")
            problems.append(f"第 {line_no} 行首列的标签 {label!r} 重复，只按第一次出现的位置取数据")
        else:
            row_labels.append(label)

    labels: list[str] = []
    for label in columns + row_labels:
        if label and label not in labels:
            labels.append(label)

    # 先按「逻辑对」把格子的原文收齐：对称的两格是同一个逻辑对，行主序先出现的优先。
    # 一格里留空、对称那格写了，是「只写一侧」的正常写法（表是对称的），不算非法；
    # 两侧都没写、或哪一侧写了却认不出（符号打错），都算非法——这正是按对判、而不是
    # 按格判的理由。原文和符号一起留着，「留空」与「写了但认不出」才分得开。
    per_pair: dict[tuple[str, str], list[tuple[str, str | None]]] = {}
    for index, (line_no, row) in enumerate(body):
        row_label = row_labels[index]
        for col_index, cell in enumerate(row):
            if col_index == 0:
                continue
            column = columns[col_index] if col_index < len(columns) else ""
            text = normalize(cell)
            if not row_label or not column:
                if text:
                    problems.append(
                        f"第 {line_no} 行第 {col_index + 1} 列的格子 {cell!r} 有一侧没有标签，取不到"
                    )
                continue
            if row_label == column:
                # 对角线由格式定，不归作者写（见 load_judge_table 的说明）
                auto = _judge_diagonal(row_label)
                if text and _judge_cell_symbol(cell) != auto:
                    problems.append(
                        f"对角格 {row_label!r}×{row_label!r} 被写成 {cell!r}，"
                        f"对角线一律按格式自动定为 {auto}，这一格不算数"
                    )
                continue
            pair = (row_label, column) if row_label <= column else (column, row_label)
            per_pair.setdefault(pair, []).append((text, _judge_cell_symbol(cell)))

    cells: dict[tuple[str, str], str] = {}
    illegal: list[str] = []
    # filled 在分类之前算好：分类要按「整表有没有人填过」分档，边循环边累加会受迭代顺序影响
    # （先遇到空对就还是 0，后遇到写过的对才变 1，同一张表换个行序结论就不同）。
    filled = sum(1 for cells_of_pair in per_pair.values() if any(text for text, _ in cells_of_pair))
    for (label_a, label_b), written_cells in per_pair.items():
        # 写了却认不出的符号不能当成「这一侧没写」：另一侧有值时会静默按那一侧出结论，
        # 作者的这一格就被吞了。按非法处理，至少启动时看得见。
        garbled = [text for text, symbol in written_cells if text and symbol is None]
        written = [symbol for _, symbol in written_cells if symbol]
        if garbled or not written:
            # 空模板（filled 为 0）里两侧都没写的对是未命中、不是非法——与 lookup_judgement
            # 同一口径（查表那边也是 filled 为 0 一律 miss），否则启动会先打一条
            # 「N 格留空（非法）」的警告、紧接着又打「表里没有已填内容」的提示，自相矛盾。
            if filled:
                illegal.append(f"{label_a}×{label_b}")
            continue
        symbol = written[0]
        if any(other != symbol for other in written[1:]):
            problems.append(
                f"格子 {label_a}×{label_b} 与它对称的那格对不上（{'、'.join(written)}），"
                f"按行主序先出现的 {symbol} 为准"
            )
        cells[(label_a, label_b)] = symbol
        cells[(label_b, label_a)] = symbol

    # 表头或首列列了名字、却没有那一格（某行短了一截、只写了行没写列）同样是「留空」：
    # 查表时本就按非法处理（见 lookup_judgement），诊断里就不能整类缺席——否则这批对只在
    # 运行期以 judge_lookups["illegal"] 露面，作者却看不到该补哪一行。
    # 作者一格都没填的空模板不在此列（filled 为 0）：那时全表算未命中，不是非法。
    if filled:
        for left in range(len(labels)):
            for right in range(left + 1, len(labels)):
                pair = (labels[left], labels[right])
                if pair[0] > pair[1]:
                    pair = (pair[1], pair[0])
                if pair not in per_pair:
                    illegal.append(f"{pair[0]}×{pair[1]}")

    if illegal:
        # 插在最前：这一条是「该补哪些格」的汇总，而 config_report 只截前 5 条——
        # 排在末尾时，越是格子缺得多（越需要这句）越容易正好被截掉。
        # 「还有 N 格」从实际列出的条数算，不另写一个 8：两处各写一遍时，改了截断长度
        # 而漏改这一处，就会出现「列了 9 格、还说还有 1 格」的对不上账。
        shown = illegal[:JUDGE_ILLEGAL_SHOWN]
        rest = len(illegal) - len(shown)
        problems.insert(
            0,
            f"{len(illegal)} 格留空或符号认不出（非法）：{'、'.join(shown)}"
            + (f"，还有 {rest} 格" if rest else "")
            + "；这些格查表时如实降级交 LLM",
        )

    for label in labels:
        cells[(label, label)] = _judge_diagonal(label)

    return {"cells": cells, "labels": labels, "filled": filled, "problems": problems}


def _judge_diagonal(label: str) -> str:
    """对角格自动填什么：同一个 schema 按定义同义；「未判出」两侧都没 schema，表无权断言"""
    return JUDGE_CELL_LLM if label == normalize(JUDGE_NO_SCHEMA) else JUDGE_CELL_SAME


def load_judge_table(path: str | Path | None = None, *, corpus_type: str | None = None) -> dict:
    """读判定表（CSV 矩阵），文件不存在时返回空表（查表必然未命中，走 LLM 兜底）

    表长这样（首行首列是 schema 名，格子是结论符号）：

        ,里1,里2,外1,未判出
        里1,,×,○,○
        外1,,,√,○
        未判出,,,,

    格子只能是三种符号之一，第四类「留空」是**非法**（这张表没填完）：

        √  两句意义相同 -> 直接出结论，不调 LLM（lookup_judgement 记 source="table"）
        ×  两句意义不同 -> 直接出结论，不调 LLM（同上）
        ○  交大模型做进一步判断 -> 走 LLM 兜底（source="defer"）
        留空（或认不出的符号）-> 非法：启动打警告，落到处如实降级交 LLM（source="illegal"）

    约定：
      1. 匹配是对称的：(里1, 外1) 与 (外1, 里1) 是同一个逻辑对，写一侧即可；两侧都写且
         不一致算冲突（记 problem，按行主序先出现的为准）。**留空**指这一对没有可用的结论，
         三种情形都算非法、都记进 problems（启动时打警告）：两侧都没写、哪一侧写了却认不出
         （符号打错）、表头或首列列了名字却没有那一格（某行短了一截、只写了行没写列）。
      2. 表里没列出的 schema 名（如运行期 llm_free 自由命名的 里3）算未命中 -> 交 LLM，
         不报警。这是「只列想手工裁定的那些」的口子，也是这张表不必穷举的理由。
      3. schema 名为 None（没判出 schema）那一路的标签写 未判出 常量（JUDGE_NO_SCHEMA）。
      4. 对角线自动填，作者不必写、写了也不算数：真实 schema 结对角格 √，未判出 的对角格 ○。
         自动填的格子不计入 filled，于是「只写了表头」仍算空表（走既有的空表提示与兜底）。
      5. 以 # 开头的行整行跳过，供作者写理由——格子只放符号，没有旧版 JSON5 的 note 字段。
         problems 里的行号仍按文件实际行算，跳过注释行也不会错位。
      6. 文件用 utf-8-sig 读（Excel 存盘会带 BOM），csv.reader 配 newline="" 以正确处理 CRLF。

    格式说明只能写在这里：CSV 放不下注释，而这张表是要用 Excel 打开填的。
    `problems` 里是给人看的诊断（非法格、冲突、重复标签），跑批入口启动时打印。

    Returns:
        dict: {"cells": {(标签 a, 标签 b): 符号}——只有符号认得出的对才进来, "labels": [标签, ...],
               "filled": 作者写过的对数（镜像两格算一格、自动对角线不算；符号认不出的也算写过，
                         否则整表只剩认不出的符号时会被当成空模板，落点从 illegal 滑成 miss）,
               "problems": [诊断字符串, ...]}
    """
    path = _table_path(path, "judge_table", corpus_type)
    if not path.exists():
        return {"cells": {}, "labels": [], "filled": 0, "problems": []}
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return _judge_table_from_rows(csv.reader(f))



def lookup_judgement(schema_a: str | None, schema_b: str | None, table: dict | None = None) -> tuple[bool | None, dict]:
    """按两个 schema 查判定表（CSV 矩阵，格式见 load_judge_table），判断两句意义是否相同。

    查到的格子决定下一步：√/× 直接出结论，○ 交 LLM，留空（非法）也如实交 LLM。
    schema 名为 None（没判出 schema）那一路按标签 未判出 查。表里没列出的 schema 名算未命中；
    整张表还没填（filled 为 0）也一律算未命中——空模板不该让每条记录都背一句「这格非法留空」。

    容错刻意写在这里而不是 load_judge_table 里：表是可以注入的（构造 JudgeAgent 时给 table=），
    注入的裸表 {"cells": ...} 或 {} 不经过读表那一步，直接落到这里。

    table 不给就按**默认语料类型**（方位词）读一张：这只是给临时脚本行个方便，跑批路径上一律
    由 agent 传自己那张（JudgeAgent 构造时按 corpus_type 读好存进 self.table），
    所以这里没有 corpus_type 参数——别在这里省 table，那样另一类语料会静默拿到方位词表的结论。

    Returns:
        tuple[bool | None, dict]: (判定结果或 None, 查表详情)。None 表示没有直接结论。
        详情里的 source 把查表结果分成四类，后三类都要 LLM 兜底：
            "table"   格子是 √/×，same 即结论
            "defer"   格子是 ○，交 LLM 做进一步判断
            "miss"    schema 名不在表里，或整张表还没填（空模板）
            "illegal" 格子留空/符号认不出（非法），降级交 LLM
    """
    table = load_judge_table() if table is None else table
    cells = table.get("cells") or {}
    labels = table.get("labels") or []
    label_a, label_b = _judge_label(schema_a), _judge_label(schema_b)
    detail = {"a": schema_a, "b": schema_b, "label_a": label_a, "label_b": label_b, "cell": None}

    symbol = cells.get((label_a, label_b))
    if symbol is None:
        # 表是对称的，读表时两把键都会注册（load_judge_table），但注入的表未必：
        # 只写了 (里1, 外1) 一格时，(外1, 里1) 也该查到它，不该滑成未命中。
        symbol = cells.get((label_b, label_a))
    if symbol == JUDGE_CELL_SAME:
        return True, {**detail, "source": "table", "cell": symbol}
    if symbol == JUDGE_CELL_DIFFERENT:
        return False, {**detail, "source": "table", "cell": symbol}
    if symbol == JUDGE_CELL_LLM:
        return None, {**detail, "source": "defer", "cell": symbol}
    # 没有这一格：两侧标签都在表里、表也填过 -> 这一格是作者漏填的非法空格；否则只是未命中
    if (table.get("filled") or 0) and label_a in labels and label_b in labels:
        return None, {**detail, "source": "illegal"}
    return None, {**detail, "source": "miss"}



PAIR_CSV_COLUMNS: tuple[tuple[str, str], ...] = (
    # 记录标识「来源文档编号-源行号-第几个目标词位置-该位置第几个替换句」
    # （见 spatial_graphs._record_id）：第三段把句内全部目标词位置都算上，空位置也占号；
    # 没有替换句的记录是「文档号-行号-0-0」。id 之前产出的旧记录没有这个字段，这一格留空
    ("id", "id"),
    ("原句", "pair.a.sentence"),
    ("替换句", "pair.b.sentence"),
    ("关键词a", "focus_word.word"),
    ("关键词下标a", "focus_word.index"),
    ("关键词b", "focus_word_b.word"),
    ("a的图式", "schema.a.name"),
    ("b的图式", "schema.b.name"),
    ("是否同义", "judgement.same_meaning"),
    ("判断理由", "judgement.reason"),
    ("判断来源", "judgement.source"),
    ("查表结果", "judgement.lookup"),
    ("阶段", "stage"),
    # 「阶段」只说走到哪一步停下，看不出这条记录**成不成立**——判定失败、闸门没判出来
    # 都停在同一个阶段。落最终 status 与失败原因，人工池才能按「留空」的真实由头分层
    # （改写未命中 / 非空间 / 不通顺 / 未调 LLM / 调用失败），而不是把几种原因混成一类（D5）。
    ("最终状态", "status"),
    ("失败原因", "status_reason"),
    # 稳定溯源与候选唯一键（D2/D1）：按它们回连结构化原记录、查同一候选有没有重复产出
    ("句子ID", "sentence_id"),
    ("候选唯一键", "candidate_key"),
    ("是否准入", "admission.is_admitted"),
    ("模型名称", "model_name"),
)
"""成对记录拍平 csv 的列序：表头 -> 记录里的点分路径（形状见 spatial_graphs.serialize_pair）

真源就在这里：跑批收尾（spatial_runner.ResultWriter.finish）与独立的导出脚本
（export_pairs_csv.py）都用这一份，改列只改这里。正式 pair / synonym 共用这张表，
synonym 不做图式与查表，对应列留空；单句与改写检查诊断图不导出（见 GraphSpec.csv_columns）。
首列 id 是记录标识（来源文档编号-源行号-第几个目标词位置-第几个替换句，口径见
spatial_graphs._record_id），在记录里就是顶层一个字段、点分路径只有一段；旧记录缺它时这一格留空。
编号只在同一次跑批的输入内唯一（文档编号随 --offset 重排），跨文件的身份仍看「句子ID」。
末列「模型名称」来自顶层 model_name，记录本次 --model 的配置名；--no-llm 模式或旧记录缺该字段时留空。
"""


def _dig(record: dict, path: str, default: Any = "") -> Any:
    """沿点分路径取值；路径上任一段缺失、为 None 或不是字典，就返回 default"""
    cur = record
    for key in path.split("."):
        if not isinstance(cur, dict) or key not in cur or cur[key] is None:
            return default
        cur = cur[key]
    return cur


def _csv_cell(record: dict, path: str) -> str:
    """把一个字段拍成 csv 单元格：布尔转「是/否」，其余原样转字符串，空值留空。

    「原句 / 替换句」列优先取顶层的 raw_sentence / replacement_raw_sentence；
    旧记录没有原文时才回退 pair.a/b.sentence（无空白切片拼接）。
    """
    if path in ("pair.a.sentence", "pair.b.sentence"):
        side = path.split(".")[1]
        raw = pair_raw_sentence(record, side)
        value = raw if raw is not None else _dig(record, path)
    else:
        value = _dig(record, path)
    if isinstance(value, bool):
        return "是" if value else "否"
    return "" if value is None else str(value)


def write_pairs_csv(
    records: Iterable[dict], path: str | Path, columns: tuple[tuple[str, str], ...] = PAIR_CSV_COLUMNS
) -> tuple[int, int]:
    """把成对记录拍平成 csv，返回（总行数，其中有同义判断的行数）

    只有走到 semantic_ok 的记录才有图式与同义判断（judgement 非空），其余记录
    （not_spatial、semantic_failed_* 等）这两块是空的，对应格子留空；「阶段」列保留原始
    stage 值，用来区分有没有判断——semantic_ok 即有判断，其余为空判断。

    输出用 utf-8-sig（带 BOM）写：面向 Excel/记事本，与仓库读 csv 的口径一致
    （见 load_judge_table 的注释与 utils.read_text 的说明）。
    """
    judged = 0
    total = 0
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([header for header, _ in columns])
        for record in records:
            writer.writerow([_csv_cell(record, field) for _, field in columns])
            total += 1
            if _dig(record, "judgement.same_meaning", None) is not None:
                judged += 1
    return total, judged
