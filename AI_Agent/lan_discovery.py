"""Advertise this backend on the local network (Bonjour / mDNS) so the iOS app can
find it automatically instead of hard-coding the computer's IP.

No extra Python packages: uses the system tool that already ships with the OS
  - macOS: dns-sd (built in)
  - Linux: avahi-publish-service (avahi-utils), if installed
  - Windows: dns-sd.exe, if Apple Bonjour is installed
If none is available the server still works; the app can use a manually entered address.

Set AGENT_BONJOUR=0 to turn advertising off. AGENT_PORT overrides the port if it
can't be read from the uvicorn command line.
"""
import atexit
import os
import shutil
import socket
import subprocess
import sys

SERVICE_TYPE = "_photoai-agent._tcp"

_process = None


def _cli_option(name):
    """Read --name value / --name=value from the uvicorn command line."""
    args = sys.argv[1:]
    for i, arg in enumerate(args):
        if arg == name and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


def _port():
    value = os.environ.get("AGENT_PORT") or _cli_option("--port") or "8000"
    try:
        return int(value)
    except ValueError:
        return 8000


def lan_ip():
    """This computer's address on the local network (no packets are sent)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def start():
    global _process
    if _process is not None or os.environ.get("AGENT_BONJOUR", "1") == "0":
        return
    port = _port()
    host = _cli_option("--host") or "127.0.0.1"
    ip = lan_ip()
    if host in ("127.0.0.1", "localhost"):
        print(f"[PhotoAI] 注意：伺服器只聽本機（--host {host}），手機連不到。請用 --host 0.0.0.0 啟動。")

    name = f"PhotoAI Agent ({socket.gethostname().split('.')[0]})"
    txt = ["path=/", "version=3"]
    if shutil.which("dns-sd"):
        cmd = ["dns-sd", "-R", name, SERVICE_TYPE, "local", str(port), *txt]
    elif shutil.which("avahi-publish-service"):
        cmd = ["avahi-publish-service", name, SERVICE_TYPE, str(port), *txt]
    else:
        print(f"[PhotoAI] 找不到 dns-sd／avahi，無法自動廣播。請在 App 的「設定 › Agent 伺服器」輸入 {ip or '電腦 IP'}:{port}")
        return
    try:
        _process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        print(f"[PhotoAI] 區域網路廣播啟動失敗：{exc}")
        return
    atexit.register(stop)
    print(f"[PhotoAI] 已在區域網路廣播（{SERVICE_TYPE}，port {port}），手機連同一個 Wi-Fi 會自動找到。"
          f"手動輸入時用：{ip or '電腦 IP'}:{port}")


def stop():
    global _process
    if _process is None:
        return
    try:
        _process.terminate()
        _process.wait(timeout=3)
    except Exception:
        try:
            _process.kill()
        except Exception:
            pass
    _process = None
