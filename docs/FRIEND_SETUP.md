# 朋友上手指南（macOS 从零安装到查询最新微信）

这份指南面向**第一次在新 Mac 上安装**的朋友。整个流程大约 **5~10 分钟**，装好并录入一次密钥后，以后就能一直免重提查询最新微信消息。

如果你的目标是“根据聊天内容给联系人提出标签建议”，安装完成后请继续阅读 [联系人标签工作流](CONTACT_TAGGING.md)。

> **为什么你朋友需要“获取密钥”，而老用户看起来“不用”？**
> 微信 macOS 数据库本身是加密的。老用户只是**以前已经提取并保存过一次**密钥到 `~/Library/Application Support/wx-cli/config/keys.toml`，之后所有命令自动复用；**新设备 / 新微信号首次使用**都必须获取一次密钥。

---

## 前置要求

- **系统**：macOS（Apple Silicon `arm64` 推荐）
- **微信**：官方正版 `/Applications/WeChat.app`（支持 `4.1.7+` / `4.2.x`；**不要**用重签名副本长期登录主力号）
- **基础工具**：
  - Git & Python 3（运行 `xcode-select --install` 安装）
  - Rust（编译最新 `wx-cli` 用）：
    ```bash
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
    # 或者：brew install rust
    ```
  - （可选）`ffmpeg`（导出/转换语音 MP3 用）：`brew install ffmpeg`

---

## 第一步：拉取仓库并一键安装

```bash
mkdir -p ~/.agents/skills
git clone https://github.com/siuserxiaowei/wx-cli-vault.git ~/.agents/skills/wx-cli
cd ~/.agents/skills/wx-cli
bash install.sh
```

`install.sh` 会自动完成：
1. 安装可选 Python 依赖 `zstandard`（用于解压微信 4.x 长文本/链接消息）
2. 克隆并从源码编译最新 `pandorafuture/wx-cli` `main` 分支到 `~/.local/bin/wx-cli`（**绕开旧版 0.7.4 Release 对 WeChat 4.1.15+ 的版本白名单限制**）
3. 自动检测 `~/.claude/skills`、`~/.gemini/skills` 并创建软链（如果目录存在）
4. 运行单元测试确认环境正常

> 如果 `~/.local/bin` 不在 `PATH` 里，按提示加进 `~/.zshrc` 并 `source ~/.zshrc`：
> ```bash
> export PATH="$HOME/.local/bin:$PATH"
> ```

---

## 第二步：检查状态并获取密钥（每账号只需做一次）

先跑安全诊断（**不会打印任何密钥明文**）：

```bash
python3 ~/.agents/skills/wx-cli/scripts/wx_vault.py doctor-keys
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
   既然密钥已经保存在本机 `keys.toml`，再次重启进 Recovery Mode 执行 `csrutil enable`。**重新打开 SIP 不影响日常 `wx-cli` 和 `wx_vault.py` 读写最新聊天记录！**

### 方案 B：已经在别的工具拿到过 32 字节 hex 密钥（无需关 SIP）

```bash
wx-cli key set <account_id> <64位hex密钥>
chmod 600 "$HOME/Library/Application Support/wx-cli/config/keys.toml"
```

---

## 第三步：验证能否拿到最新消息

```bash
# 1. 直读微信加密源库（天然最新，秒级）
wx-cli sessions --limit 5
wx-cli timeline --since 2h --limit 10
wx-cli search "关键词" --since 7d --count-by talker

# 2. 高阶工作流（自动检测源库更新并按需增量刷新缓存）
python3 ~/.agents/skills/wx-cli/scripts/wx_vault.py unread --limit 5
python3 ~/.agents/skills/wx-cli/scripts/wx_vault.py pending --since 24h
python3 ~/.agents/skills/wx-cli/scripts/wx_vault.py moments --since 7d --limit 5
python3 ~/.agents/skills/wx-cli/scripts/wx_vault.py favorites --limit 5
```

---

## 安全与封号说明

- **只读本地**：`wx-cli` 与 `wx_vault.py` 不联网、不走微信协议、不发消息、不操作微信 UI、不修改微信源数据库。
- **不混用重签名副本**：提取密钥完成后，日常只使用官方正版 `/Applications/WeChat.app`。
- **注意隐私外发**：聊天记录默认留在本机；让 AI Agent 分析并把内容发给云端模型时，对外导出建议加 `--redact-identifiers` 隐藏 `wxid`/群 ID：
  ```bash
  python3 ~/.agents/skills/wx-cli/scripts/wx_vault.py --redact-identifiers pending --since 24h -o ~/Documents/pending.txt
  ```
- **不要分享你的 `keys.toml` 或缓存目录**，也不要把它们提交到 Git。

---

## 常见问题（FAQ）

| 报错 / 现象 | 原因与处理 |
|---|---|
| `task_for_pid failed (kern_return=5)` | SIP 开启，见第二步方案 A（提取完可再开启 SIP） |
| `WeChat version ... is not supported` | 用了旧版 0.7.4 Release 二进制；重跑 `bash install.sh` 从 `main` 重编 |
| `error: no key for account ...` | 该账号还没在 `keys.toml` 录密钥，先 `wx-cli key extract` 或 `key set` |
| `warning: ffmpeg not found` | 执行 `brew install ffmpeg`（仅影响语音转 MP3） |
| `Connection refused (os error 61)` on `127.0.0.1:9100` | 只是提示本地 HTTP 服务没开，CLI 会自动回退到本地直查；加 `--no-server` 可隐藏提示 |
| `pip install zstandard` 报 externally-managed-environment | 执行 `brew install python-zstandard` 或 `pip3 install --break-system-packages zstandard` |
| 以后想更新本 Skill 或 `wx-cli` | `cd ~/.agents/skills/wx-cli && git pull && bash install.sh` |
