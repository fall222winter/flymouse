"""用户视角的 Titan 选项回归；真实 CLI，临时工作副本，绝不启动 SSH、GPU 或键鼠。"""
from contextlib import redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import io
import os
import shutil
import subprocess
import sys
import tomllib
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
TITAN_DIR = ROOT / "titan"
PY = ROOT / "app" / "brain" / "python" / "python.exe"


class TitanOptionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.file = self.base / "titan_launch.toml"
        for name in ("freefall_titan_client.py", "titan_freefall_runner.py", "freefall_titan.toml", "titan_launch.toml"):
            shutil.copy2(TITAN_DIR / name, self.base / name)

    def command(self, *args, stdin=""):
        # Only settings and menu management: keep the isolated staging copy's production config untouched.
        self.assertIn(args[1], ("settings", "menu"))
        self.assertEqual(args[0], "--mode")
        return subprocess.run([str(PY), "-I", "-B", "-u", "-X", "utf8", str(self.base/"freefall_titan_client.py"), *args],
                              cwd=self.base, input=stdin, capture_output=True, encoding="utf-8", timeout=12)

    def menu(self, *lines):
        return self.command("--mode", "menu", stdin="\n".join((*lines, "0", "")))

    def saved(self):
        return tomllib.loads(self.file.read_text(encoding="utf-8-sig"))

    def test_limits_and_modes(self):
        for args in [("--ctx-size","0","--reasoning","auto","--reasoning-budget","-1","--image-max-tokens","1","--front-steps","1"),
                     ("--ctx-size","1048576","--reasoning","on","--reasoning-budget","8192","--image-max-tokens","4096","--front-steps","200"),
                     ("--ctx-size","1024","--reasoning","off","--reasoning-budget","0")]:
            with self.subTest(args=args):
                r=self.command("--mode","settings",*args)
                self.assertEqual(r.returncode,0,(r.stderr,r.stdout))
                self.assertIn(args[1],r.stdout)

    def test_invalid_values_fail_before_network(self):
        cases={"--ctx-size":["-1","1023","1048577"], "--reasoning":["sometimes","off --parallel 9"],
               "--reasoning-budget":["-2","8193"], "--image-max-tokens":["0","4097"],
               "--front-steps":["0","201"], "--unknown-server-option":["on"]}
        for name, vals in cases.items():
            for val in vals:
                with self.subTest(name=name,val=val):
                    r=self.command("--mode","settings",name,val)
                    self.assertNotEqual(r.returncode,0,(r.stdout,r.stderr))

    def test_steps_persist_and_reject_out_of_range(self):
        for val,expected in [("200",200),("201",200),("0",200),("1",1)]:
            with self.subTest(val=val):
                r=self.menu("6",val)
                self.assertEqual(r.returncode,0,(r.stdout,r.stderr))
                self.assertEqual(self.saved()["front_steps"],expected)

    def test_model_menu_persists_all_and_is_atomic(self):
        r=self.menu("9","1048576","auto","512","256")
        self.assertEqual(r.returncode,0,(r.stdout,r.stderr))
        for k,v in {"ctx_size":1048576,"reasoning":"auto","reasoning_budget":512,"image_max_tokens":256}.items():
            self.assertEqual(self.saved()[k],v)
        before=self.file.read_bytes()
        r=self.menu("9","32768","on","128","4097")
        self.assertEqual(r.returncode,0,(r.stdout,r.stderr))
        self.assertEqual(self.file.read_bytes(),before)
        r=self.command("--mode","settings")
        for s in ("1048576","auto","512","256"):
            self.assertIn(s,r.stdout)

    def test_retry_only_after_failed_acquire_and_not_after_actions(self):
        unique="_freefall_retry_test_"+uuid.uuid4().hex
        spec=spec_from_file_location(unique,self.base/"freefall_titan_client.py")
        app=module_from_spec(spec)
        sys.modules[unique]=app
        self.addCleanup(sys.modules.pop,unique,None)
        spec.loader.exec_module(app)
        # Buffer a background task, explicitly change to preview, then retry it.
        # A failure after UI execution began must not replay it, even on explicit /重试.
        with patch.object(app.Workspace,"get",side_effect=[RuntimeError("DISPLAY_ACTIVE"),object()]) as acquire, \
             patch.object(app,"execute",side_effect=RuntimeError("task stopped mid-operation")) as execute, \
             patch("builtins.input",side_effect=["3","notepad","读取测试窗口","2","/重试","/重试","0"]),redirect_stdout(io.StringIO()):
            self.assertEqual(app.workspace_menu(17861,None),0)
        self.assertEqual(acquire.call_count,2)
        self.assertEqual(execute.call_count,1)
        self.assertEqual(execute.call_args.args[:2],("background","读取测试窗口"))
        self.assertEqual(execute.call_args.kwargs["app"],"notepad")

    def test_gpu_busy_no_model_or_desktop_and_profile_not_in_shell(self):
        # The fake SSH process emits the actual Titan stop code without a READY.
        # No real network, model adapter, desktop capture, or subprocess can run here.
        key="1"*64
        unique="_freefall_test_"+uuid.uuid4().hex
        spec=spec_from_file_location(unique,self.base/"freefall_titan_client.py")
        app=module_from_spec(spec)
        sys.modules[unique]=app
        self.addCleanup(sys.modules.pop,unique,None)
        spec.loader.exec_module(app)
        writes=[]
        class Input:
            def write(self,b): writes.append(bytes(b)); return len(b)
            def flush(self): pass
            def close(self): pass
        class FakeSSH:
            stdin=Input()
            stdout=io.BytesIO(b"QWEN4_LOADING GPU2,3\nQWEN4_STOPPED_OWN_CHILD\nQWEN4_STOP DISPLAY_ACTIVE\n")
            def wait(self,timeout=None): return 2
            def poll(self): return 2
        out=io.StringIO()
        with patch.object(app,"check"), patch.object(app,"models") as models, patch.object(app,"execute") as execute, \
             patch.object(app.subprocess,"Popen",return_value=FakeSSH()) as spawn, redirect_stdout(out):
            with self.assertRaises(RuntimeError):
                with app.session(17861,key): self.fail("未 READY 不得进入执行分支")
        models.assert_not_called()
        execute.assert_not_called()
        self.assertIn("DISPLAY_ACTIVE",out.getvalue())
        self.assertTrue(any(c in out.getvalue() for c in ("显示","桌面","图形")))
        self.assertEqual(spawn.call_count,1)
        cmd=spawn.call_args.args[0]
        self.assertNotIn(key," ".join(cmd))
        self.assertNotIn("PROFILE"," ".join(cmd))
        self.assertRegex(b"".join(writes).decode("ascii"),r"^PROFILE 8192 off -1 1536\nKEY "+key+r"\n")

if __name__=="__main__": unittest.main(verbosity=2)
