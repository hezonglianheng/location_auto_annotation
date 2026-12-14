# encoding: utf8

"""``python credentials_manage``：查看 / 设置 / 导出导入 / 迁移 API 密钥的命令行入口。

与 extract / replace / annotate / evaluate 一样，既可 ``python credentials_manage``
也可 ``python -m credentials_manage``（见 ``__main__.py``，两种写法等价）。

为什么是轻量入口
----------------
``--help`` 只应打印用法：不探测系统凭据后端（macOS 上会弹钥匙串授权框）、不读
配置文件内容。因此本模块只导入标准库和包内的三个模块
（``credentials`` 本身延迟导入 keyring），具体动作都在参数解析成功后才发生。

输出约定
--------
- 表格、结果走 stdout；警告与错误走 stderr，方便 ``| grep`` 或重定向到日志。
- **任何命令都不打印真实密钥**，只有 ``show --reveal`` 与 ``export``（写入文件）
  在明确确认后例外。
- 退出码：0 成功 / 1 有缺失或校验失败 / 2 参数或配置错误 /
  3 凭据后端不可用 / 4 迁移/导入冲突或部分失败。
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
import traceback
import unicodedata
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from credentials_manage import (
    credential_file,
    credential_migrate,
    credential_transfer,
    credentials,
    model_config,
)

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
# list
# --------------------------------------------------------------------------- #
def _cmd_list(args) -> int:
    models, problem = _load_models(args.config)
    if problem:
        _warn(f"{problem}（只显示 Keyring 索引里的凭据）")
    refs = credentials.config_references(models) if models else {}
    names = sorted(set(refs) | set(credentials.stored_names()))
    rows = [credentials.status(name, models=tuple(refs.get(name, ()))) for name in names]
    _note_legacy(models)

    if args.json:
        print(json.dumps([row.as_dict() for row in rows], ensure_ascii=False, indent=2))
        return EXIT_OK

    if not rows:
        print("没有找到任何凭据：配置里没有 credential 引用，Keyring 索引也是空的。")
        print(
            "下一步：`python credentials_manage set <凭据名>` 保存一个密钥，"
            "或先运行 `python credentials_manage migrate --apply` 迁移旧配置"
        )
        return EXIT_OK

    table_rows: list[tuple[str, str, str, str]] = []
    configured = 0
    from_env = 0
    from_keyring = 0
    unavailable = False
    for row in rows:
        ok = row.source in ("env", "keyring")
        configured += 1 if ok else 0
        from_env += 1 if row.source == "env" else 0
        from_keyring += 1 if row.source == "keyring" else 0
        unavailable = unavailable or row.source == "unavailable"
        table_rows.append((
            row.name,
            "已配置" if ok else "未配置",
            _SOURCE_LABELS.get(row.source, row.source),
            str(len(row.models)),
        ))
    _print_table(("名称", "状态", "来源", "引用模型数"), table_rows)
    print(
        f"共 {len(rows)} 个凭据：已配置 {configured} 个（环境变量 {from_env} / Keyring {from_keyring}），"
        f"未配置 {len(rows) - configured} 个"
    )
    if unavailable:
        info = credentials.backend_info()
        _warn(f"系统凭据后端不可用：{info.error or '未知原因'}。{info.hint}")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# set
# --------------------------------------------------------------------------- #
def _read_secret(name: str) -> str | None:
    """交互式输入两次；两次不一致允许重来一次，避免一个手抖就写坏凭据。"""
    try:
        first = getpass.getpass(f"请输入凭据 {name} 的密钥（不回显）：")
        if not first:
            _error("密钥为空，未做任何修改")
            return None
        second = getpass.getpass("再输入一次确认：")
        if second != first:
            _warn("两次输入不一致，请重新输入一次")
            first = getpass.getpass(f"请重新输入凭据 {name} 的密钥（不回显）：")
            second = getpass.getpass("再输入一次确认：")
            if second != first:
                _error("两次输入仍不一致，已取消")
                return None
    except EOFError:
        print()
        _error("没有读到密钥（非交互环境请改用 --stdin）")
        return None
    except KeyboardInterrupt:
        print()
        raise
    return first


def _cmd_set(args) -> int:
    name = _validated_name(args.name)
    if name is None:
        return EXIT_USAGE
    info = credentials.backend_info()
    if not info.available:
        _error(f"系统凭据后端不可用，无法保存密钥：{info.error or '未知原因'}")
        print(f"提示：{info.hint}；也可以用环境变量 {credentials.env_name(name)} 提供", file=sys.stderr)
        return EXIT_BACKEND

    if credentials.read_stored(name) is not None and not args.force:
        if not _interactive():
            _error(f"凭据 {name!r} 已存在；非交互环境请加 --force 才会覆盖")
            return EXIT_USAGE
        if not _confirm(f"凭据 {name!r} 已存在，覆盖它吗？输入 yes 确认："):
            print("已取消，未做任何修改。")
            return EXIT_OK

    if args.stdin:
        line = sys.stdin.readline()
        value = line.strip()
        if not value:
            _error("从标准输入读到的密钥为空，未做任何修改")
            return EXIT_USAGE
    else:
        value = _read_secret(name)
        if value is None:
            return EXIT_USAGE

    credentials.set_credential(name, value)
    print(f"已把凭据 {name!r} 保存到系统凭据管理器。")
    print(f"注意：环境变量 {credentials.env_name(name)} 的优先级更高，设置后会覆盖这里的值")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# show
# --------------------------------------------------------------------------- #
def _cmd_show(args) -> int:
    name = _validated_name(args.name)
    if name is None:
        return EXIT_USAGE

    if args.source == "keyring":
        value = credentials.read_stored(name)
        if value is None:
            print(f"Keyring 里没有凭据 {name!r}。")
            if credentials.read_env(name) is not None:
                print(
                    f"但环境变量 {credentials.env_name(name)} 存在，运行时实际用的是它；"
                    "去掉 --source keyring 就能看到它的状态"
                )
            return EXIT_MISSING
        source = "keyring"
    else:
        try:
            value = credentials.resolve(name)
        except credentials.CredentialMissing as exc:
            _error(str(exc))
            return EXIT_MISSING
        source = "env" if credentials.read_env(name) is not None else "keyring"

    credentials.remember(value)
    print(f"名称：{name}")
    print(f"来源：{source}")
    print(f"长度：{len(value)}")
    print(f"掩码：{_mask(value)}")
    if args.source == "keyring" and credentials.read_env(name) is not None:
        print(
            f"说明：环境变量 {credentials.env_name(name)} 也会被设置，运行时它优先；"
            "这里显示的是 Keyring 里的值"
        )
    if not args.reveal:
        return EXIT_OK

    if not _interactive():
        _error("非交互环境下拒绝显示明文密钥（避免被脚本或日志静默捕获）")
        return EXIT_USAGE
    if not _confirm("将把明文密钥打印到终端，输入 yes 确认："):
        print("已取消。")
        return EXIT_USAGE
    print(f"值：{value}")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# delete
# --------------------------------------------------------------------------- #
def _cmd_delete(args) -> int:
    name = _validated_name(args.name)
    if name is None:
        return EXIT_USAGE

    models, _problem = _load_models(None)
    references = credentials.config_references(models).get(name, ())
    env_value = credentials.read_env(name)
    stored = credentials.read_stored(name)

    if references:
        print(f"警告：凭据 {name!r} 被以下模型引用：{'、'.join(references)}")
    if env_value is not None:
        print(
            f"注意：环境变量 {credentials.env_name(name)} 仍然存在；它删不掉，"
            "删除 Keyring 条目后运行时会继续用它"
        )
    if stored is None:
        # 密钥值已经不在了，但索引里可能还留着名字（手工删过 Keyring 条目、
        # 或者迁移到一半）。这里顺手清掉，避免 list 一直显示一个已不存在的名字。
        removed = credentials.delete_credential(name)
        print(f"Keyring 里没有凭据 {name!r}，无需删除。" if not removed else f"已清理凭据 {name!r} 的残留索引。")
        return EXIT_OK

    if not args.yes:
        if not _interactive():
            _error(f"非交互环境删除凭据 {name!r} 需要显式加 --yes")
            return EXIT_USAGE
        if not _confirm(f"确认从系统凭据管理器删除 {name!r}？输入 yes 确认："):
            print("已取消，未做任何修改。")
            return EXIT_OK

    removed = credentials.delete_credential(name)
    print(f"已从 Keyring 删除凭据 {name!r}。" if removed else f"Keyring 里没有凭据 {name!r}。")
    if references:
        print(f"提醒：{'、'.join(references)} 现在会缺少凭据，记得补上或改写 credential")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# export / import
# --------------------------------------------------------------------------- #
def _cmd_export(args) -> int:
    try:
        plan = credential_transfer.plan_export(args.config, source=args.source)
    except credential_transfer.TransferError as exc:
        _error(str(exc))
        return EXIT_MISSING

    if plan.missing:
        _error(f"以下凭据未配置，整批拒绝导出：{'、'.join(plan.missing)}")
        if plan.backend_error:
            _error(plan.backend_error)
        return EXIT_BACKEND if plan.backend_error else EXIT_MISSING
    if not plan.entries:
        _error("没有可导出的凭据")
        return EXIT_MISSING

    output = Path(args.output).expanduser()
    _warn(
        "导出文件将包含全部明文密钥；请保存到仓库外或加密卷，"
        "不要提交、同步或分享，使用完及时删除"
    )
    _print_table(
        ("名称", "来源"),
        [(name, _SOURCE_LABELS.get(source, source)) for name, _value, source in plan.entries],
    )
    print(f"共 {len(plan.entries)} 条凭据，目标文件：{output}")

    if not args.yes:
        if not _interactive():
            _error("非交互环境写出明文密钥文件需要显式加 --yes")
            return EXIT_USAGE
        if not _confirm(f"确认把 {len(plan.entries)} 条明文密钥写入 {output}？输入 yes 确认："):
            print("已取消，未写任何文件。")
            return EXIT_OK

    try:
        target = credential_file.write_export(output, plan.entries)
    except credential_file.CredentialFileError as exc:
        _error(str(exc))
        return EXIT_USAGE
    print(f"已导出 {len(plan.entries)} 条凭据到：{target}")
    print("安全提示：文件是明文，请妥善保管；导入后可考虑删除该文件。")
    return EXIT_OK


def _cmd_import(args) -> int:
    source = Path(args.file).expanduser()
    try:
        entries = credential_file.read_export(source)
    except credential_file.CredentialFileError as exc:
        _error(str(exc))
        return EXIT_USAGE

    try:
        plan = credential_transfer.plan_import(entries, force=args.force)
    except credential_transfer.TransferError as exc:
        _error(str(exc))
        return EXIT_USAGE

    _print_table(
        ("名称", "动作", "来源"),
        [
            (item.name, _IMPORT_ACTION_LABELS.get(item.action, item.action), item.source)
            for item in plan.items
        ],
    )
    if plan.env_shadowed:
        _warn(
            "以下凭据同时存在环境变量，环境变量优先级更高；导入到 Keyring 的值"
            f"不会立即生效：{'、'.join(plan.env_shadowed)}"
        )
    if plan.conflicts:
        _error(f"以下凭据已存在且值不同，整批拒绝导入：{'、'.join(plan.conflicts)}")
        print("确认覆盖请加 --force；本次没有写入任何凭据。", file=sys.stderr)
        return EXIT_MIGRATION

    changes = plan.changes()
    if args.dry_run:
        print(
            f"预演结束：没有写入任何凭据（新增 "
            f"{sum(item.action == 'add' for item in plan.items)}，覆盖 "
            f"{sum(item.action == 'update' for item in plan.items)}，跳过 "
            f"{len(plan.skipped())}）。"
        )
        return EXIT_OK
    if not changes:
        # 即使全部跳过也要复检：确认期间同名值可能被删/改，计划就过期了。
        try:
            credential_transfer.apply_import(plan)
        except credential_transfer.TransferError as exc:
            _error(str(exc))
            return EXIT_MIGRATION
        print("所有凭据都已存在且值相同，无需写入。")
        return EXIT_OK

    if not args.yes:
        if not _interactive():
            _error("非交互环境导入凭据需要显式加 --yes")
            return EXIT_USAGE
        if not _confirm(f"确认把 {len(changes)} 条凭据写入系统凭据管理器？输入 yes 确认："):
            print("已取消，未做任何修改。")
            return EXIT_OK

    try:
        written = credential_transfer.apply_import(plan)
    except credential_transfer.TransferError as exc:
        _error(str(exc))
        return EXIT_MIGRATION
    print(f"已导入 {len(written)} 条凭据到系统凭据管理器：{'、'.join(written)}")
    if plan.skipped():
        print(f"跳过（同名同值）：{'、'.join(plan.skipped())}")
    if plan.env_shadowed:
        print(
            "提醒：上述凭据的环境变量仍然存在，运行时仍以环境变量为准；"
            "如需使用刚导入的值，请删除对应环境变量"
        )
    return EXIT_OK


# --------------------------------------------------------------------------- #
# check
# --------------------------------------------------------------------------- #
def _check_hint(row: credentials.CredentialStatus) -> str:
    env = credentials.env_name(row.name)
    if row.source == "unavailable":
        return f"凭据后端不可用；请设置环境变量 {env}"
    return f"运行 `python credentials_manage set {row.name}`，或设置环境变量 {env}"


def _cmd_check(args) -> int:
    models, problem = _load_models(args.config)
    names: list[str] = []
    anonymous_model = False
    for raw in args.names:
        name = _validated_name(raw)
        if name is None:
            return EXIT_USAGE
        names.append(name)

    if args.model:
        if problem:
            _error(problem)
            return EXIT_USAGE
        if args.model not in models:
            available = "、".join(sorted(models)) or "（空）"
            _error(f"配置里没有模型 {args.model!r}；现有配置：{available}")
            return EXIT_USAGE
        cfg = models[args.model]
        try:
            model_config.validate_model_entry(cfg, args.model)
        except model_config.ModelConfigError as exc:
            _error(f"模型 {args.model!r} 的配置不合法：{exc}")
            return EXIT_USAGE
        ref = model_config.credential_ref(cfg, batch=args.batch)
        if isinstance(ref, str):
            names.append(ref)
        elif ref is None:
            if model_config.is_anonymous_target(cfg):
                anonymous_model = True
                print(f"[OK] 模型 {args.model!r} 声明为免认证端点（credential: null），不需要密钥")
            else:
                _error(
                    f"模型 {args.model!r} 写了 \"credential\": null，但 {cfg.get('base_url')!r} "
                    "不是本机端点；非本机端点必须写 credential"
                )
                return EXIT_USAGE
        else:
            if isinstance(cfg.get("api_key"), str) and cfg["api_key"].strip():
                _error(
                    f"模型 {args.model!r} 仍在使用明文 api_key；请运行 "
                    "`python credentials_manage migrate --apply` 迁移到 Keyring"
                )
            else:
                _error(
                    f"模型 {args.model!r} 既没有 credential 也没有 api_key；"
                    "请写 \"credential\": \"<凭据名>\"，本地免认证端点写 \"credential\": null"
                )
            return EXIT_USAGE

    if args.all:
        if problem:
            _error(problem)
            return EXIT_USAGE
        # 引用收集只能看到 credential 字段，看不到「字段写错」的模型（缺 base_url、
        # credential 类型不对等）。逐个校验后再收集，非法配置必须报错而不是当作
        # 「没有引用」静默通过。
        for model_key, cfg in models.items():
            try:
                model_config.validate_model_entry(cfg, model_key)
            except model_config.ModelConfigError as exc:
                _error(f"模型 {model_key!r} 的配置不合法：{exc}")
                return EXIT_USAGE
            for batch, where in ((False, "credential"), (True, "batch.credential")):
                ref = model_config.credential_ref(cfg, batch=batch)
                if ref is None and not model_config.is_anonymous_target(cfg):
                    _error(
                        f"模型 {model_key!r} 的 {where} 写成了 null，但 {cfg.get('base_url')!r} "
                        "不是本机端点；非本机端点必须写 credential"
                    )
                    return EXIT_USAGE
        refs = credentials.config_references(models)
        names.extend(sorted(refs))
        _note_legacy(models)

    if not names:
        if anonymous_model:
            return EXIT_OK  # --model 指向免认证端点：没有要查的凭据，也没缺东西
        if args.all:
            exempt = bool(models) and all(
                isinstance(cfg, dict)
                and model_config.credential_ref(cfg) is None
                and model_config.is_anonymous_target(cfg)
                for cfg in models.values()
            )
            if exempt:
                print("配置里的模型都是免认证端点（credential: null），没有需要检查的凭据")
                return EXIT_OK
            _error(
                "配置里没有任何 credential 引用；如果模型还在用明文 api_key，"
                "请先运行 `python credentials_manage migrate --apply` 迁移"
            )
            return EXIT_MISSING
        _error("没有指定要检查的凭据；请给出名字，或用 --all（配置引用到的全部）")
        return EXIT_USAGE

    refs = credentials.config_references(models) if models else {}
    unique: list[str] = []
    for name in names:
        if name not in unique:
            unique.append(name)

    missing: list[str] = []
    for name in unique:
        if credentials.read_env(name) is not None:
            # 环境变量已经给出有效密钥：不必再查 status()（它会探测 Keyring，
            # macOS 上可能弹授权框，后端不可用时还会把「env 已配置」误报成失败）。
            print(f"[OK] {name}（来源：env，环境变量）")
            continue
        row = credentials.status(name, models=tuple(refs.get(name, ())))
        if row.source in ("env", "keyring"):
            where = "环境变量" if row.source == "env" else "Keyring"
            print(f"[OK] {name}（来源：{row.source}，{where}）")
        else:
            missing.append(name)
            print(f"[缺失] {name}（未配置）")
            print(f"   修复：{_check_hint(row)}")

    print(f"共检查 {len(unique)} 个凭据：正常 {len(unique) - len(missing)} 个，缺失 {len(missing)} 个")
    return EXIT_MISSING if missing else EXIT_OK


# --------------------------------------------------------------------------- #
# backend
# --------------------------------------------------------------------------- #
def _cmd_backend(args) -> int:
    info = credentials.backend_info()
    if args.json:
        print(json.dumps(info.as_dict(), ensure_ascii=False, indent=2))
        return EXIT_OK if info.available else EXIT_BACKEND
    print(f"平台：{info.platform}")
    print(f"后端：{info.backend or '（无）'}")
    print(f"模块：{info.module or '（无）'}")
    print(f"可用：{'是' if info.available else '否'}")
    if info.error:
        print(f"原因：{info.error}")
    print(f"建议：{info.hint}")
    if not info.available:
        print("提示：后端不可用时可改用环境变量 LOCATION_AUTO_ANNOTATION_LLM_KEY_<大写凭据名>，或先 migrate --config-only 只写出配置")
    return EXIT_OK if info.available else EXIT_BACKEND


# --------------------------------------------------------------------------- #
# migrate
# --------------------------------------------------------------------------- #
def _load_mapping(path: str | None) -> dict[str, str] | None:
    if not path:
        return None
    target = Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise credential_migrate.MigrationInputError(f"读取 --map 文件 {target} 失败：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise credential_migrate.MigrationInputError(f"--map 文件 {target} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in data.items()
    ):
        raise credential_migrate.MigrationInputError(
            f"--map 文件 {target} 必须是 {{\"provider 名或旧配置名\": \"凭据名\"}} 形式的对象"
        )
    return data


def _print_plan(
    report: credential_migrate.MigrationReport,
    *,
    output: Path,
    config_only: bool,
    allow_partial: bool = False,
) -> None:
    print(f"旧的明文配置：{'、'.join(report.sources)}")
    rows = [
        (
            entry.model_key,
            _action_label(entry.action),
            entry.credential if isinstance(entry.credential, str) else "null（免认证）",
            entry.batch_credential
            if isinstance(entry.batch_credential, str)
            else ("-" if entry.batch_credential is model_config.UNSET else "null（免认证）"),
        )
        for entry in report.entries
    ]
    if rows:
        _print_table(("模型", "动作", "凭据", "批处理凭据"), rows)
    else:
        print("没有可迁移的模型条目。")

    for conflict in report.conflicts:
        print(f"冲突：{conflict}")
    for warning in report.warnings:
        _warn(warning)

    shared = {name: users for name, users in report.shared.items() if len(users) > 1}
    for name, users in sorted(shared.items()):
        print(f"共用：凭据 {name!r} 由 {'、'.join(users)} 共用")

    incomplete = report.incomplete_models()
    if incomplete:
        if allow_partial:
            print(f"无法完整迁移（不会写入新配置）：{'、'.join(incomplete)}")
        else:
            print(
                f"无法完整迁移：{'、'.join(incomplete)}"
                "（默认不写配置；加 --allow-partial 只会写出其余模型，这些模型不会出现在新配置里）"
            )

    attention = report.needs_attention()
    summary = (
        f"计划：{len(report.entries)} 个模型条目 -> {len(report.credential_names)} 个凭据名"
        f"（其中 {len(shared)} 个被多个模型共用）"
    )
    print(summary)
    if attention:
        print(f"需要人工补密钥：{'、'.join(attention)}")

    if config_only:
        print("--config-only：只写出配置，不写 Keyring；请后续设置以下环境变量：")
        for name in report.credential_names:
            print(f"  {credentials.env_name(name)}")
    print(
        f"目标配置：{output}"
        f"{'（已存在；写配置需同时加 --overwrite）' if output.exists() else ''}"
    )


def _print_apply_result(
    report: credential_migrate.MigrationReport, *, output: Path, already_warned: int = 0
) -> None:
    # 预演阶段打印过的 warning 不再重复（apply 只补它自己新产生的那些）。
    for warning in report.warnings[already_warned:]:
        _warn(warning)
    if report.written:
        print(f"已写入 Keyring：{'、'.join(report.written)}")
    if report.applied:
        print(f"已写出配置：{output}")
        if report.omitted:
            print(f"已省略（未写入配置）：{'、'.join(report.omitted)}")
        print(f"后续检查：python credentials_manage check --all --config \"{output}\"")
    else:
        print("配置没有写出；修正上面的问题后重试（Keyring 里已写入的条目可以直接复用）")


def _cmd_migrate(args) -> int:
    sources = [Path(item) for item in args.sources] if args.sources else []
    output = Path(args.output) if args.output else model_config.DEFAULT_MODEL_CONFIG_PATH
    mapping = _load_mapping(args.map)

    new_config, report, secrets = credential_migrate.plan_migration(sources, mapping=mapping)
    try:
        _print_plan(
            report,
            output=output,
            config_only=args.config_only,
            allow_partial=args.allow_partial,
        )
        if not args.apply:
            print("预演结束：没有写入任何内容。确认无误后加 --apply 执行。")
            return EXIT_MIGRATION if report.conflicts else EXIT_OK
        warned_before_apply = len(report.warnings)

        if args.config_only:
            report = credential_migrate.apply_migration(
                new_config,
                {},
                report,
                output=output,
                overwrite=args.overwrite,
                allow_partial=args.allow_partial,
            )
        else:
            info = credentials.backend_info()
            if not info.available:
                _error(f"系统凭据后端不可用，无法写入 Keyring：{info.error or '未知原因'}")
                print(
                    f"提示：{info.hint}\n"
                    "也可以用 `migrate --config-only` 只写出 models.json，再把密钥放进环境变量",
                    file=sys.stderr,
                )
                return EXIT_BACKEND
            report = credential_migrate.apply_migration(
                new_config,
                secrets,
                report,
                output=output,
                overwrite=args.overwrite,
                allow_partial=args.allow_partial,
            )

        _print_apply_result(report, output=output, already_warned=warned_before_apply)
        return EXIT_OK if report.ok and not report.conflicts else EXIT_MIGRATION
    finally:
        # 真实密钥只在 apply 期间需要；退出前主动丢掉引用，减少被日志/异常带出的机会。
        secrets.clear()


# --------------------------------------------------------------------------- #
# argparse
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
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
    list_parser.set_defaults(handler=_cmd_list)

    set_parser = subparsers.add_parser("set", help="保存一个凭据到系统凭据管理器")
    set_parser.add_argument("name", help="凭据名，如 deepseek_main（小写字母开头，[a-z0-9_]）")
    set_parser.add_argument(
        "--stdin", action="store_true", help="从标准输入读一行作为密钥（自动化用，不交互确认）"
    )
    set_parser.add_argument("--force", action="store_true", help="同名凭据已存在时不询问，直接覆盖")
    set_parser.set_defaults(handler=_cmd_set)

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
    show_parser.set_defaults(handler=_cmd_show)

    delete_parser = subparsers.add_parser("delete", help="删除 Keyring 里的凭据")
    delete_parser.add_argument("name", help="凭据名")
    delete_parser.add_argument("--yes", action="store_true", help="不询问，直接删除")
    delete_parser.set_defaults(handler=_cmd_delete)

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
    export_parser.set_defaults(handler=_cmd_export)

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
    import_parser.set_defaults(handler=_cmd_import)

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
    check_parser.set_defaults(handler=_cmd_check)

    backend_parser = subparsers.add_parser("backend", help="显示系统凭据后端信息，不可用时返回 3")
    backend_parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    backend_parser.set_defaults(handler=_cmd_backend)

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
    migrate_parser.set_defaults(handler=_cmd_migrate)

    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行入口：返回退出码而不是抛异常（``raise SystemExit(main())``）。"""
    raw = list(sys.argv[1:] if argv is None else argv)
    debug = "--debug" in raw
    if debug:
        # 让 --debug 能放在任意位置：argparse 的子命令不接受父级选项，先剥掉。
        raw = [item for item in raw if item != "--debug"]
    parser = build_parser()
    try:
        args = parser.parse_args(raw)
    except SystemExit as exc:  # --help / 参数错误：argparse 已经打印过信息
        return int(exc.code or 0)
    args.debug = debug
    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_USAGE

    try:
        return int(args.handler(args))
    except credentials.CredentialMissing as exc:
        _error(str(exc))
        return EXIT_MISSING
    except credentials.CredentialRollbackError as exc:
        _error(str(exc))
        return EXIT_MIGRATION
    except credentials.CredentialBackendError as exc:
        _error(str(exc))
        return EXIT_BACKEND
    except credentials.CredentialInvalid as exc:
        _error(str(exc))
        return EXIT_USAGE
    except credentials.CredentialError as exc:
        _error(str(exc))
        return EXIT_USAGE
    except model_config.ModelConfigError as exc:
        _error(str(exc))
        return EXIT_USAGE
    except credential_migrate.MigrationInputError as exc:
        _error(str(exc))
        return EXIT_USAGE
    except credential_migrate.MigrationError as exc:
        _error(str(exc))
        return EXIT_MIGRATION
    except FileNotFoundError as exc:
        _error(str(exc))
        return EXIT_USAGE
    except KeyboardInterrupt:
        print()
        _error("已中断")
        return EXIT_INTERRUPTED
    except Exception as exc:  # noqa: BLE001 —— 命令行里宁可一行提示，也不要整段 traceback
        if debug:
            print(_redact(traceback.format_exc()), file=sys.stderr, end="")
        else:
            _error(f"未预期的错误：{type(exc).__name__}: {exc}（加 --debug 查看 traceback）")
        return EXIT_MIGRATION


if __name__ == "__main__":
    raise SystemExit(main())
