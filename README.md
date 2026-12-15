# Google Flow Skill

> **让 Claude Code、Codex、Antigravity、OpenCode 等任意本地 AI Agent 直接操控你日常浏览器里的 Google Flow：0 积分跑 Nano Banana 3（原生 2K/4K/8K、真透明 RGBA PNG、原位多轮改图与物体分割）与 Omni 1.2 Flash 视频生成，原生支持多 Google 账号自由切换。**

[English README](README.en.md) · [AI 一键自动安装指南](docs/ai-install.md) · [Agent Skill 入口](SKILL.md) · [配套浏览器桥梁 Pond](https://github.com/whiteboxlab/pond)

---

## 为什么做这个 Skill？

如果你已经有 Google AI 订阅会员（AI Pro / Ultra），在 Google Flow 网页端用 **Nano Banana 3** 出 2K（Ultra 甚至含 4K/8K）图目前是 **0 积分**；但每次手动打开网页、传参考图、切透明背景、点生成、等下载实在太慢，也没法串联进自动化工作流（比如批量做 Live2D 拆层、做多状态桌宠素材、批量修图和封面制作）。

**`google-flow-skill`** 搭配轻量开源浏览器桥梁 **[whiteboxlab/pond](https://github.com/whiteboxlab/pond)**，直接复用你日常登录好的 Chrome / Edge 会话，让 AI Agent 用命令行自动操控 Google Flow，**零 API 额外费用、零重复登录、零抢窗口焦点**：

- **Nano Banana 3 全能力接管**：原生 `1K`/`2K` 及 Ultra `4K`/`8K` 超分（6 MB 分片流式下载，稳定拿 60 MB+ 8K 原图）、原生真透明 **`--transparent` RGBA PNG**、14 种全量画幅比例、最多 14 张参考图（`--ref` 内容哈希缓存防重复上传 + `--project-ref` 零上传直挂）；
- **原位多轮修图 & 自动物体分割**：`edit-image --list-objects` 0 积分探查可编辑物体，`--select` 点选指定物体改字/换色/重打光/一键透明抠图；
- **Omni 1.2 Flash 视频生成与编辑**：支持 `3`–`15` 秒时长调节、`Frames` 首尾帧循环视频与 `Ingredients` 多素材组合；
- **多 Google 账号无缝切换**：默认走浏览器主账号（`/u/0/`），支持 `account set <N>` 持久化切换、单条命令 `--authuser <N>` 临时覆盖或 `FLOW_AUTHUSER` 环境变量，每个账号的项目缓存自动隔离；
- **安全与预算保护**：提交前实时读报价并执行 `--max-credits` 预算熔断、WAF 异常活动 / 429 立即止损、拦截旧版淘汰模型、导出的图片/视频均做二进制文件头与 Alpha 通道校验。

---

## 快速安装（配套 Pond 使用）

> **最省事的方式：让你的 AI Agent 自动装好**  
> 直接把 [docs/ai-install.md](docs/ai-install.md) 发给 **Claude Code / Codex / Antigravity / WorkBuddy**，说一句「帮我安装配置 Pond 和 google-flow-skill」即可。

### 1. 安装并配对开源浏览器桥梁 Pond

前往 **[whiteboxlab/pond](https://github.com/whiteboxlab/pond)**（或直接按 [Pond AI 安装指南](https://github.com/whiteboxlab/pond/blob/main/docs/ai-install.md)）完成一次 8 位配对码连接。

### 2. 安装本 Skill

```bash
git clone https://github.com/whiteboxlab/google-flow-skill.git
```

将本仓库放到你的 AI Agent 全局技能目录（如 `~/.agents/skills/google-flow/`）。脚本自带 PEP 723 依赖声明，配合 `uv` 零配置直跑，无需手动建虚拟环境。

---

## 常用命令速查

```bash
# 1. 检查 Pond 连接状态与当前账号剩余积分（默认使用浏览器主账号）
uv run --no-project scripts/flow_cli.py status --json
uv run --no-project scripts/flow_cli.py credits --json

# 2. 多 Google 账号自由切换（假设你的会员账号在浏览器第 2 个槽位 /u/1/）
uv run --no-project scripts/flow_cli.py account set 1 --json         # 设为默认槽位 /u/1/
uv run --no-project scripts/flow_cli.py account show --json          # 查看当前生效账号与缓存项目
uv run --no-project scripts/flow_cli.py account set default --json   # 切回浏览器默认账号 (/u/0/)
uv run --no-project scripts/flow_cli.py --authuser 2 credits --json  # 单条命令临时指定槽位

# 3. Nano Banana 3 原生 2K 生图（0 积分预算熔断保护）
uv run --no-project scripts/flow_cli.py generate --prompt-file prompt.txt --aspect 16:9 --thinking high --max-credits 0 --out out.png --json

# 4. 原生真透明 RGBA PNG（支持 --quality 2k / 4k / 8k）
uv run --no-project scripts/flow_cli.py generate --prompt "A cute porcelain cat charm, studio lighting" --transparent --quality 2k --max-credits 0 --out charm.png --json

# 5. 本地图片自动物体分割与局部改图
uv run --no-project scripts/flow_cli.py edit-image --image photo.png --list-objects --json
uv run --no-project scripts/flow_cli.py edit-image --image photo.png --transparent --prompt "Extract ONLY the main object onto a transparent background" --max-credits 0 --out cutout.png --json

# 6. Omni 1.2 Flash 首尾帧循环视频
uv run --no-project scripts/flow_cli.py generate-video --prompt-file loop.txt --start-frame base.png --end-frame base.png --duration 4 --max-credits 15 --out loop.mp4 --json
```

---

## 运行单元测试

```bash
uv run --no-project --with pillow python -m unittest discover -s tests -v
```

---

## License

[MIT License](LICENSE)
