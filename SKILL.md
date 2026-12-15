---
name: google-flow
description: >-
  Automate Google Flow (flow.google.com) via the open-source Pond browser bridge
  (github.com/whiteboxlab/pond) in your logged-in Chrome/Edge with zero-credit
  Nano Banana 3 2K/4K/8K image generation, native RGBA transparent PNGs,
  in-place object-segmented editing, Omni 1.2 Flash video generation, and
  multi-account (/u/0, /u/1, ...) switching.
---

# Google Flow — Nano Banana 3 与 Omni 1.2 Flash 自动化 Skill

## 目标与产出

**目标**：配合轻量开源浏览器桥梁 **[whiteboxlab/pond](https://github.com/whiteboxlab/pond)**（默认本机 `127.0.0.1:19816`，复用日常已登录的 Chrome / Edge，零重登、零切焦点；未启动 Pond 时自动回退独立 Chrome），一键调用 Google Flow 旗舰模型完成无损落盘：

- **生图 / 原位多轮改图**：统一使用 **`Nano Banana 3`**（Google AI 会员原生 `1K`/`2K` 0 积分，Ultra 账号 `4K`/`8K` 超分同样 0 积分；支持原生 `RGBA` 透明背景 PNG、14 种比例、最多 14 张参考图、原位多轮改图与自动物体分割）。
- **生视频**：统一使用 **`Omni 1.2 Flash`**（`3`–`15` 秒滑块、`Frames` 首尾帧循环、`Ingredients` 多素材编辑）。
- **多账号自由切换**：默认使用浏览器主账号，随时通过 `account set <N>`、`--authuser <N>` 或 `FLOW_AUTHUSER` 在 `/u/0/`、`/u/1/`、`/u/2/` 之间自由切换并自动隔离项目缓存。
- **拦截老模型**：CLI 入口拦截已退役旧模型参数（`LEGACY_MODEL_REJECTED`），并前向兼容未来官方新模型完整显示名。

| 用途 | 路径 / 产物 | 说明 |
| --- | --- | --- |
| 运行时入口 | `scripts/flow_cli.py` | 自带 PEP 723 依赖声明（`pillow`），配合 `uv run --no-project` 跨平台零配置直跑 |
| Pond 后端适配器 | `scripts/pond_backend.py` | 零三方依赖 HTTP Keep-Alive 客户端、6 MB 分片下载（支持 60 MB+ 8K PNG）、多轮改图、WAF 秒止损与哈希缓存上传 |
| 状态与多账号缓存 | `$FLOW_HOME/state.json`（默认 `~/.google-flow/state.json`） | 保存默认账号槽位与每个 `/u/<N>/` 独立的项目根 URL |
| 自动化测试 | `tests/test_flow_cli.py` | 覆盖老模型拦截、多账号切换、透明 PNG 校验、分片 8K 读取、多轮改图与零隐私扫描 |

**完成标志**：`generate` / `edit-image` / `generate-video` 返回退出码 `0`，且目标路径落盘经过文件头（及可选 RGBA Alpha）校验的有效 PNG/JPG/WEBP/MP4/GIF 文件。

---

## 前置准备

1. 安装并配对开源浏览器桥梁 **[whiteboxlab/pond](https://github.com/whiteboxlab/pond)**（把 [Pond AI 自动化安装指南](https://github.com/whiteboxlab/pond/blob/main/docs/ai-install.md) 发给 Agent 一键装完，或在 [docs/ai-install.md](docs/ai-install.md) 走一步联合安装）。
2. 在日常 Chrome / Edge 中登录拥有 Google Flow 权限的 Google 账号。

---

## 步骤

以下命令基于本 Skill 目录 `<SKILL_DIR>`（例如 `~/.agents/skills/google-flow`），使用 `uv run --no-project` 可在任意目录直跑：

### 1. 检查连接态、剩余积分与多账号切换

```bash
# 默认使用浏览器主账号（/u/0/）
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" status --json
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" credits --json

# 浏览器登录了多个 Google 账号？可随时查看或切换默认槽位（0 / 1 / 2...）
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" account show --json
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" account set 1 --json        # 持久化切到 /u/1/
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" account set default --json  # 恢复浏览器默认账号

# 也可以只对单条命令临时覆盖（优先级：--authuser > FLOW_AUTHUSER > account set > 浏览器默认）
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" --authuser 1 credits --json
```

- 环境变量：`FLOW_HOME`（默认 `~/.google-flow`）、`FLOW_AUTHUSER`、`POND_HOME`（默认 `~/.pond`）、`POND_PORT`（默认 `19816`）、`FLOW_CHROME_PATH`。

### 2. 一键生图（Nano Banana 3，默认原生 2K，支持透明 PNG 与 4K/8K）

```bash
# 2A. 原生 2K 出图（0 积分，支持 14 种比例与精确 HEX 色值）
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" generate --prompt-file "prompt.txt" --aspect 16:9 --thinking high --max-credits 0 --out output.png --json

# 2B. 原生透明背景 PNG（真 RGBA 透明通道，无需绿幕抠图；Ultra 账号支持 --quality 4k / 8k 且 0 积分）
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" generate --prompt "A glossy ceramic icon charm, studio lighting" --transparent --quality 2k --max-credits 0 --out icon.png --json

# 2C. 多参考图一致性生成（--ref 与 --project-ref 合计最多 14 张）
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" generate --prompt "Character turnaround in #1E40AF jacket" --ref "sheet.png" --project-ref "image:0" --aspect 4:5 --max-credits 0 --out out.png --json
```

常用参数：
- `--prompt` / `--prompt-file`：长提示词推荐用 `--prompt-file` 避开终端转义；
- `--transparent`：原生 RGBA 透明 PNG（自动拦截 `.jpg` 防止丢失 Alpha，JSON 返回 `hasAlpha` 与 `transparentPixelRatio`）；
- `--ref` / `--project-ref`：挂载本地参考图（内容哈希缓存静默上传）或直挂项目已有素材，合计最多 **14 张**；
- `--aspect`：支持全量 14 种比例（`8:1`、`4:1`、`21:9`、`16:9`、`3:2`、`4:3`、`5:4`、`1:8`、`1:4`、`9:16`、`2:3`、`3:4`、`4:5`、`1:1`）；
- `--thinking`：`low|medium|high`；`--count`：`1`–`4`；`--quality`：`1k|2k|4k|8k`；
- `--max-credits <N>`：预算熔断保护，提交前读取面板实时报价，缺失或超限立即拦截（0 扣费）。

### 3. 原位多轮精修与本地图片修图（自动物体分割）

```bash
# 3A. 本地图片探查自动语义分割物体（0 积分只读，大于 3.5 MB 自动优化秒传）
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" edit-image --image "photo.png" --list-objects --json

# 3B. 选中分割物体局部改字、换色、重打光（0 积分）
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" edit-image --edit-url "https://flow.google.com/project/<pid>/edit/<eid>" --select "Coffee mug" --prompt "Keep the table and layout untouched. Recolor ONLY the mug to #065F46 with crisp white text 'WHITEBOX', shift lighting from the left" --aspect original --quality 2k --thinking high --max-credits 0 --out edited.png --json

# 3C. 杂乱实拍照片一键透明抠图（输出 RGBA PNG）
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" edit-image --image "photo.png" --transparent --prompt "Extract ONLY the ceramic mug onto a completely transparent background, remove table and all shadows" --aspect original --quality 2k --thinking high --max-credits 0 --out cutout.png --json
```

### 4. 一键生成与编辑视频（Omni 1.2 Flash）

```bash
# 4A. Frames 首尾同图循环视频（--duration 3..15 秒，--max-credits 控预算）
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" generate-video --prompt-file "loop.txt" --start-frame "base_2k.png" --end-frame "base_2k.png" --duration 4 --max-credits 15 --aspect 16:9 --resolution 720p --out loop.mp4 --json

# 4B. 列出项目素材库并直挂已有视频做局部编辑
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" list-assets --kind video --limit 120 --json
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" generate-video --prompt "Keep lighting and motion. Add one brief natural eye blink at 4s." --project-ref "video:Anime girl" --aspect 16:9 --resolution 720p --out edited.mp4 --json
```

---

## 约束

- **零本机路径绑定**：严禁硬编码个人目录、用户名、代理端口或个人账号索引。
- **不读浏览器敏感文件**：不读取或复制 Chrome `User Data` 下的 Cookie/密码库；网页请求均经本地 Pond 在日常浏览器中原生执行。
- **不代填密码与过验证码**：若账号掉登、地区受限（`unsupported_country`）或触发人机校验立即停止交由用户处理。
- **预算与风控熔断**：内置 WAF 异常活动 / 429 快速止损、`--max-credits` 提交前报价拦截与二进制文件头校验。

---

## 自检

```bash
uv run --no-project --with pillow python -m unittest discover -s "<SKILL_DIR>/tests" -v
uv run --no-project "<SKILL_DIR>/scripts/flow_cli.py" --source pond status --json
```
