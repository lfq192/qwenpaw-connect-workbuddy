# qwenpaw-connect-workbuddy

把本机已登录的 **WorkBuddy** 模型（国内版 / 国际版）接入 **QwenPaw**。移植自
[dingminhua/dsh-connect-workbuddy](https://github.com/dingminhua/dsh-connect-workbuddy)（MIT），
把原 DSH TypeScript 插件中的凭据读取、模型目录/倍率、请求整形、会话身份头和积分查询
搬到了 QwenPaw 的 Provider 插件体系里。

> 风险提示：本插件依赖 WorkBuddy 客户端自身接口（非官方开放 API），上游调整时可能失效；
> 使用可能带来账号或功能受限风险，请自行评估。插件不提供账号、不共享凭据，每次调用
> 都消耗你自己账号的额度。本项目与腾讯、WorkBuddy、QwenPaw 官方均无关联。

## 功能

| 能力 | 说明 |
| --- | --- |
| 双供应商 | 注册 `workbuddy`（国内版）与 `workbuddy-global`（国际版）两个 QwenPaw provider，账号按凭据域隔离 |
| 凭据自动发现 | 只读扫描 WorkBuddy 桌面端 auth 文件（`workbuddy-desktop.info` / `workbuddy-desktop-ai.info` 及同目录备份），不修改桌面端文件 |
| 凭据刷新与自有副本 | 即将过期时调用刷新接口，刷新结果保存到 QwenPaw 插件数据目录的 `vault/`，不写回桌面端 |
| 模型目录 | 读取 `/v3/config`（国内版失败时回退旧 `/v2/enterprises/personal/models`；国际版合并 CLI 与 App 两份目录），模型名显示积分倍率（如 `GLM-5.3 · x0.79`） |
| 推理档位 | 从目录的 `reasoning.supportedEfforts` 映射为 QwenPaw 的思考档位；关闭思考按原插件的拒绝名单做保护 |
| 聊天转发 | 本地 loopback OpenAI 兼容 shim：注入 WorkBuddy 请求头、会话 UUID 三件套、设备派生标识，并做渠道指纹归一化与 11128 兜底重试 |
| 只读积分查询 | `/workbuddy credits [cn|global]` 与 `workbuddy_credits` 工具读取剩余积分，只读不扣费 |
| 其他命令 | `/workbuddy status`、`/workbuddy accounts`、`/workbuddy models [cn|global]` |
| 账号池 | 配置 `pool_enabled: true` 时，请求失败按可重试错误自动切换同区其他账号 |
| 加密凭据 | 检测 `$wbEncrypted` 字段；设置了 `WORKBUDDY_APP_EXECUTABLE`（或自动找到桌面端）时向 App 取密钥解密，否则明确报错而非误报未登录 |
| 生图 / 改图 | `workbuddy_draw_image` 工具：文生图与图生图（`/v2/images/generations`、`/v2/images/edits`），支持本地路径 / file:// / http(s) / data URL 输入，记录实扣积分；**默认关闭**（会真实扣费） |
| 生视频 | `workbuddy_draw_video` 工具：文生视频 / 首尾帧 / 参考素材模式（`/v2/videos/generations` + `/v2/videos/tasks` 轮询），下载到本地 `.mp4`；**默认关闭**（会真实扣费） |
| 联网搜索 | `workbuddy_web_search` 工具与 `/workbuddy search <query>`：走 WorkBuddy 登录态的 `/agenttool/v1/search` 结构化检索 |
| 签到 / 福利 | `/workbuddy checkin [cn\|global]` 每日签到；`/workbuddy benefits [cn\|global]` 查看福利活动；`/workbuddy claim <compensation\|gift> [cn\|global]` 领取权益；配置 `auto_checkin: true` 可在启动时自动签到 |
| 模型繁忙探针 | `/workbuddy busy [cn\|global]` 调用 `/v2/chat/busy` 查看模型实时繁忙程度（国内版提供该接口） |
| 扫码/浏览器登录 | `/workbuddy login [cn\|global]` 获取授权链接，完成后 `/workbuddy login-status <login_id>` 保存凭据到 vault |
| 凭据导入导出 | `/workbuddy export <绝对路径> [cn\|global]`（权限 600，含敏感凭据）与 `/workbuddy import <绝对路径>` |
| CodeBuddy CLI 路线 | 配置 `cli_bridge.enabled: true` 后注册 `codebuddy_ask` 工具与 `/codebuddy` 指令：让本机 CodeBuddy CLI 在指定工作目录跑真实任务；默认只读 `dontAsk`，`--edit` 允许改文件 |
| 本地设置面板 | 插件运行一个本地 HTTP 设置面板（默认 `127.0.0.1:17890`，带访问 token）。`/workbuddy panel` 获取 URL；页面可查看/切换账号、刷新模型目录、查询积分、批量签到、维护账号池/自动签到等设置，设置保存到插件数据目录 `settings.json` |
| 模型可用性实测 | `/workbuddy probe <model> [cn|global] [tokens]` 与设置面板模型页「测试」按钮：发真实体积请求（默认 25k 输入 token，会扣少量积分），返回可用/限流/繁忙/凭据被拒等结果，并从 429 响应体解析上游恢复时间 |
| 诊断与登出 | `/workbuddy doctor` 输出版本、面板、Shim、CLI bridge、各区域凭据与目录探测结果；`/workbuddy logout [cn|global] [account_id]` 删除插件 vault 凭据（不影响桌面端登录） |
| Console 设置页 | 前端扩展在 QwenPaw 设置侧边栏的「插件」分组添加 **WorkBuddy** 页面（路径 `/workbuddy`）：查看各区域当前账号与剩余积分、切换账号、刷新积分、切换账号池/自动签到开关、打开本地设置面板 |
| 输入框积分胶囊 | 在聊天输入框前缀与侧边栏底部显示只读积分胶囊（国内版/国际版分别显示，5 分钟缓存，点击立即刷新）；由插件内置 `/api/workbuddy/*` 鉴权接口提供数据，不暴露任何 token |

## 安装

前置：本机已安装并登录 WorkBuddy 桌面端（或通过插件配置提供 `access_token`）。

```bash
qwenpaw plugin install ./qwenpaw-connect-workbuddy
qwenpaw plugin list
```

安装后热加载，无需重启。在 QwenPaw 的「模型 / 供应商」中会出现 **WorkBuddy 国内版**
与 **WorkBuddy 国际版**；插件启动时会在后台自动同步模型目录（也可在供应商页手动刷新模型）。
选中模型即可对话。插件还会在 QwenPaw 设置侧边栏「插件」分组里增加 **WorkBuddy** 页面，
并在聊天输入框前缀与侧边栏底部显示积分胶囊（只读，点击刷新）。

## 配置

插件配置位于 QwenPaw 的 `config.plugins.qwenpaw-connect-workbuddy`（字典形式），所有字段可选：

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `account_id` | 自动 | 指定国内版使用的账号 ID（24 位十六进制，`/workbuddy accounts` 可查看） |
| `global_account_id` | 自动 | 指定国际版使用的账号 ID |
| `pool_enabled` | `false` | 开启后请求失败会在同区其他账号间自动重试 |
| `cn_base` | `https://copilot.tencent.com` | 国内网关覆盖；仅允许 `copilot.tencent.com` / `tencentbuddy.com` / `workbuddy.cn` / `codebuddy.cn` 及其子域 |
| `wire_profile` | `balanced` | 出站头档位；`conservative` 还原旧版最小头 |
| `private_data` | 读环境/默认 `true` | 是否向 WorkBuddy 声明 `X-Private-Data` |
| `accounts` | - | 显式账号列表（`access_token` / `refresh_token` / `domain` / `uid` / `uin` 等），适合服务器没有桌面端时 |
| `access_token` 等 | - | 顶层显式单账号凭据（配合 `domain`） |
| `auto_checkin` | `false` | 启动时自动执行每日签到 |
| `video_poll_interval` | `5` | 生视频任务轮询间隔（秒） |
| `video_poll_timeout` | `540` | 生视频任务轮询总超时（秒） |
| `cli_bridge` | `{enabled: false}` | CodeBuddy CLI 路线配置：`enabled`、`binary`、`working_dir`、`allowed_dirs`、`permission_mode`、`max_turns`、`timeout_secs`、`model`、`effort`、`append_system_prompt`、`max_reply_chars`、`region_order`、`allow_unattended` |
| `panel_host` | `127.0.0.1` | 本地设置面板监听地址；改为 `0.0.0.0` 可暴露到局域网（请自行评估风险，URL 含访问 token） |
| `panel_port` | `17890` | 本地设置面板端口；被占用时自动回退到随机端口 |
| `probe_input_tokens` | `25000` | 模型可用性实测的输入 token 档位（可选 10000/20000/30000/50000/100000） |

## 环境变量

- `WORKBUDDY_AUTH_FILE`：指定桌面端 auth 文件路径；
- `WORKBUDDY_APP_EXECUTABLE`：指定 WorkBuddy 桌面端可执行文件（用于解密加密凭据字段）；
- `WORKBUDDY_CN_BASE`：同 `cn_base`；
- `DSH_WORKBUDDY_PRIVATE_DATA`：`on` / `off` 覆盖隐私声明头。

## 命令一览

```text
/workbuddy status
/workbuddy accounts
/workbuddy credits [cn|global]
/workbuddy models [cn|global]
/workbuddy checkin [cn|global]
/workbuddy benefits [cn|global]
/workbuddy claim <compensation|gift> [cn|global]
/workbuddy search <query>
/workbuddy busy [cn|global]
/workbuddy login [cn|global]
/workbuddy login-status <login_id>
/workbuddy export <绝对路径> [cn|global]
/workbuddy import <绝对路径>
/codebuddy [--edit] [指令]        # 需开启 cli_bridge.enabled
/workbuddy panel                  # 输出本地设置面板 URL
/workbuddy probe <model> [cn|global] [tokens]
/workbuddy doctor
/workbuddy logout [cn|global] [account_id]
```

工具：`workbuddy_credits`、`workbuddy_web_search`（默认开启）；`workbuddy_draw_image`、
`workbuddy_draw_video`（默认关闭，开启会真实扣费）。

## 内置 API（Console 前端使用）

插件注册了需要 QwenPaw 登录鉴权的 `/api/workbuddy/*` JSON 接口（供设置页与积分胶囊使用）：

| 路径 | 说明 |
| --- | --- |
| `GET /api/workbuddy/summary[?refresh=1]` | 各区域登录状态、当前账号、积分快照、面板/Shim 运行状态、设置摘要（默认缓存 5 分钟） |
| `GET /api/workbuddy/accounts?region=cn\|global` | 账号列表（仅标签/ID/来源/到期时间，不含 token） |
| `POST /api/workbuddy/select` | 切换当前区域账号（写入插件 `settings.json`） |
| `GET /api/workbuddy/settings` / `POST /api/workbuddy/settings` | 读取/保存账号池、自动签到、区域账号选择 |
| `GET /api/workbuddy/models?region=cn\|global[&refresh=1]` | 读取模型目录与倍率（复用缓存） |

## 工作流程

```text
QwenPaw OpenAIProvider/Formatter
  -> 本地 loopback shim (/cn/v1 或 /global/v1)
  -> WorkBuddyClient
  -> 国内版 https://copilot.tencent.com/v2/chat/completions
  -> 国际版 https://www.workbuddy.ai/v2/chat/completions（或 codebuddy.ai）
  -> WorkBuddy SSE 原样回传
```

## 已知限制

- 生图/生视频工具默认关闭：请在 QwenPaw 的工具设置中为需要的 agent 开启 `workbuddy_draw_image`
  / `workbuddy_draw_video`，开启后会真实扣除 WorkBuddy 积分。
- DSH 的模型选择器内联模型标签与活动徽标没有一一复刻；本移植以「Console 设置页 + 输入框前缀胶囊 + 侧边栏底部积分卡片」呈现账号与只读积分信息。
- Console 前端扩展依赖 QwenPaw 前端插件 API（`window.QwenPaw`）；旧版 QwenPaw 若未提供 `chat.sender.addPrefix` / `slot.fill` / `registerRoutes`，对应入口会自动跳过，后端 Provider 与命令仍可用。
- 本地设置面板为独立本地 Web 服务，不是 QwenPaw 内嵌页面；默认只监听 `127.0.0.1`，所有接口需 URL 中的 token（或 `X-WorkBuddy-Panel-Token` 头）。
- 图片输入能力沿用目录的 `supportsImages`（`disabledMultimodal: true` 否决）；原插件的手工核验表
  没有移植，可在模型设置里自行调整。
- 生图 `size: auto` 当前按默认 `1024x1024` 处理，不按输入图尺寸自动推导。
- 加密凭据解密依赖桌面端原生模块，未安装桌面端或无法找到可执行文件时只能使用明文凭据/配置凭据。
- WorkBuddy 上游接口非官方，可能随客户端版本变化而失效。

## 许可

MIT，版权归原项目作者 LaoDing（dingminhua）及本移植作者所有。详见 `LICENSE` 与
`THIRD_PARTY_NOTICES.md`。
