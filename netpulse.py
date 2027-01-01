#!/usr/bin/env python3
"""
netpulse - continuous internet speed monitor (stdlib only, Python 3.8+)

Measures latency, download and upload against Cloudflare's speed test
endpoints on a loop, logs everything to a CSV, and serves a live
dashboard at http://localhost:8765 so you can check in while AFK.

Usage:
    python netpulse.py                      # test every 60s
    python netpulse.py --interval 30        # test every 30s
    python netpulse.py --duration 8         # longer, more accurate tests
    python netpulse.py --no-upload          # download only (saves data)
    python netpulse.py --port 9000          # different dashboard port
    python netpulse.py --no-dash            # terminal only

Stop with Ctrl+C.
"""
import argparse
import csv
import json
import os
import statistics
import threading
import time
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://speed.cloudflare.com"
HEADERS = {"User-Agent": "Mozilla/5.0 (netpulse speed monitor)"}
LOG_FILE = "netpulse_log.csv"
FIELDS = ["time", "latency_ms", "down_mbps", "up_mbps", "status"]

samples = []
lock = threading.Lock()


# ---------------------------------------------------------------- measuring
def measure_latency(n=5):
    times = []
    for _ in range(n):
        req = urllib.request.Request(f"{BASE}/__down?bytes=0", headers=HEADERS)
        t0 = time.perf_counter()
        urllib.request.urlopen(req, timeout=10).read()
        times.append((time.perf_counter() - t0) * 1000)
    return statistics.median(times)


def run_workers(worker, duration, threads):
    """Run `worker` in parallel threads; returns total bytes moved."""
    counter = [0]
    clock = threading.Lock()
    deadline = time.perf_counter() + duration

    def add(n):
        with clock:
            counter[0] += n

    ts = [threading.Thread(target=worker, args=(deadline, add), daemon=True)
          for _ in range(threads)]
    start = time.perf_counter()
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=duration + 15)
    elapsed = max(time.perf_counter() - start, 0.001)
    return counter[0], elapsed


def down_worker(deadline, add):
    while time.perf_counter() < deadline:
        req = urllib.request.Request(f"{BASE}/__down?bytes=25000000", headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                while time.perf_counter() < deadline:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    add(len(chunk))
        except Exception:
            return


def up_worker(deadline, add):
    payload = os.urandom(1_000_000)
    while time.perf_counter() < deadline:
        req = urllib.request.Request(f"{BASE}/__up", data=payload,
                                     headers=HEADERS, method="POST")
        try:
            urllib.request.urlopen(req, timeout=15).read()
            add(len(payload))
        except Exception:
            return


def measure(duration, do_upload, threads=4):
    latency = measure_latency()
    b, t = run_workers(down_worker, duration, threads)
    down = b * 8 / t / 1e6
    up = 0.0
    if do_upload:
        b, t = run_workers(up_worker, max(duration * 0.6, 2), threads)
        up = b * 8 / t / 1e6
    return latency, down, up


# ------------------------------------------------------------------ logging
def load_history():
    if not os.path.exists(LOG_FILE):
        return
    with open(LOG_FILE, newline="") as f:
        for row in csv.DictReader(f):
            try:
                samples.append({
                    "time": row["time"],
                    "latency_ms": float(row["latency_ms"]),
                    "down_mbps": float(row["down_mbps"]),
                    "up_mbps": float(row["up_mbps"]),
                    "status": row["status"],
                })
            except (KeyError, ValueError):
                pass
    del samples[:-1000]


def append_log(row):
    new = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)


# ---------------------------------------------------------------- dashboard
PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>netpulse</title>
<style>
:root{color-scheme:light dark;--bg:#fff;--fg:#1a1a1a;--mut:#777;--card:#f3f3f3;--d:#1d9bf0;--u:#00b87a}
@media(prefers-color-scheme:dark){:root{--bg:#111;--fg:#eee;--mut:#999;--card:#1c1c1c}}
body{margin:0;padding:20px;background:var(--bg);color:var(--fg);font:15px system-ui,sans-serif}
h1{font-size:18px;margin:0 0 14px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin-bottom:14px}
.c{background:var(--card);border-radius:10px;padding:12px}
.c small{color:var(--mut);display:block}.c b{font-size:24px}
canvas{width:100%;height:260px;background:var(--card);border-radius:10px}
.k{color:var(--mut);margin-top:8px;font-size:13px}
</style></head><body>
<h1>netpulse <span id="st" style="color:var(--mut);font-weight:400"></span></h1>
<div class="grid">
<div class="c"><small>Download</small><b id="d">-</b> Mbps</div>
<div class="c"><small>Upload</small><b id="u">-</b> Mbps</div>
<div class="c"><small>Latency</small><b id="l">-</b> ms</div>
<div class="c"><small>Avg down</small><b id="ad">-</b></div>
<div class="c"><small>Min / Max down</small><b id="mm" style="font-size:18px">-</b></div>
<div class="c"><small>Drops</small><b id="dr">-</b></div>
</div>
<canvas id="cv"></canvas>
<div class="k"><span style="color:var(--d)">&#9632;</span> download &nbsp;
<span style="color:var(--u)">&#9632;</span> upload &nbsp; last 120 tests</div>
<script>
const $=id=>document.getElementById(id);
function draw(rows){
  const cv=$("cv"),r=devicePixelRatio||1;
  cv.width=cv.clientWidth*r;cv.height=cv.clientHeight*r;
  const g=cv.getContext("2d");g.scale(r,r);
  const W=cv.clientWidth,H=cv.clientHeight,p=28;
  const max=Math.max(10,...rows.map(x=>Math.max(x.down_mbps,x.up_mbps)))*1.1;
  g.strokeStyle="rgba(128,128,128,.25)";g.fillStyle="#888";g.font="11px system-ui";
  for(let i=0;i<=4;i++){const y=p/2+(H-p)*i/4;g.beginPath();g.moveTo(34,y);g.lineTo(W-6,y);g.stroke();
    g.fillText(Math.round(max*(1-i/4)),2,y+4);}
  const line=(key,col)=>{g.beginPath();g.strokeStyle=col;g.lineWidth=2;
    rows.forEach((x,i)=>{const px=34+(W-40)*(rows.length<2?0:i/(rows.length-1));
      const py=p/2+(H-p)*(1-x[key]/max);i?g.lineTo(px,py):g.moveTo(px,py);});g.stroke();};
  line("down_mbps","#1d9bf0");line("up_mbps","#00b87a");
}
async function tick(){
  try{
    const rows=(await (await fetch("/data")).json()).slice(-120);
    if(!rows.length){$("st").textContent="waiting for first test...";return;}
    const last=rows[rows.length-1],ok=rows.filter(x=>x.status==="ok"),dn=ok.map(x=>x.down_mbps);
    $("d").textContent=last.down_mbps.toFixed(1);$("u").textContent=last.up_mbps.toFixed(1);
    $("l").textContent=last.latency_ms.toFixed(0);
    $("ad").textContent=dn.length?(dn.reduce((a,b)=>a+b,0)/dn.length).toFixed(1):"-";
    $("mm").textContent=dn.length?Math.min(...dn).toFixed(0)+" / "+Math.max(...dn).toFixed(0):"-";
    $("dr").textContent=rows.length-ok.length;
    $("st").textContent=last.status==="ok"?"- last test "+last.time:"- OFFLINE at "+last.time;
    draw(rows);
  }catch(e){$("st").textContent="- dashboard disconnected";}
}
tick();setInterval(tick,3000);addEventListener("resize",tick);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/data":
            with lock:
                body = json.dumps(samples).encode()
            ctype = "application/json"
        else:
            body, ctype = PAGE.encode(), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def start_dashboard(port):
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Dashboard: http://localhost:{port}")


# --------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Continuous internet speed monitor")
    ap.add_argument("--interval", type=int, default=60, help="seconds between tests (default 60)")
    ap.add_argument("--duration", type=float, default=5, help="seconds per download test (default 5)")
    ap.add_argument("--no-upload", action="store_true", help="skip upload test")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-dash", action="store_true")
    args = ap.parse_args()

    load_history()
    if not args.no_dash:
        start_dashboard(args.port)
    print(f"Testing every {args.interval}s, logging to {os.path.abspath(LOG_FILE)}. Ctrl+C to stop.\n")
    print(f"{'time':<10}{'latency':>10}{'down Mbps':>12}{'up Mbps':>10}  status")

    try:
        while True:
            started = time.time()
            now = datetime.now().strftime("%H:%M:%S")
            try:
                lat, down, up = measure(args.duration, not args.no_upload)
                row = {"time": now, "latency_ms": round(lat, 1),
                       "down_mbps": round(down, 2), "up_mbps": round(up, 2), "status": "ok"}
            except Exception as e:
                row = {"time": now, "latency_ms": 0, "down_mbps": 0,
                       "up_mbps": 0, "status": "offline"}
                print(f"  ! test failed: {e}")
            with lock:
                samples.append(row)
                del samples[:-1000]
            append_log(row)
            print(f"{row['time']:<10}{row['latency_ms']:>8.0f}ms{row['down_mbps']:>12.1f}"
                  f"{row['up_mbps']:>10.1f}  {row['status']}")
            time.sleep(max(1, args.interval - (time.time() - started)))
    except KeyboardInterrupt:
        print("\nStopped. Log saved to", LOG_FILE)


if __name__ == "__main__":
    main()
