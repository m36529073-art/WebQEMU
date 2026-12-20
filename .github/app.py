#!/usr/bin/env python3
import cgi
import json
import os
import shlex
import signal
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(os.environ.get("QEMU_WORKDIR", "/var/lib/qemu-web"))
UPLOADS = ROOT / "uploads"
DISKS = ROOT / "disks"
SHARE = ROOT / "share"
for p in (ROOT, UPLOADS, DISKS, SHARE):
    p.mkdir(parents=True, exist_ok=True)

state = {"process": None, "command": [], "started_at": None, "log": ""}
lock = threading.Lock()


def run_text(argv, timeout=8):
    try:
        return subprocess.run(argv, text=True, capture_output=True, timeout=timeout, check=False).stdout
    except Exception as exc:
        return f"error: {exc}"


def lines(text):
    return [x.strip() for x in text.splitlines() if x.strip() and not x.lower().startswith(("qemu", "available", "supported"))]


def capabilities():
    def query(binary, flag):
        out = run_text([binary, flag])
        return lines(out)
    return {
        "targets": [
            {"id": "x86_64", "binary": "qemu-system-x86_64"},
            {"id": "aarch64", "binary": "qemu-system-aarch64"},
            {"id": "ppc", "binary": "qemu-system-ppc"},
            {"id": "ppc64", "binary": "qemu-system-ppc64"},
        ],
        "machines": {b: query(b, "-machine help") for b in (
            "qemu-system-x86_64", "qemu-system-aarch64", "qemu-system-ppc", "qemu-system-ppc64")},
        "cpus": {b: query(b, "-cpu help") for b in (
            "qemu-system-x86_64", "qemu-system-aarch64", "qemu-system-ppc", "qemu-system-ppc64")},
        "devices": {b: query(b, "-device help") for b in (
            "qemu-system-x86_64", "qemu-system-aarch64", "qemu-system-ppc", "qemu-system-ppc64")},
        "vga": ["std", "cirrus", "vmware", "qxl", "virtio", "none"],
        "files": [{"name": p.name, "path": str(p), "size": p.stat().st_size}
                  for p in sorted(UPLOADS.iterdir()) if p.is_file()],
    }


def clean_name(value, fallback):
    value = os.path.basename(str(value or "")).strip()
    return value or fallback


def disk_path(value):
    value = clean_name(value, "disk.qcow2")
    candidate = (DISKS / value).resolve()
    if candidate.parent != DISKS.resolve():
        raise ValueError("invalid disk filename")
    return str(candidate)


def add_drive(cmd, item, interface="virtio", media=None):
    if not item or not item.get("enabled") or not item.get("file"):
        return
    path = item["file"]
    if not os.path.isabs(path):
        path = disk_path(path)
    if media == "cdrom":
        cmd += ["-drive", f"file={path},media=cdrom,if=none,id={item['id']}", "-device", f"ide-cd,drive={item['id']}"]
    elif media == "floppy":
        cmd += ["-drive", f"file={path},if=floppy,format=raw"]
    elif media == "sd":
        cmd += ["-drive", f"file={path},if=sd,format=raw"]
    else:
        cmd += ["-drive", f"file={path},if=none,format={item.get('format','qcow2')},id={item['id']}", "-device", f"{interface},drive={item['id']}"]


def make_command(cfg):
    binary = cfg.get("binary", "qemu-system-x86_64")
    allowed = {"qemu-system-x86_64", "qemu-system-aarch64", "qemu-system-ppc", "qemu-system-ppc64"}
    if binary not in allowed:
        raise ValueError("unsupported QEMU target")
    cmd = [binary, "-name", "woodpecker-qemu", "-nodefaults", "-no-shutdown", "-display", "none",
           "-vnc", "0.0.0.0:0,lossy=off", "-accel", "tcg,thread=multi"]
    if cfg.get("machine"):
        cmd += ["-machine", cfg["machine"]]
    if cfg.get("cpu"):
        cmd += ["-cpu", cfg["cpu"]]
    cmd += ["-m", str(cfg.get("memory", "2048")), "-smp", str(cfg.get("cpus", "2"))]
    if cfg.get("vga") and cfg["vga"] != "none":
        cmd += ["-vga", cfg["vga"]]
    for i, d in enumerate((cfg.get("disks") or [])[:4]):
        add_drive(cmd, d, "virtio")
    for i, d in enumerate((cfg.get("cdroms") or [])[:2]):
        add_drive(cmd, d, media="cdrom")
    for i, d in enumerate((cfg.get("floppies") or [])[:2]):
        add_drive(cmd, d, media="floppy")
    add_drive(cmd, cfg.get("sd"), media="sd")
    share = cfg.get("share", True)
    if share:
        cmd += ["-virtfs", f"local,path={SHARE},mount_tag=hostshare,security_model=none,id=hostshare"]
    if cfg.get("network", True):
        cmd += ["-netdev", "user,id=net0", "-device", cfg.get("net_device", "e1000,netdev=net0")]
    if cfg.get("audio", True):
        cmd += ["-audiodev", "pa,id=pa0,frequency=48000,latency=20000", "-device", cfg.get("audio_device", "AC97,audiodev=pa0")]
    custom = shlex.split(cfg.get("custom_args", ""), comments=False, posix=True)
    forbidden = {"-pidfile", "-daemonize", "-incoming"}
    if any(x in forbidden for x in custom):
        raise ValueError("custom args cannot contain process-control options")
    return cmd + custom


def start_vm(cfg):
    with lock:
        if state["process"] and state["process"].poll() is None:
            raise ValueError("QEMU is already running")
        cmd = make_command(cfg)
        log_file = open(ROOT / "qemu.log", "ab", buffering=0)
        proc = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT, cwd=ROOT)
        state.update(process=proc, command=cmd, started_at=time.time())
        return {"pid": proc.pid, "command": cmd}


def stop_vm():
    with lock:
        proc = state.get("process")
        if not proc or proc.poll() is not None:
            return {"stopped": True}
        proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=12)
    except subprocess.TimeoutExpired:
        proc.kill()
    return {"stopped": True}


class Handler(BaseHTTPRequestHandler):
    server_version = "QEMU-Web/1.0"
    def json(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/capabilities":
            return self.json(200, capabilities())
        if path == "/api/state":
            proc = state.get("process")
            running = bool(proc and proc.poll() is None)
            log = ""
            try: log = (ROOT / "qemu.log").read_text(errors="replace")[-12000:]
            except OSError: pass
            return self.json(200, {"running": running, "pid": proc.pid if running else None,
                                   "command": state.get("command", []), "log": log,
                                   "vnc": "ws://" + self.headers.get("Host", "127.0.0.1").split(":")[0] + ":6080/websockify"})
        if path == "/":
            data = (Path(__file__).parent / "index.html").read_bytes()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
        self.send_error(404)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/start":
                n = int(self.headers.get("Content-Length", "0")); cfg = json.loads(self.rfile.read(n) or b"{}")
                return self.json(200, start_vm(cfg))
            if path == "/api/stop": return self.json(200, stop_vm())
            if path == "/api/create-disk":
                n = int(self.headers.get("Content-Length", "0")); data = json.loads(self.rfile.read(n) or b"{}")
                name = clean_name(data.get("name"), "disk.qcow2"); path2 = disk_path(name)
                size = str(data.get("size", "10G")); fmt = data.get("format", "qcow2")
                if fmt not in ("qcow2", "raw", "vdi", "vmdk", "vhdx"): raise ValueError("unsupported format")
                subprocess.run(["qemu-img", "create", "-f", fmt, path2, size], check=True, capture_output=True, text=True)
                return self.json(200, {"path": name, "format": fmt})
            if path == "/api/upload":
                form = cgi.FieldStorage(fp=self.rfile, headers=self.headers, environ={"REQUEST_METHOD":"POST", "CONTENT_TYPE":self.headers.get("Content-Type", "")})
                item = form["file"]
                name = clean_name(item.filename, "upload.bin"); target = (UPLOADS / name).resolve()
                if target.parent != UPLOADS.resolve(): raise ValueError("invalid filename")
                target.write_bytes(item.file.read()); return self.json(200, {"name": name, "path": str(target)})
            self.send_error(404)
        except Exception as exc:
            return self.json(400, {"error": str(exc)})

    def log_message(self, *_): pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8000"))), Handler).serve_forever()
