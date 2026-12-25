# wx-cli-vault（统一融合入口：`wxv` 0.2.0 + `wx-cli` + Agent Skill）

macOS 微信本地数据只读 Agent Skill 与一键安装入口。现已全面升级并统一收敛至融合版 CLI **`wxv 0.2.0`**（[siuserxiaowei/wx-cli-vault-v2](https://github.com/siuserxiaowei/wx-cli-vault-v2)），一套命令打通全部能力：

- **底层引擎**：[pandorafuture/wx-cli](https://github.com/pandorafuture/wx-cli)（Rust 二进制，安装至 `~/.local/bin/wx-cli`）——加密直读、SQLCipher KDF 复用、`message_fts.db` 全文搜索、`timeline`、HTTP API + SSE、媒体解码与密钥管理。
- **统一工作流层（`wxv` 0.2.0）**：[siuserxiaowei/wx-cli-vault-v2](https://github.com/siuserxiaowei/wx-cli-vault-v2)（隔离 `.venv` + 软链 `~/.local/bin/wxv`，无需激活环境）——融合 V1 全部工作流与 V2 模块化架构，**零强制三方依赖**，直接复用 `wx-cli` 的 `keys.toml` 与解密缓存（`~/Library/Caches/wx-cli/`），不落两份明文库。
- **Agent Skill 规范**：[`SKILL.md`](SKILL.md)——为 Claude Code / Codex / Gemini CLI / Antigravity 提供统一的 `wxv` 命令路由、防截断对话护栏与隐私边界约束。

> **新朋友首次使用？请直接看 👉 [朋友上手指南（docs/FRIEND_SETUP.md）](docs/FRIEND_SETUP.md)**

---

## 一键安装（macOS，一条命令装齐全部）

```bash
mkdir -p ~/.agents/skills
git clone https://github.com/siuserxiaowei/wx-cli-vault.git ~/.agents/skills/wx-cli
cd ~/.agents/skills/wx-cli
bash install.sh
```

`install.sh` 会自动完成：
1. 克隆并从最新 `main` 编译安装 `pandorafuture/wx-cli` 到 `~/.local/bin/wx-cli`（支持 WeChat `4.1.7+` / `4.2.x`）。
2. 克隆并安装 `siuserxiaowei/wx-cli-vault-v2`（`wxv 0.2.0`）到独立 `.venv`，并创建全局软链 `~/.local/bin/wxv`。
3. 自动关联 `~/.agents/skills/wx-cli`、`~/.claude/skills/wx-cli`、`~/.gemini/skills/wx-cli`（若目录存在）。
4. 自动运行 `wx-cli-vault-v2` 与本仓库全部单元测试。

可选参数：`--skip-build`（跳过 Rust 编译）、`--skip-wxv`（跳过 `wxv` 更新）、`--dry-run`（仅预览步骤）。

---

## 核心能力（统一通过 `wxv` 调用）

| 类别 | 命令 | 说明 |
|---|---|---|
| **客户追问雷达** | `wxv followup --since 14d --json` | 双向扫描（对方待回 + 我方报价/确认单后静默）+ ≥25 条完整上下文 + 自动朋友圈背调 + 转账风险穿透；支持 `--chat`、`--feishu` |
| **精准待办收件箱** | `wxv pending --since 48h --json` / `--since-last` | 私聊待回、群 `@我`/引用我/提到我/限流 `@所有人`、转账告警、红包、未接来电；自动过滤 `@openim` 机器人并支持断点接续 |
| **转账台账与告警** | `wxv transfers --since 30d --alarm-only --json` | 多币种 `Decimal` 合计、按 `transferid` 去重、自动忽略群第三方互转与已被重转覆盖旧单，捕捉 24h 到期/退回未收 |
| **朋友圈与背调** | `wxv moments --name "<人>" --risk-scan --json` | 支持 `--name`、`--username`、`--keyword`、`--since`，内置同行广告/虚开风险扫描 |
| **直读实时检索** | `wxv sessions` / `contacts` / `query` / `search` / `timeline` | 经 `wx-cli` 直读微信加密源库，秒级最新；单聊复核推荐 `wxv query "<人>" --since 180d --all --json` |
| **群聊与知识沉淀** | `wxv unread` / `members` / `stats` / `digest` / `favorites` | 未读汇总、群主与公告、24h 活跃统计、证据化标签建议（可 `--save` / `--feishu`）、收藏检索 |
| **图片定位与 OCR** | `wxv images "<会话>" --since 7d --decode --ocr --json` | 基于 `packed_info_data` MD5 精确定位，免依赖 macOS Vision 优先（回退 Tesseract） |
| **新鲜度与诊断** | `wxv freshness` / `refresh` / `doctor` / `status` | 自动比对 `.mtime`/`.wal_mtime` 触发按需增量刷新；支持 `--no-refresh` / `--refresh` |

> 旧脚本 [`scripts/wx_vault.py`](scripts/wx_vault.py) 仅作为历史兼容保留，所有新任务与 Agent 调用统一走 `wxv`。

## 联系人标签分析工作流

推荐直接用 `wxv` 生成带证据与置信度的标签建议，再交由人工确认写回：

```bash
# 1. 找到群或联系人
wxv contacts --search "关键词" --json

# 2. 获取群主、公告和成员
wxv members "群名" --json

# 3. 生成群聊摘要与证据化标签建议（可 --save 或 --feishu）
wxv digest "群名" --since 30d --save --json

# 4. 读取某个联系人的完整单聊上下文（禁止小 limit 截断）
wxv query "联系人" --since 180d --all --json
```

详见 [联系人标签工作流](docs/CONTACT_TAGGING.md)。本仓库始终只读，不操作微信 UI，不修改微信源数据库。

## 隐私与安全边界

- **严格只读**：SQLite 强制 `?mode=ro` + `PRAGMA query_only=ON`，不发送消息、不操作微信 UI。
- **防 XXE / Zstd 炸弹**：XML 解析拒绝 `<!DOCTYPE`/`<!ENTITY` 与超限载荷；zstd 解压限制单条 1MB 上限。
- **零密钥暴露**：`wxv` 刻意不包含 `key` 子命令，且始终脱敏 `aeskey`、`cdnurl`、`token`、`password`、`data_key`、64 位十六进制密钥；外发报告或 `--feishu` 可加 `--redact-identifiers` 隐藏 `wxid`、群 ID、手机号与 `transfer_id`。
- **密钥与 SIP**：提取密钥后建议 `chmod 600 "$HOME/Library/Application Support/wx-cli/config/keys.toml"`；日常查询**不需要**保持 SIP 关闭，可在 Recovery Mode 执行 `csrutil enable` 恢复系统完整性保护。

## 测试

```bash
# 运行 wxv 0.2.0 全部测试
~/Projects/wx-cli-vault-v2/.venv/bin/python -m unittest discover -s ~/Projects/wx-cli-vault-v2/tests -v

# 运行本仓库兼容层测试
python3 -m unittest discover -s tests -v
```

## 许可与致谢

详见 [NOTICE.md](NOTICE.md)。

- 底层 Rust 引擎：[pandorafuture/wx-cli](https://github.com/pandorafuture/wx-cli)（MIT License）
- 统一融合 CLI：[siuserxiaowei/wx-cli-vault-v2](https://github.com/siuserxiaowei/wx-cli-vault-v2)（`wxv` 0.2.0）
- 本 Skill 的融合工作流、辅助模块、文档与测试由 `siuserxiaowei` 设计、实现和维护；实现过程中参考了 [mcncarl/yichen-skills / yichen-wechat-local-vault](https://github.com/mcncarl/yichen-skills/tree/main/yichen-wechat-local-vault) 的相关思路，所有代码均为独立实现。
