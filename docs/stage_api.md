# 校园游戏的 Stage API v1

游戏持有地图、时钟、碰撞、课表、物品和存档。Stage 负责给出对白和动作提议。确认移动完成前，游戏保留最终决定权。整个回合用一次 HTTP JSON 请求返回，沿用已有的访问密钥和浏览器身份认证。普通单聊、流式对话及导演会话都不需要发送下列新增字段。

## 1. 协商能力

先查询 `GET /stage/capabilities`。原有版本名和动作类型保持不变。只有服务端声明相应字段为 1 时才启用扩展。

| 能力 | 游戏行为 |
| --- | --- |
| `player_character` | 创建会话时可选学生身份。未声明时只能用训练员 |
| `client_turn_id` | 每次新交谈生成唯一 ID，网络重试复用 ID 和原请求体 |
| `world_revision` | 传入当前游戏版本，收到回包时检查是否还适用 |
| `allowed_actions` | 限制本轮支持的动作，包含 `dialogue.say` |
| `action_results` | 为有 ID 的动作提交执行结果 |
| `activity_invites` | 在单人交谈中展示由玩家确认的活动邀约 |
| `invitation_planner` | 支持扩展活动、按时段规划、改约和取消 |
| `session_recovery` | 查询当前会话或用游戏存档中的简短前情新建会话 |

从受信任的服务端转发配置的 `X-API-Key`，浏览器使用独立的 `X-User-Token`。不要把访问密钥放进前端构建产物。回合里的 `user_uuid` 取自会话响应。用户令牌不匹配时无法查询或操作别人的会话。

## 2. 建立角色绑定

`POST /stage/sessions` 的示例请求如下。

```json
{
  "player_character_name": "特别周",
  "character_names": ["无声铃鹿"],
  "custom_scene": {
    "name": "主楼大厅",
    "initial_state": {"location": "主楼大厅", "time": "08:10"}
  }
}
```

省略 `player_character_name` 时默认为训练员。学生身份由服务端角色卡解析，逻辑 ID 固定为 `player`，玩家不能同时担任受控角色。只从 `participants[].actor` 中选择 ID 不等于 `player` 的参演学生。用服务端实际返回的 `actor_id` 替换下例中的 `<actor_id>`。游戏可以继续使用自己的角色 ID。

## 3. 提交一个回合

`POST /stage/turn` 同时发送玩家输入和游戏快照。以下请求只允许面向、走近锚点和发言。

```json
{
  "session_id": "<session_id>",
  "user_uuid": "<user_uuid>",
  "client_turn_id": "talk-47",
  "world_revision": 18,
  "allowed_actions": ["actor.face", "actor.move_to", "dialogue.say"],
  "events": [
    {"event_type": "scene_event", "content": "周一早晨，特别周和无声铃鹿在大厅。"},
    {"event_type": "dialogue", "content": "一起去图书馆看书吗？"}
  ],
  "actor_bindings": [{"agent_actor_id": "<actor_id>", "stage_actor_id": "silence-suzuka"}],
  "live_stage": {
    "schema_version": "live_stage.v1",
    "stage_id": "tracen_spring",
    "scene_id": "main_lobby",
    "actors": [
      {"actor_id": "special-week", "tile": {"x": 23, "y": 29}, "facing": "left", "locomotion": "idle", "control_owner": "player"},
      {"actor_id": "silence-suzuka", "tile": {"x": 22, "y": 29}, "facing": "right", "locomotion": "idle", "control_owner": "agent"}
    ],
    "anchors": [{"id": "read_19_28", "display_name": "图书馆桌座"}]
  }
}
```

服务返回 `agent_stage_turn.v1`。新增的回合 ID 和世界版本按原值回传。省略 `allowed_actions` 沿用原动作集合，传空数组会得到空的 `stage_actions`，公开 `events` 仍保留。导演动作有数量上限，角色对白另行追加。播放时只从一个来源显示对白。

- 同一用户、同一会话内缓存最近 `replay_window` 个带 ID 的成功回合，默认 16 个。重复请求返回原结果，包含相同的动作 ID。客户端也要去重。超过窗口、会话过期或进程重启后不能依赖此缓存。
- 同一 ID 搭配不同请求或新请求的版本低于已确认版本时返回 409。版本由游戏维护，允许同版本继续谈话。重放可能返回较早的版本，播放前还要核对当前玩家、区域、会话、回合和版本。
- 生成途中失败不会提交这轮的事件和回执。上游已经消耗的调用无法撤销。重试时复用完全相同的请求，避免在失败尚不明确时另起回合。
- 角色回复多次解析失败时返回 502。重试可以复用之前已完成且内容匹配的压缩草稿。

### 会话与模型缓存

同一段交谈沿用 `session_id`，每轮提交新增事件和完整的 `live_stage`。游戏切换地图时，服务端会把新地图快照追加到导演上下文。相同舞台和地图内，导演按 ID 接收角色与锚点的变化。路径数据 `activity_paths` 仅保留在客户端请求和回合一致性校验中。自定义模板的随机 ID 只用于会话和存档，开场时间、旁白通过初始状态和事件传给模型。

本轮只绑定一名角色时，角色先回复，导演再依据其对白规划动作。若 `allowed_actions` 显式传入空数组或仅包含 `dialogue.say`，服务端省去本轮动作规划。下次规划会把期间的对白和回执作为前情提供。多名角色同时绑定时，由导演先安排发言顺序。缓存诊断字段见[模型请求诊断](configuration.md#模型请求诊断)。

## 4. 确认执行结果

带 `client_turn_id` 的回合为每个非对白动作分配 `action_id`。例如玩家等待回复时已离开大厅，游戏丢弃旧动作，在下一轮的最新快照和角色绑定中附上以下字段。

```json
{
  "client_turn_id": "talk-48",
  "world_revision": 19,
  "action_results": [
    {"action_id": "<action_id>", "status": "interrupted", "reason": "玩家已离开大厅"}
  ]
}
```

允许 `completed`、`blocked`、`interrupted`、`failed`。每轮最多 32 条，每条原因最多 240 字符。回执会成为本轮玩家输入前的一条环境事件，合计最多 20 条事件、10000 个字符。只发回执时提供 `events: []`，仍会触发一次模型回合。回执需要同一舞台和原角色绑定。角色已经离开当前区域时，用真实的 `remote_actors` 和对应的 `scene_id` 表示。每个会话至多保留最近 `pending_action_limit` 条待确认动作，默认 64 条。未知、已确认或被淘汰的 ID 返回 409，同一条回执不会重复写入历史。

### 结伴同行

校园客户端先检查 `action_types` 是否包含 `actor.follow` 和 `actor.stop_follow`，在 `allowed_actions` 中只提供当前可用的动作。同行目标采用 `live_stage.actors` 中玩家的实际 `actor_id`。跟随距离为 1 至 4 格。收到动作与对白后，客户端先让玩家确认，再更新本地队伍。玩家确认后回传 `completed`，拒绝或关闭用 `interrupted`，日程冲突用 `blocked`。

下次交谈的角色快照包含 `following_actor_id` 和 `follow_distance_tiles`。组队行走、穿过门口、离队与活动结算都在客户端执行，无需逐帧请求。一次自由交谈仍然只绑定当前同学，同行队友由游戏控制。

## 5. 活动邀约

客户端确认 `activity_invites=1` 且动作表包含 `activity.invite` 后，可在附带回合 ID 和世界版本的一对一交谈中提供可预约时段。游戏决定日期、地点、资格和奖励，模型只能挑选本轮可用的类型。下面是回合中的相关字段，其他信息同前。

```json
{
  "allowed_actions": ["dialogue.say", "activity.invite"],
  "live_stage": {
    "invitation_options": [
      {"kind": "practice", "summary": "今天 15:00–18:00 在训练场看台合练"},
      {"kind": "picnic", "summary": "周六 10:00–15:00 在滑梯公园花亭野餐"},
      {"kind": "shopping", "summary": "今天 16:00–20:00 在商店街花铺碰面"}
    ]
  }
}
```

支持 `invitation_planner=1` 的客户端可提供最多 16 个不同 kind 的候选，每项可带 `operation`。默认 `book`，另有 `move` 和 `cancel`。仅由游戏根据玩家原话和存档生成变更。导演仍只回传 kind。玩家确认后由本机复核并原子更新，拒绝时保留原约。旧客户端继续使用默认的三类新约。新增活动有食堂用餐、喝咖啡、自习、赛事研究、游泳、力量、面谈、复盘、祈愿、观赛、散步、做客和回寮。

建议在本轮环境事件中同时列出日程供角色参考。导演根据角色对白最多提出一项匹配的邀请。同行 `actor.follow` 与邀约 `activity.invite` 共用一个确认名额，按导演输出顺序保留首个合法提议。服务仅返回同屏发言角色的 `type`、`actor_id`、`kind` 和 `action_id`。没有可用时段时，从可用动作里移除 `activity.invite`。

游戏展示邀约卡，在玩家确认时再次检查本地日程。下一轮用 `accepted` 或 `declined` 回传玩家决定。离开可以用 `interrupted`，遇到日程冲突用 `blocked`。普通位移动作不能用邀约回执，邀约也不能用 `completed`。接受预约后仍需到场完成活动。

## 6. 断线和恢复

先调用 `GET /stage/sessions/{session_id}` 读取最后提交的公开快照、`world_revision` 和 `pending_actions`。待确认列表用于对账，不能直接重新执行。404 时先查验浏览器身份。若会话确已失效，向 `POST /stage/sessions/recover` 发送创建请求，另加非空 `confirmed_context` 字符串，最多 4000 字符。只写游戏已确认的共同经历。

恢复会分配新的会话 ID，重新加载角色，回合计数从 0 开始。旧动作、缓存、隐藏计划及其他会话的历史不会导入。恢复后按新会话响应重新绑定角色。内存中的会话和去重缓存仅在当前服务进程有效。新建 Stage 历史写到 `DIRECTOR_HISTORY_DIRECTORY/stage/owners-v1`，原有导演历史目录保持不变。

## 离线验证

在仓库根目录运行以下命令。测试使用临时存储和模拟模型响应，不连接在线服务。

```sh
.venv/bin/python -B -m unittest tests.test_stage_game tests.test_stage_integration tests.test_server_app tests.test_dialogue_routes tests.test_director_routes
```
