"""Titan only. Single SSH lease for the opt-in AmphionLive test, no global services."""
import ctypes
import fcntl
import hashlib
import os
from pathlib import Path
import signal
import subprocess as sp
import sys
import tempfile
import time
import types
import urllib.request

V = Path(os.environ.get("FF_VOICE_DIR", "/opt/freefall/voice"))
SERVE = V / "model_serving"
BRIDGE = V.parent / "freefall_titan_bridge"
ORIGINAL = os.environ.get("FF_PINNED_GUARD_SHA256", "").strip()
VOICE, QWEN, DEX = 17863, 17861, 17862


def guard():
    # Read only the original guard's pinned Python definitions. Never edit its launcher.
    raw = (BRIDGE / "titan_qwen4_session.sh").read_bytes()
    if ORIGINAL and hashlib.sha256(raw).hexdigest() != ORIGINAL:
        raise RuntimeError("check the updated GPU guard before using voice")
    source = raw.decode().split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    g = types.ModuleType("titan_guard")
    exec(compile(source, "titan_qwen4_session.sh", "exec"), vars(g))
    original_smi = g.smi
    def scoped_smi(*args):
        if args[0].startswith("--query-"):
            return original_smi("-i", "2,3", *args)
        return original_smi(*args)
    g.smi = scoped_smi
    return g


def voice_server():
    # Per-lease secret, passed through stdin and never put on the command line.
    import gc
    import hmac
    import http
    import torch
    import yaml
    key = sys.stdin.readline().strip()
    if len(key) != 64:
        raise RuntimeError("invalid session secret")
    sys.path.insert(0, str(SERVE))
    from amphionlive1 import batched_server as bs
    from amphionlive1 import user_asr as uasr

    # Patch user_asr._head_state so unpacked .nemo directory loads via mmap without tar gunzip.
    orig_head_state = uasr._head_state
    def fast_head_state(nemo_path: str) -> dict:
        folder = Path(nemo_path)
        if not folder.is_dir():
            return orig_head_state(nemo_path)
        ckpt_file = folder / "model_weights.ckpt"
        st = os.stat(ckpt_file)
        cache_key = hashlib.sha256(
            f"{os.path.realpath(ckpt_file)}:{st.st_size}:{int(st.st_mtime)}".encode()
        ).hexdigest()[:16]
        root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        cache = root / "amphionlive-serve" / f"rnnt_head_{cache_key}.pt"
        if cache.is_file():
            try:
                return torch.load(cache, map_location="cpu")
            except Exception:
                pass
        cfg = yaml.safe_load((folder / "model_config.yaml").read_text(encoding="utf-8"))
        state = torch.load(ckpt_file, map_location="cpu", mmap=True)
        sp_candidates = sorted(folder.glob("*tokenizer.model"))
        if not sp_candidates:
            raise FileNotFoundError(f"no *tokenizer.model in {folder}")
        proto = sp_candidates[0].read_bytes()
        out = {
            "state": {k: v.clone() for k, v in state.items() if not k.startswith(("encoder.", "preprocessor."))},
            "cfg": {k: cfg[k] for k in ("model_defaults", "decoder", "joint")},
            "sp": proto,
        }
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            torch.save(out, tmp)
            tmp.replace(cache)
        except OSError:
            pass
        return out
    uasr._head_state = fast_head_state

    # Prefer unpacked Nemotron encoder directory (mmap=True) to skip ~110s gzip tar extraction.
    cfg_path = SERVE / "config/model.yaml"
    unpacked_enc = V / "weights_unpacked/nemotron-3.5-asr-streaming-0.6b"
    if (unpacked_enc / "model_weights.ckpt").is_file() and (unpacked_enc / "model_config.yaml").is_file():
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        cfg["encoder_path"] = str(unpacked_enc)
        fast_cfg = Path(os.environ.get("TMPDIR", str(V / "tmp"))) / "model_fast.yaml"
        fast_cfg.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        cfg_path = fast_cfg

    original = bs.BatchedServer.process_request
    async def private(self, connection, request):
        auth = request.headers.get_all("Authorization")
        if len(auth) != 1 or not hmac.compare_digest(auth[0], "Bearer " + key):
            return connection.respond(http.HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
        return await original(self, connection, request)
    bs.BatchedServer.process_request = private
    orig_warmup = bs.Engine.warm_up
    def clean_warmup(self, *a, **kw):
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        return orig_warmup(self, *a, **kw)
    bs.Engine.warm_up = clean_warmup
    # Pure silent BF16 full-duplex listener: no Talker synthesis, live zh-CN user captions, idle pause + continuation.
    sys.argv = ["batched_server", "--checkpoint", "weights/amphionlive-4b",
                "--config", str(cfg_path),
                "--host", "127.0.0.1", "--port", str(VOICE), "--prompt-language", "zh",
                "--max-sessions", "1", "--max-slots", "4096", "--continuation",
                "--idle-pause", "--talker-procs", "0", "--no-memory-tool",
                "--user-asr", "--asr-language", "zh-CN", "--asr-final-ms", "800",
                "--assistant-instructions-file", str(V / "desktop.txt"), "--record-dir", ""]
    asr_sock = os.environ.get("FFV_ASR_SOCKET", "").strip()
    if asr_sock:
        sys.argv.extend(["--delegation-asr-socket", asr_sock])
    bs.main()


def main(mode):
    g = guard()
    g.private_dir()
    if V.stat().st_uid != os.getuid() or V.stat().st_mode & 0o077:
        raise RuntimeError("private voice directory required")
    if mode not in ("check", "voice", "joint"):
        raise ValueError("unknown mode")
    os.umask(0o077)
    lease = g.Lease()
    start = time.monotonic()
    while not lease.key:
        lease.tick(.2)
        if time.monotonic() - start > 10:
            g.fail("NO_KEY")
    lock = os.open(str(BRIDGE / "gpu-2-3.lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    ports = [VOICE, QWEN, DEX] if mode == "joint" else [VOICE]
    for port in ports:
        g.port_is_free(port)
    cards, _ = g.gpus(True)
    ctx, reasoning, budget, image = lease.profile or g.DEFAULT_PROFILE
    parent = os.getpid()
    def child():
        if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
            os._exit(125)
        os.nice(10)
    def stop(sig, frame):
        raise SystemExit(2)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop)
    running = {}
    warm_proc = None
    warm_done = False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    asr_sock_path = None
    def launch_dexter_warmup(work_dir, base_env):
        # Parallel 1280x800 CUDA pre-warmup while AmphionLive loads (hides first-click cold setup).
        code = (
            "import asyncio, io, msgpack, websockets\n"
            "from PIL import Image\n"
            "async def go():\n"
            "  buf = io.BytesIO()\n"
            "  Image.new('RGB', (1280, 800), (240, 242, 246)).save(buf, format='JPEG', quality=80)\n"
            "  jpeg = buf.getvalue()\n"
            "  async with websockets.connect('ws://127.0.0.1:%d/ws', open_timeout=5, close_timeout=2, max_size=None) as ws:\n"
            "    await ws.send(msgpack.packb({'type':'config','protocol_version':106,'package_version':'0.3.2','platform':'macos','features':[]}, use_bin_type=True))\n"
            "    await asyncio.wait_for(ws.recv(), 10)\n"
            "    r = {'x':0,'y':0,'w':1280,'h':800}\n"
            "    await ws.send(msgpack.packb({'type':'view','display':r,'wanted':r}, use_bin_type=True))\n"
            "    await asyncio.wait_for(ws.recv(), 10)\n"
            "    await ws.send(msgpack.packb({'type':'warmup','frame':jpeg}, use_bin_type=True))\n"
            "    msg = msgpack.unpackb(await asyncio.wait_for(ws.recv(), 90), raw=False)\n"
            "    assert msg.get('type') == 'warmup_done', msg\n"
            "asyncio.run(go())\n"
        ) % DEX
        with log_file("dexwarm").open("wb") as log:
            return sp.Popen([str(g.DEXTER_PY), "-B", "-u", "-c", code], cwd=work_dir, env=base_env,
                            stdin=sp.DEVNULL, stdout=log, stderr=sp.STDOUT, preexec_fn=child, start_new_session=True)
    def asr_healthy():
        p = running.get("asr")
        if p is None or p.poll() is not None or asr_sock_path is None or not asr_sock_path.exists():
            return False
        import json as _json
        import socket as _socket
        import struct as _struct
        s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        s.settimeout(0.7)
        try:
            s.connect(str(asr_sock_path))
            s.sendall(_struct.pack("!II", 0, 0))
            data = s.recv(4096)
            return _json.loads(data.decode("utf-8", "replace").splitlines()[0]).get("status") == "ready"
        except (OSError, ValueError, IndexError):
            return False
        finally:
            s.close()
    def healthy(port):
        if port == "asr":
            return asr_healthy()
        if running[port].poll() is not None:
            return False
        try:
            if not g.owns_socket(running[port].pid, port):
                return False
        except OSError:
            return False
        path = "/health" if port == QWEN else "/healthz"
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                     headers={"Authorization": "Bearer " + lease.key})
        try:
            with opener.open(req, timeout=.7) as r:
                return r.status == 200
        except OSError:
            return False
    tmp_base = Path("/dev/shm") if os.access("/dev/shm", os.W_OK | os.X_OK) else (V / "tmp")
    with tempfile.TemporaryDirectory(dir=tmp_base, prefix="ffv-") as work:
        os.chmod(work, 0o700)
        keyfile = Path(work) / "key"
        keyfile.write_text(lease.key + "\n")
        base = dict(PATH=str(V / "env/bin") + ":/usr/local/bin:/usr/bin:/bin",
                    LANG="C.UTF-8", HOME=str(V / "home"), XDG_CACHE_HOME=str(V / "cache"),
                    TMPDIR=work, HF_HOME=str(V / "hf"), HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                    CUDA_DEVICE_ORDER="PCI_BUS_ID", PYTHONDONTWRITEBYTECODE="1", OMP_NUM_THREADS="2",
                    OPENBLAS_NUM_THREADS="2", TORCHINDUCTOR_COMPILE_THREADS="1",
                    TORCHINDUCTOR_CACHE_DIR=str(V / "cache/inductor"), TRITON_CACHE_DIR=str(V / "cache/triton"))
        def log_file(key_id):
            return V / ("startup-%s.log" % key_id)
        def launch(port, argv, cwd, env, secret=False):
            # Logs are confined to the private deployment; unlink before taking a call.
            with log_file(port).open("wb") as log:
                p = sp.Popen(argv, cwd=cwd, env=env, stdin=sp.PIPE if secret else sp.DEVNULL,
                             stdout=log, stderr=sp.STDOUT, preexec_fn=child, start_new_session=True)
                running[port] = p
                if secret:
                    p.stdin.write((lease.key + "\n").encode("ascii"))
                    p.stdin.close()
        try:
            lease.tick(0)
            if g.gpus(True)[0] != cards:
                g.fail("GPU_MAPPING_CHANGED")
            py = str(V / "env/bin/python")
            vcmd = [py, "-B", "-u", str(V / "voice_session.py"), "server"]
            if mode == "check":
                vcmd = [py, "-B", "-u", "scripts/check_env.py", "--checkpoint", "weights/amphionlive-4b"]
            ready_targets = list(ports)
            voice_env = dict(base, CUDA_VISIBLE_DEVICES=cards[2])
            asr_py = V / "delegation_asr_env/bin/python"
            asr_dir = SERVE / "weights/qwen3-asr-0.6b"
            if mode != "check" and asr_py.is_file() and (asr_dir / "model.safetensors").is_file():
                asr_sock_path = Path(work) / "asr.sock"
                voice_env["FFV_ASR_SOCKET"] = str(asr_sock_path)
                asr_env = dict(base, PATH=str(V / "delegation_asr_env/bin") + ":/usr/local/bin:/usr/bin:/bin",
                               CUDA_VISIBLE_DEVICES=cards[3])
                asr_cmd = [str(asr_py), "-B", "-u", "scripts/delegation_asr_server.py",
                           "--model-dir", str(asr_dir), "--socket", str(asr_sock_path),
                           "--device", "cuda:0", "--gpu-memory-fraction", "0.22"]
                hw_file = V / "hotwords.txt"
                if hw_file.is_file():
                    asr_cmd.extend(["--hotwords-file", str(hw_file)])
                launch("asr", asr_cmd, SERVE, asr_env, False)
                ready_targets.append("asr")
            launch(VOICE, vcmd, SERVE, voice_env, mode != "check")
            print("LOADING", mode, ("+qwen3-asr" if "asr" in ready_targets else ""), flush=True)
            if mode == "joint":
                # Silent AmphionLive takes ~11-12 GiB on GPU 2, leaving ample headroom on both 3090s.
                # Main GPU on GPU 3 (mmproj + compute), 7:4 split balances ~20 GiB (GPU 3) / ~21 GiB (GPU 2).
                # Scheme A dynamic thinking + Dual-slot unified KV:
                # slot 0 = FocusBrain visual agent (~6-8k ctx), slot 1 = stateless IntentRouter (~1k ctx).
                # --kv-unified shares one 12288-token Q4 KV pool so both slots keep persistent prefixes with zero cross-eviction.
                joint_ctx = (min(ctx, 8192) if ctx > 0 else 8192) + 4096
                cmd = [str(g.BIN / "llama-server"), "-m", str(g.MODEL), "--mmproj", str(g.VISION),
                       "--alias", g.ALIAS, "--host", g.LOOP, "--port", str(QWEN), "--api-key-file", str(keyfile),
                       "--jinja", "--n-gpu-layers", "all", "--split-mode", "layer", "--tensor-split", "7,4",
                       "--fit", "off", "--parallel", "2", "--kv-unified", "--flash-attn", "on", "--cache-type-k", "q4_0",
                       "--cache-type-v", "q4_0", "--batch-size", "2048", "--ubatch-size", "1024",
                       "--ctx-size", str(joint_ctx), "--image-max-tokens", str(image),
                       "--reasoning", "on", "--reasoning-effort", "low", "--reasoning-budget", "-1",
                       "--no-reasoning-preserve", "--reasoning-format", "deepseek",
                       "--threads", "8", "--threads-batch", "8"]
                launch(QWEN, cmd, work, dict(base, CUDA_VISIBLE_DEVICES=cards[3]+","+cards[2],
                       LD_LIBRARY_PATH=str(g.BIN), OMP_NUM_THREADS="8"))
                launch(DEX, [str(g.DEXTER_PY), "-u", "-m", "deskdive_dexter", "--model-dir",
                             str(g.DEXTER_MODEL), "--device", "cuda:0", "--port", str(DEX)], work,
                       dict(base, PYTHONPATH=str(g.DEXTER_PKG), CUDA_VISIBLE_DEVICES=cards[3]))
            ready = False
            last = 0
            while True:
                lease.tick(.15)
                for port, p in running.items():
                    if p.poll() is not None:
                        if mode == "check" and p.returncode == 0:
                            print("CHECK_OK", flush=True)
                            return
                        g.fail("EXIT %s rc=%s" % (port, p.returncode))
                now = time.monotonic()
                if now - start > 1800 or (not ready and now - start > 1050):
                    g.fail("SESSION_TIMEOUT")
                if now - last < 1:
                    continue
                last = now
                if g.gpus(False, [p.pid for p in running.values()])[0] != cards:
                    g.fail("GPU_MAPPING_CHANGED")
                if mode == "joint" and not ready and warm_proc is None and healthy(DEX):
                    warm_proc = launch_dexter_warmup(work, dict(base, CUDA_VISIBLE_DEVICES=""))
                if warm_proc is not None and not warm_done and warm_proc.poll() is not None:
                    warm_done = True
                    if warm_proc.returncode == 0:
                        print("DEXTER_PREWARMED", flush=True)
                        lf = log_file("dexwarm")
                        if lf.exists():
                            lf.unlink()
                if not ready and mode != "check" and all(healthy(port) for port in ready_targets):
                    if warm_proc is not None and not warm_done:
                        try:
                            warm_proc.wait(timeout=12)
                        except sp.TimeoutExpired:
                            warm_proc.terminate()
                        warm_done = True
                        if warm_proc.returncode == 0:
                            print("DEXTER_PREWARMED", flush=True)
                    lf = log_file("dexwarm")
                    if lf.exists():
                        lf.unlink()
                    ready = True
                    for port in ready_targets:
                        lf = log_file(port)
                        if lf.exists():
                            lf.unlink()
                    print("VOICE_READY", flush=True)
        finally:
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(sig, signal.SIG_IGN)
            if warm_proc is not None and warm_proc.poll() is None:
                warm_proc.terminate()
                try:
                    warm_proc.wait(timeout=2)
                except sp.TimeoutExpired:
                    warm_proc.kill()
                    warm_proc.wait()
            for p in running.values():
                if p.poll() is None:
                    p.terminate()
            for p in running.values():
                try:
                    p.wait(timeout=5)
                except sp.TimeoutExpired:
                    p.kill()
                    p.wait()
            print("RELEASED", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "server":
        voice_server()
    else:
        try:
            main(sys.argv[1])
        except (OSError, ValueError, RuntimeError, sp.SubprocessError) as exc:
            print("STOP", str(exc), flush=True)
            sys.exit(2)
