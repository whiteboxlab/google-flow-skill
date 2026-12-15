# Google Flow Skill

> **Automate Google Flow (`flow.google.com`) directly from Claude Code, Codex, Antigravity, or OpenCode via the open-source [Pond](https://github.com/whiteboxlab/pond) browser bridge: 0-credit Nano Banana 3 (native 2K/4K/8K, true RGBA transparent PNGs, in-place object-segmented editing), Omni 1.2 Flash video generation, and effortless multi-account (`/u/0`, `/u/1`, ...) switching.**

[简体中文 README](README.md) · [AI-Assisted Install Guide](docs/ai-install.md) · [Agent Skill (`SKILL.md`)](SKILL.md) · [Companion Browser Bridge: Pond](https://github.com/whiteboxlab/pond)

---

## Highlights

- **Reuses your real logged-in Chrome / Edge via [whiteboxlab/pond](https://github.com/whiteboxlab/pond)** — zero re-login, zero focus steal, zero Cookie-file scraping.
- **Full Nano Banana 3 toolkit** — native 2K (and 4K/8K upscaling on Ultra with 6 MB chunked streaming downloads), native `--transparent` RGBA PNGs, all 14 aspect ratios, up to 14 `--ref` / `--project-ref` reference assets with content-hash upload caching.
- **In-place `edit-image` & semantic object segmentation** — `--list-objects` (0-credit read-only probe) + `--select "<label>"` for targeted recoloring, curved text edits, relighting, or transparent cutouts.
- **Omni 1.2 Flash video pipeline** — 3–15s duration control, `Frames` first/last-frame loops, and `Ingredients` multi-asset editing.
- **Zero-hardcode multi-account switching** — defaults to your primary Chrome Google account, with `account set <N|default>`, `--authuser <N>`, and `FLOW_AUTHUSER` plus per-slot project isolation.
- **Built-in guardrails** — `--max-credits` pre-submit quote cap, WAF/429 fast circuit breaker, legacy-model rejection, and binary magic-byte + RGBA alpha verification.

## Quick Start

1. Install and pair **[whiteboxlab/pond](https://github.com/whiteboxlab/pond)** (or hand [Pond's AI Install Guide](https://github.com/whiteboxlab/pond/blob/main/docs/ai-install.md) to your AI Agent).
2. Clone this skill into your Agent skills folder (e.g., `~/.agents/skills/google-flow/`):
   ```bash
   git clone https://github.com/whiteboxlab/google-flow-skill.git
   ```
3. Run directly with `uv` (PEP 723 self-contained dependencies):
   ```bash
   uv run --no-project scripts/flow_cli.py status --json
   uv run --no-project scripts/flow_cli.py account set 1 --json   # optional: switch default slot to /u/1/
   uv run --no-project scripts/flow_cli.py generate --prompt "Porcelain geometric cube mascot" --transparent --quality 2k --max-credits 0 --out mascot.png --json
   ```

## Tests

```bash
uv run --no-project --with pillow python -m unittest discover -s tests -v
```

## License

[MIT License](LICENSE)
