# encoding: utf8

"""把旧的明文模型配置迁移成「Keyring 存密钥 + models.json 存 credential 引用」。

为什么单独一个模块
------------------
迁移是**一次性、覆盖用户已有配置**的操作：它要读明文密钥、写系统凭据库、再替换
配置文件。把「怎么算」和「怎么问」分开，``credentials_manage`` 命令就只剩交互，而
所有「会不会写坏东西」的判断都集中在 :func:`plan_migration` /
:func:`apply_migration` 里，可以用假的后端单独测试，不需要真的碰凭据管理器。

三道防线
--------
1. **报告里只有名字、计数与状态**。真实密钥只在 ``plan_migration`` 返回的
   ``secrets`` 字典里短暂存在（调用方写完 Keyring 后应立刻丢弃），并且始终用
   「值」做内存去重——同一个值只写一次 Keyring，也只会有一个名字。
   因此本模块的 report / 异常信息可以直接打印，不会把密钥带进终端日志。
2. **失败就不落配置**。``apply_migration`` 先逐条回读校验，全部成功后才用
   「临时文件 + os.replace」原子替换配置文件；任何一步失败都保持旧配置原样，
   最多是多写了几条 Keyring 条目（可重放、可删除）。Keyring 里同名不同值时也
   算失败：否则新配置会立刻用上另一个账户的密钥。
3. **不发布残缺配置**。``models.json`` 的优先级高于旧的 ``api_keys.json``，少写
   一个模型就等于让它失效；只要还有被跳过或缺少密钥的条目，默认就不写文件，
   必须显式 ``allow_partial`` 才会生成一份不含这些模型的部分配置。

动作（``EntryPlan.action``）
--------------------------
``migrate``            旧 ``api_key`` 迁移成 Keyring 条目
``reuse``              这个值本次已经出现过，与前面的条目共用同一凭据名
``batch``              批处理有独立密钥，名字为 ``<主凭据名>_batch``
``batch-reuse``        批处理密钥与其他条目共用凭据
``anonymous``          本机端点，写出 ``"credential": null``，不写 Keyring
``needs-secret``       空值或占位符，已命名但没有真实密钥，需要人工补
``batch-needs-secret`` 同上，发生在 ``batch.api_key`` 上
``unchanged``          条目已经用 ``credential``（半迁移过的文件），原样保留
``skipped``            条目无法迁移（认证字段冲突、字段非法等），不写进新配置
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import credentials, model_config

DEFAULT_SOURCES = (
    model_config.MODEL_CONFIG_DIR / model_config.LEGACY_CONFIG_NAME,
    model_config.MODEL_CONFIG_DIR / "api_keys-old.json",
)
"""默认要合并的旧配置：主配置 + 更早的一份备份（不存在的会被跳过）。

``api_keys-old.json`` 里往往有已经删掉的模型，合并进来是为了不丢历史配置；
同名条目仍以主配置为准（见 :attr:`MigrationReport.conflicts`）。
"""

BATCH_SUFFIX = "_batch"
"""批处理独立凭据的后缀：``deepseek`` -> ``deepseek_batch``"""

_PLACEHOLDER_WORDS = ("REPLACE", "YOUR_", "CHANGE_ME", "CHANGEME", "PLACEHOLDER", "TODO", "EXAMPLE")
"""占位符里常见的词。出现在密钥里说明它还没被替换成真值。"""

_SENSITIVE_KEYS = frozenset({
    "api_key", "apikey", "api_secret", "secret", "secret_key", "client_secret",
    "token", "auth_token", "access_token", "api_token", "refresh_token",
    "password", "passwd", "authorization", "private_key",
})
"""迁移后仍然出现这些键，说明旧配置里还藏着第二份密钥，不能原样写进 models.json。"""


class MigrationError(RuntimeError):
    """迁移相关错误的基类。信息里只含配置名、凭据名与修复建议，不含密钥。"""


class MigrationInputError(MigrationError, ValueError):
    """输入本身有问题（源文件缺失/不是 JSON、--map 不合法、凭据名非法）。"""


@dataclass
class EntryPlan:
    """一个模型条目的迁移计划（**只有名字**）。"""

    model_key: str
    credential: str | None = None
    """迁移后写进 ``credential`` 的凭据名；``None`` 表示显式的 ``"credential": null``。"""
    batch_credential: object = model_config.UNSET
    """批处理凭据：字符串=独立凭据，``None``=显式 null，``UNSET``=不写（继承主凭据）。"""
    action: str = ""
    """见模块 docstring 的动作表；多个动作以 ``+`` 连接（如 ``migrate+batch``）。

    只用于展示。判断「是否待补密钥」必须看下面的结构化布尔字段：用
    ``"needs-secret" in action`` 会同时命中 ``batch-needs-secret``，把只缺批处理
    密钥的模型也算成主凭据待补。
    """
    source: str = ""
    """该条目来自哪个源文件（只用于对照，不参与判断）。"""
    needs_secret: bool = False
    """主凭据是占位符/空值，已经命名但还没有真实密钥。"""
    batch_needs_secret: bool = False
    """批处理凭据是占位符/空值，已经命名但还没有真实密钥。"""
    skipped: bool = False
    """条目没有进入新配置（认证字段冲突、字段非法、残余密钥等）。"""


@dataclass
class MigrationReport:
    """迁移报告：只含名称、计数与状态，绝不持有真实密钥。"""

    entries: list[EntryPlan] = field(default_factory=list)
    credential_names: list[str] = field(default_factory=list)
    shared: dict[str, list[str]] = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    written: list[str] = field(default_factory=list)
    omitted: list[str] = field(default_factory=list)
    """``--allow-partial`` 时没有写进配置的模型名（被跳过或缺少密钥）。"""
    applied: bool = False
    ok: bool = True
    sources: list[str] = field(default_factory=list)

    def needs_attention(self) -> list[str]:
        """需要人工处理的凭据名（占位符/空值，已命名但还没有真实密钥）。"""
        names: list[str] = []
        for entry in self.entries:
            if entry.needs_secret and isinstance(entry.credential, str):
                names.append(entry.credential)
            if entry.batch_needs_secret and isinstance(entry.batch_credential, str):
                names.append(entry.batch_credential)
        return names

    def incomplete_models(self) -> list[str]:
        """无法完整迁移的模型：被跳过，或主/批处理凭据还缺真实密钥。"""
        return [
            entry.model_key
            for entry in self.entries
            if entry.skipped or entry.needs_secret or entry.batch_needs_secret
        ]


# --------------------------------------------------------------------------- #
# 读源文件
# --------------------------------------------------------------------------- #
def _no_duplicate_keys(pairs):
    """重复配置名直接报错：Python 会静默保留最后一个，迁移时等于悄悄丢配置。"""
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise MigrationInputError(f"配置里有重复的模型名 {key!r}；请先合并成一条再迁移")
        result[key] = value
    return result


def _load_source(path: Path) -> dict[str, dict]:
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle, object_pairs_hook=_no_duplicate_keys)
    except OSError as exc:
        raise MigrationInputError(f"读取 {path} 失败：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise MigrationInputError(f"{path} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise MigrationInputError(f"{path} 的顶层必须是对象（模型配置名 -> 模型条目）")
    return data


# --------------------------------------------------------------------------- #
# 分类与命名
# --------------------------------------------------------------------------- #
def _raw_key(cfg: dict, *, batch: bool) -> object:
    """取旧配置里的 ``api_key`` 原值。

    Returns:
        None: 没有这个字段；str: 去掉首尾空白后的原值（可能是空串）；
        其他: 类型不对的值，由调用方决定怎么报错。
    """
    holder = cfg.get("batch") if batch else cfg
    if not isinstance(holder, dict) or "api_key" not in holder:
        return None
    value = holder.get("api_key")
    if value is None:
        return ""
    if not isinstance(value, str):
        return value
    return value.strip()


def classify_key(raw) -> str:
    """把 ``api_key`` 原值归类：missing / invalid / empty / placeholder / secret。

    占位符必须被单独识别出来：它们看起来像密钥（常常是 ``REPLACE_WITH_LOCAL_SECRET``
    这类全大写串），直接写进 Keyring 只会在第一次请求时得到 401，而且会让人误以为
    密钥已经迁移好了。
    """
    if raw is None:
        return "missing"
    if not isinstance(raw, str):
        return "invalid"
    text = raw.strip()
    if not text or text.upper() == credentials.ANONYMOUS_KEY:
        return "empty"
    upper = text.upper()
    if any(word in upper for word in _PLACEHOLDER_WORDS) or "<" in text or "..." in text:
        return "placeholder"
    return "secret"


def derive_credential_base(provider: str) -> str:
    """由 provider 名推导凭据名前缀，并保证能过 :func:`credentials.validate_name`。

    凭据名同时决定环境变量名（``LOCATION_AUTO_ANNOTATION_LLM_KEY_<大写名>``），所以只能用小写字母、
    数字和下划线；provider 里常见的 ``-`` ``.`` ``/`` 一律换成 ``_``。以数字或
    下划线开头时补 ``key_`` 前缀——否则 ``validate_name`` 会拒绝。
    """
    text = re.sub(r"[^a-z0-9_]", "_", str(provider or "").strip().lower())
    text = re.sub(r"_+", "_", text)
    if not text:
        text = "key"
    if not text[0].isalpha():
        text = "key_" + text
    text = text[:64].rstrip("_") or "key"
    try:
        return credentials.validate_name(text)
    except credentials.CredentialInvalid:  # pragma: no cover —— 兜底，正常不会走到
        return "key"


MAX_NAME_LENGTH = 64
"""``credentials.validate_name`` 允许的最大长度；拼后缀前必须按它截断。"""


def _fit_name(base: str, suffix: str = "") -> str:
    """把 ``base`` 截到「拼接 ``suffix`` 后仍不超过 64 字符」。

    基础名可能已经取满 64 字符（provider 名很长时），再拼 ``_2`` / ``_batch``
    就会超过 ``validate_name`` 的上限；这里给后缀预留空间，并去掉截断后残留的
    下划线，避免出现 ``deepseek__2`` 这类难看的名字。
    """
    limit = MAX_NAME_LENGTH - len(suffix)
    trimmed = base[:limit].rstrip("_") or "key"
    return trimmed + suffix


class _NameAllocator:
    """把「密钥值」映射成凭据名（只在内存里；值不会被记进报告）。

    分配规则：同一个值永远得到同一个名字（跨 provider 也一样，共用凭据本来就要
    共用一个名字）；同一个 provider 出现多个不同的值时依次得到
    ``deepseek``、``deepseek_2``、``deepseek_3``。编号靠「前缀 -> 已用序号」计数，
    因此显式 ``--map`` 指定的名字不会与自动编号打架。
    """

    def __init__(self, mapping: dict[str, str] | None = None) -> None:
        self._names: dict[str, str] = {}
        self._counters: dict[str, int] = {}
        self._taken: set[str] = set()
        self._mapping = dict(mapping or {})

    def known(self, value: str) -> str | None:
        return self._names.get(value)

    def reserve(self, name: str) -> None:
        """占住配置里已经写死的名字（半迁移过的条目），避免后面自动编号时撞名。"""
        self._taken.add(name)

    def assign(self, value: str, *, base: str) -> str:
        existing = self._names.get(value)
        if existing is not None:
            return existing
        index = self._counters.get(base, 0)
        while True:
            index += 1
            candidate = _fit_name(base) if index == 1 else _fit_name(base, f"_{index}")
            if candidate not in self._taken:
                break
        self._counters[base] = index
        self._taken.add(candidate)
        self._names[value] = candidate
        return candidate

    def base_for(self, *, provider: str, model_key: str) -> str:
        """``--map`` 里给了就用它（旧配置名优先于 provider），否则按 provider 推导。"""
        for key in (model_key, provider):
            if key and key in self._mapping:
                return self._mapping[key]
        return derive_credential_base(provider)


def _placeholder_token(kind: str, provider: str, raw: str) -> str:
    """占位符/空值的去重键：按 provider 分开，避免两家供应商共用同一个「待填」名字。"""
    return f"\x00{kind}\x00{provider}\x00{raw}"


# --------------------------------------------------------------------------- #
# 重写条目
# --------------------------------------------------------------------------- #
def _rewrite_batch(batch: dict, credential) -> dict:
    """重写 ``batch``：删掉 ``api_key``，按需写入 ``credential``。"""
    result: dict = {}
    for key, value in batch.items():
        if key in ("api_key", "credential"):
            continue
        result[key] = copy.deepcopy(value)
    if credential is not model_config.UNSET:
        result["credential"] = credential
    return result


def _rewrite_entry(cfg: dict, credential, batch_credential) -> dict:
    """生成新条目：删掉 ``api_key`` / ``batch.api_key``，其余字段原样保留。

    ``credential`` 尽量放在原来 ``api_key`` 的位置，迁移前后的 diff 就只有认证字段，
    方便人工复核。
    """
    result: dict = {}
    placed = False
    for key, value in cfg.items():
        if key == "api_key":
            result["credential"] = credential
            placed = True
            continue
        if key == "credential":
            continue  # 半迁移过的条目：以本次算出的名字为准，位置由上面那一行决定
        if key == "batch" and isinstance(value, dict):
            rewritten = _rewrite_batch(value, batch_credential)
            if rewritten:
                result["batch"] = rewritten
            continue
        result[key] = copy.deepcopy(value)
    if not placed:
        result["credential"] = credential
    return result


def _sensitive_hits(value, path: str = "") -> list[str]:
    """递归找出仍含疑似密钥的字段（键名或 URL 里的账号密码）。"""
    hits: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key)
            if name.lower() in _SENSITIVE_KEYS:
                hits.append(f"{path}{name}")
            else:
                hits.extend(_sensitive_hits(item, f"{path}{name}."))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            hits.extend(_sensitive_hits(item, f"{path}[{index}]."))
    elif isinstance(value, str) and "://" in value:
        try:
            parts = urlsplit(value)
        except ValueError:
            return hits
        if parts.username or parts.password:
            hits.append(path.rstrip(".") or "值")
    return hits


@dataclass
class _Candidate:
    """一个条目的中间结果：整理完所有条目后还要做一次「按值」泄漏扫描。"""

    model_key: str
    source_name: str
    credential: str | None = None
    batch_credential: object = model_config.UNSET
    actions: list[str] = field(default_factory=list)
    config: dict | None = None
    secrets: dict[str, str] = field(default_factory=dict)
    needs_secret: bool = False
    batch_needs_secret: bool = False
    skipped: bool = False


def _reserve_existing_names(merged: dict[str, tuple[dict, Path]], allocator: _NameAllocator) -> None:
    """先把所有源文件里**已经写好**的 ``credential`` / ``batch.credential`` 占住。

    为什么必须先扫一遍、而不是遍历到哪条就 reserve 到哪条：输入顺序由文件决定，
    如果「用 api_key 的模型 A」排在「已经写了 ``credential: "deepseek"`` 的模型
    B」前面，A 会先抢到 ``deepseek``，B 的预留根本来不及——两条不同意图的配置
    会被绑到同一个凭据上，而配置里看不出任何异常。先全量 reserve 后，自动命名
    只会绕开这些名字。
    """
    for cfg, _path in merged.values():
        holders = [cfg]
        batch = cfg.get("batch")
        if isinstance(batch, dict):
            holders.append(batch)
        for holder in holders:
            value = holder.get("credential")
            if not isinstance(value, str):
                continue
            try:
                allocator.reserve(credentials.validate_name(value))
            except credentials.CredentialInvalid:
                continue  # 非法名字随后会在条目校验里报错，这里不必重复


# --------------------------------------------------------------------------- #
# 预演
# --------------------------------------------------------------------------- #
def plan_migration(
    sources: list[Path], *, mapping: dict[str, str] | None = None
) -> tuple[dict[str, dict], MigrationReport, dict[str, str]]:
    """读源文件、算目标配置与凭据名，**不写任何东西**。

    Args:
        sources: 待合并的旧配置文件；第一个为主源，后续源里同名模型不覆盖主源。
            传空列表/None 时用 :data:`DEFAULT_SOURCES` 里存在的那些。
        mapping: 可选的 ``{provider 名或旧配置名: 凭据名}`` 覆盖推导结果。

    Returns:
        ``(新配置, 报告, {凭据名: 真实密钥})``。第三个返回值是**唯一**出现真实密钥
        的地方；调用方写完 Keyring 后不应继续持有它。

    Raises:
        MigrationInputError: 一个源文件都没有、文件不是合法 JSON、``mapping``
            里的名字非法等。
    """
    checked_mapping: dict[str, str] = {}
    for key, value in (mapping or {}).items():
        try:
            checked_mapping[str(key)] = credentials.validate_name(value)
        except credentials.CredentialInvalid as exc:
            raise MigrationInputError(f"--map 里的凭据名不合法（{key!r}）：{exc}") from exc

    requested = [Path(item) for item in (sources or [])] or list(DEFAULT_SOURCES)
    existing = [path for path in requested if path.is_file()]
    if not existing:
        listed = "、".join(str(path) for path in requested)
        raise MigrationInputError(
            f"找不到任何旧的明文配置（找过：{listed}）；"
            "如果配置已经在 models.json 里，就不需要迁移"
        )

    report = MigrationReport(sources=[str(path) for path in existing])

    merged: dict[str, tuple[dict, Path]] = {}
    for path in existing:
        data = _load_source(path)
        for model_key, cfg in data.items():
            if not isinstance(cfg, dict):
                report.warnings.append(f"{path.name} 里的 {model_key!r} 不是对象，已跳过")
                report.ok = False
                continue
            if model_key in merged:
                first = merged[model_key][1].name
                report.conflicts.append(
                    f"模型 {model_key!r} 同时出现在 {first} 与 {path.name}，已采用 {first} 的版本"
                )
                continue
            merged[model_key] = (cfg, path)

    allocator = _NameAllocator(checked_mapping)
    # 第一遍：先把配置里已经写死的名字全部占住。不能边遍历边 reserve——输入顺序
    # 会让「先用 api_key 的条目」抢先占用后面条目已经声明的名字。
    _reserve_existing_names(merged, allocator)

    planned: list[_Candidate] = []

    for model_key, (cfg, source_path) in merged.items():
        provider = str(cfg.get("provider") or "")
        base = allocator.base_for(provider=provider, model_key=model_key)
        existing_credential = cfg.get("credential", model_config.UNSET)
        main_raw = _raw_key(cfg, batch=False)
        batch_raw = _raw_key(cfg, batch=True)
        main_kind = classify_key(main_raw)
        batch_kind = classify_key(batch_raw) if batch_raw is not None else "missing"

        if main_kind == "invalid" or batch_kind == "invalid":
            where = "api_key" if main_kind == "invalid" else "batch.api_key"
            report.warnings.append(
                f"模型 {model_key!r} 的 {where} 不是字符串，已跳过该条目；请人工确认它是不是密钥"
            )
            report.ok = False
            planned.append(_Candidate(model_key, source_path.name, skipped=True))
            continue

        entry = _Candidate(model_key, source_path.name)
        if "credential" in cfg and main_kind != "missing":
            report.warnings.append(
                f"模型 {model_key!r} 同时写了 api_key 与 credential；迁移按 api_key 处理并删除 credential，"
                "请确认这不是两条不同的密钥"
            )
            report.ok = False
        if main_kind == "missing":
            if isinstance(existing_credential, str) or existing_credential is None:
                entry.credential = existing_credential
                entry.actions.append("unchanged")
            else:
                report.warnings.append(
                    f"模型 {model_key!r} 既没有 api_key 也没有 credential，无法判断它用哪份密钥，"
                    "已跳过该条目"
                )
                report.ok = False
                entry.skipped = True
                planned.append(entry)
                continue
        elif main_kind == "secret":
            reused = allocator.known(main_raw) is not None
            entry.credential = allocator.assign(main_raw, base=base)
            entry.actions.append("reuse" if reused else "migrate")
            entry.secrets[entry.credential] = main_raw
        else:  # empty / placeholder
            if main_kind == "empty" and model_config.is_anonymous_target(cfg):
                entry.credential = None
                entry.actions.append("anonymous")
            else:
                entry.credential = allocator.assign(
                    _placeholder_token(main_kind, provider, str(main_raw)), base=base
                )
                entry.actions.append("needs-secret")
                entry.needs_secret = True
                if main_kind == "empty":
                    report.warnings.append(
                        f"模型 {model_key!r} 的 api_key 为空，但 {cfg.get('base_url')!r} 不是本机端点；"
                        f"已记为凭据 {entry.credential!r}，请用 `set {entry.credential}` 或环境变量 "
                        f"{credentials.env_name(entry.credential)} 补上真实密钥"
                    )
                else:
                    report.warnings.append(
                        f"模型 {model_key!r} 的 api_key 是占位符（未替换成真实密钥），没有写入 Keyring；"
                        f"请用 `set {entry.credential}` 或环境变量 {credentials.env_name(entry.credential)} 补上"
                    )
                report.ok = False

        if batch_kind == "missing":
            batch_cfg = cfg.get("batch")
            if isinstance(batch_cfg, dict) and "credential" in batch_cfg:
                # 半迁移过的 batch（只写了 credential）：原样保留，别在这里悄悄丢掉
                entry.batch_credential = batch_cfg["credential"]
        elif batch_kind == "empty" and model_config.is_anonymous_target(cfg):
            # 本机端点：批处理同样免认证，省略 batch.credential 让它继承主凭据。
            pass
        elif batch_kind in ("empty", "placeholder"):
            name = allocator.assign(
                _placeholder_token(batch_kind, provider, str(batch_raw)),
                base=(entry.credential or base) + BATCH_SUFFIX,
            )
            if name != entry.credential:
                entry.batch_credential = name
                entry.actions.append("batch-needs-secret")
                entry.batch_needs_secret = True
                report.warnings.append(
                    f"模型 {model_key!r} 的 batch.api_key 是空值或占位符，没有写入 Keyring；"
                    f"请用 `set {name}` 或环境变量 {credentials.env_name(name)} 补上"
                )
                report.ok = False
        elif batch_kind == "secret":
            if batch_raw == main_raw and main_kind == "secret":
                pass  # 与主密钥同值：省略 batch.credential，批处理自然继承
            else:
                reused = allocator.known(batch_raw) is not None
                name = allocator.assign(batch_raw, base=(entry.credential or base) + BATCH_SUFFIX)
                entry.batch_credential = name
                entry.actions.append("batch-reuse" if reused else "batch")
                entry.secrets[name] = batch_raw

        candidate = _rewrite_entry(cfg, entry.credential, entry.batch_credential)
        hits = _sensitive_hits(candidate)
        if hits:
            report.warnings.append(
                f"模型 {model_key!r} 的 {'、'.join(hits)} 仍含疑似密钥，已拒绝输出该条目；"
                "请把这些字段也改成 credential 引用（或整条删掉）后重试"
            )
            report.ok = False
            entry.skipped = True
            planned.append(entry)
            continue
        try:
            model_config.validate_model_entry(candidate, model_key)
        except model_config.ModelConfigError as exc:
            report.warnings.append(f"模型 {model_key!r} 迁移后校验失败，已跳过该条目：{exc}")
            report.ok = False
            entry.skipped = True
            planned.append(entry)
            continue

        entry.config = candidate
        planned.append(entry)

    # 第二遍：按值扫描。键名扫描（_sensitive_hits）看不见 local_service.extra_env、
    # start_command 参数、base_url 查询参数里夹带的真实密钥；这里把本次提取到的所有
    # 密钥值拿去匹配最终配置的 JSON 文本，命中就整条拒绝——宁可少迁一个模型，也不
    # 把明文写进 models.json。
    extracted = {
        value
        for item in planned
        if not item.skipped
        for value in item.secrets.values()
        if len(value) >= 4
    }
    for item in planned:
        if item.skipped or item.config is None:
            continue
        rendered = json.dumps(item.config, ensure_ascii=False)
        if any(value in rendered for value in extracted):
            report.warnings.append(
                f"模型 {item.model_key!r} 的配置里仍嵌着本次提取到的真实密钥"
                "（可能在 base_url 查询参数、local_service.extra_env 或 start_command 参数里），"
                "已拒绝输出该条目；请改用 credential 引用后重试"
            )
            report.ok = False
            item.skipped = True

    new_config: dict[str, dict] = {}
    secrets: dict[str, str] = {}
    for item in planned:
        if item.skipped or item.config is None:
            report.entries.append(
                EntryPlan(item.model_key, None, model_config.UNSET, "skipped", item.source_name, skipped=True)
            )
            continue
        new_config[item.model_key] = item.config
        for name, value in item.secrets.items():
            secrets.setdefault(name, value)
        report.entries.append(
            EntryPlan(
                item.model_key,
                item.credential,
                item.batch_credential,
                "+".join(item.actions),
                item.source_name,
                needs_secret=item.needs_secret,
                batch_needs_secret=item.batch_needs_secret,
            )
        )

    for entry in report.entries:
        for name, label in (
            (entry.credential, entry.model_key),
            (entry.batch_credential, f"{entry.model_key}(batch)"),
        ):
            if isinstance(name, str):
                report.shared.setdefault(name, []).append(label)
                if name not in report.credential_names:
                    report.credential_names.append(name)

    return new_config, report, secrets


# --------------------------------------------------------------------------- #
# 落地
# --------------------------------------------------------------------------- #
def _atomic_write_json(path: Path, data: dict) -> None:
    """临时文件 + ``os.replace``：中途崩溃时旧文件仍然完整，不会留下半截 JSON。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    handle_fd, temp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def apply_migration(
    new_config: dict,
    secrets: dict[str, str],
    report: MigrationReport,
    *,
    output: Path,
    overwrite: bool = False,
    allow_partial: bool = False,
) -> MigrationReport:
    """写 Keyring（逐个回读校验）并原子写出 ``output`` 配置。

    Args:
        new_config: :func:`plan_migration` 的第一个返回值
        secrets: :func:`plan_migration` 的第三个返回值（唯一含真实密钥的地方）；
            传空字典即「只写配置」的降级路径（``--config-only``）
        report: 同一个报告对象，会被补充 ``written`` / ``omitted`` / ``applied`` / ``ok``
        output: 目标配置文件（通常是 ``model_config/models.json``）
        overwrite: 覆盖 Keyring 里已有的同名不同值凭据，并允许替换已存在的配置文件
        allow_partial: 允许只写出「能完整迁移」的模型；被跳过或缺密钥的模型不写进
            配置（默认宁可什么都不写，也不发布一份悄悄少了几条模型的配置）

    设计取舍：
    - **不发布残缺配置**：``models.json`` 的优先级高于旧的 ``api_keys.json``，一旦
      写出，被省略的模型就等于失效。因此有被跳过/缺密钥的条目时默认拒绝写文件，
      必须显式 ``allow_partial``；一个能写的条目都没有时无论加不加都拒绝。
    - Keyring 里已有**不同**值且没给 ``overwrite`` 时视为硬失败：新配置会立刻用上
      另一个账户的真实密钥（错误计费/跨账号），比「保留旧密钥」危险得多。
    - 目标文件已存在且没给 ``overwrite`` 时同样拒绝，避免误覆盖用户现有模型配置。
    - 只写「新配置真正引用到」的凭据：被跳过的条目不再往 Keyring 里塞密钥。
    - 先「全部预读、再统一写、最后逐条回读」，避免写到一半才发现后端不可用；
      任何失败都不写配置，保证 ``models.json`` 不会指向一个 keyring 里并不存在的名字。
    """
    output = Path(output)
    report.written = []
    report.omitted = []
    report.applied = False
    fatal = False

    incomplete = sorted(set(report.incomplete_models()))
    publishable = {key: cfg for key, cfg in new_config.items() if key not in set(incomplete)}
    if not publishable:
        report.warnings.append(
            "没有任何模型能完整迁移（全部被跳过或缺少密钥），未写出配置；"
            "请先按上面的提示补密钥或修正配置后重试"
        )
        report.ok = False
        return report
    if incomplete and not allow_partial:
        report.warnings.append(
            f"有 {len(incomplete)} 个模型无法完整迁移（{'、'.join(incomplete)}），默认不写出配置；"
            "确认可以生成一份不含这些模型的配置时，加 --allow-partial 后重跑"
        )
        report.ok = False
        return report
    report.omitted = incomplete

    for model_key, cfg in publishable.items():
        try:
            model_config.validate_model_entry(cfg, model_key)
        except model_config.ModelConfigError as exc:
            report.warnings.append(f"模型 {model_key!r} 的迁移结果没有通过校验，未写出任何配置：{exc}")
            report.ok = False
            return report

    if output.exists() and not overwrite:
        report.warnings.append(
            f"目标配置 {output} 已存在；为避免覆盖现有模型配置，未写出任何内容。"
            "确认要整体替换时加 --overwrite 后重跑"
        )
        report.ok = False
        return report

    # 只写新配置真正引用到的凭据：被跳过的条目的密钥即使出现在 secrets 里也不落 Keyring。
    wanted: set[str] = set()
    for cfg in publishable.values():
        for batch in (False, True):
            ref = model_config.credential_ref(cfg, batch=batch)
            if isinstance(ref, str):
                wanted.add(ref)

    pending: dict[str, str] = {}
    blocked = False
    for name, value in secrets.items():
        if name not in wanted:
            continue
        try:
            stored = credentials.read_stored(name)
        except credentials.CredentialError as exc:
            report.warnings.append(f"读取凭据 {name!r} 失败，未写出任何配置：{exc}")
            report.ok = False
            return report
        if stored is not None and stored != value and not overwrite:
            report.warnings.append(
                f"凭据 {name!r} 在 Keyring 里已有不同的值：新配置会立刻用上那个密钥（可能是另一个账户），"
                "因此未写出任何配置。请先确认现有值"
                f"（`python credentials_manage set {name}` 可更新），"
                "或加 --overwrite 明确覆盖后重跑"
            )
            report.ok = False
            blocked = True
            continue
        if stored == value:
            continue  # 已经是目标值，不必重写
        pending[name] = value

    if blocked:
        return report

    for name, value in pending.items():
        try:
            credentials.set_credential(name, value)
            back = credentials.read_stored(name)
        except credentials.CredentialError as exc:
            report.warnings.append(f"写入凭据 {name!r} 失败，未写出任何配置：{exc}")
            report.ok = False
            fatal = True
            continue
        if back != value:
            report.warnings.append(
                f"凭据 {name!r} 写入后回读不一致（后端可能没有真正保存），未写出任何配置"
            )
            report.ok = False
            fatal = True
            continue
        report.written.append(name)

    if fatal:
        return report

    try:
        _atomic_write_json(output, publishable)
    except OSError as exc:
        report.warnings.append(f"写出配置 {output} 失败（Keyring 里的条目已保存，可重试）：{exc}")
        report.ok = False
        return report

    report.applied = True
    return report
