# wx-cli-vault

macOS 微信本地数据 Agent Skill 与高阶工作流层：

- **底层引擎**：[pandorafuture/wx-cli](https://github.com/pandorafuture/wx-cli)（Rust 二进制，安装至 `~/.local/bin/wx-cli`）——负责加密直读、SQLCipher KDF 复用、`message_fts.db` 全文搜索、`timeline` 跨会话时间线、HTTP API + SSE、并行媒体解码与密钥管理。
- **高阶工作流**：原创 Python 编排层 [`scripts/wx_vault.py`](scripts/wx_vault.py) 及配套模块（[`message_display.py`](scripts/message_display.py)、[`group_image_media.py`](scripts/group_image_media.py)、[`wechat_schema.py`](scripts/wechat_schema.py)），**直接复用 `wx-cli` 的 `keys.toml` 与 `~/Library/Caches/wx-cli/<account_id>/db_storage/`，零双份明文库**。

> **新朋友首次使用？请直接看 👉 [朋友上手指南（docs/FRIEND_SETUP.md）](docs/FRIEND_SETUP.md)**

---

## 一键安装（macOS）

```bash
mkdir -p ~/.agents/skills
git clone https://github.com/siuserxiaowei/wx-cli-vault.git ~/.agents/skills/wx-cli
cd ~/.agents/skills/wx-cli
bash install.sh
```

> 安装脚本会自动从 `pandorafuture/wx-cli` 最新 `main` 分支编译安装（支持 WeChat `4.1.7+` / `4.2.x`），关联 `~/.claude/skills/wx-cli` 与 `~/.gemini/skills/wx-cli`（若目录存在），并运行单元测试。
> 可选参数：`--skip-build`（已有 `wx-cli` 时跳过 Rust 编译）、`--dry-run`（仅预览操作）。

## 核心能力

| 层级 | 命令 | 作用 |
|---|---|---|
| **直读实时**（`wx-cli`） | `sessions` / `contacts` / `query` / `timeline` / `search` / `export` / `watch` | 直接读取微信加密源库，天然最新；支持 `30d`/`12h`/`today` 相对时间与 `--count-by talker` |
| **新鲜度闸门**（`wx_vault.py`） | `freshness` / `refresh` | 对比实时源 DB + WAL 与缓存时间戳；**所有高阶查询默认自动按需增量刷新**（加 `--no-refresh` 可跳过） |
| **日常效率**（`wx_vault.py`） | `unread` / `pending` / `transfers` | 未读列表（自动过滤 `@placeholder_*`）、漏看/待回复/@我/引用我/红包/未接来电、多币种转账汇总 |
| **知识沉淀**（`wx_vault.py`） | `members` / `stats` / `favorites` / `moments` / `digest-source` | 群主与群公告、24h 活跃统计、收藏夹与朋友圈精准检索（已修复 XML 标签误匹配）、群聊精华素材包 |
| **图片与 OCR**（`wx_vault.py`） | `images --decode --ocr` | 基于 `packed_info_data` 精确 md5 匹配，调用 `wx-cli decode-image` 并用本机 Vision / Tesseract 识字 |
| **诊断**（`wx_vault.py`） | `doctor-keys` | 安全检查 SIP 与各账号密钥状态（永不输出密钥明文） |

## 联系人标签分析工作流

这套 Skill 可以把微信聊天整理成**标签建议**，适合先分析一小批联系人，再交给人工确认。推荐流程如下：

```bash
# 1. 找到群或联系人
wx-cli contacts --search "关键词"

# 2. 获取群主、公告和成员
python3 ~/.agents/skills/wx-cli/scripts/wx_vault.py \
  members "群名" --refresh --format json

# 3. 生成群聊素材包，供 Agent 分析主题和成员画像候选
python3 ~/.agents/skills/wx-cli/scripts/wx_vault.py \
  digest-source "群名" --since 30d --refresh

# 4. 读取某个联系人的单聊记录
wx-cli query "联系人" --since 180d --all --format json --no-server
```

建议让 Agent 输出统一结构，便于复核和交给后续自动化：

```json
{
  "display_name": "联系人昵称",
  "tags": ["AI工具", "硬件"],
  "evidence": ["聊天中的可核对依据"],
  "confidence": "medium",
  "needs_review": true
}
```

`contacts` 可以读取和筛选已有的 `labels` 字段，但当前仓库没有 `set-label` 或批量写标签命令。它不会操作微信 UI，也不会修改微信源数据库。确认后的标签需要通过 SkyDive、iPhone 镜像或其他经过人工确认的 UI 自动化流程写回。详见 [联系人标签工作流](docs/CONTACT_TAGGING.md)。

## 性能与可靠性（WeChat 4.2.1 实测）

- 查询消息表优先走 `sort_seq` / `(local_type, sort_seq)` 覆盖索引：`pending 24h` 由 ~58s 优化至 **~2.7s**。
- `moments` / `favorites` 严格按最新优先并只匹配解析后正文，避免 `<SnsDataItem>` 等 XML 标签误命中漏查。
- 严格只读（SQLite `mode=ro`）、无联网请求、无 UI 自动化、无写 SQL。

## 隐私与安全策略

- 默认**保留 `username` / `wxid`** 方便 Agent 直接串联 `wx-cli` 命令；对外分享可加 `--redact-identifiers` 隐藏内部标识。
- 消息正文统一经 [`scripts/message_display.py`](scripts/message_display.py) 清洗 XML、拒绝 `<!DOCTYPE`/`<!ENTITY>` 并遮蔽凭据字段。
- 密钥文件建议保持 `0600` 权限；本仓库 `.gitignore` 严格忽略所有密钥、配置、数据库、日志与导出目录。
- 提取密钥完毕后，日常**不需要**一直保持 SIP 关闭——在 Recovery Mode 执行 `csrutil enable` 恢复 SIP 后仍可正常查询最新消息。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

## 许可与致谢

详见 [NOTICE.md](NOTICE.md)。

- 底层 Rust 引擎：[pandorafuture/wx-cli](https://github.com/pandorafuture/wx-cli)（MIT License）
- 本 Skill 的融合工作流、辅助模块、文档与测试由 `siuserxiaowei` 设计、实现和维护。实现过程中参考了 [mcncarl/yichen-skills / yichen-wechat-local-vault](https://github.com/mcncarl/yichen-skills/tree/main/yichen-wechat-local-vault) 的相关思路；上游项目名称和链接仅用于来源说明。
