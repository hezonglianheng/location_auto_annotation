# encoding: utf8

"""补判 extract 标准输出中指定类型的失败材料。

输入是 ``extract`` 模块产出的标准 JSONL。脚本按原 verdict 的 index/word 重新送
LLM，输出是“原有结果 + 后续补充结果”的**总集**：输入有多少行，输出就有多少行，
顺序不变；未命中的、补判后仍失败的和 limit 跳过 的行都按原字节保留。mixed 记录里
已经成功的 verdict 不会重跑。

错误类型由 ``ERROR_RULES`` 注册表选择，默认只处理 402 / Insufficient Balance /
余额不足。后续增加错误类型时，只需增加注册项；核心读写与补判流程与具体错误文案无关。

用法：:

    python -m extract.llm_screen.rescreen 输入.jsonl \
        -f config_files/localization/extract/dependency_rules.json5 \
        -o 输入.rescreened.jsonl \
        --screen-model deepseek-flash \
        --screen-workers 8 --screen-batch-size 20

    # 显式补判其他错误类型（可重复或逗号分隔）
    python -m extract.llm_screen.rescreen 输入.jsonl -f ... -o ... \
        --error-type timeout,http_5xx

    # 自定义关键词（与 --error-type 取并集）
    python -m extract.llm_screen.rescreen 输入.jsonl -f ... -o ... \
        --error-keyword 'rate limit'

本地模型（配置里带 local_service）会复用已启动的服务；服务未启动时由本程序拉起，
并且只关闭本程序自己拉起的服务。当前脚本与 ``python -m extract`` 主流程完全隔离。

模块拆分：
    ``rescreen_state.py``   错误选择器、格式校验、签名与检查点读写
    ``rescreen_setup.py``   规则归属校验、筛选器构造、输入路径与 CLI 参数
    ``rescreen.py``（本文件）补判主循环与入口，并保留全部兼容导出
"""

from __future__ import annotations

import argparse as argparse
import hashlib as hashlib
import json
import os
import re as re
import sys
import time
from dataclasses import dataclass as dataclass
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from extract import records as record_schema
from extract.llm_screen import (
    candidate_screening,
    local_model_service,
    sentence_screening,
)
from extract.llm_screen.rescreen_setup import (
    _build_parser as _build_parser,
    _build_screener as _build_screener,
    _checkpoint_path as _checkpoint_path,
    _default_summary_path as _default_summary_path,
    _normalize_screen_kind as _normalize_screen_kind,
    _parse_error_keywords as _parse_error_keywords,
    _parse_error_types as _parse_error_types,
    _partial_path as _partial_path,
    _rescreen_input_paths as _rescreen_input_paths,
    _rule_kind_from_config as _rule_kind_from_config,
    _validate_project_rule_profile as _validate_project_rule_profile,
)
from extract.llm_screen.rescreen_state import (
    DEFAULT_ERROR_TYPES as DEFAULT_ERROR_TYPES,
    ERROR_RULES as ERROR_RULES,
    ErrorRule as ErrorRule,
    ErrorSelector as ErrorSelector,
    _CHECKPOINT_VERSION as _CHECKPOINT_VERSION,
    _encode_record as _encode_record,
    _format_mismatch_error as _format_mismatch_error,
    _input_signature as _input_signature,
    _line_ending as _line_ending,
    _load_checkpoint as _load_checkpoint,
    _new_stats as _new_stats,
    _note_record_format as _note_record_format,
    _record_format as _record_format,
    _save_checkpoint as _save_checkpoint,
    _scan_prefix_format as _scan_prefix_format,
    _validate_v3_record as _validate_v3_record,
)
from utils.corpus.corpus_metadata import (
    ProfileError as ProfileError,
    load_profile_metadata as load_profile_metadata,
    normalize_corpus_type,
    resolve_profile as resolve_profile,
    resolve_profile_file as resolve_profile_file,
)
from utils.pipeline.file_paths import atomic_write_text, validate_output_paths
from utils.settings import config as config


def _process(
    *,
    input_path: Path,
    output_path: Path,
    summary_path: Path,
    checkpoint_path: Path,
    partial_path: Path,
    signature: dict,
    stats: dict[str, Any],
    input_offset: int,
    output_offset: int,
    resume: bool,
    screener: sentence_screening.SentenceScreener,
    selector: ErrorSelector,
    limit: int,
    io_batch_size: int,
    progress_every: int,
) -> dict[str, Any]:
    started = time.perf_counter()
    prefix_physical_lines: int | None = None
    if resume and stats.get("record_format") is None and input_offset > 0:
        # 旧 checkpoint 没有格式标记：先扫描已处理前缀，避免漏检断点两侧的混合格式。
        stats["record_format"], prefix_physical_lines = _scan_prefix_format(
            input_path, input_offset
        )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    mode = "r+b" if resume else "wb"
    with open(input_path, "rb") as source, open(partial_path, mode) as target:
        if resume:
            target.seek(output_offset)
            target.truncate()
        else:
            target.seek(0)
            target.truncate()
        source.seek(input_offset)

        line_no = stats.get("input_records", 0)
        if prefix_physical_lines is not None:
            line_no = max(line_no, prefix_physical_lines)
        chunks_done = 0
        while True:
            raw_lines: list[bytes] = []
            for _ in range(io_batch_size):
                raw = source.readline()
                if not raw:
                    break
                raw_lines.append(raw)
            if not raw_lines:
                break

            records: list[dict] = []
            for raw in raw_lines:
                line_no += 1
                try:
                    record = json.loads(raw)
                except Exception as exc:  # noqa: BLE001 —— 标准输出里出现坏行时不能发布半成品
                    raise ValueError(f"输入第 {line_no} 行不是合法 JSON：{exc!r}") from exc
                if not isinstance(record, dict):
                    raise ValueError(f"输入第 {line_no} 行不是 JSON 对象")
                _note_record_format(stats, record, input_path, line_no)
                _validate_v3_record(record, input_path, line_no, stage="补判前")
                if record_schema.is_v3_record(record):
                    screener_kind = getattr(screener, "kind", None)
                    if screener_kind:
                        actual = normalize_corpus_type(record.get("kind"))
                        expected = normalize_corpus_type(screener_kind)
                        if actual != expected:
                            raise ValueError(
                                f"输入第 {line_no} 行 kind={record.get('kind')!r} "
                                f"与补判词类型 {screener_kind!r} 不一致"
                            )
                records.append(record)

            # 必须用改写前的原始字节长度推进输入偏移；否则续跑会从半行开始。
            read_bytes = sum(len(raw) for raw in raw_lines)

            selected_indices: list[int] = []
            selected_records: list[dict] = []
            for index, record in enumerate(records):
                if not selector.matches_record(record):
                    stats["unselected_records"] += 1
                    continue
                stats["selected_records"] += 1
                if limit > 0 and stats["processed_selected_records"] + len(selected_records) >= limit:
                    stats["limit_skipped"] += 1
                    continue
                selected_indices.append(index)
                selected_records.append(record)

            if selected_records:
                v3_flags = [record_schema.is_v3_record(item) for item in selected_records]
                if any(v3_flags) and not all(v3_flags):
                    raise ValueError(
                        "同一输入文件混有 v3 与旧格式记录；请先统一格式再补判"
                    )
                if all(v3_flags):
                    rescreened_rows = selected_records
                    retry_stats = candidate_screening.screen_candidates(
                        selected_records, screener, retry=selector.matches_verdict
                    )
                else:
                    rescreened_rows, retry_stats = screener.rescreen_rows(
                        selected_records, selector.matches_verdict
                    )
                if len(rescreened_rows) != len(selected_records):
                    raise RuntimeError(
                        "补判返回行数与输入不一致，拒绝发布可能缺行的输出："
                        f"{len(rescreened_rows)} != {len(selected_records)}"
                    )
                if any(actual is not expected for actual, expected in zip(rescreened_rows, selected_records, strict=False)):
                    raise RuntimeError(
                        "补判返回行顺序或对象身份发生变化，拒绝发布可能变序的输出"
                    )
                stats["processed_selected_records"] += len(selected_records)
                stats["attempted_records"] += int(retry_stats.get("rows_rescreened", 0))
                stats["unmappable_records"] += max(
                    0, len(selected_records) - int(retry_stats.get("rows_rescreened", 0))
                )
                for key in ("verdicts_retried", "verdicts_updated", "unmappable_verdicts", "rows_rescreened"):
                    stats[key] += int(retry_stats.get(key, 0))
                for index, record in zip(selected_indices, rescreened_rows, strict=False):
                    # 只归一将被重新编码的行；未选中行沿用原字节。
                    targets = record["candidates"] if record_schema.is_v3_record(record) else [record]
                    for item in targets:
                        block = item.get("screening")
                        if isinstance(block, dict):
                            item["screening"] = record_schema.normalize_screening_reasons(block)
                    _validate_v3_record(
                        record,
                        input_path,
                        line_no - len(records) + index + 1,
                        stage="写回前",
                    )
                    if record_schema.is_v3_record(record):
                        raw_status = record_schema.summary_status(record)
                        status = {
                            "pass": sentence_screening.SCREENING_TRUE,
                            "fail": sentence_screening.SCREENING_FALSE,
                        }.get(raw_status, raw_status)
                    else:
                        status = sentence_screening.screening_status(record)
                    if status == sentence_screening.SCREENING_TRUE:
                        stats["repaired_true"] += 1
                    elif status == sentence_screening.SCREENING_FALSE:
                        stats["repaired_false"] += 1
                    elif status == sentence_screening.SCREENING_LIMIT:
                        stats["still_limit"] += 1
                    elif status == sentence_screening.SCREENING_ERROR:
                        stats["still_error"] += 1
                        if not selector.matches_record(record):
                            stats["still_error_non_matching"] += 1
                    else:
                        stats["still_other"] += 1
                    if status not in (
                        sentence_screening.SCREENING_TRUE,
                        sentence_screening.SCREENING_FALSE,
                    ):
                        stats["unresolved_records"] += 1
                    if selector.matches_record(record):
                        stats["still_matching_records"] += 1
                    raw_lines[index] = _encode_record(record, raw_lines[index])

            written = 0
            for raw in raw_lines:
                target.write(raw)
                written += 1
            if written != len(records):
                raise RuntimeError(
                    f"写出行数与读入不一致：{written} != {len(records)}；拒绝发布"
                )
            target.flush()
            os.fsync(target.fileno())

            input_offset += read_bytes
            output_offset = target.tell()
            stats["input_records"] += len(raw_lines)
            stats["output_records"] += written
            chunks_done += 1
            _save_checkpoint(
                checkpoint_path,
                {
                    "version": _CHECKPOINT_VERSION,
                    "signature": signature,
                    "input_offset": input_offset,
                    "output_offset": output_offset,
                    "stats": stats,
                },
            )
            if progress_every > 0 and chunks_done % progress_every == 0:
                print(
                    f"[补判] 已读 {stats['input_records']} 行，"
                    f"选中 {stats['selected_records']} 条，"
                    f"已尝试 {stats['attempted_records']} 条，"
                    f"修复 {stats['repaired_true'] + stats['repaired_false']} 条，"
                    f"仍失败 {stats['still_error']} 条",
                    flush=True,
                )

    stats["elapsed_seconds"] = round(time.perf_counter() - started, 4)
    stats["limit"] = limit or None
    stats["selection"] = selector.signature()
    stats["selection_description"] = selector.describe()
    stats["remaining_records"] = stats["unresolved_records"] + stats["limit_skipped"]
    stats["remaining_matching_records"] = stats["still_matching_records"] + stats["limit_skipped"]
    stats["screener"] = screener.stats()

    # 总集与顺序的不变式：所有输入行都必须原位置写出一条输出。
    if stats["input_records"] != stats["output_records"]:
        raise RuntimeError(
            f"输出不是输入总集：输入 {stats['input_records']} 行，"
            f"输出 {stats['output_records']} 行；拒绝发布"
        )
    if stats["selected_records"] + stats["unselected_records"] != stats["input_records"]:
        raise RuntimeError("selected + unselected 与输入行数不一致；拒绝发布")
    if input_offset != input_path.stat().st_size:
        raise RuntimeError(
            f"输入未完整读完：偏移 {input_offset} != 文件大小 {input_path.stat().st_size}"
        )

    # 收尾顺序：先写 summary，再写带 complete 的 checkpoint，最后发布最终文件。
    # 这样 rename 后中断时，checkpoint 足以让下一次 --resume 只做幂等清理。
    with atomic_write_text(summary_path) as handle:
        handle.write(json.dumps(stats, ensure_ascii=False, indent=2) + "\n")
    _save_checkpoint(
        checkpoint_path,
        {
            "version": _CHECKPOINT_VERSION,
            "signature": signature,
            "input_offset": input_offset,
            "output_offset": output_offset,
            "complete": True,
            "stats": stats,
        },
    )
    os.replace(partial_path, output_path)
    checkpoint_path.unlink(missing_ok=True)
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    input_path = Path(args.input)
    if not input_path.is_file():
        parser.error(f"输入文件不存在：{input_path}")
    if args.limit < 0:
        parser.error("--limit 不能为负数")
    if args.max_retries is not None and args.max_retries < 0:
        parser.error("--max-retries 不能为负数")
    if args.io_batch_size < 1:
        parser.error("--io-batch-size 必须是正整数")
    if args.progress_every < 0:
        parser.error("--progress-every 不能为负数")
    try:
        selector = ErrorSelector(
            _parse_error_types(args.error_type),
            _parse_error_keywords(args.error_keyword),
        )
    except ValueError as exc:
        parser.error(str(exc))

    output_path = (
        Path(args.output)
        if args.output
        else input_path.with_name(input_path.stem + ".rescreened.jsonl")
    )
    summary_path = Path(args.summary) if args.summary else _default_summary_path(output_path)
    partial_path = _partial_path(output_path)
    checkpoint_path = _checkpoint_path(output_path)

    screener = _build_screener(args)
    input_paths = _rescreen_input_paths(args, input_path, screener.kind or "")
    validate_output_paths(
        input_paths,
        [output_path, summary_path, partial_path, checkpoint_path],
    )
    signature = _input_signature(
        input_path,
        args.screen_model,
        Path(args.filter_config_path),
        screener.kind or "",
        screener.system_prompt,
        selector.signature(),
    )

    if args.overwrite:
        for path in (output_path, summary_path, partial_path, checkpoint_path):
            path.unlink(missing_ok=True)

    stats = _new_stats()
    input_offset = 0
    output_offset = 0
    resume = bool(args.resume and checkpoint_path.exists())
    if resume:
        checkpoint = _load_checkpoint(checkpoint_path)
        if checkpoint.get("signature") != signature:
            raise ValueError(
                "checkpoint 与当前输入/模型/规则/提示语/错误选择器签名不一致，拒绝续跑；"
                "请加 --overwrite 从头开始"
            )
        input_offset = int(checkpoint.get("input_offset") or 0)
        output_offset = int(checkpoint.get("output_offset") or 0)
        input_size = input_path.stat().st_size
        if not 0 <= input_offset <= input_size:
            raise ValueError(
                f"checkpoint 的输入偏移越界：{input_offset}（文件大小 {input_size}）；"
                "请加 --overwrite 从头开始"
            )
        if output_offset < 0:
            raise ValueError(f"checkpoint 的输出偏移非法：{output_offset}")
        saved_stats = checkpoint.get("stats")
        if isinstance(saved_stats, dict):
            stats.update(saved_stats)

        if output_path.exists():
            # rename 后、summary/checkpoint 清理前中断的窗口：partial 已变成最终输出，
            # checkpoint 已标记 complete。此时只补齐收尾，不重新发请求。
            if checkpoint.get("complete") is True and not partial_path.is_file():
                if not summary_path.exists():
                    with atomic_write_text(summary_path) as handle:
                        handle.write(
                            json.dumps(saved_stats or stats, ensure_ascii=False, indent=2) + "\n"
                        )
                checkpoint_path.unlink(missing_ok=True)
                print(
                    f"[补判] 最终输出已发布，仅清理收尾状态：{output_path}",
                    flush=True,
                )
                return 0
            raise ValueError(
                f"输出文件已存在，但 checkpoint 不在可恢复的已完成状态：{output_path}；"
                "请加 --overwrite 从头开始，或换一个 -o 路径"
            )

        if not partial_path.is_file():
            raise ValueError(
                f"checkpoint 存在但 partial 文件缺失：{partial_path}；"
                "请加 --overwrite 从头开始"
            )
        if partial_path.stat().st_size < output_offset:
            raise ValueError(
                f"partial 文件比 checkpoint 记录的输出偏移短："
                f"{partial_path}（{partial_path.stat().st_size} < {output_offset}）；"
                "请加 --overwrite 从头开始"
            )
        stats["resumed_from_input_offset"] = input_offset
        stats["resumed_from_output_offset"] = output_offset
        print(
            f"[补判] 从 checkpoint 续跑：输入偏移 {input_offset}，"
            f"输出偏移 {output_offset}，已尝试 {stats.get('attempted_records', 0)} 条",
            flush=True,
        )
    elif args.resume:
        if partial_path.exists():
            raise ValueError(
                "--resume 指定续跑，但 checkpoint 缺失而 partial 已存在；"
                "为避免丢掉已有进度，拒绝从头截断。请恢复 checkpoint，"
                "或显式加 --overwrite 重新开始"
            )
        print("[补判] 未找到 checkpoint，按新任务从头开始", flush=True)

    if not resume:
        existing = [
            path
            for path in (output_path, partial_path, checkpoint_path, summary_path)
            if path.exists()
        ]
        if existing:
            raise ValueError(
                "检测到已有输出/断点文件，未加 --resume 或 --overwrite，拒绝覆盖或截断："
                + "、".join(str(path) for path in existing)
            )
        # 清理可能残留的旧 checkpoint（正常情况下上面的检查已确保不存在）。
        checkpoint_path.unlink(missing_ok=True)

    print(f"[补判] 输入：{input_path}")
    print(f"[补判] 输出：{output_path}")
    print(f"[补判] 模型：{args.screen_model}；配置：{args.filter_config_path}")
    print(f"[补判] 错误选择：{selector.describe()}")
    print(f"[补判] {screener.describe()}")

    # 本地模型服务复用/启动范围包住 warm 与全部补判；远程模型是空上下文。
    with local_model_service.for_model(args.screen_model, enabled=screener.enabled):
        screener.warm()
        stats = _process(
            input_path=input_path,
            output_path=output_path,
            summary_path=summary_path,
            checkpoint_path=checkpoint_path,
            partial_path=partial_path,
            signature=signature,
            stats=stats,
            input_offset=input_offset,
            output_offset=output_offset,
            resume=resume,
            screener=screener,
            selector=selector,
            limit=args.limit,
            io_batch_size=args.io_batch_size,
            progress_every=args.progress_every,
        )

    print(
        f"[补判] 完成：输入 {stats['input_records']} 行，输出 {stats['output_records']} 行；"
        f"选中 {stats['selected_records']} 条，"
        f"修复 true={stats['repaired_true']} / false={stats['repaired_false']}，"
        f"未解决 {stats['remaining_records']}，limit 跳过 {stats['limit_skipped']}",
        flush=True,
    )
    print(f"[补判] 统计：{summary_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
