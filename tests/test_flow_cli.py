import socket
import sys
import tempfile
import unittest
from pathlib import Path
from PIL import Image

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import flow_cli  # noqa: E402
import pond_backend  # noqa: E402


class FlowCliUnitTests(unittest.TestCase):
    def test_classify_accounts_redirect_is_auth_required(self) -> None:
        res = flow_cli.classify_page_state("https://accounts.google.com/v3/signin/...", "Sign in")
        self.assertFalse(res["authenticated"])
        self.assertEqual(res["state"], "auth_required")

    def test_classify_about_landing_is_unauthenticated(self) -> None:
        res = flow_cli.classify_page_state(
            "https://flow.google.com/about",
            "Google Flow 您的专属 AI 创意工作室 使用 Google Flow 创建",
        )
        self.assertFalse(res["authenticated"])
        self.assertEqual(res["state"], "about_landing")

    def test_classify_workspace_url_is_authenticated(self) -> None:
        res = flow_cli.classify_page_state(
            "https://flow.google.com/project/abc123",
            "All media Characters Scenes Tools New project",
        )
        self.assertTrue(res["authenticated"])
        self.assertEqual(res["state"], "workspace")

    def test_load_config_resolves_defaults(self) -> None:
        cfg = flow_cli.load_config(require_chrome=False)
        self.assertEqual(cfg.cdp_port, 9222)
        self.assertTrue(str(cfg.profile_dir).endswith("chrome-profile"))
        self.assertTrue(str(cfg.state_file).endswith("state.json"))

    def test_save_and_load_project_url_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            self.assertIsNone(flow_cli.load_saved_project_url(state_file))
            flow_cli.save_project_url(state_file, "https://flow.google.com/about")
            self.assertIsNone(flow_cli.load_saved_project_url(state_file))

            proj = "https://flow.google.com/project/aab440ad-afbd-4283-8f5e-bb72c929dfc2"
            flow_cli.save_project_url(state_file, proj)
            self.assertEqual(flow_cli.load_saved_project_url(state_file), proj)
            self.assertEqual(flow_cli.load_saved_project_url(state_file, authuser=0), proj)
            self.assertIsNone(flow_cli.load_saved_project_url(state_file, authuser=1))

            proj1 = "https://flow.google.com/project/11111111-2222-3333-4444-555555555555/tools"
            flow_cli.save_project_url(state_file, proj1, authuser=1)
            self.assertEqual(
                flow_cli.load_saved_project_url(state_file, authuser=1),
                "https://flow.google.com/u/1/project/11111111-2222-3333-4444-555555555555",
            )
            self.assertEqual(
                flow_cli.normalize_project_root_url("https://flow.google.com/u/1/project/abc/edit/def"),
                "https://flow.google.com/u/1/project/abc",
            )
            self.assertEqual(flow_cli.load_saved_project_url(state_file), proj)
            self.assertEqual(flow_cli.build_flow_home_url(None), "https://flow.google.com")
            self.assertEqual(flow_cli.build_flow_home_url(1), "https://flow.google.com/u/1/")
            self.assertEqual(
                flow_cli.extract_url_authuser("https://flow.google.com/u/2/project/abc"),
                2,
            )

    def test_read_daily_devtools_port_handles_missing_and_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self.assertIsNone(flow_cli.read_daily_devtools_port(tmp_path))

            (tmp_path / "DevToolsActivePort").write_text("not_a_port\n/devtools/browser/abc\n", encoding="utf-8")
            self.assertIsNone(flow_cli.read_daily_devtools_port(tmp_path))

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
                srv.bind(("127.0.0.1", 0))
                srv.listen(1)
                port = srv.getsockname()[1]
                (tmp_path / "DevToolsActivePort").write_text(
                    f"{port}\n/devtools/browser/abc\n", encoding="utf-8"
                )
                self.assertEqual(flow_cli.read_daily_devtools_port(tmp_path), port)

            self.assertIsNone(flow_cli.read_daily_devtools_port(tmp_path))

    def test_resolve_model_label(self) -> None:
        self.assertEqual(flow_cli.resolve_model_label("3"), "Nano Banana 3")
        self.assertEqual(flow_cli.resolve_model_label("nb3"), "Nano Banana 3")
        self.assertEqual(flow_cli.resolve_model_label("latest"), "Nano Banana 3")
        self.assertEqual(flow_cli.resolve_model_label("Nano Banana 4"), "Nano Banana 4")
        self.assertIsNone(flow_cli.resolve_model_label("current"))
        self.assertIsNone(flow_cli.resolve_model_label("keep"))
        self.assertIsNone(flow_cli.resolve_model_label(None))
        for legacy in ("2.1", "lite", "pro", "Nano Banana 2.1", "Nano Banana 2 Lite", "Nano Banana Pro", "Imagen 3"):
            with self.assertRaises(RuntimeError) as ctx:
                flow_cli.resolve_model_label(legacy)
            self.assertIn("LEGACY_MODEL_REJECTED", str(ctx.exception))

    def test_resolve_output_path_single_multi_and_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            self.assertEqual(
                flow_cli.resolve_output_path(str(tmp_dir / "hero.png"), 1, 1, "flow.jpg"),
                tmp_dir / "hero.png",
            )
            self.assertEqual(
                flow_cli.resolve_output_path(str(tmp_dir / "batch.jpg"), 2, 2, "flow.jpg"),
                tmp_dir / "batch_2.jpg",
            )
            self.assertEqual(
                flow_cli.resolve_output_path(str(tmp_dir) + "\\", 1, 1, "desk.jpg"),
                tmp_dir / "desk.jpg",
            )

    def test_save_image_to_target_converts_jpg_to_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src = tmp_dir / "src.jpg"
            dst = tmp_dir / "out.png"
            Image.new("RGB", (64, 36), (120, 180, 90)).save(src, format="JPEG")
            w, h = flow_cli.save_image_to_target(src, dst)
            self.assertEqual((w, h), (64, 36))
            with Image.open(dst) as saved:
                self.assertEqual(saved.format, "PNG")
                self.assertEqual(saved.size, (64, 36))

    def test_is_browse_connected_checks_relay_and_extension(self) -> None:
        self.assertFalse(flow_cli.is_browse_connected(None))
        self.assertFalse(flow_cli.is_browse_connected({"relay": {"running": True}, "extension": {"connected": False}}))
        self.assertTrue(flow_cli.is_browse_connected({"relay": {"running": True}, "extension": {"connected": True}}))

    def test_build_browse_generate_script_safely_embeds_prompt(self) -> None:
        script = flow_cli.build_browse_generate_script(
            {
                "flowUrl": flow_cli.FLOW_URL,
                "projectUrl": None,
                "prompt": '一只"奶蛙"在桌上写代码\n阳光明媚',
                "aspect": "16:9",
                "aspectIcon": "crop_16_9",
                "count": 1,
                "modelLabel": "Nano Banana 3",
                "thinkingLabel": None,
                "quality": "1k",
                "qualityLabel": "1K",
                "timeoutMs": 60000,
            }
        )
        self.assertIn("const PARAMS =", script)
        self.assertIn("一只\\\"奶蛙\\\"", script)
        self.assertIn("window.__flowBlobMap", script)
        self.assertIn("blob.arrayBuffer()", script)
        self.assertIn("warmHit", script)

    def test_pond_backend_status_and_parser_source_option(self) -> None:
        self.assertFalse(pond_backend.is_pond_connected(None))
        self.assertFalse(pond_backend.is_pond_connected({"relay_running": True, "browsers": []}))
        self.assertTrue(
            pond_backend.is_pond_connected(
                {"relay_running": True, "browsers": [{"browser_id": "br-1"}]}
            )
        )
        parser = flow_cli.build_parser()
        parsed = parser.parse_args(["--source", "pond", "status", "--json"])
        self.assertEqual(parsed.source, "pond")
        self.assertTrue(parsed.json)

    def test_pond_backend_loads_token_from_env_pond_home(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "relay.token"
            token_file.write_text("secret-token-123\n", encoding="utf-8")
            old = os.environ.get("POND_HOME")
            os.environ["POND_HOME"] = tmp
            try:
                tok, home = pond_backend.load_pond_token()
                self.assertEqual(tok, "secret-token-123")
                self.assertEqual(home, Path(tmp))
            finally:
                if old is None:
                    os.environ.pop("POND_HOME", None)
                else:
                    os.environ["POND_HOME"] = old

    def test_generate_video_parser_and_output_path_helpers(self) -> None:
        parser = flow_cli.build_parser()
        parsed = parser.parse_args(
            [
                "generate-video",
                "--prompt",
                "a cute frog",
                "--out",
                "clip.mp4",
                "--aspect",
                "16:9",
                "--resolution",
                "720p",
                "--download-quality",
                "1080p",
                "--json",
            ]
        )
        self.assertEqual(parsed.command, "generate-video")
        self.assertEqual(parsed.aspect, "16:9")
        self.assertEqual(parsed.resolution, "720p")
        self.assertEqual(parsed.download_quality, "1080p")
        self.assertEqual(pond_backend.VIDEO_DOWNLOAD_TOKEN_MAP["4k"], "4K")
        self.assertEqual(pond_backend.VIDEO_DOWNLOAD_TOKEN_MAP["gif"], "270p")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            self.assertEqual(
                flow_cli.resolve_video_output_path(str(tmp_dir / "demo.mp4"), 1, 1, "raw.mp4"),
                tmp_dir / "demo.mp4",
            )
            self.assertEqual(
                flow_cli.resolve_video_output_path(str(tmp_dir / "demo"), 1, 1, "raw.gif", ".gif"),
                tmp_dir / "demo.gif",
            )
            self.assertEqual(
                flow_cli.resolve_video_output_path(str(tmp_dir / "batch.mp4"), 2, 2, "raw.mp4"),
                tmp_dir / "batch_2.mp4",
            )
            self.assertEqual(
                flow_cli.resolve_video_output_path(str(tmp_dir) + "\\", 1, 1, "frog.mp4"),
                tmp_dir / "frog.mp4",
            )

    def test_build_ref_upload_name_puts_hash_first_and_sanitizes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "中文 超级长的文件名_character_sheet_final_v99.PNG"
            p.write_bytes(b"fake-png-content-1")
            tok1, name1 = pond_backend.build_ref_upload_name(p)
            self.assertRegex(tok1, r"^ref_[0-9a-f]{8}$")
            self.assertTrue(name1.startswith(tok1 + "_"))
            self.assertTrue(name1.endswith(".png"))
            self.assertLessEqual(len(name1), 34)

            p.write_bytes(b"fake-png-content-2")
            tok2, _ = pond_backend.build_ref_upload_name(p)
            self.assertNotEqual(tok1, tok2)

    def test_validate_ref_paths_checks_existence_empty_and_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            missing = tmp_dir / "nope.png"
            with self.assertRaises(FileNotFoundError):
                pond_backend.validate_ref_paths([str(missing)])

            empty = tmp_dir / "empty.png"
            empty.write_bytes(b"")
            with self.assertRaises(RuntimeError):
                pond_backend.validate_ref_paths([str(empty)])

            bad_ext = tmp_dir / "note.txt"
            bad_ext.write_text("hi", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                pond_backend.validate_ref_paths([str(bad_ext)])

            clip = tmp_dir / "loop.mp4"
            clip.write_bytes(b"0000")
            with self.assertRaises(RuntimeError):
                pond_backend.validate_ref_paths([str(clip)], allow_video=False)
            self.assertEqual(pond_backend.validate_ref_paths([str(clip)], allow_video=True), [clip.resolve()])

            pic = tmp_dir / "hero.webp"
            pic.write_bytes(b"RIFF1234")
            self.assertEqual(pond_backend.validate_ref_paths([str(pic)]), [pic.resolve()])

    def test_resolve_prompt_text_and_ref_cli_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pf = Path(tmp) / "prompt.txt"
            pf.write_text("\ufeff  cinematic anime portrait  \n", encoding="utf-8")
            self.assertEqual(flow_cli.resolve_prompt_text(None, str(pf)), "cinematic anime portrait")
            self.assertEqual(flow_cli.resolve_prompt_text("hello", None), "hello")
            with self.assertRaises(RuntimeError):
                flow_cli.resolve_prompt_text("hello", str(pf))
            with self.assertRaises(RuntimeError):
                flow_cli.resolve_prompt_text(None, None)

        parser = flow_cli.build_parser()
        g = parser.parse_args(
            ["generate", "--prompt-file", "p.txt", "--ref", "a.png", "--ref", "b.jpg", "--no-ref-cache", "--out", "o.png"]
        )
        self.assertEqual(g.ref, ["a.png", "b.jpg"])
        self.assertTrue(g.no_ref_cache)
        self.assertEqual(g.prompt_file, "p.txt")

        v = parser.parse_args(
            ["generate-video", "--prompt", "walk", "--ref", "c.png", "--ref", "d.mp4", "--out", "o.mp4"]
        )
        self.assertEqual(v.ref, ["c.png", "d.mp4"])
        self.assertFalse(v.no_ref_cache)

        ins = parser.parse_args(["inspect", "--json"])
        self.assertTrue(ins.json)

    def test_attach_refs_via_pond_handles_cache_hit_and_silent_upload(self) -> None:
        class FakePondClient:
            def __init__(self, cached_tokens: set[str]) -> None:
                self.assets: list[str] = [f"image {t}_cached.png Image" for t in cached_tokens]
                self.search = ""
                self.overlay_open = False
                self.chips = 0
                self.uploaded_batches: list[list[str]] = []
                self.hook_active = False

            def wait_for(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def click(self, target: str, timeout_ms: int = 15_000) -> None:
                if "Add ingredients" in target:
                    self.overlay_open = True
                elif "Upload media" in target:
                    if not self.hook_active:
                        raise AssertionError("Upload media clicked without file-picker interception hook!")

            def call_cmd(self, method: str, params=None, timeout_ms: int = 30_000):
                params = params or {}
                if method == "press" and params.get("key") == "Escape":
                    self.overlay_open = False
                elif method == "upload":
                    files = list(params.get("files") or [])
                    self.uploaded_batches.append(files)
                    for fp in files:
                        self.assets.insert(0, f"image {Path(fp).name} Image")
                return {"ok": True}

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                if "__flowOrigInputClick = HTMLInputElement" in expr:
                    self.hook_active = True
                    return True
                if "delete window.__flowOrigInputClick" in expr:
                    self.hook_active = False
                    return None
                if "window.__flowCapturedInputs || 0" in expr:
                    return 1
                if "querySelector('.cdk-overlay-container input[aria-label=\"Search assets\"]')" in expr and "Boolean(" in expr:
                    return self.overlay_open
                if "Object.getOwnPropertyDescriptor(HTMLInputElement.prototype" in expr:
                    import re as _re
                    m = _re.search(r"setter\.call\(inp,\s*(\".*?\")\)", expr)
                    if m:
                        import json as _json
                        self.search = _json.loads(m.group(1))
                    return True
                if "button.asset-item')).map" in expr:
                    q = self.search.lower()
                    return [
                        {"text": a, "disabled": False}
                        for a in self.assets
                        if (not q or q in a.lower())
                    ]
                if "el.click(); return true;" in expr:
                    self.chips += 1
                    self.overlay_open = False
                    return True
                if 'button[aria-label="Ingredient"]' in expr and ".length" in expr:
                    return self.chips
                return False

        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "a.png"
            b = Path(tmp) / "b.png"
            a.write_bytes(b"img-A-bytes")
            b.write_bytes(b"img-B-bytes")
            tok_a, _ = pond_backend.build_ref_upload_name(a)
            tok_b, _ = pond_backend.build_ref_upload_name(b)

            fake = FakePondClient(cached_tokens={tok_a})
            attached = pond_backend.attach_refs_via_pond(fake, [a, b], use_cache=True)
            self.assertEqual(len(attached), 2)
            self.assertTrue(attached[0]["cacheHit"])
            self.assertFalse(attached[1]["cacheHit"])
            self.assertEqual(len(fake.uploaded_batches), 1)
            self.assertEqual(len(fake.uploaded_batches[0]), 1)
            self.assertIn(tok_b, fake.uploaded_batches[0][0])
            self.assertFalse(fake.hook_active)
            self.assertEqual(fake.chips, 2)

    def test_video_frames_parser_and_submit_enter_fallback(self) -> None:
        parser = flow_cli.build_parser()
        vf = parser.parse_args(
            [
                "generate-video",
                "--prompt",
                "gentle breathing loop",
                "--start-frame",
                "idle.png",
                "--end-frame",
                "idle.png",
                "--resolution",
                "360p",
                "--out",
                "loop.mp4",
            ]
        )
        self.assertEqual(vf.start_frame, "idle.png")
        self.assertEqual(vf.end_frame, "idle.png")
        self.assertEqual(vf.ref, [])

        class FakeSubmitClient:
            def __init__(self, accept_on_enter: bool) -> None:
                self.accept_on_enter = accept_on_enter
                self.submitted = False
                self.pressed: list[str] = []
                self.clicked: list[str] = []

            def click(self, target: str, timeout_ms: int = 10_000) -> None:
                self.clicked.append(target)
                if "Start generation" in target:
                    self.submitted = True

            def call_cmd(self, method: str, params=None, timeout_ms: int = 10_000):
                if method == "press":
                    key = (params or {}).get("key", "")
                    self.pressed.append(key)
                    if key == "Enter" and self.accept_on_enter:
                        self.submitted = True
                return {"ok": True}

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 10_000):
                if "tbLen:" in expr:
                    return {"tbLen": 0 if self.submitted else 25, "chips": 0 if self.submitted else 1, "startDis": self.submitted}
                if "Start generation" in expr and "disabled" in expr:
                    return False
                return []

        c_enter = FakeSubmitClient(accept_on_enter=True)
        self.assertEqual(pond_backend._submit_flow_prompt_via_pond(c_enter), "enter")
        self.assertEqual(c_enter.pressed, ["Enter"])

        with self.assertRaises(RuntimeError):
            pond_backend.generate_video_via_pond(
                c_enter,
                prompt="x",
                out_arg="x.mp4",
                aspect="16:9",
                resolution="720p",
                count=1,
                model_label=None,
                download_quality="720p",
                desired_project=None,
                timeout_s=30,
                resolve_video_output_path_fn=lambda *a: Path("x.mp4"),
                save_project_url_fn=lambda *a: None,
                state_file=Path("state.json"),
                ref_paths=[Path("a.png")],
                start_frame=Path("b.png"),
            )

    def test_upload_rights_dialog_rejects_without_flag_and_clicks_single_agree(self) -> None:
        class FakeDialogClient:
            def __init__(self) -> None:
                self.actions: list[str] = []

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 10_000):
                if "title: txt.split" in expr:
                    return {"found": True, "title": "Rights to use this video", "btns": ["Cancel", "I agree, do not show again", "I agree"]}
                if "^cancel$" in expr:
                    self.actions.append("cancel")
                    return None
                if "^i agree$" in expr:
                    self.actions.append("i_agree_once")
                    return True
                return False

        fd1 = FakeDialogClient()
        with self.assertRaises(RuntimeError) as ctx:
            pond_backend._handle_upload_rights_dialog(fd1, accept_rights=False)
        self.assertIn("RIGHTS_DIALOG_REQUIRED", str(ctx.exception))
        self.assertEqual(fd1.actions, ["cancel"])

        fd2 = FakeDialogClient()
        self.assertTrue(pond_backend._handle_upload_rights_dialog(fd2, accept_rights=True))
        self.assertEqual(fd2.actions, ["i_agree_once"])
        self.assertEqual(pond_backend.VIDEO_DOWNLOAD_TOKEN_MAP["360p"], "360p")

    def test_diff_new_video_tiles_blocks_img_video_swap_false_positive(self) -> None:
        before = [
            {"key": "https://flow.google.com/asb/VID_OLD", "imgSrc": "", "vidSrc": "https://flow.google.com/asb/VID_OLD", "title": "Sunset loop"},
            {"key": "https://flow.google.com/asb/IMG_1", "imgSrc": "https://flow.google.com/asb/IMG_1", "vidSrc": "", "title": "Day loop"},
        ]
        before_srcs = {"https://flow.google.com/asb/VID_OLD", "https://flow.google.com/asb/IMG_1"}

        # Old tile switches from <video> src to poster <img> src without any new video added -> MUST return []!
        swapped_only = [
            {"key": "https://flow.google.com/asb/IMG_OLD_POSTER", "imgSrc": "https://flow.google.com/asb/IMG_OLD_POSTER", "vidSrc": "", "title": "Sunset loop"},
            {"key": "https://flow.google.com/asb/IMG_1", "imgSrc": "https://flow.google.com/asb/IMG_1", "vidSrc": "", "title": "Day loop"},
        ]
        self.assertEqual(pond_backend._diff_new_video_tiles(before, before_srcs, swapped_only, 1), [])

        # Even when a brand-new tile arrives simultaneously with the old tile's swap -> return ONLY the new tile!
        with_new = [
            {"key": "https://flow.google.com/asb/IMG_NEW", "imgSrc": "https://flow.google.com/asb/IMG_NEW", "vidSrc": "", "title": "Moonlight loop"},
            *swapped_only,
        ]
        diff = pond_backend._diff_new_video_tiles(before, before_srcs, with_new, 1)
        self.assertEqual(len(diff), 1)
        self.assertEqual(diff[0]["title"], "Moonlight loop")

        # Virtualized 24-tile cap: prepending 1 new video evicts bottom old tile (length stays EQUAL!)
        evicted_cap = [
            {"key": "https://flow.google.com/asb/IMG_NEW_CAP", "imgSrc": "https://flow.google.com/asb/IMG_NEW_CAP", "vidSrc": "", "title": "Dragon loop"},
            {"key": "https://flow.google.com/asb/VID_OLD", "imgSrc": "", "vidSrc": "https://flow.google.com/asb/VID_OLD", "title": "Sunset loop"},
        ]
        diff_cap = pond_backend._diff_new_video_tiles(before, before_srcs, evicted_cap, 1)
        self.assertEqual(len(diff_cap), 1)
        self.assertEqual(diff_cap[0]["title"], "Dragon loop")

    def test_diff_new_image_tiles_ignores_bottom_lazy_loaded_old_tiles(self) -> None:
        before = [
            "https://flow.google.com/asb/ANCHOR_1=s1600-rw",
            "https://flow.google.com/asb/ANCHOR_2=s1600-rw",
        ]
        # While generating, 2 old off-screen tiles at the bottom finish lazy-loading -> MUST return []!
        lazy_bottom_only = [
            "https://flow.google.com/asb/ANCHOR_1=s1024-rw",
            "https://flow.google.com/asb/ANCHOR_2=s1600-rw",
            "https://flow.google.com/asb/OLD_PIXEL_1=s1600-rw",
            "https://flow.google.com/asb/OLD_PIXEL_2=s1600-rw",
        ]
        self.assertEqual(pond_backend._diff_new_image_tiles(before, lazy_bottom_only, 2), [])

        # First of 2 new tiles finishes at top while second still spinning -> return length 1 (not OLD_PIXEL_1!)
        one_ready = ["https://flow.google.com/asb/NEW_1=s1600-rw", *lazy_bottom_only]
        self.assertEqual(
            pond_backend._diff_new_image_tiles(before, one_ready, 2),
            ["https://flow.google.com/asb/NEW_1=s1600-rw"],
        )

        # Both new tiles finish above anchor -> return exact 2 new tiles
        both_ready = [
            "https://flow.google.com/asb/NEW_1=s1600-rw",
            "https://flow.google.com/asb/NEW_2=s1600-rw",
            *lazy_bottom_only,
        ]
        self.assertEqual(
            pond_backend._diff_new_image_tiles(before, both_ready, 2),
            [
                "https://flow.google.com/asb/NEW_1=s1600-rw",
                "https://flow.google.com/asb/NEW_2=s1600-rw",
            ],
        )

        # Brand-new empty project -> accepts first count tiles directly
        self.assertEqual(
            pond_backend._diff_new_image_tiles([], ["https://flow.google.com/asb/FIRST=s1600-rw"], 1),
            ["https://flow.google.com/asb/FIRST=s1600-rw"],
        )

    def test_project_ref_parsing_and_attachment_with_detail_add_button(self) -> None:
        self.assertEqual(pond_backend.parse_project_ref_spec("video:6"), ("video", "6"))
        self.assertEqual(
            pond_backend.parse_project_ref_spec("video:Anime character in deep-sea"),
            ("video", "Anime character in deep-sea"),
        )
        self.assertEqual(pond_backend.parse_project_ref_spec("ref_e561c174"), ("all", "ref_e561c174"))

        parser = flow_cli.build_parser()
        pv = parser.parse_args(
            [
                "--authuser",
                "1",
                "generate-video",
                "--prompt",
                "add gentle blink",
                "--project-ref",
                "video:Anime girl blinking in breeze",
                "--out",
                "edit.mp4",
            ]
        )
        self.assertEqual(pv.authuser, 1)
        self.assertEqual(pv.project_ref, ["video:Anime girl blinking in breeze"])

        class FakeProjectRefClient:
            def __init__(self) -> None:
                self.overlay_open = False
                self.tab = "All"
                self.chips = 0
                self.preview_open = False

            def wait_for(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def click(self, target: str, timeout_ms: int = 15_000) -> None:
                if "Add ingredients" in target:
                    self.overlay_open = True
                elif "detail-add-to-prompt-btn" in target:
                    self.chips += 1
                    self.preview_open = False
                    self.overlay_open = False

            def call_cmd(self, method: str, params=None, timeout_ms: int = 30_000):
                if method == "press" and (params or {}).get("key") == "Escape":
                    self.overlay_open = False
                return {"ok": True}

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                if 'mat-list-item[role="tab"]' in expr:
                    if '"Videos"' in expr:
                        self.tab = "Videos"
                    return True
                if 'input[aria-label="Search assets"]' in expr and "Boolean(" in expr:
                    return self.overlay_open
                if "button.asset-item')).map" in expr:
                    return [
                        {"index": 0, "text": "Anime girl blinking in breeze", "disabled": False},
                        {"index": 1, "text": "Anime character in deep-sea wall…", "disabled": False},
                    ]
                if "el.click(); return true;" in expr:
                    # Videos preview first and require clicking detail-add-to-prompt-btn
                    self.preview_open = True
                    return True
                if "detail-add-to-prompt-btn" in expr:
                    return self.preview_open
                if 'button[aria-label="Ingredient"]' in expr and ".length" in expr:
                    return self.chips
                return False

        fake = FakeProjectRefClient()
        res = pond_backend.attach_project_refs_via_pond(fake, ["video:Anime character in deep-sea"])
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["kind"], "video")
        self.assertEqual(fake.tab, "Videos")
        self.assertEqual(fake.chips, 1)

    def test_scotty_video_upload_403_fails_fast_with_diagnostic(self) -> None:
        class FakeScotty403Client:
            def wait_for(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def click(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def call_cmd(self, method: str, params=None, timeout_ms: int = 30_000):
                return {"ok": True}

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                if "window.__flowCapturedInputs || 0" in expr:
                    return 1
                if "window.__flowUploadErrors || []" in expr:
                    return [
                        {
                            "status": 403,
                            "url": "/upload/v1/flow/upload/video/390619c3",
                            "body": "User does not have access to project 390619c3",
                        }
                    ]
                if "button.asset-item')).map" in expr:
                    return []
                return False

        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "clip.mp4"
            clip.write_bytes(b"fake-mp4-bytes")
            with self.assertRaises(RuntimeError) as ctx:
                pond_backend._ensure_assets_uploaded_via_pond(
                    FakeScotty403Client(),
                    [clip],
                    open_overlay_fn=lambda: None,
                    use_cache=False,
                    upload_timeout_s=5,
                )
            self.assertIn("SCOTTY_VIDEO_UPLOAD_403", str(ctx.exception))
            self.assertIn("--project-ref", str(ctx.exception))


class FlowCliAdversarialTests(unittest.TestCase):
    def test_pond_http_client_keepalive_reconnect_chunked_batch_and_no_4xx_retry(self) -> None:
        import http.server
        import json as _json
        import threading

        state = {
            "tcp_accepts": 0,
            "requests": 0,
            "batch_sizes": [],
            "force_close_after_n": 2,
            "fail_next_400": False,
        }

        class TrackingServer(http.server.ThreadingHTTPServer):
            def get_request(self):
                conn, addr = super().get_request()
                state["tcp_accepts"] += 1
                return conn, addr

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = _json.loads(self.rfile.read(length).decode("utf-8"))
                state["requests"] += 1
                if self.headers.get("Authorization") != "Bearer tok-ka":
                    self.send_response(401)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return

                if state["fail_next_400"]:
                    state["fail_next_400"] = False
                    err = _json.dumps({"error": "invalid session"}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                method = body.get("method")
                params = body.get("params") or {}
                if method == "batch":
                    steps = params.get("steps") or []
                    state["batch_sizes"].append(len(steps))
                    res = {
                        "ok": True,
                        "result": {
                            "completed": len(steps),
                            "total": len(steps),
                            "results": [{"step": i, "action": s.get("action"), "result": {"ok": True}} for i, s in enumerate(steps)],
                        },
                    }
                else:
                    res = {"ok": True, "result": {"value": state["requests"]}}

                raw = _json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if state["requests"] == state["force_close_after_n"]:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                else:
                    self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(raw)

        srv = TrackingServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        client = pond_backend.PondHttpClient(port=srv.server_port, token="tok-ka")
        try:
            # First two evals reuse a single TCP connection via HTTP Keep-Alive
            self.assertEqual(client.eval_expr("1"), 1)
            self.assertEqual(client.eval_expr("2"), 2)
            self.assertEqual(state["tcp_accepts"], 1)

            # Request #2 closed connection; request #3 drops stale socket and reconnects cleanly
            self.assertEqual(client.eval_expr("3"), 3)
            self.assertEqual(state["tcp_accepts"], 2)

            # 4xx errors MUST fail fast without retrying
            state["fail_next_400"] = True
            reqs_before = state["requests"]
            with self.assertRaises(RuntimeError) as ctx:
                client.eval_expr("4")
            self.assertIn("invalid session", str(ctx.exception))
            self.assertEqual(state["requests"], reqs_before + 1)

            # Batch automatically chunks >50 steps (65 -> 50 + 15)
            steps = [{"action": "eval", "value": str(i)} for i in range(65)]
            batch_out = client.batch(steps)
            self.assertEqual(len(batch_out), 65)
            self.assertEqual(state["batch_sizes"], [50, 15])
        finally:
            client.close()
            srv.shutdown()
            srv.server_close()

    def test_parse_nzlxg_credits_adversarial_frames(self) -> None:
        raw_ok = ")]}'\n\n149\n[[\"wrb.fr\",\"nzlxg\",\"[886,1,2,2,null,886,[1797170280,319000000]]\",null,null,null,\"generic\"]]\n"
        self.assertEqual(pond_backend.parse_nzlxg_credits(raw_ok), 886)

        raw_zero = ")]}'\n[[\"wrb.fr\",\"nzlxg\",\"[null,null,2,2,null,null,[1700000000]]\",null,null,null,\"generic\"]]\n"
        self.assertEqual(pond_backend.parse_nzlxg_credits(raw_zero), 0)

        # Malformed / truncated / bool / negative frames MUST NEVER coerce to 0
        bad_payloads = [
            "",
            ")]}\n[[\"wrb.fr\",\"other\",\"[100]\",null]]",
            ")]}\n[[\"wrb.fr\",\"nzlxg\",\"[null,null,null,2,null,null,[]]\",null]]",
            ")]}\n[[\"wrb.fr\",\"nzlxg\",\"[null]\",null]]",
            ")]}\n[[\"wrb.fr\",\"nzlxg\",\"[true,1,2,2,null,true,[]]\",null]]",
            ")]}\n[[\"wrb.fr\",\"nzlxg\",\"[-5,1,2,2,null,-5,[]]\",null]]",
            ")]}\n[[\"wrb.fr\",\"nzlxg\",\"not-json\",null]]",
        ]
        for bad in bad_payloads:
            with self.assertRaises(ValueError):
                pond_backend.parse_nzlxg_credits(bad)

    def test_credit_quote_and_fail_closed_cap(self) -> None:
        self.assertEqual(pond_backend.parse_credit_quote("Omni 1.2 Flash\nGenerating will use 24 credits"), 24)
        self.assertEqual(pond_backend.parse_credit_quote("Generating will use 0 credits"), 0)
        self.assertIsNone(pond_backend.parse_credit_quote("Omni 1.2 Flash"))

        self.assertEqual(pond_backend.enforce_credit_cap(0, 0, route="image"), 0)
        self.assertEqual(pond_backend.enforce_credit_cap(24, 24, route="video"), 24)
        self.assertIsNone(pond_backend.enforce_credit_cap(None, None, route="image"))

        with self.assertRaises(RuntimeError) as over_ctx:
            pond_backend.enforce_credit_cap(25, 24, route="video")
        self.assertIn("CREDIT_CAP_EXCEEDED", str(over_ctx.exception))

        # Fail closed when quote cannot be read while --max-credits is active
        with self.assertRaises(RuntimeError) as missing_ctx:
            pond_backend.enforce_credit_cap(None, 24, route="video")
        self.assertIn("CREDIT_CAP_EXCEEDED", str(missing_ctx.exception))

        with self.assertRaises(RuntimeError):
            pond_backend.enforce_credit_cap(10, -1, route="video")
        with self.assertRaises(RuntimeError):
            pond_backend.enforce_credit_cap(10, True, route="video")  # type: ignore[arg-type]

    def test_classify_network_failure_and_waf_fast_fail_in_generation(self) -> None:
        self.assertEqual(
            pond_backend.classify_network_failure([{"status": 200, "url": "/batchexecute", "body": "PUBLIC_ERROR_UNUSUAL_ACTIVITY"}])[0],
            "WAF_UNUSUAL_ACTIVITY",
        )
        self.assertEqual(
            pond_backend.classify_network_failure([{"status": 429, "url": "/batchexecute", "body": ""}])[0],
            "RATE_LIMITED",
        )
        self.assertEqual(
            pond_backend.classify_network_failure([{"status": 200, "url": "/batchexecute", "body": "INSUFFICIENT_CREDITS"}])[0],
            "QUOTA_EXCEEDED",
        )
        self.assertIsNone(pond_backend.classify_network_failure([{"status": 200, "url": "/batchexecute", "body": "ok"}]))

        class FakeWafClient:
            def __init__(self) -> None:
                self.submitted = False
                self.cleaned = False

            def call_cmd(self, method: str, params=None, timeout_ms: int = 30_000):
                if method == "tabs_list":
                    return {"tabs": [{"url": "https://flow.google.com/project/p1"}]}
                if method == "press" and (params or {}).get("key") == "Enter":
                    self.submitted = True
                return {"ok": True}

            def wait_for(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def click(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                if "delete window.__flowOrigGenFetch" in expr:
                    self.cleaned = True
                    return True
                if "window.__flowGenNetEvents || []" in expr:
                    return [{"status": 200, "url": "/batchexecute", "body": "PUBLIC_ERROR_UNUSUAL_ACTIVITY"}] if self.submitted else []
                if "hasClose:" in expr:
                    return {"url": "https://flow.google.com/project/p1", "body": "workspace", "hasClose": False, "agentText": "spark_off", "triggerText": "Nano Banana 4 crop_16_9 x1"}
                if "clickedClear:" in expr:
                    return {"clickedClear": False, "clickedChips": 0, "remaining": 0}
                if "tbLen:" in expr:
                    return {"tbLen": 0 if self.submitted else 10, "chips": 0, "startDis": self.submitted}
                if "Start generation" in expr and "disabled" in expr:
                    return False
                if "const items =" in expr and "errNow" in expr:
                    return {"items": [], "errNow": None}
                if "flow-tile-container" in expr:
                    return []
                return 0

        fake = FakeWafClient()
        import time as _time
        t0 = _time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError) as ctx:
                pond_backend.generate_via_pond(
                    fake,
                    prompt="test waf",
                    out_arg=str(Path(tmp) / "out.png"),
                    aspect="16:9",
                    aspect_icon="crop_16_9",
                    count=1,
                    model_label="Nano Banana 4",
                    thinking_label=None,
                    quality="1k",
                    quality_label="1K",
                    desired_project="https://flow.google.com/project/p1",
                    timeout_s=30,
                    resolve_output_path_fn=flow_cli.resolve_output_path,
                    save_image_to_target_fn=flow_cli.save_image_to_target,
                    save_project_url_fn=lambda *a: None,
                    state_file=Path(tmp) / "state.json",
                )
        elapsed = _time.monotonic() - t0
        self.assertIn("WAF_UNUSUAL_ACTIVITY", str(ctx.exception))
        self.assertLess(elapsed, 4.0)
        self.assertTrue(fake.cleaned)

    def test_submit_reconcile_required_on_poll_timeout(self) -> None:
        class FakeTimeoutClient:
            def __init__(self) -> None:
                self.submitted = False
                self.cleaned = False

            def call_cmd(self, method: str, params=None, timeout_ms: int = 30_000):
                if method == "tabs_list":
                    return {"tabs": [{"url": "https://flow.google.com/project/p1"}]}
                if method == "press" and (params or {}).get("key") == "Enter":
                    self.submitted = True
                return {"ok": True}

            def wait_for(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def click(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                if "delete window.__flowOrigGenFetch" in expr:
                    self.cleaned = True
                    return True
                if "window.__flowGenNetEvents || []" in expr:
                    return []
                if "hasClose:" in expr:
                    return {"url": "https://flow.google.com/project/p1", "body": "workspace", "hasClose": False, "agentText": "spark_off", "triggerText": "Nano Banana 4 crop_16_9 x1"}
                if "clickedClear:" in expr:
                    return {"clickedClear": False, "clickedChips": 0, "remaining": 0}
                if "tbLen:" in expr:
                    return {"tbLen": 0 if self.submitted else 10, "chips": 0, "startDis": self.submitted}
                if "Start generation" in expr and "disabled" in expr:
                    return False
                if "const items =" in expr and "errNow" in expr:
                    return {"items": [], "errNow": None}
                if "flow-tile-container" in expr:
                    return []
                return 0

        fake = FakeTimeoutClient()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(TimeoutError) as ctx:
                pond_backend.generate_via_pond(
                    fake,
                    prompt="slow run",
                    out_arg=str(Path(tmp) / "out.png"),
                    aspect="16:9",
                    aspect_icon="crop_16_9",
                    count=1,
                    model_label="Nano Banana 4",
                    thinking_label=None,
                    quality="1k",
                    quality_label="1K",
                    desired_project="https://flow.google.com/project/p1",
                    timeout_s=0.35,
                    resolve_output_path_fn=flow_cli.resolve_output_path,
                    save_image_to_target_fn=flow_cli.save_image_to_target,
                    save_project_url_fn=lambda *a: None,
                    state_file=Path(tmp) / "state.json",
                )
        self.assertIn("SUBMIT_RECONCILE_REQUIRED", str(ctx.exception))
        self.assertTrue(fake.cleaned)

    def test_validate_downloaded_media_bytes_rejects_corrupt_and_html(self) -> None:
        pond_backend.validate_downloaded_media_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32, "image")
        pond_backend.validate_downloaded_media_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, "image")
        pond_backend.validate_downloaded_media_bytes(b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 16, "image")
        pond_backend.validate_downloaded_media_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32, "video")
        pond_backend.validate_downloaded_media_bytes(b"GIF89a" + b"\x00" * 32, "video")

        for bad in (
            b"",
            b"<!DOCTYPE html><html><title>Sign in</title>accounts.google.com</html>",
            b'{"error": "rate limit"}',
            b"\x01\x02\x03\x04" * 20,
        ):
            with self.assertRaises(RuntimeError):
                pond_backend.validate_downloaded_media_bytes(bad, "image")
            with self.assertRaises(RuntimeError):
                pond_backend.validate_downloaded_media_bytes(bad, "video")

    def test_video_duration_slider_self_calibration_and_bounds(self) -> None:
        class FakeSliderClient:
            def __init__(self, *, has_slider: bool = True, offset: int = 3) -> None:
                self.has_slider = has_slider
                self.offset = offset
                self.val = 5

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                sec = self.val + self.offset
                if "hasLengthSlider:" in expr:
                    return {
                        "open": True,
                        "panelText": f"Length\n{sec} Sec\nGenerating will use {sec * 3} credits",
                        "checkedRadios": ["Video", "Ingredients", "16:9", "720p", "x1"],
                        "allRadios": [],
                        "aspectDropdown": None,
                        "modelText": "Omni 1.2 Flash",
                        "hasLengthSlider": self.has_slider,
                        "sliderVal": self.val if self.has_slider else None,
                        "sliderMin": 0 if self.has_slider else None,
                        "sliderMax": 12 if self.has_slider else None,
                    }
                if "setter.call(inp," in expr:
                    import re as _re
                    m = _re.search(r"setter\.call\(inp,\s*'(-?\d+)'\)", expr)
                    if m:
                        self.val = max(0, min(12, int(m.group(1))))
                    sec2 = self.val + self.offset
                    return f"Length\n{sec2} Sec\nGenerating will use {sec2 * 3} credits"
                return ""

        # Standard offset=3: 8s -> 4s
        c1 = FakeSliderClient(has_slider=True, offset=3)
        self.assertEqual(pond_backend._set_video_duration_in_overlay(c1, 4), 4)
        self.assertEqual(c1.val, 1)

        # Shifted offset=4: cur_sec reads 9 Sec at val=5, still calculates exact target_v=0 -> 4 Sec
        c2 = FakeSliderClient(has_slider=True, offset=4)
        self.assertEqual(pond_backend._set_video_duration_in_overlay(c2, 4), 4)
        self.assertEqual(c2.val, 0)

        # Regression: _set_video_duration_in_overlay must ignore synchronous return value and read settled overlay state
        class StaleSyncClient(FakeSliderClient):
            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                if "setter.call(inp," in expr:
                    super().eval_expr(expr, main_world=main_world, timeout_ms=timeout_ms)
                    return "Length\n8 Sec\nGenerating will use 24 credits"  # stale text if wrongly trusted!
                return super().eval_expr(expr, main_world=main_world, timeout_ms=timeout_ms)

        c_stale = StaleSyncClient(has_slider=True, offset=3)
        self.assertEqual(pond_backend._set_video_duration_in_overlay(c_stale, 4), 4)
        self.assertEqual(c_stale.val, 1)

        # Out of bounds -> DURATION_OUT_OF_RANGE
        with self.assertRaises(RuntimeError) as oob:
            pond_backend._set_video_duration_in_overlay(c1, 20)
        self.assertIn("DURATION_OUT_OF_RANGE", str(oob.exception))

        # Unsupported model -> DURATION_UNSUPPORTED
        c_no = FakeSliderClient(has_slider=False)
        with self.assertRaises(RuntimeError) as unsup:
            pond_backend._set_video_duration_in_overlay(c_no, 6)
        self.assertIn("DURATION_UNSUPPORTED", str(unsup.exception))

    def test_cli_new_flags_and_video_model_shorthands(self) -> None:
        self.assertEqual(flow_cli.resolve_video_model_label("omni-1.2"), "Omni 1.2 Flash")
        self.assertEqual(flow_cli.resolve_video_model_label("latest"), "Omni 1.2 Flash")
        self.assertEqual(flow_cli.resolve_video_model_label("Omni 1.3 Flash"), "Omni 1.3 Flash")
        self.assertIsNone(flow_cli.resolve_video_model_label("current"))
        for legacy in ("omni-1.1", "Omni 1.1 Flash", "veo-lite", "veo-fast", "veo-quality", "Veo 3.1 - Lite"):
            with self.assertRaises(RuntimeError) as ctx:
                flow_cli.resolve_video_model_label(legacy)
            self.assertIn("LEGACY_MODEL_REJECTED", str(ctx.exception))

        parser = flow_cli.build_parser()
        cr = parser.parse_args(["--authuser", "1", "credits", "--json"])
        self.assertEqual(cr.command, "credits")
        self.assertEqual(cr.authuser, 1)
        self.assertTrue(cr.json)

        gv = parser.parse_args(
            [
                "generate-video",
                "--prompt",
                "wave",
                "--model",
                "omni-1.2",
                "--duration",
                "4",
                "--max-credits",
                "12",
                "--out",
                "clip.mp4",
            ]
        )
        self.assertEqual(gv.duration, 4)
        self.assertEqual(gv.max_credits, 12)
        self.assertEqual(gv.model, "omni-1.2")

        la = parser.parse_args(["list-assets", "--kind", "video", "--limit", "200", "--json"])
        self.assertEqual(la.limit, 200)

    def test_list_project_assets_scroll_collects_beyond_first_viewport(self) -> None:
        class FakeScrollAssetsClient:
            def __init__(self) -> None:
                self.offset = 0
                self.all_items = [
                    {"index": 0, "text": "clip_01", "disabled": False},
                    {"index": 1, "text": "clip_02", "disabled": False},
                    {"index": 2, "text": "clip_03", "disabled": False},
                    {"index": 3, "text": "clip_04", "disabled": False},
                ]

            def call_cmd(self, method: str, params=None, timeout_ms: int = 30_000):
                if method == "tabs_list":
                    return {"tabs": [{"url": "https://flow.google.com/project/p1"}]}
                return {"ok": True}

            def wait_for(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def click(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                if "location.href" in expr:
                    return "https://flow.google.com/project/p1"
                if "Search assets" in expr and "Boolean(" in expr:
                    return True
                if "button.asset-item')).map" in expr:
                    return self.all_items[self.offset : self.offset + 2]
                if "p.scrollHeight > p.clientHeight" in expr:
                    if self.offset + 2 < len(self.all_items):
                        self.offset += 2
                        return True
                    return False
                return False

        url, assets = pond_backend.list_project_assets_via_pond(
            FakeScrollAssetsClient(),
            kind="video",
            desired_project="https://flow.google.com/project/p1",
            limit=10,
        )
        self.assertEqual(url, "https://flow.google.com/project/p1")
        self.assertEqual([a["text"] for a in assets], ["clip_01", "clip_02", "clip_03", "clip_04"])
        self.assertEqual([a["index"] for a in assets], [0, 1, 2, 3])

    def test_zero_machine_binding_and_cross_platform_portability(self) -> None:
        import os

        skill_root = Path(__file__).resolve().parents[1]
        forbidden_markers = ("d:\\", "d:/", "c:\\users\\", "c:/users/", "appdata\\", "appdata/", "roaming\\", "31185")
        scanned: list[Path] = [skill_root / "SKILL.md", *(skill_root / "scripts").glob("*.py")]
        for file_path in scanned:
            content = file_path.read_text(encoding="utf-8").lower()
            for marker in forbidden_markers:
                self.assertNotIn(
                    marker,
                    content,
                    f"Machine-bound marker {marker!r} leaked into distributable file {file_path}",
                )

        # Verify default home & pond home do not depend on machine-specific paths
        old_flow_home = os.environ.pop("FLOW_HOME", None)
        old_pond_home = os.environ.pop("POND_HOME", None)
        try:
            cfg = flow_cli.load_config(require_chrome=False)
            self.assertEqual(cfg.home_dir, Path.home() / ".google-flow")
            cands = pond_backend.resolve_pond_home_candidates()
            self.assertEqual(cands, [Path.home() / ".pond"])
        finally:
            if old_flow_home is not None:
                os.environ["FLOW_HOME"] = old_flow_home
            if old_pond_home is not None:
                os.environ["POND_HOME"] = old_pond_home

        # Verify macOS and Linux user-data-dir resolution without mutating global os.name
        old_xdg = os.environ.get("XDG_CONFIG_HOME")
        try:
            self.assertEqual(
                flow_cli.get_daily_chrome_user_data_dir(os_name="posix", platform_name="darwin"),
                Path.home() / "Library" / "Application Support" / "Google" / "Chrome",
            )
            os.environ["XDG_CONFIG_HOME"] = "/tmp/xdg-cfg"
            self.assertEqual(
                flow_cli.get_daily_chrome_user_data_dir(os_name="posix", platform_name="linux"),
                Path("/tmp/xdg-cfg") / "google-chrome",
            )
            mac_cands = flow_cli._chrome_candidates_for_os(os_name="posix", platform_name="darwin")
            self.assertTrue(any("Google Chrome.app" in str(p).replace("\\", "/") for p in mac_cands))
        finally:
            if old_xdg is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_nano_banana_3_model_first_native_res_14_aspects_and_capability_guards(self) -> None:
        import json as _json
        import re as _re

        class FakeFlowOverlayClient:
            def __init__(self, initial_model: str) -> None:
                self.model = initial_model
                self.mode = "Image"
                self.res = "1k"
                self.thinking = "Low"
                self.aspect = "16:9"
                self.count = "x1"
                self.dropdown_open = None
                self.events: list[str] = []
                self.escaped = 0

            def _radios_for_model(self) -> list[dict]:
                radios = [
                    {"text": "image Image", "checked": self.mode == "Image"},
                    {"text": "videocam Video", "checked": self.mode == "Video"},
                ]
                if self.model == "Nano Banana 3":
                    radios += [
                        {"text": "1k", "checked": self.res == "1k"},
                        {"text": "2k", "checked": self.res == "2k"},
                        {"text": "Low", "checked": self.thinking == "Low"},
                        {"text": "Medium", "checked": self.thinking == "Medium"},
                        {"text": "High", "checked": self.thinking == "High"},
                    ]
                radios += [
                    {"text": f"x{n}", "checked": self.count == f"x{n}"} for n in (1, 2, 3, 4)
                ]
                return radios

            def wait_for(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def click(self, target: str, timeout_ms: int = 15_000) -> None:
                self.events.append(f"pond_click:{target}")

            def call_cmd(self, method: str, params=None, timeout_ms: int = 30_000):
                if method == "press" and (params or {}).get("key") == "Escape":
                    self.escaped += 1
                    self.dropdown_open = None
                return {"ok": True}

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                if "hasLengthSlider:" in expr:
                    radios = self._radios_for_model()
                    return {
                        "open": True,
                        "panelText": f"🍌 {self.model}\nGenerating will use 0 credits",
                        "checkedRadios": [r["text"] for r in radios if r["checked"]],
                        "allRadios": radios,
                        "aspectDropdown": f"{self.aspect} arrow_drop_down",
                        "modelText": f"🍌 {self.model} arrow_drop_down",
                        "hasLengthSlider": False,
                        "sliderVal": None,
                        "sliderMin": None,
                        "sliderMax": None,
                    }
                if "Select model family" in expr and "btn.click()" in expr:
                    self.dropdown_open = "model"
                    self.events.append("open_model_menu")
                    return True
                if "mat-option" in expr and "map((el, idx)" in expr:
                    return [
                        {"index": 0, "text": "🍌 Nano Banana 3", "disabled": False},
                        {"index": 1, "text": "🍌 Nano Banana 4 Fast", "disabled": False},
                    ]
                if "mat-option" in expr and "hit.click()" in expr:
                    m_raw = _re.search(r"const wantRaw = (\".*?\");", expr)
                    if m_raw:
                        raw_txt = _json.loads(m_raw.group(1))
                        self.model = pond_backend._normalize_model_name(raw_txt)
                    self.dropdown_open = None
                    self.events.append(f"select_model:{self.model}")
                    return True
                if "startsWith('Aspect ratio:')" in expr and "dd.click()" in expr:
                    self.dropdown_open = "aspect"
                    self.events.append("open_aspect_menu")
                    return True
                if 'role="menuitemradio"' in expr and "map((el, idx)" in expr:
                    return [
                        {"index": 0, "text": "21:9 Cinematic", "disabled": False},
                        {"index": 1, "text": "16:9 Widescreen", "disabled": False},
                        {"index": 2, "text": "4:5 Social", "disabled": False},
                        {"index": 3, "text": "1:1 Profile", "disabled": False},
                    ]
                if 'role="menuitemradio"' in expr and "hit.click()" in expr:
                    m_txt = _re.search(r"const wantText = (\".*?\");", expr)
                    if m_txt:
                        self.aspect = _json.loads(m_txt.group(1)).split()[0]
                    self.dropdown_open = None
                    self.events.append(f"select_aspect:{self.aspect}")
                    return True
                if "const radios = Array.from(ov.querySelectorAll('button[role=\"radio\"]'))" in expr:
                    m = _re.search(r"const want = (\".*?\");", expr)
                    want = _json.loads(m.group(1)).lower()
                    radios = self._radios_for_model()
                    hit = next((r for r in radios if r["text"].lower() == want or want in r["text"].lower()), None)
                    if not hit:
                        return {"found": False, "clicked": False, "alreadyChecked": False}
                    if want in ("1k", "2k"):
                        self.res = want
                    elif want in ("low", "medium", "high"):
                        self.thinking = want.capitalize()
                    elif want.startswith("x"):
                        self.count = want
                    self.events.append(f"radio:{want}")
                    return {"found": True, "clicked": True, "disabled": False, "alreadyChecked": False}
                if "cdk-overlay-container')?.innerText" in expr:
                    return f"🍌 {self.model}\nGenerating will use 0 credits"
                return False

        # Case 1: Starting on a model without 1k/2k or thinking -> switch to Nano Banana 3 FIRST, then 2k + 21:9 + High + x2
        c1 = FakeFlowOverlayClient(initial_model="Nano Banana 4 Fast")
        meta = pond_backend._configure_image_settings_via_pond(
            c1,
            trigger_text="🍌 Nano Banana 4 Fast\ncrop_16_9\nx1",
            aspect="21:9",
            aspect_icon="",
            count=2,
            model_label="Nano Banana 3",
            thinking_label="High",
            quality="2k",
            max_credits=0,
        )
        self.assertEqual(meta["resolvedModel"], "Nano Banana 3")
        self.assertEqual(meta["nativeGenerationResolution"], "2k")
        self.assertEqual(meta["quotedCredits"], 0)
        self.assertEqual(c1.aspect, "21:9")
        self.assertEqual(c1.thinking, "High")
        self.assertEqual(c1.count, "x2")
        self.assertLess(c1.events.index("select_model:Nano Banana 3"), c1.events.index("radio:2k"))
        self.assertLess(c1.events.index("select_model:Nano Banana 3"), c1.events.index("select_aspect:21:9"))
        self.assertLess(c1.events.index("select_model:Nano Banana 3"), c1.events.index("radio:high"))
        self.assertGreaterEqual(c1.escaped, 1)

        # Case 2: Nano Banana 3 trigger already matches 16:9 x1, requesting --quality 1k MUST still open settings!
        c2 = FakeFlowOverlayClient(initial_model="Nano Banana 3")
        c2.res = "2k"
        meta2 = pond_backend._configure_image_settings_via_pond(
            c2,
            trigger_text="🍌 Nano Banana 3\ncrop_16_9\nx1",
            aspect="16:9",
            aspect_icon="crop_16_9",
            count=1,
            model_label="Nano Banana 3",
            thinking_label=None,
            quality="1k",
            max_credits=None,
        )
        self.assertEqual(meta2["nativeGenerationResolution"], "1k")
        self.assertEqual(c2.res, "1k")

        # Case 3: Requesting --thinking High on a model without thinking radios MUST fail fast with THINKING_UNSUPPORTED
        c3 = FakeFlowOverlayClient(initial_model="Nano Banana 3")
        with self.assertRaises(RuntimeError) as ctx_th:
            pond_backend._configure_image_settings_via_pond(
                c3,
                trigger_text="🍌 Nano Banana 3\ncrop_16_9\nx1",
                aspect="16:9",
                aspect_icon="crop_16_9",
                count=1,
                model_label="Nano Banana 4 Fast",
                thinking_label="High",
                quality="1k",
                max_credits=None,
            )
        self.assertIn("THINKING_UNSUPPORTED", str(ctx_th.exception))
        self.assertGreaterEqual(c3.escaped, 1)

        # Case 4: Unknown model fails fast with MODEL_NOT_FOUND + live available options
        c4 = FakeFlowOverlayClient(initial_model="Nano Banana 3")
        with self.assertRaises(RuntimeError) as ctx_nf:
            pond_backend._select_model_in_overlay(c4, "Nano Banana 99", "🍌 Nano Banana 3 arrow_drop_down")
        self.assertIn("MODEL_NOT_FOUND", str(ctx_nf.exception))
        self.assertIn("Nano Banana 3", str(ctx_nf.exception))

    def test_video_model_without_resolution_radios_skips_default_and_rejects_explicit(self) -> None:
        class FakeVideoOverlayClient:
            def __init__(self, model: str) -> None:
                self.model = model
                self.escaped = 0

            def _radios(self) -> list[dict]:
                return [
                    {"text": "image Image", "checked": False},
                    {"text": "videocam Video", "checked": True},
                    {"text": "crop_free Frames", "checked": False},
                    {"text": "chrome_extension Ingredients", "checked": True},
                    {"text": "crop_16_9 16:9", "checked": True},
                    {"text": "crop_9_16 9:16", "checked": False},
                    {"text": "x1", "checked": True},
                ]

            def wait_for(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def click(self, target: str, timeout_ms: int = 15_000) -> None:
                return

            def call_cmd(self, method: str, params=None, timeout_ms: int = 30_000):
                if method == "press" and (params or {}).get("key") == "Escape":
                    self.escaped += 1
                return {"ok": True}

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                if "hasLengthSlider:" in expr:
                    radios = self._radios()
                    return {
                        "open": True,
                        "panelText": f"{self.model}\nGenerating will use 10 credits",
                        "checkedRadios": [r["text"] for r in radios if r["checked"]],
                        "allRadios": radios,
                        "aspectDropdown": None,
                        "modelText": f"{self.model} arrow_drop_down",
                        "hasLengthSlider": False,
                        "sliderVal": None,
                        "sliderMin": None,
                        "sliderMax": None,
                    }
                if "cdk-overlay-container')?.innerText" in expr:
                    return f"{self.model}\nGenerating will use 10 credits"
                return False

        # Future video model with no resolution radios: default skips cleanly; explicit --resolution fails fast
        c_vid = FakeVideoOverlayClient("Omni 2.0 Preview")
        res = pond_backend._configure_video_settings_via_pond(
            c_vid,
            use_frames_mode=False,
            aspect="16:9",
            resolution="720p",
            resolution_explicit=False,
            count=1,
            model_label="Omni 2.0 Preview",
            duration_s=None,
            max_credits=10,
        )
        self.assertEqual(res["resolvedResolution"], "model-default")
        self.assertEqual(res["quotedCredits"], 10)

        with self.assertRaises(RuntimeError) as ctx_res:
            pond_backend._configure_video_settings_via_pond(
                c_vid,
                use_frames_mode=False,
                aspect="16:9",
                resolution="360p",
                resolution_explicit=True,
                count=1,
                model_label="Omni 2.0 Preview",
                duration_s=None,
                max_credits=None,
            )
        self.assertIn("RESOLUTION_UNSUPPORTED", str(ctx_res.exception))

    def test_url_slot_normalization_session_isolation_and_non_api_403_filter(self) -> None:
        # /u/0/ canonical matching
        self.assertTrue(
            pond_backend._flow_urls_match_project(
                "https://flow.google.com/project/06c00858",
                "https://flow.google.com/u/0/project/06c00858",
            )
        )
        self.assertFalse(
            pond_backend._flow_urls_match_project(
                "https://flow.google.com/u/1/project/06c00858",
                "https://flow.google.com/project/06c00858",
            )
        )
        self.assertTrue(
            pond_backend._flow_urls_match_home(
                "https://flow.google.com/project/06c00858",
                "https://flow.google.com/u/0/",
            )
        )
        self.assertFalse(
            pond_backend._flow_urls_match_home(
                "https://flow.google.com/project/06c00858",
                "https://flow.google.com/u/1/",
            )
        )

        # Project subroutes (/tools, /trash, /edit/...) MUST NOT false-hit warm project grid!
        self.assertFalse(pond_backend._is_flow_project_subroute("https://flow.google.com/u/1/project/abc"))
        self.assertFalse(pond_backend._is_flow_project_subroute("https://flow.google.com/u/1/project/abc/"))
        self.assertTrue(pond_backend._is_flow_project_subroute("https://flow.google.com/u/1/project/abc/tools"))
        self.assertTrue(pond_backend._is_flow_project_subroute("https://flow.google.com/u/1/project/abc/trash"))
        self.assertTrue(pond_backend._is_flow_project_subroute("https://flow.google.com/u/1/project/abc/edit/xyz"))

        # Multi-session tab isolation
        multi_tabs = {
            "tabs": [
                {"session": "default", "url": "https://example.com"},
                {"session": "pond-flow", "url": "https://flow.google.com/project/real"},
            ]
        }
        self.assertEqual(pond_backend._find_session_tab_url(multi_tabs), "https://flow.google.com/project/real")
        self.assertEqual(
            pond_backend._find_session_tab_url({"tabs": [{"session": "other", "url": "https://flow.google.com/"}]}),
            "",
        )

        # Non-API 403s (expired thumbnails / static assets) MUST NOT abort generation
        self.assertIsNone(
            pond_backend.classify_network_failure(
                [
                    {"status": 403, "url": "https://flow.google.com/asb/OLD_THUMB=s1600-rw", "body": "Forbidden"},
                    {"status": 403, "url": "https://lh3.googleusercontent.com/avatar.png", "body": ""},
                ]
            )
        )
        self.assertEqual(
            pond_backend.classify_network_failure(
                [{"status": 403, "url": "https://flow.google.com/_/AiSandboxAngularFrontend/data/batchexecute", "body": ""}]
            )[0],
            "FLOW_FORBIDDEN",
        )

        # Model name normalization strips emoji + badge
        self.assertEqual(pond_backend._normalize_model_name("🍌 Nano Banana 3 arrow_drop_down"), "Nano Banana 3")
        self.assertEqual(pond_backend._normalize_model_name("Omni 1.2 Flash Beta"), "Omni 1.2 Flash")

    def test_download_quality_disabled_fails_fast_and_cli_defaults_use_nb3(self) -> None:
        import time as _time

        class FakeMenuClient:
            def __init__(self, payload: dict) -> None:
                self.payload = payload
                self.calls = 0

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                self.calls += 1
                return self.payload

        # Disabled 4K item MUST return on the very first check (no 2.5s timeout stall)
        c_dis = FakeMenuClient(
            {
                "picked": None,
                "disabledMatch": "4K Upscaled",
                "qualityItems": [
                    {"text": "2K Original size (2K)", "disabled": False},
                    {"text": "4K Upscaled", "disabled": True},
                ],
            }
        )
        t0 = _time.monotonic()
        res = pond_backend._pick_quality_menu_item_detailed(c_dis, ["4K"], allow_original_fallback=False, timeout_s=2.5)
        self.assertIsNone(res["picked"])
        self.assertEqual(res["disabledMatch"], "4K Upscaled")
        self.assertEqual(c_dis.calls, 1)
        self.assertLess(_time.monotonic() - t0, 0.5)

        # CLI defaults: Nano Banana 3 + native 2k + all 14 aspect ratios + Omni 1.2 Flash + non-explicit resolution
        parser = flow_cli.build_parser()
        g = parser.parse_args(["generate", "--prompt", "cube", "--aspect", "21:9", "--out", "cube"])
        self.assertEqual(flow_cli.resolve_model_label(g.model), "Nano Banana 3")
        self.assertEqual(g.quality, "2k")
        self.assertEqual(g.aspect, "21:9")
        self.assertEqual(len(flow_cli.ASPECT_CHOICES), 14)

        v = parser.parse_args(["generate-video", "--prompt", "wave", "--out", "clip.mp4"])
        self.assertEqual(flow_cli.resolve_video_model_label(v.model), "Omni 1.2 Flash")
        self.assertIsNone(v.resolution)

        # Extension-less image output path gets .jpg suffix cleanly (no FileNotFoundError on stat)
        with tempfile.TemporaryDirectory() as tmp:
            p = flow_cli.resolve_output_path(str(Path(tmp) / "no_ext"), 1, 1, "flow.jpg")
            self.assertEqual(p.suffix, ".jpg")
            src_webp = Path(tmp) / "src.webp"
            dst_webp = Path(tmp) / "out.webp"
            Image.new("RGB", (32, 32), (10, 20, 30)).save(src_webp, format="WEBP")
            w, h = flow_cli.save_image_to_target(src_webp, dst_webp)
            self.assertEqual((w, h), (32, 32))
            self.assertTrue(dst_webp.is_file())

    def test_list_project_assets_preserves_duplicate_titles_and_guards_non_project(self) -> None:
        class FakeDupAssetsClient:
            def __init__(self, url: str) -> None:
                self.url = url

            def call_cmd(self, method: str, params=None, timeout_ms: int = 30_000):
                if method == "tabs_list":
                    return {"tabs": [{"session": "pond-flow", "url": self.url}]}
                return {"ok": True}

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                if "location.href" in expr:
                    return self.url
                if "Search assets" in expr and "Boolean(" in expr:
                    return True
                if "button.asset-item')).map" in expr:
                    return [
                        {"index": 0, "text": "Moonlight loop", "disabled": False, "mediaSrc": "https://flow.google.com/asb/CLIP_1=s400"},
                        {"index": 1, "text": "Moonlight loop", "disabled": False, "mediaSrc": "https://flow.google.com/asb/CLIP_2=s400"},
                    ]
                return False

        _, assets = pond_backend.list_project_assets_via_pond(
            FakeDupAssetsClient("https://flow.google.com/project/p1"),
            kind="video",
            desired_project="https://flow.google.com/project/p1",
        )
        self.assertEqual(len(assets), 2)
        self.assertEqual([a["index"] for a in assets], [0, 1])

        with self.assertRaises(RuntimeError) as ctx_auth:
            pond_backend.list_project_assets_via_pond(FakeDupAssetsClient("https://accounts.google.com/signin"))
        self.assertIn("AUTH_REQUIRED", str(ctx_auth.exception))

        with self.assertRaises(RuntimeError) as ctx_home:
            pond_backend.list_project_assets_via_pond(FakeDupAssetsClient("https://flow.google.com/"))
        self.assertIn("不在 Flow 项目内", str(ctx_home.exception))

    def test_pond_http_client_refuses_slow_post_double_submit_and_honors_connection_close(self) -> None:
        import http.server
        import json as _json
        import threading
        import time as _time

        state = {"hits": 0, "mode": "close_after_ok"}

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length)
                state["hits"] += 1
                if state["mode"] == "slow_drop":
                    _time.sleep(0.55)
                    self.close_connection = True
                    return
                raw = _json.dumps({"ok": True, "result": {"value": state["hits"]}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if state["mode"] == "close_after_ok":
                    self.send_header("Connection", "close")
                    self.close_connection = True
                else:
                    self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(raw)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with pond_backend.PondHttpClient(port=srv.server_port, token="tok") as client:
                # 1. Connection: close -> proactively drops socket right away
                self.assertEqual(client.eval_expr("1"), 1)
                self.assertIsNone(client._conn)

                # 2. Establish a reused keep-alive connection, then simulate slow mid-execution drop (>0.5s)
                state["mode"] = "keep_alive"
                self.assertEqual(client.eval_expr("2"), 2)
                self.assertIsNotNone(client._conn)

                state["mode"] = "slow_drop"
                hits_before = state["hits"]
                with self.assertRaises(RuntimeError):
                    client.call_cmd("press", {"session": "pond-flow", "key": "Enter"})
                # MUST NOT double-submit!
                self.assertEqual(state["hits"], hits_before + 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_transparent_guard_alpha_inspection_8k_and_edit_image_cli_parser(self) -> None:
        # Reject .jpg when --transparent is enabled
        with self.assertRaises(RuntimeError) as ctx:
            flow_cli.validate_transparent_output_arg("cat.jpg", True)
        self.assertIn("TRANSPARENT_REQUIRES_ALPHA_FORMAT", str(ctx.exception))
        flow_cli.validate_transparent_output_arg("cat.png", True)
        flow_cli.validate_transparent_output_arg("cat.webp", True)
        flow_cli.validate_transparent_output_arg("out_dir/", True)

        # Prompt cue helper avoids duplication
        p1 = flow_cli.prepare_transparent_prompt("White ceramic cat", True)
        self.assertIn("transparent background", p1.lower())
        p2 = flow_cli.prepare_transparent_prompt("Cat on transparent background", True)
        self.assertEqual(p2, "Cat on transparent background")
        self.assertEqual(flow_cli.prepare_transparent_prompt("Cat", False), "Cat")

        # Real RGBA alpha ratio inspection
        with tempfile.TemporaryDirectory() as tmp:
            rgba_path = Path(tmp) / "alpha.png"
            im = Image.new("RGBA", (20, 10), (0, 0, 0, 0))
            for x in range(10):
                for y in range(10):
                    im.putpixel((x, y), (255, 100, 50, 255))
            im.save(rgba_path, format="PNG")
            info = flow_cli.inspect_saved_image_alpha(rgba_path)
            self.assertTrue(info["hasAlpha"])
            self.assertEqual(info["mode"], "RGBA")
            self.assertAlmostEqual(info["transparentPixelRatio"], 0.5, places=3)

            jpg_path = Path(tmp) / "opaque.jpg"
            Image.new("RGB", (10, 10), (20, 30, 40)).save(jpg_path, format="JPEG")
            info2 = flow_cli.inspect_saved_image_alpha(jpg_path)
            self.assertFalse(info2["hasAlpha"])
            self.assertEqual(info2["transparentPixelRatio"], 0.0)

        # Parser supports --transparent, --project-ref, --quality 8k, and edit-image subcommand
        parser = flow_cli.build_parser()
        g = parser.parse_args(
            [
                "generate",
                "--prompt",
                "icon",
                "--transparent",
                "--project-ref",
                "image:0",
                "--quality",
                "8k",
                "--out",
                "icon.png",
            ]
        )
        self.assertTrue(g.transparent)
        self.assertEqual(g.project_ref, ["image:0"])
        self.assertEqual(g.quality, "8k")

        e = parser.parse_args(
            [
                "edit-image",
                "--asset",
                "latest",
                "--select",
                "Cat figurine",
                "--prompt",
                "Add red scarf",
                "--aspect",
                "original",
                "--quality",
                "4k",
                "--transparent",
                "--out",
                "edited.png",
            ]
        )
        self.assertEqual(e.command, "edit-image")
        self.assertEqual(e.asset, "latest")
        self.assertEqual(e.select, "Cat figurine")
        self.assertEqual(e.aspect, "original")
        self.assertEqual(e.quality, "4k")
        self.assertTrue(e.transparent)

    def test_chunked_blob_reader_streams_large_8k_payload_losslessly_and_cleans_up(self) -> None:
        import base64 as _b64
        import hashlib as _hashlib
        import re as _re

        # 15 MB synthetic payload (> 12 MB threshold) streamed in 6 MB + 6 MB + 3 MB chunks
        payload = (b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4096) * 15
        payload = payload[: 15_000_000]
        expected_sha = _hashlib.sha256(payload).hexdigest()

        class FakeChunkClient:
            def __init__(self) -> None:
                self.slices: list[tuple[int, int]] = []
                self.cleaned = False

            def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                if "window.__pondCapture?.anchors" in expr:
                    return {
                        "ready": True,
                        "href": "blob:https://flow.google.com/big-8k",
                        "filename": "cat_8K.png",
                        "mimeType": "image/png",
                        "size": len(payload),
                    }
                if "blob.slice(" in expr:
                    m = _re.search(r"blob\.slice\((\d+),\s*(\d+)\)", expr)
                    s, e = int(m.group(1)), int(m.group(2))
                    self.slices.append((s, e))
                    return _b64.b64encode(payload[s:e]).decode("ascii")
                if "__pondBlobMap?.delete(" in expr:
                    self.cleaned = True
                    return None
                return None

        fc = FakeChunkClient()
        raw, fname, mime = pond_backend._read_captured_blob_via_pond(
            fc, timeout_ms=30_000, chunk_size_bytes=6_000_000
        )
        self.assertEqual(fname, "cat_8K.png")
        self.assertEqual(mime, "image/png")
        self.assertEqual(len(raw), len(payload))
        self.assertEqual(_hashlib.sha256(raw).hexdigest(), expected_sha)
        self.assertEqual(fc.slices, [(0, 6_000_000), (6_000_000, 12_000_000), (12_000_000, 15_000_000)])
        self.assertTrue(fc.cleaned)

    def test_edit_history_step_diff_and_unsupported_country_and_wait_timeout(self) -> None:
        orig_src = "https://flow.google.com/asb/ORIG_CAT=s512-rw?authuser=1"
        new_src = "https://flow.google.com/asb/SCARF_CAT=s512-rw?authuser=1"
        before = [{"i": 0, "src": orig_src, "w": 512, "text": "image cat", "hasErr": False}]

        # While editing at 30%, Flow reuses original src as placeholder -> MUST return None!
        in_progress = [
            before[0],
            {"i": 1, "src": orig_src, "w": 512, "text": "image 30% Add red scarf", "hasErr": False},
        ]
        self.assertIsNone(pond_backend._diff_new_edit_history_step(before, in_progress))

        # Even if src changes while still showing 90% or error -> MUST return None!
        still_pct = [
            before[0],
            {"i": 1, "src": new_src, "w": 512, "text": "image 90% Add red scarf", "hasErr": False},
        ]
        self.assertIsNone(pond_backend._diff_new_edit_history_step(before, still_pct))

        errored = [
            before[0],
            {"i": 1, "src": new_src, "w": 512, "text": "Failed", "hasErr": True},
        ]
        self.assertIsNone(pond_backend._diff_new_edit_history_step(before, errored))

        # Completed step with new /asb/ base URL -> matched!
        done = [
            before[0],
            {"i": 1, "src": new_src, "w": 512, "text": "image keyboard_return Add red scarf", "hasErr": False},
        ]
        hit = pond_backend._diff_new_edit_history_step(before, done)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["src"], new_src)

        # Region-blocked account state classification
        st_geo = flow_cli.classify_page_state(
            "https://flow.google.com/u/2/unsupported-country",
            "Flow 尚未在您所在的国家/地区推出。",
        )
        self.assertFalse(st_geo["authenticated"])
        self.assertEqual(st_geo["state"], "unsupported_country")

        # _navigate_flow_and_wait handles Pond's 'waiting for visible' timeout gracefully
        class TimeoutNavClient:
            def call_cmd(self, method: str, params=None, timeout_ms: int = 30_000):
                raise RuntimeError("Timed out after 15000ms waiting for visible button[aria-label=\"Settings trigger\"]")

        self.assertEqual(pond_backend._navigate_flow_and_wait(TimeoutNavClient(), "https://flow.google.com/u/2/"), {})

    def test_weird_user_inputs_ssrf_bounds_corrupt_refs_and_weird_paths(self) -> None:
        # 1. URL / SSRF validation blocks non-Flow origins and wrong path segments
        for bad_url in (
            "",
            "http://flow.google.com/project/abc",
            "https://evil.com/project/abc",
            "https://flow.google.com.evil.com/project/abc",
            "file:///C:/Windows/win.ini",
            "javascript:alert(1)",
        ):
            with self.assertRaises(RuntimeError) as ctx:
                flow_cli.validate_flow_url(bad_url, flag_name="--project-url", require_segment="/project/")
            self.assertIn("INVALID_FLOW_URL", str(ctx.exception))

        with self.assertRaises(RuntimeError):
            flow_cli.validate_flow_url("https://flow.google.com/project/abc", flag_name="--edit-url", require_segment="/edit/")
        self.assertEqual(
            flow_cli.validate_flow_url("https://flow.google.com/u/1/project/abc/edit/def", flag_name="--edit-url", require_segment="/edit/"),
            "https://flow.google.com/u/1/project/abc/edit/def",
        )

        # 2. Numeric bounds fail fast before touching Chrome
        for kwargs in (
            {"timeout": 0},
            {"timeout": -10},
            {"timeout": 4},
            {"max_credits": -1},
            {"duration": 0},
            {"duration": 61},
            {"limit": 0},
            {"limit": 5000},
            {"out_arg": "   "},
        ):
            with self.assertRaises(RuntimeError):
                flow_cli.validate_positive_bounds(**kwargs)
        flow_cli.validate_positive_bounds(timeout=5, max_credits=0, duration=15, limit=120, out_arg="ok.png")

        # 3. Disguised HTML/JSON error payload renamed to .png is rejected upfront by validate_ref_paths
        with tempfile.TemporaryDirectory() as tmp:
            fake_png = Path(tmp) / "disguised.png"
            fake_png.write_bytes(b"<!DOCTYPE html><html><body>403 Forbidden</body></html>")
            with self.assertRaises(RuntimeError) as ctx_ref:
                pond_backend.validate_ref_paths([str(fake_png)])
            self.assertIn("INVALID_REF_FILE", str(ctx_ref.exception))

            fake_json_mp4 = Path(tmp) / "error.mp4"
            fake_json_mp4.write_bytes(b'{"error": "rate limited"}')
            with self.assertRaises(RuntimeError) as ctx_vid:
                pond_backend.validate_ref_paths([str(fake_json_mp4)], allow_video=True)
            self.assertIn("INVALID_REF_FILE", str(ctx_vid.exception))

            # 4. Weird Chinese + spaces + parens + multi-dot + directory + count=4 output paths
            weird_dir = Path(tmp) / "中文 输出 (测试 v2.0)"
            out_dir_path = flow_cli.resolve_output_path(str(weird_dir) + "\\", 4, 3, "hero.v1.png", default_ext=".png")
            self.assertEqual(out_dir_path, weird_dir / "hero.v1_3.png")
            self.assertTrue(weird_dir.is_dir())

            no_ext = flow_cli.resolve_output_path(str(weird_dir / "无后缀 图片 (1)"), 1, 1, "raw.png", default_ext=".png")
            self.assertEqual(no_ext.suffix, ".png")

            # 5. Fast DOM click on detail-add-to-prompt-btn avoids slow Pond click
            class FastDomClient:
                def __init__(self) -> None:
                    self.pond_clicks = 0

                def eval_expr(self, expr: str, main_world: bool = False, timeout_ms: int = 20_000):
                    return "clicked"

                def click(self, target: str, timeout_ms: int = 15_000) -> None:
                    self.pond_clicks += 1

            fc = FastDomClient()
            self.assertTrue(pond_backend._click_detail_add_to_prompt_if_visible(fc))
            self.assertEqual(fc.pond_clicks, 0)

    def test_edit_image_local_flag_list_objects_and_oversized_auto_staging(self) -> None:
        parser = flow_cli.build_parser()
        # --list-objects allows omitting --prompt and --out
        lo = parser.parse_args(["edit-image", "--image", "photo.png", "--list-objects", "--json"])
        self.assertEqual(lo.image, "photo.png")
        self.assertTrue(lo.list_objects)
        self.assertIsNone(lo.prompt)
        self.assertIsNone(lo.out)

        # Oversized (>3.5 MB) opaque PNG auto-stages as high-quality JPG <= 3.5 MB; RGBA PNG stays RGBA PNG!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            stage_dir = tmp_dir / "stage"
            stage_dir.mkdir()

            # Build >3.5 MB incompressible opaque PNG via deterministic pseudo-noise
            import os as _os
            big_rgb = Image.frombytes("RGB", (1400, 1000), _os.urandom(1400 * 1000 * 3))
            rgb_path = tmp_dir / "big_opaque.png"
            big_rgb.save(rgb_path, format="PNG", compress_level=1)
            self.assertGreater(rgb_path.stat().st_size, pond_backend.FLOW_SAFE_IMAGE_UPLOAD_MAX_BYTES)
            staged_rgb = pond_backend._stage_ref_file(rgb_path, stage_dir, "ref_11223344_big_opaque.png")
            self.assertEqual(staged_rgb.suffix.lower(), ".jpg")
            self.assertLessEqual(staged_rgb.stat().st_size, pond_backend.FLOW_SAFE_IMAGE_UPLOAD_MAX_BYTES)
            self.assertTrue(staged_rgb.name.startswith("ref_11223344_"))

            # Build >3.5 MB genuinely transparent RGBA PNG -> MUST preserve RGBA PNG <= 3.5 MB!
            raw_rgba = bytearray(_os.urandom(1200 * 900 * 4))
            # Make top half transparent (alpha=0)
            for i in range(3, 1200 * 450 * 4, 4):
                raw_rgba[i] = 0
            big_rgba = Image.frombytes("RGBA", (1200, 900), bytes(raw_rgba))
            rgba_path = tmp_dir / "big_alpha.png"
            big_rgba.save(rgba_path, format="PNG", compress_level=1)
            self.assertGreater(rgba_path.stat().st_size, pond_backend.FLOW_SAFE_IMAGE_UPLOAD_MAX_BYTES)
            staged_rgba = pond_backend._stage_ref_file(rgba_path, stage_dir, "ref_55667788_big_alpha.png")
            self.assertEqual(staged_rgba.suffix.lower(), ".png")
            self.assertLessEqual(staged_rgba.stat().st_size, pond_backend.FLOW_SAFE_IMAGE_UPLOAD_MAX_BYTES)
            with Image.open(staged_rgba) as chk:
                self.assertEqual(chk.mode, "RGBA")
                self.assertEqual(chk.getchannel("A").getextrema()[0], 0)

    def test_multi_account_default_slot_persistence_and_precedence(self) -> None:
        import os
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            state_file = tmp_dir / "state.json"

            # Fresh state -> browser default (None)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("FLOW_AUTHUSER", None)
                self.assertIsNone(flow_cli.resolve_authuser(None, state_file=state_file))

                # Persist slot 1 -> picked up automatically when --authuser and env are absent
                flow_cli.save_default_authuser(state_file, 1)
                self.assertEqual(flow_cli.load_saved_authuser(state_file), 1)
                self.assertEqual(flow_cli.resolve_authuser(None, state_file=state_file), 1)

                # Explicit --authuser beats saved default
                self.assertEqual(flow_cli.resolve_authuser(2, state_file=state_file), 2)
                self.assertEqual(flow_cli.resolve_authuser(0, state_file=state_file), 0)

            # FLOW_AUTHUSER env beats saved default, explicit --authuser still beats env
            with mock.patch.dict(os.environ, {"FLOW_AUTHUSER": "3"}, clear=False):
                self.assertEqual(flow_cli.resolve_authuser(None, state_file=state_file), 3)
                self.assertEqual(flow_cli.resolve_authuser(0, state_file=state_file), 0)

            # CLI account set / show / reset round-trip
            with mock.patch.dict(os.environ, {"FLOW_HOME": str(tmp_dir)}, clear=False):
                os.environ.pop("FLOW_AUTHUSER", None)
                self.assertEqual(flow_cli.main(["account", "set", "2", "--json"]), 0)
                self.assertEqual(flow_cli.load_saved_authuser(state_file), 2)
                self.assertEqual(flow_cli.main(["account", "set", "default", "--json"]), 0)
                self.assertIsNone(flow_cli.load_saved_authuser(state_file))
                # Reject negative/invalid slot
                self.assertEqual(flow_cli.main(["account", "set", "--", "-1"]), 1)
                self.assertEqual(flow_cli.main(["account", "set", "abc"]), 1)


if __name__ == "__main__":
    unittest.main()
