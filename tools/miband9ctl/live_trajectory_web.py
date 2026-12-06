#!/usr/bin/env python3
"""Browser-based live trajectory display for Mi Band 9 SportXms IMU.

Same live stream as live_sportxms_web.py (adb logcat -> nonce-matched packets),
but the browser integrates the raw 100Hz stream in real time:
  attitude (accel gravity vector + relative yaw integration)
  -> linear accel (rotate to world, remove gravity)
  -> trapezoidal velocity integration
  -> trapezoidal position integration
and draws the growing 3D trajectory with body axes at the moving point.

Pure double integration drifts (no GPS/ZUPT correction) - that is expected and
shown honestly. Use the RESET button to clear the trajectory.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from live_sportxms_web import (  # reuse the proven stream machinery
    DEFAULT_PACKAGE,
    SharedState,
    broadcast_probe,
    clear_logcat,
    extract_payload,
    logcat_reader,
    start_logcat,
)


HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Mi Band 9 Live Trajectory</title>
<style>
:root{--bg:#03050a;--panel:#0b111b;--line:#24314a;--ink:#f5f8ff;--muted:#8ea0bd;--blue:#75b7ff;--green:#69f0a6;--red:#ff667f;--amber:#ffd166;--purple:#b99cff}
*{box-sizing:border-box}
body{margin:0;overflow:hidden;background:radial-gradient(circle at 20% 0%,#1a2440 0,#03050a 48%,#010204 100%);color:var(--ink);font:14px/1.4 -apple-system,BlinkMacSystemFont,"SF Pro Text",Arial,sans-serif}
.shell{height:100vh;display:grid;grid-template-columns:1fr 360px;gap:14px;padding:14px}
.card{background:rgba(11,17,27,.94);border:1px solid rgba(117,183,255,.18);border-radius:24px;box-shadow:0 25px 90px rgba(0,0,0,.42);padding:16px;display:flex;flex-direction:column;min-height:0}
.title{font-size:24px;font-weight:900;letter-spacing:-.045em}
.sub{color:var(--muted);margin-top:4px;font-size:12px}
.status{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
.pill{border:1px solid var(--line);background:#101827;color:#d7e6ff;border-radius:999px;padding:6px 10px;font-weight:750;font-size:12px}
.live{background:var(--green);color:#04100a}.wait{background:var(--amber);color:#171004}
canvas{width:100%;height:100%;display:block}
.viz{flex:1;min-height:420px;margin-top:12px;border-radius:22px;border:1px solid rgba(255,255,255,.07);background:radial-gradient(circle at center,rgba(117,183,255,.14),rgba(0,0,0,.24) 54%,rgba(0,0,0,.42));overflow:hidden;position:relative}
.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:12px}
.metric{background:#101827;border:1px solid var(--line);border-radius:18px;padding:10px}
.metric b{display:block;font-size:22px;letter-spacing:-.04em;font-variant-numeric:tabular-nums}
.metric span{font-size:11px;color:var(--muted)}
.readout{font:11.5px Menlo,monospace;color:#dbe8ff;white-space:pre-wrap;margin-top:10px;flex:1;overflow:auto}
button{margin-top:10px;background:#1b2740;border:1px solid var(--line);color:var(--ink);border-radius:14px;padding:10px 14px;font-weight:800;cursor:pointer}
button:hover{background:#243452}
.note{color:var(--muted);font-size:12px;margin-top:8px}
.legend{display:flex;gap:10px;color:var(--muted);font-size:12px;margin-top:6px}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:4px}
</style>
</head>
<body>
<div class="shell">
<main class="card">
  <div class="title">Mi Band 9 · Live Trajectory</div>
  <div class="sub">实时双积分：姿态 → 线加速度 → 速度 → 位置。无修正会漂移，RESET 清空轨迹。</div>
  <div class="status"><span id="livePill" class="pill wait">WAITING</span><span id="status" class="pill">status</span><span id="device" class="pill">device</span><span id="count" class="pill">0 samples</span></div>
  <div class="viz"><canvas id="traj"></canvas></div>
  <div class="metrics">
    <div class="metric"><b id="px">—</b><span>position x (m)</span></div>
    <div class="metric"><b id="py">—</b><span>position y (m)</span></div>
    <div class="metric"><b id="pz">—</b><span>position z (m)</span></div>
    <div class="metric"><b id="speed">—</b><span>speed (m/s)</span></div>
  </div>
  <button id="reset">RESET TRAJECTORY</button>
</main>
<aside class="card">
  <div class="legend"><span><i class="dot" style="background:#ff667f"></i>X</span><span><i class="dot" style="background:#69f0a6"></i>Y</span><span><i class="dot" style="background:#75b7ff"></i>Z</span></div>
  <div class="readout" id="readout">等待数据…</div>
  <canvas id="accel" style="height:110px;margin-top:10px;border-radius:16px;background:#05070c;border:1px solid rgba(255,255,255,.07)"></canvas>
  <canvas id="vel" style="height:110px;margin-top:10px;border-radius:16px;background:#05070c;border:1px solid rgba(255,255,255,.07)"></canvas>
  <div class="note">积分起点：第一个样本处姿态由重力矢量初始化，yaw=0。线加速度已去重力。</div>
</aside>
</div>
<script>
let state=null,lastPacket=0,sampleQ=[],cur=null,lastStep=performance.now();
let pose={pitch:0,roll:0,yaw:0};
let P=[],V=[],A=[],tPrev=null,vPrev=null,initBuf=[],inited=false;
const $=id=>document.getElementById(id);
const fmt=(n,d=2)=>(Number(n)||0).toFixed(d);
const clamp=(v,a,b)=>Math.max(a,Math.min(b,v));
const GRAV=9.81;

async function poll(){
  try{
    let r=await fetch('/api/state?ts='+Date.now(),{cache:'no-store'});
    state=await r.json();
    let p=state.latest;
    if(p&&p.index!==lastPacket){
      lastPacket=p.index;
      let samples=(p.samples&&p.samples.length)?p.samples:[];
      for(const s of samples){s.packet=p.index; sampleQ.push(s)}
      if(sampleQ.length>120) sampleQ=sampleQ.slice(-60);
    }
  }catch(e){$('status').textContent='api error'}
  setTimeout(poll,30);
}

function consumeSample(now){
  if(sampleQ.length>24){sampleQ=sampleQ.slice(-10); lastStep=now-10}
  if(!cur&&sampleQ.length) cur=sampleQ.shift();
  while(sampleQ.length && now-lastStep>=10){cur=sampleQ.shift(); lastStep+=10}
  if(now-lastStep>60) lastStep=now;
  if(!cur) return;
  const s=cur;
  // initialise attitude from the mean of the first 25 samples, then integrate
  if(!inited){
    initBuf.push(s);
    if(initBuf.length>=25){
      let mx=0,my=0,mz=0; for(const b of initBuf){mx+=b.ax;my+=b.ay;mz+=b.az}
      mx/=initBuf.length;my/=initBuf.length;mz/=initBuf.length;
      pose.pitch=Math.atan2(-mx,Math.sqrt(my*my+mz*mz));
      pose.roll=Math.atan2(my,mz);
      inited=true; initBuf=[];
    }
    return;
  }
  // light smoothing for the attitude channel
  for(const k of ['ax','ay','az']) s[k+'f']=s[k+'f']===undefined?s[k]:s[k+'f']*0.7+s[k]*0.3;
  // attitude: gravity vector for pitch/roll, relative yaw integration
  const ax=s.axf??s.ax, ay=s.ayf??s.ay, az=s.azf??s.az;
  const targetPitch=Math.atan2(-ax,Math.sqrt(ay*ay+az*az));
  const targetRoll=Math.atan2(ay,az);
  pose.pitch=pose.pitch*0.8+targetPitch*0.2;
  pose.roll =pose.roll *0.8+targetRoll *0.2;
  pose.yaw += (s.gz||0)*0.010;
  // integrate: linear accel in world frame (sample timestamps are microseconds)
  const dtMs=(s.t!==undefined&&tPrev!==null)?Math.max(1,Math.min(50,(s.t-tPrev)/1000)):10;
  const dt=dtMs/1000;
  const aWorld=rot({x:ax,y:ay,z:az});
  const lin={x:aWorld.x, y:aWorld.y, z:aWorld.z-GRAV};
  const vNow={x:vPrev? vPrev.x+0.5*(lin.x+(A.length?A[A.length-1].x:lin.x))*dt :0,
              y:vPrev? vPrev.y+0.5*(lin.y+(A.length?A[A.length-1].y:lin.y))*dt :0,
              z:vPrev? vPrev.z+0.5*(lin.z+(A.length?A[A.length-1].z:lin.z))*dt :0};
  // trapezoid on stored arrays
  const pAcc={x:0,y:0,z:0};
  const pPrev=P.length?P[P.length-1]:{x:0,y:0,z:0};
  const vPrev2=vPrev||{x:0,y:0,z:0};
  pAcc.x=pPrev.x+0.5*(vPrev2.x+vNow.x)*dt;
  pAcc.y=pPrev.y+0.5*(vPrev2.y+vNow.y)*dt;
  pAcc.z=pPrev.z+0.5*(vPrev2.z+vNow.z)*dt;
  A.push({x:lin.x,y:lin.y,z:lin.z,t:performance.now()});
  V.push(vNow);
  P.push(pAcc);
  if(A.length>4000){A.splice(0,A.length-4000); V.splice(0,V.length-4000); P.splice(0,P.length-4000)}
  tPrev=s.t; vPrev=vNow;
}

function rot(v){
  let x=v.x,y=v.y,z=v.z;
  const cp=Math.cos(pose.pitch),sp=Math.sin(pose.pitch),cr=Math.cos(pose.roll),sr=Math.sin(pose.roll),cy=Math.cos(pose.yaw),sy=Math.sin(pose.yaw);
  let y1=y*cp-z*sp,z1=y*sp+z*cp; y=y1; z=z1;
  let x2=x*cr+z*sr,z2=-x*sr+z*cr; x=x2; z=z2;
  let x3=x*cy-y*sy,y3=x*sy+y*cy;
  return {x:x3,y:y3,z};
}
function project(v,W,H,cx,cy,scale){
  return {x:cx+v.x*scale, y:cy-v.y*scale};
}
function draw(){
  consumeSample(performance.now());
  const c=$('traj'),ctx=c.getContext('2d'),dpr=devicePixelRatio||1;
  const w=c.clientWidth*dpr,h=c.clientHeight*dpr;
  if(c.width!==w){c.width=w;c.height=h}
  ctx.clearRect(0,0,w,h);
  ctx.save(); ctx.scale(dpr,dpr);
  const W=c.clientWidth,H=c.clientHeight;
  if(P.length<2){
    ctx.fillStyle='#ffd166'; ctx.font='900 30px -apple-system'; ctx.textAlign='center';
    ctx.fillText('WAITING FOR LIVE SAMPLES',W/2,H/2);
    ctx.restore(); updateText(); requestAnimationFrame(draw); return;
  }
  // auto-fit bounds
  let minX=1e9,maxX=-1e9,minY=1e9,maxY=-1e9,minZ=1e9,maxZ=-1e9;
  for(const p of P){minX=Math.min(minX,p.x);maxX=Math.max(maxX,p.x);minY=Math.min(minY,p.y);maxY=Math.max(maxY,p.y);minZ=Math.min(minZ,p.z);maxZ=Math.max(maxZ,p.z)}
  const span=Math.max(maxX-minX,maxY-minY,maxZ-minZ,0.05);
  const cx=(minX+maxX)/2, cy=(minY+maxY)/2, cz=(minZ+maxZ)/2;
  const scale=(Math.min(W,H)*0.42)/span;
  const proj=p=>project({x:(p.x-cx)*1,y:(p.y-cy)*1,z:(p.z-cz)*1},W,H,W/2,H/2,scale);
  // grid floor at trajectory mid-z
  ctx.strokeStyle='rgba(117,183,255,.10)'; ctx.lineWidth=1;
  for(let g=-2;g<=2;g++){
    const a=proj({x:minX+(maxX-minX)*(g+2)/4,y:minY,z:cz}),b=proj({x:minX+(maxX-minX)*(g+2)/4,y:maxY,z:cz});
    ctx.beginPath();ctx.moveTo(a.x,a.y);ctx.lineTo(b.x,b.y);ctx.stroke();
    const c2=proj({x:minX,y:minY+(maxY-minY)*(g+2)/4,z:cz}),d2=proj({x:maxX,y:minY+(maxY-minY)*(g+2)/4,z:cz});
    ctx.beginPath();ctx.moveTo(c2.x,c2.y);ctx.lineTo(d2.x,d2.y);ctx.stroke();
  }
  // trajectory line
  ctx.strokeStyle='#75b7ff'; ctx.lineWidth=2.2;
  ctx.beginPath();
  P.forEach((p,i)=>{const q=proj(p); if(i===0)ctx.moveTo(q.x,q.y);else ctx.lineTo(q.x,q.y)});
  ctx.stroke();
  // start / end markers
  const ps=proj(P[0]),pe=proj(P[P.length-1]);
  ctx.fillStyle='#69f0a6'; ctx.beginPath();ctx.arc(ps.x,ps.y,5,0,Math.PI*2);ctx.fill();
  ctx.fillStyle='#ff667f'; ctx.beginPath();ctx.arc(pe.x,pe.y,6,0,Math.PI*2);ctx.fill();
  // body axes at current point
  const q=rot({x:1,y:0,z:0}),r2=rot({x:0,y:1,z:0}),r3=rot({x:0,y:0,z:1});
  const L=span*0.12;
  function axisLine(dir,color){
    const base=pe, tip=proj({x:P[P.length-1].x-cx+dir.x*L,y:P[P.length-1].y-cy+dir.y*L,z:P[P.length-1].z-cz+dir.z*L});
    ctx.strokeStyle=color;ctx.lineWidth=3.5;
    ctx.beginPath();ctx.moveTo(base.x,base.y);ctx.lineTo(tip.x,tip.y);ctx.stroke();
  }
  axisLine(q,'#ff667f'); axisLine(r2,'#69f0a6'); axisLine(r3,'#75b7ff');
  ctx.restore(); updateText(); requestAnimationFrame(draw);
}
function chart(id,series,colors){
  const c=$(id); if(!c)return;
  const ctx=c.getContext('2d'),dpr=devicePixelRatio||1,w=c.clientWidth*dpr,h=c.clientHeight*dpr;
  if(c.width!==w){c.width=w;c.height=h}
  ctx.clearRect(0,0,w,h);
  const hist=A.slice(-240);
  if(hist.length<2)return;
  let lo=1e9,hi=-1e9;
  for(const p of hist)for(const k of ['x','y','z']){const v=Number(p[k])||0;lo=Math.min(lo,v);hi=Math.max(hi,v)}
  const sp=(hi-lo)||1;
  ['x','y','z'].forEach((k,i)=>{
    ctx.strokeStyle=colors[i];ctx.lineWidth=1.6*dpr;ctx.beginPath();
    hist.forEach((p,j)=>{const x=j/(hist.length-1)*w,y=h-((Number(p[k])||0)-lo)/sp*h;if(j===0)ctx.moveTo(x,y);else ctx.lineTo(x,y)});
    ctx.stroke();
  });
}
function updateText(){
  const live=state&&state.status==='live'&&state.last_packet_age_ms<1000;
  $('livePill').textContent=live?'LIVE':'WAITING';
  $('livePill').className='pill '+(live?'live':'wait');
  $('status').textContent=state?`${state.status} ${Math.round((state.age_ms||0)/1000)}s`:'';
  $('device').textContent=state&&state.device_info?`connected=${state.device_info.device_connected}`:'device';
  $('count').textContent=P.length+' samples';
  const p=P[P.length-1], v=V[V.length-1];
  $('px').textContent=fmt(p?p.x:0,2);
  $('py').textContent=fmt(p?p.y:0,2);
  $('pz').textContent=fmt(p?p.z:0,2);
  const spd=v?Math.sqrt(v.x*v.x+v.y*v.y+v.z*v.z):0;
  $('speed').textContent=fmt(spd,2);
  $('readout').textContent=
    `samples integrated: ${P.length}\n`+
    `position: ${fmt(p?p.x:0,3)}, ${fmt(p?p.y:0,3)}, ${fmt(p?p.z:0,3)} m\n`+
    `velocity: ${fmt(v?v.x:0,3)}, ${fmt(v?v.y:0,3)}, ${fmt(v?v.z:0,3)} m/s\n`+
    `speed: ${fmt(spd,3)} m/s\n`+
    `attitude: pitch ${fmt(pose.pitch*57.3,1)}°, roll ${fmt(pose.roll*57.3,1)}°, yaw(rel) ${fmt(pose.yaw*57.3,1)}°\n`+
    `drift note: pure double integration, no correction\n`+
    `raw log: ${state?state.raw_log:''}`;
  chart('accel',null,['#ff667f','#69f0a6','#75b7ff']);
}
$('reset').addEventListener('click',()=>{P=[];V=[];A=[];tPrev=null;vPrev=null;initBuf=[];inited=false;pose={pitch:0,roll:0,yaw:0}});
poll(); requestAnimationFrame(draw);
</script>
</body></html>
"""


def make_handler(state: SharedState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path in {"/", "/index.html"}:
                body = HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/state":
                body = json.dumps(state.snapshot(), ensure_ascii=False).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()

    return Handler


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial")
    parser.add_argument("--package", default=DEFAULT_PACKAGE)
    parser.add_argument("--duration-ms", type=int, default=600000)
    parser.add_argument("--sport-type", type=int, default=812)
    parser.add_argument("--did", default="")
    parser.add_argument("--start", dest="start", action="store_true", default=True)
    parser.add_argument("--no-start", dest="start", action="store_false")
    parser.add_argument("--adb-timeout", type=int, default=30)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--out", default="artifacts/sport_xms_probe/live_trajectory")
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--calibration", default="")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.duration_ms = max(500, min(args.duration_ms, 600000))
    request_id = uuid.uuid4().hex[:12]
    nonce = uuid.uuid4().hex
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    raw_path = outdir / f"live_trajectory_{time.strftime('%Y%m%d_%H%M%S')}.log"
    port = args.port
    url = f"http://{args.host}:{port}/"
    if args.dry_run:
        print(json.dumps({"url": url, "duration_ms": args.duration_ms, "raw_log": str(raw_path)}, ensure_ascii=False, indent=2))
        return 0
    calibration = {}
    if args.calibration:
        calibration = json.loads(Path(args.calibration).read_text(encoding="utf-8"))
    state = SharedState(request_id=request_id, nonce=nonce, duration_ms=args.duration_ms,
                       raw_log=str(raw_path), calibration=calibration)
    clear_logcat(args.serial)
    logcat = start_logcat(args.serial)
    reader = threading.Thread(target=logcat_reader, args=(logcat, state, raw_path), daemon=True)
    reader.start()
    server = ThreadingHTTPServer((args.host, port), make_handler(state))
    sent = broadcast_probe(args, request_id, nonce)
    if sent.returncode != 0:
        state.failed = True
        state.status = "broadcast_failed"
        state.error = (sent.stderr or sent.stdout or "broadcast_failed").strip()
    print(f"READY {url} duration_ms={args.duration_ms} raw_log={raw_path}", flush=True)
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        logcat.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
