"""
PCLimit - control your PC's FPS cap from your phone.

Runs a small web server on your PC. Open the address it prints on your phone
(same Wi-Fi), add it to your home screen, and drag the slider.

The cap is applied through the NVIDIA driver's own "Max Frame Rate" limiter
(the same setting as in NVIDIA Control Panel), set directly via NVAPI.
No RivaTuner or other third-party tools needed.

Requirements: Windows, NVIDIA GPU, 64-bit Python 3.8+ (stdlib only), run as admin.
Use --demo to try the app without an NVIDIA GPU (nothing is changed on the PC).
"""

import argparse
import ctypes
import json
import os
import secrets
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

__version__ = "1.0.0"

MAX_FPS = 144
MIN_FPS = 20  # NVIDIA's limiter does not go below 20
APP_DIR = os.path.dirname(os.path.abspath(sys.argv[0]))
CONFIG_PATH = os.path.join(APP_DIR, "pclimit_config.json")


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
            raise RuntimeError("The NVIDIA limiter only works on Windows. Use --demo to try the app.")
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            raise RuntimeError("Please use 64-bit Python.")
        try:
            dll = ctypes.CDLL("nvapi64.dll")
        except OSError:
            raise RuntimeError("nvapi64.dll not found - is an NVIDIA GPU and driver installed?")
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
            hint = " (try running PCLimit as administrator)" if what == "DRS_SaveSettings" else ""
            raise RuntimeError(f"NVAPI {what} failed with status {status}{hint}")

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
#  Phone app (served to the phone by this PC)
# --------------------------------------------------------------------------- #
APP_HTML = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover,user-scalable=no">
<meta name="theme-color" content="#0b0d12">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="PCLimit">
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon.svg">
<link rel="apple-touch-icon" href="/icon.svg">
<title>PCLimit</title>
<style>
:root{--bg:#0b0d12;--card:#151922;--line:#232938;--text:#e9edf5;--dim:#8a93a6;--acc:#4ade80;--acc2:#22c55e;--warn:#f59e0b;--bad:#ef4444}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;height:100%}
body{display:flex;flex-direction:column;padding:calc(env(safe-area-inset-top) + 18px) 18px calc(env(safe-area-inset-bottom) + 18px);max-width:480px;margin:0 auto;user-select:none}
header{display:flex;align-items:center;justify-content:space-between}
.brand{font-weight:800;font-size:20px;letter-spacing:.5px}.brand span{color:var(--acc)}
.conn{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--dim)}
.dot{width:9px;height:9px;border-radius:50%;background:var(--warn);box-shadow:0 0 10px currentColor}
.dot.ok{background:var(--acc)}.dot.bad{background:var(--bad)}
.card{background:var(--card);border:1px solid var(--line);border-radius:22px;padding:22px;margin-top:18px}
.readout{text-align:center;padding:26px 0 10px}
.big{font-size:96px;font-weight:800;line-height:1;font-variant-numeric:tabular-nums;letter-spacing:-3px}
.big.off{font-size:64px;letter-spacing:0;color:var(--dim)}
.unit{color:var(--dim);font-size:15px;margin-top:6px;letter-spacing:3px;text-transform:uppercase}
.state{text-align:center;font-size:13px;color:var(--dim);height:18px;margin-top:8px}
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:46px;background:transparent;margin:18px 0 4px}
input[type=range]::-webkit-slider-runnable-track{height:12px;border-radius:12px;background:linear-gradient(90deg,var(--acc2) var(--p,0%),var(--line) var(--p,0%))}
input[type=range]::-moz-range-track{height:12px;border-radius:12px;background:linear-gradient(90deg,var(--acc2) var(--p,0%),var(--line) var(--p,0%))}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:34px;height:34px;border-radius:50%;background:#fff;margin-top:-11px;box-shadow:0 2px 12px rgba(0,0,0,.5)}
input[type=range]::-moz-range-thumb{width:34px;height:34px;border:0;border-radius:50%;background:#fff}
.scale{position:relative;height:16px;font-size:12px;color:var(--dim);margin:0 17px}.scale span{position:absolute;transform:translateX(-50%)}
.steps{display:flex;gap:10px;margin-top:18px}
.steps button{flex:1}
button{font:inherit;color:var(--text);background:#1c2130;border:1px solid var(--line);border-radius:14px;padding:14px 0;font-size:16px;font-weight:600}
button:active{transform:scale(.97);background:#242b3d}
.presets{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.presets button.on{background:var(--acc2);border-color:var(--acc2);color:#04140a}
h2{font-size:13px;color:var(--dim);font-weight:600;letter-spacing:1px;text-transform:uppercase;margin:0 0 14px}
footer{margin-top:auto;padding-top:18px;text-align:center;font-size:12px;color:var(--dim)}
.err{color:var(--bad)}
</style></head><body>
<header><div class="brand">PC<span>Limit</span></div><div class="conn"><div class="dot" id="dot"></div><span id="conn">Connecting…</span></div></header>

<div class="card">
  <div class="readout"><div class="big" id="big">–</div><div class="unit" id="unit">FPS cap</div></div>
  <input type="range" id="slider" min="19" max="144" step="1" value="19" aria-label="FPS limit">
  <div class="scale"><span style="left:0">Off</span><span style="left:32.8%">60</span><span style="left:56.8%">90</span><span style="left:80.8%">120</span><span style="left:100%">144</span></div>
  <div class="steps"><button data-step="-5">−5</button><button data-step="-1">−1</button><button data-step="1">+1</button><button data-step="5">+5</button></div>
  <div class="state" id="state"></div>
</div>

<div class="card"><h2>Presets</h2>
  <div class="presets">
    <button data-fps="0">Off</button><button data-fps="30">30</button><button data-fps="60">60</button>
    <button data-fps="75">75</button><button data-fps="120">120</button><button data-fps="144">144</button>
  </div>
</div>

<footer id="foot">PCLimit</footer>

<script>
const OFF=19, MIN=20, MAX=144;
const $=id=>document.getElementById(id);
let token=new URLSearchParams(location.search).get('t');
try{ if(token) localStorage.setItem('pclimit_t',token); else token=localStorage.getItem('pclimit_t'); }catch(e){}
let current=null, dragging=false, sendTimer=null, inflight=false, pending=null;

function sliderToFps(v){ v=+v; return v<=OFF?0:v; }
function fpsToSlider(f){ return f<=0?OFF:Math.max(MIN,Math.min(MAX,f)); }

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
  if(r.status===401) throw new Error('Wrong or missing key – open the link shown on your PC.');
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
function queue(fps,now){
  render(fps); clearTimeout(sendTimer);
  sendTimer=setTimeout(()=>push(fps), now?0:180);
}

async function poll(){
  try{
    const j=await api('/api/status');
    setConn('ok','Connected');
    $('foot').textContent=(j.pc||'PC')+' · '+j.backend+' · v'+j.version;
    if(!dragging && !inflight && j.fps!==current){ current=j.fps; render(j.fps); }
  }catch(e){ setConn('bad','Offline'); state(e.message,true); }
}

const s=$('slider');
s.addEventListener('input',()=>{ dragging=true; queue(sliderToFps(s.value)); });
s.addEventListener('change',()=>{ dragging=false; queue(sliderToFps(s.value),true); });
document.querySelectorAll('[data-step]').forEach(b=>b.onclick=()=>{
  let f=current>0?current:(+b.dataset.step>0?MIN-1:0);
  f=f+ +b.dataset.step; f=f<MIN?(+b.dataset.step<0?0:MIN):Math.min(MAX,f);
  current=f; queue(f,true);
});
document.querySelectorAll('[data-fps]').forEach(b=>b.onclick=()=>{ current=+b.dataset.fps; queue(current,true); });

render(0); poll(); setInterval(poll,3000);
document.addEventListener('visibilitychange',()=>{ if(!document.hidden) poll(); });
</script></body></html>"""

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
<rect width="512" height="512" rx="112" fill="#0b0d12"/>
<path d="M96 344a160 160 0 0 1 320 0" fill="none" stroke="#232938" stroke-width="44" stroke-linecap="round"/>
<path d="M96 344a160 160 0 0 1 250-132" fill="none" stroke="#22c55e" stroke-width="44" stroke-linecap="round"/>
<line x1="256" y1="344" x2="340" y2="236" stroke="#e9edf5" stroke-width="26" stroke-linecap="round"/>
<circle cx="256" cy="344" r="30" fill="#e9edf5"/></svg>"""

MANIFEST = {
    "name": "PCLimit",
    "short_name": "PCLimit",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#0b0d12",
    "theme_color": "#0b0d12",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}],
}


# --------------------------------------------------------------------------- #
#  Server
# --------------------------------------------------------------------------- #
def load_token():
    try:
        with open(CONFIG_PATH) as f:
            t = json.load(f).get("token")
            if t:
                return t
    except (OSError, ValueError):
        pass
    t = secrets.token_hex(3).upper()
    try:
        with open(CONFIG_PATH, "w") as f:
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


def make_handler(backend, token):
    class Handler(BaseHTTPRequestHandler):
        server_version = "PCLimit/" + __version__

        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body)
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _authed(self):
            q = parse_qs(urlparse(self.path).query).get("t", [""])[0]
            given = self.headers.get("X-Token") or q
            return secrets.compare_digest(given.upper(), token)

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self._send(200, APP_HTML, "text/html")
            if path == "/manifest.json":
                return self._send(200, MANIFEST, "application/manifest+json")
            if path == "/icon.svg":
                return self._send(200, ICON_SVG, "image/svg+xml")
            if path == "/api/status":
                if not self._authed():
                    return self._send(401, {"error": "unauthorized"})
                try:
                    fps = backend.get()
                except Exception as e:
                    return self._send(500, {"error": str(e)})
                return self._send(200, {"fps": fps, "max": MAX_FPS, "min": MIN_FPS,
                                        "backend": backend.name, "version": __version__,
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
            fps = 0 if fps <= 0 else max(MIN_FPS, min(MAX_FPS, fps))
            try:
                backend.set(fps)
            except Exception as e:
                return self._send(500, {"error": str(e)})
            print(f"  FPS cap -> {'off' if fps == 0 else fps}")
            self._send(200, {"fps": fps})

    return Handler


def main():
    ap = argparse.ArgumentParser(description="PCLimit - control your FPS cap from your phone")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--demo", action="store_true", help="try the app without changing anything")
    args = ap.parse_args()

    print(f"PCLimit v{__version__}")
    if args.demo:
        backend = DemoBackend()
    else:
        try:
            backend = NvidiaBackend()
            backend.get()
        except Exception as e:
            print(f"\n  Could not start the NVIDIA limiter: {e}\n  Run with --demo to try the phone app anyway.")
            input("\nPress Enter to exit...")
            sys.exit(1)

    token = load_token()
    srv = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(backend, token))
    url = f"http://{lan_ip()}:{args.port}/?t={token}"
    print(f"  Mode: {backend.name}")
    print("\n  On your phone (same Wi-Fi), open:\n")
    print(f"      {url}\n")
    print("  Then use 'Add to Home Screen' to install it as an app.")
    print("  If Windows Firewall asks, allow access on Private networks.")
    print("  Keep this window open. Ctrl+C to stop.\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
