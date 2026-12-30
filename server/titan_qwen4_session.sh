#!/usr/bin/env bash
# Titan lab: local-only model (+ optional Dexter-1 pointer lane with startup pre-warm), one foreground session.
set -eu
# -c deliberately preserves stdin for the session lease.
exec python3 -I -B -u -c "$(cat <<'PY'
import collections, csv, ctypes, fcntl, json, os, pathlib, re, select, signal, socket, stat
import subprocess as sp, sys, tempfile, time, urllib.request

ROOT = pathlib.Path(os.environ.get("FF_SERVER_ROOT", "/opt/freefall"))
BIN = ROOT / "llama_bin/bin"
MODEL = ROOT / "weights/q4_llm/q4_moe_q4km.gguf"
VISION = ROOT / "weights/q4_llm/q4_mmproj_bf16.gguf"
DEXTER_PY = ROOT / "env_dexter313/bin/python"
DEXTER_PKG = ROOT / "deskdive_dexter/engine/dexter"
DEXTER_MODEL = ROOT / "weights/dexter_1_0.8b"
RUNTIME = ROOT / "freefall_titan_bridge"
ALIAS = "qwen4-35b-a3b"
TARGET = {2, 3}
DEXTER_GPU = 3
XORG_STOP_SM = 10
IDLE_MAX_MEM_MIB = 64
IDLE_JITTER_UTIL_MAX = 5
IDLE_SMOOTH_SAMPLES = 3
IDLE_SMOOTH_DELAY_S = 0.25
PORT, LEASE, TTL, STARTUP = 17861, 60, 30*60, 240
LOOP = ".".join(("127", "0", "0", "1"))

DEXTER_PREWARM_CODE = r"""
import asyncio, io, sys, msgpack
from PIL import Image
from websockets.asyncio.client import connect

async def main(port):
    w, h = 1280, 800
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (24, 26, 32)).save(buf, "JPEG", quality=50)
    jpg = buf.getvalue()
    loop_host = ".".join(("127", "0", "0", "1"))
    async with connect(f"ws://{loop_host}:{port}/ws", compression=None, max_size=1<<20, open_timeout=8) as ws:
        await ws.send(msgpack.packb({"type": "config", "protocol_version": 106, "platform": "windows", "package_version": "titan-prewarm", "features": []}, use_bin_type=True))
        cfg = msgpack.unpackb(await ws.recv(), raw=False)
        if cfg.get("type") != "server_config":
            raise RuntimeError(f"unexpected {cfg.get('type')}")
        rect = {"x": 0, "y": 0, "w": w, "h": h}
        await ws.send(msgpack.packb({"type": "view", "display": rect, "wanted": rect}, use_bin_type=True))
        vr = msgpack.unpackb(await ws.recv(), raw=False)
        if vr.get("type") != "view_set":
            raise RuntimeError(f"view_refused: {vr}")
        await ws.send(msgpack.packb({"type": "warmup", "frame": jpg}, use_bin_type=True))
        wr = msgpack.unpackb(await ws.recv(), raw=False)
        if wr.get("type") != "warmup_done":
            raise RuntimeError(f"warmup failed: {wr}")

asyncio.run(main(int(sys.argv[1])))
"""

def fail(s): raise RuntimeError(s)
def note(s): print("QWEN4_" + s, file=sys.stderr, flush=True)

def smi(*args):
    p = sp.run(["/usr/bin/nvidia-smi", *args], stdout=sp.PIPE, stderr=sp.PIPE,
               timeout=5, check=True, encoding="ascii", errors="replace")
    return p.stdout.strip()

def _proc_comm(pid):
    try:
        return pathlib.Path("/proc/%d/comm" % pid).read_text().strip()
    except OSError:
        return ""

def _gpus_once(idle, own_pids):
    live = {}
    utils = {}
    rows = csv.reader(smi("--query-gpu=index,uuid,name,memory.used,memory.total,utilization.gpu,temperature.gpu",
                          "--format=csv,noheader,nounits").splitlines(), skipinitialspace=True)
    for idx, uid, name, used, total, util, temp in rows:
        idx = int(idx)
        if idx not in TARGET: continue
        used, total, util, temp = map(int, [used, total, util, temp])
        if not uid.startswith("GPU-") or "3090" not in name or total < 24000: fail("UNSUPPORTED_CARD")
        if temp >= 85: fail("HOT GPU%d" % idx)
        if idle and used > IDLE_MAX_MEM_MIB: fail("BUSY GPU%d" % idx)
        live[idx] = uid
        utils[idx] = util
    if set(live) != TARGET: fail("INCOMPLETE_GPU_INVENTORY")
    seen = set()
    for uid,pid in csv.reader(smi("--query-compute-apps=gpu_uuid,pid","--format=csv,noheader,nounits").splitlines(),skipinitialspace=True):
        if uid not in live.values(): continue
        if int(pid) not in own_pids: fail("OTHER_COMPUTE")
        seen.add(uid)
    pmon_rows = set()
    has_xorg = set()
    display_sm = collections.Counter()
    for line in smi("pmon","-i","2,3","-s","u","-c","1").splitlines():
        if line.lstrip().startswith("#") or not line.strip(): continue
        row = line.split()
        idx = int(row[0])
        if idx not in TARGET: continue
        pmon_rows.add(idx)
        if len(row)<4: fail("UNKNOWN_PMON")
        if row[1] == "-": continue
        pid = int(row[1])
        if pid in own_pids: continue
        if row[2] == "G" and _proc_comm(pid) == "Xorg":
            has_xorg.add(idx)
            reading = row[3]
            if reading != "-":
                if not reading.isascii() or not reading.isdigit() or not 0 <= int(reading) <= 100:
                    fail("DISPLAY_UNKNOWN GPU%d" % idx)
                display_sm[idx] += int(reading)
                if display_sm[idx] >= XORG_STOP_SM:
                    fail("DISPLAY_ACTIVE GPU%d SM=%d" % (idx,display_sm[idx]))
            continue
        fail("OTHER_GPU_CONTEXT GPU%d" % idx)
    if pmon_rows != TARGET: fail("INCOMPLETE_PMON")
    return live, seen, utils, has_xorg

def gpus(idle, own=None):
    own_pids = set()
    if own is not None:
        own_pids = {own} if isinstance(own, int) else {int(x) for x in own if x is not None}
    live, seen, utils, has_xorg = _gpus_once(idle, own_pids)
    if not idle:
        return live, seen
    nonzero = {idx: u for idx, u in utils.items() if u != 0}
    if not nonzero:
        return live, seen
    for idx, u in nonzero.items():
        if u > IDLE_JITTER_UTIL_MAX or idx not in has_xorg:
            fail("BUSY GPU%d" % idx)
    samples = {idx: [utils[idx]] for idx in TARGET}
    for _ in range(IDLE_SMOOTH_SAMPLES - 1):
        time.sleep(IDLE_SMOOTH_DELAY_S)
        live2, seen, utils2, has_xorg2 = _gpus_once(True, own_pids)
        if live2 != live:
            fail("GPU_MAPPING_CHANGED")
        for idx in TARGET:
            u2 = utils2[idx]
            samples[idx].append(u2)
            if u2 > IDLE_JITTER_UTIL_MAX or (u2 != 0 and idx not in has_xorg2):
                fail("BUSY GPU%d" % idx)
    for idx in sorted(nonzero):
        vals = samples[idx]
        if min(vals) > 0 and (sum(vals) / len(vals)) > 2.0:
            fail("BUSY GPU%d" % idx)
    note("IDLE_JITTER_OK " + ",".join("GPU%d=%s" % (k, samples[k]) for k in sorted(nonzero)))
    return live, seen

def port_is_free(port=PORT):
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        s.bind((LOOP,port))

def owns_socket(pid, port=PORT):
    sockets = set()
    for p in pathlib.Path("/proc/%d/fd" % pid).iterdir():
        try: sockets.add(os.readlink(str(p)))
        except FileNotFoundError: pass
    for line in pathlib.Path("/proc/net/tcp").read_text().splitlines()[1:]:
        f=line.split()
        if f[1] == "0100007F:%04X" % port and f[3]=="0A" and "socket:[%s]"%f[9] in sockets: return True
    return False

DEFAULT_PROFILE = (8192,"off",-1,1536)

def parse_profile(line):
    m=re.fullmatch(rb"PROFILE ([0-9]{1,7}) (on|off|auto) (-1|[0-9]{1,4}) ([0-9]{1,4})",line)
    if m is None: fail("INVALID_MODEL_PROFILE")
    ctx,mode,budget,image=m.groups()
    ctx,budget,image=map(int,(ctx,budget,image))
    if (ctx != 0 and not 1024 <= ctx <= 1048576) or not -1 <= budget <= 8192 or not 1 <= image <= 4096:
        fail("INVALID_MODEL_PROFILE")
    return ctx,mode.decode("ascii"),budget,image

class Lease:
    def __init__(self):
        self.buf=b""; self.key=None; self.profile=None; self.last=time.monotonic()
    def tick(self,wait=0):
        if select.select([0],[],[],wait)[0]:
            data=os.read(0,4096)
            if not data: fail("CLIENT_CLOSED")
            self.buf+=data
            if len(self.buf)>8192: fail("BAD_LEASE")
            while b"\n" in self.buf:
                line,self.buf=self.buf.split(b"\n",1)
                line=line.rstrip(b"\r")
                if self.key is None and self.profile is None and line.startswith(b"PROFILE "):
                    self.profile=parse_profile(line)
                elif self.key is None and re.fullmatch(b"KEY [a-f0-9]{64}",line):
                    self.key=line[4:].decode("ascii")
                elif self.key is None or line not in (b"HEARTBEAT", b"PING"): fail("BAD_LEASE")
                self.last=time.monotonic()
        if time.monotonic()-self.last>LEASE: fail("HEARTBEAT_TIMEOUT")

def private_dir():
    st=RUNTIME.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode&0o077:
        fail("GUARD_DIR_MUST_BE_PRIVATE_0700")

def parse_cli_args(argv):
    if len(argv)<2 or argv[1]!=str(PORT): fail("EXPECTED_PORT_17861")
    rest = list(argv[2:])
    if rest == ["--preflight"]:
        return "preflight", None
    dexter_port = None
    filtered = []
    i = 0
    while i < len(rest):
        if rest[i] == "--dexter":
            if i + 1 >= len(rest) or not rest[i+1].isdigit():
                fail("BAD_DEXTER_PORT")
            dexter_port = int(rest[i+1])
            if not (1024 <= dexter_port <= 65535) or dexter_port == PORT:
                fail("BAD_DEXTER_PORT")
            i += 2
        else:
            filtered.append(rest[i])
            i += 1
    if filtered not in ([], ["--heartbeat"]):
        fail("BAD_MODE")
    return "run", dexter_port

def main():
    mode, dexter_port = parse_cli_args(sys.argv)
    if mode == "preflight":
        gpus(True); port_is_free(PORT)
        print("QWEN4_PREFLIGHT_OK 2,3 (not reserved)"); return
    private_dir()
    os.umask(0o077)
    lease=Lease(); initial=time.monotonic()
    while lease.key is None:
        lease.tick(.2)
        if time.monotonic()-initial>10: fail("NO_KEY")
    lock=os.open(str(RUNTIME/"gpu-2-3.lock"),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError: fail("SESSION_ALREADY_IN_USE")
    ctx,reasoning,budget,image=lease.profile or DEFAULT_PROFILE
    cards,_=gpus(True); port_is_free(PORT)
    if dexter_port is not None:
        port_is_free(dexter_port)
        for path in [DEXTER_PY]:
            if not path.is_file(): fail("MISSING_DEXTER_ASSET "+path.name)
        for dpath in [DEXTER_PKG, DEXTER_MODEL]:
            if not dpath.is_dir(): fail("MISSING_DEXTER_ASSET "+dpath.name)
    for path in [BIN/"llama-server",MODEL,VISION]:
        if not path.is_file(): fail("MISSING_ASSET "+path.name)
    lease.tick(0)
    with tempfile.TemporaryDirectory(prefix="session-",dir=str(RUNTIME)) as work:
        key_file=pathlib.Path(work)/"inference.key"
        key_file.write_text(lease.key+"\n")
        base_env={k:v for k,v in os.environ.items() if not k.startswith(("LLAMA_ARG_","GGML_","CUDA_"))}
        env=dict(base_env, CUDA_DEVICE_ORDER="PCI_BUS_ID",
                 CUDA_VISIBLE_DEVICES=",".join(cards[i] for i in sorted(TARGET)),
                 LD_LIBRARY_PATH=str(BIN)+":"+base_env.get("LD_LIBRARY_PATH",""),
                 OMP_NUM_THREADS="8", TMPDIR=work)
        cmd=[str(BIN/"llama-server"),"-m",str(MODEL),"--mmproj",str(VISION),"--alias",ALIAS,
             "--host",LOOP,"--port",str(PORT),"--api-key-file",str(key_file),"--jinja",
             "--n-gpu-layers","all","--split-mode","layer","--fit","off","--parallel","1",
             "--flash-attn","on","--cache-type-k","f16","--cache-type-v","f16",
             "--batch-size","4096","--ubatch-size","2048",
             "--ctx-size",str(ctx),"--image-max-tokens",str(image),
             "--reasoning",reasoning,"--reasoning-budget",str(budget),
             "--threads","8","--threads-batch","8"]
        parent=os.getpid()
        def child_scope():
            if ctypes.CDLL(None).prctl(1,signal.SIGKILL,0,0,0)!=0 or os.getppid()!=parent: os._exit(125)
            os.nice(10)
        def stop(signum,frame): fail("SIGNAL_%d"%signum)
        for sig in (signal.SIGTERM,signal.SIGHUP,signal.SIGINT): signal.signal(sig,stop)
        cards2,_=gpus(True)
        if cards2!=cards: fail("GPU_MAPPING_CHANGED")
        lease.tick(0); port_is_free(PORT)
        if dexter_port is not None:
            port_is_free(dexter_port)
        with tempfile.TemporaryFile(dir=work) as log, tempfile.TemporaryFile(dir=work) as dlog:
            p=sp.Popen(cmd,cwd=work,env=env,stdin=sp.DEVNULL,stdout=log,stderr=log,preexec_fn=child_scope)
            dp=None
            warm_p=None
            if dexter_port is not None:
                denv=dict(base_env, CUDA_DEVICE_ORDER="PCI_BUS_ID",
                          CUDA_VISIBLE_DEVICES=cards[DEXTER_GPU],
                          PYTHONPATH=str(DEXTER_PKG), OMP_NUM_THREADS="2", TMPDIR=work)
                dcmd=[str(DEXTER_PY),"-u","-m","deskdive_dexter",
                      "--model-dir",str(DEXTER_MODEL),"--device","cuda:0","--port",str(dexter_port)]
                dp=sp.Popen(dcmd,cwd=work,env=denv,stdin=sp.DEVNULL,stdout=dlog,stderr=dlog,preexec_fn=child_scope)
            begin=time.monotonic(); next_check=begin; ready=False; dexter_ready=(dp is None); dexter_health=False
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                note("LOADING GPU2,3" + (" +DEXTER@GPU3" if dp is not None else ""))
                while True:
                    rc=p.poll()
                    if rc is not None:
                        if not ready:
                            content=os.pread(log.fileno(),min(os.fstat(log.fileno()).st_size,12288),
                                             max(0,os.fstat(log.fileno()).st_size-12288)).decode("utf8","replace")
                            tags=[s for s in ("out of memory","CUDA error","failed to load","invalid argument","unknown model architecture","error loading model","failed to bind") if s.lower() in content.lower()]
                            if tags: note("START_DIAG "+", ".join(tags))
                        fail("CHILD_EXIT %s"%rc)
                    if dp is not None:
                        drc=dp.poll()
                        if drc is not None:
                            if not dexter_ready:
                                dcontent=os.pread(dlog.fileno(),min(os.fstat(dlog.fileno()).st_size,8192),
                                                  max(0,os.fstat(dlog.fileno()).st_size-8192)).decode("utf8","replace")
                                dtags=[s for s in ("out of memory","CUDA error","Traceback","ModuleNotFoundError","Address already in use") if s.lower() in dcontent.lower()]
                                if dtags: note("DEXTER_DIAG "+", ".join(dtags))
                            fail("DEXTER_EXIT %s"%drc)
                    if warm_p is not None and not dexter_ready:
                        wrc = warm_p.poll()
                        if wrc is not None:
                            warm_p = None
                            dexter_ready = True
                            tag = "DEXTER_READY %d (prewarmed)" if wrc == 0 else "DEXTER_READY %d (prewarm_rc=%d)" % (dexter_port, wrc)
                            print((tag % dexter_port) if wrc == 0 else tag, file=sys.stderr, flush=True)
                    lease.tick(.15)
                    now=time.monotonic()
                    if now-begin>TTL: fail("SESSION_TIME_LIMIT")
                    if not ready and now-begin>STARTUP: fail("STARTUP_TIMEOUT")
                    if now>=next_check:
                        own_pids={p.pid} | ({dp.pid} if dp is not None else set())
                        live,seen=gpus(False,own_pids)
                        if live!=cards: fail("GPU_MAPPING_CHANGED")
                        next_check=time.monotonic()+1.0 if not ready else time.monotonic()+1.5
                        if not dexter_health and dp is not None and owns_socket(dp.pid, dexter_port):
                            try:
                                with opener.open("http://%s:%d/healthz"%(LOOP,dexter_port), timeout=1) as r:
                                    if r.status == 200 and b"ok" in r.read(64):
                                        dexter_health = True
                                        # Pre-warm CUDA kernels in parallel with llama-server loading.
                                        wenv = dict(base_env, CUDA_VISIBLE_DEVICES="", TMPDIR=work)
                                        warm_p = sp.Popen([str(DEXTER_PY), "-I", "-B", "-c", DEXTER_PREWARM_CODE, str(dexter_port)],
                                                          cwd=work, env=wenv, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
                                                          preexec_fn=child_scope)
                            except (OSError, ValueError):
                                pass
                        if not ready and dexter_ready and set(live.values())==seen and owns_socket(p.pid, PORT):
                            req=urllib.request.Request("http://%s:%d/v1/models"%(LOOP,PORT),
                                                       headers={"Authorization":"Bearer "+lease.key})
                            try:
                                with opener.open(req,timeout=1) as r: obj=json.loads(r.read(131072))
                                healthy=any(m.get("id")==ALIAS for m in obj.get("data",[]))
                                req.full_url="http://%s:%d/health"%(LOOP,PORT)
                                with opener.open(req,timeout=1) as r: healthy=healthy and json.loads(r.read(8192)).get("status")=="ok"
                            except (OSError,ValueError): healthy=False
                            if healthy:
                                ready=True; print("QWEN4_READY %d"%PORT,flush=True)
            finally:
                for child in (warm_p, dp, p):
                    if child is not None and child.poll() is None:
                        child.terminate()
                for child in (warm_p, dp, p):
                    if child is not None and child.poll() is None:
                        try: child.wait(timeout=6)
                        except sp.TimeoutExpired: child.kill(); child.wait()
                note("STOPPED_OWN_CHILD")
if __name__=="__main__":
    try: main()
    except (OSError,ValueError,RuntimeError,sp.SubprocessError) as e:
        note("STOP "+str(e));sys.exit(2)
PY
)" "$@"
