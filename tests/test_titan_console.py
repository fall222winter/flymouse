"""Titan 中文工作台纯本机回归：只用假租约并测试真实 Freefall 安全判定。无 SSH/GPU/截图/键鼠。"""
from pathlib import Path
from unittest.mock import patch
import asyncio, contextlib, importlib.util, io, os, sys, unittest
ROOT = Path(__file__).resolve().parents[1]
TITAN_DIR = ROOT / "titan"
def module(name):
    s = importlib.util.spec_from_file_location(name, TITAN_DIR/(name+".py"))
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m
app=module("freefall_titan_client")
runner=module("titan_freefall_runner")

class MenuTest(unittest.TestCase):
    def setUp(self):
        self.start=[]; self.stop=[]; self.tasks=[]; self.leases=[]
    @contextlib.contextmanager
    def session(self,port,key):
        class Lease:
            gone=False
            def poll(self): return 2 if self.gone else None
        lease=Lease(); self.start.append(port); self.leases.append(lease)
        try: yield lease
        finally: lease.gone=True; self.stop.append(port)
    def mock_task(self,mode,task,lease,turns,app=""):
        if mode=="background": self.assertEqual(app,"notepad")
        self.tasks.append((mode,task,turns))
        if task=="断线":
            lease.gone=True
            raise RuntimeError("测试断线")
        return 0
    def run_menu(self,commands):
        with patch.dict(os.environ), patch.object(app,"session",self.session), patch.object(app,"execute",self.mock_task), patch("builtins.input",side_effect=commands), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(app.workspace_menu(17861,None),0)
    def test_two_tasks_one_lease(self):
        self.run_menu(["1","一个任务","第二个任务","0"])
        self.assertEqual(self.tasks,[("live","一个任务",10),("live","第二个任务",10)])
        self.assertEqual(len(self.start),1);self.assertEqual(self.start,self.stop)
    def test_release_reconnect_and_settings(self):
        self.run_menu(["6","15","1","第一项","7","2","第二项","0"])
        self.assertEqual(self.tasks,[("live","第一项",15),("preview","第二项",15)])
        self.assertEqual(len(self.start),2);self.assertEqual(self.start,self.stop)
    def test_failure_back_to_menu(self):
        self.run_menu(["断线","新任务","0"]); self.assertEqual(len(self.tasks),2)
        self.assertEqual(len(self.start),2);self.assertEqual(self.start,self.stop)
    def test_expire(self):
        with patch.dict(os.environ), patch.object(app,"session",self.session), contextlib.redirect_stdout(io.StringIO()):
            ws=app.Workspace(17861,.01); ws.get(); ws.idle(); ws.timer.join(1)
            self.assertIsNone(ws.ctx); self.assertEqual(len(self.stop),1); ws.close()
    def test_gate(self):
        from freefall.safety import SafetyGate,Verdict
        from freefall.commands import parse_line
        cfg=app.config()
        self.assertFalse(cfg.confirmations)
        self.assertEqual(cfg.risk_check,"off")
        gate=SafetyGate(None,live=True,confirmations=cfg.confirmations,confirm=runner.auto_allow,platform="windows",mode=cfg.risk_check)
        self.assertEqual(asyncio.run(gate.check(parse_line("press win"),context="Task: 打开chrome的x.com标签页搜索进入tibo的主页进入他的第一个帖子回复hello并发送")).action,"allow")
        self.assertEqual(asyncio.run(gate.finalize(parse_line("click 20 25"),Verdict("allow"))).action,"allow")
        with contextlib.redirect_stderr(io.StringIO()), patch("builtins.input",side_effect=AssertionError("不应弹出确认")):
            self.assertEqual(asyncio.run(gate.finalize(parse_line("press ctrl+w"),Verdict("confirm","closes window"))).action,"allow")
    def test_forced_confirmation_uses_native_answer(self):
        from freefall.commands import parse_line
        from freefall.safety import SafetyGate, Verdict
        gate=SafetyGate(None,live=True,confirmations=False,confirm=runner.auto_allow,platform="windows",mode="off")
        cmd=parse_line("click 20 25")
        with patch("freefall.safety.gate.terminal_confirm",return_value=False) as ask:
            result=asyncio.run(gate.finalize(cmd,Verdict("confirm","payment",force=True)))
            self.assertEqual(result.action,"deny")
            ask.assert_awaited_once()
            self.assertEqual(asyncio.run(gate.finalize(cmd,Verdict("deny","blocked"))).action,"deny")
            ask.assert_awaited_once()
    def test_forced_background_confirmation_uses_wire(self):
        from freefall import cli,safety
        from freefall.commands import parse_line
        from freefall.safety import Verdict
        from freefall.server.dispatch import WireGate
        with patch.object(cli,"main",return_value=0), patch.object(safety,"terminal_confirm"), \
             patch.object(WireGate,"__init__"), patch.object(WireGate,"ask",return_value=False) as ask:
            runner.main(["serve","--help"])
            cmd=parse_line("press return")
            self.assertFalse(asyncio.run(WireGate.ask(object(),cmd,Verdict("confirm","payment",force=True))))
            ask.assert_awaited_once()
    def test_background_pinned_and_reused(self):
        self.run_menu(["3","notepad","任务 A","任务 B","0"])
        self.assertEqual([r[0] for r in self.tasks],["background","background"])
        self.assertEqual(len(self.start),1)
        argv=app.native_background_args("ws://127.0.0.1:8/v1/session","任务","notepad")
        self.assertEqual(argv[argv.index("--private")+1],"notepad")
        with self.assertRaises(ValueError):
            app.native_background_args("","","")
    def test_foreground_driver_args(self):
        with patch.object(app,"child_while_lease",return_value=0) as child:
            self.assertEqual(app.execute("live","test",object(),20),0)
            cmd=child.call_args.args[0]
            self.assertIn("--yes-live",cmd);self.assertNotIn("--no-confirm",cmd)
            self.assertIn("20",cmd);self.assertIn(str(TITAN_DIR/"titan_freefall_runner.py"),cmd)
    def test_dexter_config_and_dual_tunnel(self):
        cfg=app.config()
        self.assertTrue(app.dexter_enabled(cfg))
        self.assertEqual(cfg.coordinate_space,"pixels")
        key="a"*64
        class Input:
            def write(self,b): return len(b)
            def flush(self): pass
            def close(self): pass
        class FakeSSH:
            stdin=Input()
            stdout=io.BytesIO(b"QWEN4_LOADING GPU2,3 +DEXTER@GPU3\nDEXTER_READY 17862\nQWEN4_READY 17861\n")
            def wait(self,timeout=None): return 0
            def poll(self): return None
            def terminate(self): pass
        with patch.dict(os.environ,clear=False), patch.object(app,"check"), patch.object(app,"models") as m, \
             patch.object(app,"verify_dexter") as vd, patch.object(app.subprocess,"Popen",return_value=FakeSSH()) as sp, \
             contextlib.redirect_stdout(io.StringIO()):
            app.scoped_environment(17861,key,dexter_port=17862)
            self.assertEqual(os.environ.get("FREEFALL_POINTER"),"dexter")
            self.assertEqual(os.environ.get("FREEFALL_DEXTER_URL"),"ws://127.0.0.1:17862/ws")
            with app.session(17861,key,dexter_port=17862):
                pass
        m.assert_called_once_with(17861,key)
        vd.assert_called_once_with(17862)
        cmd=sp.call_args.args[0]
        self.assertIn("127.0.0.1:17862:127.0.0.1:17862",cmd)
        self.assertIn("--dexter 17862",cmd[-1])
    def test_focus_brain_auto_mounts_dexter(self):
        from freefall import brain as brain_mod
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock
        from freefall.point.dexter import DexterPointer
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry
        frontend=module("titan_freefall_frontend")
        orig_brain=brain_mod.Brain
        try:
            frontend.install(runner.auto_allow)
            clock=SessionClock(); ks=KillSwitch()
            common=dict(provider=None,decider=None,ring=FrameRing(size=2),
                        executor=Executor(DryRunBackend(),clock,ks,live=False),
                        gate=SafetyGate(None,mode="off",confirm=runner.auto_allow,live=False,confirmations=False,platform="windows"),
                        clock=clock,telemetry=Telemetry(ROOT/"runs",clock,enabled=False),
                        tasks=TaskStore(":memory:",session="t"),killswitch=ks)
            self.addCleanup(common["tasks"].close)
            with patch.dict(os.environ,{"FREEFALL_POINTER":"dexter","FREEFALL_DEXTER_URL":"ws://127.0.0.1:17862/ws"}):
                b=brain_mod.Brain(**common,config=BrainConfig(dry_run=True))
                self.assertIsInstance(b.pointer,DexterPointer)
                self.assertEqual(type(b.pointer).__name__,"PersistentDexterPointer")
                self.assertEqual(b.pointer.url,"ws://127.0.0.1:17862/ws")
                self.assertTrue(b._fast_unlocked_mode())
                bg=brain_mod.Brain(**common,config=BrainConfig(dry_run=True,guide=True))
                self.assertIsNone(bg.pointer)
            with patch.dict(os.environ,{"FREEFALL_POINTER":""}):
                boff=brain_mod.Brain(**common,config=BrainConfig(dry_run=True))
                self.assertIsNone(boff.pointer)
        finally:
            brain_mod.Brain=orig_brain
    def test_speed_profile_and_no_focus_probe_in_unlocked_mode(self):
        cfg=app.config()
        self.assertEqual(cfg.max_edge,1280)
        self.assertEqual(cfg.fps,10.0)
        self.assertAlmostEqual(cfg.change_threshold,0.35)
        self.assertAlmostEqual(cfg.app_response_timeout_s,0.35)
        from freefall import brain as brain_mod
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock, ActionTiming
        from freefall.commands import parse_line
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry
        from freefall.types import DisplayGeometry, Frame
        from PIL import Image
        frontend=module("titan_freefall_frontend")
        orig_brain=brain_mod.Brain
        try:
            frontend.install(runner.auto_allow)
            clock=SessionClock(); ks=KillSwitch(); ring=FrameRing(size=2)
            buf=io.BytesIO(); Image.new("RGB",(1280,800),(20,20,20)).save(buf,"JPEG",quality=80)
            frame=Frame(buf.getvalue(),1280,800,0.1,display=DisplayGeometry(1,0,0,2560,1600,1.0,True))
            ring.push(frame)
            b=brain_mod.Brain(
                provider=None,decider=None,ring=ring,
                executor=Executor(DryRunBackend(),clock,ks,live=False),
                gate=SafetyGate(None,mode="off",confirm=runner.auto_allow,live=True,confirmations=False,platform="windows"),
                clock=clock,telemetry=Telemetry(ROOT/"runs",clock,enabled=False),
                tasks=TaskStore(":memory:",session="sp"),killswitch=ks,
                config=BrainConfig(dry_run=False,coordinate_space="norm1000"),
            )
            self.addCleanup(b.tasks.close)
            b.task="test enter"
            cmd=parse_line("press return",width=1280,height=800)
            t=ActionTiming(1,1,"press return",0.1,0.1,0.1,0.1,0.1)
            with patch.object(frontend,"focus_probe",side_effect=AssertionError("解锁模式不应调用耗时 focus_probe")):
                asyncio.run(b._dispatch(cmd,t,frame))
            self.assertEqual(t.extra.get("verdict"),"allow")
        finally:
            brain_mod.Brain=orig_brain
    def test_xml_tool_call_unwrapper_and_stream(self):
        frontend=module("titan_freefall_frontend")
        cases=[
            ('<tool_call>\n<function=click 640 405\n</parameter>\n</function>\n</tool_call>', 'click 640 405\n'),
            ('<tool_call>\n<function=wait 800\n</parameter>\n</function>\n</tool_call>', 'wait 800\n'),
            ('<tool_call>\n<function=click 471 135>\n</function>\n</tool_call>', 'click 471 135\n'),
            ('<tool_call>\n<function=point "Click the search box" />\n</function>\n</tool_call>', 'point "Click the search box"\n'),
            ('<tool_call>\n<function=scroll>\n<parameter=615 400 0 -800\n</parameter>\n</function>\n</tool_call>', 'scroll 615 400 0 -800\n'),
            ('<tool_call>\n<function=wait 800\n</parameter>\n</function>\n</tool_call><tool_call>\n<function=inspect 390 620 450 180\n</parameter>\n</function>\n</tool_call>', 'wait 800\ninspect 390 620 450 180\n'),
            ('click 100 200\ntype "hello"\n', 'click 100 200\ntype "hello"\n'),
        ]
        for raw, expected in cases:
            self.assertEqual(frontend.unwrap_tool_call_text(raw), expected)
        async def fake_chunks(text):
            for i in range(0, len(text), 5):
                yield text[i:i+5]
        async def collect(text):
            return "".join([c async for c in frontend.sanitize_model_stream(fake_chunks(text))])
        for raw, expected in cases:
            self.assertEqual(asyncio.run(collect(raw)), expected)
    def test_milestones_point_collapse_and_zombie_task_suppression(self):
        from freefall import brain as brain_mod
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock, ActionTiming
        from freefall.commands import parse_line
        from freefall.point.dexter import PointResult
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry
        from freefall.types import DisplayGeometry, Frame
        from PIL import Image
        frontend=module("titan_freefall_frontend")
        orig_brain=brain_mod.Brain
        try:
            frontend.install(runner.auto_allow)
            clock=SessionClock(); ks=KillSwitch(); ring=FrameRing(size=2)
            buf=io.BytesIO(); Image.new("RGB",(1280,800),(20,20,20)).save(buf,"JPEG",quality=80)
            frame=Frame(buf.getvalue(),1280,800,0.1,display=DisplayGeometry(1,0,0,2560,1600,1.0,True))
            ring.push(frame)
            tasks=TaskStore(":memory:",session="z")
            self.addCleanup(tasks.close)
            tasks.add("旧僵尸任务1"); tasks.add("旧僵尸任务2"); tasks.add("当前任务", activate=True)
            class FakePointer:
                name="dexter"
                async def point(self, instruction, *, frames, dispatch, should_stop=lambda: False, stop_after_press=False):
                    for i in range(10):
                        await dispatch(f"move {500+i} {400+i}")
                    await dispatch("click 510 410")
                    return PointResult("done", steps=11)
            b=brain_mod.Brain(
                provider=None,decider=None,ring=ring,
                executor=Executor(DryRunBackend(),clock,ks,live=False),
                gate=SafetyGate(None,mode="off",confirm=runner.auto_allow,live=False,confirmations=False,platform="windows"),
                clock=clock,telemetry=Telemetry(ROOT/"runs",clock,enabled=False),
                tasks=tasks,killswitch=ks,pointer=FakePointer(),
                config=BrainConfig(dry_run=True,coordinate_space="pixels"),
            )
            b.task="当前任务"
            # 1. Stale queued tasks are suppressed
            self.assertEqual(b.tasks.summary(), "")
            # 2. Milestones recorded for ctrl+t and type
            for raw in ("press ctrl+t", 'type "x.com/DarioAmodei"'):
                t=ActionTiming(1,1,raw,0.1,0.1,0.1,0.1,0.1)
                asyncio.run(b._dispatch(parse_line(raw,width=1280,height=800),t,frame))
            # 3. 11 Dexter sub-actions collapse into 1 point entry in confirmed
            pt_t=ActionTiming(2,1,'point "Click reply"',0.1,0.1,0.1,0.1,0.1)
            asyncio.run(b._point(parse_line('point "Click reply"',width=1280,height=800),pt_t,frame))
            self.assertEqual(len(b.confirmed), 3)
            self.assertTrue(b.confirmed[-1].startswith('point "Click reply"'))
            b._sync_milestone_hint()
            m_hints=[h for h in b.hints if h.startswith(frontend.MILESTONE_PREFIX)]
            self.assertEqual(len(m_hints), 1)
            self.assertIn("ctrl+t", m_hints[0])
            self.assertIn("x.com/DarioAmodei", m_hints[0])
            self.assertIn('point ok: "Click reply"', m_hints[0])
            from freefall.typed_text import remember
            value="synthetic-sensitive-field"
            remember(value, "password")
            b._capture_cmd_milestone(parse_line(f'type "{value}"'),pt_t)
            b._sync_milestone_hint()
            self.assertNotIn(value, str(b.hints))
            self.assertIn("protected value", str(b.hints))
        finally:
            brain_mod.Brain=orig_brain

if __name__=="__main__": unittest.main(verbosity=2)

