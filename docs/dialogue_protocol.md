# 对话与历史协议

本文档记录单角色页面的剧情事件、结构化回复、SSE 和历史兼容行为。
多角色场景见 [`director_mode_v1.md`](director_mode_v1.md)，系统依赖边界见
[`dialogue_architecture.md`](dialogue_architecture.md)。

## 能力协商

`GET /capabilities` 用于 GitHub Pages 前端与 HF 后端分开升级时协商能力。

- `dialogue_events >= 1`：支持说话者和剧情事件类型。
- `context_event_batch >= 1`：支持“加入”多条事件后只生成一次回复。
- `director_mode >= 1`：支持多角色导演页面。
- `tts_jobs >= 1`：后端启用异步 TTS 任务。

新版页面发现后端缺少 `browser_owner_token: 1` 或 `/capabilities` 时，可在本机查看并导出旧对话。私人 API 写入和自动恢复会在后端升级后启用。

## 剧情事件 v1

原有 `/chat` 和 `/chat_stream` 端点保持不变。剧情请求可选增加：

```json
{
  "session_id": "...",
  "message": "夜幕降临，窗外开始下雨。",
  "speaker": {
    "actor_id": "narrator",
    "actor_type": "narrator",
    "display_name": "环境",
    "role_in_scene": "environment"
  },
  "event_type": "scene_event"
}
```

当前单角色页面提供：

- `dialogue`：训练员对白。
- `action`：训练员动作。
- `scene_event`：时间、天气、地点等环境变化。

“加入”只把事件放入浏览器待发送列表，不请求 LLM。“发送”将前面事件作为
`context_events` 按顺序提交，最后一条作为本轮 `message`，整组只生成一次
角色回复。

事件会把 `actor`、`event_type`、`target_actor_ids` 和 `event_schema_version`
写入 JSONL、浏览器缓存和导出数据。LLM 上下文使用 `【训练员对白】`、
`【训练员动作】`和 `【环境变化】` 等明确标签。

## JSON 回复 v2

角色模型默认被要求只输出：

```json
{
  "action": "角色自己的动作、神态或心理；没有则写无",
  "dialogue": "角色自己说出的对白"
}
```

`POST /chat` 返回：

```json
{
  "action": "光钻轻轻点头。",
  "dialogue": "训练员，我们开始今天的训练吧。",
  "message": {
    "schema_version": 2,
    "role": "assistant",
    "content": "训练员，我们开始今天的训练吧。",
    "action": "光钻轻轻点头。",
    "dialogue": "训练员，我们开始今天的训练吧。",
    "source_format": "json_v2"
  }
}
```

关闭 JSON 主链路（`LLM_JSON_OUTPUT_MODE=disabled`）后会退回旧“动作：/对白：”两行
文本协议，仅用于兼容和调试。

## SSE 流式行为

JSON 模式不会将半截 JSON token 直接发给前端。后端等待完整内容，解析、
校验后发送：

```text
event: structured_reply
data: {"action":"...","dialogue":"...","message":{...}}

event: done
data: {}
```

`disabled` 模式保留旧 token stream。

## `response_format` 能力降级

`LLM_JSON_OUTPUT_MODE=auto` 优先尝试：

```json
{"type":"json_object"}
```

如果上游明确返回 `response_format` / `json_object` unsupported、unknown 或
unrecognized 类 400/422 错误，本轮自动重试 prompt-only JSON，并在当前进程记住
该 Base URL + model 不支持 JSON mode。

API Key、模型名和 Base URL 等普通错误不会被当成能力降级。

## 解析失败与重生成

默认失败链路：

1. 正常 JSON 请求使用初始输出预算。
2. 若上游返回 `finish_reason=length`，丢弃截断内容，保持本阶段原始
   `messages` 不变，将 `max_tokens` 翻倍后有界重试；截断内容不会进入 repair。
3. `finish_reason=stop` 但输出为空或只有空白时，直接用原始 `messages` 和原输出模式
   重试，不追加空 assistant 或修复指令。非空内容无法通过 JSON 校验时，才进行
   prompt-only JSON 修复。两种分支共用现有重试次数上限。
4. 修复仍失败时，移除失败输出，基于最近训练员事件重生成。
5. 仍无可用 `dialogue` 才返回角色中性安全提示：
   `抱歉，刚才有点没听清，可以再说一次吗？`

默认角色初始预算为 `6144`，导演计划初始预算为 `6144`；动态重试最多两次，
并受 `LLM_JSON_MAX_DYNAMIC_TOKENS=12288` 硬上限约束。每次上游响应的日志会记录
`finish_reason`、`completion_tokens`、`reasoning_tokens` 与缓存 token，方便定位
思考模型消耗和输出截断。

安全提示以 `source_format=parse_error` 写入历史，不包含任何角色名、角色自称或
特定训练员称呼。

`parse_error` 不会提交 TTS。在导演模式中，还会停止本轮剩余角色回应，
避免其他角色把安全提示当作真实剧情继续接话。

单角色页面支持重生成上一轮/编辑上一句。导演模式支持重生成最后一条
角色回复，详细 revision 行为见 [`director_mode_v1.md`](director_mode_v1.md)。

## 历史与导入导出

- Assistant 记录保存 `schema_version=2`、`content`、`action`、`dialogue` 和
  `source_format`。
- 校验后字段和内容未被修改的原始 JSON，以内部 `model_content` 字段保存在
  后端 JSONL 中，后续请求直接使用原文，避免重新序列化最近一条模型回复。
  现在也随历史、启用记忆时的新回复及浏览器导出保留，恢复时重新校验它与公开字段一致。
- 旧历史、浏览器导入及经过规范化修改的回复，内部仍保留稳定自然语言标签，
  归档、浏览器缓存和压缩记忆的校验规则不变。启用 JSON 回复时，**仅在构造模型
  请求时**将历史角色回复转换为 `{"action":"…","dialogue":"…"}`，避免两行文本
  示例与 JSON 输出约束冲突；关闭 JSON 模式仍使用原来的两行格式。
  不重写历史或要求清空/重新导入缓存，匹配的已有压缩记忆继续有效。
  没有原始 JSON 的旧导出只能恢复公开剧情语义，不能还原原始 JSON 的空格及排版；
  升级时这部分模型前缀改变一次，之后保持稳定。已有有效 `model_content` 则逐字保留。
- `/history/import` 可导入 v2 JSON，也兼容旧 `role/content`、旧两行文本和项目
  Markdown 导出。
- `replace_current=true` 且 `messages=[]` 会清空当前 session 上下文。
- JSON 是权威恢复格式；Markdown 主要供人阅读，末尾附带 v2 JSON block。
- 单角色可携带可选 `context_checkpoint`，包含记忆、覆盖范围与原文/提示词指纹。
  原文和记忆一并存入 IndexedDB；不匹配的记忆不会应用到导入后的历史。
  压缩、SSE 进度事件及恢复接口见[长历史记忆](dialogue_memory.md)。

所有会话、历史、用量和配音任务请求携带每浏览器独立的 `X-User-Token`。
服务端从凭据派生所有者 UUID，在读写前验证归属。`GET /sessions` 只列出本浏览器的会话。
单聊的加载、导入和列表响应只返回客户端使用的元数据。

`source=browser_recovery` 表示客户端提交完整的本机存档。服务端按凭据核对当前会话及已落盘的同角色历史。空盘可直接恢复，已有历史为本机记录的前缀时仅追加缺失部分。已明确清空、出现不同内容或其他会话刚写入时返回 `409`，页面保留本机记录供查看、导出和手动选择。`GET /history?restored_only=true` 可单独查看管理员恢复的副本。指定角色并读取完整副本时，响应也包含通过原文及提示词指纹校验的压缩记忆。

## TTS 边界

只有校验成功、当前新生成的角色 `dialogue` 能提交 TTS。训练员输入、环境事件、
旁白、动作字段、`parse_error` 和 TTS 关闭期间的旧回复都不会被补合成。

详细翻译、MCP、Fish Speech、异步任务和缓存边界见
[`tts_pipeline.md`](tts_pipeline.md)。
