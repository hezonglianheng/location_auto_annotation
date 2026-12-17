# 本地小模型服务接入说明

[返回项目说明](../../README.md) · [文档导航](../../README.md#文档导航)

`extract`（语料提取）、`replace`（句对替换）以及补判入口 `extract.llm_screen.rescreen` 的 LLM 筛选，除了远程 API，也支持**本地部署的 OpenAI 兼容模型服务**。有两种使用方式：

- **远程 API**：保持原有 `model_config/models.json` 配置，不启动任何本地进程；
- **本地模型**：在模型条目里加 `local_service` 块后，程序在需要时自动拉起你的本地服务，就绪后连接，并在程序退出（含异常、Ctrl-C、`SIGTERM`）时关闭**本次由程序启动的**服务；如果服务本来就在运行，只连接、不关闭。

生命周期实现在 [`extract/llm_screen/local_model_service.py`](../../extract/llm_screen/local_model_service.py)；`replace` 通过同一个模块复用，不各写一套。

> **范围先划重点**
>
> - 本地服务生命周期管理目前**只支持 POSIX**（Linux / macOS 等）；Windows 调用 `ensure_started` 会直接报错。
> - 自动启停只挂在 `extract`、`replace` 与 `extract.llm_screen.rescreen` 三个入口上；在 `annotate`、`evaluate` 里使用同一个本地模型时，请**自行先启动服务**（或手动用 `service.sh` 管好）。
> - `local_service` 里的 `service_dir` 例子只是占位符：模板示例用 `~/model_service`，代码里的 `config.LOCAL_MODEL_SERVICE_DIR` 默认 `/home/qinyuhang/model_service` 也只是某台机器上的值。**必须在自己的配置里填成你机器上真实的服务目录**，相对路径按仓库根目录解析。

---

## 1. 配置本地模型

在 `model_config/models.json` 中增加一个模型条目（也可以复制 [`model_config/models.example.json`](../../model_config/models.example.json) 里的 `local-qwen`）：

```json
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
    "extra_body": {"chat_template_kwargs": {"enable_thinking": false}}
  },
  "local_service": {
    "enabled": true,
    "service_dir": "~/model_service",
    "start_command": ["bash", "service.sh", "start", "--wait"],
    "stop_command": ["bash", "service.sh", "stop"],
    "status_command": ["bash", "service.sh", "status"]
  }
}
```

字段含义与注意点：

- **模型键与地址**：`"local-qwen"` 是模型配置键，命令行 `--screen-model local-qwen` / `--model local-qwen` 传的是它。`base_url` 是唯一的模型请求地址来源，例如 `http://127.0.0.1:8000/v1`。
- **健康检查地址**：由 `base_url` 自动推导——去掉末尾 `/v1` 再拼 `/health`，例如 `http://127.0.0.1:8000/v1` -> `http://127.0.0.1:8000/health`，`http://127.0.0.1:8000/api/v1` -> `http://127.0.0.1:8000/api/health`。也可以用 `local_service.health_url` 显式指定，或用 `health_path` 改路径（默认 `/health`）。
- **`service_dir`**：本地服务代码目录（内含 `service.sh`）。支持 `~` 展开；相对路径按项目根目录解析。只有真正需要启动服务时才检查目录存在；如果服务已经健康运行或模型条目没有 `local_service`，不会因为目录不存在而失败。默认 `config.LOCAL_MODEL_SERVICE_DIR` 是 `/home/qinyuhang/model_service`，**不是通用前置条件**，请按自己机器填写。
- **`local_service` 如果也写了 `base_url`**：必须与模型条目顶层 `base_url` 一致（忽略末尾斜杠），否则启动配置解析即报错。
- **关闭自动管理**：不写 `local_service`、写 `false` 或写 `{"enabled": false}`，都按远程 API 处理，不启动/关闭任何进程。
- **认证**：`provider` 用 `openai` 即可对接 vLLM 的 OpenAI 兼容接口。免认证本地服务写 `"credential": null`（显式声明“该端点不需要密钥”；`null` 只允许本机端点或启用中的 `local_service`）。如果本地服务要求鉴权，就填一个凭据名，再用 `python credentials_manage set <凭据名>` 把密钥存进系统 Keyring；具体见 [`../credentials_manage/README.md`](../credentials_manage/README.md)。
- **`temperature` 默认不传**：`config.LLM_TEMPERATURE_ENABLED` 默认 `False`，示例里的 `"temperature": 0`（以及 `disable_thinking` 里的同名字段）都不会发给接口。需要按配置调温时把它改为 `True`；此时配置缺 `temperature` 会在 stderr 告警一次并省略该字段，不会补默认值。
- **`disable_thinking`**：`utils.agent.agents.get_model` 的必填兼容项——筛选走 `ToolStrategy` 结构化输出，会要求关闭思考模式。若本地模型需要别的关闭参数，按 [`utils/agent/agents.py`](../../utils/agent/agents.py) 的 provider 约定填写；也可以把 `"structured_output": "provider"` 加进该条目，改走原生 JSON Schema。
- **`batch: false`**：本地 vLLM 只有同步 OpenAI 兼容接口，没有 `/files`、`/batches`。源码对启用中的 `local_service` 已经默认关闭原生 Batch，但显式写 `"batch": false` 更清晰。
- **`proxy: false`**：本地回环请求一般不希望被环境变量代理绕走；健康检查本身会强制直连，模型请求的代理策略由条目里的 `proxy` 控制。

### `local_service` 可用字段与默认值

默认值集中在 [`utils/settings/config.py`](../../utils/settings/config.py) 的 `LOCAL_MODEL_SERVICE_*`，模型条目里可以逐项覆盖：

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | 块存在时默认 `true` | 布尔值；`false` 等同于不启用。 |
| `service_dir` | `config.LOCAL_MODEL_SERVICE_DIR`，值为 `/home/qinyuhang/model_service` | 服务目录（务必按自己环境修改）；`~` 展开，相对路径相对仓库根目录解析。 |
| `base_url` | 无 | 可选；若填写，必须与模型条目的 `base_url` 一致。 |
| `health_url` | 由 `base_url` + `health_path` 推导 | 可选，显式覆盖健康检查地址。 |
| `health_path` | `/health` | 推导健康检查地址时使用的路径。 |
| `start_command` | `["bash", "service.sh", "start", "--wait"]` | 在 `service_dir` 下执行；可以是字符串列表或 shell 风格字符串。 |
| `stop_command` | `["bash", "service.sh", "stop"]` | 同上。 |
| `status_command` | `["bash", "service.sh", "status"]` | 状态命令退出码约定：`0` 运行且健康、`1` 进程在但不健康、`3` 未运行。显式写 `null` 表示没有状态命令（见下文所有权判断）。 |
| `pid_file` | `<service_dir>/run/server.pid` | 用于关闭前核对服务代际；相对路径相对 `service_dir` 解析；显式写 `null` 表示没有 PID 文件。 |
| `start_timeout` | `14400` 秒（4 小时） | 启动命令超时；首次启动可能要下载约 55GB 模型，默认给足窗口。 |
| `health_timeout` | `14400` 秒 | 启动命令返回后继续等待 `/health` 就绪的超时。 |
| `stop_timeout` | `90` 秒 | 停止命令超时；超时只告警，不阻断程序退出。 |
| `status_timeout` | `30` 秒 | 状态命令超时。 |
| `extra_env` | `{}`（叠加在 `config.LOCAL_MODEL_SERVICE_EXTRA_ENV` 上） | 启动子进程额外注入的环境变量。 |

运行子进程时的环境细节：

- 自动设置 `STARTUP_TIMEOUT=<start_timeout 取整>`（`extra_env` 可覆盖），与脚本自己的等待窗口对齐。
- 自动把本地回环地址（`127.0.0.1`、`localhost`、`::1`、`[::1]`）补进 `NO_PROXY`/`no_proxy`，避免 `service.sh` 用 `curl` 等检查健康时被环境代理绕走。
- 会从子进程环境里剔除本项目的凭据环境变量（`LOCATION_AUTO_ANNOTATION_LLM_KEY_*` 与旧 `SPACE_LLM_KEY_*`），避免服务脚本及其子进程拿到 API 密钥；其他用户环境变量保留。
- 默认 `service.sh` 使用内部环境变量 `LOCAL_MODEL_SERVICE_START_RECEIPT` 写回“本次启动还是复用 + PID”的回执，`stop` 前用 `LOCAL_MODEL_SERVICE_EXPECT_PID` 再核对 PID；自定义脚本不需要实现这些也能用，但缺回执时所有权判断会退回状态命令结果。

---

## 2. 怎么运行

以下命令都在仓库根目录执行，并假设已激活项目虚拟环境。

### 2.1 `extract`：使用本地模型做 LLM 筛选

```bash
.venv/bin/python -m extract data/raw.jsonl \
  -f config_files/direction/extract/dependency_rules.json5 \
  -t results -o direction_corpus.jsonl \
  --screen-model local-qwen
```

也可以按配置目录用 `--corpus-type direction` 省略 `-f`；`-t` 输出目录需已存在。`extract` 的 LLM 筛选只在提示语/判据有正文且未被 `--no-llm-screen` 关闭时启用；未启用时不会读本地服务配置，也不会拉起服务。

### 2.2 `replace`：两侧检查复用本地模型

```bash
.venv/bin/python -m replace \
  --corpus results/direction_corpus.jsonl \
  --corpus-type 趋向动词 \
  --model local-qwen
```

`replace` 的自动启停包住可选的 `warm` 与全部替换检查；传 `--no-llm` 或筛选器未启用时同样不读本地服务配置、不启动进程。

### 2.3 `extract.llm_screen.rescreen`：补判失败条目

```bash
.venv/bin/python -m extract.llm_screen.rescreen \
  results/direction_corpus.jsonl \
  -f config_files/direction/extract/dependency_rules.json5 \
  -o results/direction_corpus.rescreened.jsonl \
  --screen-model local-qwen
```

`rescreen` 也使用 `local_model_service.for_model(...)` 自动复用/启动服务，并只关闭自己拉起的服务。

### 2.4 `annotate` / `evaluate`：请自行启动服务

这两个入口**不会**自动启停本地服务。使用本地模型前，请在仓库根目录先手动启动（`cd` 只发生在子 shell 内，不影响当前仓库目录；请把路径换成你的 `service_dir`）：

```bash
# 先启动（以你的 service_dir 为准，例如 ~/model_service）
bash -c 'cd "$HOME/model_service" && bash service.sh start --wait'

python -m annotate --graph pair --corpus results/direction_pairs.jsonl \
  --corpus-type 趋向动词 --model local-qwen --limit 100 --batch off

python -m evaluate --corpus results/direction_annotated.jsonl \
  --corpus-type 趋向动词 --models local-qwen --step 0 --limit 100 --batch off

# 用完后自行停止
bash -c 'cd "$HOME/model_service" && bash service.sh stop'
```

### 2.5 看到什么日志

启用自动管理时，启动日志会出现类似：

```text
[本地模型服务] 准备本地模型 local-qwen：http://127.0.0.1:8000/v1
[本地模型服务] 服务未运行，开始启动
[本地模型服务] 服务已启动并就绪：http://127.0.0.1:8000/health
...
[本地模型服务] 本地模型服务已关闭
```

如果服务本来就在运行，会看到“服务已在运行，直接连接”或“服务已由其他进程启动并就绪”，退出时不会关闭它。

---

## 3. 生命周期约定与并发

### 3.1 启动前判断：谁启动，谁关闭

- **先访问 `/health`**：已就绪则直接连接，`owned = False`，**不会**在退出时关闭；
- **状态命令显示 `0`（运行且健康）**：再确认一次模型配置的健康检查地址可通过（最多等 10 秒，与 `health_timeout` 取小），避免状态脚本用的 `BASE_URL` 和模型配置的 `base_url` 不一致；通过则直接连接、不关闭。
- **状态命令显示 `1`（进程存在但未就绪）**：等待它启动完成，**不会**关闭；
- **状态命令显示 `3`（未运行）**：本次程序负责启动并关闭；
- **`status_command` 显式设为 `null`**：程序无法知道服务是否由外部启动，会按“本次负责启动并关闭”处理。服务可能由其他任务预先启动时，请保留默认的 `status_command`，或自行提供等价的状态命令。
- **未知状态退出码**：直接报错，并提示检查 `status_command` 或改用 `null`。

### 3.2 退出与失败清理

- 启动命令返回后还会按 `health_timeout` 轮询健康检查，确保“进程已启动”与“模型可连接”不是两件事。
- 启动前就登记 `atexit` 与 `SIGTERM` 处理器（`SIGTERM` 只在主线程安装），避免启动命令可能持续数小时期间被终止却没人关服务。
- 启动失败不会留下半启动状态：本次拉起的服务会被尽力执行 `stop_command`，然后抛出原始错误。
- 正常退出、未捕获异常、Ctrl-C（`KeyboardInterrupt`）与 `SIGTERM` 都会触发关闭；只有 `SIGKILL` 强杀或断电无法执行清理。下一次运行会通过 `/health` 与状态命令重新判断，不会误关仍在运行的服务。
- 如果启动期间通过回执/状态发现服务其实是别人已启动的（`reused`），会撤销临时登记的清理钩子与客户端锁，不关闭对方服务。

### 3.3 多进程并发：最后一个人走再关灯

多个 `extract` / `replace` / `rescreen` 进程可以同时使用同一服务：

- 每个进程先登记共享 `flock` 客户端锁，表示“仍在使用”；启动决策再用独占锁串行化，两个任务同时发现未启动时也只会拉起一份。
- 先启动的任务退出时，先释放自己的共享锁，再尝试非阻塞独占锁：如果可以拿到，说明没有别的客户端，立即执行 `stop_command`；如果还有别的任务在使用，只断开自己、**不立即 stop**，而是安排一个 detached reaper 阻塞在独占锁上，等最后一个任务退出后再关闭服务。
- 服务被人工或其他实例重启/替换时不会误停：默认从 `<service_dir>/run/server.pid` 读取服务 PID（可用 `local_service.pid_file` 覆盖，写 `null` 表示没有 PID 文件）；`service.sh start` 通过回执交给本模块“本次启动/复用 + PID”，`stop` 前再核对 PID。PID 不一致就跳过 stop。
- 锁文件位于系统临时目录，按 `service_dir + base_url` 的哈希区分服务，不会写入被管理的服务目录；无法创建锁时只打日志降级，不阻断跑批。

### 3.4 什么时候完全不碰本地服务

远程模型、`--no-llm-screen`、`--no-llm`、提示语/判据为空导致筛选器未启用时，完全不读本地服务配置，也不启动任何进程。`rescreen` / `replace` 按筛选器是否启用来决定；`extract` 在 LLM 筛选启用时才进入生命周期上下文。

---

## 4. 批处理与并发调优

`extract` / `replace` 的 LLM 筛选本身已经批量：一个请求最多放 `SCREEN_BATCH_SIZE` 条「句子 + 目标词」判定项，再由 `SCREEN_WORKERS` 个线程并发提交；本地 vLLM 用 continuous batching 处理这些并发请求，不需要（也不能）走 [`utils/agent/batch_inference.py`](../../utils/agent/batch_inference.py) 的原生 `/batches` 接口。

模型条目可以按模型覆盖这两个值（CLI 显式参数优先级最高）：

```json
"local-qwen": {
  "screen_batch_size": 20,
  "screen_workers": 8,
  "batch": false
}
```

- `batch: false` 避免 `annotate` / `evaluate` 把本地 vLLM 误当成支持 OpenAI 原生 Batch 的端点；`extract` / `replace` 不走原生 Batch。
- `--screen-batch-size` / `--screen-workers`（`extract`、`rescreen`）与 `--batch-size` / `--workers`（`replace`）可临时覆盖模型配置。
- 不建议盲目增大 batch size：一个请求内的多条结果仍是串行解码，批次越大越容易因个别 `item_id` 缺漏导致整批 `error`。先在固定语料上比较 items/s、输出 token/s、尾延迟和 `invalid_items`，再决定是否调整。
- 服务端可同步实验 `model_service/config.py` 的 `MAX_NUM_SEQS`（8 → 32）和 `MAX_NUM_BATCHED_TOKENS`（8192 → 16384），但不要未实测就改成默认；显存和 KV cache 仍是最先触顶的约束。

---

## 5. POSIX 支持范围与限制

- 生命周期管理只在 POSIX 上可用（内部依赖 `fcntl.flock` 等）；Windows 上只要有条目启用了 `local_service`，`ensure_started` 会直接报错“本地模型服务生命周期管理目前只支持 POSIX”。
- 默认的 `model_service/service.sh` 面向 Linux（使用了 `/proc`、GNU `stat`）；macOS 需要换自定义的 `start_command` / `stop_command` / `status_command`，或自行提供等价的健康检查/PID 机制。
- `service.sh start --wait` 首次启动可能要下载约 55GB 模型，默认等待窗口 4 小时；可用 `local_service.start_timeout` / `health_timeout` 调整（`service.sh` 自己的 `STARTUP_TIMEOUT` 会自动跟随）。
- 生命周期只挂在 `extract`、`replace` 与 `extract.llm_screen.rescreen` 的入口上。`annotate`、`evaluate`、其他脚本即使使用同一个本地模型，也不会替你管理进程。
- 服务目录不存在、服务启动命令失败、健康检查超时、状态命令返回未知退出码，都只在真正需要启动服务时才会暴露；请先确保手动执行 `service.sh status/start` 正常。

---

## 6. 排错清单

| 现象 | 可能原因与处理 |
| --- | --- |
| `本地模型服务目录不存在：...` | `service_dir` 填错，或仍使用默认 `/home/qinyuhang/model_service` / 模板 `~/model_service`。改成真实的 `service.sh` 所在目录；相对路径按仓库根解析。 |
| `状态命令显示服务已就绪，但模型配置的健康检查未通过` | `service.sh` 使用的 `BASE_URL`/HOST/PORT 与模型条目 `base_url` 不一致，或健康地址路径不同。对齐 `base_url` 与 `model_service/config.py`，必要时设置 `local_service.health_url`。 |
| 一直卡在等待健康检查，最后报启动后 `health_timeout` 内未通过 | 首次启动在下载/加载大模型（默认最多等 4 小时）；确认磁盘/显存/模型下载正常，必要时调大 `start_timeout` / `health_timeout`，或通过 `extra_env` 传服务端需要的参数。 |
| 状态命令返回未知退出码 | `status_command` 约定只认 `0`（运行且健康）、`1`（进程在但不健康）、`3`（未运行）。修正脚本返回码，或写 `"status_command": null`（注意之后退出时会按本次负责关闭处理）。 |
| 启动命令返回非零 | 在仓库根目录用子 shell 手动执行同样的 `start_command` 看完整日志，例如 `bash -c 'cd "$HOME/model_service" && bash service.sh start --wait'`（路径按你的 `service_dir` 替换）。 |
| 退出时日志说“已被其他实例替换或停止，跳过 stop” / “跳过 stop” | PID 文件内容与启动回执不一致或 PID 文件缺失，为避免误停新服务而跳过。手动检查服务进程/PID 文件；自定义服务需实现正确的 `pid_file` 或把它设为 `null` 并明确自行管理。 |
| 同时跑两个任务，第一个结束后服务还开着 | 正常并发保护：还有别的任务持有客户端锁时不会立即 stop，会由 detached reaper 等最后一个任务退出后关闭。 |
| `annotate` / `evaluate` 没有自动拉起服务 | 设计如此：这两个入口未挂载生命周期，请先手动 `service.sh start --wait`，结束后自行 stop。 |
| Windows 上报“只支持 POSIX” | 本地服务生命周期管理不支持 Windows；请在 Linux/macOS/WSL 等 POSIX 环境使用，或手动启动服务并把该条目当作普通远程 OpenAI 兼容端点（去掉 `local_service` 块）。 |
| 远程模型没有启动本地服务 | 正常：没有 `local_service`、写 `false` 或 `{"enabled": false}` 都按远程 API 处理；`--no-llm-screen` / `--no-llm` / 筛选器未启用也不会启动。 |
| 本地模型 401/403 或提示缺少密钥 | 本地 vLLM 免认证时应写 `"credential": null`；若确实有鉴权，写凭据名并执行 `python credentials_manage set <凭据名>`，具体见 [`../credentials_manage/README.md`](../credentials_manage/README.md)。 |
| 本地模型报 ToolStrategy / `tool_choice` 相关 400 | 确认条目的 `disable_thinking` 按模型要求关闭思考模式；必要时加 `"structured_output": "provider"` 改走原生 JSON Schema。 |

相关文档：[`../credentials_manage/README.md`](../credentials_manage/README.md)（模型配置与凭据）、[`../extract/README.md`](../extract/README.md)、[`../replace/README.md`](../replace/README.md)、[`../annotate/README.md`](../annotate/README.md)、[`../evaluate/README.md`](../evaluate/README.md)。
