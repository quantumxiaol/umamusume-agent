# 配置说明

后端配置模板是根目录 `.env.template`，前端配置模板是
`frontend/.env.template`。

## 本地配置

```bash
cp .env.template .env
cp frontend/.env.template frontend/.env
```

生产 HF Docker Space 不应把真实 Key 提交进 `.env`。`docker-entrypoint.sh` 会复制
`.env.template`，并使用 HF 运行时 Variables / Secrets 替换必需占位符。

## 必需 LLM 配置

| 变量 | 说明 |
| --- | --- |
| `ROLEPLAY_LLM_MODEL_NAME` | OpenAI 兼容服务的对话模型 ID |
| `ROLEPLAY_LLM_MODEL_BASE_URL` | OpenAI 兼容 Base URL |
| `ROLEPLAY_LLM_MODEL_API_KEY` | 供应商 API Key；生产只放 HF Secret |
| `ROLEPLAY_LLM_TIMEOUT_SECONDS` | 上游请求超时，默认 `60` |
| `ROLEPLAY_LLM_MAX_RETRIES` | SDK 级请求重试，默认 `2` |

Qwen 示例：

```text
ROLEPLAY_LLM_MODEL_NAME=qwen-plus
ROLEPLAY_LLM_MODEL_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
ROLEPLAY_LLM_MODEL_API_KEY=sk-xxxxxxxx
```

模型 ID、Base URL 和 Key 地域必须与供应商控制台一致。购买与自部署步骤见
[`deployment.md`](deployment.md)。

## JSON 回复协议

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `LLM_JSON_ENABLED` | `true` | 启用结构化回复主链路 |
| `LLM_JSON_OUTPUT_MODE` | `auto` | `auto/response_format/prompt_only/disabled` |
| `LLM_JSON_RETRY_WITHOUT_RESPONSE_FORMAT_ON_ERROR` | `true` | 不支持 JSON mode 时降级 |
| `LLM_JSON_PARSE_LOOSE_JSON` | `true` | 允许从代码块或嵌入文本取出 JSON object |
| `LLM_JSON_MAX_RETRIES` | `1` | 空输出原样重试或非空 JSON 格式修复的次数 |
| `LLM_JSON_REGENERATE_ON_PARSE_FAILURE` | `true` | 修复失败后重生成 |
| `LLM_JSON_MAX_REGENERATE_ATTEMPTS` | `1` | 最终安全降级前的重生成次数 |
| `LLM_JSON_TEMPERATURE` | `0.35` | 角色 JSON 回复温度 |
| `LLM_JSON_MAX_TOKENS` | `6144` | 角色 JSON 回复的初始输出预算 |
| `LLM_JSON_LENGTH_RETRY_ATTEMPTS` | `2` | `finish_reason=length` 时用原始消息翻倍预算重试的次数 |
| `LLM_JSON_MAX_DYNAMIC_TOKENS` | `12288` | 动态扩大输出预算的硬上限 |

截断输出不会进入 JSON repair 上下文。运行时会丢弃它，保持原始 messages 不变并将
`max_tokens` 翻倍；只有 `finish_reason=stop` 且内容完整但无法解析时，才进行格式修复。
对于空字符串或纯空白输出，使用原始 messages 和原输出模式重试，不追加空 assistant
或格式修复指令，也不额外增加重试预算。普通角色与导演均采用这一区分。

详细协议和失败链路见 [`dialogue_protocol.md`](dialogue_protocol.md)。

## 模型请求诊断

`LLM_REQUEST_DIAGNOSTICS_ENABLED=true`（默认）为 JSON 生成链路记录 `LLM request`
和 `LLM result` 日志，不记录提示词、角色回复正文或 API Key。

请求日志包含 `purpose`、`session_id`、`turn_index`、`actor_id`、`call_id`、
`attempt`、`retry_reason`、`length_retries` 和实际传入的输出模式、温度、输出上限等参数。
未显式指定的思考模式或强度记为 `provider_default`，不推测供应商实际默认值。
`attempt` 是应用层生成/修复次数，`length_retries` 单独记录额度重试；SDK 内部的网络
重试不会分别产生这些日志。

`system_count`、`system_hash`、`messages_hash` 和 `parameter_hash` 用于比较请求变化。
`previous_call_id` 指向同会话、同用途、同角色的前一次请求；`common_prefix_messages`
和 `common_prefix_chars` 表示完整相同消息的公共前缀，`previous_messages_preserved`
表示此前的全部消息是否仍是当前消息的前缀。这里的字符数和哈希是应用层诊断，
不等于供应商编码后的 token 数或缓存键。只保留最近 128 个线程的指纹，进程重启后清空。

前缀检查仅比较当前进程内的请求，不将比较基线写入会话历史或浏览器快照，也不做
跨重启恢复校验。进程重启或线程指纹被淘汰后的首次请求没有比较基线，
`previous_call_id`、`common_prefix_messages`、`common_prefix_chars`、
`previous_messages_preserved` 和 `parameters_changed` 均为 `null`，表示尚不能比较，
不代表前缀损坏。日志中的哈希仅供诊断，不是可恢复的检查点。

请求日志中的 `last_message_chars` 记录最后一条消息的字符数。结果日志通过 `call_id` 关联请求，
通过上游 `request_id` 关联原有 `LLM usage` 日志，并记录 `content_chars`、`content_empty`、
`content_whitespace_only` 和结束原因。

排查 Stage 缓存时，可按 `LLM result` 的 `purpose` 分别统计角色对白 `stage_reply` 和导演规划
`stage_plan`，再用 `turn_index` 区分首轮和续聊。对有缓存统计的请求，累计
`prompt_cache_hit_tokens` 除以累计 `prompt_tokens` 得到输入命中率。`prompt_cache_miss_tokens`
是未命中输入量。可从供应商返回的总输入和命中或未命中数量推算另一项，缺少统计时日志记为
`null`。如果上轮消息完整保留但本轮新增内容很长，先检查最新事件与地图更新量。

## DeepSeek 最近用量

仅当 `ROLEPLAY_LLM_MODEL_BASE_URL` 的主机名属于 DeepSeek 官方域名时，后端启用
`GET /usage/recent?user_uuid=...`。统计直接累加 Chat Completions 响应中的
`prompt_cache_hit_tokens`、`prompt_cache_miss_tokens`、`completion_tokens` 和
`reasoning_tokens`，不会请求 `/user/balance`，也不会把 API Key 或账户余额发给前端。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `LLM_USAGE_MAX_EVENTS` | `10000` | 当前进程最多保留的模型响应记录数 |
| `LLM_USAGE_RECENT_OPERATIONS` | `6` | 前端可查看的最近回合数量 |
| `LLM_USAGE_TIMEZONE` | `Asia/Shanghai` | “今日”统计的时区 |

账本按浏览器 `user_uuid` 隔离，并且只存在于当前后端进程内存。HF Space 休眠、重启、
重新构建或切换实例后会从零开始；这是“最近用量”而不是供应商账单的永久副本。前端只在
页面初始化和一次对话/导演回合完成后读取一次本地统计，没有定时轮询 DeepSeek。

## 单角色会话

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DIALOGUE_SESSION_TTL_SECONDS` | `36000` | 空闲会话 TTL，`<=0` 禁用 |
| `DIALOGUE_SESSION_HISTORY_MAX_MESSAGES` | `0` | 消息上限，`<=0` 不裁剪 |
| `DIALOGUE_SESSION_CLEANUP_INTERVAL_SECONDS` | `60` | 后台扫描周期 |
| `DIALOGUE_HISTORY_DIRECTORY` | `./outputs/dialogues` | JSONL 目录 |
| `DIALOGUE_PREFIX_CACHE_ENABLED` | `true` | 启用可用的前缀缓存标记 |
| `DIALOGUE_PREFIX_CACHE_MIN_CHARS` | `1000` | System Prompt 标记阈值 |
| `DIALOGUE_HIDDEN_FORMAT_REINJECTION_ENABLED` | `true` | 后端隐藏格式约束再注入 |
| `DIALOGUE_HIDDEN_FORMAT_REINJECTION_INTERVAL_MESSAGES` | `100` | 每多少条 user/assistant 消息再注入 |

启用 `DIALOGUE_COMPACTION_ENABLED=true` 时忽略旧的消息数量裁剪，改用低频水位压缩。
默认面向 1M 上下文：约 600K 触发，目标 200K，记忆预算 100K，优先保留最近 8 轮。
全部参数、独立输出预算和浏览器恢复说明见[单角色长历史记忆](dialogue_memory.md)。
换较小模型时必须调整容量、水位和摘要输出预算。
格式提醒附在达到间隔后的第一条 user 消息上，之后始终保留在同一条历史消息中。
不会增加中途 system 消息，也不会将提醒移到每轮最新消息上。

## 导演模式

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DIRECTOR_MAX_PARTICIPANTS` | `3` | 场景最多参加角色数 |
| `DIRECTOR_MAX_SPEAKERS_PER_TURN` | `2` | 每轮最多顺序回应角色数 |
| `DIRECTOR_LLM_TEMPERATURE` | `0.2` | 导演计划温度 |
| `DIRECTOR_LLM_MAX_TOKENS` | `6144` | 导演计划 JSON 的初始输出预算 |
| `DIRECTOR_JSON_REPAIR_ATTEMPTS` | `1` | 导演计划 JSON 修复次数 |
| `DIRECTOR_ROLE_REINJECTION_INTERVAL_REPLIES` | `25` | 按导演/单角色自己的回复数再注入 |
| `DIRECTOR_SESSION_TTL_SECONDS` | `3600` | 内存场景 TTL |
| `DIRECTOR_MAX_STAGE_ACTIONS_PER_TURN` | `4` | Stage Director 每轮最多返回的舞台动作数 |
| `STAGE_DIRECTOR_LLM_THINKING_MODE` | `disabled` | 仅控制 `/stage/*` Director 的思考模式；`disabled` 可降低动作规划延迟，不影响普通 `/director/*` |
| `SCENE_TEMPLATES_DIRECTORY` | `./scenes` | 场景预设目录 |
| `DIRECTOR_HISTORY_DIRECTORY` | `./outputs/director` | 导演 JSONL 副本目录 |

导演与 Stage 的共享记忆使用独立配置（不读取 `DIALOGUE_COMPACTION_*` 水位）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DIRECTOR_COMPACTION_ENABLED` | `true` | 新轮次前检查并低频压缩公开历史 |
| `DIRECTOR_CONTEXT_MAX_TOKENS` | `1000000` | 模型上下文容量，需要匹配实际模型 |
| `DIRECTOR_CONTEXT_RESERVE_TOKENS` | `65536` | 为输出及本轮后续角色预留容量 |
| `DIRECTOR_COMPACTION_TRIGGER_TOKENS` | `600000` | 任一导演/角色线程达到该估算水位触发 |
| `DIRECTOR_COMPACTION_TARGET_TOKENS` | `200000` | 压缩后的软目标 |
| `DIRECTOR_COMPACTION_MEMORY_TOKENS` | `100000` | 共享摘要总预算，并非要求填满 |
| `DIRECTOR_COMPACTION_KEEP_TURNS` | `8` | 优先保留最近完整场景轮次；至少保留最新一轮 |
| `DIRECTOR_COMPACTION_RECENT_TOKENS` | `40000` | 近期原文预算，超出时减少保留轮次 |
| `DIRECTOR_COMPACTION_CHUNK_TOKENS` | `100000` | 每段摘要源材料的预算 |
| `DIRECTOR_COMPACTION_MAX_CHUNKS` | `8` | 一次压缩最多分段数 |
| `DIRECTOR_COMPACTION_MAX_TOKENS` | `32768` | 每段摘要独立初始输出预算 |
| `DIRECTOR_COMPACTION_MAX_DYNAMIC_TOKENS` | `65536` | 截断重试时的输出上限 |
| `DIRECTOR_COMPACTION_LENGTH_RETRIES` | `1` | 截断后按原请求扩大预算重试次数 |
| `DIRECTOR_COMPACTION_TIMEOUT_SECONDS` | `1800` | 每段摘要请求超时 |

必须满足记忆预算 < 目标水位 < 触发水位 < 容量，且为输出预留空间。
配置优先级为运行时环境变量（如 HF Variables）> 本地 `.env` > `.env.template` > 代码兜底值。
HF 镜像会复制并读取 `.env.template`，无需配齐这些 Variables；已有同名 Variables 会优先覆盖。
部署无需改变启动命令。

详细上下文和缓存边界见 [`director_mode_v1.md`](director_mode_v1.md)。
普通导演及场景角色的周期提醒写入当轮 user 消息的 `backend_reminder` 字段，
初始 system 保持固定。完整后端历史恢复会重建同样的消息分组；浏览器快照仍允许用
公开剧情重建可继续的上下文，不要求复原已丢失的内部导演计划或保留旧供应商缓存。
消息精确重建以提示词配置和角色卡未改变为前提。后端历史同时保留通过校验且未被
修改的原始 JSON 回复；浏览器公开快照不包含该内部字段。每个普通导演/场景角色
线程首次接收完整场景状态，后续只追加变化字段，不变时省略；所有历史仍完整保留。

## API 保护与限流

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `API_ACCESS_KEY` | 空 | 可选 `X-API-Key` 软门槛 |
| `API_RATE_LIMIT_ENABLED` | `true` | 启用内存限流 |
| `API_RATE_LIMIT_WINDOW_SECONDS` | `60` | 时间窗口 |
| `API_RATE_LIMIT_MAX_REQUESTS` | `60` | 每个浏览器在一个窗口内的普通请求上限 |
| `API_CHAT_RATE_LIMIT_MAX_REQUESTS` | `12` | 每个浏览器在一个窗口内的生成请求上限 |
| `API_GLOBAL_RATE_LIMIT_MAX_REQUESTS` | `600` | 单进程每个窗口的普通请求总上限，含匿名请求 |
| `API_GLOBAL_CHAT_RATE_LIMIT_MAX_REQUESTS` | `120` | 单进程每个窗口的生成请求总上限 |
| `API_GLOBAL_CHAT_MAX_CONCURRENCY` | `8` | 单进程同时处理的生成请求上限，含仍在输出的流 |

`API_ACCESS_KEY` 会被 Pages 前端以 `VITE_API_ACCESS_KEY` 发送，因而无法对浏览器用户
保密，只适合轻量防护。

私人接口还要求请求头 `X-User-Token`。每个客户端用安全随机数生成 32 字节并编码为
64 个小写十六进制字符。后端从该凭据派生公开的 `user_uuid`，请求中附带的 UUID 必须匹配。
客户端可在创建会话时省略 UUID，使用响应中的值。凭据仅随请求头发送。CLI 按服务器和本机
档案保存凭据，也可用 `UMAMUSUME_USER_TOKEN` 指定。Python SDK 可通过 `user_token=` 复用身份。

带有效格式凭据的请求按派生的浏览器 UUID 计数。同一浏览器的标签页共用额度，同一 HF 网关下的不同浏览器各有自己的额度。
缺失或格式无效的凭据按 Uvicorn 提供的客户端 IP 计数，私人接口继续检查凭据。前端启动时的匿名能力探测也使用 IP 额度。
如需区分同一反向代理后的匿名访问，可以用 `FORWARDED_ALLOW_IPS` 指定可信代理。[Uvicorn 代理设置](https://uvicorn.dev/settings/#http)

单聊、导演、Stage 的生成请求和导演回复重生成共用生成限额。总量按通过限流的 HTTP 请求计数，一次请求中的多次模型调用仍按供应商的实际用量计费。
流式响应结束、报错或取消时会释放并发名额。多进程或多副本部署时每个进程独立计数。

触发限流返回 `429`，JSON 的 `retry_after` 与响应头 `Retry-After` 表示需要等待的秒数。
Pages 和本地前端会显示倒计时，并在当前页面中暂停同类请求；普通 API 与对话 API
分别等待，不进行高频轮询或自动重发。等待结束后由用户手动重试，未发送的对话输入保留。
跨域处理覆盖鉴权、限流、上传校验及服务器错误响应，前端可以读取真实状态和等待时间。

429 响应和 `API rate limited` 日志中的 `limit_scope` 区分个人额度（`client`）、进程总速率（`global_rate`）和生成并发（`global_concurrency`）。
并发已满时，`Retry-After: 1` 提示稍后重试，实际恢复时间取决于正在处理的请求。
`HTTP request cancelled` 区分已观察到的客户端断开和任务取消；`LLM request cancelled`
通过 `call_id` 和 `http_request_id` 关联调用，取消时未收到的供应商用量标记为 `unknown`，
不代表模型未计费。日志不记录对话原文、请求体或 API Key。

### 输入与历史上传限制

当前是代码中的硬上限，不是 `.env` 配置；本地、HF 与 Pages 使用同样的校验。

| 范围 | 上限 | 行为 |
| --- | --- | --- |
| 新对话输入 | 一次发送合计 10,000 字符 | 单聊、导演、Stage 都包含本轮已加入的事件；前端计数，后端再次校验 |
| 本轮事件数 | 20 条 | 防止用大量短事件绕过单次保护 |
| 普通写请求体 | 1 MiB | 包括消息之外的 JSON 元数据 |
| 历史文件 / 历史恢复请求体 | 32 MiB | 文件读取前检查大小；后端解析 JSON 前按实际接收字节数检查，不能通过省略 Content-Length 绕过 |
| 单聊恢复 | 20,000 条记录，每个文本字段 200,000 字符 | 旧历史不适用新输入的 10,000 字限制 |
| 导演浏览器恢复 | 沿用 5,000 条事件、单条文本合计 50,000 字符、原文合计 2,000,000 字符 | 不改变原来的场景身份、顺序和状态校验 |
| 历史摘要 | 最多 100 个历史版本，单个摘要 2,000,000 字符 | 同时检查当前摘要与历史版本，不允许绕过总量保护 |
| 历史文本与摘要总量 | 8,000,000 字符 | 包括 `content/action/dialogue`、原始模型 JSON 及兼容字段；请求体字节限制同时适用 |

字符按 Unicode 码点计数，与 Python `len(str)` 一致，中文和普通 emoji 均按一个字符计；
组合 emoji 可能有多个码点。字符上限不是 token 上限，原有模型容量与压缩水位检查仍然有效。

超限时只拒绝本次操作，不截断消息、不删除旧历史或摘要。前端保留超限输入供修改，
历史导入被后端拒绝时不会替换当前浏览器缓存。返回 `413`（请求体/合并历史过大）或
`422`（请求字段校验失败）；导演快照的业务校验仍返回 `400`。
读取已在服务端落盘的历史不会按这些上传限制重新裁剪；浏览器回传和文件导入才执行上传校验。
检查上传大小不会触发 LLM 或提前压缩历史，合法的长历史仍在下次发送时按水位压缩。

## TTS 与 Fish Speech

| 变量 | 说明 |
| --- | --- |
| `ENABLE_TTS` | 后端 TTS 总开关 |
| `TTS_MCP_URL` / `TTS_MCP_TRANSPORT` | 对话后端到项目内 TTS MCP |
| `TTS_MCP_AUTOSTART` | Docker 启动时是否自动启动 MCP |
| `TTS_MAX_CONCURRENT_JOBS` / `TTS_JOB_TTL_SECONDS` | 合成并发与临时任务 TTL |
| `TTS_TRANSLATION_LLM_*` | 中文对白到日文配音文本；留空复用 `ROLEPLAY_LLM_*` |
| `TTS_TRANSLATION_MAX_TOKENS` | 默认 `1024` |
| `TTS_TRANSLATION_CONTENT_RETRIES` | 空内容/截断重试，默认 `2` |
| `TTS_TRANSLATION_REPAIR_ATTEMPTS` | 损坏 JSON 修复，默认 `2` |
| `TTS_TRANSLATION_PREFIX_CACHE_ENABLED` | 为可用供应商标记稳定前缀 |
| `TTS_TRANSLATION_THREAD_TTL_SECONDS` / `TTS_TRANSLATION_MAX_THREADS` | 翻译线程内存治理 |
| `FISHSPEECH_BASE_URL` / `FISHSPEECH_API_KEY` | 外部 Fish Speech HTTP 服务 |
| `FISHSPEECH_TIMEOUT_SECONDS` | 慢合成超时，默认 `900` |

Fish Speech 还支持音频格式、speaker 前缀、token 上限、top-p、温度和重复惩罚等
`FISHSPEECH_*` 参数，以 `.env.template` 为权威列表。完整链路见
[`tts_pipeline.md`](tts_pipeline.md)。

## 前端

`frontend/.env`：

| 变量 | 本地默认 | 说明 |
| --- | --- | --- |
| `VITE_API_BASE_URL` | `http://127.0.0.1:1111` | FastAPI 地址 |
| `VITE_API_ACCESS_KEY` | 空 | 与后端 `API_ACCESS_KEY` 匹配 |
| `VITE_ENABLE_TTS` | `true` | 是否显示 TTS 开关 |
| `VITE_BASE_PATH` | `/` | Vite 资源基础路径 |

GitHub Pages 构建使用 `.github/workflows/deploy-pages.yml` 中的值。所有 `VITE_*`
都是浏览器可读配置，不得存放 LLM API Key。

## 可选依赖

主链路直接使用 OpenAI 兼容 SDK，不依赖 LangChain。为以后的工具调用保留：

```bash
uv sync --extra langchain-mcp
```

如需进程内 CosyVoice 辅助模块：

```bash
uv sync --extra local-tts
```
