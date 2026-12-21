# GitHub Pages + Hugging Face Space 部署

本项目的生产形态分为两部分：

- GitHub Pages 发布本仓库的 `frontend/` 对话前端。《马娘乐园》由[独立的 Stage 仓库](https://github.com/quantumxiaol/umamusume-agent-stage)部署，使用同一后端。本文的 Pages 工作流只发布对话前端。
- Hugging Face Docker Space 通过根目录 `app.py`、`Dockerfile` 和
  `docker-entrypoint.sh` 运行 FastAPI 后端。

当前生产配置不启用 TTS：

```text
GitHub Pages: VITE_ENABLE_TTS=false
Hugging Face: ENABLE_TTS=false
```

后端调用外部 OpenAI 兼容 LLM API，Space 只需 CPU 运行 API 和会话服务。

## 部署前确认账号权限

本教程使用 **Docker Space + CPU Basic**。Hugging Face 已于 [2026 年 7 月 21 日更新创建规则文档](https://github.com/huggingface/hub-docs/pull/2624)。CPU Basic 免收硬件小时费，但在这类硬件上新建、复制或迁移 Docker Space 时，HF 会检查目标账号的订阅。

| 部署方式 | 账号要求 | 能否直接运行本项目后端 |
| --- | --- | --- |
| CPU Basic 上的 Docker 或 Gradio Space | 个人订阅 [PRO（每月 9 美元）](https://huggingface.co/pricing)，组织订阅 Team 或 Enterprise | 选择 Docker 即可 |
| [Static Space](https://huggingface.co/docs/hub/en/spaces-sdks-static) | 所有账号均可免费创建 | 只能托管静态页面 |
| [ZeroGPU 上的 Gradio Space](https://huggingface.co/docs/hub/en/spaces-zerogpu) | 信誉良好的免费个人账号可托管最多 2 个，需已验证邮箱且注册超过 30 天 | ZeroGPU 只支持 Gradio，无法直接运行本仓库的 Dockerfile |

如果**已有的 Docker Space 仍能正常构建和运行**，建议直接[更新原仓库](#4-github-与-hf-代码同步)。[HF 管理文档](https://huggingface.co/docs/huggingface_hub/en/guides/manage-spaces)没有说明所有旧 Space 都要补订阅，也没有承诺永久豁免。删除后重建、复制到其他账号都要按当前规则检查。

如果**不打算订阅**，可以先[在本地运行](../README.md#环境准备)，也可以自行托管 FastAPI，将前端的 `VITE_API_BASE_URL` 指向自己的 HTTPS 后端。若选择 HF 的按量付费硬件（例如 CPU Upgrade），只需配置付款方式并预充值，硬件费用另计。

## 当前项目地址

- GitHub：[quantumxiaol/umamusume-agent](https://github.com/quantumxiaol/umamusume-agent)
- Hugging Face：[quantumxiaol/umamusume-agent](https://huggingface.co/spaces/quantumxiaol/umamusume-agent)
- GitHub Pages：`https://quantumxiaol.github.io/umamusume-agent/`
- HF API：`https://quantumxiaol-umamusume-agent.hf.space`

Pages 工作流在 `.github/workflows/deploy-pages.yml`。当 `frontend/**` 或工作流本身
推送到 `main` 时自动发布，也可以在 GitHub Actions 中手动运行。

## Fork 后自部署

下文假设部署者在 GitHub 和 Hugging Face 都使用 `username`，并分别拥有：

- GitHub Fork：`username/umamusume-agent`
- HF Space：`username/umamusume-agent`
- Pages 预期地址：`https://username.github.io/umamusume-agent/`
- HF API 通常为：`https://username-umamusume-agent.hf.space`

HF 子域名可能经过规范化，应以 Space 页面实际显示的地址为准。

首次部署顺序：

1. 准备 LLM API。
2. 复制并配置 HF 后端。
3. 确认 HF API 可用。
4. 用真实 HF API 地址构建 GitHub Pages。

## 1. 购买或开通 LLM API

项目需要支持 OpenAI Chat Completions 协议的模型服务。API 额度与普通
聊天网页会员是两套计费体系。价格、赠送额度和模型 ID 会变化，以厂商
官方控制台为准。

### 阿里云百炼 / Qwen（推荐）

1. 注册阿里云账号并开通大模型服务平台百炼。
2. 领取试用额度或充值。
3. 按[阿里云官方文档](https://help.aliyun.com/zh/model-studio/get-api-key)
   创建 API Key。
4. 确认 Key 所在地域的 OpenAI 兼容 Base URL 和可用模型 ID。

中国内地常见示例：

```text
ROLEPLAY_LLM_MODEL_NAME=qwen-plus
ROLEPLAY_LLM_MODEL_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
ROLEPLAY_LLM_MODEL_API_KEY=sk-xxxxxxxx
```

API Key 和 Base URL 必须属于同一地域，其他地域不应直接照抄示例地址。

### DeepSeek 官方 API

1. 登录 [DeepSeek 开放平台](https://platform.deepseek.com/)。
2. 充值并创建 API Key。
3. 从 [DeepSeek 官方快速开始文档](https://api-docs.deepseek.com/zh-cn/)
   复制当前有效的对话模型 ID。

```text
ROLEPLAY_LLM_MODEL_NAME=<官方文档当前的对话模型 ID>
ROLEPLAY_LLM_MODEL_BASE_URL=https://api.deepseek.com
ROLEPLAY_LLM_MODEL_API_KEY=sk-xxxxxxxx
```

`LLM_JSON_OUTPUT_MODE=auto` 会在供应商不支持 `response_format=json_object` 时
自动降级为 prompt-only JSON。

## 2. 部署 Hugging Face 后端

### 新建或复制 Space

确认目标账号符合[账号要求](#部署前确认账号权限)后，可在[原 Space](https://huggingface.co/spaces/quantumxiaol/umamusume-agent) 选择 **Duplicate this Space**，所有者选 `username`。根据 [HF 复制规则](https://huggingface.co/docs/hub/en/spaces-overview#duplicating-a-space)，复制会创建新的 Space。请检查以下设置。

- SDK：Docker
- App port：`7860`
- Visibility：Public，或其他允许应用被公开 Pages 访问的类型

如果新建 Space，HF 仓库 `README.md` 顶部应保留：

```yaml
---
title: Umamusume Agent
sdk: docker
app_port: 7860
---
```

### Variables 与 Secrets

打开 `Space -> Settings -> Variables and secrets`。HF 会把 Variables 和 Secrets
注入 Docker 运行时环境。Variables 适合非敏感配置，Secrets 适合 API Key。
复制 Space 时原作者的 Secrets 不会被复制，必须自己重新填写。参见
[HF Spaces 官方说明](https://huggingface.co/docs/hub/spaces-overview#managing-secrets-and-environment-variables)。

| HF 位置 | 名称 | 值 | 是否必需 |
| --- | --- | --- | --- |
| Variable | `ROLEPLAY_LLM_MODEL_NAME` | 选择的模型 ID | 是 |
| Variable | `ROLEPLAY_LLM_MODEL_BASE_URL` | 厂商官方 OpenAI 兼容 Base URL | 是 |
| Secret | `ROLEPLAY_LLM_MODEL_API_KEY` | 真实 LLM API Key | 是 |
| Variable | `LLM_JSON_MAX_TOKENS` | `6144` | 可选；不填则使用仓库模板值 |
| Variable | `DIRECTOR_LLM_MAX_TOKENS` | `6144` | 可选；不填则使用仓库模板值 |
| Variable | `ENABLE_TTS` | `false` | 建议显式配置 |
| Secret | `API_ACCESS_KEY` | 自定义随机字符串 | 可选 |

其他参数使用 `.env.template` 默认值。完整配置说明见
[`configuration.md`](configuration.md)。

部署包含动态预算逻辑的新版本后，还可按需覆盖
`LLM_JSON_LENGTH_RETRY_ATTEMPTS=2` 和 `LLM_JSON_MAX_DYNAMIC_TOKENS=12288`。
修改 HF Variable 会触发 Space 重启；新进程启动后才会读取新值。

使用 `https://api.deepseek.com` 时，前端会自动显示当前浏览器在本次 Space 实例中的
最近 token 用量和缓存命中率。该功能直接读取模型响应的 usage 字段，不需要添加余额
Secret，也不会调用余额接口；Space 重启后统计会重新开始。

当前生产方案不启用 TTS，不要在 HF 填写本地
`127.0.0.1:8002` Fish Speech 地址。

### 验证后端

```bash
curl https://username-umamusume-agent.hf.space/capabilities
curl https://username-umamusume-agent.hf.space/characters
```

如果设置了 `API_ACCESS_KEY`：

```bash
curl -H "X-API-Key: <YOUR_API_ACCESS_KEY>" \
  https://username-umamusume-agent.hf.space/capabilities
```

CPU Basic 可能在空闲后休眠，首次请求需要等待唤醒。Space 内存和本地文件也不是
永久存储；导演模式使用当前浏览器的公开场景快照完成灾难恢复。

## 3. 部署 GitHub Pages 前端

1. 在 GitHub Fork 中打开 `Settings -> Pages`，Source 选 **GitHub Actions**。
2. Fork 如果停用 Actions，先在 `Actions` 页启用。
3. 编辑 `.github/workflows/deploy-pages.yml` 的 `Build frontend -> env`：

```yaml
VITE_API_BASE_URL: https://username-umamusume-agent.hf.space
VITE_API_ACCESS_KEY: ${{ vars.VITE_API_ACCESS_KEY }}
VITE_ENABLE_TTS: "false"
VITE_BASE_PATH: /umamusume-agent/
```

`VITE_BASE_PATH` 必须使用真实 GitHub 仓库名。如果仓库改名为 `my-uma`，则：

```text
VITE_BASE_PATH=/my-uma/
Pages=https://username.github.io/my-uma/
```

### 可选 API 软门槛

默认不需要 GitHub Secret。如果 HF 后端设置了 `API_ACCESS_KEY`，进入
`Settings -> Secrets and variables -> Actions -> Variables` 新增：

```text
Name:  VITE_API_ACCESS_KEY
Value: 与 HF Secret API_ACCESS_KEY 完全相同
```

GitHub Pages 是静态前端，所有 `VITE_*` 值都会进入浏览器可读的 JavaScript。
`VITE_API_ACCESS_KEY` 可以公开。单聊、导演、Stage、用量和生成的语音另行验证每个浏览器
独立生成的 256 位随机凭据 `X-User-Token`。Pages 自动管理该凭据，HF 无需新增 Secret。
公开的用户 UUID 和会话 ID 可以用于标识记录，读取和修改都需要同一浏览器的凭据。

Pages 和 HF Space 可以同步发布。用户的主存档在原浏览器的同一 Pages 站点中。继续使用原来的后端地址时，即使 Space 重建后是空盘，重新打开角色或导演场景即可从本机恢复全文和可复用的压缩记忆。

页面先显示本机记录，连接后会检查 `/capabilities` 的 `browser_owner_token: 1`，再发送私有请求。HF 暂时不可用时，已打开的页面仍能查看和导出本机记录。新版会读取旧 UUID 下的缓存，续写保存到新身份，旧 UUID 和旧缓存继续保留。清除站点数据或更换设备之前，请导出要保留的存档。

单聊导出的 JSON 可以重新导入。导演模式导出的 Markdown 用于阅读，继续原场景需要保留该浏览器的站点数据。

**绝对不要把 `ROLEPLAY_LLM_MODEL_API_KEY` 放入 GitHub Pages Secret、Variable、
`.env` 或任何 `VITE_*` 变量。**

提交后进入 `Actions -> Deploy Frontend to GitHub Pages -> Run workflow`。以后
`frontend/**` 推送到 `main` 会自动重新发布。GitHub Actions Variables 的说明见
[GitHub 官方文档](https://docs.github.com/actions/concepts/workflows-and-actions/variables)。

### 恢复只保存在旧服务器的历史

这个后台流程只适用于需要找回、且仅存在旧 Space 上的记录。如果这些目录位于容器临时盘，请在重建前备份 `DIALOGUE_HISTORY_DIRECTORY` 和 `DIRECTOR_HISTORY_DIRECTORY`。新版后端在各自的 `owners-v1/` 子目录中保存新记录。

仅有后台副本时，由 Space 管理员通过可信渠道核实旧存档的归属，再在新版后端运行以下命令。两个参数分别取自旧导出文件的 `user_uuid` 和新版页面「存档身份与旧记录」中的当前公开 UUID。命令只在后台运行，用户无需提供浏览器私人凭据。

```bash
python -m umamusume_agent.legacy_history --legacy-user OLD_UUID --owner NEW_UUID
```

默认从当前配置的两个历史根目录读取旧文件。若备份挂载在其他位置，使用 `--dialogue-source`、`--director-source` 指向分别包含旧 UUID 子目录的根目录。命令按单聊和导演分别生成完整副本，保留会话 ID、时间、原始模型 JSON 和压缩记忆。每类副本完成后一次性发布，原目录保持原样。重复运行会识别已恢复的副本，用户刚续写或删除的内容按当前状态保留。

重新打开角色或场景后可以继续对话。若新版已替换过同一角色的历史，页面「存档身份与旧记录」可独立下载本机或后台恢复的旧单聊。同一导演场景已在新版续写时优先打开当前版本，已导入的旧场景副本也能通过带浏览器凭据的 `GET /director/history/{session_id}/restored` 单独查看。

## 4. GitHub 与 HF 代码同步

两个仓库是独立部署：

- 推送 GitHub `main` 只会更新 Pages，不会更新 HF。
- 后端代码推送到 HF Space 仓库后，Space 才会重建。
- 前后端协议同时改动时，两边都要发布。

可以给本地 GitHub 克隆增加 HF remote：

```bash
git remote add hf https://huggingface.co/spaces/username/umamusume-agent
git push origin main
git push hf main
```

推送 HF 时使用具有 Space 写权限的 Hugging Face User Access Token。不要将 Token
写入 remote URL 或提交到仓库。同时应确保 HF 分支的 `README.md` 仍保留
`sdk: docker` 和 `app_port: 7860` 元数据，不要在两边历史分叉时盲目强制推送。

当前项目没有 GitHub → HF 自动同步工作流，默认不需要 GitHub `HF_TOKEN`
Secret。只有自己增加同步 Action 时，才应把 HF Token 保存为 GitHub Actions Secret。

## 发布先后顺序

- 首次部署：先 HF，再 Pages，因为 Pages 构建需要真实 HF URL。
- 已有环境进行向后兼容升级：可以先 Pages，再 HF。
- 不兼容协议变更：应使用临时环境验证并协调发布，不要假设两个平台能原子更新。

## 常见错误

- `Missing required environment variable`：HF 三个 `ROLEPLAY_LLM_*` 配置没有填全。
- LLM `401` / `invalid api key`：Key 错误，或 Base URL 与 Key 地域不一致。
- Pages 仍请求原作者 HF：`VITE_API_BASE_URL` 未改，或 Pages Action 没有重新运行。
- Pages 空白或资源 `404`：`VITE_BASE_PATH` 与 GitHub 仓库名不一致。
- Pages API 返回 `401` 时，检查 HF `API_ACCESS_KEY` 和 GitHub `VITE_API_ACCESS_KEY` 是否一致。如果只有私人接口返回 `401`，确认 Pages 已更新到会发送 `X-User-Token` 的版本。
- 在 CPU Basic 上新建、复制或迁移 Space 时遇到 `402 Payment Required`，先核对目标账号或组织的[订阅资格](#部署前确认账号权限)。此时无需更换模型 API Key。
- 首次请求超时、稍后恢复时，可能是 CPU Basic 上的 Space 正在唤醒。

## 生产 TTS

当前 GitHub Pages 和 HF 都显式禁用 TTS。如果未来在生产开启，至少还需要：

- `ENABLE_TTS=true`
- HF 容器能通过 HTTP/HTTPS 访问的 `FISHSPEECH_BASE_URL`
- 可选 `FISHSPEECH_API_KEY`
- 如不复用角色对话模型，配置 `TTS_TRANSLATION_LLM_*`
- GitHub Pages 构建改为 `VITE_ENABLE_TTS=true`

详细链路和安全边界见 [`tts_pipeline.md`](tts_pipeline.md)。
