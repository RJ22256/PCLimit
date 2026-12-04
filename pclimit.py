"""
PCLimit - control your PC's FPS cap from your phone.

PC side: a small desktop app (PCLimit.exe) that runs a server on your
local network. Phone side: the PCLimit Android app, or any phone browser.

The cap is applied through the NVIDIA driver's own "Max Frame Rate" limiter
(the same setting as in NVIDIA Control Panel), set directly via NVAPI.
No RivaTuner or other third-party tools needed.

Run from source: Windows, NVIDIA GPU, 64-bit Python 3.8+ (stdlib only), as admin.
  python pclimit.py            desktop window
  python pclimit.py --nogui    console only
  python pclimit.py --demo     try it without changing anything
"""

import argparse
import ctypes
import json
import os
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

__version__ = "1.1.0"

MAX_FPS = 144
MIN_FPS = 20  # NVIDIA's limiter does not go below 20
DEFAULT_PORT = 8765
DISCOVERY_PORT = 8766
DISCOVERY_MAGIC = b"PCLIMIT_DISCOVER"


def config_path():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, "PCLimit")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "config.json")


def resource(name):
    base = getattr(sys, "_MEIPASS", os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets"))
    return os.path.join(base, name)


# --------------------------------------------------------------------------- #
#  Backends
# --------------------------------------------------------------------------- #
class DemoBackend:
    name = "Demo mode (nothing is changed)"

    def __init__(self):
        self._fps = 0

    def get(self):
        return self._fps

    def set(self, fps):
        self._fps = fps


class NvidiaBackend:
    """Sets the global 'Max Frame Rate' (FRL_FPS) in the NVIDIA driver profile."""

    name = "NVIDIA driver limiter"

    FRL_FPS_ID = 0x10835002
    NVAPI_SETTING_NOT_FOUND = -160

    # nvapi_QueryInterface function IDs
    IDS = {
        "Initialize": 0x0150E828,
        "DRS_CreateSession": 0x0694D52E,
        "DRS_DestroySession": 0xDAD9CFF8,
        "DRS_LoadSettings": 0x375DBD6B,
        "DRS_SaveSettings": 0xFCBC7E14,
        "DRS_GetBaseProfile": 0xDA8466A0,
        "DRS_GetSetting": 0x73BF8338,
        "DRS_SetSetting": 0x577DD202,
    }

    class NVDRS_SETTING(ctypes.Structure):
        _fields_ = [
            ("version", ctypes.c_uint32),
            ("settingName", ctypes.c_uint16 * 2048),
            ("settingId", ctypes.c_uint32),
            ("settingType", ctypes.c_uint32),
            ("settingLocation", ctypes.c_uint32),
            ("isCurrentPredefined", ctypes.c_uint32),
            ("isPredefinedValid", ctypes.c_uint32),
            ("predefinedValue", ctypes.c_uint8 * 4100),
            ("currentValue", ctypes.c_uint8 * 4100),
        ]

    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("The NVIDIA limiter only works on Windows.")
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            raise RuntimeError("Please use 64-bit Python.")
        try:
            dll = ctypes.CDLL("nvapi64.dll")
        except OSError:
            raise RuntimeError("No NVIDIA driver found (nvapi64.dll is missing).")
        qi = dll.nvapi_QueryInterface
        qi.restype = ctypes.c_void_p
        qi.argtypes = [ctypes.c_uint32]

        H = ctypes.c_void_p
        sigs = {
            "Initialize": [],
            "DRS_CreateSession": [ctypes.POINTER(H)],
            "DRS_DestroySession": [H],
            "DRS_LoadSettings": [H],
            "DRS_SaveSettings": [H],
            "DRS_GetBaseProfile": [H, ctypes.POINTER(H)],
            "DRS_GetSetting": [H, H, ctypes.c_uint32, ctypes.POINTER(self.NVDRS_SETTING)],
            "DRS_SetSetting": [H, H, ctypes.POINTER(self.NVDRS_SETTING)],
        }
        self._f = {}
        for name, fid in self.IDS.items():
            ptr = qi(fid)
            if not ptr:
                raise RuntimeError(f"NVAPI function {name} unavailable - update your NVIDIA driver.")
            self._f[name] = ctypes.CFUNCTYPE(ctypes.c_int, *sigs[name])(ptr)
        self._check(self._f["Initialize"](), "Initialize")
        self._lock = threading.Lock()

    @staticmethod
    def _check(status, what):
        if status != 0:
            hint = " - run PCLimit as administrator" if what == "DRS_SaveSettings" else ""
            raise RuntimeError(f"NVAPI {what} failed (status {status}){hint}")

    def _session(self):
        h = ctypes.c_void_p()
        self._check(self._f["DRS_CreateSession"](ctypes.byref(h)), "DRS_CreateSession")
        try:
            self._check(self._f["DRS_LoadSettings"](h), "DRS_LoadSettings")
            prof = ctypes.c_void_p()
            self._check(self._f["DRS_GetBaseProfile"](h, ctypes.byref(prof)), "DRS_GetBaseProfile")
        except Exception:
            self._f["DRS_DestroySession"](h)
            raise
        return h, prof

    def _new_setting(self):
        s = self.NVDRS_SETTING()
        s.version = ctypes.sizeof(self.NVDRS_SETTING) | (1 << 16)
        return s

    def get(self):
        with self._lock:
            h, prof = self._session()
            try:
                s = self._new_setting()
                st = self._f["DRS_GetSetting"](h, prof, self.FRL_FPS_ID, ctypes.byref(s))
                if st == self.NVAPI_SETTING_NOT_FOUND:
                    return 0
                self._check(st, "DRS_GetSetting")
                return int.from_bytes(bytes(s.currentValue[:4]), "little")
            finally:
                self._f["DRS_DestroySession"](h)

    def set(self, fps):
        with self._lock:
            h, prof = self._session()
            try:
                s = self._new_setting()
                s.settingId = self.FRL_FPS_ID
                s.settingType = 0  # NVDRS_DWORD_TYPE
                ctypes.memmove(s.currentValue, int(fps).to_bytes(4, "little"), 4)
                self._check(self._f["DRS_SetSetting"](h, prof, ctypes.byref(s)), "DRS_SetSetting")
                self._check(self._f["DRS_SaveSettings"](h), "DRS_SaveSettings")
            finally:
                self._f["DRS_DestroySession"](h)


# --------------------------------------------------------------------------- #
#  Shared state between the server, the desktop window and the backend
# --------------------------------------------------------------------------- #
def clamp(fps):
    fps = int(fps)
    return 0 if fps <= 0 else max(MIN_FPS, min(MAX_FPS, fps))


class Controller:
    def __init__(self, backend):
        self.backend = backend
        self.fps = 0
        self.error = ""
        self.phone_seen = 0.0
        self.lock = threading.Lock()
        self.refresh()

    def refresh(self):
        try:
            v = self.backend.get()
            with self.lock:
                self.fps, self.error = v, ""
        except Exception as e:
            self.error = str(e)
        return self.fps

    def set(self, fps):
        fps = clamp(fps)
        self.backend.set(fps)
        with self.lock:
            self.fps, self.error = fps, ""
        print(f"  FPS cap -> {'off' if fps == 0 else fps}")
        return fps


# --------------------------------------------------------------------------- #
#  Phone UI (served to the phone browser / Android app by this PC)
# --------------------------------------------------------------------------- #
APP_HTML = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover,user-scalable=no">
<meta name="theme-color" content="#000000">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<meta name="apple-mobile-web-app-title" content="PCLimit">
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.png">
<link rel="apple-touch-icon" href="/icon.png">
<title>PCLimit</title>
<style>
:root{--g:#76b900;--bg:#000;--line:#262626;--text:#fff;--dim:#8c8c8c;--bad:#ff4d4d;--cut:14px}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;background:var(--bg);color:var(--text);font-family:"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;min-height:100%}
body{display:flex;flex-direction:column;min-height:100vh;padding:calc(env(safe-area-inset-top) + 16px) 16px calc(env(safe-area-inset-bottom) + 16px);max-width:480px;margin:0 auto;user-select:none;
 background:radial-gradient(120% 60% at 50% 0%,rgba(118,185,0,.13),transparent 60%),var(--bg)}
.clip{clip-path:polygon(0 0,calc(100% - var(--cut)) 0,100% var(--cut),100% 100%,var(--cut) 100%,0 calc(100% - var(--cut)))}
header{display:flex;align-items:center;justify-content:space-between;padding-bottom:14px;border-bottom:2px solid var(--g)}
.brand{display:flex;align-items:center;gap:10px;font-weight:800;font-size:20px;letter-spacing:3px;text-transform:uppercase}
.brand i{display:block;width:8px;height:26px;background:var(--g);transform:skewX(-18deg)}
.brand small{display:block;font-size:10px;letter-spacing:2px;color:var(--g);font-weight:700}
.conn{display:flex;align-items:center;gap:8px;font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:1.5px;font-weight:700}
.dot{width:8px;height:8px;background:#e0a000;transform:rotate(45deg)}
.dot.ok{background:var(--g);box-shadow:0 0 10px var(--g)}.dot.bad{background:var(--bad)}
.card{background:linear-gradient(180deg,#151515,#0c0c0c);padding:20px;margin-top:16px;position:relative}
.card:before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--g)}
h2{font-size:11px;color:var(--g);font-weight:800;letter-spacing:2.5px;text-transform:uppercase;margin:0 0 14px}
.readout{text-align:center;padding:18px 0 4px}
.big{font-size:104px;font-weight:800;line-height:1;font-variant-numeric:tabular-nums;letter-spacing:-2px;text-shadow:0 0 30px rgba(118,185,0,.35)}
.big.off{font-size:72px;color:var(--dim);text-shadow:none;letter-spacing:4px}
.unit{color:var(--g);font-size:12px;margin-top:8px;letter-spacing:5px;font-weight:800;text-transform:uppercase}
.state{text-align:center;font-size:12px;color:var(--dim);min-height:16px;margin-top:10px;letter-spacing:.5px}
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:48px;background:transparent;margin:14px 0 2px}
input[type=range]::-webkit-slider-runnable-track{height:10px;background:linear-gradient(90deg,var(--g) var(--p,0%),var(--line) var(--p,0%))}
input[type=range]::-moz-range-track{height:10px;background:linear-gradient(90deg,var(--g) var(--p,0%),var(--line) var(--p,0%))}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:22px;height:38px;background:#fff;margin-top:-14px;transform:skewX(-12deg);box-shadow:0 0 0 3px #000,0 0 16px rgba(118,185,0,.8)}
input[type=range]::-moz-range-thumb{width:22px;height:38px;border:0;border-radius:0;background:#fff}
.scale{position:relative;height:16px;font-size:11px;color:var(--dim);margin:0 11px;font-weight:700}
.scale span{position:absolute;transform:translateX(-50%)}
.row{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:16px}
.presets{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
button{font:inherit;color:var(--text);background:#1a1a1a;border:0;padding:15px 0;font-size:16px;font-weight:800;letter-spacing:1px;
 clip-path:polygon(0 0,calc(100% - 9px) 0,100% 9px,100% 100%,9px 100%,0 calc(100% - 9px))}
button:active{background:#2a2a2a;transform:scale(.97)}
button.on{background:var(--g);color:#000}
footer{margin-top:auto;padding-top:18px;text-align:center;font-size:11px;color:var(--dim);letter-spacing:.5px}
footer a{color:var(--g);font-weight:700;text-decoration:none;margin-left:6px}
.err{color:var(--bad)}
</style></head><body>
<header><div class="brand"><i></i><div>PCLimit<small>FPS Control</small></div></div>
<div class="conn"><div class="dot" id="dot"></div><span id="conn">Connecting</span></div></header>

<div class="card clip">
  <h2>Frame rate limit</h2>
  <div class="readout"><div class="big" id="big">–</div><div class="unit" id="unit">FPS cap</div></div>
  <input type="range" id="slider" min="19" max="144" step="1" value="19" aria-label="FPS limit">
  <div class="scale"><span style="left:0">OFF</span><span style="left:32.8%">60</span><span style="left:56.8%">90</span><span style="left:80.8%">120</span><span style="left:100%">144</span></div>
  <div class="row"><button data-step="-5">−5</button><button data-step="-1">−1</button><button data-step="1">+1</button><button data-step="5">+5</button></div>
  <div class="state" id="state"></div>
</div>

<div class="card clip"><h2>Presets</h2>
  <div class="presets">
    <button data-fps="0">OFF</button><button data-fps="30">30</button><button data-fps="60">60</button>
    <button data-fps="75">75</button><button data-fps="120">120</button><button data-fps="144">144</button>
  </div>
</div>

<footer><span id="foot">PCLimit</span><a href="#" id="change" hidden>Change PC</a></footer>

<script>
const OFF=19, MIN=20, MAX=144;
const $=id=>document.getElementById(id);
let token=new URLSearchParams(location.search).get('t');
try{ if(token) localStorage.setItem('pclimit_t',token); else token=localStorage.getItem('pclimit_t'); }catch(e){}
let current=null, dragging=false, sendTimer=null, inflight=false, pending=null;
if(window.PCLimitApp){ $('change').hidden=false; $('change').onclick=e=>{e.preventDefault();PCLimitApp.changePc();}; }

const sliderToFps=v=>(+v<=OFF?0:+v);
const fpsToSlider=f=>(f<=0?OFF:Math.max(MIN,Math.min(MAX,f)));

function render(fps){
  const s=$('slider'), big=$('big');
  s.value=fpsToSlider(fps);
  s.style.setProperty('--p',((s.value-OFF)/(MAX-OFF)*100)+'%');
  if(fps<=0){ big.textContent='OFF'; big.classList.add('off'); $('unit').textContent='Unlimited'; }
  else{ big.textContent=fps; big.classList.remove('off'); $('unit').textContent='FPS cap'; }
  document.querySelectorAll('.presets button').forEach(b=>b.classList.toggle('on',+b.dataset.fps===fps));
}
function setConn(kind,text){ $('dot').className='dot '+kind; $('conn').textContent=text; }
function state(t,err){ const s=$('state'); s.textContent=t||''; s.className='state'+(err?' err':''); }

async function api(path,opts={}){
  const r=await fetch(path,{...opts,headers:{'Content-Type':'application/json','X-Token':token||''}});
  const j=await r.json().catch(()=>({}));
  if(r.status===401) throw new Error('Wrong pairing key – check the key shown on your PC.');
  if(!r.ok) throw new Error(j.error||('Error '+r.status));
  return j;
}

async function push(fps){
  if(inflight){ pending=fps; return; }
  inflight=true; state('Applying…');
  try{
    const j=await api('/api/fps',{method:'POST',body:JSON.stringify({fps})});
    current=j.fps; setConn('ok','Connected'); state(j.fps>0?'Capped at '+j.fps+' FPS':'Limiter off');
    if(navigator.vibrate) navigator.vibrate(8);
  }catch(e){ state(e.message,true); setConn('bad','Error'); }
  inflight=false;
  if(pending!==null){ const p=pending; pending=null; if(p!==current) push(p); }
}
function queue(fps,now){ render(fps); clearTimeout(sendTimer); sendTimer=setTimeout(()=>push(fps), now?0:180); }

async function poll(){
  try{
    const j=await api('/api/status');
    setConn('ok','Connected');
    $('foot').textContent=(j.pc||'PC')+' · '+j.backend+' · v'+j.version;
    if(j.error) state(j.error,true);
    if(!dragging && !inflight && j.fps!==current){ current=j.fps; render(j.fps); }
  }catch(e){ setConn('bad','Offline'); state(e.message,true); }
}

const s=$('slider');
s.addEventListener('input',()=>{ dragging=true; queue(sliderToFps(s.value)); });
s.addEventListener('change',()=>{ dragging=false; queue(sliderToFps(s.value),true); });
document.querySelectorAll('[data-step]').forEach(b=>b.onclick=()=>{
  const st=+b.dataset.step; let f=current>0?current:(st>0?MIN-1:0);
  f+=st; f=f<MIN?(st<0?0:MIN):Math.min(MAX,f);
  current=f; queue(f,true);
});
document.querySelectorAll('[data-fps]').forEach(b=>b.onclick=()=>{ current=+b.dataset.fps; queue(current,true); });

render(0); poll(); setInterval(poll,2500);
document.addEventListener('visibilitychange',()=>{ if(!document.hidden) poll(); });
</script></body></html>"""

MANIFEST = {
    "name": "PCLimit",
    "short_name": "PCLimit",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#000000",
    "theme_color": "#000000",
    "icons": [{"src": "/icon.png", "sizes": "192x192", "type": "image/png"}],
}


# --------------------------------------------------------------------------- #
#  Server
# --------------------------------------------------------------------------- #
def load_token():
    path = config_path()
    try:
        with open(path) as f:
            t = json.load(f).get("token")
            if t:
                return t
    except (OSError, ValueError):
        pass
    t = secrets.token_hex(3).upper()
    try:
        with open(path, "w") as f:
            json.dump({"token": t}, f)
    except OSError:
        pass
    return t


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def make_handler(ctl, token):
    try:
        with open(resource("icon-192.png"), "rb") as f:
            icon = f.read()
    except OSError:
        icon = b""

    class Handler(BaseHTTPRequestHandler):
        server_version = "PCLimit/" + __version__

        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body)
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _authed(self):
            q = parse_qs(urlparse(self.path).query).get("t", [""])[0]
            given = (self.headers.get("X-Token") or q).upper()
            ok = secrets.compare_digest(given, token)
            if ok:
                ctl.phone_seen = time.time()
            return ok

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self._send(200, APP_HTML, "text/html; charset=utf-8")
            if path == "/manifest.json":
                return self._send(200, MANIFEST, "application/manifest+json")
            if path == "/icon.png":
                return self._send(200, icon, "image/png")
            if path == "/api/status":
                if not self._authed():
                    return self._send(401, {"error": "unauthorized"})
                return self._send(200, {"fps": ctl.fps, "max": MAX_FPS, "min": MIN_FPS, "error": ctl.error,
                                        "backend": ctl.backend.name, "version": __version__,
                                        "pc": socket.gethostname()})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if urlparse(self.path).path != "/api/fps":
                return self._send(404, {"error": "not found"})
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            try:
                n = min(int(self.headers.get("Content-Length", 0)), 1024)
                fps = int(json.loads(self.rfile.read(n) or b"{}").get("fps"))
            except (ValueError, TypeError):
                return self._send(400, {"error": "fps must be a whole number"})
            try:
                fps = ctl.set(fps)
            except Exception as e:
                ctl.error = str(e)
                return self._send(500, {"error": str(e)})
            self._send(200, {"fps": fps})

    return Handler


def start_discovery(port):
    """Answers 'find my PC' broadcasts from the Android app."""

    def run():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", DISCOVERY_PORT))
        except OSError:
            return
        reply = json.dumps({"app": "pclimit", "name": socket.gethostname(), "port": port}).encode()
        while True:
            try:
                data, addr = s.recvfrom(256)
                if data.strip() == DISCOVERY_MAGIC:
                    s.sendto(reply, addr)
            except OSError:
                time.sleep(1)

    threading.Thread(target=run, daemon=True).start()


def start_sync(ctl):
    """Picks up changes made outside PCLimit (e.g. in NVIDIA Control Panel)."""

    def run():
        while True:
            time.sleep(4)
            ctl.refresh()

    threading.Thread(target=run, daemon=True).start()


def start_server(ctl, port):
    token = load_token()
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(ctl, token))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    start_discovery(port)
    start_sync(ctl)
    return srv, token, f"{lan_ip()}:{port}"


# --------------------------------------------------------------------------- #
#  Desktop window (NVIDIA-style)
# --------------------------------------------------------------------------- #
def run_gui(args):
    import tkinter as tk
    from tkinter import messagebox

    G, BG, CARD, LINE, DIM, W, BTN = "#76b900", "#000000", "#121212", "#2a2a2a", "#8c8c8c", "#ffffff", "#1c1c1c"
    FONT = "Segoe UI"

    root = tk.Tk()
    root.withdraw()
    root.title("PCLimit")
    root.configure(bg=BG)
    try:
        root.iconbitmap(resource("pclimit.ico"))
    except Exception:
        pass

    if args.demo:
        backend = DemoBackend()
    else:
        try:
            backend = NvidiaBackend()
            backend.get()
        except Exception as e:
            if not messagebox.askyesno("PCLimit", f"The NVIDIA limiter isn't available:\n\n{e}\n\n"
                                       "Start in demo mode instead? (Nothing on your PC will be changed.)"):
                return
            backend = DemoBackend()
    ctl = Controller(backend)
    try:
        srv, token, addr = start_server(ctl, args.port)
    except OSError as e:
        messagebox.showerror("PCLimit", f"Couldn't start on port {args.port}:\n{e}\n\nIs PCLimit already running?")
        return

    root.deiconify()
    root.geometry("440x660")
    root.resizable(False, False)

    def card(parent, title):
        outer = tk.Frame(parent, bg=CARD)
        outer.pack(fill="x", padx=22, pady=(12, 0))
        tk.Frame(outer, bg=G, width=3).pack(side="left", fill="y")
        inner = tk.Frame(outer, bg=CARD)
        inner.pack(side="left", fill="both", expand=True, padx=18, pady=14)
        tk.Label(inner, text=title, font=(FONT, 8, "bold"), fg=G, bg=CARD).pack(anchor="w")
        return inner

    def btn(parent, text, cmd, size=11):
        return tk.Button(parent, text=text, command=cmd, font=(FONT, size, "bold"), fg=W, bg=BTN,
                         activebackground=G, activeforeground="#000", relief="flat", bd=0, cursor="hand2")

    # Header
    head = tk.Frame(root, bg=BG)
    head.pack(fill="x", padx=22, pady=(20, 0))
    tk.Frame(head, bg=G, width=8, height=34).pack(side="left")
    tt = tk.Frame(head, bg=BG)
    tt.pack(side="left", padx=10)
    tk.Label(tt, text="PCLIMIT", font=(FONT, 18, "bold"), fg=W, bg=BG).pack(anchor="w")
    tk.Label(tt, text="FPS CONTROL", font=(FONT, 8, "bold"), fg=G, bg=BG).pack(anchor="w")
    phone_lbl = tk.Label(head, text="◆  WAITING FOR PHONE", font=(FONT, 8, "bold"), fg=DIM, bg=BG)
    phone_lbl.pack(side="right")
    tk.Frame(root, bg=G, height=2).pack(fill="x", padx=22, pady=(14, 4))

    # Readout + slider
    inner = card(root, "FRAME RATE LIMIT")
    big = tk.Label(inner, text="OFF", font=(FONT, 56, "bold"), fg=W, bg=CARD)
    big.pack(pady=(2, 0))
    unit = tk.Label(inner, text="UNLIMITED", font=(FONT, 9, "bold"), fg=G, bg=CARD)
    unit.pack()

    SW, SH, PAD = 340, 46, 12
    span = SW - 2 * PAD
    cv = tk.Canvas(inner, width=SW, height=SH, bg=CARD, highlightthickness=0, cursor="hand2")
    cv.pack(pady=(10, 0))
    marks = tk.Canvas(inner, width=SW, height=16, bg=CARD, highlightthickness=0)
    marks.pack()

    def x_for(v):
        return PAD + (v - 19) / (MAX_FPS - 19) * span

    for v, t in ((19, "OFF"), (60, "60"), (90, "90"), (120, "120"), (144, "144")):
        marks.create_text(x_for(v), 8, text=t, fill=DIM, font=(FONT, 8, "bold"))

    ui = {"dragging": False, "shown": None, "after": None}
    preset_btns = []

    def draw(fps):
        x = x_for(19 if fps <= 0 else fps)
        cy = SH // 2
        cv.delete("all")
        cv.create_rectangle(PAD, cy - 5, PAD + span, cy + 5, fill=LINE, width=0)
        cv.create_rectangle(PAD, cy - 5, x, cy + 5, fill=G, width=0)
        cv.create_polygon(x - 7, cy - 17, x + 11, cy - 17, x + 7, cy + 17, x - 11, cy + 17,
                          fill=W, outline=G, width=2)
        if fps <= 0:
            big.config(text="OFF", fg=DIM)
            unit.config(text="UNLIMITED")
        else:
            big.config(text=str(fps), fg=W)
            unit.config(text="FPS CAP")
        for b, val in preset_btns:
            on = val == fps
            b.config(bg=G if on else BTN, fg="#000" if on else W)
        ui["shown"] = fps

    status = tk.Label(inner, text="", font=(FONT, 8), fg=DIM, bg=CARD)

    def apply(fps):
        fps = clamp(fps)
        draw(fps)

        def work():
            try:
                ctl.set(fps)
                msg, col = ("Capped at %d FPS" % fps if fps else "Limiter off"), DIM
            except Exception as e:
                msg, col = str(e), "#ff4d4d"
            root.after(0, lambda: status.config(text=msg, fg=col))

        threading.Thread(target=work, daemon=True).start()

    def fps_at(x):
        v = round(19 + (min(max(x, PAD), PAD + span) - PAD) / span * (MAX_FPS - 19))
        return 0 if v <= 19 else v

    def on_drag(e):
        ui["dragging"] = True
        fps = fps_at(e.x)
        draw(fps)
        if ui["after"]:
            root.after_cancel(ui["after"])
        ui["after"] = root.after(200, lambda: apply(fps))

    def on_release(e):
        ui["dragging"] = False
        if ui["after"]:
            root.after_cancel(ui["after"])
            ui["after"] = None
        apply(fps_at(e.x))

    cv.bind("<Button-1>", on_drag)
    cv.bind("<B1-Motion>", on_drag)
    cv.bind("<ButtonRelease-1>", on_release)

    def step(n):
        cur = ui["shown"] or 0
        f = (cur if cur > 0 else (MIN_FPS - 1 if n > 0 else 0)) + n
        f = (0 if n < 0 else MIN_FPS) if f < MIN_FPS else min(MAX_FPS, f)
        apply(f)

    steps = tk.Frame(inner, bg=CARD)
    steps.pack(fill="x", pady=(10, 0))
    for i, n in enumerate((-5, -1, 1, 5)):
        steps.columnconfigure(i, weight=1, uniform="s")
        btn(steps, ("−" if n < 0 else "+") + str(abs(n)), lambda n=n: step(n)).grid(
            row=0, column=i, sticky="ew", padx=3, ipady=6)
    status.pack(pady=(8, 0))

    # Presets
    pin = card(root, "PRESETS")
    grid = tk.Frame(pin, bg=CARD)
    grid.pack(fill="x", pady=(8, 0))
    for i, val in enumerate((0, 30, 60, 75, 120, 144)):
        grid.columnconfigure(i, weight=1, uniform="p")
        b = btn(grid, "OFF" if val == 0 else str(val), lambda v=val: apply(v), 10)
        b.grid(row=0, column=i, sticky="ew", padx=2, ipady=5)
        preset_btns.append((b, val))

    # Phone pairing
    cin = card(root, "CONNECT YOUR PHONE")
    row = tk.Frame(cin, bg=CARD)
    row.pack(fill="x", pady=(8, 0))
    left = tk.Frame(row, bg=CARD)
    left.pack(side="left")
    tk.Label(left, text="PAIRING KEY", font=(FONT, 7, "bold"), fg=DIM, bg=CARD).pack(anchor="w")
    tk.Label(left, text=token, font=("Consolas", 22, "bold"), fg=W, bg=CARD).pack(anchor="w")
    right = tk.Frame(row, bg=CARD)
    right.pack(side="right")
    tk.Label(right, text="PC ADDRESS", font=(FONT, 7, "bold"), fg=DIM, bg=CARD).pack(anchor="e")
    tk.Label(right, text=addr, font=("Consolas", 12, "bold"), fg=G, bg=CARD).pack(anchor="e", pady=(6, 0))
    tk.Label(cin, text="In the PCLimit phone app, tap FIND MY PC and enter the key.\n"
                       f"Or open http://{addr}/?t={token} in a phone browser.",
             font=(FONT, 8), fg=DIM, bg=CARD, justify="left").pack(anchor="w", pady=(10, 0))

    tk.Label(root, text=f"{backend.name}  ·  v{__version__}", font=(FONT, 8), fg=DIM, bg=BG).pack(
        side="bottom", pady=10)

    def tick():
        if not ui["dragging"] and ctl.fps != ui["shown"]:
            draw(ctl.fps)
        if ctl.error and not status.cget("text"):
            status.config(text=ctl.error, fg="#ff4d4d")
        if time.time() - ctl.phone_seen < 8:
            phone_lbl.config(text="◆  PHONE CONNECTED", fg=G)
        else:
            phone_lbl.config(text="◆  WAITING FOR PHONE", fg=DIM)
        root.after(400, tick)

    draw(ctl.fps)
    tick()

    def on_close():
        srv.shutdown()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


def run_console(args):
    print(f"PCLimit v{__version__}")
    if args.demo:
        backend = DemoBackend()
    else:
        try:
            backend = NvidiaBackend()
            backend.get()
        except Exception as e:
            print(f"\n  The NVIDIA limiter isn't available: {e}\n  Run with --demo to try PCLimit anyway.")
            sys.exit(1)
    ctl = Controller(backend)
    srv, token, addr = start_server(ctl, args.port)
    print(f"  Mode: {backend.name}")
    print(f"\n  Pairing key: {token}")
    print(f"  Phone app: tap 'Find my PC', or enter {addr}")
    print(f"  Browser:   http://{addr}/?t={token}\n")
    print("  Ctrl+C to stop.\n")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.shutdown()


def main():
    ap = argparse.ArgumentParser(description="PCLimit - control your FPS cap from your phone")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--demo", action="store_true", help="try PCLimit without changing anything")
    ap.add_argument("--nogui", action="store_true", help="console only, no window")
    args = ap.parse_args()
    if args.nogui:
        run_console(args)
    else:
        run_gui(args)


if __name__ == "__main__":
    main()
