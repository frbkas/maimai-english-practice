"""和麦麦一起学英语插件单元测试（仅依赖标准库 unittest；未安装 maibot_sdk 时自动注入 stub）。"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def _install_sdk_stub_if_missing() -> None:
    if "maibot_sdk" in sys.modules:
        return
    try:
        import maibot_sdk  # noqa: F401
        return
    except ImportError:
        pass

    sdk = types.ModuleType("maibot_sdk")
    sdk_types = types.ModuleType("maibot_sdk.types")

    try:
        from pydantic import BaseModel, Field as PydanticField

        class PluginConfigBase(BaseModel):
            pass

        sdk.Field = PydanticField
    except ImportError:
        class PluginConfigBase:
            def __init__(self, **kwargs):
                for key, value in kwargs.items():
                    setattr(self, key, value)

        def field_stub(default=None, default_factory=None, **kwargs):
            return default_factory() if default_factory is not None else default

        sdk.Field = field_stub

    def decorator_stub(*args, **kwargs):
        def wrap(fn):
            return fn
        return wrap

    class MaiBotPlugin:
        def __init__(self):
            self._ctx = None

        @property
        def ctx(self):
            if self._ctx is None:
                raise RuntimeError("插件上下文尚未初始化")
            return self._ctx

        def _set_context(self, ctx):
            self._ctx = ctx

        def normalize_plugin_config(self, config_data):
            return dict(config_data or {}), False

        def get_webui_config_schema(self, **kwargs):
            return {
                "sections": {
                    "plugin": {
                        "fields": {
                            "voice_backend": {},
                            "skip_replyer": {},
                            "voice_with_text": {},
                            "voice_api": {},
                            "voice": {},
                            "speed": {},
                        }
                    }
                }
            }

    class HookMode:
        BLOCKING = "blocking"
        OBSERVE = "observe"

    class HookOrder:
        LATE = "late"

    sdk.PluginConfigBase = PluginConfigBase
    sdk.API = decorator_stub
    sdk.HookHandler = decorator_stub
    sdk.Tool = decorator_stub
    sdk.MaiBotPlugin = MaiBotPlugin
    sdk_types.HookMode = HookMode
    sdk_types.HookOrder = HookOrder

    sys.modules["maibot_sdk"] = sdk
    sys.modules["maibot_sdk.types"] = sdk_types


def _load_plugin_package():
    _install_sdk_stub_if_missing()
    pkg_name = "english_practice_ut_pkg"
    if pkg_name in sys.modules:
        return sys.modules[pkg_name]
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(PLUGIN_DIR)]
    sys.modules[pkg_name] = pkg
    for mod in ("config", "voice_backend", "state", "report", "prompts", "plugin"):
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.{mod}", PLUGIN_DIR / f"{mod}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"{pkg_name}.{mod}"] = module
        setattr(pkg, mod, module)
        spec.loader.exec_module(module)
    return pkg


PKG = _load_plugin_package()


def _make_plugin(tmp_dir: Path, **settings):
    plugin = PKG.plugin.EnglishPracticePlugin()
    defaults = {
        "enabled": True,
        "skip_replyer": False,
        "voice_backend": "auto",
        "voice_api": "",
        "voice_api_kind": "auto",
        "voice_api_args": "",
        "voice": "follow",
        "speed": 1.0,
        "voice_with_text": True,
        "correct_first": True,
    }
    defaults.update(settings)
    plugin._plugin_config_instance = types.SimpleNamespace(plugin=types.SimpleNamespace(**defaults))
    ctx = types.SimpleNamespace(
        plugin_id="frbkas.english-practice",
        paths=types.SimpleNamespace(data_dir=tmp_dir),
        send=types.SimpleNamespace(
            text=AsyncMock(return_value={"sent": True}),
            custom=AsyncMock(return_value={"sent": True}),
        ),
        message=types.SimpleNamespace(get_by_time_in_chat=AsyncMock(return_value=[])),
        llm=types.SimpleNamespace(
            generate=AsyncMock(return_value={"success": True, "response": "水平评分: 5.5\n测试报告"}),
        ),
        call_capability=AsyncMock(return_value=[]),
    )
    if hasattr(plugin, "_set_context"):
        plugin._set_context(ctx)
    else:
        plugin.ctx = ctx
    return plugin


class ConfigTests(unittest.TestCase):
    def test_voice_id_pattern(self) -> None:
        pat = PKG.config.VOICE_ID_PATTERN
        self.assertIsNotNone(pat.fullmatch("中文音色 / v1 (demo)"))
        self.assertIsNotNone(pat.fullmatch("voc_demo123456"))
        self.assertIsNone(pat.fullmatch("bad\nvoice"))
        self.assertIsNone(pat.fullmatch("bad\x00voice"))
        self.assertIsNone(pat.fullmatch("a" * 201))

    def test_migrate_config_preserves_existing_backend(self) -> None:
        keep = PKG.config.migrate_config(
            {"plugin": {"config_version": "1.1.0", "voice_reply": False, "voice_backend": "plugin"}}
        )
        self.assertEqual(keep["plugin"]["voice_backend"], "plugin")
        migrated = PKG.config.migrate_config({"plugin": {"config_version": "1.1.0", "voice_reply": False}})
        self.assertEqual(migrated["plugin"]["voice_backend"], "off")


class VoiceBackendTests(unittest.TestCase):
    def test_discover_and_build_spec(self) -> None:
        vb = PKG.voice_backend
        entries = [
            {"full_name": "demo.tts.speak", "plugin_id": "demo.tts", "name": "speak", "description": "语音合成发送"},
            {"full_name": "demo.tts.voices", "plugin_id": "demo.tts", "name": "voices", "description": "音色列表"},
            {"full_name": "frbkas.english-practice.say", "plugin_id": "frbkas.english-practice", "name": "say", "description": "speak"},
        ]
        found = vb.discover_voice_apis(entries, own_plugin_id="frbkas.english-practice")
        self.assertEqual([item["full_name"] for item in found], ["demo.tts.speak"])

        spec_submit = vb.build_voice_api_spec({
            "full_name": "WhiteCloudOL.maimai-tts-plugin.submit_job",
            "plugin_id": "WhiteCloudOL.maimai-tts-plugin",
            "name": "submit_job",
        })
        self.assertEqual(spec_submit.wrap_key, "")
        spec_adv = vb.build_voice_api_spec({
            "full_name": "WhiteCloudOL.maimai-tts-plugin.tts_advanced",
            "plugin_id": "WhiteCloudOL.maimai-tts-plugin",
            "name": "tts_advanced",
        })
        self.assertEqual(spec_adv.kind, "send")
        self.assertEqual(spec_adv.wrap_key, "request")
        self.assertTrue(spec_adv.supports_with_text)

        args = vb.build_api_args(
            spec_adv,
            stream_id="s1",
            text="Hello",
            with_text=False,
            instruct="cheerful",
            voice="v1",
            speed=0.9,
        )
        self.assertEqual(args["request"]["text"], "Hello")
        self.assertEqual(args["request"]["output"], "send")
        self.assertEqual(args["request"]["stream_id"], "s1")
        self.assertFalse(args["request"]["keep_text"])
        self.assertEqual(args["request"]["parameters"]["speed"], 0.9)

        spec_adv_synth = vb.build_voice_api_spec(
            {
                "full_name": "WhiteCloudOL.maimai-tts-plugin.tts_advanced",
                "plugin_id": "WhiteCloudOL.maimai-tts-plugin",
                "name": "tts_advanced",
            },
            kind="synth",
        )
        self.assertEqual(spec_adv_synth.kind, "synth")
        self.assertEqual(spec_adv_synth.fixed_args["delivery_format"], "silk")

        spec_simple = vb.build_voice_api_spec({
            "full_name": "WhiteCloudOL.maimai-tts-plugin.tts_simple",
            "plugin_id": "WhiteCloudOL.maimai-tts-plugin",
            "name": "tts_simple",
        })
        self.assertEqual(spec_simple.kind, "send")
        self.assertEqual(spec_simple.fixed_args["output"], "send")
        self.assertIn("WhiteCloudOL.maimai-tts-plugin.voice_reply", vb.all_known_voice_reply_extensions())
        self.assertIn("WhiteCloudOL.maimai-tts-plugin.probability_tts", vb.all_known_voice_reply_extensions())

    def test_extract_audio_base64_and_normalize(self) -> None:
        vb = PKG.voice_backend
        b64 = base64.b64encode(b"RIFF" + b"\x00" * 60).decode("ascii")
        self.assertEqual(vb.extract_audio_base64({"audio_base64": f"data:audio/wav;base64,{b64}"}), b64)
        self.assertEqual(vb.extract_audio_base64({"audio": "/long/path/" + "a" * 80 + ".wav"}), "")
        self.assertEqual(vb.extract_audio_base64({"audio": "not valid base64 !!! " * 5}), "")

        ok, payload, err = vb.normalize_result_payload({"ok": True, "data": {"sent_voice": True}})
        self.assertTrue(ok)
        self.assertTrue(payload["sent_voice"])
        self.assertEqual(err, "")


class StateTests(unittest.TestCase):
    def test_difficulty_and_stats(self) -> None:
        st = PKG.state
        self.assertEqual(st.clamp_difficulty(12), 10.0)
        self.assertEqual(st.clamp_difficulty(0.2), 1.0)
        self.assertIsNone(st.parse_requested_difficulty(11))
        self.assertEqual(st.difficulty_step(0), st.DIFFICULTY_EARLY_STEP)
        self.assertEqual(st.difficulty_step(5), st.DIFFICULTY_STEP)

        now_ts = time.time()
        today = st.today_local_date()
        stats = st.compute_practice_stats(
            [today],
            [{"ts": now_ts - 3600, "score": 4.0, "turns": 0}, {"ts": now_ts, "score": 5.5, "turns": 1}],
            active=True,
            fallback_score=5.5,
            now_ts=now_ts,
        )
        self.assertEqual(stats["streak_days"], 1)
        self.assertIn("4.0 → 5.5", stats["growth_text"])

    def test_prune_stream_maps_keeps_active_and_recent(self) -> None:
        st = PKG.state
        active = {"active_s": "2026-12-25T00:00:00+00:00"}
        levels = {f"s{i}": {"score": 4.0, "turns": 1} for i in range(5)}
        levels["active_s"] = {"score": 5.0, "turns": 1}
        levels["last_s"] = {"score": 6.0, "turns": 1}
        history = {f"s{i}": [{"ts": 100.0 + i, "score": 4.0, "turns": 1}] for i in range(5)}
        days: dict[str, list[str]] = {}
        reports: dict[str, dict] = {}
        evicted = st.prune_stream_maps(active, "last_s", history, days, reports, levels, history, max_streams=4)
        self.assertEqual(evicted, 3)
        self.assertIn("active_s", levels)
        self.assertIn("last_s", levels)
        self.assertIn("s4", levels)
        self.assertIn("s3", levels)
        self.assertNotIn("s0", levels)

    def test_atomic_write_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "state.json"
            PKG.state.atomic_write_json(path, {"ok": True, "label": "学英语"})
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data, {"ok": True, "label": "学英语"})


class ReportTests(unittest.TestCase):
    def test_parse_report_output_markdown_score(self) -> None:
        score, body = PKG.report.parse_report_output("**水平评分: 6.5**\n表现不错。")
        self.assertEqual(score, 6.5)
        self.assertEqual(body, "表现不错。")
        score2, body2 = PKG.report.parse_report_output("### 评分：7.2 / 10 分\n流畅。")
        self.assertEqual(score2, 7.2)
        self.assertEqual(body2, "流畅。")

    def test_collect_english_messages(self) -> None:
        now_ts = time.time()
        raw = [
            {"processed_plain_text": "I went to the park yesterday.", "timestamp": now_ts - 10, "user_id": "u1"},
            {"processed_plain_text": "OK", "timestamp": now_ts - 5, "user_id": "u1"},
            {"processed_plain_text": "https://example.com/a/b", "timestamp": now_ts - 3, "user_id": "u1"},
            {"processed_plain_text": "你好世界", "timestamp": now_ts - 2, "user_id": "u1"},
            {"processed_plain_text": "Bot reply here.", "timestamp": now_ts - 1, "is_mai": True},
        ]
        collected = PKG.report.collect_english_messages(raw, now_ts - 60, now_ts + 10)
        self.assertEqual(collected["message_count"], 1)
        self.assertEqual(collected["word_count"], 6)

        multi = PKG.report.collect_english_messages(raw, now_ts - 3 * 86400, now_ts + 10)
        self.assertRegex(multi["lines"][0], r"^\[\d{2}-\d{2} \d{2}:\d{2}\]")

    def test_normalize_report_entry(self) -> None:
        entry = PKG.report.normalize_report_entry(
            {"report": "good", "generated_at": 1234.5, "english_message_count": 3, "suggested_score": 11},
            fallback_stream_id="s1",
        )
        self.assertIsNotNone(entry)
        self.assertEqual(entry["stream_id"], "s1")
        self.assertEqual(entry["suggested_score"], 10.0)


class PromptTests(unittest.TestCase):
    def test_deliverable_english_and_fallback_call(self) -> None:
        pr = PKG.prompts
        self.assertFalse(pr.looks_like_deliverable_english("Thought: I should reply briefly."))
        self.assertFalse(pr.looks_like_deliverable_english("I should ask about their day."))
        self.assertFalse(pr.looks_like_deliverable_english("这是中文思考"))
        self.assertTrue(pr.looks_like_deliverable_english("Sounds great! Tell me more about your weekend."))

        converted = pr.convert_plain_output_to_say_call(
            [{"item_type": "AssistantMessageItem", "meta": {"logical_turn_id": "t1"}, "parts": [{"type": "text", "text": "Hi!"}]}],
            "Hi!",
        )
        self.assertEqual(converted[0]["tool_call"]["args"], {"text": "Hi!", "instruct": ""})

    def test_neutralize_and_proactive_and_prune(self) -> None:
        pr = PKG.prompts
        updated, count = pr.neutralize_reply_instructions("请用 reply 回复用户。")
        self.assertEqual(count, 1)
        self.assertIn("english_say", updated)

        self.assertFalse(
            pr.is_proactive_turn([
                {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "<plugin_proactive_task>hi</plugin_proactive_task>"}]},
                {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": '<message is_self_message="true">Hello</message>'}]},
            ])
        )
        self.assertTrue(
            pr.is_proactive_turn([
                {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "<plugin_proactive_task>hi</plugin_proactive_task>"}]},
            ])
        )

        items = [
            {"item_type": "FunctionCallItem", "tool_call": {"call_id": "c1", "func_name": "english_say", "args": {}}},
            {"item_type": "FunctionCallOutputItem", "call_id": "c1", "tool_name": "english_say", "output": "ok"},
            {"item_type": "FunctionCallItem", "tool_call": {"call_id": "c2", "func_name": "reply", "args": {}}},
        ]
        pruned, removed = pr.prune_tool_history(items, ("english_say",))
        self.assertEqual(removed, {"english_say": 1})
        self.assertEqual(len(pruned), 1)

        patched_reply = pr.patch_reply_tool(
            {
                "function": {
                    "name": "reply",
                    "description": "",
                    "parameters": {
                        "properties": {
                            "expression_intent": {
                                "type": "object",
                                "properties": {"tone": {"type": "string", "description": "语气"}},
                            }
                        }
                    },
                }
            },
            "hint",
        )
        self.assertIn("difficulty", patched_reply["function"]["parameters"]["properties"])
        self.assertIn(
            "简短英文",
            patched_reply["function"]["parameters"]["properties"]["expression_intent"]["properties"]["tone"]["description"],
        )
        patched_say = pr.patch_say_tool({"function": {"name": "english_say", "description": "", "parameters": {"properties": {"correction": {}}, "required": ["correction"]}}}, False)
        self.assertNotIn("correction", patched_say["function"]["parameters"]["properties"])


class PluginIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def test_dead_code_removed(self) -> None:
        self.assertFalse(hasattr(PKG.plugin.EnglishPracticePlugin, "_voice_hint"))

    async def test_proactive_clearing_and_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp), skip_replyer=True)
            p._set_active("s1", True)
            tools = [
                {"function": {"name": "reply", "description": "reply", "parameters": {"properties": {}}}},
                {"function": {"name": "english_say", "description": "say", "parameters": {"properties": {}}}},
            ]
            hist = [
                {"item_type": "SystemMessageItem", "parts": [{"type": "text", "text": "sys"}]},
                {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "<plugin_proactive_task>hi</plugin_proactive_task>"}]},
                {"item_type": "FunctionCallItem", "tool_call": {"call_id": "c1", "func_name": "english_say", "args": {"text": "a"}}},
                {"item_type": "FunctionCallOutputItem", "call_id": "c1", "tool_name": "english_say", "output": "ok"},
                {"item_type": "FunctionCallItem", "tool_call": {"call_id": "c2", "func_name": "reply", "args": {}}},
            ]
            res = p._planner_before_request({"session_id": "s1", "items": hist, "tool_definitions": tools})
            self.assertIn("s1", p._proactive_streams)
            fn_names = [i["tool_call"]["func_name"] for i in res["modified_kwargs"]["items"] if i.get("item_type") == "FunctionCallItem"]
            self.assertEqual(fn_names, ["reply"])

            normal_hist = [
                {"item_type": "SystemMessageItem", "parts": [{"type": "text", "text": "sys"}]},
                {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "<message>hi</message>"}]},
            ]
            p._planner_before_request({"session_id": "s1", "items": normal_hist, "tool_definitions": tools})
            self.assertNotIn("s1", p._proactive_streams)
            await p.on_unload()

    async def test_builtin_voice_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp), voice_backend="builtin", skip_replyer=True)
            p._set_active("s1", True)
            tools_no_voice = [
                {"function": {"name": "reply", "description": "reply", "parameters": {"properties": {"attach_voice": {"type": "string", "enum": ["none"]}}}}},
                {"function": {"name": "english_say", "description": "say", "parameters": {"properties": {}}}},
            ]
            normal_hist = [
                {"item_type": "SystemMessageItem", "parts": [{"type": "text", "text": "sys"}]},
                {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "<message>hi</message>"}]},
            ]
            res = p._planner_before_request({"session_id": "s1", "items": normal_hist, "tool_definitions": tools_no_voice})
            self.assertFalse(p._builtin_tts_hint)
            self.assertTrue(p._skip_replyer())
            tool_names = [PKG.prompts.tool_name(t) for t in res["modified_kwargs"]["tool_definitions"]]
            self.assertIn("english_say", tool_names)
            self.assertNotIn("reply", tool_names)
            schema = p.get_webui_config_schema()
            self.assertIn("未检测到 MaiBot 内置语音合成", schema["sections"]["plugin"]["fields"]["voice_backend"]["hint"])
            await p.on_unload()

    async def test_english_say_instruct_shells_and_bad_chunk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp), voice_backend="plugin", skip_replyer=True)
            p._set_active("s1", True)
            p._api_catalog = [{
                "full_name": "multilang.tts.speak",
                "plugin_id": "multilang.tts",
                "name": "speak",
                "description": "语音合成发送",
                "metadata": {"speech_kind": "send", "supports": ["text", "voice", "language", "instruct"]},
            }]
            captured = []

            async def fake_cap(name, **kwargs):
                captured.append((name, kwargs))
                return {"success": True} if name == "api.call" else []

            p.ctx.call_capability = fake_cap
            out = await p.handle_english_say(text="Hi there!", instruct="温柔开心", stream_id="s1")
            self.assertTrue(out["success"])
            self.assertTrue(out["sent_voice"])
            self.assertEqual(p.ctx.send.text.await_count, 0)
            args = [c[1]["args"] for c in captured if c[0] == "api.call"][0]
            self.assertNotIn("instruct", args)

            captured2 = []

            async def fake_cap_en(name, **kwargs):
                captured2.append((name, kwargs))
                return {"ok": True, "data": {"sent_voice": True}}

            p.ctx.call_capability = fake_cap_en
            out2 = await p.handle_english_say(text="How are you?", instruct="happy", stream_id="s1")
            self.assertTrue(out2["success"])
            self.assertTrue(out2["sent_voice"])
            self.assertEqual(p.ctx.send.text.await_count, 0)
            args2 = [c[1]["args"] for c in captured2 if c[0] == "api.call"][0]
            self.assertEqual(args2.get("instruct"), "happy")

            p.ctx.call_capability = AsyncMock(return_value={"ok": True, "data": {"data_base64": "not-base64!!!@@@", "eof": True}})
            audio, err = await p._call_audio_fetch_api("fake.get_audio", "a1")
            self.assertEqual(audio, "")
            self.assertIn("无效", err)
            await p.on_unload()

    async def test_reply_voice_cancel_and_failure_suppression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp), voice_backend="plugin", skip_replyer=False)
            p._set_active("s1", True)
            p._api_catalog = [{
                "full_name": "demo.tts.speak",
                "plugin_id": "demo.tts",
                "name": "speak",
                "description": "语音合成发送",
                "metadata": {"speech_kind": "send"},
            }]
            p._deliver_reply_voice = AsyncMock()
            p._schedule_reply_voice("s1", "first")
            first_task = p._pending_reply_voice["s1"]["task"]
            p._schedule_reply_voice("s1", "second")
            second_job = p._pending_reply_voice["s1"]
            await asyncio.sleep(0)
            self.assertTrue(first_task.cancelled() or first_task.done())
            await p.handle_after_send(message={"session_id": "s1"}, sent=False)
            self.assertTrue(second_job["failed"])
            await second_job["task"]
            self.assertEqual(p._deliver_reply_voice.await_count, 0)
            await p.on_unload()

    async def test_report_state_isolation_and_async_flush(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p = _make_plugin(tmp_path)
            p._set_active("sA", True)
            p._set_active("sB", True)
            p._report_errors["sA"] = "A 生成失败"
            p._report_notices["sA"] = "A 暂无对话"
            p._report_busy_streams.add("sA")

            payload_b = p._report_panel_payload("sB")
            self.assertFalse(payload_b["busy"])
            self.assertNotIn("A", payload_b["report_text"])
            self.assertNotIn("A", payload_b["status_text"])

            payload_a = p._report_panel_payload("sA")
            self.assertTrue(payload_a["busy"])
            self.assertIn("A 暂无对话", payload_a["report_text"])

            await p.on_unload()
            state_path = tmp_path / PKG.state.STATE_FILE_NAME
            self.assertTrue(state_path.is_file())
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("sA", saved["active_streams"])
            self.assertIn("sB", saved["active_streams"])

    async def test_refresh_stream_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp))
            p._set_active("s1", True)
            p.ctx.call_capability = AsyncMock(return_value={
                "success": True,
                "streams": [{"session_id": "s1", "group_name": "英语角", "is_group_session": True}],
            })
            await p._refresh_stream_labels(force=True)
            self.assertEqual(p._session_summaries()[0]["label"], "群聊 · 英语角")

            p.ctx.call_capability = AsyncMock(return_value=[
                {"stream_id": "s1", "user_cardname": "小明", "user_nickname": "明", "is_group_session": False}
            ])
            await p._refresh_stream_labels(force=True)
            self.assertEqual(p._session_summaries()[0]["label"], "私聊 · 小明")
            await p.on_unload()

    async def test_migrate_legacy_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_dir = root / "english.practice"
            old_dir.mkdir(parents=True)
            old_state = old_dir / PKG.state.STATE_FILE_NAME
            old_state.write_text(
                json.dumps({"active_streams": {"old": "2026-01-01T00:00:00+00:00"}}),
                encoding="utf-8",
            )
            new_dir = root / "frbkas.english-practice"
            p = _make_plugin(new_dir)
            p._ensure_state_loaded()
            self.assertTrue(p._is_active("old"))
            self.assertTrue((new_dir / PKG.state.STATE_FILE_NAME).is_file())
            self.assertTrue(old_state.is_file())
            await p.on_unload()

    async def test_auto_voice_status_before_first_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp), voice_backend="auto")
            p._api_catalog = []
            p._builtin_tts_hint = None
            schema = p.get_webui_config_schema()
            self.assertIn("开始聊天后", schema["sections"]["plugin"]["fields"]["voice_backend"]["hint"])
            await p.on_unload()

    async def test_default_reply_mode_preserves_reply_tool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp), voice_backend="auto")
            p._set_active("s1", True)
            p._api_catalog = []
            tools = [
                {"function": {"name": "reply", "description": "reply", "parameters": {"properties": {"plugin_options": {"type": "object", "description": ""}}}}},
                {"function": {"name": "english_say", "description": "say", "parameters": {"properties": {}}}},
            ]
            hist = [
                {"item_type": "SystemMessageItem", "parts": [{"type": "text", "text": "sys"}]},
                {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "<message>hi</message>"}]},
            ]
            res = p._planner_before_request({"session_id": "s1", "items": hist, "tool_definitions": tools})
            tool_names = [PKG.prompts.tool_name(t) for t in res["modified_kwargs"]["tool_definitions"]]
            self.assertIn("reply", tool_names)
            self.assertNotIn("english_say", tool_names)
            sys_text = "\n".join(part["text"] for part in res["modified_kwargs"]["items"][0]["parts"])
            self.assertIn("plugin_options", sys_text)
            self.assertNotIn("本轮只发文字回复，不发送语音", sys_text)

            p_off = _make_plugin(Path(tmp), voice_backend="off")
            p_off._set_active("s1", True)
            res_off = p_off._planner_before_request({"session_id": "s1", "items": hist, "tool_definitions": tools})
            sys_text_off = "\n".join(part["text"] for part in res_off["modified_kwargs"]["items"][0]["parts"])
            self.assertIn("当前已关闭语音", sys_text_off)
            await p_off.on_unload()
            await p.on_unload()

    async def test_maimai_tts_voices_merges_preset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp), voice_backend="plugin")
            api_list = [
                {"full_name": "WhiteCloudOL.maimai-tts-plugin.tts_simple", "plugin_id": "WhiteCloudOL.maimai-tts-plugin", "name": "tts_simple", "description": "语音合成"},
                {"full_name": "WhiteCloudOL.maimai-tts-plugin.tts_voices", "plugin_id": "WhiteCloudOL.maimai-tts-plugin", "name": "tts_voices", "description": "音色列表"},
            ]

            async def fake_cap(name, **kwargs):
                if name == "api.list":
                    return api_list
                if name == "api.call":
                    args = kwargs.get("args") or {}
                    if args.get("source") == "preset":
                        return {"ok": True, "voices": [{"id": "en_preset_1", "name": "English Clear", "language": "en"}]}
                    if args.get("source") == "account":
                        self.assertIs(args.get("refresh"), False)
                        return {"ok": True, "voices": [{"id": "acct_1", "name": "Cloned Voice"}]}
                    return {"ok": True, "voices": []}
                return []

            p.ctx.call_capability = fake_cap
            ok = await p._refresh_voice_choices_once()
            self.assertTrue(ok)
            self.assertEqual([item["voice_id"] for item in p._voice_choices], ["en_preset_1", "acct_1"])
            await p.on_unload()

    async def test_speed_fallback_and_nested_send_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(
                Path(tmp),
                voice_backend="plugin",
                voice_api="WhiteCloudOL.maimai-tts-plugin.tts_advanced",
                speed=0.85,
                skip_replyer=True,
            )
            p._set_active("s1", True)
            p._api_catalog = [{
                "full_name": "WhiteCloudOL.maimai-tts-plugin.tts_advanced",
                "plugin_id": "WhiteCloudOL.maimai-tts-plugin",
                "name": "tts_advanced",
                "description": "高级语音合成",
            }]
            calls = []

            async def fake_cap(name, **kwargs):
                if name == "api.call":
                    calls.append(kwargs["args"])
                    if len(calls) == 1:
                        return {"ok": False, "error": {"code": "INVALID_PARAMETER", "message": "speed not supported"}}
                    return {"ok": True, "data": {"send": {"sent": True}}}
                return []

            p.ctx.call_capability = fake_cap
            out = await p.handle_english_say(text="Hello!", instruct="warm", stream_id="s1")
            self.assertTrue(out["success"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]["request"]["parameters"]["speed"], 0.85)
            self.assertNotIn("parameters", calls[1]["request"])

            p.ctx.call_capability = AsyncMock(return_value={"ok": True, "data": {"send": {"sent": False}}})
            out_fail = await p.handle_english_say(text="Hello again!", instruct="", stream_id="s1")
            self.assertEqual(out_fail["outcome"], "text_fallback")
            await p.on_unload()

    async def test_reply_extension_stripping_across_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_items = [{
                "item_type": "FunctionCallItem",
                "tool_call": {
                    "call_id": "c1",
                    "func_name": "reply",
                    "args": {
                        "attach_voice": "with_text",
                        "plugin_options": {
                            "WhiteCloudOL.maimai-tts-plugin.voice_reply": {},
                            "WhiteCloudOL.maimai-tts-plugin.probability_tts": {},
                            "other.plugin.keep": {"x": 1},
                        },
                    },
                },
            }]
            for mode in ("plugin", "builtin", "off"):
                p = _make_plugin(Path(tmp), voice_backend=mode, skip_replyer=False)
                p._set_active("s1", True)
                if mode == "plugin":
                    p._api_catalog = [{
                        "full_name": "WhiteCloudOL.maimai-tts-plugin.tts_simple",
                        "plugin_id": "WhiteCloudOL.maimai-tts-plugin",
                        "name": "tts_simple",
                        "description": "语音合成",
                    }]
                elif mode == "builtin":
                    p._builtin_tts_hint = True
                res = p._planner_after_response({"session_id": "s1", "output_items": raw_items})
                patched_args = res["modified_kwargs"]["output_items"][0]["tool_call"]["args"]
                self.assertNotIn("WhiteCloudOL.maimai-tts-plugin.voice_reply", patched_args["plugin_options"])
                self.assertNotIn("WhiteCloudOL.maimai-tts-plugin.probability_tts", patched_args["plugin_options"])
                self.assertIn("other.plugin.keep", patched_args["plugin_options"])
                if mode == "builtin":
                    self.assertEqual(patched_args["attach_voice"], "with_text")
                else:
                    self.assertNotIn("attach_voice", patched_args)
                await p.on_unload()

            p_auto = _make_plugin(Path(tmp), voice_backend="auto", skip_replyer=False)
            p_auto._set_active("s1", True)
            p_auto._api_catalog = []
            p_auto._builtin_tts_hint = None
            res_auto = p_auto._planner_after_response({"session_id": "s1", "output_items": raw_items})
            self.assertEqual(res_auto, {})
            await p_auto.on_unload()

    async def test_reply_voice_timeout_does_not_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp), voice_backend="plugin", skip_replyer=False)
            p._set_active("s1", True)
            p._deliver_reply_voice = AsyncMock()
            job = {
                "stream_id": "s1",
                "speech_text": "hello",
                "instruct": "",
                "event": asyncio.Event(),
                "failed": False,
                "confirmed": False,
            }
            p._pending_reply_voice["s1"] = job
            orig_wait_for = asyncio.wait_for

            async def fast_timeout(aw, timeout=None):
                aw.close()
                raise asyncio.TimeoutError()

            asyncio.wait_for = fast_timeout
            try:
                await p._run_reply_voice_job(job)
            finally:
                asyncio.wait_for = orig_wait_for
            self.assertEqual(p._deliver_reply_voice.await_count, 0)
            self.assertNotIn("s1", p._pending_reply_voice)
            await p.on_unload()

    async def test_default_mode_proactive_turn_and_quote_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp), skip_replyer=False)
            p._set_active("s1", True)
            tools = [{"function": {"name": "reply", "description": "reply", "parameters": {"properties": {}}}}]
            proactive_hist = [
                {"item_type": "SystemMessageItem", "parts": [{"type": "text", "text": "sys"}]},
                {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "<plugin_proactive_task>hi</plugin_proactive_task>"}]},
            ]
            res = p._planner_before_request({"session_id": "s1", "items": proactive_hist, "tool_definitions": tools})
            self.assertIn("s1", p._proactive_streams)
            self.assertEqual(p._practice_days.get("s1", []), [])
            sys_text = "\n".join(part["text"] for part in res["modified_kwargs"]["items"][0]["parts"])
            self.assertIn("主动任务", sys_text)
            self.assertNotIn("当前会话英语难度", sys_text)

            p._replyer_before_request({"session_id": "s1", "reply_tool_args": {"difficulty": 7.0}, "attempt": 1})
            self.assertEqual(p._get_level_entry("s1")["turns"], 0)

            split_res = await p.handle_reply_after_split(
                session_id="s1",
                segments=[{"text": "First line\nSecond line", "quote_previous": True}],
            )
            segs = split_res["modified_kwargs"]["segments"]
            self.assertEqual(len(segs), 1)
            self.assertTrue(segs[0]["quote_previous"])
            self.assertFalse(segs[0]["is_correction"])
            await p.on_unload()

    async def test_cold_start_before_post_process_and_report_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp), voice_backend="auto", skip_replyer=False)
            p._set_active("s1", True)
            api_list = [{
                "full_name": "multilang.tts.speak",
                "plugin_id": "multilang.tts",
                "name": "speak",
                "description": "语音合成发送",
                "metadata": {"speech_kind": "send", "supports": ["text", "voice", "language", "instruct"]},
            }]
            p.ctx.call_capability = AsyncMock(side_effect=lambda name, **kw: api_list if name == "api.list" else {"success": True})
            await p.handle_reply_before_post_process(
                session_id="s1",
                response="Hello there!",
                reply_tool_args={"expression_intent": {"tone": "开心"}},
            )
            self.assertIn("s1", p._pending_reply_voice)
            self.assertEqual(p._pending_reply_voice["s1"]["instruct"], "")

            await p.handle_reply_before_post_process(
                session_id="s1",
                response="Hello there again!",
                reply_tool_args={"expression_intent": {"tone": "warm and playful"}},
            )
            self.assertEqual(p._pending_reply_voice["s1"]["instruct"], "warm and playful")

            now_ts = time.time()
            p.ctx.message.get_by_time_in_chat = AsyncMock(return_value=[
                {"processed_plain_text": "I like reading science books every evening before bed.", "timestamp": now_ts - 60, "user_id": "u1"},
                {"processed_plain_text": "Yesterday I walked in the park with my dog for an hour.", "timestamp": now_ts - 40, "user_id": "u1"},
                {"processed_plain_text": "Tomorrow I plan to cook pasta and watch a good movie.", "timestamp": now_ts - 20, "user_id": "u1"},
            ])
            await p._generate_report_impl("manual", target_stream_id="s1")
            hist_len_1 = len(p._level_history.get("s1", []))
            score_1 = p._get_level_entry("s1")["score"]
            await p._generate_report_impl("manual", target_stream_id="s1")
            self.assertEqual(len(p._level_history.get("s1", [])), hist_len_1)
            self.assertEqual(p._get_level_entry("s1")["score"], score_1)
            await p.on_unload()

    async def test_generic_voice_api_version_minimal_args_and_fallback(self) -> None:
        vb = PKG.voice_backend
        entries = [
            {"full_name": "other.tts.api_is_voice_active", "plugin_id": "other.tts", "name": "api_is_voice_active", "description": "voice active status"},
            {"full_name": "other.tts.voice_clone_tts", "plugin_id": "other.tts", "name": "voice_clone_tts", "version": "2", "description": "合成并发送语音"},
        ]
        found = vb.discover_voice_apis(entries, own_plugin_id="frbkas.english-practice")
        self.assertEqual([item["full_name"] for item in found], ["other.tts.voice_clone_tts"])
        self.assertEqual(found[0]["version"], "2")

        spec_v2 = vb.build_voice_api_spec(found[0])
        self.assertEqual(spec_v2.version, "2")
        self.assertFalse(spec_v2.supports_scope)
        self.assertFalse(spec_v2.supports_instruct)
        default_args = vb.build_api_args(
            spec_v2,
            stream_id="s1",
            text="Hello",
            with_text=True,
            instruct="warm",
            voice="",
            speed=1.0,
            scope="group",
        )
        self.assertEqual(default_args, {"text": "Hello", "stream_id": "s1"})

        spec_b64 = vb.build_voice_api_spec({
            "full_name": "fish.tts.fish_tts",
            "plugin_id": "fish.tts",
            "name": "fish_tts",
            "description": "返回 Base64 音频数据",
        })
        self.assertEqual(spec_b64.kind, "synth")
        self.assertEqual(
            vb.build_api_args(
                spec_b64,
                stream_id="s1",
                text="Hi",
                with_text=False,
                instruct="happy",
                voice="",
                speed=1.0,
            ),
            {"text": "Hi"},
        )

        spec_mapped = vb.build_voice_api_spec(
            found[0],
            param_map=vb.parse_param_map("instruct=style_instruction, voice=voice_name"),
        )
        self.assertTrue(spec_mapped.supports_instruct)
        self.assertTrue(spec_mapped.supports_voice)
        self.assertEqual(
            vb.build_api_args(
                spec_mapped,
                stream_id="s1",
                text="Hello",
                with_text=True,
                instruct="cheerful",
                voice="v_en",
                speed=1.0,
            ),
            {"text": "Hello", "stream_id": "s1", "style_instruction": "cheerful", "voice_name": "v_en"},
        )

        spec_known = vb.build_voice_api_spec({
            "full_name": "dafeiyu.tts.speak",
            "plugin_id": "dafeiyu.tts",
            "name": "speak",
            "description": "语音合成发送",
            "metadata": {"speech_kind": "send", "supports": ["text", "voice", "instruct", "with_text", "speed", "language"]},
        })
        self.assertTrue(spec_known.supports_scope)
        self.assertTrue(spec_known.supports_instruct)
        self.assertTrue(spec_known.supports_speed)

        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(
                Path(tmp),
                voice_backend="plugin",
                voice="bad_v",
                skip_replyer=True,
            )
            p._set_active("s1", True)
            p._api_catalog = entries
            calls = []

            async def fake_cap(name, **kwargs):
                if name == "api.call":
                    calls.append((kwargs["version"], dict(kwargs["args"])))
                    if len(calls) == 1:
                        raise RuntimeError("TypeError: got an unexpected keyword argument 'voice'")
                    return {"success": True}
                return []

            p.ctx.call_capability = fake_cap
            out = await p.handle_english_say(text="Hi there!", instruct="warm", stream_id="s1")
            self.assertTrue(out["success"])
            self.assertTrue(out["sent_voice"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0], ("2", {"text": "Hi there!", "stream_id": "s1", "voice": "bad_v"}))
            self.assertEqual(calls[1], ("2", {"text": "Hi there!", "stream_id": "s1"}))
            await p.on_unload()

    async def test_param_error_narrowing_and_audio_tags_stripping(self) -> None:
        ep_cls = PKG.plugin.EnglishPracticePlugin
        self.assertFalse(ep_cls._is_voice_param_error("network speed limit exceeded"))
        self.assertFalse(ep_cls._is_voice_param_error("网关参数超时"))
        self.assertEqual(
            ep_cls._voice_call_param_error_text(
                {"ok": False, "sent_voice": True, "error": "INVALID_PARAMETER"},
                None,
            ),
            "",
        )
        self.assertTrue(ep_cls._is_voice_param_error("INVALID_PARAMETER"))
        self.assertTrue(ep_cls._is_voice_param_error("speed not supported"))
        self.assertTrue(ep_cls._is_voice_param_error("TypeError: got an unexpected keyword argument 'voice'"))
        self.assertTrue(ep_cls._is_voice_param_error("不支持语速"))

        prompt_no_tags = PKG.prompts.build_english_mode_prompt(
            difficulty_block="",
            skip_mode=True,
            proactive=False,
            backend="plugin",
            voice_with_text=True,
            correct_first=True,
        )
        self.assertNotIn("声音事件（可选）", prompt_no_tags)
        prompt_with_tags = PKG.prompts.build_english_mode_prompt(
            difficulty_block="",
            skip_mode=True,
            proactive=False,
            backend="plugin",
            voice_with_text=True,
            correct_first=True,
            audio_tags=("(laughs)", "(sighs)"),
        )
        self.assertIn("声音事件（可选）", prompt_with_tags)
        self.assertIn("(laughs), (sighs)", prompt_with_tags)

        with tempfile.TemporaryDirectory() as tmp:
            p = _make_plugin(Path(tmp), voice_backend="plugin", skip_replyer=True, correct_first=True)
            p._set_active("s1", True)
            p._api_catalog = [{
                "full_name": "demo.tts.speak",
                "plugin_id": "demo.tts",
                "name": "speak",
                "description": "语音合成发送",
                "metadata": {
                    "speech_kind": "send",
                    "supports": ["text", "voice", "instruct", "with_text", "language"],
                    "audio_tags": ["(laughs)", "(sighs)"],
                    "audio_tags_strip": ["(giggles)"],
                },
            }]
            captured = []

            async def fake_cap(name, **kwargs):
                if name == "api.call":
                    captured.append(dict(kwargs["args"]))
                    return {"success": True, "sent_voice": True}
                return []

            p.ctx.call_capability = fake_cap
            out = await p.handle_english_say(
                text="That is so funny (laughs)!",
                correction="It is really funny (giggles).",
                instruct="warm and relaxed",
                stream_id="s1",
            )
            self.assertTrue(out["success"])
            sent_texts = [call.args[0] for call in p.ctx.send.text.await_args_list]
            self.assertEqual(sent_texts, ["It is really funny.", "That is so funny!"])
            self.assertIn("(laughs)", captured[0]["text"])
            self.assertEqual(captured[0]["instruct"], "warm and relaxed")

            p._schedule_reply_voice("s1", "placeholder")
            split_res = await p.handle_reply_after_split(
                session_id="s1",
                segments=[{"text": "Good try (laughs)!", "quote_previous": False}],
            )
            self.assertEqual(split_res["modified_kwargs"]["segments"][0]["text"], "Good try!")
            self.assertEqual(p._pending_reply_voice["s1"]["speech_text"], "Good try (laughs)!")
            await p.on_unload()


class UxHelperTests(unittest.TestCase):
    def test_build_stream_label(self) -> None:
        fn = PKG.report.build_stream_label
        self.assertEqual(fn({"is_group_session": True, "group_name": "英语角", "group_id": "123"}), "群聊 · 英语角")
        self.assertEqual(fn({"chat_type": "group", "group_id": "456"}), "群聊 · 456")
        self.assertEqual(fn({"user_cardname": "Alice", "user_nickname": "小爱", "user_id": "9"}), "私聊 · Alice")
        self.assertEqual(fn({"user_nickname": "小爱", "user_id": "9"}), "私聊 · 小爱")
        self.assertEqual(fn({}), "")

    def test_docs_no_private_plugin_mentions(self) -> None:
        forbidden = ("大肥鱼", "dafeiyu", "breeze")
        for rel in ("README.md", "CHANGELOG.md", "config.py", "webui/index.html"):
            content = (PLUGIN_DIR / rel).read_text(encoding="utf-8").lower()
            for word in forbidden:
                self.assertNotIn(word.lower(), content, f"{rel} 不应包含 {word}")


class ManifestTests(unittest.TestCase):
    def test_manifest_and_webui_json(self) -> None:
        manifest = json.loads((PLUGIN_DIR / "_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_version"], 2)
        self.assertEqual(manifest["id"], "frbkas.english-practice")
        self.assertEqual(manifest["name"], "和麦麦一起学英语")
        self.assertEqual(manifest["plugin_type"], "chat")
        self.assertEqual(manifest["author"]["name"], "frbkas")
        self.assertTrue(manifest["urls"]["repository"].startswith("https://github.com/frbkas/"))
        self.assertTrue((PLUGIN_DIR / manifest["changelog"]).is_file())
        self.assertTrue((PLUGIN_DIR / "LICENSE").is_file())
        self.assertTrue((PLUGIN_DIR / "config.example.toml").is_file())
        icon_path = PLUGIN_DIR / manifest["display"]["icon"]["value"]
        self.assertTrue(icon_path.is_file())

        webui = json.loads((PLUGIN_DIR / "webui.json").read_text(encoding="utf-8"))
        self.assertEqual(webui["schema_version"], 2)
        self.assertEqual(webui["pages"][0]["title"], "和麦麦一起学英语 · 英语水平")
        self.assertIn("custom_pages", webui.get("required_capabilities", []))


if __name__ == "__main__":
    unittest.main()
