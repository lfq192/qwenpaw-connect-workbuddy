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

## 安装

前置：本机已安装并登录 WorkBuddy 桌面端（或通过插件配置提供 `access_token`）。

```bash
qwenpaw plugin install ./qwenpaw-connect-workbuddy
qwenpaw plugin list
```

安装后热加载，无需重启。在 QwenPaw 的「模型 / 供应商」中会出现 **WorkBuddy 国内版**
与 **WorkBuddy 国际版**；插件启动时会在后台自动同步模型目录（也可在供应商页手动刷新模型）。
选中模型即可对话。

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

## 环境变量

- `WORKBUDDY_AUTH_FILE`：指定桌面端 auth 文件路径；
- `WORKBUDDY_APP_EXECUTABLE`：指定 WorkBuddy 桌面端可执行文件（用于解密加密凭据字段）；
- `WORKBUDDY_CN_BASE`：同 `cn_base`；
- `DSH_WORKBUDDY_PRIVATE_DATA`：`on` / `off` 覆盖隐私声明头。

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

- 仅移植了原插件的核心链路：模型供应商、模型目录、凭据读取/刷新、积分查询与账号池切换。
  原插件里的生图/生视频工具、联网搜索、CodeBuddy CLI 路线、扫码登录、自动签到、GUI 设置面板
  尚未移植。
- 图片输入能力沿用目录的 `supportsImages`（`disabledMultimodal: true` 否决）；原插件的手工核验表
  没有移植，可在模型设置里自行调整。
- 加密凭据解密依赖桌面端原生模块，未安装桌面端或无法找到可执行文件时只能使用明文凭据/配置凭据。
- WorkBuddy 上游接口非官方，可能随客户端版本变化而失效。

## 许可

MIT，版权归原项目作者 LaoDing（dingminhua）及本移植作者所有。详见 `LICENSE` 与
`THIRD_PARTY_NOTICES.md`。
