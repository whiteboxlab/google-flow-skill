# AI Agent 一键安装指南（Pond + Google Flow Skill）

把这篇文档的链接（或原文）发给 **Claude Code、Codex、Antigravity、OpenCode、WorkBuddy** 等任意本地 AI Agent，说一句「帮我安装并配置 Pond 和 google-flow-skill」，Agent 按下面 3 步即可自动配好。

---

## 第 1 步：安装并配对开源浏览器桥梁 Pond

如果本机尚未安装 `pond`（检查 `pond doctor --json`），请严格按照 Pond 官方 AI 安装指南执行安装、注册后台中继、生成 8 位配对码并引导用户在日常 Chrome / Edge 加载扩展完成配对：

- Pond AI 自动化安装指南：`https://github.com/whiteboxlab/pond/blob/main/docs/ai-install.md`

确认 `pond doctor --json` 显示中继与浏览器扩展均已连接后，进入第 2 步。

---

## 第 2 步：安装 `google-flow-skill` 到全局技能目录

克隆仓库至用户的 Agent 全局技能目录（通用路径为 `~/.agents/skills/google-flow`）：

```bash
git clone https://github.com/whiteboxlab/google-flow-skill.git ~/.agents/skills/google-flow
```

本工具脚本内置 PEP 723 依赖声明，直接配合 `uv run --no-project` 运行，无需手动安装 Python 依赖包。

---

## 第 3 步：验证 Google Flow 登录态与多账号选择

1. 先检查默认主账号（`/u/0/`）登录态与剩余积分：
   ```bash
   uv run --no-project ~/.agents/skills/google-flow/scripts/flow_cli.py status --json
   uv run --no-project ~/.agents/skills/google-flow/scripts/flow_cli.py credits --json
   ```
2. **如果用户在浏览器中登录了多个 Google 账号**（例如会员账号在 `/u/1/` 或 `/u/2/`），询问用户目标账号槽位号并持久化设为默认：
   ```bash
   uv run --no-project ~/.agents/skills/google-flow/scripts/flow_cli.py account set 1 --json
   ```
   后续需要切回默认主账号时运行 `account set default --json`，或单条命令临时传入 `--authuser <N>` 即可。

最后运行一次只读自检测试确认环境完好：

```bash
uv run --no-project --with pillow python -m unittest discover -s ~/.agents/skills/google-flow/tests -v
```
