#!/usr/bin/env python3
"""AIS node agent for a Raspberry Pi with an RTL-SDR.

Runs AIS-catcher to decode both AIS channels, then forwards the NMEA sentences
to the AIS platform over an outbound HTTPS connection. Everything is set up
from the node's own web page (http://<pi-address>:8080); there is no file to edit.

Standard library only, Python 3.9+.
"""
import base64
import collections
import hashlib
import hmac
import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.1.0"
STATE_DIR = os.environ.get("AISNODE_STATE", "/var/lib/aisnode")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
DECODER_STATUS = "/run/aisnode-decoder.status"      # written by aisnode-install-decoder
WEB_PORT = int(os.environ.get("AISNODE_WEB_PORT", "8080"))
NMEA_PORT = int(os.environ.get("AISNODE_NMEA_PORT", "10111"))   # AIS-catcher -> agent, loopback only
QUEUE_MAX = 50000        # sentences held while the server can't be reached (oldest dropped first)
BATCH_MAX = 500
SEND_EVERY = 5.0
HEARTBEAT_EVERY = 30.0

DEFAULTS = {
    "server_url": "", "node_key": "",
    "gain": "auto",          # "auto" or tuner gain in dB
    "rtl_agc": False,
    "bias_tee": False,       # powers a masthead amplifier through the coax (dongles that support it)
    "ppm": 0,
    "device_serial": "",     # blank = first RTL-SDR found
    "page_password": "",     # stored hashed; blank = setup page is open on the LAN
}

lock = threading.Lock()
settings = dict(DEFAULTS)
queue = collections.deque(maxlen=QUEUE_MAX)
log_lines = collections.deque(maxlen=60)
stats = {"started": time.time(), "received": 0, "sent": 0, "dropped": 0, "last_rx": None,
         "last_ok": None, "last_error": "", "receiver": "starting", "minute": collections.deque(maxlen=600)}
restart_receiver = threading.Event()


# ---- settings ---------------------------------------------------------------

def load_settings():
    try:
        with open(STATE_FILE) as f:
            saved = json.load(f)
        with lock:
            settings.update({k: saved[k] for k in DEFAULTS if k in saved})
    except FileNotFoundError:
        pass
    except Exception as e:
        note("Could not read saved settings: %s" % e)


def save_settings():
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with lock:
        data = json.dumps(settings, indent=1)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)
    os.replace(tmp, STATE_FILE)


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(8)
    return salt + "$" + hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 100000).hex()


def check_pw(pw, stored):
    try:
        return hmac.compare_digest(hash_pw(pw, stored.split("$")[0]), stored)
    except Exception:
        return False


def note(text):
    log_lines.append(time.strftime("%H:%M:%S ") + text)


# ---- receiver: AIS-catcher subprocess --------------------------------------

def find_ais_catcher():
    return os.environ.get("AISNODE_AISCATCHER") or shutil.which("AIS-catcher") or (
        "/usr/bin/AIS-catcher" if os.path.exists("/usr/bin/AIS-catcher") else None)


def decoder_status():
    """AIS-catcher is missing: say whether the package's installer is still fetching it."""
    try:
        with open(DECODER_STATUS) as f:
            state = f.read().strip()
    except OSError:
        state = ""
    if state == "installing":
        return "installing the AIS-catcher decoder (first start only, can take several minutes)"
    if state.startswith("failed"):
        return "AIS-catcher could not be installed: run 'sudo aisnode-install-decoder' on the node"
    return "AIS-catcher is not installed: run 'sudo aisnode-install-decoder' on the node"


def receiver_command(exe):
    with lock:
        s = dict(settings)
    cmd = [exe]
    if s["device_serial"]:
        cmd += ["-d", str(s["device_serial"])]
    gain = str(s["gain"]).strip().lower() or "auto"
    cmd += ["-gr", "tuner", gain, "rtlagc", "ON" if s["rtl_agc"] else "OFF"]
    if s["bias_tee"]:
        cmd += ["biastee", "ON"]
    if int(s["ppm"]):
        cmd += ["-p", str(int(s["ppm"]))]
    cmd += ["-u", "127.0.0.1", str(NMEA_PORT), "-q", "-v", "60"]
    return cmd


def receiver_loop():
    backoff = 5
    while True:
        restart_receiver.clear()
        exe = find_ais_catcher()
        if not exe:
            stats["receiver"] = decoder_status()
            restart_receiver.wait(10)
            continue
        cmd = receiver_command(exe)
        note("Starting: " + " ".join(cmd))
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        except Exception as e:
            stats["receiver"] = "could not start AIS-catcher: %s" % e
            restart_receiver.wait(30)
            continue
        stats["receiver"] = "running"
        started = time.time()

        def pump(p=proc):
            for line in p.stdout:
                line = line.strip()
                if line:
                    note(line[:200])

        threading.Thread(target=pump, daemon=True).start()
        while proc.poll() is None and not restart_receiver.is_set():
            time.sleep(0.5)
        if proc.poll() is None:                    # settings changed
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
            note("Receiver restarted with new settings")
            backoff = 5
            continue
        stats["receiver"] = "stopped (exit %s); check the dongle, see log" % proc.returncode
        note("AIS-catcher exited with code %s" % proc.returncode)
        backoff = 5 if time.time() - started > 120 else min(backoff * 2, 60)
        restart_receiver.wait(backoff)


def nmea_listener():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", NMEA_PORT))
    while True:
        data, _ = sock.recvfrom(8192)
        now = time.time()
        for line in data.decode("ascii", "ignore").splitlines():
            line = line.strip()
            if not line.startswith("!") and not line.startswith("\\"):
                continue
            with lock:
                if len(queue) == queue.maxlen:
                    stats["dropped"] += 1
                queue.append((round(now, 2), line))
                stats["received"] += 1
                stats["last_rx"] = now
                stats["minute"].append(now)


# ---- uploader ---------------------------------------------------------------

def cpu_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return round(int(f.read().strip()) / 1000, 1)
    except Exception:
        return None


def rate_per_min():
    cutoff = time.time() - 60
    with lock:
        return sum(1 for t in stats["minute"] if t > cutoff)


def post_batch(url, key, batch):
    body = json.dumps({
        "v": 1,
        "status": {"version": VERSION, "receiver": stats["receiver"], "queued": len(queue),
                   "rate_min": rate_per_min(), "uptime_s": int(time.time() - stats["started"]),
                   "cpu_temp": cpu_temp(), "dropped": stats["dropped"]},
        "msgs": batch,
    }).encode()
    req = urllib.request.Request(
        url.rstrip("/") + "/api/ingest", data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key,
                 "User-Agent": "aisnode/" + VERSION})
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def uploader_loop():
    last_post, wait = 0.0, SEND_EVERY
    while True:
        time.sleep(wait)
        with lock:
            url, key = settings["server_url"].strip(), settings["node_key"].strip()
            batch = [queue.popleft() for _ in range(min(len(queue), BATCH_MAX))]
        if not url or not key:
            with lock:
                queue.extendleft(reversed(batch))
            stats["last_error"] = "Not set up yet: enter the server address and node key"
            wait = SEND_EVERY
            continue
        if not batch and time.time() - last_post < HEARTBEAT_EVERY:
            continue
        try:
            post_batch(url, key, batch)
            last_post = time.time()
            stats["sent"] += len(batch)
            stats["last_ok"], stats["last_error"] = last_post, ""
            with lock:
                more = len(queue) >= BATCH_MAX
            wait = 0.2 if more else SEND_EVERY          # drain a backlog quickly
        except Exception as e:
            with lock:                                  # put the batch back, oldest first
                room = queue.maxlen - len(queue)
                keep = batch[-room:] if room else []
                stats["dropped"] += len(batch) - len(keep)
                queue.extendleft(reversed(keep))
            if isinstance(e, urllib.error.HTTPError):
                reason = {401: "the server rejected the node key", 403: "this node is disabled on the server"}.get(
                    e.code, "server answered HTTP %s" % e.code)
            else:
                reason = "can't reach the server (%s)" % getattr(e, "reason", e)
            stats["last_error"] = reason
            wait = min(max(wait, SEND_EVERY) * 2, 60)


# ---- setup web page ---------------------------------------------------------

PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>AIS node</title>
<style>
body{margin:0;background:#0e1a24;color:#e6eef5;font:14px/1.45 system-ui,sans-serif}
main{max-width:760px;margin:0 auto;padding:20px 16px 60px}
h1{font-size:20px;margin:0 0 14px}h2{font-size:15px;margin:0 0 10px}
.card{background:#152635;border:1px solid #24394b;border-radius:10px;padding:16px 18px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:0 14px}
label{display:block;color:#8da2b5;font-size:12.5px;margin:12px 0 4px}
input,select{font:inherit;color:#e6eef5;background:#0b151d;border:1px solid #24394b;border-radius:6px;padding:7px 9px;width:100%;box-sizing:border-box}
button{font:inherit;font-weight:600;color:#04201d;background:#2fb3a6;border:0;border-radius:6px;padding:8px 14px;cursor:pointer;margin-top:14px}
dl{display:grid;grid-template-columns:auto 1fr;gap:4px 16px;margin:0}dt{color:#8da2b5}dd{margin:0}
.ok{color:#3fbf6f}.bad{color:#ff8f85}.dim{color:#8da2b5;font-size:12.5px}
pre{background:#0b151d;border-radius:6px;padding:10px;overflow:auto;max-height:240px;font-size:12px;margin:0}
#saved{margin-left:12px}
</style></head><body><main>
<h1>AIS node</h1>
<div class="card"><h2>Status</h2><dl id="st"><dt>Loading…</dt><dd></dd></dl></div>
<form class="card" id="f"><h2>Server</h2>
<div class="grid">
<div><label for="server_url">Server address</label><input id="server_url" placeholder="https://ais.example.nz"></div>
<div><label for="node_key">Node key <span id="keystate"></span></label><input id="node_key" placeholder="Paste a key to set or replace it" autocomplete="off"></div>
</div>
<h2 style="margin-top:20px">Receiver</h2>
<div class="grid">
<div><label for="gain">Tuner gain (dB, or auto)</label><input id="gain" placeholder="auto"></div>
<div><label for="rtl_agc">RTL AGC</label><select id="rtl_agc"><option value="0">Off</option><option value="1">On</option></select></div>
<div><label for="bias_tee">Bias tee (powers a masthead amplifier)</label><select id="bias_tee"><option value="0">Off</option><option value="1">On</option></select></div>
<div><label for="ppm">Frequency correction (PPM)</label><input id="ppm" type="number" min="-150" max="150" step="1"></div>
<div><label for="device_serial">Dongle serial (blank = first found)</label><input id="device_serial"></div>
</div>
<h2 style="margin-top:20px">This page</h2>
<div class="grid"><div><label for="page_password">Page password <span id="pwstate"></span></label>
<input id="page_password" type="password" placeholder="Leave blank to keep as it is" autocomplete="new-password"></div></div>
<p class="dim">With a password set, this page asks for user name <b>admin</b> and that password.</p>
<button type="submit">Save</button><span id="saved"></span></form>
<div class="card"><h2>Receiver log</h2><pre id="log"></pre></div>
</main><script>
const $=id=>document.getElementById(id);
const ago=t=>t==null?'never':(s=>s<90?Math.round(s)+' s ago':s<5400?Math.round(s/60)+' min ago':Math.round(s/3600)+' h ago')(Date.now()/1000-t);
let filled=false;
async function load(){
  const d=await (await fetch('api/status')).json(), s=d.stats, c=d.settings;
  const rows=[['Receiver',s.receiver,s.receiver==='running'],
    ['Messages decoded',s.received.toLocaleString()+' ('+s.rate_min+' in the last minute, last '+ago(s.last_rx)+')',true],
    ['Server link',s.last_error?s.last_error:'connected, last upload '+ago(s.last_ok),!s.last_error],
    ['Sent to server',s.sent.toLocaleString(),true],
    ['Waiting to send',s.queued.toLocaleString()+(s.dropped?' ('+s.dropped.toLocaleString()+' dropped, buffer was full)':''),s.queued<1000]];
  $('st').replaceChildren(...rows.flatMap(([k,v,ok])=>{const a=document.createElement('dt');a.textContent=k;
    const b=document.createElement('dd');b.textContent=v;b.className=ok?'':'bad';return [a,b];}));
  $('log').textContent=d.log.join('\n');
  $('keystate').textContent=c.has_key?'(set)':'(not set)';
  $('pwstate').textContent=c.has_password?'(set)':'(none)';
  if(!filled){filled=true;$('server_url').value=c.server_url;$('gain').value=c.gain;$('rtl_agc').value=c.rtl_agc?'1':'0';$('bias_tee').value=c.bias_tee?'1':'0';
    $('ppm').value=c.ppm;$('device_serial').value=c.device_serial;}
}
$('f').onsubmit=async e=>{e.preventDefault();
  const body={server_url:$('server_url').value,node_key:$('node_key').value,gain:$('gain').value,
    rtl_agc:$('rtl_agc').value==='1',bias_tee:$('bias_tee').value==='1',ppm:Number($('ppm').value||0),device_serial:$('device_serial').value,
    page_password:$('page_password').value};
  const r=await fetch('api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const d=await r.json();$('saved').textContent=r.ok?'Saved.':d.error;$('saved').className=r.ok?'ok':'bad';
  if(r.ok){$('node_key').value='';$('page_password').value='';load();}};
load();setInterval(load,3000);
</script></body></html>"""


def validate(body):
    """Return (clean settings to apply, error text)."""
    out = {}
    url = str(body.get("server_url", "")).strip().rstrip("/")
    if url and not (url.startswith("https://") or url.startswith("http://")):
        return None, "The server address must start with https://"
    out["server_url"] = url
    key = str(body.get("node_key", "")).strip()
    if key:
        out["node_key"] = key
    gain = str(body.get("gain", "auto")).strip().lower() or "auto"
    if gain != "auto":
        try:
            g = float(gain)
        except ValueError:
            return None, "Gain must be a number of dB, or auto"
        if not 0 <= g <= 50:
            return None, "Gain must be between 0 and 50 dB"
        gain = ("%.1f" % g)
    out["gain"] = gain
    out["rtl_agc"] = bool(body.get("rtl_agc"))
    out["bias_tee"] = bool(body.get("bias_tee"))
    try:
        ppm = int(body.get("ppm") or 0)
    except (TypeError, ValueError):
        return None, "PPM must be a whole number"
    if not -150 <= ppm <= 150:
        return None, "PPM must be between -150 and 150"
    out["ppm"] = ppm
    serial = str(body.get("device_serial", "")).strip()
    if serial and not all(ch.isalnum() or ch in "-_:" for ch in serial):
        return None, "The dongle serial has characters that aren't allowed"
    out["device_serial"] = serial
    pw = str(body.get("page_password", ""))
    if pw:
        if len(pw) < 8:
            return None, "Use a page password of at least 8 characters"
        out["page_password"] = hash_pw(pw)
    return out, None


class Handler(BaseHTTPRequestHandler):
    server_version = "aisnode/" + VERSION

    def log_message(self, *args):
        pass

    def _authorised(self):
        with lock:
            stored = settings["page_password"]
        if not stored:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                if user == "admin" and check_pw(pw, stored):
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="AIS node"')
        self.end_headers()
        return False

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._authorised():
            return
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif self.path == "/api/status":
            with lock:
                s = settings
                shown = {"server_url": s["server_url"], "gain": s["gain"], "rtl_agc": s["rtl_agc"], "bias_tee": s["bias_tee"], "ppm": s["ppm"],
                         "device_serial": s["device_serial"], "has_key": bool(s["node_key"]),
                         "has_password": bool(s["page_password"])}
                queued = len(queue)
            st = {k: stats[k] for k in ("received", "sent", "dropped", "last_rx", "last_ok", "last_error", "receiver")}
            st.update(queued=queued, rate_min=rate_per_min(), version=VERSION)
            self._send(200, json.dumps({"stats": st, "settings": shown, "log": list(log_lines)}))
        else:
            self._send(404, '{"error":"not found"}')

    def do_POST(self):
        if not self._authorised():
            return
        if self.path != "/api/settings":
            return self._send(404, '{"error":"not found"}')
        # Only accept JSON posted by this page itself (blocks cross-site form posts).
        if "application/json" not in self.headers.get("Content-Type", ""):
            return self._send(415, '{"error":"JSON required"}')
        origin = self.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] != self.headers.get("Host", ""):
            return self._send(403, '{"error":"cross-site request refused"}')
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(min(length, 65536)))
        except Exception:
            return self._send(400, '{"error":"bad request"}')
        clean, error = validate(body if isinstance(body, dict) else {})
        if error:
            return self._send(400, json.dumps({"error": error}))
        with lock:
            radio_before = (settings["gain"], settings["rtl_agc"], settings["bias_tee"], settings["ppm"], settings["device_serial"])
            settings.update(clean)
            radio_after = (settings["gain"], settings["rtl_agc"], settings["bias_tee"], settings["ppm"], settings["device_serial"])
        try:
            save_settings()
        except Exception as e:
            return self._send(500, json.dumps({"error": "Could not save settings: %s" % e}))
        if radio_before != radio_after:
            restart_receiver.set()
        self._send(200, '{"ok":true}')


def main():
    load_settings()
    note("aisnode %s starting; setup page on port %s" % (VERSION, WEB_PORT))
    for target in (nmea_listener, uploader_loop):
        threading.Thread(target=target, daemon=True).start()
    if os.environ.get("AISNODE_NO_RECEIVER") != "1":
        threading.Thread(target=receiver_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", WEB_PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
