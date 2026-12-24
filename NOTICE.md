# 版权与来源说明

## 本仓库

`wx-cli-vault` 的融合工作流、辅助模块、文档和测试由 `siuserxiaowei` 设计、实现和维护。上述内容的版权归本仓库作者所有。

本仓库不包含真实微信聊天记录、联系人数据、数据库、密钥、导出文件或本机配置。测试中的账号与群 ID 均为合成数据。

## 参考项目与运行依赖

### `pandorafuture/wx-cli`

- 来源：https://github.com/pandorafuture/wx-cli
- 许可：MIT License
- 用途：安装脚本会在用户本机拉取并编译其 Rust CLI，作为底层微信加密数据库只读引擎。

### `mcncarl/yichen-skills` / `yichen-wechat-local-vault`

- 来源：https://github.com/mcncarl/yichen-skills/tree/main/yichen-wechat-local-vault
- 用途：作为微信本地数据工作流的参考来源。

上游项目的名称、商标和原项目权利归其各自权利人。本仓库的融合实现和新增内容由本仓库作者独立维护。

## 数据与使用边界

- 只读取用户本人设备上、用户有权访问的微信本地数据。
- 不要提交 `keys.toml`、微信缓存、聊天导出、客户数据、Cookie 或令牌。
- `wx-cli-vault` 默认只读，不发送微信消息，不操作微信源数据库。

## 许可

本仓库目前公开展示，但没有在仓库中授予额外的开源许可证。除底层依赖自身适用的许可证外，复制、修改、再分发或商业使用本仓库内容前，请先取得仓库作者的明确授权。
