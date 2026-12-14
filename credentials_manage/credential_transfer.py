# encoding: utf8

"""API 密钥的批量导出与导入（业务逻辑，不直接处理命令行交互）。

导出
----
只导出**当前模型配置引用到的凭据**（主凭据与 ``batch.credential``），按名称
去重排序。默认取运行时实际生效的值（环境变量优先，其次 Keyring）；也可指定
``source="keyring"`` 只看 Keyring 里保存的值。导出内容含明文密钥，文件的安全
写入由 :mod:`credentials_manage.credential_file` 负责。

导入
----
只写入系统 Keyring，不修改 ``model_config/models.json``、环境变量或 shell 配置。
先完整校验并预读当前值，生成「新增 / 覆盖 / 跳过」计划；默认遇到同名不同值
整批拒绝，``force=True`` 才允许覆盖。实际写入由
:func:`credentials_manage.credentials.apply_credentials` 完成，失败时会回滚。

本模块的异常信息只含凭据名、路径与修复建议，**永远不含密钥值**。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import credentials, model_config


class TransferError(ValueError):
    """导入导出的业务错误（消息不含密钥）。"""


@dataclass
class ExportPlan:
    """导出计划：entries 为 (name, value, source) 三元组。"""

    entries: list[tuple[str, str, str]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    backend_error: str = ""
    referenced: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.missing

    def names(self) -> list[str]:
        return [name for name, _value, _source in self.entries]


@dataclass
class ImportItem:
    """一条导入计划；``action`` 为 ``add`` / ``update`` / ``skip``。"""

    name: str
    value: str
    source: str
    action: str
    current: str | None = None
    """计划阶段看到的实际生效值（新命名空间优先，其次旧命名空间）。"""
    env_shadowed: bool = False


@dataclass
class ImportPlan:
    items: list[ImportItem] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    env_shadowed: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.conflicts

    def changes(self) -> dict[str, str]:
        return {
            item.name: item.value
            for item in self.items
            if item.action in ("add", "update")
        }

    def skipped(self) -> list[str]:
        return [item.name for item in self.items if item.action == "skip"]


def plan_export(config_path: str | None = None, *, source: str = "effective") -> ExportPlan:
    """收集当前配置引用的凭据值，供导出。

    Args:
        config_path: 模型配置路径；默认 ``models.json``，缺失时回退旧配置。
        source: ``effective``=运行时实际生效值（环境变量优先），
            ``keyring``=只取 Keyring 中保存的值。

    Raises:
        TransferError: 配置没有可用引用、配置本身非法或参数不合法。
        model_config.ModelConfigError: 配置文件缺失或格式错误。
        credentials.CredentialBackendError: 需要 Keyring 但后端不可用。
    """
    if source not in ("effective", "keyring"):
        raise TransferError(f"未知的导出来源 {source!r}；只支持 effective 或 keyring")

    models = model_config.load_models(config_path)
    actual_path = model_config.model_config_path(config_path)
    allow_plaintext = model_config.is_legacy_config_path(actual_path)
    for model_key, cfg in models.items():
        model_config.validate_model_entry(cfg, model_key, allow_plaintext=allow_plaintext)

    refs = credentials.config_references(models)
    if not refs:
        if any(
            isinstance(cfg, dict) and ("api_key" in cfg or isinstance(cfg.get("batch"), dict))
            for cfg in models.values()
        ):
            raise TransferError(
                "配置里没有 credential 引用；如果仍在使用明文 api_key，请先运行 "
                "`python credentials_manage migrate --apply` 迁移到 Keyring"
            )
        raise TransferError(
            "配置里没有 credential 引用，没有可导出的密钥；"
            "请在 model_config/models.json 里写 \"credential\": \"<凭据名>\""
        )

    plan = ExportPlan(referenced=sorted(refs))
    _collect_export(plan, source)
    return plan


def _collect_export(plan: ExportPlan, source: str) -> None:
    """读取当前值并填进导出计划（不加写锁：macOS 逐个读 Keyring 可能弹授权框）。"""
    backend_error = ""
    for name in plan.referenced:
        if source == "effective":
            env_value = credentials.read_env(name)
            if env_value is not None:
                try:
                    env_value = credentials.validate_secret(env_value, name=name)
                except credentials.CredentialInvalid as exc:
                    raise TransferError(
                        f"凭据 {name!r} 的值无法导出为可重新导入的备份：{exc}"
                    ) from exc
                plan.entries.append((name, env_value, "env"))
                continue
        try:
            stored = credentials.peek_stored(name)
        except credentials.CredentialBackendError as exc:
            backend_error = str(exc)
            stored = None
        if stored is not None:
            try:
                stored = credentials.validate_secret(stored, name=name)
            except credentials.CredentialInvalid as exc:
                raise TransferError(
                    f"凭据 {name!r} 的值无法导出为可重新导入的备份：{exc}"
                ) from exc
            plan.entries.append((name, stored, "keyring"))
        else:
            plan.missing.append(name)

    plan.backend_error = backend_error
    # 导出内容含明文；记进运行期已知密钥，供 --debug 与错误信息脱敏兜底。
    credentials.remember(*(value for _name, value, _source in plan.entries))


def plan_import(entries: list[dict], *, force: bool = False) -> ImportPlan:
    """校验导入条目并生成写入计划（只读，不写 Keyring）。

    默认遇到「同名不同值」记为冲突，由调用方整批拒绝；``force=True`` 时把冲突
    条目标为 ``update``。同名同值标记为 ``skip``，不重复写入。

    Raises:
        TransferError: 条目结构/名称/密钥值不合法。
        credentials.CredentialBackendError: 系统凭据后端不可用。
    """
    # 先登记文件里的值：即使校验/后端读取失败，--debug 与错误信息也能脱敏。
    credentials.remember(
        *(
            entry.get("value")
            for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("value"), str)
        )
    )
    return _plan_import_entries(entries, force=force)


def _plan_import_entries(entries: list[dict], *, force: bool) -> ImportPlan:
    plan = ImportPlan()
    seen: set[str] = set()
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise TransferError(f"第 {index} 个条目必须是对象，收到 {type(entry).__name__}")
        name = entry.get("name")
        value = entry.get("value")
        source = entry.get("source", "file")
        if not isinstance(source, str) or source not in ("env", "keyring", "file"):
            raise TransferError(
                f"第 {index} 个条目的 source 只能是 env、keyring 或 file"
            )
        try:
            name = credentials.validate_name(name)
            value = credentials.validate_secret(value, name=name)
        except credentials.CredentialInvalid as exc:
            raise TransferError(f"第 {index} 个条目不合法：{exc}") from exc
        if name in seen:
            raise TransferError(f"第 {index} 个条目的凭据名 {name!r} 重复")
        seen.add(name)

        current = credentials.peek_stored(name)
        if current == value:
            action = "skip"
        elif current is None:
            action = "add"
        elif force:
            action = "update"
        else:
            action = "conflict"
            plan.conflicts.append(name)

        env_shadowed = credentials.read_env(name) is not None
        if env_shadowed:
            plan.env_shadowed.append(name)
        plan.items.append(
            ImportItem(
                name=name,
                value=value,
                source=str(source),
                action=action,
                current=current,
                env_shadowed=env_shadowed,
            )
        )
    return plan


def apply_import(plan: ImportPlan) -> list[str]:
    """执行导入计划；返回实际写入的凭据名（跳过的条目不计）。"""
    if plan.conflicts:
        raise TransferError(
            "存在同名不同值的凭据，已拒绝导入；确认要覆盖请加 --force："
            + "、".join(plan.conflicts)
        )
    changes = plan.changes()
    expected = {item.name: item.current for item in plan.items}
    try:
        credentials.apply_credentials(changes, expected=expected)
    except credentials.CredentialConflict as exc:
        # CLI 把 TransferError 映射为「导入冲突/部分失败」退出码 4。
        raise TransferError(str(exc)) from exc
    return sorted(changes)
