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

__version__ = "1.2.0"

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
        time.sleep(0.03)  # behave a little like the real driver call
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
#  Controller: real-time, latest-wins application of the FPS cap
# --------------------------------------------------------------------------- #
def clamp(fps):
    fps = int(fps)
    return 0 if fps <= 0 else max(MIN_FPS, min(MAX_FPS, fps))


class Controller:
    """
    Every change (phone slider, PC window, NVIDIA Control Panel) goes through here.
    request() returns instantly; a worker thread applies the newest value to the
    driver as fast as it can, skipping values that were overtaken while dragging.
    Listeners (phone streams, the PC window) are woken on every change.
    """

    def __init__(self, backend):
        self.backend = backend
        self.cond = threading.Condition()
        self.version = 0
        self.error = ""
        self.phone_seen = 0.0
        try:
            v = clamp(backend.get())
        except Exception as e:
            v, self.error = 0, str(e)
        self.target = self.applied = v
        threading.Thread(target=self._apply_loop, daemon=True).start()
        threading.Thread(target=self._sync_loop, daemon=True).start()

    def _bump(self):
        self.version += 1
        self.cond.notify_all()

    def _snap(self):
        return {"fps": self.target, "applied": self.applied, "pending": self.target != self.applied,
                "error": self.error, "v": self.version}

    def snapshot(self):
        with self.cond:
            return self._snap()

    def wait(self, since, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.version != since, timeout)
            return self._snap()

    def request(self, fps):
        fps = clamp(fps)
        with self.cond:
            if fps != self.target:
                self.target = fps
                self._bump()
        return fps

    def _apply_loop(self):
        while True:
            with self.cond:
                self.cond.wait_for(lambda: self.target != self.applied)
                v = self.target
            try:
                self.backend.set(v)
                err = ""
            except Exception as e:
                err = str(e)
            with self.cond:
                if err:
                    self.error = err
                    if self.target == v:
                        self.target = self.applied  # roll back so we don't retry forever
                else:
                    self.applied = v
                    self.error = ""
                    print(f"  FPS cap -> {'off' if v == 0 else v}")
                self._bump()

    def _sync_loop(self):
        """Picks up changes made outside PCLimit (e.g. NVIDIA Control Panel)."""
        while True:
            time.sleep(3)
            with self.cond:
                if self.target != self.applied:
                    continue
            try:
                v = clamp(self.backend.get())
            except Exception:
                continue
            with self.cond:
                if self.target == self.applied and v != self.applied:
                    self.target = self.applied = v
                    self._bump()


# --------------------------------------------------------------------------- #
#  Phone UI (served to the Android app / phone browser by this PC)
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
:root{--g:#76b900;--g2:#a4e51a;--gd:#3d6100;--bg:#000;--line:#222;--text:#fff;--dim:#8a8a8a;--bad:#ff4d4d;--cut:14px;--ease:cubic-bezier(.2,.8,.2,1)}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;background:var(--bg);color:var(--text);font-family:"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;min-height:100%}
body{display:flex;flex-direction:column;min-height:100vh;padding:calc(env(safe-area-inset-top) + 16px) 16px calc(env(safe-area-inset-bottom) + 16px);max-width:480px;margin:0 auto;user-select:none;-webkit-user-select:none;overflow-x:hidden}
body:before{content:"";position:fixed;inset:-20% -20% auto;height:70%;background:radial-gradient(closest-side,rgba(118,185,0,var(--glow,.12)),transparent);pointer-events:none;z-index:-1;animation:breathe 6s ease-in-out infinite}
@keyframes breathe{50%{transform:scale(1.08);opacity:.8}}
@keyframes rise{from{opacity:0;transform:translateY(22px)}to{opacity:1;transform:none}}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(118,185,0,.75)}80%,100%{box-shadow:0 0 0 9px rgba(118,185,0,0)}}
@keyframes bump{0%{transform:scale(1)}35%{transform:scale(1.07)}100%{transform:scale(1)}}
@keyframes flash{0%{opacity:.9}100%{opacity:0}}
@keyframes shine{from{transform:translateX(-100%)}to{transform:translateX(100%)}}
@keyframes fadein{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
.clip{clip-path:polygon(0 0,calc(100% - var(--cut)) 0,100% var(--cut),100% 100%,var(--cut) 100%,0 calc(100% - var(--cut)))}
header{display:flex;align-items:center;justify-content:space-between;padding-bottom:14px;position:relative;animation:rise .5s var(--ease) both}
header:after{content:"";position:absolute;left:0;right:0;bottom:0;height:2px;background:var(--g);transform-origin:left;animation:grow .8s .15s var(--ease) both}
@keyframes grow{from{transform:scaleX(0)}to{transform:scaleX(1)}}
.brand{display:flex;align-items:center;gap:10px;font-weight:800;font-size:20px;letter-spacing:3px;text-transform:uppercase}
.brand i{display:block;width:8px;height:26px;background:var(--g);transform:skewX(-18deg)}
.brand small{display:block;font-size:10px;letter-spacing:2px;color:var(--g);font-weight:700}
.conn{display:flex;align-items:center;gap:9px;font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:1.5px;font-weight:800;transition:color .3s}
.dot{width:8px;height:8px;background:#e0a000;transform:rotate(45deg);transition:background .3s}
.conn.live{color:var(--g)}.conn.live .dot{background:var(--g);animation:pulse 1.8s infinite}
.conn.bad{color:var(--bad)}.conn.bad .dot{background:var(--bad)}
.card{background:linear-gradient(180deg,#151515,#0b0b0b);padding:20px;margin-top:16px;position:relative;animation:rise .6s var(--ease) both;animation-delay:calc(var(--i,0)*90ms + 120ms)}
.card:before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--g)}
.card .fx{position:absolute;inset:0;pointer-events:none;box-shadow:inset 0 0 0 2px var(--g),inset 0 0 40px rgba(118,185,0,.25);opacity:0}
.card.flash .fx{animation:flash .7s var(--ease)}
h2{font-size:11px;color:var(--g);font-weight:800;letter-spacing:2.5px;text-transform:uppercase;margin:0 0 6px}
.readout{text-align:center;padding:14px 0 2px}
.big{display:inline-block;font-size:108px;font-weight:800;line-height:1;font-variant-numeric:tabular-nums;letter-spacing:-2px;transition:color .3s,text-shadow .4s,letter-spacing .3s}
.big.bump{animation:bump .4s var(--ease)}
.big.off{color:#5c5c5c;letter-spacing:6px;font-size:84px}
.unit{color:var(--g);font-size:12px;margin-top:6px;letter-spacing:5px;font-weight:800;text-transform:uppercase;transition:opacity .3s}
.sync{display:flex;align-items:center;justify-content:center;gap:8px;margin-top:12px;font-size:11px;font-weight:800;letter-spacing:2px;text-transform:uppercase;color:var(--dim);min-height:16px}
.sync .bar{width:46px;height:3px;background:var(--line);overflow:hidden;position:relative}
.sync .bar:after{content:"";position:absolute;inset:0;background:var(--g);transform:translateX(-100%)}
.sync.busy .bar:after{animation:shine .6s linear infinite}
.sync.ok{color:var(--g)}.sync.err{color:var(--bad)}
.slider{position:relative;height:60px;margin:14px 13px 2px;touch-action:none;cursor:pointer;outline:none}
.track{position:absolute;left:0;right:0;top:50%;height:10px;margin-top:-5px;background:var(--line);overflow:hidden}
.fill{position:absolute;inset:0;background:linear-gradient(90deg,var(--gd),var(--g) 60%,var(--g2));transform-origin:left;transform:scaleX(0)}
.tick{position:absolute;top:50%;width:2px;height:18px;margin:-9px 0 0 -1px;background:#333;pointer-events:none}
.thumb{position:absolute;top:50%;left:0;width:24px;height:42px;margin:-21px 0 0 -12px;background:#fff;transform:skewX(-12deg);box-shadow:0 0 0 3px #000,0 0 18px rgba(118,185,0,.6);transition:transform .22s var(--ease),box-shadow .22s}
.slider.anim .thumb{transition:left .5s var(--ease),transform .22s var(--ease),box-shadow .22s}
.slider.anim .fill{transition:transform .5s var(--ease)}
.slider.drag .thumb{transform:skewX(-12deg) scale(1.2);box-shadow:0 0 0 3px #000,0 0 32px rgba(118,185,0,1)}
.slider:focus-visible .thumb{box-shadow:0 0 0 3px #000,0 0 0 5px var(--g)}
.scale{position:relative;height:16px;font-size:11px;color:var(--dim);margin:0 13px;font-weight:800}
.scale span{position:absolute;transform:translateX(-50%);transition:color .3s}
.scale span.hit{color:var(--g)}
.row{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:16px}
.presets{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:12px}
button{font:inherit;color:var(--text);border:0;padding:15px 0;font-size:16px;font-weight:800;letter-spacing:1px;cursor:pointer;
 background:linear-gradient(var(--g),var(--g)) left/0% 100% no-repeat,#1a1a1a;
 clip-path:polygon(0 0,calc(100% - 9px) 0,100% 9px,100% 100%,9px 100%,0 calc(100% - 9px));
 transition:background-size .4s var(--ease),color .25s,transform .12s var(--ease),filter .2s}
button:active{transform:scale(.94);filter:brightness(1.35)}
button.on{background-size:100% 100%;color:#000}
footer{margin-top:auto;padding-top:18px;text-align:center;font-size:11px;color:var(--dim);letter-spacing:.5px;animation:rise .6s .5s var(--ease) both}
footer a{color:var(--g);font-weight:800;text-decoration:none;margin-left:8px}
.toast{position:fixed;left:50%;bottom:calc(env(safe-area-inset-bottom) + 24px);transform:translate(-50%,30px);opacity:0;background:#1a1a1a;border-left:3px solid var(--bad);padding:12px 16px;font-size:13px;max-width:90%;transition:.35s var(--ease);pointer-events:none}
.toast.show{transform:translate(-50%,0);opacity:1}
@media (prefers-reduced-motion:reduce){*,*:before,*:after{animation:none!important;transition:none!important}}
</style></head><body>
<header><div class="brand"><i></i><div>PCLimit<small>FPS Control</small></div></div>
<div class="conn" id="conn"><div class="dot"></div><span id="connt">Connecting</span></div></header>

<div class="card clip" id="main" style="--i:0"><div class="fx"></div>
  <h2>Frame rate limit</h2>
  <div class="readout"><div class="big" id="big">–</div><div class="unit" id="unit">FPS cap</div></div>
  <div class="slider" id="slider" role="slider" tabindex="0" aria-label="FPS limit" aria-valuemin="0" aria-valuemax="144">
    <div class="track"><div class="fill" id="fill"></div></div>
    <div class="tick" style="left:32.8%"></div><div class="tick" style="left:56.8%"></div><div class="tick" style="left:80.8%"></div>
    <div class="thumb" id="thumb"></div>
  </div>
  <div class="scale" id="scale"><span data-v="0" style="left:0">OFF</span><span data-v="60" style="left:32.8%">60</span><span data-v="90" style="left:56.8%">90</span><span data-v="120" style="left:80.8%">120</span><span data-v="144" style="left:100%">144</span></div>
  <div class="row"><button data-step="-5">−5</button><button data-step="-1">−1</button><button data-step="1">+1</button><button data-step="5">+5</button></div>
  <div class="sync" id="sync"><div class="bar"></div><span id="synct">Connecting</span><div class="bar"></div></div>
</div>

<div class="card clip" style="--i:1"><h2>Presets</h2>
  <div class="presets">
    <button data-fps="0">OFF</button><button data-fps="30">30</button><button data-fps="60">60</button>
    <button data-fps="75">75</button><button data-fps="120">120</button><button data-fps="144">144</button>
  </div>
</div>

<footer><span id="foot">PCLimit</span><a href="#" id="change" hidden>Change PC</a></footer>
<div class="toast" id="toast"></div>

<script>
const OFF=19, MIN=20, MAX=144;
const RM=matchMedia('(prefers-reduced-motion: reduce)').matches;
const $=id=>document.getElementById(id);
let token=new URLSearchParams(location.search).get('t');
try{ if(token) localStorage.setItem('pclimit_t',token); else token=localStorage.getItem('pclimit_t'); }catch(e){}
if(window.PCLimitApp){ $('change').hidden=false; $('change').onclick=e=>{e.preventDefault();PCLimitApp.changePc();}; }

let remote=null, rt=0, lastErr='', value=null, shown=null, dragging=false, lastLocal=0, raf=0, first=true, wasPending=false, lastBuzz=0;
const slider=$('slider'), fill=$('fill'), thumb=$('thumb'), big=$('big');

// ---------- rendering ----------
const pct=f=>((f<=0?OFF:f)-OFF)/(MAX-OFF);
function place(f,animate){
  slider.classList.toggle('anim',!!animate);
  const p=pct(f); fill.style.transform='scaleX('+p+')'; thumb.style.left=(p*100)+'%';
  slider.setAttribute('aria-valuenow',f);
  document.querySelectorAll('#scale span').forEach(s=>s.classList.toggle('hit',+s.dataset.v===f));
}
function glow(f){
  const k=f<=0?0:f/MAX;
  big.style.textShadow=f<=0?'none':'0 0 '+(14+34*k)+'px rgba(118,185,0,'+(.18+.5*k)+')';
  document.body.style.setProperty('--glow',(.06+.16*k).toFixed(3));
}
function number(f,animate){
  cancelAnimationFrame(raf);
  if(f<=0){ big.textContent='OFF'; big.classList.add('off'); $('unit').textContent='Unlimited'; shown=0; glow(0); return; }
  big.classList.remove('off'); $('unit').textContent='FPS cap'; glow(f);
  const from=shown>0?shown:(animate?MIN:f);
  if(!animate||RM||from===f){ big.textContent=f; shown=f; return; }
  const t0=performance.now(), dur=Math.min(650,260+Math.abs(f-from)*4);
  const tick=now=>{ const t=Math.min(1,(now-t0)/dur), e=1-Math.pow(1-t,3);
    shown=Math.round(from+(f-from)*e); big.textContent=shown; if(t<1) raf=requestAnimationFrame(tick); };
  raf=requestAnimationFrame(tick);
}
function bump(){ if(RM) return; big.classList.remove('bump'); void big.offsetWidth; big.classList.add('bump'); }
function show(f,animate){
  value=f; place(f,animate); number(f,animate);
  document.querySelectorAll('.presets button').forEach(b=>b.classList.toggle('on',+b.dataset.fps===f));
}
function conn(kind,text){ $('conn').className='conn '+kind; $('connt').textContent=text; }
function sync(kind,text){ $('sync').className='sync '+kind; $('synct').textContent=text; }
let toastT; function toast(msg){ const t=$('toast'); t.textContent=msg; t.classList.add('show'); clearTimeout(toastT); toastT=setTimeout(()=>t.classList.remove('show'),3500); }
function flash(){ if(RM) return; const c=$('main'); c.classList.remove('flash'); void c.offsetWidth; c.classList.add('flash'); }

// ---------- real-time sending (latest value wins, no queue build-up) ----------
let want=null, sending=false;
async function api(path,opts={}){
  const r=await fetch(path,{...opts,headers:{'Content-Type':'application/json','X-Token':token||''}});
  const j=await r.json().catch(()=>({}));
  if(r.status===401) throw new Error('Wrong pairing key – check the key shown on your PC.');
  if(!r.ok) throw new Error(j.error||('Error '+r.status));
  return j;
}
async function flush(){
  sending=true;
  while(want!==null){ const v=want; want=null;
    try{ await api('/api/fps',{method:'POST',body:JSON.stringify({fps:v})}); }
    catch(e){ toast(e.message); sync('err',e.message); }
  }
  sending=false;
}
function setLocal(f,animate){
  f=f<=0?0:Math.max(MIN,Math.min(MAX,Math.round(f)));
  if(f===value) return;
  show(f,animate); lastLocal=Date.now();
  const now=performance.now();
  if(navigator.vibrate && now-lastBuzz>35){ navigator.vibrate(dragging?4:10); lastBuzz=now; }
  want=f; if(!sending) flush();
}

// ---------- live state stream from the PC ----------
function onState(s){
  conn('live','Live');
  if(s.pc) $('foot').textContent=s.pc+' · '+s.backend+' · v'+s.version;
  if(s.error){ sync('err',s.error); }
  else if(s.pending){ sync('busy','Applying'); }
  else{ sync('ok', s.fps>0?'Applied · '+s.fps+' FPS':'Applied · Limiter off'); }
  if(wasPending && !s.pending && !s.error) flash();
  wasPending=s.pending;
  if(s.error && s.error!==lastErr) toast(s.error);
  lastErr=s.error||'';
  remote=s.fps;
  if(first){ first=false; show(s.fps,true); bump(); return; }
  reconcile();
}
function reconcile(){
  clearTimeout(rt);
  if(dragging || remote===null || remote===value) return;
  const wait=600-(Date.now()-lastLocal);
  if(wait>0){ rt=setTimeout(reconcile,wait+20); return; }
  show(remote,true); bump();
}
let es=null;
function stream(){
  if(es) es.close();
  es=new EventSource('/api/events?t='+encodeURIComponent(token||''));
  es.onmessage=e=>{ try{ onState(JSON.parse(e.data)); }catch(err){} };
  es.onerror=async()=>{
    conn('bad','Offline'); sync('err','Reconnecting');
    try{ await api('/api/status'); }catch(e){ if(/pairing key/.test(e.message)){ es.close(); sync('err','Wrong pairing key'); toast(e.message); } }
  };
}

// ---------- slider input ----------
function fpsAt(x){ const r=slider.getBoundingClientRect(); const p=Math.min(1,Math.max(0,(x-r.left)/r.width));
  const v=Math.round(OFF+p*(MAX-OFF)); return v<=OFF?0:v; }
slider.addEventListener('pointerdown',e=>{ dragging=true; slider.setPointerCapture(e.pointerId); slider.classList.add('drag'); setLocal(fpsAt(e.clientX),true); });
slider.addEventListener('pointermove',e=>{ if(dragging) setLocal(fpsAt(e.clientX),false); });
const end=()=>{ if(!dragging) return; dragging=false; slider.classList.remove('drag'); lastLocal=Date.now(); reconcile(); };
slider.addEventListener('pointerup',end); slider.addEventListener('pointercancel',end); slider.addEventListener('lostpointercapture',end);
slider.addEventListener('keydown',e=>{ const d={ArrowRight:1,ArrowUp:1,ArrowLeft:-1,ArrowDown:-1,PageUp:10,PageDown:-10}[e.key]; if(d){ e.preventDefault(); step(d); } });

function step(n){ const cur=value||0; let f=(cur>0?cur:(n>0?MIN-1:0))+n; f=f<MIN?(n<0?0:MIN):Math.min(MAX,f); setLocal(f,true); }
document.querySelectorAll('[data-step]').forEach(b=>{
  let t1,t2; const stop=()=>{ clearTimeout(t1); clearInterval(t2); };
  b.addEventListener('pointerdown',()=>{ step(+b.dataset.step); stop(); t1=setTimeout(()=>{ t2=setInterval(()=>step(+b.dataset.step),70); },380); });
  ['pointerup','pointerleave','pointercancel'].forEach(ev=>b.addEventListener(ev,stop));
  b.addEventListener('contextmenu',e=>e.preventDefault());
});
document.querySelectorAll('[data-fps]').forEach(b=>b.addEventListener('click',()=>{ setLocal(+b.dataset.fps,true); bump(); }));

show(0,false); big.textContent='–'; shown=null;
stream();
document.addEventListener('visibilitychange',()=>{ if(!document.hidden && (!es || es.readyState===2)) stream(); });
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
    meta = {"backend": ctl.backend.name, "version": __version__, "pc": socket.gethostname(),
            "max": MAX_FPS, "min": MIN_FPS}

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

        def _events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            last = -1
            try:
                self.wfile.write(b"retry: 1500\n\n")
                while True:
                    snap = ctl.wait(last, 5.0)
                    ctl.phone_seen = time.time()
                    if snap["v"] == last:
                        self.wfile.write(b": ping\n\n")
                    else:
                        last = snap["v"]
                        self.wfile.write(("data: " + json.dumps({**snap, **meta}) + "\n\n").encode())
                    self.wfile.flush()
            except OSError:
                return

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self._send(200, APP_HTML, "text/html; charset=utf-8")
            if path == "/manifest.json":
                return self._send(200, MANIFEST, "application/manifest+json")
            if path == "/icon.png":
                return self._send(200, icon, "image/png")
            if path in ("/api/status", "/api/events"):
                if not self._authed():
                    return self._send(401, {"error": "unauthorized"})
                if path == "/api/events":
                    return self._events()
                return self._send(200, {**ctl.snapshot(), **meta})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if urlparse(self.path).path != "/api/fps":
                return self._send(404, {"error": "not found"})
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            try:
                n = min(int(self.headers.get("Content-Length", 0)), 1024)
                fps = int(json.loads(self.rfile.read(n) or b"{}").get("fps"))
            except (ValueError, TypeError, AttributeError):
                return self._send(400, {"error": "fps must be a whole number"})
            ctl.request(fps)
            self._send(200, ctl.snapshot())

    return Handler


def start_discovery(port):
    """Answers 'Find my PC' broadcasts from the Android app."""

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


def start_server(ctl, port):
    token = load_token()
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(ctl, token))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    start_discovery(port)
    return srv, token, f"{lan_ip()}:{port}"


# --------------------------------------------------------------------------- #
#  Desktop window (NVIDIA-style, animated)
# --------------------------------------------------------------------------- #
def _hex(c):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def mix(a, b, t):
    t = max(0.0, min(1.0, t))
    ra, ga, ba = _hex(a)
    rb, gb, bb = _hex(b)
    return "#%02x%02x%02x" % (round(ra + (rb - ra) * t), round(ga + (gb - ga) * t), round(ba + (bb - ba) * t))


def run_gui(args):
    import math
    import tkinter as tk
    from tkinter import messagebox

    G, GD, BG, CARD, LINE, DIM, W = "#76b900", "#3d6100", "#000000", "#121212", "#262626", "#8a8a8a", "#ffffff"
    BTN, BTN_H, RED = "#1c1c1c", "#2a2a2a", "#ff4d4d"
    FONT = "Segoe UI"
    errors = []

    root = tk.Tk()
    root.withdraw()
    root.title("PCLimit")
    root.configure(bg=BG)
    root.report_callback_exception = lambda *exc: (errors.append(exc[1]),
                                                   sys.stderr.write("UI error: %r\n" % (exc[1],)))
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
                return 0
            backend = DemoBackend()
    ctl = Controller(backend)
    try:
        srv, token, addr = start_server(ctl, args.port)
    except OSError as e:
        messagebox.showerror("PCLimit", f"Couldn't start on port {args.port}:\n{e}\n\nIs PCLimit already running?")
        return 1

    root.geometry("440x680")
    root.resizable(False, False)
    try:
        root.attributes("-alpha", 0.0)
    except tk.TclError:
        pass
    root.deiconify()

    # ---------- widgets ----------
    class FlatButton(tk.Label):
        """Flat NVIDIA-style button with hover, press, fill animation and hold-to-repeat."""

        def __init__(self, master, text, command, size=11, repeat=False):
            super().__init__(master, text=text, font=(FONT, size, "bold"), fg=W, bg=BTN, pady=9, cursor="hand2")
            self.command, self.repeat = command, repeat
            self.hover, self.on, self.level, self.press = False, False, 0.0, 0.0
            self._job = None
            self.bind("<Enter>", lambda e: self._set(hover=True))
            self.bind("<Leave>", lambda e: (self._set(hover=False), self._stop()))
            self.bind("<ButtonPress-1>", self._down)
            self.bind("<ButtonRelease-1>", lambda e: self._stop())
            buttons.append(self)

        def _set(self, hover):
            self.hover = hover

        def _down(self, e):
            self.press = 1.0
            self.command()
            if self.repeat:
                self._job = self.after(380, self._rep)

        def _rep(self):
            self.command()
            self._job = self.after(70, self._rep)

        def _stop(self):
            if self._job:
                self.after_cancel(self._job)
                self._job = None

        def animate(self):
            goal = 1.0 if self.on else 0.0
            self.level += (goal - self.level) * 0.25
            if abs(goal - self.level) < 0.01:
                self.level = goal
            self.press *= 0.8
            base = mix(BTN_H if self.hover else BTN, G, self.level)
            bg = mix(base, "#ffffff", self.press * 0.25)
            fg = mix(W, "#000000", self.level)
            if bg != self.cget("bg") or fg != self.cget("fg"):
                self.config(bg=bg, fg=fg)

    buttons = []

    def card(title):
        outer = tk.Frame(root, bg=CARD)
        outer.pack(fill="x", padx=22, pady=(12, 0))
        tk.Frame(outer, bg=G, width=3).pack(side="left", fill="y")
        inner = tk.Frame(outer, bg=CARD)
        inner.pack(side="left", fill="both", expand=True, padx=18, pady=14)
        tk.Label(inner, text=title, font=(FONT, 8, "bold"), fg=G, bg=CARD).pack(anchor="w")
        return inner

    head = tk.Frame(root, bg=BG)
    head.pack(fill="x", padx=22, pady=(20, 0))
    tk.Frame(head, bg=G, width=8, height=34).pack(side="left")
    tt = tk.Frame(head, bg=BG)
    tt.pack(side="left", padx=10)
    tk.Label(tt, text="PCLIMIT", font=(FONT, 18, "bold"), fg=W, bg=BG).pack(anchor="w")
    tk.Label(tt, text="FPS CONTROL", font=(FONT, 8, "bold"), fg=G, bg=BG).pack(anchor="w")
    phone_lbl = tk.Label(head, text="◆  WAITING FOR PHONE", font=(FONT, 8, "bold"), fg=DIM, bg=BG)
    phone_lbl.pack(side="right")
    rule = tk.Canvas(root, height=2, bg=BG, highlightthickness=0)
    rule.pack(fill="x", padx=22, pady=(14, 4))

    main = card("FRAME RATE LIMIT")
    big = tk.Label(main, text="OFF", font=(FONT, 58, "bold"), fg=DIM, bg=CARD)
    big.pack(pady=(2, 0))
    unit = tk.Label(main, text="UNLIMITED", font=(FONT, 9, "bold"), fg=G, bg=CARD)
    unit.pack()

    SW, SH, PAD = 344, 50, 14
    span = SW - 2 * PAD
    cv = tk.Canvas(main, width=SW, height=SH, bg=CARD, highlightthickness=0, cursor="hand2")
    cv.pack(pady=(10, 0))
    marks = tk.Canvas(main, width=SW, height=16, bg=CARD, highlightthickness=0)
    marks.pack()

    def x_for(v):
        return PAD + (v - 19) / (MAX_FPS - 19) * span

    mark_ids = {}
    for v, t in ((0, "OFF"), (60, "60"), (90, "90"), (120, "120"), (144, "144")):
        mark_ids[v] = marks.create_text(x_for(max(v, 19)), 8, text=t, fill=DIM, font=(FONT, 8, "bold"))

    steps = tk.Frame(main, bg=CARD)
    steps.pack(fill="x", pady=(12, 0))
    status = tk.Label(main, text="", font=(FONT, 8, "bold"), fg=DIM, bg=CARD)
    status.pack(pady=(10, 0))

    pin = card("PRESETS")
    grid = tk.Frame(pin, bg=CARD)
    grid.pack(fill="x", pady=(8, 0))

    cin = card("CONNECT YOUR PHONE")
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

    # ---------- state + interaction ----------
    snap0 = ctl.snapshot()
    st = {"target": snap0["fps"], "remote": snap0["fps"], "disp": 19.0, "drawn": None, "dragging": False, "local": 0.0,
          "v": -1, "pending": False, "flash": 0.0, "start": time.time(), "shown_num": None, "err": ""}

    def set_local(fps, instant=False):
        fps = clamp(fps)
        st["target"] = fps
        st["local"] = time.time()
        if instant:
            st["disp"] = 19.0 if fps <= 0 else float(fps)
        ctl.request(fps)  # returns immediately; applied in the background

    def step(n):
        cur = st["target"]
        f = (cur if cur > 0 else (MIN_FPS - 1 if n > 0 else 0)) + n
        set_local((0 if n < 0 else MIN_FPS) if f < MIN_FPS else min(MAX_FPS, f))

    for i, n in enumerate((-5, -1, 1, 5)):
        steps.columnconfigure(i, weight=1, uniform="s")
        FlatButton(steps, ("−" if n < 0 else "+") + str(abs(n)), lambda n=n: step(n), repeat=True).grid(
            row=0, column=i, sticky="ew", padx=3)

    presets = []
    for i, val in enumerate((0, 30, 60, 75, 120, 144)):
        grid.columnconfigure(i, weight=1, uniform="p")
        b = FlatButton(grid, "OFF" if val == 0 else str(val), lambda v=val: set_local(v), 10)
        b.grid(row=0, column=i, sticky="ew", padx=2)
        presets.append((b, val))

    def fps_at(x):
        v = round(19 + (min(max(x, PAD), PAD + span) - PAD) / span * (MAX_FPS - 19))
        return 0 if v <= 19 else v

    def on_press(e):
        st["dragging"] = True
        set_local(fps_at(e.x))  # tap: thumb glides there

    def on_drag(e):
        st["dragging"] = True
        set_local(fps_at(e.x), instant=True)  # drag: follows the cursor exactly

    def on_release(e):
        st["dragging"] = False
        st["local"] = time.time()

    cv.bind("<ButtonPress-1>", on_press)
    cv.bind("<B1-Motion>", on_drag)
    cv.bind("<ButtonRelease-1>", on_release)
    root.bind("<Left>", lambda e: step(-1))
    root.bind("<Right>", lambda e: step(1))
    root.bind("<Down>", lambda e: step(-5))
    root.bind("<Up>", lambda e: step(5))

    def draw_slider(now):
        d = st["disp"]
        x = x_for(d)
        cy = SH // 2
        fl = max(0.0, 1 - (now - st["flash"]) / 0.6)
        drag = st["dragging"]
        cv.delete("all")
        cv.create_rectangle(PAD, cy - 5, PAD + span, cy + 5, fill=LINE, width=0)
        # gradient fill (dark green -> green)
        segs = 24
        for i in range(segs):
            x0 = PAD + (x - PAD) * i / segs
            x1 = PAD + (x - PAD) * (i + 1) / segs + 1
            cv.create_rectangle(x0, cy - 5, x1, cy + 5, fill=mix(GD, G, min(1, i / segs * 1.6)), width=0)
        for v in (60, 90, 120):
            tx = x_for(v)
            cv.create_line(tx, cy - 9, tx, cy + 9, fill="#333333" if tx > x else mix(G, "#ffffff", .3), width=2)
        grow = 3 if drag else 0
        h, w = 18 + grow, 11 + grow // 2
        glow = mix(CARD, G, 0.45 + 0.55 * max(fl, 1 if drag else 0))
        cv.create_polygon(x - w + 4 - 3, cy - h - 3, x + w + 4 + 3, cy - h - 3, x + w - 4 + 3, cy + h + 3,
                          x - w - 4 - 3, cy + h + 3, fill=glow, width=0)
        cv.create_polygon(x - w + 4, cy - h, x + w + 4, cy - h, x + w - 4, cy + h, x - w - 4, cy + h,
                          fill=mix(W, G, fl * 0.5), outline="#000000", width=2)

    def frame():
        now = time.time()
        # live state from controller (phone, PC, driver)
        if ctl.version != st["v"]:
            s = ctl.snapshot()
            st["v"] = s["v"]
            st["remote"] = s["fps"]
            if st["pending"] and not s["pending"] and not s["error"]:
                st["flash"] = now
            st["pending"] = s["pending"]
            st["err"] = s["error"]
            if s["error"]:
                status.config(text=s["error"], fg=RED)
            elif s["pending"]:
                status.config(text="APPLYING…", fg=DIM)
            else:
                status.config(text=("● LIVE  ·  CAPPED AT %d FPS" % s["fps"]) if s["fps"] else "● LIVE  ·  LIMITER OFF",
                              fg=G)
        if not st["dragging"] and now - st["local"] > 0.6 and st["remote"] != st["target"]:
            st["target"] = st["remote"]
        # ease the slider / number towards the target
        goal = 19.0 if st["target"] <= 0 else float(st["target"])
        if not st["dragging"]:
            st["disp"] += (goal - st["disp"]) * 0.2
            if abs(goal - st["disp"]) < 0.25:
                st["disp"] = goal
        if st["disp"] != st["drawn"] or now - st["flash"] < 0.7 or st["dragging"]:
            draw_slider(now)
            st["drawn"] = st["disp"]
            n = round(st["disp"])
            if n != st["shown_num"]:
                st["shown_num"] = n
                if n <= 19:
                    big.config(text="OFF", fg=DIM)
                    unit.config(text="UNLIMITED")
                else:
                    big.config(text=str(n), fg=mix(W, G, 0.15 * n / MAX_FPS))
                    unit.config(text="FPS CAP")
                for v, mid in mark_ids.items():
                    marks.itemconfigure(mid, fill=G if v == st["target"] else DIM)
        for b, val in presets:
            b.on = val == st["target"]
        for b in buttons:
            b.animate()
        # phone indicator pulse
        if now - ctl.phone_seen < 12:
            phone_lbl.config(text="◆  PHONE CONNECTED", fg=mix(GD, G, 0.55 + 0.45 * math.sin(now * 4)))
        elif phone_lbl.cget("text") != "◆  WAITING FOR PHONE":
            phone_lbl.config(text="◆  WAITING FOR PHONE", fg=DIM)
        # intro: fade window in, draw header rule
        t = min(1.0, (now - st["start"]) / 0.5)
        if t < 1.0 or not st.get("intro_done"):
            e = 1 - (1 - t) ** 3
            try:
                root.attributes("-alpha", e)
            except tk.TclError:
                pass
            rule.delete("all")
            rule.create_rectangle(0, 0, max(1, rule.winfo_width()) * e, 2, fill=G, width=0)
            st["intro_done"] = t >= 1.0
        root.after(16, frame)

    def on_close():
        srv.shutdown()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    frame()

    if args.selftest:
        # Drives the UI automatically (used by the build to catch errors).
        class E:
            def __init__(self, x):
                self.x = x

        script = [
            lambda: set_local(60), lambda: set_local(0), lambda: step(5), lambda: step(-1),
            lambda: on_press(E(200)), lambda: on_drag(E(250)), lambda: on_drag(E(330)), lambda: on_release(E(330)),
            lambda: presets[5][0]._down(None), lambda: presets[0][0]._down(None),
            lambda: ctl.request(90),
        ]
        for i, fn in enumerate(script):
            root.after(300 + i * 250, fn)

        def finish():
            snap = ctl.snapshot()
            if snap["fps"] != 90 or snap["pending"]:
                errors.append(RuntimeError("unexpected final state %r" % (snap,)))
            on_close()

        root.after(int(args.selftest * 1000), finish)

    root.mainloop()
    if errors:
        print("Self-test failed: %d error(s)" % len(errors))
        return 1
    if args.selftest:
        print("Self-test passed")
    return 0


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
            return 1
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
    return 0


def main():
    ap = argparse.ArgumentParser(description="PCLimit - control your FPS cap from your phone")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--demo", action="store_true", help="try PCLimit without changing anything")
    ap.add_argument("--nogui", action="store_true", help="console only, no window")
    ap.add_argument("--selftest", type=float, default=0, help=argparse.SUPPRESS)
    args = ap.parse_args()
    sys.exit(run_console(args) if args.nogui else run_gui(args))


if __name__ == "__main__":
    main()
