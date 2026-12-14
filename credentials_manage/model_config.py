# encoding: utf8

"""模型配置的读取、校验与身份视图（**不涉及真实密钥**）。

配置结构
--------
顶层是「模型配置名 -> 模型条目」，与改造前的 api_keys.json 完全相同，调用方
（agents / batch_inference / evaluate / annotate）拿到的仍是同一种 dict，只有
认证字段变了：

    {
      "deepseek-flash": {
        "model_name": "some-provider-model",
        "provider": "deepseek",
        "base_url": "https://example.invalid/v1",
        "credential": "deepseek_main",          # 凭据名，不是密钥本身
        "timeout": 120,
        "batch": {"enabled": true, "credential": "deepseek_batch"}
      },
      "local-qwen": {
        "model_name": "Qwen/Qwen3.8-27B",
        "provider": "openai",
        "base_url": "http://127.0.0.1:8000/v1",
        "credential": null,                     # 显式声明「这个端点不需要认证」
        "local_service": {"enabled": true}
      }
    }

真实密钥由 ``credentials_manage/credentials.py`` 在创建客户端时按 ``credential`` 解析：
环境变量优先，其次操作系统 Keyring。本模块只处理公开配置，任何函数都不会读取、
缓存或回显密钥，因此它的返回值可以安全地写进缓存身份、实验记录和日志。

文件位置
--------
``model_config/models.json``      新的公开配置（不含密钥，可以入库）
``model_config/api_keys.json``    旧的明文配置（仅作过渡期兼容读取）

两者顶层结构相同，差别只在 ``api_key`` / ``credential`` 字段；迁移工具见
``credentials_manage/credential_migrate.py``。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
"""项目根目录（本模块位于 <项目根>/credentials_manage/）"""

MODEL_CONFIG_DIR = _PROJECT_ROOT / "model_config"
"""模型配置目录"""

MODEL_CONFIG_NAME = "models.json"
"""新配置文件名：不含密钥，可以纳入版本库"""

LEGACY_CONFIG_NAME = "api_keys.json"
"""旧配置文件名：含明文密钥，已被 .gitignore 忽略，仅作过渡期兼容读取"""

DEFAULT_MODEL_CONFIG_PATH = MODEL_CONFIG_DIR / MODEL_CONFIG_NAME
"""新配置的绝对路径（错误信息与示例里引用它，读取时以 model_config_path() 为准）"""

_BASE_FIELDS = ("model_name", "provider", "base_url")
"""每个模型条目必须给出的公开字段（认证字段另外校验）"""

_ANONYMOUS_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
"""``credential: null`` 只允许指向这些主机，或声明了 local_service 的条目"""

_warned: set[str] = set()
"""已经提示过的兼容性问题（同一进程内同一问题只提示一次，避免刷屏）"""


class ModelConfigError(ValueError):
    """模型配置本身写错（缺字段、认证字段冲突、URL 非法等）"""


class _Unset:
    """「配置里没写这个字段」的哨兵，与显式的 ``null`` 区分开。"""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover —— 仅用于调试输出
        return "UNSET"

    def __bool__(self) -> bool:
        return False


UNSET = _Unset()
"""``credential_ref()`` 在字段缺失时返回它；显式 ``null`` 返回 ``None``。"""


def model_config_path(path: str | Path | None = None) -> Path:
    """实际要读的配置文件路径。

    显式给 ``path`` 就用它；否则优先 ``models.json``，不存在时回退到旧的
    ``api_keys.json``（过渡期兼容）。回退是有意的：迁移之前旧配置仍然可用，
    但会由 :func:`load_models` 打印一次迁移提示，不会静默留在明文状态。
    """
    if path is not None:
        return Path(path)
    preferred = MODEL_CONFIG_DIR / MODEL_CONFIG_NAME
    if preferred.is_file():
        return preferred
    legacy = MODEL_CONFIG_DIR / LEGACY_CONFIG_NAME
    if legacy.is_file():
        return legacy
    return preferred


def is_legacy_config_path(path: str | Path) -> bool:
    """路径是否为旧的明文配置文件。"""
    return Path(path).name == LEGACY_CONFIG_NAME


def _warn_once(key: str, message: str) -> None:
    """同一进程内同一问题只提示一次（写到 stderr，不进日志/结果文件）。"""
    if key in _warned:
        return
    _warned.add(key)
    print(f"警告：{message}", file=sys.stderr)


def _no_duplicate_keys(pairs):
    """JSON 解码钩子：重复键在 Python 里会被静默覆盖，这里直接报错。"""
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ModelConfigError(
                "模型配置文件里有重复的配置名；请先合并成一条"
            )
        result[key] = value
    return result


def load_models(path: str | Path | None = None) -> dict[str, dict]:
    """读取整份模型配置（不做字段校验）。

    Returns:
        dict: ``{模型配置名: 模型条目}``

    Raises:
        ModelConfigError: 文件缺失、不是合法 JSON、顶层不是对象或有重复配置名。
    """
    target = model_config_path(path)
    if not target.is_file():
        raise ModelConfigError(
            f"找不到模型配置文件 {target}；请参考 {MODEL_CONFIG_DIR / 'models.example.json'} "
            "建立 model_config/models.json，并用 `python credentials_manage set <凭据名>` 设置密钥"
        )
    try:
        with open(target, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle, object_pairs_hook=_no_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise ModelConfigError(f"模型配置文件 {target} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ModelConfigError(f"模型配置文件 {target} 的顶层必须是对象（配置名 -> 模型条目）")
    if is_legacy_config_path(target):
        _warn_once(
            f"legacy:{target}",
            f"正在读取含明文密钥的旧配置 {target}；建议运行 "
            "`python credentials_manage migrate --apply` 迁移到 Keyring 与 model_config/models.json",
        )
    return data


def load_model_config(model_name: str, *, path: str | Path | None = None) -> dict:
    """读取并校验某个模型的配置。

    Args:
        model_name: 配置里的模型名（顶层键）
        path: 显式指定配置文件；默认按 :func:`model_config_path` 解析

    Returns:
        dict: 该模型的配置（**不含解析后的真实密钥**）
    """
    models = load_models(path)
    try:
        cfg = models[model_name]
    except KeyError:
        available = "、".join(sorted(models)) or "（空）"
        raise ModelConfigError(
            f"模型配置中没有找到 {model_name!r} 的配置，请检查 {model_config_path(path)}；"
            f"现有配置：{available}"
        ) from None
    return validate_model_entry(
        cfg, model_name, allow_plaintext=is_legacy_config_path(model_config_path(path))
    )


def validate_model_entry(cfg: dict, model_name: str, *, allow_plaintext: bool = True) -> dict:
    """校验单个模型条目，返回它本身（便于链式使用）。

    只校验**公开字段**与认证字段的形状，不解析、不读取任何密钥。

    Args:
        cfg: 模型条目
        model_name: 用于报错的配置名
        allow_plaintext: 是否允许旧的 ``api_key`` 明文字段。只有旧配置文件
            （``api_keys.json``）才该为 True。``models.json`` 按设计是可入库的公开
            配置，里面出现明文密钥就直接报错——否则「README 说这份文件可以提交」
            与「文件里躺着真实密钥」会同时成立。
    """
    if not isinstance(cfg, dict):
        raise ModelConfigError(f"模型 {model_name!r} 的配置必须是对象，收到 {type(cfg).__name__}")

    for field in _BASE_FIELDS:
        value = cfg.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ModelConfigError(
                f"模型 {model_name!r} 缺少必需字段 {field!r}（需要非空字符串），"
                f"收到 {type(value).__name__}"
            )

    has_credential = "credential" in cfg
    legacy_key = cfg.get("api_key")
    if has_credential and legacy_key is not None:
        # 两个都写会让人分不清实际用的是哪个，直接报错而不是按优先级猜。
        raise ModelConfigError(
            f"模型 {model_name!r} 同时写了 credential 和 api_key；请删除 api_key，"
            "密钥改由 `python credentials_manage set <凭据名>` 管理"
        )
    if legacy_key is not None and not allow_plaintext:
        raise ModelConfigError(
            f"模型 {model_name!r} 在公开配置里写了明文 api_key；"
            f"model_config/{MODEL_CONFIG_NAME} 是可以提交入库的文件，不允许出现密钥。"
            '请改成 "credential": "<凭据名>"，再用 '
            "`python credentials_manage set <凭据名>` 保存密钥"
        )
    if has_credential:
        _validate_credential_value(cfg["credential"], f"模型 {model_name!r} 的 credential")
    elif not isinstance(legacy_key, str) or not legacy_key.strip():
        raise ModelConfigError(
            f"模型 {model_name!r} 既没有 credential 也没有 api_key；请写 "
            '"credential": "<凭据名>"（本地免认证端点写 "credential": null）'
        )

    batch = cfg.get("batch")
    if isinstance(batch, dict):
        batch_key = batch.get("api_key")
        if "credential" in batch:
            if batch_key is not None:
                raise ModelConfigError(
                    f"模型 {model_name!r} 的 batch 同时写了 credential 和 api_key；请删除 api_key"
                )
            _validate_credential_value(batch["credential"], f"模型 {model_name!r} 的 batch.credential")
        elif batch_key is not None:
            if not isinstance(batch_key, str):
                raise ModelConfigError(
                    f"模型 {model_name!r} 的 batch.api_key 必须是字符串，"
                    f"收到 {type(batch_key).__name__}"
                )
            if has_credential:
                # 主凭据已迁移、批处理还留明文：批处理会按顶层凭据解析（明文被忽略），
                # 既用错密钥又把密钥写回了配置文件，所以要求统一改成 batch.credential。
                raise ModelConfigError(
                    f"模型 {model_name!r} 已使用 credential，但 batch 里还留着明文 api_key；"
                    '请改成 "batch": {"credential": "<凭据名>"}（想复用主凭据就删掉这个字段）'
                )
            if not allow_plaintext:
                raise ModelConfigError(
                    f"模型 {model_name!r} 的 batch 在公开配置里写了明文 api_key；"
                    '请改成 "batch": {"credential": "<凭据名>"}'
                )
    # disable_thinking 是直接合并进 SDK 参数的「自由字典」，里面藏认证字段等于绕开
    # 统一凭据解析（并且又把密钥写回配置文件）。这里在加载期就拒绝。
    _reject_embedded_credentials(cfg.get("disable_thinking"), model_name)
    return cfg


_EMBEDDED_AUTH_KEYS = frozenset({
    "api_key", "apikey", "api_secret", "api_token", "access_token",
    "authorization", "openai_api_key", "secret_key", "client_secret",
})
"""不允许出现在 ``disable_thinking`` 等透传参数里的认证字段（按小写整词匹配）"""


def _reject_embedded_credentials(value, model_name: str, *, path: str = "disable_thinking") -> None:
    """递归检查透传参数里是否夹带认证字段。"""
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).strip().lower() in _EMBEDDED_AUTH_KEYS:
                raise ModelConfigError(
                    f"模型 {model_name!r} 的生成参数 {path.split('.')[0]!r} 里出现了认证字段；"
                    "密钥只能通过 credential 引用，不能写进生成参数"
                )
            _reject_embedded_credentials(item, model_name, path=f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_embedded_credentials(item, model_name, path=f"{path}[{index}]")


def _validate_credential_value(value, where: str) -> None:
    """``credential`` 只能是凭据名字符串或显式 ``null``。"""
    if value is None:
        return
    if not isinstance(value, str):
        raise ModelConfigError(f"{where} 必须是字符串或 null，收到 {type(value).__name__}")
    # 名称规则与 credentials_manage.credentials.validate_name 保持同一条口径（含 ASCII 限制）；
    # 这里重复一份是为了让本模块不依赖 keyring（配置校验在纯离线环境下也要能跑）。
    # 必须要求整串 isascii()：像 "aé" 这种首字符合法、其余是 Unicode 小写字母的名字
    # 能过 islower()，却会与环境变量名对不上。
    if (
        not (1 <= len(value) <= 64)
        or not value[0].isascii()
        or not value[0].islower()
        or not value.isascii()
        or not all(char.islower() or char.isdigit() or char == "_" for char in value)
    ):
        raise ModelConfigError(
            f"{where} 不合法（长度 {len(value)}）；只允许小写字母开头，由小写字母、"
            "数字、下划线组成，长度 1-64（例如 deepseek_main）"
        )


def credential_ref(cfg: dict, *, batch: bool = False):
    """该条目引用的凭据名。

    - ``batch=True`` 且 ``batch.credential`` 有值：批处理独立凭据
    - 顶层 ``credential`` 有值：模型默认凭据
    - 显式 ``null``：``None``（免认证端点）
    - 字段缺失：``UNSET``（过渡期兼容旧 ``api_key``）
    """
    if batch:
        batch_cfg = cfg.get("batch")
        if isinstance(batch_cfg, dict) and "credential" in batch_cfg:
            return batch_cfg["credential"]
    if "credential" in cfg:
        return cfg["credential"]
    return UNSET


def is_anonymous_target(cfg: dict) -> bool:
    """``credential: null`` 是否被允许：本地服务或 loopback 端点。

    ``credential: null`` 的语义是「这个端点不校验 API Key」，写错就会在第一次
    请求时得到 401，所以这里只放行明确指向本机的条目，避免用户把真实远端端点
    误标成免认证。
    """
    if cfg.get("local_service") is True:
        return True
    service = cfg.get("local_service")
    if isinstance(service, dict) and service.get("enabled", True):
        return True
    try:
        host = (urlsplit(str(cfg.get("base_url") or "")).hostname or "").lower()
    except ValueError:
        return False
    return host in _ANONYMOUS_HOSTS


_SENSITIVE_FIELDS = ("api_key", "credential", "api_secret", "api_token", "access_token")


def strip_credentials(value):
    """递归去掉凭据相关的键（``api_key`` / ``credential`` 等），保留其余结构。

    用于构造可落盘、可比较的身份视图：换密钥、换凭据名都不应让旧缓存或旧报告失效。
    """
    if isinstance(value, dict):
        return {
            str(key): strip_credentials(item)
            for key, item in value.items()
            if str(key) not in _SENSITIVE_FIELDS
        }
    if isinstance(value, (list, tuple)):
        return [strip_credentials(item) for item in value]
    return value


def identity_config(cfg: dict) -> dict:
    """身份视图：结构与所有非敏感值都在，认证字段整体去掉。"""
    return strip_credentials(cfg or {})
