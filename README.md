# astrbot_plugin_orca_bridge

全平台通用的 AstrBot ↔ Orca 双向桥接插件（适配 AstrBot `>=4.29.4`，已在 `v4.30.5` 验证）。

Orca Bridge 将 Orca（支持 HTTP/HTTPS Webhook 的 AI Agent / 自动化工作流或自定义 Bot 服务）的会话框搬到任意 AstrBot 聊天平台上（如 `wechat_native`、`qq_official`、OneBot、Telegram、飞书、钉钉、Discord、企微等），并通过内置轻量异步 `aiohttp` HTTP 服务接收 Orca 的异步结果回发。

## 核心特性

- **全平台通用**：不绑定任何特定平台适配器，统一基于 `event.unified_msg_origin`（`umo`）标识会话，通过 `context.send_message(umo, chain)` 跨平台回发。
- **连续对话会话模式（把会话框搬到聊天窗口）**：支持 `/orca use <路由>`、空参数 `/<别名>` 进入连续对话，以及私聊/群聊触发后自动附着会话；后续直接发消息或图片即可续聊，支持空闲超时、`group_require_at` 与其他 `/` 指令透传。
- **多轮与多次触发优化**：
  - 持久化 `conversation_id` 与递增 `turn` 轮次（SQLite 存储，重启不丢失）。
  - 同会话严格 FIFO 串行锁，保证连续消息按到达顺序转发。
  - 入站 `message_id` 去重保护（60 秒窗口），防止平台重推重复触发。
  - 可选连发消息防抖合并（`coalesce_seconds`），将短时间内连发的文字/图片合并为一次 Webhook（`/orca exit`、`/orca new` 前自动 flush）。
  - 确认文案冷却抑制（`ack_cooldown_seconds`），连续发送时不刷屏，收到 Orca 非进度回发后自动重置。
- **多 Orca Bot 路由与快捷别名**：使用 AstrBot 原生 `template_list` 配置多条路由，支持 `/orca <路由名或别名> <内容>`、默认路由 `/orca <内容>` 以及快捷指令 `/<别名> <内容>`（支持 `/`、`／` 及 `@机器人` 前缀）。
- **严格发送者白名单（Fail-Closed）**：默认拒绝所有转发，支持 `sender_id`、`platform_name:sender_id`、`platform_id:sender_id`、平台白名单、群聊白名单、可选路由级白名单及管理员开关（默认关闭）；权限变更后自动清理失效的连续会话。
- **引用与附件元信息提取**：自动提取引用回复文本以及图片、文件、语音、视频元信息（不触发同步下载）。
- **安全异步回发与无状态主动推送服务**：基于 AstrBot 内置 `aiohttp.web`，支持 `GET /health`、`POST /reply` 与无状态 `POST /push`（Bearer Token 常量时间校验、命名推送目标 `push_targets` + Fail-Closed 白名单、会话授权持久化 SQLite + TTL、长文本智能分片、分片间隔节流与单次段数上限保护、支持 `status: "progress"` 与 `end_session: true` 控制会话生命周期）。
- **密钥零泄露**：Webhook payload 绝不包含 `auth_token`；WebUI 配置表单遮罩敏感字段（`webhook_url`、`auth_token`）；日志和错误回复自动脱敏所有 URL 与密钥。

## 安装方式

### 方式一：AstrBot 插件市场安装（推荐）

在 AstrBot WebUI「插件市场」中搜索 **Orca Bridge**（`astrbot_plugin_orca_bridge`）并点击安装。

### 方式二：WebUI 从 GitHub 安装

在 AstrBot WebUI「插件管理」中输入仓库地址：

```text
https://github.com/qiupo/astrbot_plugin_orca_bridge
```

### 方式三：AstrBot 容器内克隆

```bash
docker exec astrbot git clone https://github.com/qiupo/astrbot_plugin_orca_bridge.git /AstrBot/data/plugins/astrbot_plugin_orca_bridge
docker restart astrbot
```

## 快速配置（WebUI）

1. **获取自己的白名单 ID**：在任意已接入平台给机器人发送 `/orca whoami`，复制返回的 `推荐白名单条目`（格式 `platform_name:sender_id`）。
2. **填写白名单**：打开 AstrBot WebUI → 插件 → **Orca Bridge** → 配置：
   - `allowed_users`：填入你的 `platform_name:sender_id`（例如 `wechat_native:your_user_id`）。
   - `allow_astrbot_admins`：默认 `false`（仅在确认所有 AstrBot 管理员均可触发时开启）。
   - `allowed_platforms` / `allowed_groups`：按需限制平台或群聊（留空表示不限制，私聊不受 `allowed_groups` 拦截）。
3. **添加 Orca 路由**：在 `routes` 中点击添加「Orca Bot 路由」，填写：
   - `name`：路由名（例如 `review`）
   - `enabled`：是否启用
   - `description`：简短说明（会显示在 `/orca bots`）
   - `webhook_url`：Orca Bot 的 HTTP/HTTPS Webhook 地址
   - `aliases`：快捷指令别名（例如 `["复盘", "视频复盘"]`）
   - `ack_message`：即时确认文案，支持 `{route}`、`{turn}`、`{conversation_id}` 占位符，留空则不发确认
   - `timeout_seconds`：Webhook 超时秒数（默认 `15`）
   - `allowed_users`：可选路由级白名单（需同时满足全局白名单）
4. **配置连续对话会话（`session`）**：
   - `enabled`：默认 `true`，启用连续对话会话模式
   - `auto_attach_private`：默认 `true`，私聊触发路由后自动保持连续对话
   - `auto_attach_group`：默认 `false`，群聊触发路由后是否自动保持连续对话
   - `group_require_at`：默认 `true`，群聊连续对话需 `@机器人` 才转发（显式 `/orca`、`/` 别名不受影响）
   - `idle_timeout_minutes`：默认 `30` 分钟（`0` 表示永不自动超时），收发消息均会滑动续期
   - `pass_through_slash_commands`：默认 `true`，连续对话中放行 `/help`、`/reset` 等其他 `/` 指令给 AstrBot
   - `ack_cooldown_seconds`：默认 `15` 秒，连续触发时的确认文案冷却时间（收到 Orca 非 `progress` 回发后自动重置，`0` 表示每次都回复）
   - `coalesce_seconds`：默认 `0.0` 秒（立即串行转发）；建议设为 `1.5`~`3.0` 将短时间连发消息合并为一次 Webhook（上限 `30` 秒）
5. **配置回发服务（`reply_server`）**：
   - `enabled`：默认 `true`
   - `host`：默认 `0.0.0.0`
   - `port`：默认 `6189`
   - `public_base_url`：默认为空，请填写对外可访问基础 URL（例如 `http://<YOUR_HOST>:6189`），会自动拼接 `/reply` 写入 Webhook payload
   - `auth_token`：留空时自动在插件数据目录生成 `0600` 权限的 `reply_token.txt`（32 字节随机 hex）
   - `require_recent_session`：默认 `true`，仅允许回发近期白名单转发记录过的 `reply_id`/`umo` 或 `allowed_reply_umos`
   - `session_ttl_hours`：默认 `72` 小时，持久化到 SQLite（容器重启后仍有效）
   - `allowed_reply_umos`：可选兼容保留的固定 `umo` 白名单列表，允许在不依赖近期触发记录的情况下接收 `/reply` 或 `/push` 消息
   - `push_targets`：命名主动推送目标列表（`template_list`），每项含 `name`、`umo`、`enabled`（默认 `true`）、`note`；供定时任务通过 `target` 别名无状态推送
   - `max_chunk_chars`：长文本分片上限，默认 `1500`（摘要推送场景可适当调至 `2000`–`2500`）
   - `chunk_delay_seconds`：多段连续发送时在非末段后等待的秒数，默认 `0.5`（合法范围 `0.0`–`5.0`）
   - `max_chunks_per_request`：单次请求最大发送段数上限（`文本分片数 + 图片数`），默认 `6`（合法范围 `1`–`20`），超限直接返回 `400` 防止触发 `wechat_native` 静默熔断

### 查看自动生成的 `reply_token`

```bash
docker exec astrbot cat /AstrBot/data/plugin_data/astrbot_plugin_orca_bridge/reply_token.txt
```

如需自定义，直接在 WebUI 的 `reply_server.auth_token` 中填写强随机密钥并重载插件即可。

## 指令说明

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/orca <路由名或别名> <消息内容>` | 白名单 | 转发到指定 Orca Bot 路由（私聊默认自动进入连续对话） |
| `/orca <消息内容>` | 白名单 | 转发到 `default_route` 或唯一已启用路由 |
| `/<别名> <消息内容>` | 白名单 | 通过路由快捷别名触发（支持 `/`、`／`、`@机器人`） |
| `/<别名>`（不带内容） | 白名单 | 直接进入该路由的连续对话模式 |
| `/orca use <路由名或别名> [消息]` | 白名单 | 显式进入连续对话模式（别称：`chat`/`switch`/`bind`/`进入`/`切换`） |
| `/orca status` | 白名单 | 查看当前连续对话路由、剩余有效期、会话 ID、已发送轮次与待合并消息数 |
| `/orca new [路由名] [消息]` | 白名单 | 开启新对话（flush 待合并消息后重置 `conversation_id` 与轮次；别称：`reset`/`新对话`/`重置`） |
| `/orca exit` | 白名单 | 退出当前连续对话模式（flush 待合并消息；别称：`stop`/`leave`/`quit`/`退出`） |
| `/orca whoami`（或 `/orca id`、`/orca umo`） | 所有人 | 仅返回发送者自己的 `sender_id`、`platform_name`、`platform_id`、`umo` 与授权状态；在群聊中额外输出 3 段群推送推荐 UMO |
| `/orca bots` | 白名单 | 列出已启用路由名、别名与说明（绝不输出 Webhook URL 或密钥） |
| `/orca targets` | 白名单 | 列出已配置的命名推送目标名称、启用状态、类型（私聊/群聊）与备注（不输出完整 UMO 或密钥） |
| `/orca help` | 所有人 | 输出简短使用说明 |

命中指令、别名或连续会话消息后会调用 `event.stop_event()`，避免 AstrBot 默认 LLM 重复回复；连续对话中其他 `/` 指令在 `pass_through_slash_commands=true` 时会自动透传给 AstrBot。

## Webhook Payload（AstrBot → Orca，`schema_version: 1`）

```json
{
  "source": "astrbot_orca_bridge",
  "schema_version": 1,
  "request_id": "550e8400-e29b-41d4-a716-446655440000",
  "route": "review",
  "command": "复盘",
  "text": "帮我复盘今天这条视频",
  "raw_text": "/复盘 帮我复盘今天这条视频",
  "quote_text": "",
  "attachments": [
    {
      "type": "image",
      "name": "cover.png",
      "url": "https://example.com/cover.png"
    }
  ],
  "platform": {
    "name": "wechat_native",
    "id": "wechat_native"
  },
  "chat": {
    "type": "private",
    "group_id": "",
    "session_id": "user_example",
    "umo": "wechat_native:FriendMessage:user_example"
  },
  "sender": {
    "id": "user_example",
    "name": "Owner",
    "is_admin": false
  },
  "conversation": {
    "id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
    "turn": 1,
    "is_new": true,
    "previous_request_id": "",
    "trigger_mode": "command",
    "merged_messages": 1
  },
  "reply": {
    "enabled": true,
    "url": "http://<YOUR_HOST>:6189/reply",
    "reply_id": "550e8400-e29b-41d4-a716-446655440000",
    "umo": "wechat_native:FriendMessage:user_example"
  },
  "timestamp": "2026-12-22T23:00:00+08:00"
}
```

`conversation` 字段说明：
- `id`：跨轮次稳定的会话 UUID（执行 `/orca new` 后重置）。
- `turn`：当前会话已转发的轮次编号（从 `1` 递增）。
- `is_new`：是否为该会话的首轮消息。
- `previous_request_id`：上一轮的 `request_id`（首轮为空字符串）。
- `trigger_mode`：触发方式（`command` 或 `session`）。
- `merged_messages`：本次防抖合并的消息条数（未开启合并时为 `1`）。

> 安全说明：Webhook payload 中**绝对不会**包含 `reply_server.auth_token`。

## 回发服务 API（Orca → AstrBot）

### 健康检查 `GET /health`

```bash
curl -sS http://<YOUR_HOST>:6189/health
```

返回示例（无任何敏感信息）：

```json
{
  "ok": true,
  "plugin": "astrbot_plugin_orca_bridge",
  "version": "0.3.0",
  "reply_enabled": true,
  "push_targets": ["daily_group"],
  "platforms": [
    { "name": "wechat_native", "id": "wechat_native" },
    { "name": "qq_official", "id": "qq_official_example" }
  ]
}
```

`push_targets` 仅返回已启用的目标名称列表，绝不暴露原始 `umo`、备注或任何密钥。

### 无状态主动推送 `POST /push`

专用于 Orca 定时任务摘要推送等无上下文场景，必须携带 `Authorization: Bearer <YOUR_REPLY_TOKEN>`（缺失或错误返回 `401`）。

- 请求体支持 `target`（命名推送目标别名）或 `umo`（必须在已启用的 `push_targets` 或 `allowed_reply_umos` 中）；**不接受 `reply_id`**（传入即返回 `400`）。
- **强制 Fail-Closed**：忽略 `require_recent_session` 与 `sessions.db` 近期会话记录；未知目标返回 `404`，禁用目标或不在白名单的 `umo` 返回 `403`。
- **完全无状态**：不会调用 `touch_active_session` 或 `mark_reply_received`，绝不干扰正在进行的连续对话空闲超时或确认文案冷却。

```bash
curl -sS -X POST http://<YOUR_HOST>:6189/push \
  -H 'Authorization: Bearer <YOUR_REPLY_TOKEN>' \
  -H 'Content-Type: application/json' \
  -d '{
    "target": "daily_group",
    "text": "今日摘要：\n1. 任务完成\n2. 异常 0 项"
  }'
```

成功返回：

```json
{
  "ok": true,
  "target": "daily_group",
  "umo": "wechat_native:GroupMessage:account-demo|group|1234567890%40chatroom",
  "chunks_sent": 1,
  "parts_sent": 1
}
```

### 异步回发 `POST /reply`

必须携带 `Authorization: Bearer <YOUR_REPLY_TOKEN>`（缺失或错误返回 `401`）。

`reply_id`、`target` 与 `umo` 至少提供其一；同时提供时会校验一致性（不匹配返回 `403`）。传入 `target` 时会解析到已启用 `push_targets` 的 `umo`（未知目标返回 `404`，禁用目标返回 `403`），并继续走既有鉴权逻辑。

可选控制字段：
- `status`：字符串，设为 `"progress"` 表示中间进度消息，不会重置确认文案冷却计时。
- `end_session`：布尔值，设为 `true` 时在回发成功后自动退出当前连续对话会话。

```bash
curl -sS -X POST http://<YOUR_HOST>:6189/reply \
  -H 'Authorization: Bearer <YOUR_REPLY_TOKEN>' \
  -H 'Content-Type: application/json' \
  -d '{
    "reply_id": "<REQUEST_ID>",
    "text": "复盘完成：\n1. 开头钩子清晰\n2. 结尾可加强行动号召",
    "images": ["https://example.com/result.png"],
    "status": "final",
    "end_session": false
  }'
```

成功返回：

```json
{
  "ok": true,
  "umo": "wechat_native:FriendMessage:user_example",
  "chunks_sent": 1,
  "conversation_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "session_active": true
}
```

常见状态码：
- `400`：请求 JSON 格式错误、缺少目标字段、`/push` 携带了 `reply_id`、缺少 `text`/`images`、图片 URL 非法、`status`/`end_session` 类型错误，或分片数超限（`{"ok": false, "error": "too_many_chunks", "chunks_required": N, "max_chunks_per_request": M}`）。
- `401`：缺少或无效的 Bearer Token。
- `403`：`reply_id` 不存在/过期、`reply_id`/`target` 与 `umo` 不匹配、推送目标已禁用，或目标会话未获授权。
- `404`：命名推送目标不存在，或未找到对应 `umo` 的已加载平台适配器。
- `502`：底层平台发送消息异常。

## `wechat_native` 主动推送注意事项

- **真实 UMO 格式**：`wechat_native` 使用 `|` 分隔且 URL 编码的 `session_id`：
  - 私聊（3 段）：`wechat_native:FriendMessage:account-demo|private|wxid_example`
  - 群聊（推荐 3 段）：`wechat_native:GroupMessage:account-demo|group|1234567890%40chatroom`
  - 在群聊中执行 `/orca id`（或 `/orca umo` / `/orca whoami`）时，插件会自动剥离 `unique_session=true` 带来的末尾 `|<sender_id>` 并输出 3 段群推送推荐 UMO。
- **`LoopGuard` 防熔断保护**：`wechat_native` 在 60 秒内同一会话累计发出 `>=8` 段会触发 10 分钟静默熔断（且底层仍可能让 HTTP 返回 `200`）。本插件默认限制 `max_chunks_per_request=6`（按 `文本分片数 + 图片数` 计数，超限返回 `400 too_many_chunks`）并默认在非末段后等待 `chunk_delay_seconds=0.5` 秒。
- **媒体与文件边界**：`wechat_native` 暂不支持发送普通 `File` 组件；图片 URL 受公网与 `80`/`443` 端口限制，私网/环回地址图床会下载失败。

## `qq_official` 被动回复窗口说明

QQ 官方 Bot API（`qq_official`）对被动回复和主动推送存在平台侧限制（被动回复有效期窗口与主动消息配额）。如果 Orca 任务耗时较长，建议：
- 尽快通过 `POST /reply` 回发简短进度（可带 `"status": "progress"`）或最终结果；
- 如需无时间窗口限制的长时间异步汇报，优先从 `wechat_native` 或其他支持主动消息的平台触发。

## 开发与测试

```bash
uv run --with pytest --with pytest-asyncio --with aiohttp --with pyyaml pytest -v
uv run --with ruff ruff check .
```

## License

[MIT](./LICENSE)
