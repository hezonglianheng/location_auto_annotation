# 模型配置与 API 凭据管理（`credentials_manage`）

[返回项目说明](../../README.md) · [文档导航](../../README.md#文档导航)

这个目录解决两件事：**公开的模型配置**放哪里、怎么写；**真正的 API 密钥**放哪里、怎么读写和迁移。核心原则只有一句话：

> `model_config/models.json` 只写“用哪个模型、连哪个端点、用哪份凭据的名字”，真实密钥交给操作系统凭据管理器（Keyring），或者由环境变量临时注入。

配置里不出现密钥，所以 `models.json` 可以放心纳入版本控制；密钥由 `credentials_manage` 在**创建模型客户端时**才解析，不写日志、不进结果文件、不进入缓存身份摘要。相关入口有：

- `python credentials_manage`（等价于 `python -m credentials_manage`）
- 模型配置读取与校验：[`credentials_manage/model_config.py`](../../credentials_manage/model_config.py)
- 凭据解析、命名与 Keyring 后端：[`credentials_manage/credentials.py`](../../credentials_manage/credentials.py)
- 导出/导入业务与安全写文件：[`credential_transfer.py`](../../credentials_manage/credential_transfer.py)、[`credential_file.py`](../../credentials_manage/credential_file.py)
- 旧明文配置迁移：[`credential_migrate.py`](../../credentials_manage/credential_migrate.py)

下文所有命令都从仓库根目录执行，并假设已激活项目虚拟环境（详见根 [`README.md`](../../README.md#快速安装)）。

---

## 1. 模型配置 `model_config/models.json`

### 1.1 文件从哪来、放哪里

| 文件 | 用途 | 能否提交 |
| --- | --- | --- |
| `model_config/models.example.json` | 官方模板，含 `model-a`、`model-b`、`local-qwen`、`openrouter-batch`、`qwen-explicit-cache` 等示例条目 | 可以 |
| `model_config/models.json` | 你的真实公开配置；**不存在时不会自动创建** | 可以（绝不放密钥） |
| `model_config/api_keys.json`、`model_config/api_keys-old.json` | 旧版明文配置，仅过渡期兼容读取，会提示迁移 | **不可以**（明文密钥） |

最小准备流程：

```bash
# 从仓库根目录复制模板，再改成自己的模型条目
cp model_config/models.example.json model_config/models.json
python credentials_manage set provider_main
python credentials_manage check --model model-a
```

- JSON 文件编码为 UTF-8（允许 BOM）。顶层必须是对象：`{ "模型配置键": { ...模型条目... } }`。
- **不允许重复顶层键**；重复配置名会直接报错，避免 JSON 解析时后一个静默覆盖前一个。
- 模型配置键（如 `model-a`、`local-qwen`）就是命令行 `--model` / `--models` / `--screen-model` 要传的名字，**不是** `model_name`，也不是凭据名。你可以改键名，但所有调用处要跟着改。
- 模板里的键只是示例；代码里的默认筛选模型键是 `deepseek-flash`（见 `utils/settings/config.py` 的 `SCREEN_MODEL`），但示例模板**没有预置**这个名字。如果你直接使用默认键，需要在 `models.json` 里添加名为 `deepseek-flash` 的条目；或者运行时显式传 `--screen-model` / `--model` 指定模板里的键。

### 1.2 字段速查

以下均以 `credentials_manage/model_config.py`、`utils/agent/agents.py`、`utils/agent/batch_inference.py`、`utils/agent/temperature_policy.py`、`annotate/prompt_cache.py`、`annotate/voting.py` 和模板为准。

#### 必填公开字段

| 字段 | 类型 | 含义与约束 |
| --- | --- | --- |
| `model_name` | 非空字符串 | 实际送给供应商的模型 ID，如 `provider-model-a`、`Qwen/Qwen3.8-27B`。**每个条目必填**。源码在请求处还兼容可选的 `model` 覆盖实际模型标识，但校验仍要求 `model_name` 存在。 |
| `provider` | 非空字符串 | 使用的 SDK / 供应商适配，例如 `deepseek`、`openai`、`openrouter`、`azure_openai`。它影响默认关思考参数、原生 Batch 能力和代理支持；兼容旧名 `model_provider`（但必填校验仍看 `provider`）。 |
| `base_url` | 非空字符串 | API 端点地址。本地 OpenAI 兼容服务通常写 `http://127.0.0.1:8000/v1`；OpenRouter 写对应兼容地址。 |

#### 认证字段

| 字段 | 类型 | 含义与约束 |
| --- | --- | --- |
| `credential` | 字符串或 `null` | **必填**（或旧配置里的明文 `api_key`，但 `models.json` 不允许 `api_key`）。字符串是凭据名，如 `provider_main`；`null` 表示该端点免认证，**只能**用于 loopback（`localhost`、`127.0.0.1`、`::1`、`0.0.0.0`）或启用中的 `local_service`，否则会在 `check` 或真正解析凭据时报错。 |
| `batch.credential` | 字符串或 `null` | 可选，原生 Batch 使用独立凭据时填写；不写则继承顶层 `credential`。 |
| `batch.api_key` | 字符串 | **仅旧 `api_keys.json` 兼容**；`models.json` 里出现会直接报错。若条目已写 `credential`，旧 `batch.api_key` 也会报错，应改为 `batch.credential` 或删除。 |
| `api_key` | 字符串 | **仅旧 `api_keys.json` 兼容**；不能在 `models.json` 中出现，且不能与 `credential` 同时写。 |

另外，`disable_thinking` 这类“透传参数字典”里如果递归出现 `api_key`、`apikey`、`api_secret`、`api_token`、`access_token`、`authorization`、`openai_api_key`、`secret_key`、`client_secret` 等认证字段，加载配置时会直接拒绝——密钥只能通过 `credential` 引用。

#### 请求、缓存与投票选项

| 字段 | 默认值 / 取值 | 说明 |
| --- | --- | --- |
| `timeout` | 默认 `120` 秒，必须是正数 | 单次请求超时。OpenRouter 内部会把秒换算成毫秒；非法值（布尔、负数、0、字符串）启动即报错。 |
| `max_retries` | 默认 `6`，非负整数 | **首次之外**的重试次数（默认最多发 7 次请求）。只重试超时、连接失败、限流与可恢复 5xx；401/403/400/404/422 等配置错误不重试。SDK 自带重试已显式关闭，统一由业务层重试。 |
| `retry_backoff_seconds` / `retry_backoff_max_seconds` / `retry_jitter_seconds` | 默认 `1.0` / `60.0` / `0.5` | 可选，微调重试退避与随机抖动，必须是正数。 |
| `voting_weight` | 默认 `1`，必须为 `>= 1` 的整数 | 仅 `annotate --models A B ...` 多模型加权投票使用。字符串、布尔、0、负数、小数都会报错。模板中 `model-a` 设为 2、`model-b` 设为 1。 |
| `temperature` | 顶层数值；**默认不发送** | 由全局开关 `config.LLM_TEMPERATURE_ENABLED` 控制，默认 `False`。详见 [第 5 节](#5-temperature-默认策略)。 |
| `proxy` | 省略 / `"env"` / `true`：沿用环境代理；`false` / `"none"` / `"off"` / `"direct"`：直连；`"http(s)://..."` / `"socks5://..."`：显式代理 | 显式直连或显式代理只支持 `openai`、`azure_openai`、`deepseek`；其他 provider（如 `openrouter`）写显式代理会在启动时报错，只能省略或 `env`。错误信息不会回显代理 URL。 |
| `prompt_cache` | 默认 `"auto"`；可写 `"explicit"`、`"off"` / `"implicit"` / `false` | 控制是否注入显式缓存断点。受全局 `config.PROMPT_CACHE_ENABLED` 总开关约束：总开关关闭时一律不注入。`auto` 只按实际模型标识识别 Claude 与 `PROMPT_CACHE_QWEN_EXPLICIT_MODELS` 白名单中的千问，不会因为名字含 `qwen` 就给本地 Qwen 加字段。 |
| `disable_thinking` | 对象，缺省按 provider 取默认 | 传给模型的“关闭思考模式”参数集合，整体覆盖 provider 默认值（空对象 `{}` 表示显式不补参数）。`deepseek` 默认 `{"extra_body": {"thinking": {"type": "disabled"}}}`；`openrouter` 默认为空；`openai` 等其他 provider 没有默认值，若要结构化输出需自行填写。模板中本地模型和千问条目使用 `{"extra_body": {"chat_template_kwargs": {"enable_thinking": false}}}` 或 `{"extra_body": {"enable_thinking": false}}`。 |
| `structured_output` | 默认：`openrouter -> "provider"`，其余 `"tool"`；可显式写 `"provider"` 或 `"tool"` | 结构化输出走原生 JSON Schema（`ProviderStrategy`）还是强制工具调用（`ToolStrategy`）。非 `tool`/`provider` 值会报错。 |
| `batch` | `false` 或对象 | 关闭/配置原生 Batch API。对象可含 `enabled`、`protocol`（`openai` / `openrouter`）、`completion_window`（默认 `24h`；OpenRouter 只接受 `24h`）、`base_url`、`model`、`credential`、`reason`。不写时：`provider` 为 `openai`/`openrouter` 默认启用原生 Batch；其他 provider 默认关闭（除非显式配置）；启用中的本地服务默认关闭；匿名 loopback 端点默认关闭。 |
| `screen_batch_size` / `screen_workers` | 可选整数 | `extract` / `replace` 的 LLM 筛选批大小与并发线程数，按模型覆盖全局默认；命令行显式参数优先级最高。 |
| `local_service` | 省略 / `false` / 对象 / `true` | 配置本地推理服务自动启停，详见 [`../model_config/LOCAL_MODEL_SERVICE.md`](../model_config/LOCAL_MODEL_SERVICE.md)。不写、`false` 或 `{"enabled": false}` 都按远程 API 处理。 |

### 1.3 模板示例（节选）

复制模板后大致会看到这些结构；`model-a`、`model-b`、`local-qwen` 等是模板里的实际键名：

```json
{
  "model-a": {
    "model_name": "provider-model-a",
    "provider": "deepseek",
    "base_url": "https://example.invalid/v1",
    "credential": "provider_main",
    "temperature": 0,
    "proxy": "env",
    "timeout": 120,
    "max_retries": 6,
    "voting_weight": 2,
    "prompt_cache": "auto"
  },
  "model-b": {
    "model_name": "provider-model-b",
    "provider": "deepseek",
    "base_url": "https://example.invalid/v1",
    "credential": "provider_main",
    "temperature": 0.3,
    "proxy": false,
    "timeout": 120,
    "max_retries": 6,
    "voting_weight": 1
  },
  "local-qwen": {
    "model_name": "Qwen/Qwen3.8-27B",
    "provider": "openai",
    "base_url": "http://127.0.0.1:8000/v1",
    "credential": null,
    "temperature": 0,
    "proxy": false,
    "timeout": 600,
    "max_retries": 6,
    "batch": false,
    "disable_thinking": {
      "extra_body": {
        "chat_template_kwargs": {
          "enable_thinking": false
        }
      }
    },
    "local_service": {
      "enabled": true,
      "service_dir": "~/model_service",
      "start_command": ["bash", "service.sh", "start", "--wait"],
      "stop_command": ["bash", "service.sh", "stop"],
      "status_command": ["bash", "service.sh", "status"]
    }
  },
  "openrouter-batch": {
    "model_name": "provider-model-c",
    "provider": "openrouter",
    "base_url": "https://example.invalid/api/v1",
    "credential": "openrouter_main",
    "timeout": 120,
    "max_retries": 6,
    "batch": {
      "enabled": true,
      "protocol": "openrouter",
      "completion_window": "24h",
      "credential": "openrouter_batch"
    }
  }
}
```

注意：

- `https://example.invalid/...` 是保留示例域名，不是真实服务；实际使用时换成自己的端点。
- `provider_main`、`openrouter_main`、`openrouter_batch` 都只是**凭据名占位符**，真实值要通过 `python credentials_manage set <凭据名>` 或环境变量提供。
- 本地服务的 `service_dir` 示例 `~/model_service` 只是模板占位路径，必须改成你机器上 `service.sh` 所在目录；仓库配置默认值 `/home/qinyuhang/model_service` 也只是某台机器上的默认值，不是通用前置条件。

---

## 2. 凭据解析规则与命名约定

### 2.1 解析优先级：环境变量 > Keyring > 报错

创建客户端调用 `resolve(name)` 时，顺序固定：

1. **环境变量** `LOCATION_AUTO_ANNOTATION_LLM_KEY_<大写凭据名>`（例如 `provider_main` 对应 `LOCATION_AUTO_ANNOTATION_LLM_KEY_PROVIDER_MAIN`）。设置且非空即生效，**优先于 Keyring**。
2. **系统 Keyring** 中服务名 `location_auto_annotation/llm/<凭据名>`、用户名固定 `api_key` 的条目。
3. 两者都没有：抛出 `CredentialMissing`，提示运行 `set <凭据名>` 或设置对应环境变量——不会静默用空字符串发请求。

特殊情况：

- `"credential": null` 且端点合法（loopback 或启用中的 `local_service`）时，不需要密钥，传给 SDK 的占位值是 `"EMPTY"`；非本机端点写 `null` 会在检查/加载阶段报错。
- 旧明文配置只有 `api_key` 时仍兼容读取并提示迁移，但仅限旧配置文件路径；新 `models.json` 不允许。

### 2.2 凭据名规则

- 长度 1–64，必须以**小写字母**开头，其余只能是**小写字母、数字、下划线**：`^[a-z][a-z0-9_]{0,63}$`。
- 例如 `provider_main`、`deepseek_main`、`qwen_main` 合法；`DeepSeek`、`my-key`、`中文`、`aé` 不合法。
- 环境变量名固定为 `LOCATION_AUTO_ANNOTATION_LLM_KEY_` + 大写凭据名。
- 密钥值会去掉首尾空白，不能为空、不能含换行，长度上限 4096 字节；错误信息只含凭据名，绝不回显密钥值。

### 2.3 Keyring 存储与旧兼容

- 每个凭据一个服务名：`location_auto_annotation/llm/<凭据名>`，用户名固定 `api_key`。
- Keyring 没有跨平台枚举接口，所以另存一份索引 `location_auto_annotation/credentials`（用户名 `__index__`），供 `list` / `check` 展示；索引丢失不影响按名读写。
- 旧命名空间 `direction-verb-extraction/llm/*` 和旧索引 `direction-verb-extraction/credentials` 仍会被读取：首次按名读到旧条目时会自动搬到新命名空间、更新索并且尽量删除旧条目，同时在 stderr 提示一次；正常无需手工操作。
- 旧环境变量前缀 `SPACE_LLM_KEY_<大写凭据名>` 仍可读取并提示改名；程序不会替你改 shell 配置，写侧只用新前缀。

### 2.4 哪些系统后端会被接受

- 支持：Windows 凭据管理器、macOS 钥匙串、Linux 桌面的 Secret Service / KWallet（`keyring` 库的 ChainerBackend 也可用，但会逐个检查子后端）。
- **拒绝不安全后端**：`keyrings.alt` 的明文/加密文件后端、`NullKeyring`、`FailKeyring` 等都会被视为“没有安全存储”并报错，宁可失败也不悄悄把密钥写到用户目录普通文件里。
- 没有桌面环境的 Linux 服务器或容器：不要依赖 Keyring，改用环境变量；也可以用 `migrate --config-only --apply` 只生成 `models.json`（不加 `--apply` 只预演、不写盘），再按提示设置环境变量。

---

## 3. 命令行手册

命令入口：`python credentials_manage <子命令>`，等价于 `python -m credentials_manage <子命令>`（在仓库根目录执行）。全局可用 `--debug`（放在子命令前后均可）查看 traceback。

输出约定：

- 表格、结果走 stdout；警告与错误走 stderr。
- **除 `show --reveal` 和 `export`（写入明确确认的文件）外，任何命令都不打印真实密钥。**
- 退出码：`0` 成功；`1` 凭据缺失或检查不通过；`2` 参数/配置错误；`3` 系统凭据后端不可用；`4` 迁移/导入冲突或部分失败；`130` 被 Ctrl-C 中断。

### 3.1 `set`：保存密钥到系统凭据管理器

```bash
# 交互式输入（隐藏输入；两次确认，不一致允许重来一次）
python credentials_manage set provider_main

# 已存在时跳过确认直接覆盖
python credentials_manage set provider_main --force

# 非交互环境从标准输入读一行（自动化用，不交互确认）
printf '%s' "$MY_KEY" | python credentials_manage set provider_main --stdin
```

- 写入后会回读校验，防止“返回成功但后端没保存”。
- 首次创建或覆盖都需要安全后端可用；后端不可用返回退出码 `3`，并在 stderr 提示改用环境变量。

### 3.2 `list`：总览配置引用与索引里的凭据

```bash
python credentials_manage list
python credentials_manage list --json
python credentials_manage list --config model_config/models.example.json
```

- 合并当前模型配置引用到的凭据名（含 `batch.credential`）与 Keyring 索引中的名字。
- 显示名称、是否已配置、来源（`env` / `keyring` / `none` / `backend-unavailable`）以及被几个模型引用；不缺项时不会读密钥值。
- `--config` 可指定其他配置路径；默认优先 `model_config/models.json`，不存在时回退 `api_keys.json`。
- 配置里仍有明文 `api_key` 的模型会单独告警，但不显示其值。

### 3.3 `show`：查看单个凭据的状态与掩码

```bash
python credentials_manage show provider_main
python credentials_manage show provider_main --source keyring
python credentials_manage show provider_main --reveal   # 仅交互终端，需输入 yes 确认
```

- 默认 `--source effective`：按“环境变量优先”解析实际生效值；`--source keyring` 只看 Keyring 里保存的值（若环境变量也存在会附说明，提醒运行时仍以环境变量为准）。
- 显示名称、来源、长度、掩码（前 4 后 4；长度不超过 8 时全部用 `*`）。
- `--reveal` 在非交互环境（管道、CI、重定向）会直接拒绝，避免明文进脚本日志；交互环境也需确认。

### 3.4 `check`：预检凭据是否齐全

```bash
# 检查配置里引用到的全部凭据
python credentials_manage check --all

# 检查单个模型（含配置字段合法性、credential: null 是否合法）
python credentials_manage check --model model-a
python credentials_manage check --model openrouter-batch --batch

# 直接检查若干凭据名
python credentials_manage check provider_main openrouter_batch

# 也可以指定另一份配置
python credentials_manage check --all --config model_config/models.example.json
```

- 缺凭据返回退出码 `1`；配置非法、模型不存在、`credential: null` 指向非本机端点等返回 `2`。
- `--model` 配合 `--batch` 检查 `batch.credential`（不写则继承顶层凭据）。
- `credential: null` 的本机/本地服务模型会打印 `[OK] ... 不需要密钥`。
- 只要环境变量已经提供有效值，就不会再探测 Keyring，避免 macOS 弹钥匙串授权框或无桌面环境下误报。

### 3.5 `backend`：查看系统凭据后端

```bash
python credentials_manage backend
python credentials_manage backend --json
```

输出平台、后端类名、模块、是否可用、不可用原因与平台建议。后端不可用返回退出码 `3`。

### 3.6 `delete`：删除 Keyring 里的凭据

```bash
python credentials_manage delete provider_main
python credentials_manage delete provider_main --yes   # 非交互环境必须显式加 --yes
```

- 会同时删除新、旧命名空间里的同名条目，避免旧条目下次读取时“复活”；并清理残留索引。
- 会提示哪些模型仍在引用该凭据；**环境变量无法通过此命令删除**，如果同名环境变量还在，运行时仍会使用它。
- 非交互环境不带 `--yes` 会拒绝执行（退出码 `2`）。

### 3.7 `migrate`：从旧明文 `api_keys.json` 迁移

默认只预演、不写任何东西；确认计划后再加 `--apply`：

```bash
python credentials_manage migrate
python credentials_manage migrate --apply

# 指定旧配置来源（可重复，第一个为主源，后续源同名模型不覆盖主源）
python credentials_manage migrate --from model_config/api_keys.json --from model_config/api_keys-old.json

# 自定义 provider/旧配置名到凭据名的映射
python credentials_manage migrate --map my_mapping.json --output model_config/models.json --apply
```

- 默认源：`model_config/api_keys.json` 与 `model_config/api_keys-old.json`（取存在的文件）；默认输出 `model_config/models.json`。
- 自动推导凭据名：按 `provider` 小写、把非 `[a-z0-9_]` 替换为下划线并规范为合法名（例如 `openai` -> `openai`）；同一密钥值跨条目复用同一凭据名；同一 provider 出现不同密钥时依次编号；`--map` 可显式指定（JSON 对象：`{"provider 名或旧配置名": "凭据名"}`）。
- 批处理独立密钥得到 `<主凭据名>_batch`；与主密钥同值时省略 `batch.credential` 让它继承。
- 本机端点的空值/占位符会按免认证处理；远端端点遇到空值或 `REPLACE_WITH_...` 这类占位符时不会写入 Keyring，而是标为“待补密钥”，提示后续用 `set` 或环境变量补上。
- 报告里会列出每个模型的迁移动作（迁移、共用、批处理、免认证、待补密钥、保持原样、跳过）、共用关系、冲突和警告。
- `--apply` 的安全保证：先校验并写入 Keyring，逐条回读成功后才用临时文件 + 原子替换写出 `models.json`；任何一步失败都不写配置。Keyring 里已有**同名不同值**时默认拒绝，需 `--overwrite`；输出文件已存在默认拒绝，也需 `--overwrite`。
- 默认如果存在无法完整迁移的条目（缺密钥、被跳过），拒绝写出配置；确认可以丢弃这些模型时加 `--allow-partial`（生成的配置不含它们）。
- `--config-only`：需与 `--apply` 连用才写出配置（不带 `--apply` 仍只预演、不写任何文件）；与 `--apply` 连用时只写配置、不写 Keyring，并列出后续需要设置的环境变量名，适合无桌面后端的环境。
- 迁移不会自动删除旧的 `api_keys.json`；确认新配置能正常跑通后，请自行妥善清理旧明文文件，避免残留。

### 3.8 `export` / `import`：跨机器备份与批量导入

导出文件格式为版本 1 的 JSON：

```json
{
  "version": 1,
  "credentials": [
    { "name": "provider_main", "value": "<明文密钥>", "source": "keyring" }
  ]
}
```

```bash
# 导出当前模型配置引用到的凭据（默认取运行时生效值：环境变量优先）
python credentials_manage export --output /path/outside/repo/keys.json

# 只取 Keyring 中保存的值；非交互环境需显式 --yes
python credentials_manage export --output /path/outside/repo/keys.json --source keyring --yes

# 导入：先预演，再正式写入系统 Keyring
python credentials_manage import /path/outside/repo/keys.json --dry-run
python credentials_manage import /path/outside/repo/keys.json --yes
python credentials_manage import /path/outside/repo/keys.json --force --yes
```

**导出行为：**

- 只导出当前配置引用到的凭据（主 `credential` 与 `batch.credential`），按名称去重排序；有任何引用缺失就整批拒绝，不生成残缺备份。
- `--source effective`（默认）优先取环境变量，否则取 Keyring；`--source keyring` 只取 Keyring 里保存的值。
- 输出路径必须**不存在**、父目录必须已存在；拒绝 `-`、目录、符号链接、特殊文件以及 `models.json` / `api_keys.json` 所在位置；不会覆盖已有文件。
- 安全写入：POSIX 权限设为 `0600`；Windows 会尽量用 `icacls` 收紧 ACL，若无法确认会打印警告但仍提示你放到仅本人可访问的目录（同时有最大 1 MiB 限制）。
- 导出文件含**全部明文密钥**：务必保存在仓库外或加密卷，不要提交、同步或分享，导入后及时删除。`--yes` 只用于脚本自动化，执行前确认目标路径。

**导入行为：**

- 严格校验文件：普通文件（非符号链接/目录）、不超过 1 MiB、UTF-8、顶层只允许 `version` 和 `credentials`、`version` 必须为整数 `1`、条目只允许 `name` / `value` / `source`（`source` 可为 `env` / `keyring` / `file`，缺省 `file`），凭据名与值都要通过校验，名称不能重复。
- **只写系统 Keyring**，不修改 `models.json`、环境变量或 shell 配置。
- 写入计划：同名不存在为“新增”；同名同值直接“跳过”；同名不同值默认记为冲突并**整批拒绝**，确认覆盖加 `--force`；写入前会复检计划阶段看到的值，若期间被其他进程改过会取消并报错（退出码 `4`）。
- 若同名环境变量存在，会警告“导入的 Keyring 值不会立即生效”（环境变量仍优先）。
- 批量写入通过用户级文件锁串行化（等待超过 60 秒报错），逐条写入并回读校验，任何失败（包括 Ctrl-C）都会尽量回滚已写入条目和索引；回滚失败会明确列出受影响的凭据名。
- `--dry-run` 只校验并展示计划，不写入任何凭据；非交互环境正式导入必须加 `--yes`。

### 3.9 无桌面环境的推荐用法

Linux 服务器、Docker、CI 等没有 Secret Service 的环境里，Keyring 后端可能不可用，`set`、`import`、`migrate --apply`（非 `--config-only`）无法保存密钥。此时：

```bash
# 每个需要的凭据设置一个环境变量（名称按大写凭据名推导）
export LOCATION_AUTO_ANNOTATION_LLM_KEY_PROVIDER_MAIN="你的真实密钥"
export LOCATION_AUTO_ANNOTATION_LLM_KEY_OPENROUTER_BATCH="另一个密钥"

python credentials_manage backend     # 查看后端状态（不可用时返回 3）
python credentials_manage check --all # 已由环境变量提供也算通过
```

- 环境变量不会被写进仓库或结果文件；注意不要在共享终端、脚本或日志中回显其值。
- 如果已有旧配置，可先 `python credentials_manage migrate --config-only` 预演，确认计划无误后再运行 `python credentials_manage migrate --config-only --apply` 生成 `models.json`，它会列出需要设置的环境变量名。
- 本地模型服务启动子进程时，会自动从子进程环境里剔除本项目的凭据环境变量（新旧前缀都剔除），避免服务脚本或其子进程拿到 API 密钥。

---

## 4. 在流水线命令中怎么传模型

所有阶段里的 `--model`、`--models`、`--screen-model` 以及 `pipeline.py` 的 `--extract-model` / `--replace-model` 等，传的都是 `model_config/models.json` 的**顶层键**。例如配置里有 `"model-a"` 条目：

```bash
# extract 筛选
python -m extract data/raw.jsonl --corpus-type localization -t results -o location_corpus --screen-model model-a

# replace 双侧检查
python -m replace --corpus results/location_corpus.jsonl --corpus-type localization --out-file results/location_pairs.jsonl --model model-a

# annotate 多模型投票（权重来自各条目的 voting_weight）
python -m annotate --graph pair --corpus results/location_pairs.jsonl --corpus-type localization --models model-a model-b --limit 100 --batch off

# evaluate 评测
python -m evaluate --corpus results/location_annotated.jsonl --corpus-type localization --models model-a --step 0 --limit 100 --batch off
```

- 默认模型键是 `deepseek-flash`（`extract --screen-model` 的默认值）；示例文件未预置该键，请自行在 `models.json` 添加同名条目，或在命令行显式传入你定义的键。
- 离线预览提示词（如 `python -m annotate ... --print-prompt`）不读密钥、不需要凭据齐全。
- 各阶段参数细节见 [`../extract/README.md`](../extract/README.md)、[`../replace/README.md`](../replace/README.md)、[`../annotate/README.md`](../annotate/README.md)、[`../evaluate/README.md`](../evaluate/README.md)、[`../pipeline/README.md`](../pipeline/README.md)。

---

## 5. `temperature` 默认策略

- 唯一总开关是 [`utils/settings/config.py`](../../utils/settings/config.py) 的 `LLM_TEMPERATURE_ENABLED`，**默认 `False`**。
- 关闭时：同步请求、原生 Batch、批处理回退**都不发送 `temperature`**；模型配置里写了也忽略，`disable_thinking` / `extra_body` / `model_kwargs` / headers 等容器里的同名字段也会被清理，防止绕过开关。这是为了跨厂商统一口径，避免不同模型对默认温度/固定温度/不支持字段的差异污染实验。
- 打开（改为 `True`）时：只读取模型条目**顶层的 `temperature`**；`0` 会如实发送；缺失或非法时向 stderr 告警一次并省略该字段，请求照常继续，**不会补默认值**。
- 不提供模型级或命令行覆盖；`pipeline` 子进程也读取同一个开关。

---

## 6. 与本地模型服务的衔接

本地部署的 OpenAI 兼容模型通常免认证，在对应模型条目里写 `"credential": null` 并加 `local_service` 块即可。完整生命周期、命令与排错见 [`../model_config/LOCAL_MODEL_SERVICE.md`](../model_config/LOCAL_MODEL_SERVICE.md)。这里只提和凭据配置相关的要点：

- `local_service` 自动启停仅支持 POSIX，且只挂在 `extract`、`replace`、`extract.llm_screen.rescreen`；在 `annotate` / `evaluate` 中使用本地模型需要自己先启动服务。
- 本地服务不鉴权时 `credential: null` 合法（因为指向本机或声明了 `local_service`）；如果本地服务要求鉴权，就写一个凭据名并 `set` 到 Keyring。
- 本地服务默认不走原生 Batch（`batch` 未写时默认关闭）；模板显式写了 `"batch": false` 更清楚。
- 本地条目里的 `service_dir` 是模板/配置示例，必须改成你自己的服务目录，不能把默认的 `/home/qinyuhang/model_service` 当成所有环境都存在。

---

## 7. 常见问题与排错

| 现象 | 原因与处理 |
| --- | --- |
| `找不到模型配置文件 .../model_config/models.json` | 还没从 `models.example.json` 复制；按提示建立 `models.json`，或用 `--config` 指定其他路径。 |
| `模型配置中没有找到 'xxx' 的配置` | 命令传的是模型配置键，不是 `model_name` 或凭据名；用 `python credentials_manage list` / 查看 `models.json` 顶层键。 |
| `既没有 credential 也没有 api_key` | 新配置必须写 `"credential": "凭据名"`；免认证本机端点写 `"credential": null`。 |
| `在公开配置里写了明文 api_key` | `models.json` 是可入库文件，禁止明文；删掉 `api_key`，改成 `credential` 并 `set` 密钥，旧配置可先 `migrate --apply`。 |
| `credential: null 但端点不是本机` | `null` 只允许 loopback 或启用中的 `local_service`；远端端点必须配置凭据名。 |
| `没有找到凭据 'xxx'` / `check` 返回 1 | 运行 `python credentials_manage set xxx`，或设置环境变量 `LOCATION_AUTO_ANNOTATION_LLM_KEY_XXX`。 |
| `当前 Keyring 后端 ... 不是安全的系统凭据库` / `backend` 返回 3 | 当前环境只有明文/Null/Fail 后端或无桌面服务；改用环境变量，或 `migrate --config-only --apply` 只写配置（不加 `--apply` 仅预演）。 |
| 明明 `set` 了但运行时用的还是旧密钥 | 检查是否设置了同名环境变量，优先级是环境变量 > Keyring；`show <名>` 可看实际来源，`--source keyring` 看 Keyring 保存值。 |
| 导入报“同名不同值，整批拒绝” | 确认要覆盖时加 `--force`；不想覆盖就修改导出文件或先删除/改名冲突凭据。导出目标已存在时不会覆盖，请换一个新文件名。 |
| `grep`/日志里担心密钥泄漏 | 所有 CLI 命令默认不打印密钥；运行期解析过的密钥只在内存里用于脱敏兜底，结果文件和缓存身份不保存密钥；仍请勿手工把密钥写进配置、命令历史或导出文件。 |
| 旧 `SPACE_LLM_KEY_*` 或旧命名空间提示 | 按 stderr 提示改成 `LOCATION_AUTO_ANNOTATION_LLM_KEY_*` 即可；Keyring 旧命名空间首次读取会自动搬迁。 |
