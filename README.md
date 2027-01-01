# wb2api

把 **WorkBuddy** 变成一个只在本机开放的 **OpenAI 兼容接口**（Chat Completions）。

适合已经装有 WorkBuddy、想在其他聊天客户端里使用自己账号的人。整个桥只依赖 Python 标准库，不需要安装任何 pip 包。

> 非官方项目。它通过 WorkBuddy / CodeBuddy 的登录授权和接口转发请求，上游更新后不保证一直可用。请使用你自己的账号，并遵守账号的适用规则。

## 在 DSH 里作为插件安装（0.2.0 起）

同一个仓库现在也是一个 **DeepSeek Harness（DSH）Host 插件包**：装进 DSH 后，它负责启动随包附带的 wb2api 桥，并把桥的模型加进 DSH 的模型选择器；不想用插件、只想单独跑 Python 的人仍可按下面的原步骤使用。

**要求**：DSH `0.3.0-rc.3` 或兼容的 0.3.x；Windows / macOS / Linux 上可用 `python`（3.10+，已在 PATH 中）或 `py -3`。需要你自己的 WorkBuddy 账号，首次使用要完成一次授权。如果 `python` 不在 PATH，可把环境变量 `DSH_WB2API_PYTHON` 设为解释器的绝对路径，或在插件配置里写 `python`。

**安装 GitHub 源**（社区目录收录后也可以直接在插件市场搜 `wb2api` / `WorkBuddy bridge`）：

```sh
dsh plugin --profile <你的 profile 名> add github:9fenyu/wb2api
```

也可以在 DSH 的插件管理里添加这个 GitHub 仓库，或在本地解压后安装这个目录。安装后启用 **WorkBuddy 反代桥（wb2api）** / **WorkBuddy bridge (wb2api)**：

1. 启用插件。它会检查 `http://127.0.0.1:8795`：已有外部 wb2api 就复用且不接管；没有就自己用 Python 启动一份随包的桥，并只会在插件停用时结束自己启动的那份进程。
2. 它把桥注册成 DSH 的模型提供方路由 `wb2api`（界面里显示为 **WorkBuddy (wb2api)**）。首次注册时先列出自带的两个常见模型，桥返回真实 `/v1/models` 后用实际目录更新；所以你的账号有哪些模型，选择器里就出现哪些。
3. 插件在 DSH 的凭据存储里登记 `WB2API_LOCAL_KEY`，值只是本机回环接口用的占位密钥 `sk-wb-local`（或你 `config.json` 里的 `client_key`），**不是** WorkBuddy 账号令牌。真正的账号凭证仍只保存在 `~/.wb2api/credentials.json`。

**第一次在 DSH 里登录**：开一个新会话，让 Agent 调用 `wb2api_login`，或直接说“用 wb2api_login 登录”。工具会返回一条约 10 分钟内有效的授权链接；只在你自己的浏览器里用本人的 WorkBuddy 账号确认。链接等同于临时登录凭据，会出现在这次会话记录里，不要截图或转发给别人。确认后，选择器里 **WorkBuddy (wb2api)** 路由下的模型就可以用了；可用 `wb2api_status` 看登录状态、用 `wb2api_models` 看/刷新模型目录。

| 工具 | 作用 |
| --- | --- |
| `wb2api_login` | 发起一次 WorkBuddy 授权并返回授权链接；已有登录流程在等待时返回原链接。 |
| `wb2api_status` | 看本地桥是否在线、是外部复用还是插件启动、有没有凭证、当前公布哪些模型。不返回任何令牌。 |
| `wb2api_models` | 用本机占位密钥向桥查询实际可用的模型 ID，并刷新 DSH 里的模型目录。 |

**插件相关文件**：`package.json`（`dsh.bundle` 清单）、`cordis.patch.yml`、`index.js`（Host 插件）、`locale/` 和 `icon.svg`。Python 反代本体仍是下面的 `main.py` 等文件。停止/卸载插件会撤回 `wb2api` 路由与三个工具，并结束它自己启动的桥；外部已在运行的实例不受影响。卸载后 `WB2API_LOCAL_KEY` 这个本地占位条目可能还在 DSH 凭据存储里，可在凭据设置里手动删掉。

## 它能做什么

- 在本机提供 `http://127.0.0.1:8795/v1`，接口风格与 OpenAI 一致。
- 支持 `/v1/models`、`/v1/chat/completions`，流式（SSE）和非流式都可以。
- 支持 `tools` / `tool_calls`、`reasoning_content` 推理内容、多轮 `messages`。
- 会按模型目录自动适配推理强度、token 上限；部分上游模型会回填 `reasoning_content`。
- 自动续期登录凭证，默认提前 1 小时刷新。

## 它不做什么

- 不是多账号池：本机一个实例对应你自己的一份授权。
- 不提供 `/v1/responses`、`/v1/messages`、`/v1/embeddings`、图片或语音生成接口。仅支持 Responses API 的客户端无法直接使用。
- 不托管到云端，也不会把你的账号发给别人；默认只监听本机回环地址 `127.0.0.1`。
- 不会绕过模型权限：你的账号能用哪些模型，接口只能调用那些。

## 环境要求

- Python **3.10 或更高版本**（Windows 安装时建议勾选 *Add python.exe to PATH*）。
- 可以访问 WorkBuddy 的网络，以及一个你自己的 WorkBuddy 账号。
- Windows、macOS、Linux 均可；一键启动脚本分别为 `.bat` 和 `.sh`。

## 三步开始

以下命令都在解压后的 `wb2api` 目录里执行。Windows 用户可以直接双击相应的 `.bat`。

### 1. 登录自己的账号

双击 `login.bat`，或在终端执行：

```powershell
python main.py login
```

终端会打印一条授权链接，并显示“等待授权……”。把链接复制到浏览器打开，用**你自己的 WorkBuddy 账号**确认授权。链接 10 分钟内有效；过期重新运行即可。成功后终端会显示“登录成功”，凭证保存到你的用户目录。

> 授权链接相当于临时登录凭据，只在自己的浏览器里打开，不要转给别人。

### 2. 启动本地桥

双击 `start.bat`，或在终端执行：

```powershell
python main.py serve
```

保持这个窗口开着。看到服务在 `http://127.0.0.1:8795` 监听即可。首次启动会自动创建本地日志目录。

macOS / Linux：

```sh
sh login.sh
sh start.sh
```

### 3. 自检并试一句

另开一个终端，进入同一目录：

```powershell
python main.py doctor
python main.py models
python main.py chat deepseek-v4.1-flash "你好，做个自我介绍"
```

`doctor` 会显示凭证是否存在、账号、到期时间和模型数量。`models` 打印当前账号可用的模型 ID；实际名字以你那边输出为准，上面的模型 ID 只是示例。

## 接到聊天客户端

在支持“自定义 OpenAI 兼容服务 / Chat Completions”的客户端里新建一个提供商：

| 设置项 | 填写内容 |
| --- | --- |
| Base URL / API 地址 | `http://127.0.0.1:8795/v1` |
| API Key | `sk-wb-local`（默认的本地占位密钥，可改） |
| Model / 模型 | 从 `python main.py models` 或 `/v1/models` 的输出来选 |

`sk-wb-local` 只是**客户端访问本机桥**用的口令，不是你的 WorkBuddy 令牌；真正的账号凭证在 `~/.wb2api/credentials.json`，不会发给客户端。

如果客户端使用系统代理，请把 `127.0.0.1`、`localhost` 加入直连/绕过列表，否则本机请求可能被代理带走。

## 直接用 HTTP 调用

Windows PowerShell / CMD 建议用 `curl.exe`（不是 PowerShell 的 `curl` 别名）：

```powershell
curl.exe http://127.0.0.1:8795/v1/models -H "Authorization: Bearer sk-wb-local"
```

非流式对话：

```powershell
curl.exe http://127.0.0.1:8795/v1/chat/completions -H "Authorization: Bearer sk-wb-local" -H "Content-Type: application/json" -d "{\"model\":\"deepseek-v4.1-flash\",\"messages\":[{\"role\":\"user\",\"content\":\"你好\"}],\"stream\":false}"
```

流式对话把 `"stream":false` 改成 `"stream":true`，响应为 `text/event-stream`。也支持 `x-api-key` 请求头代替 `Authorization: Bearer ...`。

健康检查不需要密钥：

```powershell
curl.exe http://127.0.0.1:8795/healthz
```

返回里 `credentials: true` 表示已保存登录凭证，`authorized: true` 表示最近一次检查/刷新通过。

## 配置说明

配置文件是同目录的 `config.json`，改完重启本地桥生效。

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `host` | `127.0.0.1` | 监听地址。保持回环地址最安全。 |
| `port` | `8795` | 本地端口；改了以后客户端的 Base URL 也要改。 |
| `client_key` | `sk-wb-local` | 客户端访问本地桥用的占位密钥；可改成自己的随机字符串。 |
| `models_allow` | `[]` | 空数组 = 暴露上游返回的全部可用对话模型；也可填白名单，例如 `["deepseek-v4.1-flash", "glm-5.3-flash"]`。模型名须与 `/v1/models` 一致。 |
| `model_cache_sec` | `300` | 模型目录缓存秒数。 |
| `refresh_lead_sec` | `3600` | 凭证到期前多少秒自动续期；后台默认每 `refresh_check_sec` 秒检查一次。 |
| `refresh_interval_sec` | `0` | 额外按固定间隔续期；`0` 表示不启用。 |
| `request_max_bytes` | `67108864` | 单次请求体上限（64 MiB）。 |
| `desktop_sync` | `false` | 保持 `false`，使用本项目的独立登录。设为 `true` 是实验性的 Windows 桌面镜像模式，不适合普通使用者。 |
| `max_retries` / `backoff` | `2` / `[0.8, 2.0]` | 上游临时错误的重试次数与退避秒数。 |
| `auth_profile` 等 | 见文件 | 上游授权与客户端指纹适配参数，上游未变时不要随意修改。 |

如果把 `host` 改成 `0.0.0.0` 或本机局域网 IP，局域网内知道 `client_key` 的人就能使用你的桥。本项目没有 TLS，也不要把端口映射到公网；确实要在可信局域网共享时，请自设强 `client_key` 并配好防火墙。

## 数据与隐私

凭证和日志都在当前用户的 `.wb2api` 目录，不在项目文件夹里：

| 系统 | 路径 |
| --- | --- |
| Windows | `%USERPROFILE%\.wb2api\credentials.json`、`%USERPROFILE%\.wb2api\bridge.log` |
| macOS / Linux | `~/.wb2api/credentials.json`、`~/.wb2api/bridge.log` |

Windows 首次写入凭证时会用 `icacls` 收紧文件权限；类 Unix 系统使用 `0600` 权限。

不要把 `credentials.json`、旧版 `login_token.json`、浏览器授权链接或带令牌的日志发给任何人，包括以“帮你排查”为由。代码本身不包含任何账号凭证；请求只会发往 `config.json` 中配置的上游地址，以及本机回环服务。日志记录运行信息、耗时/用量信息和上游错误，转发日志前也建议先打开看一眼。

## 使用时要注意的事

1. **同一份凭证只能给一个进程用。** 上游刷新令牌是一次性轮换的。不要同时开两个 wb2api，也不要复制 `~/.wb2api` 给朋友；每个人在自己电脑上运行 `login` 登录自己的账号。
2. **WorkBuddy 桌面端可能和桥互斥。** 在同一个账号上，桥保持登录后，桌面端可能被挤下线，报 `invalid_grant` 或 401。需要同时使用桌面端时，给桥单独登录一个账号；若桌面端已被挤下线，重新登录桌面端即可。不要靠手动复制桌面令牌去续命。
3. **运行中突然 401 / `invalid_grant`。** 常见原因是凭证被另一处用了、过期太久或在上游被撤销。直接重新运行 `python main.py login` 授权即可。
4. **503 `not_logged_in`。** 本机桥还没拿到凭证，先完成登录；用 `python main.py doctor` 看凭证状态。
5. **401 `invalid client key`。** 请求头里的密钥和 `config.json` 的 `client_key` 不一致。
6. **模型不存在或不可用。** 以 `python main.py models` 为准；`models_allow` 填错名字也不会自动变成可用。账号权限和上游模型目录随时可能变化。
7. **端口被占用。** 改 `config.json` 的 `port`，同时更新客户端的 Base URL。
8. **登录链接过期。** 重跑登录命令即可；它不会影响已经保存的旧凭证，直到新授权成功才覆盖。

## 开机自启（可选，仅 Windows）

先确认 `start.bat` 能正常跑通。如果系统 PATH 里有 `pythonw`，可以把 `start-hidden.vbs` 的快捷方式放进启动文件夹：按 `Win + R`，输入 `shell:startup` 回车，把快捷方式放进去。它会在后台运行 `pythonw main.py serve`，日志写入 `%USERPROFILE%\.wb2api\bridge.log`。

如果双击后没有反应，多半是 PATH 里没有 `pythonw`；改用“任务计划程序”开机运行 `start.bat`，或手动启动即可。

## 项目结构

| 文件 | 作用 |
| --- | --- |
| `main.py` | 命令行入口：登录、启动、自检、模型列表、测试对话。 |
| `server.py` | 本地 HTTP 服务：校验访问密钥、路由、模型目录、错误格式。 |
| `upstream.py` | 上游请求构造、SSE 解析、流式转发/非流式聚合、重试。 |
| `sanitize.py` | 消息规范化：把部分客户端专用提示词/指纹还原成普通文本，映射 `developer` 角色。 |
| `creds.py` | 凭证保存、权限收紧、登录状态检查、自动续期。 |
| `wb_atrest.py` | 仅供实验性 `desktop_sync` 使用的可选模块；普通独立登录不会导入它。 |
| `config.json` | 本机配置。 |
| `login.bat` / `start.bat` | Windows 登录与启动脚本。 |
| `login.sh` / `start.sh` | macOS / Linux 启动脚本。 |
| `start-hidden.vbs` | Windows 后台启动的可选脚本。 |

## 常见问题

**需要 `pip install` 吗？** 不需要，只用了 Python 标准库。建议用较新的 Python 3.10+。

**Windows 提示找不到 python？** 重新安装 Python 并勾选 Add to PATH，或者用 `py -3 main.py serve`；两个 `.bat` 会自动优先找 `py -3`。

**这是官方服务吗？** 不是。上游接口、模型名和授权方式可能变化，导致项目某天失效；那时需要更新代码或重新适配。

**朋友能直接用我的桥吗？** 默认不能，服务只监听对方自己的 `127.0.0.1`，而且需要对方登录自己的 WorkBuddy。把它当成本地工具发给朋友即可，不要共享账号凭证。
