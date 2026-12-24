---
name: wx-cli
description: Use when the user asks about WeChat messages, contacts, conversations, chat history, customer follow-ups, missed/pending replies, transfers, favorites, moments (朋友圈), group digests (群聊精华/日报), stats, chat images/OCR, or needs to decrypt/search local WeChat macOS data. Powered by the unified `wxv` CLI (`wx-cli-vault-v2` 0.2.0) over `pandorafuture/wx-cli` with single `keys.toml` and cache reuse.
---

# wx-cli（`wxv` 融合统一版）— 微信本地数据引擎 + 销售追问/工作流层

本 Skill 统一收敛至全局命令 **`wxv`**（由 `~/Projects/wx-cli-vault-v2` 提供，软链至 `~/.local/bin/wxv`，无需激活 venv），底层复用 `pandorafuture/wx-cli` 与同一套密钥及缓存（`keys.toml` + `~/Library/Caches/wx-cli/`），不落两份明文库。

> 如受限子 shell 找不到 `wxv`，显式调用 `~/.local/bin/wxv`。旧脚本 `scripts/wx_vault.py` 仅作历史兼容保留，**新任务一律优先使用 `wxv`**。

## 硬性护栏（违反即失败）

1. **禁止手写 SQLite / 临时 Python 脚本**：严禁直接用 `sqlite3`、`python3 -c` 或自写脚本读取 `~/Library/Caches/wx-cli/` 或微信源库；所有查询必须走 `wxv`（或下表列出的 `wx-cli` 底层命令）。
2. **判断客户 / 追问 / 关系时严禁截断对话**：禁止用 `--limit 8` / `--limit 20` 只看尾巴就下结论！单聊复核必须用 `wxv query "<联系人>" --since 180d --all --json`，客户批量扫描必须用 `wxv followup`（硬底线拉取 ≥25 条上下文）。
3. **所有客户跟进扫描默认走 `wxv followup`**：强制一次性完成三项核验——① 完整私聊上下文（含我方最后发言后静默）、② 自动朋友圈背调（`moments` 识别同行广告/虚开风险）、③ 转账 24h 到期/退回未收穿透告警（`transfers`）。
4. **隐私与只读边界**：
   - 绝不打印或读取 `keys.toml` / `wechat-keys.json` 明文；绝不操作微信 UI 或修改源数据库。
   - Agent 解析固定加 `--json`（兼容 `--format json`）；外发报告或 `--feishu` 写入飞书时按需加 `--redact-identifiers`（放在子命令前后均支持）。
   - 私聊/转账/大结果优先用 `-o <路径>` 落为 `0600` 私密文件。

## 自动新鲜度闸门（Freshness Gate）

- `wxv contacts / query / search / timeline / sessions` 经 `wx-cli` **直读加密源库**，秒级最新。
- `wxv followup / pending / transfers / moments / unread / favorites / members / images` **默认开启自动新鲜度闸门**：通过 `.mtime`/`.wal_mtime` 精确比对源库与缓存，落后时自动触发 `wx-cli decrypt --incremental` 后再查询；跳过刷新加 `--no-refresh`，强制刷新加 `--refresh`。

## 命令速查路由表

| 需求 | 唯一推荐命令 | 说明 |
|---|---|---|
| **客户追问雷达（默认入口）** | `wxv followup --since 14d --json` | 双向（对方待回 + 我方发报价/确认单后静默）+ ≥25条上下文 + 朋友圈背调 + 转账风险；支持 `--chat <名>`、`--feishu` |
| **精准待回复收件箱** | `wxv pending --since 48h --json` / `wxv pending --since-last --json` | 私聊待回、群 `@我`/引用我/提到我、转账告警、红包、未接来电；自动过滤未回复过的 `@openim` 机器人 |
| **转账多币种台账 & 24h 告警** | `wxv transfers --since 30d --alarm-only --json` | 自动忽略群内第三方互转、降级已重转收款旧单，精准捕捉超时未收/退回未收；仅覆盖聊天转账 |
| **朋友圈检索 / 同行背调** | `wxv moments --name "<人>" --risk-scan --json` | 也支持 `--username`、`--keyword`、`--since 30d` |
| 单聊完整上下文 | `wxv query "<联系人>" --since 180d --all --json` | 需锚点上下文时用 `wx-cli query "<会话>" --around-sort-seq <seq> --context 10` |
| 搜索联系人 / 群 | `wxv contacts --search "<词>" --json` | 支持昵称/备注/wxid/微信号/手机 |
| 最近会话 / 跨会话时间线 | `wxv sessions --limit 20 --json` / `wxv timeline --since 24h --json` | 直读加密源库 |
| 全局全文搜索 | `wxv search "<词>" --since 30d --json` | 看会话分布用 `wx-cli search "<词>" --since 30d --count-by talker` |
| 未读会话汇总 | `wxv unread --json` | 支持 `--type private\|group`、`--exclude-muted` |
| 群主 / 群公告 / 群成员 | `wxv members "<群名>" --json` | 读 `chat_room` + `chatroom_member` |
| 会话统计 / 摘要与标签建议 | `wxv stats "<会话>" --since 30d --json` / `wxv digest "<群名>" --since 30d --save --json` | 标签含 `evidence`/`confidence`/`needs_review`，仅作人工确认建议 |
| 收藏夹检索 | `wxv favorites --type article --query "<词>" --json` | text/image/video/article/file/note/video_channel |
| 聊天图片定位 / 解码 / OCR | `wxv images "<会话>" --since 7d --decode --ocr --json` | 严格匹配 `packed_info_data` MD5，零依赖 macOS Vision 优先（回退 Tesseract） |
| 新鲜度检查 / 刷新 / 诊断 | `wxv freshness --json` / `wxv refresh` / `wxv doctor --json` | 安全诊断，永不打印密钥 |
| **底层兼容（不含密钥命令）** | `wxv status` / `wxv decode-image` / `wxv server` | `wxv status` 支持 `--redact-identifiers` 与 `--json`；`wxv` 刻意屏蔽 `key` 以严守只读/零密钥边界，密钥维护仅直接走 `wx-cli key` |

## 常用一键组合

```bash
# 1. 扫一轮可追问客户并直接写入飞书知识库节点
wxv followup --since 14d --feishu --parent-token <wiki_node_token> --title "客户跟进雷达" --json

# 2. 查单人客户背景（完整历史 + 朋友圈风险核验）
wxv followup --chat "<联系人>" --json
wxv moments --name "<联系人>" --risk-scan --json

# 3. 每日精准待办接续（自动记录断点于 ~/.local/state/wxv/pending-last.json）
wxv pending --since-last --json -o ~/Documents/wechat-pending/latest.json

# 4. 紧急核查 24h 内即将过期或已过期未收的转账
wxv transfers --since 14d --alarm-only --json
```
