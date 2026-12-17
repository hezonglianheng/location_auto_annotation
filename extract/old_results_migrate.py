# encoding: utf8
"""把旧 extract 主文件（schema 2.x）一次性迁移到 v3 主文件。

本脚本只做落盘结构转换，不调用句法分析、词网或模型；业务代码不得导入它。
旧记录中无法精确定位的证据不会写入主文件，而是写入 ``<OUTPUT>.migration.jsonl``。

用法::

    python -m extract.old_results_migrate INPUT OUTPUT --source-root .
"""


from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Iterable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from extract import migrate_normalize as _normalize
from extract import migrate_record as _record_module

# 兼容旧导入：字段归一与证据整理辅助从 migrate_normalize 暴露到本模块。
ROLE_ALIASES = _normalize.ROLE_ALIASES
ROLE_NAMES = _normalize.ROLE_NAMES
KNOWN_BACKENDS = _normalize.KNOWN_BACKENDS
KIND_LABELS = _normalize.KIND_LABELS
NEGATIVE_CANDIDATE_STATUSES = _normalize.NEGATIVE_CANDIDATE_STATUSES
NO_LLM_SCREENING = _normalize.NO_LLM_SCREENING
MigrationError = _normalize.MigrationError
records = _normalize.records
normalize_corpus_type = _normalize.normalize_corpus_type
_error = _normalize._error
_is_int = _normalize._is_int
_clean_tokens = _normalize._clean_tokens
_align_tokens = _normalize._align_tokens
_resolve_token_index = _normalize._resolve_token_index
_walk_match_nodes = _normalize._walk_match_nodes
_grounding_blocks = _normalize._grounding_blocks
_kind_from = _normalize._kind_from
_source_paths = _normalize._source_paths
_sentence_span = _normalize._sentence_span
_role_from_item = _normalize._role_from_item
_rule_from_item = _normalize._rule_from_item
_roles_from_grounding = _normalize._roles_from_grounding
_rule_from_grounding = _normalize._rule_from_grounding
_candidate_id = _normalize._candidate_id
_attempts = _normalize._attempts
_lexeme_status = _normalize._lexeme_status
_screening_from_verdict = _normalize._screening_from_verdict
_summarize_unassigned_attempts = _normalize._summarize_unassigned_attempts

# 兼容旧导入：候选转换与记录构建从 migrate_record 暴露到本模块。
_candidate_from_entry = _record_module._candidate_from_entry
_build_record = _record_module._build_record
_looks_like_v3 = _record_module._looks_like_v3
_is_legacy_main_record = _record_module._is_legacy_main_record
_check_record_shape = _record_module._check_record_shape

def _atomic_text_writer(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
        delete=False,
    )
    return handle


def migrate_file(
    input_path: Path,
    output_path: Path,
    source_root: Path,
    overwrite: bool = False,
    default_backend: str = "unknown",
) -> dict[str, Any]:
    """迁移一个文件；成功后才原子替换输出，失败时删除临时文件。"""
    input_path = Path(input_path)
    output_path = Path(output_path)
    source_root = Path(source_root)
    if input_path.resolve() == output_path.resolve():
        raise MigrationError(0, "OUTPUT 不能与 INPUT 相同；禁止覆盖输入文件")
    if output_path.exists() and not overwrite:
        raise MigrationError(0, f"输出已存在：{output_path}；如确认覆盖请加 --overwrite")
    report_path = Path(str(output_path) + ".migration.jsonl")
    if report_path.resolve() == input_path.resolve():
        raise MigrationError(0, f"迁移报告路径与 INPUT 相同：{report_path}")
    if report_path.exists() and not overwrite:
        raise MigrationError(
            0, f"迁移报告已存在：{report_path}；如确认覆盖请加 --overwrite"
        )

    if not input_path.is_file():
        raise MigrationError(0, f"输入文件不存在：{input_path}")

    try:
        output_handle = _atomic_text_writer(output_path)
    except Exception:
        raise
    try:
        report_handle = _atomic_text_writer(report_path)
    except Exception:
        output_handle.close()
        Path(output_handle.name).unlink(missing_ok=True)
        raise
    stats: dict[str, Any] = {
        "input_lines": 0,
        "records": 0,
        "candidates": 0,
        "incomplete": 0,
        "v3_passthrough": 0,
    }
    try:
        with input_path.open("r", encoding="utf-8-sig") as source, output_handle as out, report_handle as report_out:
            for line_no, line in enumerate(source, start=1):
                if not line.strip():
                    continue
                stats["input_lines"] += 1
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise _error(line_no, f"JSON 解析失败：{exc.msg}（列 {exc.colno}）") from exc
                already_v3, _ = _check_record_shape(record, line_no)
                migrated, report = _build_record(
                    record, source_root, line_no, already_v3, default_backend
                )
                out.write(json.dumps(migrated, ensure_ascii=False) + "\n")
                report_out.write(json.dumps(report, ensure_ascii=False) + "\n")
                stats["records"] += 1
                stats["candidates"] += len(migrated.get("candidates") or [])
                stats["incomplete"] += report.get("incomplete", 0)
                if already_v3:
                    stats["v3_passthrough"] += 1
        report_temp = Path(report_handle.name)
        output_temp = Path(output_handle.name)
        backups: list[tuple[Path, Path]] = []
        published: list[Path] = []
        try:
            for target in (report_path, output_path):
                if target.exists():
                    backup = target.with_name(f".{target.name}.bak-{uuid.uuid4().hex}")
                    os.replace(target, backup)
                    backups.append((target, backup))
            os.replace(report_temp, report_path)
            published.append(report_path)
            os.replace(output_temp, output_path)
            published.append(output_path)
        except Exception:
            for target in published:
                if not any(target == original for original, _ in backups):
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
            for target, backup in backups:
                try:
                    target.unlink(missing_ok=True)
                    os.replace(backup, target)
                except OSError:
                    pass
            raise
        else:
            for _, backup in backups:
                try:
                    backup.unlink(missing_ok=True)
                except OSError:
                    pass
    except Exception:
        for handle in (output_handle, report_handle):
            try:
                handle.close()
            except Exception:
                pass
            try:
                Path(handle.name).unlink(missing_ok=True)
            except Exception:
                pass
        raise
    stats["output"] = str(output_path)
    stats["report"] = str(report_path)
    stats["tools_backend"] = default_backend
    return stats


def _manifest_backend(input_path: Path) -> str:
    """从同名 extract manifest 取实际句法后端；内容或哈希不匹配时返回 unknown。"""
    manifest_path = input_path.parent / f"{input_path.stem}.extract-manifest.json"
    if not manifest_path.is_file():
        return "unknown"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "unknown"
    if not isinstance(manifest, dict):
        return "unknown"
    main = manifest.get("main")
    expected = manifest.get("main_sha256")
    # 只有文件名与哈希同时匹配才能证明这份 manifest 描述的就是当前输入。
    if not isinstance(main, str) or Path(main).name != input_path.name:
        return "unknown"
    if not isinstance(expected, str) or len(expected) != 64:
        return "unknown"
    digest = hashlib.sha256(input_path.read_bytes()).hexdigest()
    if digest != expected:
        return "unknown"
    backend = manifest.get("backend")
    if isinstance(backend, str) and backend.strip().lower() in KNOWN_BACKENDS:
        return backend.strip().lower()
    return "unknown"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "把旧 extract 主文件（schema 2.x）迁移为 v3，并把无法无损恢复的证据写入 "
            "<OUTPUT>.migration.jsonl。"
        )
    )
    parser.add_argument("input", help="旧 extract 主文件（UTF-8 JSONL）")
    parser.add_argument("output", help="新的 v3 主文件；不能与 INPUT 相同")
    parser.add_argument(
        "--source-root",
        required=True,
        help="解析旧 source_file 相对路径的根目录；已是绝对路径的 source_file 保持不变",
    )
    parser.add_argument(
        "--backend",
        default=None,
        help="旧记录缺少 backend 时写入 role_extract.tools 的句法后端；默认读取同名 manifest，"
        "仍无证据则写 unknown",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="允许覆盖已存在的 OUTPUT；INPUT 始终不允许被覆盖",
    )
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        input_path = Path(args.input)
        cli_backend = (args.backend or "").strip().lower()
        if cli_backend and cli_backend not in KNOWN_BACKENDS:
            raise MigrationError(
                0,
                f"--backend 只接受 {sorted(KNOWN_BACKENDS)}，收到 {args.backend!r}",
            )
        backend = cli_backend or _manifest_backend(input_path)
        stats = migrate_file(
            input_path,
            Path(args.output),
            Path(args.source_root).expanduser().resolve(),
            overwrite=args.overwrite,
            default_backend=backend,
        )
    except MigrationError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    print(
        f"迁移完成：输入行 {stats['input_lines']}，输出记录 {stats['records']}，"
        f"候选 {stats['candidates']}，incomplete {stats['incomplete']}，"
        f"工具后端 {stats['tools_backend']}，报告 {stats['report']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
