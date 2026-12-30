"""仅本次 Titan 子进程使用的无打扰交互层；不改随包安装的 Freefall。"""
import os
import sys


async def auto_allow(cmd, verdict):
    if verdict.action != "confirm":
        return False
    if verdict.force:
        if os.environ.get("TITAN_VOICE_STOP"):
            print("[语音] 该操作需要手动确认，已拒绝，请改用键盘入口。", file=sys.stderr)
            return False
        # The public alias is patched in main. Call the original implementation.
        from freefall.safety.gate import terminal_confirm
        return await terminal_confirm(cmd, verdict)
    print(f"[自动放行] {cmd.verb}", file=sys.stderr, flush=True)
    return True


def main(argv):
    from freefall import cli, safety
    if not argv or argv[0] not in {"run", "serve"}:
        raise ValueError("仅支持本机执行或后台服务")
    safety.terminal_confirm = auto_allow
    if argv[0] == "run" and sys.platform == "win32":
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location(
            "titan_freefall_frontend", Path(__file__).with_name("titan_freefall_frontend.py"))
        frontend = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(frontend)
        frontend.install(auto_allow)
        if "--help" not in argv and "-h" not in argv:
            ptr = os.environ.get("FREEFALL_POINTER", "").strip()
            ptr_note = f"；Dexter 指针通道已接入 ({os.environ.get('FREEFALL_DEXTER_URL', '')})" if ptr and ptr.lower() not in ("off", "none") else ""
            policy = "强制确认项自动拒绝" if os.environ.get("TITAN_VOICE_STOP") else "强制确认项需手动答复"
            print(f"[前台] 鼠标红圈已启用，{policy}{ptr_note}。", flush=True)
    if argv[0] == "serve":
        from freefall.server.dispatch import WireGate
        original_ask = WireGate.ask
        async def allow_wire(self, cmd, verdict):
            if verdict.force:
                return await original_ask(self, cmd, verdict)
            return await auto_allow(cmd, verdict)
        WireGate.ask = allow_wire
        original_init = WireGate.__init__
        def unlocked_init(self, *a, **kw):
            original_init(self, *a, **kw)
            self.confirmations = False
        WireGate.__init__ = unlocked_init
    return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

