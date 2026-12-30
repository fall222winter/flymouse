"""Offline voice protocol checks. No WebSocket, real device, or SSH."""
from pathlib import Path
import asyncio
import json
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import amphion_client as vc


def event(frame, text, kind="task"):
    return dict(type="tool_call", frame=frame, name="delegate", arguments=dict(kind=kind, text=text))


class VoiceTest(unittest.IsolatedAsyncioTestCase):
    def test_no_partial_or_tool_injection(self):
        self.assertEqual(vc.delegated(event(1,"打开记事本")), ("task","打开记事本"))
        for msg in [dict(type="user.text",text="打开记事本"),dict(type="yield"),
                    dict(event(1,"abc"),name="memory"),event(2,"a\nb"),event(3,""),
                    event(4,"x","unknown"),event(5,3)]:
            self.assertIsNone(vc.delegated(msg))
        self.assertEqual(vc.delegated(event(6,"cancel")), ("cancel",""))
        self.assertEqual(vc.delegated(event(7,"interrupt:改成画图")), ("interrupt","改成画图"))

    async def test_one_task_only_and_cancel(self):
        calls, notices = [], []
        class Socket:
            async def send(self, packet):
                notices.append(json.loads(packet))
        client = vc.Desktop(Socket(),False,200)
        async def wait(text, origin=None, source="model", goal_spec=None):
            calls.append((text, origin, source))
            await client.abort.wait()
        with patch.object(client,"execute",wait):
            await client.submit(dict(event(1,"a"), delegate_text_source="qwen_asr"))
            await asyncio.sleep(0)
            await client.submit(event(1,"a"))
            await client.submit(event(2,"b"))
            await client.submit(event(3,"cancel"))
            self.assertTrue(client.job.done())
            self.assertEqual(calls, [("a", 1, "qwen_asr")])
            self.assertEqual(len(notices),1)
            self.assertEqual(notices[0]["role"],"tool")
            self.assertEqual(notices[0]["type"],"input.text")
            self.assertEqual(notices[0]["tool_call_frame"], 2)

    async def test_desktop_fast_tool_bypasses_delegate_and_reports_result(self):
        notices = []
        class Socket:
            async def send(self, packet):
                notices.append(json.loads(packet))
        client = vc.Desktop(Socket(), False, 200)
        await client.submit({"type": "tool_call", "frame": 9, "name": "open_app", "arguments": {"app": "Notepad"}})
        self.assertIsNone(client.job)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["tool_call_frame"], 9)
        body = json.loads(notices[0]["text"])
        self.assertEqual(body["tool"], "open_app")
        self.assertEqual(body["status"], "done")
        # Invalid fast tool argument must be rejected safely without starting desktop job.
        await client.submit({"type": "tool_call", "frame": 10, "name": "open_app", "arguments": {"app": "cmd.exe"}})
        self.assertEqual(len(notices), 2)
        body2 = json.loads(notices[1]["text"])
        self.assertEqual(body2["status"], "failed")

    async def test_notify_propagates_tool_call_frame_and_summary(self):
        notices = []
        class Socket:
            async def send(self, packet):
                notices.append(json.loads(packet))
        await vc.notify(Socket(), "result done", "已打开记事本", origin=42)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["tool_call_frame"], 42)
        self.assertIn("已打开记事本", notices[0]["text"])

    async def test_silent_probe_accepts_caption_and_delegation_without_audio(self):
        sent = []
        incoming = [
            json.dumps({"type": "user.text", "delta": "请帮我打开记事本", "final": False}),
            json.dumps({"type": "user.text", "delta": "", "final": True, "text": "请帮我打开记事本"}),
            json.dumps(event(12, "请帮我打开记事本")),
        ]
        class FakeWS:
            async def send(self, data):
                if isinstance(data, str):
                    sent.append(json.loads(data))
            def __aiter__(self):
                async def gen():
                    for item in incoming:
                        yield item
                return gen()
        await vc.probe(FakeWS(), joint=False, fast_tools=False)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["tool_call_frame"], 12)
        self.assertEqual(sent[0]["role"], "tool")

    async def test_silent_probe_dual_track_fast_and_delegate(self):
        sent = []
        incoming = [
            json.dumps({"type": "user.text", "delta": "", "final": True, "text": "打开记事本"}),
            json.dumps({"type": "tool_call", "frame": 15, "name": "open_app", "arguments": {"app": "Notepad"}}),
            json.dumps({"type": "user.text", "delta": "", "final": True, "text": "点击记事本按钮"}),
            json.dumps(dict(event(32, "请帮我点击屏幕上的记事本按钮"), delegate_text_source="qwen_asr")),
        ]
        it = iter(incoming)
        class FakeWS:
            async def send(self, data):
                if isinstance(data, str):
                    sent.append(json.loads(data))
            def __aiter__(self):
                async def gen():
                    for item in it:
                        yield item
                return gen()
        await vc.probe(FakeWS(), joint=False, fast_tools=True)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0]["tool_call_frame"], 15)
        self.assertEqual(sent[1]["tool_call_frame"], 32)

    async def test_voice_never_answers_forced_confirmation(self):
        from freefall.safety import Verdict
        from freefall.commands import parse_line
        import titan_freefall_runner as runner
        with patch.dict(vc.os.environ, {"TITAN_VOICE_STOP":"test"}):
            result = await runner.auto_allow(parse_line("click 15 20"), Verdict("confirm","payment",force=True))
        self.assertFalse(result)

    async def test_delegation_through_real_brain_with_mock_stream(self):
        import freefall.providers.openai_compatible as compat
        seen = []
        async def stream(*args, **kwargs):
            payload=kwargs["payload"]
            seen.append(payload)
            kwargs["timing"].mark_headers()
            for chunk in ["<tool_", "call>\n<function=click 640 400>\n", "</function>\n</tool_call>"]:
                yield {"choices":[{"delta":{"content":chunk}}]}
        with patch.dict(vc.os.environ):
            vc.desk.scoped_environment(17861,"mock",dexter_port=17862)
            with patch.object(compat,"sse_json",stream):
                await vc.synthetic_desktop("打开记事本")
        self.assertEqual(len(seen),1)
        self.assertIn("打开记事本",str(seen[0]["messages"]))
        self.assertIn("data:image/jpeg;base64,",str(seen[0]["messages"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
