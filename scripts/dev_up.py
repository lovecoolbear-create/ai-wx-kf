#!/usr/bin/env python3
"""开发环境一键启动：网关 + Cloudflare 临时隧道 + 回调自测。

用法：
  python3 scripts/dev_up.py
  或双击项目根目录「启动开发环境.command」

流程：
  1. 启动网关（:8000）与 cloudflared quick tunnel
  2. 解析隧道 URL，与 .env 的 PUBLIC_BASE_URL 对比
  3. URL 有变 → 写回 .env、复制回调地址、弹窗告知 → 等你改完企微再复测
  4. 本地 + 公网回调 echostr 自测通过后结束（服务留在后台）
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / ".env"
LOG_DIR = ROOT / ".dev_run"
GW_LOG = LOG_DIR / "gateway.log"
TUN_LOG = LOG_DIR / "tunnel.log"
PID_FILE = LOG_DIR / "pids.txt"
PORT = int(os.environ.get("APP_PORT", "8000"))
CALLBACK_PATH = "/wecom/kf/callback"
# 排除 api.trycloudflare.com（错误日志里也会出现，不是公网入口）
URL_RE = re.compile(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com")


def log(msg: str) -> None:
    print(msg, flush=True)


def load_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def set_env_key(path: Path, key: str, value: str) -> None:
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()
    found = False
    new_lines = []
    for line in lines:
        if line.strip().startswith(f"{key}="):
            new_lines.append(f"{key}={value}")
            found = True
        else:
            new_lines.append(line)
    if not found:
        if new_lines and new_lines[-1] != "":
            new_lines.append("")
        new_lines.append(f"{key}={value}")
    path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def kill_port(port: int) -> None:
    try:
        out = subprocess.check_output(
            ["lsof", f"-tiTCP:{port}", "-sTCP:LISTEN"], text=True)
    except subprocess.CalledProcessError:
        return
    for pid in {p.strip() for p in out.splitlines() if p.strip()}:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except (ProcessLookupError, ValueError):
            pass
    time.sleep(0.8)


def kill_old_quick_tunnels() -> None:
    """只停本机指向 :8000 的 cloudflared quick tunnel，避免占旧 URL。"""
    try:
        out = subprocess.check_output(["pgrep", "-fl", "cloudflared"], text=True)
    except subprocess.CalledProcessError:
        return
    for line in out.splitlines():
        if "tunnel --url" in line and f":{PORT}" in line:
            pid = line.split(None, 1)[0]
            try:
                os.kill(int(pid), signal.SIGTERM)
            except (ProcessLookupError, ValueError):
                pass
    time.sleep(0.5)


def python_bin() -> Path:
    venv = ROOT / ".venv" / "bin" / "python"
    return venv if venv.exists() else Path(sys.executable)


def start_gateway() -> subprocess.Popen:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    gw_log = open(GW_LOG, "w", encoding="utf-8")
    env = os.environ.copy()
    # 让子进程读到最新 .env（uvicorn 启动时 load_dotenv）
    proc = subprocess.Popen(
        [str(python_bin()), "-m", "gateway.webhook.main"],
        cwd=str(ROOT),
        stdout=gw_log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return proc


def wait_gateway(timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{PORT}/docs", timeout=1) as r:
                if r.status in (200, 404):
                    return
        except Exception:
            pass
        # /docs 可能 200；没有 openapi 时用 callback 缺参 422 也算活着
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{PORT}{CALLBACK_PATH}", timeout=1)
        except urllib.error.HTTPError as e:
            if e.code in (400, 403, 422):
                return
        except Exception:
            pass
        time.sleep(0.3)
    raise RuntimeError(f"网关未在 {timeout:.0f}s 内就绪，见 {GW_LOG}")


def start_tunnel() -> subprocess.Popen:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    tun_log = open(TUN_LOG, "w", encoding="utf-8")
    cloudflared = subprocess.check_output(
        ["which", "cloudflared"], text=True).strip()
    proc = subprocess.Popen(
        [cloudflared, "tunnel", "--url", f"http://127.0.0.1:{PORT}"],
        cwd=str(ROOT),
        stdout=tun_log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return proc


def wait_tunnel_url(timeout: float = 45.0) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if TUN_LOG.exists():
            text = TUN_LOG.read_text(encoding="utf-8", errors="replace")
            m = URL_RE.search(text)
            if m:
                return m.group(0).rstrip("/")
        time.sleep(0.4)
    raise RuntimeError(f"隧道 URL 未在 {timeout:.0f}s 内出现，见 {TUN_LOG}")


def write_pids(gw: subprocess.Popen, tun: subprocess.Popen) -> None:
    PID_FILE.write_text(f"gateway={gw.pid}\ntunnel={tun.pid}\n", encoding="utf-8")


def pbcopy(text: str) -> None:
    try:
        p = subprocess.Popen(["pbcopy"], stdin=subprocess.PIPE)
        p.communicate(text.encode("utf-8"))
    except Exception:
        pass


def notify_url_changed(old: str, new: str, callback: str) -> bool:
    """弹窗告知变更；返回 True 表示用户已在弹窗点继续。"""
    pbcopy(callback)
    dlg = (
        f"回调 URL 已变更\n\n旧：{old or '（无）'}\n新：{new}\n\n"
        f"完整回调已复制到剪贴板：\n{callback}\n\n"
        "请打开企微后台 → 微信客服 → 回调配置，粘贴保存后点「继续」。"
    )
    log("")
    log("=" * 60)
    log("⚠️  回调 URL 已变更，请更新企微后台后继续")
    log(f"新公网地址: {new}")
    log(f"完整回调:   {callback}")
    log("（已复制到剪贴板）")
    log("=" * 60)
    try:
        script = (
            'on run argv\n'
            '  set msg to item 1 of argv\n'
            '  display dialog msg with title "AI微信客服 · 回调地址变更" '
            'buttons {"继续"} default button 1\n'
            'end run\n'
        )
        r = subprocess.run(
            ["osascript", "-", dlg], input=script, text=True, check=False)
        return r.returncode == 0
    except Exception:
        log("（无法弹窗，请看上方新 URL）")
        return False


def build_verify_query(env: dict[str, str]) -> dict[str, str]:
    # 把项目根加入 path，复用加解密
    sys.path.insert(0, str(ROOT))
    from gateway.webhook.crypto import WXBizMsgCrypt

    token = env["WEWORK_TOKEN"]
    aes = env["WEWORK_ENCODING_AES_KEY"]
    corpid = env["WEWORK_CORPID"]
    crypt = WXBizMsgCrypt(token, aes, corpid)
    challenge = f"dev_up_{int(time.time())}"
    echostr = crypt.encrypt(challenge)
    timestamp = str(int(time.time()))
    nonce = "devupnonce"
    sig = crypt._signature(timestamp, nonce, echostr)
    return {
        "msg_signature": sig,
        "timestamp": timestamp,
        "nonce": nonce,
        "echostr": echostr,
        "_expect": challenge,
    }


def test_callback(base: str, env: dict[str, str], label: str) -> bool:
    q = build_verify_query(env)
    expect = q.pop("_expect")
    url = base.rstrip("/") + CALLBACK_PATH + "?" + urllib.parse.urlencode(q)
    log(f"  测 {label}: {base.rstrip('/')}{CALLBACK_PATH}")
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            body = r.read().decode("utf-8", errors="replace").strip()
            ok = r.status == 200 and body == expect
            if ok:
                log(f"  ✅ {label} 通过（echostr 解密正确）")
            else:
                log(f"  ❌ {label} 失败：status={r.status} body={body!r}")
            return ok
    except Exception as e:
        log(f"  ❌ {label} 失败：{e}")
        return False


def main() -> int:
    os.chdir(ROOT)
    log(f"项目目录: {ROOT}")
    env = load_env_file(ENV_PATH)
    for k in ("WEWORK_TOKEN", "WEWORK_ENCODING_AES_KEY", "WEWORK_CORPID"):
        if k not in env:
            log(f"❌ .env 缺少 {k}")
            return 1

    old_public = env.get("PUBLIC_BASE_URL", "").rstrip("/")
    log("① 清理旧进程…")
    kill_port(PORT)
    kill_old_quick_tunnels()

    log("② 启动网关…")
    gw = start_gateway()
    try:
        wait_gateway()
    except Exception as e:
        log(f"❌ {e}")
        return 1
    log(f"  网关就绪  pid={gw.pid}  日志 {GW_LOG}")

    log("③ 启动 Cloudflare 临时隧道…")
    tun = start_tunnel()
    try:
        new_public = wait_tunnel_url()
    except Exception as e:
        log(f"❌ {e}")
        return 1
    log(f"  隧道就绪  pid={tun.pid}  URL={new_public}")
    write_pids(gw, tun)

    callback = f"{new_public}{CALLBACK_PATH}"
    changed = (old_public != new_public)
    if changed:
        set_env_key(ENV_PATH, "PUBLIC_BASE_URL", new_public)
        log("  已写回 .env PUBLIC_BASE_URL")
        # 网关启动时已读旧 .env，重启一次吃新值（H5 等依赖）
        log("  重启网关以加载新 PUBLIC_BASE_URL…")
        try:
            gw.terminate()
        except Exception:
            pass
        kill_port(PORT)
        time.sleep(0.5)
        gw = start_gateway()
        wait_gateway()
        write_pids(gw, tun)
        clicked = notify_url_changed(old_public, new_public, callback)
        if os.environ.get("DEV_UP_SKIP_WAIT") == "1":
            log("DEV_UP_SKIP_WAIT=1：跳过等待，直接复测")
        elif not clicked and sys.stdin.isatty():
            try:
                input("改完企微后台后，按回车复测回调… ")
            except EOFError:
                pass
    else:
        log(f"  URL 未变: {new_public}")
        pbcopy(callback)

    # 刷新 env（可能刚写过）
    env = load_env_file(ENV_PATH)

    log("④ 回调自测…")
    local_ok = test_callback(f"http://127.0.0.1:{PORT}", env, "本地")
    public_ok = test_callback(new_public, env, "公网隧道")

    log("")
    log("=" * 60)
    if local_ok and public_ok:
        log("✅ 全部通过。网关与隧道已在后台运行，可关本窗口。")
    else:
        log("⚠️  自测未全过。服务仍在后台；请查日志后重试。")
        log(f"   网关日志: {GW_LOG}")
        log(f"   隧道日志: {TUN_LOG}")
    log(f"回调地址: {callback}")
    wb = env.get("WORKBENCH_TOKEN", "")
    if wb:
        log(f"工作台:   http://127.0.0.1:{PORT}/workbench/dashboard?t={wb}")
    log(f"停止:     双击「停止开发环境.command」或运行 scripts/dev_down.py")
    log("=" * 60)
    return 0 if (local_ok and public_ok) else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log("\n已中断")
        raise SystemExit(130)
