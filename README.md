# astrbot_plugin_orca_bridge

全平台通用的 AstrBot ↔ Orca 双向桥接插件（适配 AstrBot `>=4.29.4`，已在 `v4.30.5` 验证）。

支持将任意 AstrBot 平台（如 `wechat_native`、`qq_official`、OneBot、Telegram、飞书、钉钉、Discord、企微等）的授权指令转发至多个 Orca Bot Webhook，并通过内置轻量异步 `aiohttp` HTTP 服务接收 Orca 的异步回发消息。

## 核心特性

- **全平台通用**：不绑定任何特定平台适配器，统一基于 `event.unified_msg_origin`（`umo`）标识会话，通过 `context.send_message(umo, chain)` 跨平台回发。
- **多 Orca Bot 路由与快捷别名**：使用 AstrBot 原生 `template_list` 配置多条路由，支持 `/orca <路由名或别名> <内容>`、默认路由 `/orca <内容>` 以及自定义快捷指令 `/<别名> <内容>`（支持 `/`、`／` 及 `@机器人` 前缀）。
- **严格发送者白名单（Fail-Closed）**：默认拒绝所有转发，支持 `sender_id`、`platform_name:sender_id`、`platform_id:sender_id`、平台白名单、群聊白名单、可选路由级白名单及管理员开关（默认关闭）。
- **引用与附件元信息提取**：自动提取引用回复文本以及图片、文件、语音、视频元信息（不触发同步下载）。
- **安全异步回发服务**：基于 AstrBot 内置 `aiohttp.web`，支持 `GET /health` 与 `POST /reply`（Bearer Token 常量时间校验、会话授权持久化 SQLite + TTL、长文本智能分片）。
- **密钥零泄露**：Webhook payload 绝不包含 `auth_token`；日志和错误回复自动脱敏所有 URL 与密钥。

## 安装方式

### 方式一：AstrBot 容器内克隆（推荐）

```bash
docker exec astrbot git clone https://github.com/qiupo/astrbot_plugin_orca_bridge.git /AstrBot/data/plugins/astrbot_plugin_orca_bridge
docker restart astrbot
```

### 方式二：WebUI 从 GitHub 安装

在 AstrBot WebUI「插件管理」中输入仓库地址：

```text
https://github.com/qiupo/astrbot_plugin_orca_bridge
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
   - `ack_message`：即时确认文案，支持 `{route}` 占位符，留空则不发确认
   - `timeout_seconds`：Webhook 超时秒数（默认 `15`）
   - `allowed_users`：可选路由级白名单（需同时满足全局白名单）
4. **配置回发服务（`reply_server`）**：
   - `enabled`：默认 `true`
   - `host`：默认 `0.0.0.0`
   - `port`：默认 `6189`
   - `public_base_url`：对外可访问地址（例如 `http://192.168.123.43:6189`），自动拼接 `/reply` 写入 Webhook payload
   - `auth_token`：留空时自动在插件数据目录生成 `0600` 权限的 `reply_token.txt`（32 字节随机 hex）
   - `require_recent_session`：默认 `true`，仅允许回发近期白名单转发记录过的 `reply_id`/`umo` 或 `allowed_reply_umos`
   - `session_ttl_hours`：默认 `72` 小时，持久化到 SQLite（容器重启后仍有效）
   - `allowed_reply_umos`：可选允许主动推送的固定 `umo` 列表
   - `max_chunk_chars`：长文本分片上限，默认 `1500`

### 查看自动生成的 `reply_token`

```bash
docker exec astrbot cat /AstrBot/data/plugin_data/astrbot_plugin_orca_bridge/reply_token.txt
```

如需自定义，直接在 WebUI 的 `reply_server.auth_token` 中填写强随机密钥并重载插件即可。

## 指令说明

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/orca <路由名或别名> <消息内容>` | 白名单 | 转发到指定 Orca Bot 路由 |
| `/orca <消息内容>` | 白名单 | 转发到 `default_route` 或唯一已启用路由 |
| `/<别名> <消息内容>` | 白名单 | 通过路由快捷别名触发（支持 `/`、`／`、`@机器人`） |
| `/orca whoami` | 所有人 | 仅返回发送者自己的 `sender_id`、`platform_name`、`platform_id`、`umo` 与授权状态 |
| `/orca bots` | 白名单 | 列出已启用路由名、别名与说明（绝不输出 Webhook URL 或密钥） |
| `/orca help` | 所有人 | 输出简短使用说明 |

命中指令或别名后会调用 `event.stop_event()`，避免 AstrBot 默认 LLM 重复回复。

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
  "reply": {
    "enabled": true,
    "url": "http://192.168.123.43:6189/reply",
    "reply_id": "550e8400-e29b-41d4-a716-446655440000",
    "umo": "wechat_native:FriendMessage:user_example"
  },
  "timestamp": "2026-12-22T23:00:00+08:00"
}
```

> 安全说明：Webhook payload 中**绝对不会**包含 `reply_server.auth_token`。

## 回发服务 API（Orca → AstrBot）

### 健康检查 `GET /health`

```bash
curl -sS http://<NAS_HOST>:6189/health
```

返回示例（无任何敏感信息）：

```json
{
  "ok": true,
  "plugin": "astrbot_plugin_orca_bridge",
  "version": "0.1.0",
  "reply_enabled": true,
  "platforms": [
    { "name": "wechat_native", "id": "wechat_native" },
    { "name": "qq_official", "id": "default_1906594458" }
  ]
}
```

### 异步回发 `POST /reply`

必须携带 `Authorization: Bearer <YOUR_REPLY_TOKEN>`（缺失或错误返回 `401`）。

`reply_id` 与 `umo` 至少提供其一；同时提供时会校验一致性（不匹配返回 `403`）。

```bash
curl -sS -X POST http://<NAS_HOST>:6189/reply \
  -H 'Authorization: Bearer <YOUR_REPLY_TOKEN>' \
  -H 'Content-Type: application/json' \
  -d '{
    "reply_id": "<REQUEST_ID>",
    "text": "复盘完成：\n1. 开头钩子清晰\n2. 结尾可加强行动号召",
    "images": ["https://example.com/result.png"]
  }'
```

成功返回：

```json
{
  "ok": true,
  "umo": "wechat_native:FriendMessage:user_example",
  "chunks_sent": 1
}
```

常见状态码：
- `400`：请求 JSON 格式错误、缺少 `reply_id`/`umo`、缺少 `text`/`images` 或图片 URL 非法。
- `401`：缺少或无效的 Bearer Token。
- `403`：`reply_id` 不存在/过期、`reply_id` 与 `umo` 不匹配或目标会话未获授权。
- `404`：未找到对应 `umo` 的已加载平台适配器。
- `502`：底层平台发送消息异常。

## `qq_official` 被动回复窗口说明

QQ 官方 Bot API（`qq_official`）对被动回复和主动推送存在平台侧限制（被动回复有效期窗口与主动消息配额）。如果 Orca 任务耗时较长，建议：
- 尽快通过 `POST /reply` 回发简短进度或最终结果；
- 如需无时间窗口限制的长时间异步汇报，优先从 `wechat_native` 或其他支持主动消息的平台触发。

## 开发与测试

```bash
uv run --with pytest --with pytest-asyncio --with aiohttp --with pyyaml pytest -v
```

## License

[MIT](./LICENSE)
