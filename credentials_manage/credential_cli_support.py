# encoding: utf8

"""``credentials_manage`` 命令行公共设施：退出码、输出/脱敏、交互与配置辅助、参数解析。

子命令的具体处理保留在 :mod:`credentials_manage.cli`；本模块只提供它们共用的
UI 约定与 argparse 解析器。``build_parser`` 在调用时才引用 ``cli`` 里的处理器，
因此导入本模块不会触发命令实现，也不会加载 ``keyring``。
"""

from __future__ import annotations

import argparse
import sys
import unicodedata

from credentials_manage import credentials, model_config

EXIT_OK = 0
EXIT_MISSING = 1
EXIT_USAGE = 2
EXIT_BACKEND = 3
EXIT_MIGRATION = 4
EXIT_INTERRUPTED = 130
"""Ctrl-C 的惯例退出码（不与 0-4 的语义冲突）。"""

_ACTION_LABELS = {
    "migrate": "迁移到 Keyring",
    "reuse": "共用已有凭据",
    "batch": "批处理独立密钥",
    "batch-reuse": "批处理共用凭据",
    "anonymous": "免认证（credential: null）",
    "needs-secret": "待补密钥",
    "batch-needs-secret": "批处理待补密钥",
    "unchanged": "保持原样",
    "skipped": "已跳过",
}
"""报告里的动作名 -> 表格里的中文说明。"""

_SOURCE_LABELS = {
    "env": "env",
    "keyring": "keyring",
    "none": "-",
    "unavailable": "backend-unavailable",
}

_IMPORT_ACTION_LABELS = {
    "add": "新增",
    "update": "覆盖",
    "skip": "跳过",
    "conflict": "冲突",
}


# --------------------------------------------------------------------------- #
# 输出小工具
# --------------------------------------------------------------------------- #
def _warn(message: str) -> None:
    print(f"警告：{_redact(message)}", file=sys.stderr)


def _error(message: str) -> None:
    print(f"错误：{_redact(message)}", file=sys.stderr)


def _redact(text: str) -> str:
    """用本进程已解析过的密钥做兜底替换，避免异常信息把值带进终端。"""
    result = str(text)
    for secret in credentials.known_secrets():
        if len(secret) >= 4:
            result = result.replace(secret, "***")
    return result


def _display_width(text: str) -> int:
    """终端显示宽度：中日韩字符占两列，否则中英混排的表格会歪。"""
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _print_table(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    widths = [max(_display_width(row[index]) for row in (header, *rows)) for index in range(len(header))]
    print("  ".join(_pad(cell, widths[index]) for index, cell in enumerate(header)))
    print("  ".join("-" * widths[index] for index in range(len(header))))
    for row in rows:
        print("  ".join(_pad(cell, widths[index]) for index, cell in enumerate(row)))


def _action_label(action: str) -> str:
    if not action:
        return "-"
    return " + ".join(_ACTION_LABELS.get(part, part) for part in action.split("+"))


def _interactive() -> bool:
    """是否可以在终端里提问；管道/CI 里既不能问也不能回显明文。"""
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):  # pragma: no cover —— 被替换掉的 stdin/stdout
        return False


def _confirm(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        print()
        return False
    except KeyboardInterrupt:
        print()
        raise


def _mask(value: str) -> str:
    """前 4 后 4，太短则全掩码——短密钥露出 8 个字符等于没遮。"""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * (len(value) - 8)}{value[-4:]}"


def _validated_name(raw: str) -> str | None:
    try:
        return credentials.validate_name(raw)
    except credentials.CredentialInvalid as exc:
        _error(str(exc))
        return None


# --------------------------------------------------------------------------- #
# 配置读取（list/check 只读公开字段，绝不打印密钥）
# --------------------------------------------------------------------------- #
def _load_models(path: str | None) -> tuple[dict[str, dict], str]:
    """读模型配置；读不到时返回空表与一句说明（list 仍可只列 Keyring 索引）。"""
    try:
        return model_config.load_models(path), ""
    except model_config.ModelConfigError as exc:
        return {}, str(exc)


def _legacy_models(models: dict[str, dict]) -> list[str]:
    """仍在使用明文 ``api_key`` 的模型名（只看键在不在，不碰值）。"""
    found: list[str] = []
    for model_key, cfg in (models or {}).items():
        if not isinstance(cfg, dict):
            continue
        batch = cfg.get("batch")
        if "api_key" in cfg or (isinstance(batch, dict) and "api_key" in batch):
            found.append(model_key)
    return found


def _note_legacy(models: dict[str, dict]) -> None:
    names = _legacy_models(models)
    if not names:
        return
    shown = "、".join(names[:5]) + ("…" if len(names) > 5 else "")
    _warn(
        f"配置里有 {len(names)} 个模型仍使用明文 api_key（{shown}），它们不会出现在凭据表里；"
        "建议运行 `python credentials_manage migrate --apply` 迁移到 Keyring"
    )


# --------------------------------------------------------------------------- #
# argparse
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    from credentials_manage import cli as _cli

    parser = argparse.ArgumentParser(
        prog="python credentials_manage",
        description="管理 LLM 凭据（环境变量优先，其次系统凭据管理器）与模型配置迁移",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python credentials_manage list\n"
            "  python credentials_manage set deepseek_main\n"
            "  python credentials_manage check --all\n"
            "  python credentials_manage export --output D:/private/keys.json --yes\n"
            "  python credentials_manage import D:/private/keys.json --dry-run\n"
            "  python credentials_manage import D:/private/keys.json --yes\n"
            "  python credentials_manage migrate            # 预演\n"
            "  python credentials_manage migrate --apply    # 写入 Keyring 与 models.json\n"
            "\n"
            "环境变量优先于 Keyring：LOCATION_AUTO_ANNOTATION_LLM_KEY_<大写凭据名>"
            "（如 LOCATION_AUTO_ANNOTATION_LLM_KEY_DEEPSEEK_MAIN）。\n"
            "除 `show --reveal` 与 `export`（写入明确确认的文件）外，任何命令都不打印真实密钥。"
        ),
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="出错时打印 traceback（默认只打印一行中文提示）；可以放在子命令前后任意位置",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="<子命令>", title="子命令")

    list_parser = subparsers.add_parser(
        "list", help="列出配置引用到的凭据与 Keyring 索引里的凭据（不显示密钥）"
    )
    list_parser.add_argument(
        "--config", default=None, help="模型配置路径；默认 models.json，缺失时回退 api_keys.json"
    )
    list_parser.add_argument("--json", action="store_true", help="输出结构化 JSON，便于脚本处理")
    list_parser.set_defaults(handler=_cli._cmd_list)

    set_parser = subparsers.add_parser("set", help="保存一个凭据到系统凭据管理器")
    set_parser.add_argument("name", help="凭据名，如 deepseek_main（小写字母开头，[a-z0-9_]）")
    set_parser.add_argument(
        "--stdin", action="store_true", help="从标准输入读一行作为密钥（自动化用，不交互确认）"
    )
    set_parser.add_argument("--force", action="store_true", help="同名凭据已存在时不询问，直接覆盖")
    set_parser.set_defaults(handler=_cli._cmd_set)

    show_parser = subparsers.add_parser("show", help="查看单个凭据的来源、长度与掩码")
    show_parser.add_argument("name", help="凭据名")
    show_parser.add_argument(
        "--reveal", action="store_true", help="显示明文（需在交互终端手输 yes 确认）"
    )
    show_parser.add_argument(
        "--source",
        choices=("effective", "keyring"),
        default="effective",
        help="effective=运行时实际生效的值（环境变量优先）；keyring=只看 Keyring 里存的值",
    )
    show_parser.set_defaults(handler=_cli._cmd_show)

    delete_parser = subparsers.add_parser("delete", help="删除 Keyring 里的凭据")
    delete_parser.add_argument("name", help="凭据名")
    delete_parser.add_argument("--yes", action="store_true", help="不询问，直接删除")
    delete_parser.set_defaults(handler=_cli._cmd_delete)

    export_parser = subparsers.add_parser(
        "export", help="把配置引用的 API 密钥（名称与明文值）导出为 JSON 文件"
    )
    export_parser.add_argument(
        "--output", required=True, metavar="PATH", help="输出文件路径；已存在时拒绝覆盖"
    )
    export_parser.add_argument(
        "--config", default=None, help="模型配置路径；默认 models.json，缺失时回退 api_keys.json"
    )
    export_parser.add_argument(
        "--source",
        choices=("effective", "keyring"),
        default="effective",
        help="effective=运行时实际生效值（环境变量优先，默认）；keyring=只取 Keyring 中保存的值",
    )
    export_parser.add_argument(
        "--yes", action="store_true", help="不询问，直接写出明文文件（非交互环境必填）"
    )
    export_parser.set_defaults(handler=_cli._cmd_export)

    import_parser = subparsers.add_parser(
        "import", help="从 export 生成的 JSON 批量导入 API 密钥到系统 Keyring"
    )
    import_parser.add_argument("file", metavar="PATH", help="要导入的 JSON 文件")
    import_parser.add_argument(
        "--dry-run", action="store_true", help="只校验并展示计划，不写入任何凭据"
    )
    import_parser.add_argument(
        "--force", action="store_true", help="允许覆盖 Keyring 里同名不同值的凭据"
    )
    import_parser.add_argument(
        "--yes", action="store_true", help="不询问，直接写入（非交互环境必填）"
    )
    import_parser.set_defaults(handler=_cli._cmd_import)

    check_parser = subparsers.add_parser("check", help="检查凭据是否可用，缺失时返回 1")
    check_parser.add_argument("names", nargs="*", help="要检查的凭据名，可给多个")
    check_parser.add_argument("--all", action="store_true", help="检查配置引用到的全部凭据")
    check_parser.add_argument("--model", default=None, help="检查某个模型配置用到的凭据")
    check_parser.add_argument(
        "--batch", action="store_true", help="配合 --model：检查批处理凭据（batch.credential）"
    )
    check_parser.add_argument(
        "--config", default=None, help="模型配置路径；默认 models.json，缺失时回退 api_keys.json"
    )
    check_parser.set_defaults(handler=_cli._cmd_check)

    backend_parser = subparsers.add_parser("backend", help="显示系统凭据后端信息，不可用时返回 3")
    backend_parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    backend_parser.set_defaults(handler=_cli._cmd_backend)

    migrate_parser = subparsers.add_parser(
        "migrate",
        help="把旧的明文 api_keys.json 迁移成 Keyring + models.json（默认只预演）",
    )
    migrate_parser.add_argument(
        "--from",
        dest="sources",
        action="append",
        default=None,
        metavar="PATH",
        help="待合并的旧配置，可重复；第一个为主源，后续源里的同名模型不覆盖主源。"
        "默认 model_config/api_keys.json 与 model_config/api_keys-old.json（取存在的）",
    )
    migrate_parser.add_argument(
        "--output",
        default=None,
        help=f"输出配置路径，默认 {model_config.DEFAULT_MODEL_CONFIG_PATH}",
    )
    migrate_parser.add_argument(
        "--map",
        default=None,
        metavar="PATH",
        help='JSON 文件：{"provider 名或旧配置名": "凭据名"}，用来指定凭据名而不按 provider 推导',
    )
    migrate_parser.add_argument(
        "--apply", action="store_true", help="真正写入 Keyring 与配置文件；不加时只预演"
    )
    migrate_parser.add_argument(
        "--overwrite",
        action="store_true",
        help="覆盖 Keyring 里已有同名不同值的凭据，并允许替换已存在的输出配置文件"
        "（默认遇到这两种情况都拒绝写入）",
    )
    migrate_parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="跳过缺失密钥或被拒绝的模型，只写出其余模型（生成的配置将不含这些模型；"
        "默认只要有不完整的条目就拒绝写文件）",
    )
    migrate_parser.add_argument(
        "--config-only",
        action="store_true",
        help="只写配置文件，不写 Keyring（后端不可用时的降级路径；会列出需要设置的环境变量）",
    )
    migrate_parser.set_defaults(handler=_cli._cmd_migrate)

    return parser
