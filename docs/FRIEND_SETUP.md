# 朋友上手指南（macOS 从零一键安装 `wxv` 0.2.0 + `wx-cli`）

这份指南面向**第一次在新 Mac 上安装**的朋友。整个流程大约 **5~10 分钟**，装齐 `wx-cli` + `wxv 0.2.0` + Agent Skill 并录入一次密钥后，以后就能一直免重提查询最新微信消息、跑客户追问雷达和精准待办。

如果你的目标是“根据聊天内容给联系人提出标签建议”，安装完成后请继续阅读 [联系人标签工作流](CONTACT_TAGGING.md)。

> **为什么新电脑需要“获取一次密钥”，而老用户看起来“不用”？**
> 微信 macOS 数据库本身是加密的。老用户只是**以前已经提取并保存过一次**密钥到 `~/Library/Application Support/wx-cli/config/keys.toml`，之后所有命令自动复用；**新设备 / 新微信号首次使用**都必须获取一次密钥。

---

## 前置要求

- **系统**：macOS（Apple Silicon `arm64` 推荐）
- **微信**：官方正版 `/Applications/WeChat.app`（支持 `4.1.7+` / `4.2.x`；**不要**用重签名副本长期登录主力号）
- **基础工具**：
  - Git & Python 3.11+（推荐 `brew install python@3.14`，原生内置 zstd 零依赖）
  - Rust（编译最新 `wx-cli` 用）：
    ```bash
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
    # 或者：brew install rust
    ```
  - （可选）`ffmpeg`（导出/转换语音 MP3 用）：`brew install ffmpeg`

---

## 第一步：一条命令装齐全部（`wx-cli` + `wxv 0.2.0` + Skill）

```bash
mkdir -p ~/.agents/skills
git clone https://github.com/siuserxiaowei/wx-cli-vault.git ~/.agents/skills/wx-cli
cd ~/.agents/skills/wx-cli
bash install.sh
```

`install.sh` 会自动完成：
1. 克隆并从最新 `main` 编译安装 `pandorafuture/wx-cli` 到 `~/.local/bin/wx-cli`（绕开旧版 0.7.4 Release 对 WeChat 4.1.15+ 的版本白名单限制）
2. 克隆并安装 `siuserxiaowei/wx-cli-vault-v2`（`wxv 0.2.0`）到独立虚拟环境 `~/Projects/wx-cli-vault-v2/.venv`，并创建全局软链 `~/.local/bin/wxv`（无需激活 venv）
3. 自动检测 `~/.claude/skills`、`~/.gemini/skills` 并创建软链（如果目录存在）
4. 自动运行两套单元测试确认环境正常

> 如果 `~/.local/bin` 不在 `PATH` 里，按提示加进 `~/.zshrc` 并 `source ~/.zshrc`：
> ```bash
> export PATH="$HOME/.local/bin:$PATH"
> ```

---

## 第二步：检查状态并获取密钥（每账号只需做一次）

先跑安全诊断（**不会打印任何密钥明文**）：

```bash
wxv doctor --json
wx-cli status
```

如果显示你的账号是 `key ✗`，按下面二选一：

### 方案 A：还没有密钥（推荐）

1. 检查环境前置条件：
   ```bash
   wx-cli doctor --fix
   ```
   按输出提示把缺少的项补齐（例如 `sudo DevToolsSecurity -enable`、`sudo dscl . append /Groups/_developer GroupMembership $USER`）。
2. 如果 `csrutil status` 显示 **SIP enabled**，`wx-cli key extract` 会报 `task_for_pid failed (kern_return=5)`。需要**临时关闭 SIP**：
   - 关机 → 长按电源键进 **Recovery Mode（恢复模式）** → 选项 → 继续
   - 顶部菜单 **实用工具 → 终端**，执行：`csrutil disable`
   - 重启进系统
3. 打开并保持微信运行，执行提取（过程会重启微信一次）：
   ```bash
   wx-cli key extract --timeout 120
   ```
4. 确认显示 `raw=yes` 并锁紧密钥文件权限：
   ```bash
   wx-cli key list
   chmod 600 "$HOME/Library/Application Support/wx-cli/config/keys.toml"
   ```
5. **（强烈建议）重新打开 SIP**：
   既然密钥已经保存在本机 `keys.toml`，再次重启进 Recovery Mode 执行 `csrutil enable`。**重新打开 SIP 不影响日常 `wxv` / `wx-cli` 读取最新聊天记录！**

### 方案 B：已经在别的工具拿到过 32 字节 hex 密钥（无需关 SIP）

```bash
wx-cli key set <account_id> <64位hex密钥>
chmod 600 "$HOME/Library/Application Support/wx-cli/config/keys.toml"
```

---

## 第三步：验证能否拿到最新消息

```bash
# 1. 直读微信加密源库（天然最新，秒级）
wxv sessions --limit 5
wxv timeline --since 2h --limit 10
wxv search "关键词" --since 7d

# 2. 高阶工作流（自动检测源库更新并按需增量刷新缓存）
wxv unread --limit 5
wxv pending --since 24h
wxv followup --since 14d
wxv transfers --since 14d --alarm-only
wxv moments --since 7d --limit 5
```

---

## 安全与封号说明

- **只读本地**：`wxv` 与 `wx-cli` 不联网、不走微信协议、不发消息、不操作微信 UI、不修改微信源数据库。
- **不混用重签名副本**：提取密钥完成后，日常只使用官方正版 `/Applications/WeChat.app`。
- **注意隐私外发**：聊天记录默认留在本机；让 AI Agent 分析并把内容发给云端模型或同步到飞书时，建议加 `--redact-identifiers` 隐藏 `wxid`/群 ID/手机号：
  ```bash
  wxv pending --since 24h --redact-identifiers -o ~/Documents/pending.txt
  wxv followup --since 14d --redact-identifiers --feishu --title "客户跟进雷达"
  ```
- **不要分享你的 `keys.toml` 或缓存目录**，也不要把它们提交到 Git。

---

## 常见问题（FAQ）

| 报错 / 现象 | 原因与处理 |
|---|---|
| `task_for_pid failed (kern_return=5)` | SIP 开启，见第二步方案 A（提取完可再开启 SIP） |
| `WeChat version ... is not supported` | 用了旧版 0.7.4 Release 二进制；重跑 `bash install.sh` 从 `main` 重编 |
| `error: no key for account ...` | 该账号还没在 `keys.toml` 录密钥，先 `wx-cli key extract` 或 `key set` |
| `wxv: command not found` | 把 `~/.local/bin` 加入 `PATH`，或显式调用 `~/.local/bin/wxv` |
| `warning: ffmpeg not found` | 执行 `brew install ffmpeg`（仅影响语音转 MP3） |
| 以后想一键更新全部组件 | `cd ~/.agents/skills/wx-cli && git pull && bash install.sh` |
