#!/usr/bin/env python3
"""Hostex webhook 长期监管：本地接收器 + smee 中转，崩溃自动重启。

本 box 没有可用的 systemd（PID1 是 tini/pod-daemon），也没有 cron。
本进程自身双 fork 守护，并用文件锁保证单实例；另由：
  - XFCE autostart（桌面会话启动时）
  - flush_pending_gmail / 小时扫 / 周更开头的 ensure_async()
在重启后尽快拉起。不重新注册 Hostex webhook，不打印 secret。
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.request import urlopen, Request

AUTOMATION = Path(__file__).resolve().parent
LOG_DIR = AUTOMATION / "logs"
RUN_DIR = AUTOMATION / "run"
STATE_PATH = AUTOMATION / "hostex_webhook_relay.json"
SUPER_LOG = LOG_DIR / "hostex_webhook_supervisor.log"
SERVER_LOG = LOG_DIR / "hostex_webhook.log"
TUNNEL_LOG = LOG_DIR / "smee_tunnel.log"
SUPER_PID = RUN_DIR / "supervisor.pid"
SERVER_PID = RUN_DIR / "server.pid"
TUNNEL_PID = RUN_DIR / "tunnel.pid"
LOCK_PATH = RUN_DIR / "supervisor.lock"
SMEE_CHANNEL_FILE = RUN_DIR / "smee_channel.url"
SERVER_PY = AUTOMATION / "hostex_webhook_server.py"
LISTEN_HOST = os.environ.get("HOSTEX_WEBHOOK_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("HOSTEX_WEBHOOK_PORT", "8787"))
HEALTH_URL = f"http://{LISTEN_HOST}:{LISTEN_PORT}/health"
LOCAL_TARGET = f"http://{LISTEN_HOST}:{LISTEN_PORT}/hostex-webhook"
POLL_SEC = 5
RESTART_BACKOFF = (1, 2, 5, 10, 20, 30)
MAX_BACKOFF = 30

LOG_DIR.mkdir(parents=True, exist_ok=True)
RUN_DIR.mkdir(parents=True, exist_ok=True)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def slog(msg: str) -> None:
    line = f"{_now()} {msg}\n"
    with SUPER_LOG.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()


def read_pid(path: Path) -> int | None:
    try:
        raw = path.read_text().strip()
        if not raw:
            return None
        pid = int(raw)
        os.kill(pid, 0)
        return pid
    except (FileNotFoundError, ValueError, OSError, ProcessLookupError):
        return None


def write_pid(path: Path, pid: int) -> None:
    path.write_text(str(pid) + "\n")


def stop_pid(path: Path, name: str) -> None:
    try:
        raw = path.read_text().strip()
        pid = int(raw) if raw else 0
    except (FileNotFoundError, ValueError):
        pid = 0
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        # also children (npx wrapper)
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
        for _ in range(20):
            try:
                os.kill(pid, 0)
                time.sleep(0.1)
            except OSError:
                break
        else:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        slog(f"stopped {name} pid={pid}")
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def health_ok(timeout: float = 2.0) -> tuple[bool, str]:
    try:
        req = Request(HEALTH_URL, method="GET")
        with urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            if resp.status != 200:
                return False, f"status={resp.status}"
            data = json.loads(body)
            if data.get("ok") is True:
                return True, "200"
            return False, "health_not_ok"
    except Exception as e:
        return False, type(e).__name__


def smee_channel() -> str:
    if SMEE_CHANNEL_FILE.exists():
        url = SMEE_CHANNEL_FILE.read_text().strip()
        if url.startswith("[REDACTED_ENDPOINT_URL]"):
            return url
    # fall back to saved relay url, do not allocate a new channel
    if STATE_PATH.exists():
        try:
            st = json.loads(STATE_PATH.read_text())
            url = str(st.get("webhook_url") or st.get("public_base_url") or "").strip()
            if url.startswith("[REDACTED_ENDPOINT_URL]"):
                SMEE_CHANNEL_FILE.write_text(url + "\n")
                return url
        except Exception:
            pass
    return ""


def update_state(**kwargs: Any) -> None:
    st: dict[str, Any] = {}
    if STATE_PATH.exists():
        try:
            st = json.loads(STATE_PATH.read_text())
        except Exception:
            st = {}
    st.update(kwargs)
    st["updated"] = _now()
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, STATE_PATH)


def start_server() -> int:
    env = os.environ.copy()
    # never enable stub/test overrides in production supervisor
    env.pop("HOSTEX_WEBHOOK_STUB_REPRICE", None)
    proc = subprocess.Popen(
        [sys.executable, str(SERVER_PY)],
        cwd=str(AUTOMATION),
        stdout=open(SERVER_LOG, "a", encoding="utf-8"),
        stderr=subprocess.STDOUT,
        env=env,
        start_new_session=True,
    )
    write_pid(SERVER_PID, proc.pid)
    slog(f"started server pid={proc.pid}")
    return proc.pid


def start_smee() -> int:
    channel = smee_channel()
    if not channel:
        slog("ERROR no existing smee channel; will not allocate a new one (Hostex URL must stay unchanged)")
        return 0
    npx = shutil.which("npx")
    if not npx:
        slog("ERROR npx not found")
        return 0
    # append, do not wipe historical evidence; marker so connected-check ignores old lines
    marker = f"SUPERVISOR_START { _now()} pid_pending\n"
    with TUNNEL_LOG.open("a", encoding="utf-8") as fh:
        fh.write(marker)
        fh.flush()
    proc = subprocess.Popen(
        [npx, "--yes", "smee-client", "-u", channel, "-t", LOCAL_TARGET],
        cwd=str(AUTOMATION),
        stdout=open(TUNNEL_LOG, "a", encoding="utf-8"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=os.environ.copy(),
    )
    write_pid(TUNNEL_PID, proc.pid)
    slog(f"started smee pid={proc.pid}")
    return proc.pid


def smee_connected() -> bool:
    if not TUNNEL_LOG.exists() or not child_alive(TUNNEL_PID):
        return False
    try:
        text = TUNNEL_LOG.read_text(encoding="utf-8", errors="replace")
        idx = text.rfind("SUPERVISOR_START")
        tail = text[idx:] if idx >= 0 else text[-2000:]
        return ("Connected to" in tail) or ("Forwarding" in tail)
    except Exception:
        return False


def child_alive(path: Path) -> bool:
    return read_pid(path) is not None


class Backoff:
    def __init__(self) -> None:
        self.i = 0

    def next(self) -> int:
        d = RESTART_BACKOFF[min(self.i, len(RESTART_BACKOFF) - 1)]
        self.i = min(self.i + 1, len(RESTART_BACKOFF) - 1)
        return min(d, MAX_BACKOFF)

    def reset(self) -> None:
        self.i = 0


_stop = False


def _handle_stop(signum, frame) -> None:  # noqa: ARG001
    global _stop
    _stop = True
    slog(f"received signal {signum}, shutting down children")


def supervise_loop() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    write_pid(SUPER_PID, os.getpid())
    slog(f"supervisor loop start pid={os.getpid()}")
    sb, tb = Backoff(), Backoff()
    last_ok = time.time()
    while not _stop:
        ok, why = health_ok()
        if not ok or not child_alive(SERVER_PID):
            if child_alive(SERVER_PID) and not ok:
                slog(f"server pid alive but health failed ({why}); restarting")
                stop_pid(SERVER_PID, "server")
            elif not child_alive(SERVER_PID):
                slog(f"server not running (health={why})")
            delay = sb.next()
            time.sleep(delay)
            if _stop:
                break
            start_server()
            # give it a moment
            time.sleep(0.8)
            ok2, why2 = health_ok()
            if ok2:
                sb.reset()
                slog("server health ok")
            else:
                slog(f"server health still failing: {why2}")
        else:
            sb.reset()

        if not child_alive(TUNNEL_PID):
            slog("smee not running")
            delay = tb.next()
            time.sleep(delay)
            if _stop:
                break
            if start_smee():
                time.sleep(1.5)
                if smee_connected():
                    tb.reset()
                    slog("smee connected")
                else:
                    slog("smee started, waiting for Connected")
        else:
            tb.reset()

        ok, why = health_ok()
        connected = smee_connected()
        update_state(
            server_host=LISTEN_HOST,
            server_port=LISTEN_PORT,
            server_pid=read_pid(SERVER_PID) or 0,
            tunnel_pid=read_pid(TUNNEL_PID) or 0,
            supervisor_pid=os.getpid(),
            path="/hostex-webhook",
            local_target=LOCAL_TARGET,
            tunnel="smee.io",
            tunnel_stable=True,
            health_ok=ok,
            smee_connected=connected,
            supervisor="running",
            last_supervise_ok=_now() if ok else None,
        )
        if ok and connected:
            last_ok = time.time()
        time.sleep(POLL_SEC)

    stop_pid(SERVER_PID, "server")
    stop_pid(TUNNEL_PID, "smee")
    update_state(supervisor="stopped", supervisor_pid=0, health_ok=False, smee_connected=False)
    try:
        SUPER_PID.unlink()
    except FileNotFoundError:
        pass
    slog("supervisor stopped")
    return 0


def _acquire_lock() -> Any | None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()) + "\n")
        fh.flush()
        return fh
    except BlockingIOError:
        fh.close()
        return None


def daemonize_and_loop() -> int:
    if os.fork() != 0:
        return 0
    os.setsid()
    if os.fork() != 0:
        os._exit(0)
    os.chdir(str(AUTOMATION))
    sys.stdin.close()
    # keep logs via slog
    lock = _acquire_lock()
    if lock is None:
        slog("another supervisor holds the lock; child exiting")
        os._exit(0)
    try:
        os._exit(supervise_loop())
    finally:
        try:
            lock.close()
        except Exception:
            pass


def supervisor_running() -> bool:
    return read_pid(SUPER_PID) is not None


def ensure(wait_health: bool = True) -> dict[str, Any]:
    """Start supervisor if needed; return status."""
    if not supervisor_running():
        slog("ensure: starting supervisor daemon")
        daemonize_and_loop()
        # parent returns immediately; wait briefly for health
        if wait_health:
            for _ in range(20):
                time.sleep(0.4)
                ok, _why = health_ok()
                if ok:
                    break
    return status()


def ensure_async() -> None:
    """Non-blocking hook for other scripts (best-effort, 2s cap)."""
    t0 = time.time()
    try:
        if supervisor_running():
            ok, _ = health_ok(timeout=0.8)
            if ok:
                return
        # start and don't wait long
        ensure(wait_health=False)
        while time.time() - t0 < 2.0:
            ok, _ = health_ok(timeout=0.4)
            if ok:
                return
            time.sleep(0.2)
    except Exception:
        return


def stop_all() -> dict[str, Any]:
    sp = read_pid(SUPER_PID)
    if sp:
        try:
            os.kill(sp, signal.SIGTERM)
        except OSError:
            pass
        for _ in range(30):
            if read_pid(SUPER_PID) is None:
                break
            time.sleep(0.2)
        if read_pid(SUPER_PID):
            try:
                os.kill(sp, signal.SIGKILL)
            except OSError:
                pass
    stop_pid(SERVER_PID, "server")
    stop_pid(TUNNEL_PID, "smee")
    update_state(supervisor="stopped", supervisor_pid=0, health_ok=False)
    return status()


def status() -> dict[str, Any]:
    ok, why = health_ok()
    ch = smee_channel()
    out = {
        "ok": ok and supervisor_running() and child_alive(TUNNEL_PID),
        "ts": _now(),
        "health_ok": ok,
        "health_detail": why,
        "supervisor_running": supervisor_running(),
        "supervisor_pid": read_pid(SUPER_PID),
        "server_pid": read_pid(SERVER_PID),
        "tunnel_pid": read_pid(TUNNEL_PID),
        "smee_connected": smee_connected(),
        "smee_channel_configured": bool(ch),
        "listen": f"{LISTEN_HOST}:{LISTEN_PORT}",
        "local_target": LOCAL_TARGET,
    }
    return out


def main() -> int:
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "status").strip()
    if cmd == "start" or cmd == "ensure":
        st = ensure(wait_health=True)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0 if st.get("health_ok") else 1
    if cmd == "stop":
        st = stop_all()
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    if cmd == "status":
        st = status()
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0 if st.get("ok") else 1
    if cmd == "loop":
        # foreground (for debugging only)
        lock = _acquire_lock()
        if lock is None:
            print(json.dumps({"ok": False, "error": "already running"}, ensure_ascii=False))
            return 2
        try:
            return supervise_loop()
        finally:
            lock.close()
    print("usage: hostex_webhook_supervisor.py [ensure|start|stop|status|loop]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
