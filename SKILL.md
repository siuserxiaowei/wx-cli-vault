---
name: wx-cli
description: Use when the user asks about WeChat messages, contacts, conversations, chat history, missed/pending replies, transfers, favorites, moments (朋友圈), group digests (群聊精华/日报), stats, chat images/OCR, or needs to decrypt/search local WeChat macOS data. Combines pandorafuture/wx-cli (Rust encrypted direct-read engine, FTS, timeline, REST/SSE, media) with yichen-wechat-local-vault workflows (freshness gate, pending, transfers, favorites, moments, stats, digest-source, images OCR).
---

# wx-cli（融合增强版）— 微信本地数据引擎 + 高阶工作流

本 Skill 融合了两个项目的各自强项，且**只维护一套密钥与缓存（`wx-cli` 的 `keys.toml` + `~/Library/Caches/wx-cli/`），不落两份明文库**：

- **底层引擎（`wx-cli` Rust 二进制）**：直读加密库、SQLCipher KDF 复用、亚秒级 `message_fts.db` 全文搜索、`timeline` 跨会话时间线、人类可读相对时间、`watch` 实时监听、HTTP API + SSE、并行媒体/语音/视频号解码。
- **上层工作流（`scripts/wx_vault.py`）**：吸收 `yichen-wechat-local-vault` 的高阶分析能力——新鲜度闸门、`unread`、`members`、`stats`、`favorites`、`moments`、`pending`、`transfers`、`digest-source`、`images --ocr`、`doctor-keys`。

> **路径占位符：** `WX_VAULT=~/.agents/skills/wx-cli/scripts/wx_vault.py`
> **核心原则：** 给 Agent 分析时用 `--format json`；给用户展示时用默认 text。默认**保留 `wxid`/`username` 原始标识**方便 Agent 串联命令；对外分享报告时可在子命令前加 `--redact-identifiers`。

## 隐私与安全边界

- 绝不在回复或日志中输出 `keys.toml` 中的 `data_key`、`enc_keys`、`image_key` 或 `~/.config/wechat-keys.json` 明文。
- `wx_vault.py` 的消息正文统一经过 `message_display.py`：解析入群/撤回/链接/文件/嵌套转发 XML，拒绝 `<!DOCTYPE`/`<!ENTITY`，并对显式凭据字段（`aeskey`、`cdnurl`、`token`、`password` 等）脱敏。
- 涉及私聊/转账/漏看的大结果，优先用 `--output <路径>` 落成权限 `0600` 的私密文件，不要把整库原文贴进聊天。
- 当 `wx-cli` 输出 `[消息已隐藏]` 时，除非用户明确要求，不要主动加 `--show-hidden`。
- **只读原则**：不操作微信 UI，不修改微信源数据库。

## 强制新鲜度闸门（Freshness Gate）

默认就能拿到最新数据，不需要手动记着先刷新：

- **走 `wx-cli` 的命令**（`sessions`/`query`/`search`/`timeline`/`contacts`/`export`）**直接读取实时加密源库**，天然最新（秒级）。
- **走 `wx_vault.py` 的高阶命令**（`unread`/`members`/`stats`/`pending`/`transfers`/`favorites`/`moments`/`digest-source`/`images`）现在**默认开启自动新鲜度刷新**：运行前自动比对实时微信源 DB + WAL 与缓存时间戳，一旦发现源库有更新，自动执行 `wx-cli decrypt --incremental`（本机实测 ~12s）后再查询。
- 如只想查旧快照、跳过自动刷新，显式加 `--no-refresh`；如想强制重刷，加 `--refresh`；单独检查新鲜度用：
  ```bash
  python3 ~/.agents/skills/wx-cli/scripts/wx_vault.py freshness
  ```

## 怎么选命令（双层路由）

| 需求 | 推荐命令 | 说明 |
|------|----------|------|
| 当前状态 / 密钥与 SIP 诊断 | `wx-cli status` / `python3 $WX_VAULT doctor-keys` | 安全诊断，不打印密钥 |
| 环境检查 / 修复建议 | `wx-cli doctor --fix` | 检查 SIP/DevToolsSecurity/lldb/python3 |
| 提取密钥（首次/换账号） | `wx-cli key extract --timeout 120` | 需 SIP disabled |
| 手动录入已有密钥 | `wx-cli key set <account_id> <hex_key>` | 无需关 SIP，一次保存长期复用 |
| 增量刷新缓存 | `python3 $WX_VAULT refresh` | 封装 `wx-cli decrypt --incremental` |
| 最近会话列表 | `wx-cli sessions --limit 20` | 直读加密源库 |
| **未读会话汇总** | `python3 $WX_VAULT unread --refresh` | 只列未读 + 摘要 |
| 搜索联系人 | `wx-cli contacts --search <关键词>` | 支持昵称/备注/wxid/微信号/手机 |
| **群主、群公告、群成员** | `python3 $WX_VAULT members "<群名>" --refresh` | 读 `chat_room` + `chatroom_member` |
| 跨会话最近消息（默认 24h） | `wx-cli timeline --since 2h --chat-type private` | 直读加密源库 |
| 查某人/群消息 | `wx-cli query "<联系人>" --since 7d --limit 30` | 支持 `--around-sort-seq` / `--after-sort-seq` |
| 全局关键词搜索 | `wx-cli search "<词>" --since 30d --chat-type group` | 走 `message_fts.db` 亚秒级 |
| 关键词会话分布 | `wx-cli search "<词>" --since 7d --count-by talker` | 先看分布再 `--in <会话>` 细查 |
| **消息统计 + 发言排行 + 24h 分布** | `python3 $WX_VAULT stats "<会话>" --since 30d` | 支持 `--since`/`--until` |
| **漏看 / 待回复 / @我 / 引用我** | `python3 $WX_VAULT pending --since 48h --refresh` | 含待收转账、红包、未接来电 |
| **转账多币种汇总** | `python3 $WX_VAULT transfers --since 2026-01-01 --refresh` | 仅聊天转账，非微信支付账单 |
| **收藏夹检索** | `python3 $WX_VAULT favorites --type article --query "<词>"` | text/image/article/note/video_channel |
| **朋友圈检索** | `python3 $WX_VAULT moments --name "<联系人>" --since 30d` | 也支持 `--username`、`--keyword` |
| **群聊精华素材包** | `python3 $WX_VAULT digest-source "<群名>" --since-last --refresh` | 落盘 `sources/`、`profiles/`、`imgs/` |
| **聊天图片定位 / 解码 / OCR** | `python3 $WX_VAULT images "<会话>" --limit 10 --decode --ocr` | 精确匹配 `packed_info_data` md5 |
| 导出完整会话 | `wx-cli export "<联系人>" -o <目录> --all` | TXT/JSON，默认并行处理媒体 |
| 解密单张/批量 .dat 图片 | `wx-cli decode-image <路径> -d <account_data_dir>` | 自动推导 V2 密钥 |
| 提取语音 / 视频号解密 | `wx-cli media extract-voice` / `decrypt-video` | 语音需 `ffmpeg` 转 MP3 |
| HTTP API + SSE 服务 | `wx-cli server run` / `status` / `stop` / `restart` | 只读 REST + `/api/v1/events` |
| 实时监听新消息 | `wx-cli watch --format json` | 支持 `--poll` / `--fsnotify` |

## 常用高阶工作流

### 1. 漏看 / 待回复检查（`pending`）

`unread` 抓不到「对方已读但我没回」「群里 @我/引用我」「超时退回转账」「未接来电」。用 `pending`：

```bash
python3 $WX_VAULT pending --since 7d --refresh -o ~/Documents/wechat-pending/latest.json
python3 $WX_VAULT pending --since last --previous ~/Documents/wechat-pending/latest.json --refresh
```

- 覆盖：私聊对方最后发言我未回（默认回看 `--pending-days 7`）、群里 `@我` / 引用我 / 提到我昵称备注 / `@所有人`（每群最多 2 条，提醒群排前）、待收与超时退回转账、转出未收、私聊红包、未接/拒接来电。
- `--since last --previous <上次.json>` 从上次终点接续，并把上期已列且无新消息的私聊标为「上期已列出」。

### 2. 群聊精华 / 日报素材包（`digest-source`）

```bash
python3 $WX_VAULT digest-source "<群名>" --since 2026-12-01 --until 2026-12-19 --refresh
python3 $WX_VAULT digest-source "<群名>" --since-last --data-root ~/Documents/wechat-digests --refresh
```

输出目录 `{data_root}/{group_id}-{group_name}/`：
- `sources/*.json` & `sources/*.md`：消息素材、发言排行、画像候选（>=3 条）。
- `profiles/` & `profiles-roast/`：普通版与毒舌版群友画像分开存放。
- `imgs/`：图片说明扩展点（`{message_id}.txt`）。
- **不会自动更新 `history.json`**：摘要最终确认后，再写入 `history.json` 的 `last_digest.last_message_timestamp`，避免半成品污染「从上次继续」。
- 大群/长周期先读 `sources/*.md` 再总结，不要把几百上千条原始消息直接塞进对话。
- 毒舌版不得做人身攻击、健康/家庭/身份属性推断或用时间戳推断作息/所在地。

### 3. 聊天图片精确定位 + 解码 + 本地 OCR（`images`）

不要按 XML 里的 `md5` 或文件修改时间盲找附件。`wx_vault.py images` 严格从 `packed_info_data` 提取哈希，定位 `msg/attach/<md5(chat)>/<YYYY-MM>/Img/`，调用 `wx-cli decode-image` 解码，并用本机 Vision（不可用时回退 Tesseract）识字：

```bash
python3 $WX_VAULT images "<群名或联系人>" --since 7d --limit 10 --decode --ocr --refresh
```

OCR 文字只是候选，关键数字/截图请用原图核对；未解码时不要编造图片内容。

### 4. 转账多币种汇总（`transfers`）

```bash
python3 $WX_VAULT transfers --since 2026-01-01 --refresh
python3 $WX_VAULT transfers --chat "<联系人>" --since 30d --format json --refresh
```

- 按 `transferid` 去重关联发起/收款/退还，多币种分开合计（CNY/USD/HKD/EUR/GBP/JPY）。
- 同 ID 冲突、跨会话重复、身份不明、缺 ID 的记录会标 `issues` 且**不计入收支合计**。
- **范围声明**：仅覆盖聊天里的转账消息，不是微信支付账单。

### 5. `wx-cli` 搜索与时间线技巧

- 关键词命中多时，先跑 `wx-cli search "<词>" --since 30d --count-by talker` 看分布，再 `--in "<会话>"` 细读，需要上下文用 `sort_seq` 调 `wx-cli query "<会话>" --around-sort-seq <seq> --context 10`。
- 通用时间参数（`wx-cli` 与 `wx_vault.py` 一致）：Unix 秒、`90m`/`12h`/`7d`/`30d`/`2w`、`now`/`today`/`yesterday`、`2026-12-01`、`2026-12-01T08:00`。
- 联系人和会话隐藏规则在 `~/Library/Application Support/wx-cli/config/settings.toml`（`ignore_contacts` / `ignore_tags`）。

## 密钥与同事机排查

为什么有的机器不用获取密钥、有的需要？
- WeChat macOS 数据库默认加密；**每个新设备/新账号首次使用**必须写入一次密钥到 `~/Library/Application Support/wx-cli/config/keys.toml`，之后长期复用。

排查顺序：
```bash
python3 $WX_VAULT doctor-keys          # 1. 安全查看 SIP、各账号密钥状态（不打印密钥）
wx-cli doctor --fix                    # 2. 检查 LLDB/DevToolsSecurity/python3
wx-cli key extract --timeout 120       # 3a. SIP 已关闭时推荐（重启微信提取全库 raw_key）
wx-cli key set <account_id> <hex_key>  # 3b. 已有 32 字节 hex 密钥时直接录入（无需关 SIP）
```

- 若 `task_for_pid failed (kern_return=5)`：说明 SIP 开启，需 Recovery Mode 执行 `csrutil disable`，或改用 `key set` / `yichen-wechat-local-vault` 的 Frida 签名副本方案作为备选。
- **WeChat 4.1.15+ / 4.2.x 版本提示**：请确保运行的是从 `main` 编译的最新 `wx-cli`（已移除旧版 `4.1.7/4.1.8` 白名单限制，兼容 4.1.7+）；切勿用重签名副本长期登录主力微信号。
- **重启 SIP**：`keys.toml` 已存好完整密钥后，日常查询与自动增量刷新**不依赖**关闭 SIP；需要时可在 Recovery Mode 执行 `csrutil enable` 恢复系统完整性保护。
- 若本机同时存在旧版 `~/.config/wechat-keys.json`（分库旧 key），日常统一复用 `wx-cli` 的 `keys.toml`，无需维护两套。

## JSON 结构速查（`wx-cli`）

- `sessions` item: `username`, `display_name`, `avatar_url?`, `summary`, `sort_timestamp`, `direction?`
- `contacts` item: `user_name`（有下划线）, `alias`, `remark`, `nick_name`, `avatar_url?`, `phone`, `labels`
- `query` item: `sort_seq`, `server_id`, `msg_type`, `sender`, `content`, `direction`
- `timeline` item: `sort_seq`, `server_id`, `msg_type`, `sender`, `talker`, `talker_display_name`, `create_time`, `direction`, `snippet`
- `search --count-by talker` item: `talker`, `talker_display_name`, `chat_type`, `hits`, `last_create_time`（外层含 `total_hits`）
- JSON 走 stdout，诊断信息走 stderr；编程解析时分离采集。

## 文件路径

| 类别 | 路径（macOS） |
|------|---------------|
| 密钥与设置 | `~/Library/Application Support/wx-cli/config/` |
| 解密缓存（单一真源） | `~/Library/Caches/wx-cli/<account_id>/db_storage/` |
| 服务状态 / 日志 | `~/Library/Application Support/wx-cli/state/` · `~/Library/Logs/wx-cli/` |
| 群聊摘要素材默认目录 | `~/Documents/wechat-digests/` |
| 融合版 Skill 脚本 | `~/.agents/skills/wx-cli/scripts/` |
