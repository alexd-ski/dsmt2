#!/usr/bin/env python3
"""System status dashboard served over HTTP.

Displays Docker containers, systemd services, native processes, and internet
connectivity in a simple auto-refreshing webpage.

Usage:
    python dashboard.py [config.json]

Requires:
    pip install docker psutil
"""

import fnmatch
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PING_FILE = 'pings.txt'
CONFIG_FILE = sys.argv[1] if len(sys.argv) > 1 else 'config.json'

try:
    import psutil
except ImportError:
    psutil = None


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config() -> dict:
    """Load and return config.json, or empty dict on any failure."""
    if not os.path.exists(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception as exc:
        return {'_error': str(exc)}


# ---------------------------------------------------------------------------
# Internet / ping
# ---------------------------------------------------------------------------

def ping_once(host: str, timeout: int = 5) -> float | None:
    """Ping host once. Returns round-trip time in ms, or None on failure."""
    try:
        result = subprocess.run(
            ['ping', '-c', '1', '-W', str(timeout), host],
            capture_output=True,
            text=True,
            timeout=timeout + 2,
        )
        for line in result.stdout.splitlines():
            if 'time=' in line:
                return float(line.split('time=')[1].split()[0])
    except Exception:
        pass
    return None


def record_ping(ms: float) -> None:
    """Append a timestamped ping result to PING_FILE."""
    stamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with open(PING_FILE, 'a', encoding='utf-8') as f:
        f.write(f'{stamp} {ms:.2f}\n')


def read_pings() -> list[tuple[datetime, float]]:
    """Return all ping records from PING_FILE as (datetime, ms) tuples."""
    if not os.path.exists(PING_FILE):
        return []
    records = []
    try:
        with open(PING_FILE, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ts, ms_str = line.rsplit(' ', 1)
                    records.append((
                        datetime.strptime(ts, '%Y-%m-%d %H:%M:%S'),
                        float(ms_str),
                    ))
                except (ValueError, IndexError):
                    continue
    except Exception:
        pass
    return records


def parse_interval(interval_str: str) -> timedelta:
    """Parse strings like '5m', '1d', '1Y' into a timedelta object."""
    match = re.match(r'^(\d+)\s*([mhdwYy])$', interval_str.strip())
    if not match:
        return timedelta(days=1)  # Fallback baseline default
    
    amount = int(match.group(1))
    unit = match.group(2).lower()
    
    if unit == 'm':
        return timedelta(minutes=amount)
    elif unit == 'h':
        return timedelta(hours=amount)
    elif unit == 'd':
        return timedelta(days=amount)
    elif unit == 'w':
        return timedelta(weeks=amount)
    elif unit == 'y':
        return timedelta(days=amount * 365)
    return timedelta(days=1)


def calculate_ping_metrics(records: list[tuple[datetime, float]], delta: timedelta) -> dict:
    """Filter ping records by timedelta and return high/low/avg/samples metrics."""
    cutoff = datetime.now() - delta
    values = [ms for dt, ms in records if dt >= cutoff]
    
    if not values:
        return {'valid': False}
        
    return {
        'valid': True,
        'high': f'{max(values):.1f} ms',
        'low': f'{min(values):.1f} ms',
        'avg': f'{sum(values) / len(values):.1f} ms',
        'samples': str(len(values))
    }


def ping_loop(host: str, interval: int, timeout: int) -> None:
    """Background thread: ping host every interval seconds."""
    while True:
        ms = ping_once(host, timeout)
        if ms is not None:
            record_ping(ms)
        time.sleep(interval)


# ---------------------------------------------------------------------------
# Docker
# ---------------------------------------------------------------------------

def docker_rows(docker_conf: dict) -> tuple[list[dict] | None, str | None, tuple[int, int]]:
    """Return (rows, error, (active_count, total_count)) for filtered Docker containers."""
    try:
        import docker as _dk
        client = _dk.from_env()
    except ImportError:
        return None, 'docker package not installed — run: pip install docker', (0, 0)
    except Exception as exc:
        return None, f'Cannot connect to Docker — {exc}', (0, 0)

    include_filter = docker_conf.get('include_filter', ['*'])
    exclude_filter = docker_conf.get('exclude_filter', [])

    try:
        rows = []
        active = 0
        for container in client.containers.list(all=True):
            name = container.name
            labels = container.labels or {}
            service = labels.get('com.docker.compose.service', name)

            # Apply include filter
            if '*' not in include_filter:
                included = any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(service, pat) for pat in include_filter)
                if not included:
                    continue
            
            # Apply exclude filter
            excluded = any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(service, pat) for pat in exclude_filter)
            if excluded:
                continue

            # Extract, clean, and deduplicate port mappings
            port_parts = []
            for cport, bindings in (container.ports or {}).items():
                if bindings:
                    cport_clean = cport.split('/')[0] # Drop /tcp or /udp for cleanliness
                    for binding in bindings:
                        hp = binding.get("HostPort", "?")
                        mapping = f'{hp}→{cport_clean}'
                        if mapping not in port_parts:
                            port_parts.append(mapping)
            
            image = (
                container.image.tags[0]
                if container.image.tags
                else container.image.short_id.replace('sha256:', '')[:12]
            )
            
            is_ok = container.status == 'running'
            if is_ok:
                active += 1

            rows.append({
                'stack': labels.get('com.docker.compose.project', ''),
                'service': service,
                'image': image,
                'status': container.status,
                'ok': is_ok,
                'ports': port_parts,
            })
        rows.sort(key=lambda r: (r['stack'] or '\xff', r['service'].lower()))
        return rows, None, (active, len(rows))
    except Exception as exc:
        return None, str(exc), (0, 0)


# ---------------------------------------------------------------------------
# Systemd
# ---------------------------------------------------------------------------

def systemd_rows(config: dict) -> tuple[list[dict] | None, str | None, tuple[int, int]]:
    """Return (rows, error, (active_count, total_count)) for configured systemd services."""
    services = config.get('systemd', {})
    if not services:
        return [], None, (0, 0)

    listening = _listening_ports()
    rows = []
    active_count = 0
    for name, entry in services.items():
        query = entry.get('query', name)
        ports = [int(p) for p in entry.get('ports', [])]
        try:
            proc = subprocess.run(
                ['systemctl', 'is-active', query],
                capture_output=True,
                text=True,
                timeout=5,
            )
            active = proc.stdout.strip() == 'active'
        except Exception:
            active = False
            
        if active:
            active_count += 1
            
        rows.append({
            'name': name,
            'description': entry.get('description', ''),
            'ports': ports,
            'ports_up': [p for p in ports if p in listening],
            'ok': active,
        })
    return rows, None, (active_count, len(services))


# ---------------------------------------------------------------------------
# Native processes
# ---------------------------------------------------------------------------

def _listening_ports() -> set[int]:
    """Return set of ports currently in LISTEN state."""
    if psutil is None:
        return set()
    ports = set()
    try:
        for conn in psutil.net_connections(kind='inet'):
            if conn.status in ('LISTEN', ''):
                ports.add(conn.laddr.port)
    except Exception:
        pass
    return ports


def _proc_snapshot() -> list[str]:
    """Return 'name cmdline' strings for all running processes (for grep matching)."""
    if psutil is None:
        return []
    items = []
    for proc in psutil.process_iter(['name', 'cmdline']):
        try:
            name = proc.info['name'] or ''
            cmdline = ' '.join(proc.info.get('cmdline') or [])
            items.append(f'{name} {cmdline}'.lower())
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return items


def native_rows(config: dict) -> tuple[list[dict] | None, str | None, tuple[int, int]]:
    """Return (rows, error, (active_count, total_count)) for configured native processes."""
    if psutil is None:
        return None, 'psutil not installed — run: pip install psutil', (0, 0)

    processes = config.get('ps', {})
    if not processes:
        return [], None, (0, 0)

    snapshot = _proc_snapshot()
    listening = _listening_ports()

    rows = []
    active_count = 0
    for name, entry in processes.items():
        query = entry.get('query', name)
        ports = [int(p) for p in entry.get('ports', [])]
        ports_up = [p for p in ports if p in listening]
        proc_ok = any(query.lower() in item for item in snapshot)
        port_ok = (not ports) or (len(ports_up) == len(ports))
        
        is_ok = proc_ok and port_ok
        if is_ok:
            active_count += 1
            
        rows.append({
            'name': name,
            'description': entry.get('description', ''),
            'ports': ports,
            'ports_up': ports_up,
            'ok': is_ok,
        })
    return rows, None, (active_count, len(processes))


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0 }
body {
    font-family: ui-monospace, 'Cascadia Code', Consolas, monospace;
    background: #0f0f0f;
    color: #c8c8c8;
    padding: 3rem 2rem;
    font-size: 15px;
}
.wrap { max-width: 960px; margin: 0 auto }
h1 { color: #fff; font-size: 1.1rem; letter-spacing: .14em;
     text-transform: uppercase; margin-bottom: .3rem }
.server-desc { color: #888; font-size: .82rem; margin-bottom: .5rem; font-style: italic; }
.ts { color: #666; font-size: .82rem; margin-bottom: 3rem }
h2 { color: #999; font-size: .78rem; letter-spacing: .12em;
     text-transform: uppercase; margin-bottom: .75rem }
section { margin-bottom: 3rem }

/* Aligned Column Fixed Table Layout */
table { border-collapse: collapse; width: 100%; table-layout: fixed; }
th:nth-child(1) { width: 25%; }
th:nth-child(2) { width: 35%; }
th:nth-child(3) { width: 15%; }
th:nth-child(4) { width: 25%; }

th { text-align: left; padding: 7px 18px; background: #1a1a1a; color: #777;
     font-size: .75rem; letter-spacing: .1em; text-transform: uppercase;
     border-bottom: 1px solid #2a2a2a }
td { padding: 8px 18px; border-bottom: 1px solid #1e1e1e; white-space: nowrap; 
     overflow: hidden; text-overflow: ellipsis; }
tr.grp td { padding: 14px 18px 4px; color: #555; font-size: .75rem;
            letter-spacing: .1em; text-transform: uppercase; border: none }
tr.grp:first-child td { border-top: none }
.ind  { padding-left: 30px }

.ok   { color: #4caf50 }
.warn { color: #e5c07b }
.no   { color: #e53935 }
.unk  { color: #aaaaaa } /* Gray for untested Docker ports */
.dim  { color: #777; font-size: .82rem }
.desc { color: #666; font-size: .82rem }
.err  { color: #e53935; font-size: .88rem; padding: .5rem 0 }
.hint { color: #666; font-size: .88rem }

a.port-link { text-decoration: none; border-bottom: 1px dotted currentColor; transition: opacity 0.2s; }
a.port-link:hover { opacity: 0.7; }

tr:not(.grp):hover td { background: #161616 }
.ping-grid { display: grid; grid-template-columns: repeat(3, 1fr);
             gap: 1rem; max-width: 600px }
.ping-card  { background: #161616; border: 1px solid #222; padding: 1rem 1.2rem }
.ping-label { color: #555; font-size: .72rem; letter-spacing: .1em;
              text-transform: uppercase; margin-bottom: .4rem }
.ping-metric-line { color: #c8c8c8; font-size: .85rem; line-height: 1.4; }
.ping-metric-line span { color: #555; font-size: .75rem; display: inline-block; width: 42px; }
"""


def _ck(ok: bool) -> str:
    """Return a green checkmark or red cross HTML span."""
    cls, sym = ('ok', '✔') if ok else ('no', '✘')
    return f'<span class="{cls}">{sym}</span>'


def _fmt_ports(ports: list[int], ports_up: list[int], host: str) -> str:
    """Format native ports with individual up/down colour per port."""
    if not ports:
        return '<span class="dim">—</span>'
    up = set(ports_up)
    parts = []
    for p in ports:
        cls = 'ok' if p in up else 'no'
        parts.append(f'<a href="http://{host}:{p}" class="{cls} port-link" target="_blank">:{p}</a>')
    return ' &nbsp; '.join(parts)


def _render_docker(rows: list[dict] | None, err: str | None, host: str) -> str:
    """Render Docker containers as an HTML table."""
    if err:
        return f'<p class="err">Docker — {err}</p>'
    if not rows:
        return '<p class="hint">No containers found.</p>'

    html = (
        '<table><thead><tr>'
        '<th>Stack / Service</th><th>Image</th><th>Status</th><th>Ports (Host &rarr; Container)</th>'
        '</tr></thead><tbody>'
    )
    prev_stack = object()
    for row in rows:
        if row['stack'] != prev_stack:
            label = row['stack'] or 'standalone'
            html += f'<tr class="grp"><td colspan="4">{label}</td></tr>'
            prev_stack = row['stack']
        
        # Apply consistent span formatting with clickable links for valid host ports
        if row['ports']:
            parts = []
            for p in row['ports']:
                host_port = p.split('→')[0]
                if host_port.isdigit():
                    parts.append(f'<a href="http://{host}:{host_port}" class="unk port-link" target="_blank">{p}</a>')
                else:
                    parts.append(f'<span class="unk">{p}</span>')
            ports_html = ' &nbsp; '.join(parts)
        else:
            ports_html = '<span class="dim">—</span>'
            
        html += (
            f'<tr>'
            f'<td class="ind" title="{row["service"]}">{row["service"]}</td>'
            f'<td class="dim" title="{row["image"]}">{row["image"]}</td>'
            f'<td>{_ck(row["ok"])} {row["status"].capitalize()}</td>'
            f'<td>{ports_html}</td>'
            f'</tr>'
        )
    return html + '</tbody></table>'


def _render_service_table(rows: list[dict] | None, err: str | None,
                          active_label: str, inactive_label: str, host: str) -> str:
    """Render a service/process table (shared by systemd and ps sections)."""
    if err:
        return f'<p class="err">{err}</p>'
    if not rows:
        return '<p class="hint">No services configured.</p>'

    html = (
        '<table><thead><tr>'
        '<th>Service</th><th>Description</th><th>Status</th><th>Ports</th>'
        '</tr></thead><tbody>'
    )
    for row in rows:
        txt = active_label if row['ok'] else inactive_label
        html += (
            f'<tr>'
            f'<td title="{row["name"]}">{row["name"]}</td>'
            f'<td class="desc" title="{row["description"]}">{row["description"]}</td>'
            f'<td>{_ck(row["ok"])} {txt}</td>'
            f'<td>{_fmt_ports(row["ports"], row["ports_up"], host)}</td>'
            f'</tr>'
        )
    return html + '</tbody></table>'


def _render_internet(ping_host: str, ping_interval: int, report_intervals: list) -> str:
    """Render the internet ping stats section with customizable time window columns."""
    records = read_pings()
    if records:
        last_dt, last_ms = records[-1]
        last_str = f'{last_ms:.1f} ms at {last_dt.strftime("%H:%M:%S")}'
    else:
        last_str = 'no data yet'

    # Slice configuration strings to safe grid ceiling limit of 3
    intervals_to_render = report_intervals[:3] if report_intervals else ['5m', '1d', '1w']

    cards = []
    for raw_string in intervals_to_render:
        delta = parse_interval(raw_string)
        m = calculate_ping_metrics(records, delta)
        
        if m['valid']:
            card_body = (
                f'<div class="ping-metric-line"><span>AVG:</span>{m["avg"]}</div>'
                f'<div class="ping-metric-line"><span>HIGH:</span>{m["high"]}</div>'
                f'<div class="ping-metric-line"><span>LOW:</span>{m["low"]}</div>'
                f'<div class="ping-metric-line"><span>SAMP:</span>{m["samples"]}</div>'
            )
        else:
            card_body = '<div class="ping-metric-line" style="color:#555">— No Data —</div>'

        cards.append(
            f'<div class="ping-card">'
            f'<div class="ping-label">Period / {raw_string.strip()}</div>'
            f'{card_body}'
            f'</div>'
        )

    return (
        f'<p class="dim" style="margin-bottom:1rem">'
        f'Target: {ping_host} &nbsp;·&nbsp; Last: {last_str} '
        f'&nbsp;·&nbsp; Interval: {ping_interval}s</p>'
        f'<div class="ping-grid">{"".join(cards)}</div>'
    )


def get_color_class(active: int, total: int) -> str:
    """Return 'ok', 'warn', or 'no' based on percentage."""
    if total == 0:
        return "dim"
    pct = active / total
    if pct == 1.0:
        return "ok"
    if pct >= 0.5:
        return "warn"
    return "no"


def build_page(config: dict) -> str:
    """Build and return the full HTML status page."""
    dsmt_conf = config.get('dsmt', {})
    sections_conf = dsmt_conf.get('sections', {})
    
    host = dsmt_conf.get('host', '') or 'localhost'
    update_interval = dsmt_conf.get('update_interval', 10)
    server_name = dsmt_conf.get('server_name', 'System')
    server_description = dsmt_conf.get('server_description', '')
    
    inet_conf = config.get('internet connection', {})
    docker_root = config.get('docker')
    
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    sections = []
    
    global_active = 0
    global_total = 0

    if sections_conf.get('docker', True) and docker_root:
        docker_conf = docker_root if isinstance(docker_root, dict) else {}
        rows, err, (act, tot) = docker_rows(docker_conf)
        global_active += act
        global_total += tot
        
        dk_cls = get_color_class(act, tot)
        sections.append(
            f'<section><h2>Docker <span class="{dk_cls}">({act}/{tot})</span></h2>{_render_docker(rows, err, host)}</section>'
        )

    if sections_conf.get('systemd', True) and 'systemd' in config:
        rows, err, (act, tot) = systemd_rows(config)
        global_active += act
        global_total += tot
        
        sd_cls = get_color_class(act, tot)
        sections.append(
            f'<section><h2>Systemd <span class="{sd_cls}">({act}/{tot})</span></h2>'
            f'{_render_service_table(rows, err, "Active", "Inactive", host)}</section>'
        )

    if sections_conf.get('processes', True) and 'ps' in config:
        rows, err, (act, tot) = native_rows(config)
        global_active += act
        global_total += tot
        
        ps_cls = get_color_class(act, tot)
        sections.append(
            f'<section><h2>Processes <span class="{ps_cls}">({act}/{tot})</span></h2>'
            f'{_render_service_table(rows, err, "Running", "Not running", host)}</section>'
        )

    if sections_conf.get('internet', True) and isinstance(inet_conf, dict):
        ping_host = inet_conf.get('host', '1.1.1.1')
        ping_interval = inet_conf.get('interval', 60)
        report_intervals = inet_conf.get('report_intervals', ['5m', '1d', '1w'])
        sections.append(
            f'<section><h2>Internet</h2>{_render_internet(ping_host, ping_interval, report_intervals)}</section>'
        )

    # Global summary logic
    color_cls = get_color_class(global_active, global_total)
    global_summary = f'<span class="{color_cls}">{global_active}/{global_total}</span>'

    desc_html = f'<p class="server-desc">{server_description}</p>' if server_description else ''

    # Dynamic favicon finder
    favicon_href = "/favicon.ico" # Baseline fallback
    for ext in ['ico', 'png', 'svg', 'gif', 'jpg', 'jpeg']:
        if os.path.exists(f"favicon.{ext}"):
            favicon_href = f"/favicon.{ext}"
            break

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <link rel="icon" href="{favicon_href}">
  <meta http-equiv="refresh" content="{update_interval}">
  <title>{server_name} Status</title>
  <style>{_CSS}</style>
</head>
<body>
  <div class="wrap">
    <h1>{server_name} Status</h1>
    {desc_html}
    <p class="ts">Services active: {global_summary} &nbsp;·&nbsp; Updated {now} &nbsp;·&nbsp; auto-refresh every {update_interval}s</p>
    {''.join(sections)}
  </div>
</body>
</html>"""


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    """Minimal HTTP handler: serves the status page on every GET."""

    def do_GET(self) -> None:
        # 1. Catch any incoming request explicitly for an icon asset
        if self.path.startswith('/favicon.'):
            filename = self.path.lstrip('/')
            
            # If the specific file exists, detect its type and serve it
            if os.path.exists(filename):
                ext = filename.split('.')[-1].lower()
                mime_types = {
                    'ico': 'image/x-icon',
                    'png': 'image/png',
                    'svg': 'image/svg+xml',
                    'gif': 'image/gif',
                    'jpg': 'image/jpeg',
                    'jpeg': 'image/jpeg'
                }
                mime = mime_types.get(ext, 'image/x-icon')
                
                self.send_response(200)
                self.send_header('Content-Type', mime)
                self.end_headers()
                with open(filename, 'rb') as f:
                    self.wfile.write(f.read())
                return
            else:
                self.send_error(404, 'Favicon Not Found')
                return

        # 2. Fallback baseline fallback rule to serve the main dashboard page
        body = build_page(load_config()).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_) -> None:
        pass  # Suppress per-request console noise.


def main() -> None:
    """Start ping thread if configured, then serve forever."""
    config = load_config()
    dsmt_conf = config.get('dsmt', {})
    port = dsmt_conf.get('port', 8001)
    
    sections_conf = dsmt_conf.get('sections', {})
    inet_conf = config.get('internet connection')

    if sections_conf.get('internet', True) and isinstance(inet_conf, dict):
        ping_host = inet_conf.get('host', '1.1.1.1')
        ping_interval = inet_conf.get('interval', 60)
        ping_timeout = inet_conf.get('timeout', 5)
        
        thread = threading.Thread(
            target=ping_loop, 
            args=(ping_host, ping_interval, ping_timeout), 
            daemon=True
        )
        thread.start()
        print(f'  Ping thread started  → checking {ping_host} every {ping_interval}s')

    print(f'  Status dashboard     → http://localhost:{port}')
    print(f'  Config               → {CONFIG_FILE}')
    print('  Ctrl-C to stop\n')
    HTTPServer(('', port), _Handler).serve_forever()


if __name__ == '__main__':
    main()