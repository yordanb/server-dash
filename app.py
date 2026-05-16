#!/usr/bin/env python3
import html
import http.client
import json
import os
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlparse

HOST_PROC = Path(os.environ.get("HOST_PROC", "/host/proc"))
HOST_SYS = Path(os.environ.get("HOST_SYS", "/host/sys"))
HOST_ROOT = Path(os.environ.get("HOST_ROOT", "/host/root"))
HOSTNAME_FILE = Path(os.environ.get("HOSTNAME_FILE", "/host/etc/hostname"))
PORT = int(os.environ.get("PORT", "8080"))
DOCKER_SOCKET = Path(os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock"))

_prev_cpu = None
_prev_net = None
_prev_disk = None
_prev_time = None


def read_text(path: Path, default=""):
    try:
        return path.read_text(errors="ignore").strip()
    except Exception:
        return default


def read_lines(path: Path):
    try:
        return path.read_text(errors="ignore").splitlines()
    except Exception:
        return []


def human_bytes(value):
    try:
        value = float(value)
    except Exception:
        return "-"
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    idx = 0
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024
        idx += 1
    return f"{value:.1f} {units[idx]}" if idx else f"{int(value)} {units[idx]}"


def parse_meminfo():
    data = {}
    for line in read_lines(HOST_PROC / "meminfo"):
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if parts:
            data[key] = int(parts[0]) * 1024
    total = data.get("MemTotal", 0)
    available = data.get("MemAvailable", 0)
    used = max(total - available, 0)
    swap_total = data.get("SwapTotal", 0)
    swap_free = data.get("SwapFree", 0)
    return {
        "total": total,
        "available": available,
        "used": used,
        "used_percent": round((used / total * 100), 1) if total else 0,
        "swap_total": swap_total,
        "swap_used": max(swap_total - swap_free, 0),
        "swap_percent": round(((swap_total - swap_free) / swap_total * 100), 1) if swap_total else 0,
    }


def parse_cpu():
    global _prev_cpu
    line = next((l for l in read_lines(HOST_PROC / "stat") if l.startswith("cpu ")), "")
    parts = [int(x) for x in line.split()[1:]] if line else []
    if not parts:
        return {"usage_percent": 0, "cores": os.cpu_count() or 0}
    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
    total = sum(parts)
    usage = 0.0
    if _prev_cpu:
        prev_idle, prev_total = _prev_cpu
        total_delta = total - prev_total
        idle_delta = idle - prev_idle
        if total_delta > 0:
            usage = (1 - idle_delta / total_delta) * 100
    _prev_cpu = (idle, total)
    return {"usage_percent": round(max(0, min(100, usage)), 1), "cores": os.cpu_count() or 0}


def parse_load():
    raw = read_text(HOST_PROC / "loadavg")
    parts = raw.split()
    return {"one": parts[0] if len(parts) > 0 else "-", "five": parts[1] if len(parts) > 1 else "-", "fifteen": parts[2] if len(parts) > 2 else "-"}


def parse_uptime():
    raw = read_text(HOST_PROC / "uptime", "0")
    seconds = int(float(raw.split()[0])) if raw else 0
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def parse_disk():
    try:
        st = os.statvfs(HOST_ROOT)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = total - free
        return {"total": total, "used": used, "free": free, "used_percent": round((used / total * 100), 1) if total else 0}
    except Exception:
        return {"total": 0, "used": 0, "free": 0, "used_percent": 0}


def parse_temps():
    temps = []
    thermal = HOST_SYS / "class" / "thermal"
    if thermal.exists():
        for zone in sorted(thermal.glob("thermal_zone*")):
            raw = read_text(zone / "temp")
            if raw.isdigit():
                label = read_text(zone / "type", zone.name)
                temps.append({"label": label, "c": round(int(raw) / 1000, 1)})
    return temps[:8]


def parse_net():
    global _prev_net, _prev_time
    total_rx = total_tx = 0
    net_root = HOST_SYS / "class" / "net"
    if net_root.exists():
        for iface in net_root.iterdir():
            if iface.name == "lo":
                continue
            total_rx += int(read_text(iface / "statistics" / "rx_bytes", "0") or 0)
            total_tx += int(read_text(iface / "statistics" / "tx_bytes", "0") or 0)
    else:
        for line in read_lines(HOST_PROC / "net" / "dev"):
            if ":" not in line:
                continue
            iface, rest = line.split(":", 1)
            iface = iface.strip()
            if iface == "lo":
                continue
            nums = rest.split()
            if len(nums) >= 16:
                total_rx += int(nums[0])
                total_tx += int(nums[8])
    now = time.time()
    rx_rate = tx_rate = 0
    if _prev_net and _prev_time:
        dt = max(now - _prev_time, 0.001)
        rx_rate = max(total_rx - _prev_net[0], 0) / dt
        tx_rate = max(total_tx - _prev_net[1], 0) / dt
    _prev_net = (total_rx, total_tx)
    _prev_time = now
    return {"rx_total": total_rx, "tx_total": total_tx, "rx_rate": rx_rate, "tx_rate": tx_rate}


def parse_processes():
    processes = []
    page_size = os.sysconf("SC_PAGE_SIZE")
    boot_time = 0
    for line in read_lines(HOST_PROC / "stat"):
        if line.startswith("btime "):
            boot_time = int(line.split()[1])
            break
    for p in HOST_PROC.iterdir() if HOST_PROC.exists() else []:
        if not p.name.isdigit():
            continue
        stat = read_text(p / "stat")
        status = read_text(p / "status")
        if not stat:
            continue
        try:
            comm = stat[stat.find("(") + 1:stat.rfind(")")]
            after = stat[stat.rfind(")") + 2:].split()
            utime = int(after[11])
            stime = int(after[12])
            rss_pages = int(after[21])
            rss = rss_pages * page_size
            cpu_ticks = utime + stime
            processes.append({"pid": int(p.name), "name": comm, "cpu_ticks": cpu_ticks, "rss": rss})
        except Exception:
            continue
    return sorted(processes, key=lambda x: x["rss"], reverse=True)[:8]


class UnixSocketHTTPConnection(http.client.HTTPConnection):
    def __init__(self, unix_socket: Path, timeout=2):
        super().__init__("localhost", timeout=timeout)
        self.unix_socket = str(unix_socket)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.unix_socket)


def docker_api(path, timeout=2):
    if not DOCKER_SOCKET.exists():
        return None
    conn = UnixSocketHTTPConnection(DOCKER_SOCKET, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Host": "docker"})
        response = conn.getresponse()
        body = response.read()
        if response.status >= 400:
            return None
        return json.loads(body.decode() or "null")
    except Exception:
        return None
    finally:
        conn.close()


def docker_cpu_percent(stats):
    cpu = stats.get("cpu_stats", {})
    precpu = stats.get("precpu_stats", {})
    cpu_total = cpu.get("cpu_usage", {}).get("total_usage", 0)
    precpu_total = precpu.get("cpu_usage", {}).get("total_usage", 0)
    system_total = cpu.get("system_cpu_usage", 0)
    presystem_total = precpu.get("system_cpu_usage", 0)
    online_cpus = cpu.get("online_cpus") or len(cpu.get("cpu_usage", {}).get("percpu_usage", []) or []) or 1
    cpu_delta = cpu_total - precpu_total
    system_delta = system_total - presystem_total
    if cpu_delta > 0 and system_delta > 0:
        return round((cpu_delta / system_delta) * online_cpus * 100, 2)
    return 0.0


def parse_docker_containers():
    containers = docker_api("/containers/json?all=1")
    if containers is None:
        return {"available": False, "error": "Docker socket tidak tersedia/permission denied", "containers": []}

    result = []
    for item in containers[:20]:
        cid = item.get("Id", "")
        name = (item.get("Names") or [""])[0].lstrip("/")
        state = item.get("State", "unknown")
        status = item.get("Status", "-")
        image = item.get("Image", "-")
        ports = []
        for port in item.get("Ports", []) or []:
            private = port.get("PrivatePort")
            public = port.get("PublicPort")
            typ = port.get("Type", "tcp")
            if public:
                ports.append(f"{public}->{private}/{typ}")
            elif private:
                ports.append(f"{private}/{typ}")

        stats = docker_api(f"/containers/{quote(cid)}/stats?stream=false&one-shot=true", timeout=3) if state == "running" else None
        mem_usage = mem_limit = mem_percent = cpu_percent = None
        if stats:
            memory = stats.get("memory_stats", {})
            mem_usage = max((memory.get("usage") or 0) - memory.get("stats", {}).get("cache", 0), 0)
            mem_limit = memory.get("limit") or 0
            mem_percent = round((mem_usage / mem_limit * 100), 1) if mem_limit else 0
            cpu_percent = docker_cpu_percent(stats)

        result.append({
            "id": cid[:12],
            "name": name or cid[:12],
            "image": image,
            "state": state,
            "status": status,
            "ports": ", ".join(ports) or "-",
            "cpu_percent": cpu_percent,
            "mem_usage": mem_usage,
            "mem_limit": mem_limit,
            "mem_percent": mem_percent,
        })

    return {"available": True, "error": None, "containers": result}


def metrics():
    return {
        "hostname": read_text(HOSTNAME_FILE, read_text(Path("/etc/hostname"), "server")),
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        "uptime": parse_uptime(),
        "cpu": parse_cpu(),
        "load": parse_load(),
        "memory": parse_meminfo(),
        "disk": parse_disk(),
        "temperatures": parse_temps(),
        "network": parse_net(),
        "processes": parse_processes(),
        "docker": parse_docker_containers(),
    }


def render_page(m):
    temp_html = "".join(f"<span>{html.escape(t['label'])}: <b>{t['c']}°C</b></span>" for t in m["temperatures"]) or "<span>-</span>"
    proc_rows = "".join(
        f"<tr><td>{p['pid']}</td><td>{html.escape(p['name'])}</td><td>{human_bytes(p['rss'])}</td></tr>" for p in m["processes"]
    )
    docker = m.get("docker", {})
    docker_rows = "".join(
        f"<tr><td><b>{html.escape(c['name'])}</b><br><span class='muted'>{html.escape(c['id'])}</span></td>"
        f"<td>{html.escape(c['image'])}</td>"
        f"<td><span class='pill {html.escape(c['state'])}'>{html.escape(c['state'])}</span><br><span class='muted'>{html.escape(c['status'])}</span></td>"
        f"<td>{'-' if c['cpu_percent'] is None else str(c['cpu_percent']) + '%'}</td>"
        f"<td>{'-' if c['mem_usage'] is None else human_bytes(c['mem_usage']) + ' / ' + human_bytes(c['mem_limit']) + ' (' + str(c['mem_percent']) + '%)'}</td>"
        f"<td>{html.escape(c['ports'])}</td></tr>"
        for c in docker.get("containers", [])
    ) or f"<tr><td colspan='6'>{html.escape(docker.get('error') or 'Tidak ada container')}</td></tr>"
    return f"""<!doctype html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="5">
<title>{html.escape(m['hostname'])} Server Performance</title>
<style>
:root {{ color-scheme: dark; --bg:#0b1020; --card:#121a2e; --muted:#8ea0c6; --text:#ecf2ff; --ok:#39d98a; --warn:#ffd166; --bad:#ff5c7a; --line:#26324f; }}
* {{ box-sizing:border-box }} body {{ margin:0; font-family:Inter,system-ui,-apple-system,Segoe UI,sans-serif; background:radial-gradient(circle at top,#182546,#0b1020 55%); color:var(--text); }}
main {{ max-width:1120px; margin:auto; padding:28px; }}
header {{ display:flex; justify-content:space-between; gap:16px; align-items:flex-end; margin-bottom:22px; }}
h1 {{ margin:0; font-size:clamp(26px,4vw,42px); letter-spacing:-.04em; }}
.muted {{ color:var(--muted); }}
.grid {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:16px; }}
.card {{ background:rgba(18,26,46,.86); border:1px solid var(--line); border-radius:18px; padding:18px; box-shadow:0 18px 50px rgba(0,0,0,.22); }}
.card h2 {{ margin:0 0 12px; font-size:14px; color:var(--muted); font-weight:600; text-transform:uppercase; letter-spacing:.08em; }}
.value {{ font-size:32px; font-weight:800; letter-spacing:-.04em; }}
.bar {{ height:10px; background:#27324d; border-radius:99px; overflow:hidden; margin-top:12px; }}
.fill {{ height:100%; width:var(--w); background:linear-gradient(90deg,var(--ok),var(--warn)); }}
.wide {{ grid-column:span 2; }}
.full {{ grid-column:1/-1; }}
.row {{ display:flex; justify-content:space-between; gap:12px; padding:8px 0; border-bottom:1px solid rgba(255,255,255,.07); }}
.row:last-child {{ border-bottom:0; }}
table {{ width:100%; border-collapse:collapse; }} th,td {{ text-align:left; padding:10px; border-bottom:1px solid rgba(255,255,255,.07); }} th {{ color:var(--muted); font-size:13px; }}
.temps {{ display:flex; flex-wrap:wrap; gap:10px; }} .temps span {{ background:#0d1427; border:1px solid var(--line); padding:8px 10px; border-radius:999px; }}
.pill {{ display:inline-block; padding:4px 9px; border-radius:999px; background:#27324d; font-size:12px; font-weight:700; }} .pill.running {{ background:rgba(57,217,138,.18); color:var(--ok); }} .pill.exited,.pill.dead {{ background:rgba(255,92,122,.18); color:var(--bad); }}
footer {{ margin-top:18px; color:var(--muted); font-size:13px; }}
@media(max-width:850px) {{ .grid {{ grid-template-columns:1fr; }} .wide {{ grid-column:auto; }} header {{ display:block; }} }}
</style>
</head>
<body><main>
<header><div><h1>{html.escape(m['hostname'])}</h1><div class="muted">Server performance dashboard · auto refresh 5 detik</div></div><div class="muted">{m['timestamp']}</div></header>
<section class="grid">
<div class="card"><h2>CPU Usage</h2><div class="value">{m['cpu']['usage_percent']}%</div><div class="muted">{m['cpu']['cores']} core</div><div class="bar"><div class="fill" style="--w:{m['cpu']['usage_percent']}%"></div></div></div>
<div class="card"><h2>Load Avg</h2><div class="value">{m['load']['one']}</div><div class="muted">5m {m['load']['five']} · 15m {m['load']['fifteen']}</div></div>
<div class="card"><h2>Memory</h2><div class="value">{m['memory']['used_percent']}%</div><div class="muted">{human_bytes(m['memory']['used'])} / {human_bytes(m['memory']['total'])}</div><div class="bar"><div class="fill" style="--w:{m['memory']['used_percent']}%"></div></div></div>
<div class="card"><h2>Disk Root</h2><div class="value">{m['disk']['used_percent']}%</div><div class="muted">{human_bytes(m['disk']['used'])} / {human_bytes(m['disk']['total'])}</div><div class="bar"><div class="fill" style="--w:{m['disk']['used_percent']}%"></div></div></div>
<div class="card wide"><h2>Network</h2><div class="row"><span>RX total</span><b>{human_bytes(m['network']['rx_total'])}</b></div><div class="row"><span>TX total</span><b>{human_bytes(m['network']['tx_total'])}</b></div><div class="row"><span>RX rate</span><b>{human_bytes(m['network']['rx_rate'])}/s</b></div><div class="row"><span>TX rate</span><b>{human_bytes(m['network']['tx_rate'])}/s</b></div></div>
<div class="card wide"><h2>System</h2><div class="row"><span>Uptime</span><b>{m['uptime']}</b></div><div class="row"><span>Swap</span><b>{m['memory']['swap_percent']}% · {human_bytes(m['memory']['swap_used'])}/{human_bytes(m['memory']['swap_total'])}</b></div><div class="row"><span>Temperatur</span><div class="temps">{temp_html}</div></div></div>
<div class="card full"><h2>Docker Containers</h2><table><thead><tr><th>Container</th><th>Image</th><th>Status</th><th>CPU</th><th>Memory</th><th>Ports</th></tr></thead><tbody>{docker_rows}</tbody></table></div>
<div class="card full"><h2>Top Memory Processes</h2><table><thead><tr><th>PID</th><th>Process</th><th>RSS</th></tr></thead><tbody>{proc_rows}</tbody></table></div>
</section>
<footer>Endpoint JSON: <code>/api/metrics</code>. Data dibaca read-only dari host melalui mount /proc, /sys, dan root filesystem.</footer>
</main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"{self.address_string()} - {fmt % args}")

    def _send(self, status, content_type="text/plain; charset=utf-8", body=b"", head_only=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _handle(self, head_only=False):
        path = urlparse(self.path).path
        m = metrics()
        if path == "/api/metrics":
            body = json.dumps(m, indent=2).encode()
            self._send(200, "application/json; charset=utf-8", body, head_only)
            return
        if path in ("/", "/index.html"):
            body = render_page(m).encode()
            self._send(200, "text/html; charset=utf-8", body, head_only)
            return
        self._send(404, body=b"not found", head_only=head_only)

    def do_GET(self):
        self._handle(False)

    def do_HEAD(self):
        self._handle(True)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Server dashboard listening on 0.0.0.0:{PORT}")
    server.serve_forever()

