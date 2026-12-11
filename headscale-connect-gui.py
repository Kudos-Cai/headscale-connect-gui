#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Headscale 连接工具（GUI）
- Windows 本机：端口转发 + 登录 Headscale + 可选子网路由
- Ubuntu (SSH)：自动安装 Tailscale（优先内置 deb，离线）、配置回环代理、登录、可选子网路由
"""

import ctypes
import glob
import ipaddress
import json
import locale
import os
import queue
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
from urllib.parse import urlparse
import urllib.request

import paramiko

APP_TITLE = "Headscale 连接工具"
DEFAULT_LOCAL_PORT = "3355"
UBUNTU_LOCAL_PORT = 13355
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class SetupError(Exception):
    pass


def base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def asset_dir():
    if getattr(sys, "_MEIPASS", None):
        return sys._MEIPASS
    return base_dir()


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin():
    args = sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv
    params = subprocess.list2cmdline(args)
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(None, "需要管理员权限: %s" % exc, APP_TITLE, 0x10)
        return False
    if int(rc) <= 32:
        ctypes.windll.user32.MessageBoxW(None, "未获得管理员权限，程序退出。", APP_TITLE, 0x10)
        return False
    return True


def _decode(data):
    if not data:
        return ""
    enc = locale.getpreferredencoding(False) or "utf-8"
    try:
        return data.decode(enc, "replace")
    except Exception:
        return data.decode("utf-8", "replace")


def run_cmd(args, timeout=60):
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        err = exc.stderr or b""
        raise SetupError("命令超时(%ss): %s\n%s" % (timeout, " ".join(args), _decode(err)[:800]))
    except FileNotFoundError:
        raise SetupError("找不到命令: %s" % args[0])
    return proc.returncode, _decode(proc.stdout), _decode(proc.stderr)


# ----------------------------- Windows helpers -----------------------------

def find_tailscale():
    ts = None
    ipn = None
    dirs = []
    for env in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        root = os.environ.get(env)
        if root:
            dirs.append(os.path.join(root, "Tailscale"))
    for d in dirs:
        cand = os.path.join(d, "tailscale.exe")
        if os.path.isfile(cand):
            ts = cand
            ipn_c = os.path.join(d, "tailscale-ipn.exe")
            if os.path.isfile(ipn_c):
                ipn = ipn_c
            break
    if not ts:
        ts = shutil.which("tailscale.exe") or shutil.which("tailscale")
    if ts and not ipn:
        cand = os.path.join(os.path.dirname(ts), "tailscale-ipn.exe")
        if os.path.isfile(cand):
            ipn = cand
    if not ipn:
        ipn = shutil.which("tailscale-ipn.exe")
    return ts, ipn


def find_installer():
    dirs = []
    for d in (base_dir(), asset_dir()):
        if d and d not in dirs:
            dirs.append(d)
    skip = {"headscale-connect-gui.exe", "tailscale.exe", "tailscale-ipn.exe"}
    candidates = []
    for idx, d in enumerate(dirs):
        try:
            names = os.listdir(d)
        except Exception:
            continue
        for name in names:
            low = name.lower()
            if low in skip:
                continue
            if not (low.endswith(".msi") or low.endswith(".exe")):
                continue
            if "tailscale" not in low:
                continue
            candidates.append((idx, os.path.join(d, name)))
    # 优先 MSI（可完全离线安装）；同名情况下优先 exe 目录，便于用户放新版本覆盖内置版
    candidates.sort(key=lambda item: (
        not item[1].lower().endswith(".msi"),
        item[0],
        os.path.basename(item[1]).lower(),
    ))
    return candidates[0][1] if candidates else None


def install_tailscale_windows(installer, log):
    log("安装包: %s" % os.path.basename(installer))
    log("静默安装中，可能需要几分钟（EXE 版安装器可能需要联网下载 MSI）...")
    temp = os.environ.get("TEMP") or os.environ.get("TMP") or r"C:\Windows\Temp"
    logfile = os.path.join(temp, "headscale-tailscale-install.log")
    if installer.lower().endswith(".msi"):
        cmd = ["msiexec", "/i", installer, "/qn", "/norestart", "/l*v", logfile]
    else:
        cmd = [installer, "/quiet", "/norestart", "/log", logfile]

    rc, out, err = run_cmd(cmd, 900)
    if rc not in (0, 3010, 1641):
        raise SetupError(
            "Tailscale 安装失败 (exit=%s)。安装日志: %s\n%s"
            % (rc, logfile, (out + err).strip()[:1000])
        )
    if rc in (3010, 1641):
        log("[!] 安装程序提示需要重启；如果服务未启动，请重启后再运行本程序")

    deadline = time.time() + 180
    while time.time() < deadline:
        ts, ipn = find_tailscale()
        if ts:
            rc2, out2, err2 = run_cmd(["sc", "query", "Tailscale"], 20)
            if "RUNNING" in out2.upper():
                log("Tailscale 安装完成")
                return ts, ipn
            if "STOPPED" in out2.upper():
                run_cmd(["net", "start", "Tailscale"], 30)
        time.sleep(3)

    ts, ipn = find_tailscale()
    if ts:
        log("Tailscale 已安装，服务可能需要手动启动")
        return ts, ipn
    raise SetupError("安装程序结束，但没有找到 tailscale.exe。安装日志: %s" % logfile)


def parse_server(value):
    value = (value or "").strip()
    if not value:
        raise SetupError("请填写 Headscale 地址（host:port）")
    if "://" not in value:
        value = "http://" + value
    u = urlparse(value)
    if u.scheme.lower() != "http":
        raise SetupError("此工具使用 HTTP 回环代理，地址请填 host:port，不要带 https://")
    if not u.hostname:
        raise SetupError("Headscale 地址格式不正确，应为 host:port")
    if u.port is None:
        raise SetupError("Headscale 地址必须包含端口，格式 host:port")
    if not (1 <= int(u.port) <= 65535):
        raise SetupError("端口不在 1-65535 范围")
    return u.hostname, int(u.port)


def parse_routes(value):
    value = (value or "").strip()
    if not value:
        return []
    routes = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            net = ipaddress.ip_network(part, strict=False)
        except ValueError:
            raise SetupError("子网路由格式不正确: %s" % part)
        routes.append(str(net))
    return routes


def health_check(local_port):
    url = "http://127.0.0.1:%d/health" % local_port
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    last = ""
    for _ in range(3):
        try:
            with opener.open(url, timeout=8) as resp:
                body = resp.read().decode("utf-8", "replace")
                if resp.status == 200:
                    return body
                last = "HTTP %s: %s" % (resp.status, body[:300])
        except Exception as exc:
            last = str(exc)
        time.sleep(2)
    raise SetupError("无法通过本机回环代理访问 Headscale: %s" % last)


def tray_running():
    rc, out, err = run_cmd(["tasklist", "/FI", "IMAGENAME eq tailscale-ipn.exe"], 20)
    return "tailscale-ipn.exe" in out.lower()


def start_tray(tsipn, log):
    if tray_running():
        return
    if not tsipn:
        log("[!] 未找到 tailscale-ipn.exe，请手动从开始菜单打开 Tailscale")
        return
    log("启动 Tailscale 托盘 ...")
    try:
        subprocess.Popen([tsipn], close_fds=True)
    except Exception:
        try:
            subprocess.Popen(["explorer.exe", tsipn], close_fds=True)
        except Exception as exc:
            log("[!] 启动托盘失败: %s" % exc)
    time.sleep(2)


def configure_windows(cfg, log):
    host, port = parse_server(cfg["server"])
    local_port = int(cfg["local_port"])
    key = (cfg["key"] or "").strip()
    routes = parse_routes(cfg["routes"])
    accept = bool(cfg["accept"])

    if not key:
        raise SetupError("预授权密钥不能为空")
    if not (1 <= local_port <= 65535):
        raise SetupError("本机回环端口不在 1-65535 范围")

    ts, tsipn = find_tailscale()
    if not ts:
        installer = find_installer()
        if installer:
            log("未检测到 Tailscale，准备使用目录中的安装包 ...")
            ts, tsipn = install_tailscale_windows(installer, log)
        if not ts:
            raise SetupError("未找到 Tailscale，目录中也没有 tailscale*.msi/exe 安装包")
    log("Tailscale: %s" % ts)

    try:
        info = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        server_ip = info[0][4][0]
    except socket.gaierror as exc:
        raise SetupError("无法解析 Headscale 地址 %s: %s" % (host, exc))
    log("Headscale: %s:%d (%s)" % (host, port, server_ip))

    rc, out, err = run_cmd(["sc", "query", "iphlpsvc"], 20)
    if rc != 0 or "RUNNING" not in out.upper():
        log("启动 IP Helper 服务 ...")
        run_cmd(["net", "start", "iphlpsvc"], 30)
        rc, out, err = run_cmd(["sc", "query", "iphlpsvc"], 20)
        if "RUNNING" not in out.upper():
            raise SetupError("IP Helper 服务 iphlpsvc 未运行，端口转发不可用")
    log("IP Helper 服务正常")

    run_cmd(
        ["netsh", "interface", "portproxy", "delete", "v4tov4",
         "listenaddress=127.0.0.1", "listenport=%d" % local_port],
        20,
    )
    rc, out, err = run_cmd(
        ["netsh", "interface", "portproxy", "add", "v4tov4",
         "listenaddress=127.0.0.1", "listenport=%d" % local_port,
         "connectaddress=%s" % server_ip, "connectport=%d" % port],
        30,
    )
    if rc != 0:
        raise SetupError("创建端口转发失败: %s" % ((out + err).strip()[:800]))
    log("端口转发: 127.0.0.1:%d -> %s:%d" % (local_port, server_ip, port))

    body = health_check(local_port)
    log("Headscale health: %s" % body.strip()[:200])

    start_tray(tsipn, log)

    login_url = "http://127.0.0.1:%d" % local_port
    rc, out, err = run_cmd([ts, "debug", "prefs"], 30)
    if rc != 0:
        raise SetupError("读取 Tailscale 配置失败: %s" % ((out + err).strip()[:800]))
    try:
        prefs = json.loads(out)
    except Exception:
        raise SetupError("解析 Tailscale 配置失败: %s" % out.strip()[:800])

    ctrl = (prefs.get("ControlURL") or "").rstrip("/")
    logged_out = bool(prefs.get("LoggedOut"))
    switched = False

    if ctrl != login_url or logged_out:
        log("当前控制服务器: %s" % (ctrl or "(空)"))
        log("将退出当前 tailnet 并切换到本机 Headscale ...")
        run_cmd([ts, "logout"], 30)
        up_cmd = [ts, "up", "--login-server", login_url, "--auth-key", key, "--accept-dns=false"]
        if routes:
            up_cmd.append("--advertise-routes=" + ",".join(routes))
        if accept:
            up_cmd.append("--accept-routes")
        log("执行 tailscale up（密钥已隐藏）...")
        rc, out, err = run_cmd(up_cmd, 180)
        if rc != 0:
            raise SetupError("tailscale up 失败（检查地址、网络、密钥）:\n%s" % ((out + err).strip()[:1200]))
        switched = True
    else:
        log("当前已连接到 %s" % login_url)
        if routes:
            rc, out, err = run_cmd([ts, "set", "--advertise-routes=" + ",".join(routes)], 60)
            if rc != 0:
                raise SetupError("设置子网路由失败: %s" % ((out + err).strip()[:1000]))
        if accept:
            rc, out, err = run_cmd([ts, "set", "--accept-routes=true"], 60)
            if rc != 0:
                raise SetupError("设置 accept-routes 失败: %s" % ((out + err).strip()[:1000]))

    time.sleep(3)
    rc, out, err = run_cmd([ts, "status"], 30)
    log("--- tailscale status ---")
    for line in out.strip().splitlines()[:8]:
        log("  " + line)

    rc, out, err = run_cmd([ts, "ip", "-4"], 30)
    ip = out.strip().splitlines()[0] if out.strip() else ""
    if not ip and not switched:
        log("节点还没有 IP，尝试启动 Tailscale ...")
        up_cmd = [ts, "up", "--login-server", login_url, "--auth-key", key, "--accept-dns=false"]
        if routes:
            up_cmd.append("--advertise-routes=" + ",".join(routes))
        if accept:
            up_cmd.append("--accept-routes")
        rc, out, err = run_cmd(up_cmd, 180)
        if rc != 0:
            raise SetupError("启动 Tailscale 失败: %s" % ((out + err).strip()[:1200]))
        time.sleep(3)
        rc, out, err = run_cmd([ts, "ip", "-4"], 30)
        ip = out.strip().splitlines()[0] if out.strip() else ""

    if not ip:
        log("[!] 没有获取到 Tailscale IP，请检查托盘图标/控制服务器")
    else:
        log("Tailscale IP: %s" % ip)

    if routes:
        log("子网路由已在 Windows 端发布: %s" % ",".join(routes))
        log("还需要在 Headscale 上审批（用节点 ID）:")
        log("  headscale nodes list-routes")
        log('  headscale nodes approve-routes -i <节点ID> -r "%s" --force' % ",".join(routes))
    log("完成")


# ----------------------------- Ubuntu helpers -----------------------------

UBUNTU_PROXY_TEMPLATE = r'''#!/usr/bin/env python3
import socket
import threading

LISTEN = ("127.0.0.1", {local_port})
TARGET = ("{host}", {port})


def pump(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except Exception:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except Exception:
            pass


def handle(client):
    try:
        upstream = socket.create_connection(TARGET, timeout=10)
    except Exception:
        client.close()
        return
    threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
    threading.Thread(target=pump, args=(upstream, client), daemon=True).start()


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(LISTEN)
    srv.listen(64)
    print("proxy listening on %s:%d -> %s:%d" % (LISTEN[0], LISTEN[1], TARGET[0], TARGET[1]), flush=True)
    while True:
        client, _ = srv.accept()
        handle(client)


if __name__ == "__main__":
    main()
'''

UBUNTU_PROXY_SERVICE = '''[Unit]
Description=Headscale GUI loopback proxy
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 /usr/local/bin/headscale-gui-proxy.py
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
'''


def find_bundled_debs():
    d = asset_dir()
    ts = sorted(glob.glob(os.path.join(d, "tailscale_*_amd64.deb")))
    key = sorted(glob.glob(os.path.join(d, "tailscale-archive-keyring_*_all.deb")))
    return (ts[-1] if ts else None, key[-1] if key else None)


def find_install_script():
    p = os.path.join(asset_dir(), "ts-install.sh")
    return p if os.path.isfile(p) else None


class UbuntuSSH:
    def __init__(self, host, port, user, password):
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            self.client.connect(
                host, port=int(port), username=user, password=password,
                timeout=15, banner_timeout=15, auth_timeout=15,
                look_for_keys=False, allow_agent=False,
            )
        except paramiko.AuthenticationException:
            raise SetupError("Ubuntu SSH 认证失败，请检查账号和密码")
        except Exception as exc:
            raise SetupError("Ubuntu SSH 连接失败: %s" % exc)

    def close(self):
        try:
            self.client.close()
        except Exception:
            pass

    def exec(self, command, timeout=60, sudo=False, sudo_password=""):
        full = ("sudo -S -p '' sh -c " + shlex.quote(command)) if sudo else command
        try:
            stdin, stdout, stderr = self.client.exec_command(full, timeout=timeout)
            if sudo:
                stdin.write((sudo_password or "") + "\n")
                stdin.flush()
            try:
                stdin.channel.shutdown_write()
            except Exception:
                pass
            out = stdout.read().decode("utf-8", "replace")
            err = stderr.read().decode("utf-8", "replace")
            rc = stdout.channel.recv_exit_status()
        except Exception as exc:
            raise SetupError("SSH 命令执行失败/超时: %s" % exc)
        return rc, out, err

    def upload_text(self, content, remote_path):
        cmd = "cat > " + shlex.quote(remote_path)
        try:
            stdin, stdout, stderr = self.client.exec_command(cmd, timeout=60)
            stdin.write(content.encode("utf-8"))
            stdin.flush()
            stdin.channel.shutdown_write()
            err = stderr.read().decode("utf-8", "replace")
            rc = stdout.channel.recv_exit_status()
        except Exception as exc:
            raise SetupError("上传文件失败: %s" % exc)
        if rc != 0:
            raise SetupError("上传文件失败: %s" % err.strip()[:800])

    def upload_file(self, local_path, remote_path, timeout=1800):
        cmd = "cat > " + shlex.quote(remote_path)
        try:
            stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
            with open(local_path, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    stdin.write(chunk)
            stdin.flush()
            stdin.channel.shutdown_write()
            err = stderr.read().decode("utf-8", "replace")
            rc = stdout.channel.recv_exit_status()
        except Exception as exc:
            raise SetupError("上传文件失败: %s" % exc)
        if rc != 0:
            raise SetupError("上传文件失败: %s" % err.strip()[:800])


def http_status_ubuntu(ssh, url, timeout=10):
    cmd = "curl -s -o /dev/null -w '%%{http_code}' -m %d %s" % (timeout, shlex.quote(url))
    rc, out, err = ssh.exec(cmd, timeout=timeout + 5)
    if rc == 0 and out.strip():
        return out.strip()
    return "000"


def configure_ubuntu(cfg, log):
    host = (cfg["host"] or "").strip()
    port = int(cfg["ssh_port"] or 22)
    user = (cfg["user"] or "").strip()
    password = cfg["password"] or ""
    sudo_password = cfg.get("sudo_password") or password
    server_host, server_port = parse_server(cfg["server"])
    key = (cfg["key"] or "").strip()
    routes = parse_routes(cfg["routes"])
    accept = bool(cfg["accept"])

    if not host or not user or not password:
        raise SetupError("请填写 Ubuntu 的 SSH IP、账号和密码")
    if not key:
        raise SetupError("预授权密钥不能为空")

    try:
        info = socket.getaddrinfo(server_host, server_port, socket.AF_INET, socket.SOCK_STREAM)
        server_ip = info[0][4][0]
    except socket.gaierror as exc:
        raise SetupError("无法解析 Headscale 地址 %s: %s" % (server_host, exc))

    log("SSH 连接 %s:%d ..." % (host, port))
    ssh = UbuntuSSH(host, port, user, password)
    try:
        rc, out, err = ssh.exec("id; uname -m", 20)
        log(out.strip())
        if rc != 0:
            raise SetupError("SSH 基础命令执行失败")
        arch = ""
        for line in out.strip().splitlines():
            if line.strip() in ("x86_64", "aarch64", "arm64", "i686"):
                arch = line.strip()
        log("架构: %s" % (arch or "未知"))

        rc, out, err = ssh.exec("true", 20, sudo=True, sudo_password=sudo_password)
        if rc != 0:
            raise SetupError("sudo 验证失败，请检查 sudo 密码")

        code = http_status_ubuntu(ssh, "http://%s:%d/health" % (server_host, server_port), 10)
        if code != "200":
            rc, out, err = ssh.exec(
                "curl -sS -v -m 10 %s 2>&1 | tail -10"
                % shlex.quote("http://%s:%d/health" % (server_host, server_port)),
                20,
            )
            log("curl 诊断:\n" + (out + err).strip())
            raise SetupError(
                "Ubuntu 访问 Headscale health 返回 %s。如果诊断里是 Connection reset，"
                "通常是公司网关/策略拦截，需要 IT 放行。" % code
            )
        log("Ubuntu -> Headscale health = 200")

        rc, out, err = ssh.exec("command -v tailscale 2>/dev/null", 20)
        ts_path = out.strip().splitlines()[0] if out.strip() else ""
        if not ts_path:
            tsdeb, keydeb = (None, None)
            if arch in ("x86_64", "amd64", ""):
                tsdeb, keydeb = find_bundled_debs()
            if tsdeb and keydeb:
                log("未安装 Tailscale，使用内置 deb 包离线安装 ...")
                remote_dir = "/tmp/headscale-tailscale-install"
                ssh.exec("mkdir -p " + shlex.quote(remote_dir), 20)
                log("上传: %s" % os.path.basename(keydeb))
                ssh.upload_file(keydeb, remote_dir + "/" + os.path.basename(keydeb))
                log("上传: %s (%.1f MB)" % (os.path.basename(tsdeb), os.path.getsize(tsdeb) / 1048576.0))
                ssh.upload_file(tsdeb, remote_dir + "/" + os.path.basename(tsdeb))
                rc, out, err = ssh.exec(
                    "dpkg -i %s %s" % (
                        shlex.quote(remote_dir + "/" + os.path.basename(keydeb)),
                        shlex.quote(remote_dir + "/" + os.path.basename(tsdeb)),
                    ),
                    600, sudo=True, sudo_password=sudo_password,
                )
                if rc != 0:
                    log("dpkg 返回 %s，尝试修复依赖 ..." % rc)
                    log((out + err).strip()[-800:])
                    ssh.exec("apt-get install -f -y", 600, sudo=True, sudo_password=sudo_password)
            else:
                script = find_install_script()
                if not script:
                    raise SetupError("未找到 Tailscale，且程序没有内置安装包")
                log("未安装 Tailscale，使用内置安装脚本（需要访问镜像源）...")
                with open(script, "r", encoding="utf-8", errors="replace") as fh:
                    ssh.upload_text(fh.read(), "/tmp/ts-install.sh")
                rc, out, err = ssh.exec("sh /tmp/ts-install.sh", 900, sudo=True, sudo_password=sudo_password)
                log((out + err).strip()[-1200:])

            rc, out, err = ssh.exec("command -v tailscale 2>/dev/null", 20)
            ts_path = out.strip().splitlines()[0] if out.strip() else ""
            if not ts_path:
                raise SetupError("Tailscale 安装后仍未找到 tailscale 命令")
            log("Tailscale 安装完成: %s" % ts_path)

        ssh.exec("systemctl enable --now tailscaled", 60, sudo=True, sudo_password=sudo_password)

        proxy_path = "/usr/local/bin/headscale-gui-proxy.py"
        service_path = "/etc/systemd/system/headscale-gui-proxy.service"
        proxy_content = UBUNTU_PROXY_TEMPLATE.format(
            local_port=UBUNTU_LOCAL_PORT, host=server_ip, port=server_port
        )
        ssh.upload_text(proxy_content, "/tmp/headscale-gui-proxy.py")
        ssh.upload_text(UBUNTU_PROXY_SERVICE, "/tmp/headscale-gui-proxy.service")
        rc, out, err = ssh.exec(
            "install -m 755 /tmp/headscale-gui-proxy.py %s; "
            "install -m 644 /tmp/headscale-gui-proxy.service %s; "
            "systemctl daemon-reload; "
            "systemctl enable headscale-gui-proxy; "
            "systemctl restart headscale-gui-proxy" % (shlex.quote(proxy_path), shlex.quote(service_path)),
            120, sudo=True, sudo_password=sudo_password,
        )
        if rc != 0:
            raise SetupError("安装回环代理服务失败: %s" % ((out + err).strip()[:1000]))
        time.sleep(2)
        rc, out, err = ssh.exec("systemctl is-active headscale-gui-proxy", 20)
        if out.strip() != "active":
            ssh.exec("journalctl -u headscale-gui-proxy -n 20 --no-pager", 20)
            raise SetupError("回环代理服务未运行: %s" % (out + err).strip()[:1000])
        code = http_status_ubuntu(ssh, "http://127.0.0.1:%d/health" % UBUNTU_LOCAL_PORT, 8)
        if code != "200":
            raise SetupError("Ubuntu 回环代理 health 返回 %s" % code)
        log("Ubuntu 回环代理 127.0.0.1:%d 正常" % UBUNTU_LOCAL_PORT)

        if routes:
            ssh.exec("sysctl -w net.ipv4.ip_forward=1", 20, sudo=True, sudo_password=sudo_password)
            ssh.exec(
                "echo 'net.ipv4.ip_forward=1' > /etc/sysctl.d/99-headscale-gui.conf; sysctl --system",
                30, sudo=True, sudo_password=sudo_password,
            )
            log("已启用 IP 转发")

        login_url = "http://127.0.0.1:%d" % UBUNTU_LOCAL_PORT
        rc, out, err = ssh.exec("tailscale debug prefs", 30, sudo=True, sudo_password=sudo_password)
        if rc != 0:
            raise SetupError("读取 Tailscale 配置失败: %s" % ((out + err).strip()[:800]))
        try:
            prefs = json.loads(out)
        except Exception:
            raise SetupError("解析 Tailscale 配置失败: %s" % out.strip()[:800])

        ctrl = (prefs.get("ControlURL") or "").rstrip("/")
        logged_out = bool(prefs.get("LoggedOut"))
        switched = False
        if ctrl != login_url or logged_out:
            log("当前控制服务器: %s" % (ctrl or "(空)"))
            log("将退出当前 tailnet 并切换到 Headscale ...")
            ssh.exec("tailscale logout", 30, sudo=True, sudo_password=sudo_password)
            up_cmd = "tailscale up --login-server=%s --auth-key=%s --accept-dns=false" % (
                shlex.quote(login_url), shlex.quote(key)
            )
            if routes:
                up_cmd += " --advertise-routes=" + shlex.quote(",".join(routes))
            if accept:
                up_cmd += " --accept-routes"
            log("执行 tailscale up（密钥已隐藏）...")
            rc, out, err = ssh.exec(up_cmd, 180, sudo=True, sudo_password=sudo_password)
            if rc != 0:
                raise SetupError("tailscale up 失败:\n%s" % ((out + err).strip()[:1200]))
            switched = True
        else:
            log("当前已连接到 %s" % login_url)
            if routes:
                rc, out, err = ssh.exec(
                    "tailscale set --advertise-routes=" + shlex.quote(",".join(routes)),
                    60, sudo=True, sudo_password=sudo_password,
                )
                if rc != 0:
                    raise SetupError("设置子网路由失败: %s" % ((out + err).strip()[:1000]))
            if accept:
                rc, out, err = ssh.exec(
                    "tailscale set --accept-routes=true",
                    60, sudo=True, sudo_password=sudo_password,
                )
                if rc != 0:
                    raise SetupError("设置 accept-routes 失败: %s" % ((out + err).strip()[:1000]))

        time.sleep(3)
        rc, out, err = ssh.exec("tailscale status", 30, sudo=True, sudo_password=sudo_password)
        log("--- tailscale status ---")
        for line in out.strip().splitlines()[:8]:
            log("  " + line)

        rc, out, err = ssh.exec("tailscale ip -4", 30, sudo=True, sudo_password=sudo_password)
        ip = out.strip().splitlines()[0] if out.strip() else ""
        if not ip and not switched:
            log("节点还没有 IP，尝试启动 Tailscale ...")
            up_cmd = "tailscale up --login-server=%s --auth-key=%s --accept-dns=false" % (
                shlex.quote(login_url), shlex.quote(key)
            )
            if routes:
                up_cmd += " --advertise-routes=" + shlex.quote(",".join(routes))
            if accept:
                up_cmd += " --accept-routes"
            rc, out, err = ssh.exec(up_cmd, 180, sudo=True, sudo_password=sudo_password)
            if rc != 0:
                raise SetupError("启动 Tailscale 失败: %s" % ((out + err).strip()[:1200]))
            time.sleep(3)
            rc, out, err = ssh.exec("tailscale ip -4", 30, sudo=True, sudo_password=sudo_password)
            ip = out.strip().splitlines()[0] if out.strip() else ""

        if not ip:
            log("[!] 没有获取到 Tailscale IP，请检查 tailscaled 状态和控制服务器")
        else:
            log("Tailscale IP: %s" % ip)

        if routes:
            log("子网路由已在 Ubuntu 端发布: %s" % ",".join(routes))
            log("还需要在 Headscale 上审批（用节点 ID）:")
            log("  headscale nodes list-routes")
            log('  headscale nodes approve-routes -i <节点ID> -r "%s" --force' % ",".join(routes))
        log("完成")
    finally:
        ssh.close()


# ----------------------------- GUI -----------------------------

class App:
    def __init__(self, root, test_ui=False):
        self.root = root
        self.test_ui = test_ui
        self.queue = queue.Queue()
        self.running = False
        self.buttons = []
        root.title(APP_TITLE)
        root.geometry("940x820")
        root.minsize(820, 700)

        key_value = ""
        key_path = os.path.join(base_dir(), "key.txt")
        if os.path.isfile(key_path):
            try:
                with open(key_path, "r", encoding="utf-8", errors="replace") as fh:
                    key_value = fh.readline().strip()
            except Exception:
                pass

        self.nb = ttk.Notebook(root)
        self.nb.pack(fill="x", padx=10, pady=(10, 0))
        self.tab_win = ttk.Frame(self.nb, padding=10)
        self.tab_ubuntu = ttk.Frame(self.nb, padding=10)
        self.nb.add(self.tab_win, text="Windows 本机")
        self.nb.add(self.tab_ubuntu, text="Ubuntu (SSH)")
        self.key_value = key_value

        self._build_windows_tab()
        self._build_ubuntu_tab()
        self._build_log()

        if self.test_ui:
            self.append("[测试模式] 未提升管理员权限，仅用于查看界面。")
        self.root.after(100, self.poll)

    # ----- windows tab -----
    def _build_windows_tab(self):
        frm = self.tab_win
        self.v_server = tk.StringVar()
        self.v_key = tk.StringVar(value=self.key_value)
        self.v_local = tk.StringVar(value=DEFAULT_LOCAL_PORT)
        self.v_routes = tk.StringVar()
        self.v_accept = tk.BooleanVar(value=False)

        r = 0
        ttk.Label(frm, text="Headscale 地址（host:port）").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_server, width=36).grid(row=r, column=1, sticky="we", padx=6)
        ttk.Label(frm, text="本机回环端口").grid(row=r, column=2, sticky="w", padx=(10, 0))
        ttk.Entry(frm, textvariable=self.v_local, width=10).grid(row=r, column=3, sticky="w", padx=6)
        r += 1

        ttk.Label(frm, text="预授权密钥").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_key, show="*").grid(row=r, column=1, columnspan=3, sticky="we", padx=6)
        r += 1

        ttk.Label(frm, text="子网路由（可选，逗号分隔，留空不修改）").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_routes).grid(row=r, column=1, columnspan=3, sticky="we", padx=6)
        r += 1

        ttk.Checkbutton(frm, text="接受其他节点发布的子网路由（勾选后启用）",
                        variable=self.v_accept).grid(row=r, column=0, columnspan=4, sticky="w", pady=(2, 4))
        r += 1

        ttk.Label(frm, text="提示：会使用本机 127.0.0.1 回环代理；切换控制服务器会退出当前 tailnet。",
                  foreground="#555").grid(row=r, column=0, columnspan=4, sticky="w", pady=(2, 6))
        r += 1

        btns = ttk.Frame(frm)
        btns.grid(row=r, column=0, columnspan=4, sticky="we", pady=4)
        self.btn_run = ttk.Button(btns, text="连接并应用", command=self.start_windows)
        self.btn_run.pack(side="left")
        self.btn_status = ttk.Button(btns, text="刷新状态", command=self.status_windows)
        self.btn_status.pack(side="left", padx=8)
        ttk.Button(btns, text="清空日志", command=self.clear).pack(side="left")
        self.buttons.extend([self.btn_run, self.btn_status])

    # ----- ubuntu tab -----
    def _build_ubuntu_tab(self):
        frm = self.tab_ubuntu
        self.v_u_host = tk.StringVar()
        self.v_u_port = tk.StringVar(value="22")
        self.v_u_user = tk.StringVar()
        self.v_u_pass = tk.StringVar()
        self.v_u_sudo = tk.StringVar()
        self.v_u_server = tk.StringVar()
        self.v_u_key = tk.StringVar(value=self.key_value)
        self.v_u_routes = tk.StringVar()
        self.v_u_accept = tk.BooleanVar(value=False)

        r = 0
        ttk.Label(frm, text="Ubuntu IP / 主机名").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_u_host, width=28).grid(row=r, column=1, sticky="we", padx=6)
        ttk.Label(frm, text="SSH 端口").grid(row=r, column=2, sticky="w", padx=(10, 0))
        ttk.Entry(frm, textvariable=self.v_u_port, width=8).grid(row=r, column=3, sticky="w", padx=6)
        r += 1

        ttk.Label(frm, text="SSH 账号").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_u_user, width=28).grid(row=r, column=1, sticky="we", padx=6)
        ttk.Label(frm, text="SSH 密码").grid(row=r, column=2, sticky="w", padx=(10, 0))
        ttk.Entry(frm, textvariable=self.v_u_pass, show="*", width=24).grid(row=r, column=3, sticky="w", padx=6)
        r += 1

        ttk.Label(frm, text="sudo 密码（留空同 SSH 密码）").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_u_sudo, show="*").grid(row=r, column=1, columnspan=3, sticky="we", padx=6)
        r += 1

        ttk.Label(frm, text="Headscale 地址（host:port）").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_u_server).grid(row=r, column=1, columnspan=3, sticky="we", padx=6)
        r += 1

        ttk.Label(frm, text="预授权密钥").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_u_key, show="*").grid(row=r, column=1, columnspan=3, sticky="we", padx=6)
        r += 1

        ttk.Label(frm, text="子网路由（可选，逗号分隔，留空不修改）").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=self.v_u_routes).grid(row=r, column=1, columnspan=3, sticky="we", padx=6)
        r += 1

        ttk.Checkbutton(frm, text="接受其他节点发布的子网路由（勾选后启用）",
                        variable=self.v_u_accept).grid(row=r, column=0, columnspan=4, sticky="w", pady=(2, 4))
        r += 1

        ttk.Label(frm, text="未安装 Tailscale 时优先使用内置 deb 包离线安装；amd64 之外会退回安装脚本。",
                  foreground="#555").grid(row=r, column=0, columnspan=4, sticky="w", pady=(2, 6))
        r += 1

        btns = ttk.Frame(frm)
        btns.grid(row=r, column=0, columnspan=4, sticky="we", pady=4)
        self.btn_u_run = ttk.Button(btns, text="连接并配置", command=self.start_ubuntu)
        self.btn_u_run.pack(side="left")
        self.btn_u_status = ttk.Button(btns, text="刷新状态", command=self.status_ubuntu)
        self.btn_u_status.pack(side="left", padx=8)
        ttk.Button(btns, text="清空日志", command=self.clear).pack(side="left")
        self.buttons.extend([self.btn_u_run, self.btn_u_status])

    def _build_log(self):
        logf = ttk.LabelFrame(self.root, text="执行日志", padding=6)
        logf.pack(fill="both", expand=True, padx=10, pady=10)
        self.txt = tk.Text(logf, wrap="word", state="disabled", height=18)
        sb = ttk.Scrollbar(logf, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.pbar = ttk.Progressbar(self.root, mode="indeterminate", length=220)
        self.pbar.place(relx=1.0, rely=1.0, x=-12, y=-12, anchor="se")

    def log(self, msg):
        self.queue.put(("log", str(msg)))

    def poll(self):
        try:
            while True:
                kind, msg = self.queue.get_nowait()
                if kind == "log":
                    self.append(msg)
                elif kind == "done":
                    self.set_running(False)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def append(self, msg):
        self.txt.configure(state="normal")
        self.txt.insert("end", msg + "\n")
        self.txt.see("end")
        self.txt.configure(state="disabled")

    def clear(self):
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.configure(state="disabled")

    def set_running(self, running):
        self.running = running
        state = "disabled" if running else "normal"
        for b in self.buttons:
            b.configure(state=state)
        if running:
            self.pbar.start(12)
        else:
            self.pbar.stop()

    def start_windows(self):
        if self.running:
            return
        cfg = {
            "server": self.v_server.get().strip(),
            "key": self.v_key.get().strip(),
            "local_port": self.v_local.get().strip() or DEFAULT_LOCAL_PORT,
            "routes": self.v_routes.get().strip(),
            "accept": bool(self.v_accept.get()),
        }
        try:
            parse_server(cfg["server"])
            parse_routes(cfg["routes"])
            if not cfg["key"]:
                raise SetupError("请填写预授权密钥")
            int(cfg["local_port"])
        except SetupError as exc:
            self.append("错误: " + str(exc))
            return
        except ValueError:
            self.append("错误: 本机回环端口必须是数字")
            return
        self._run_worker(configure_windows, cfg, "[Windows] ")

    def start_ubuntu(self):
        if self.running:
            return
        cfg = {
            "host": self.v_u_host.get().strip(),
            "ssh_port": self.v_u_port.get().strip() or "22",
            "user": self.v_u_user.get().strip(),
            "password": self.v_u_pass.get(),
            "sudo_password": self.v_u_sudo.get().strip() or self.v_u_pass.get(),
            "server": self.v_u_server.get().strip(),
            "key": self.v_u_key.get().strip(),
            "routes": self.v_u_routes.get().strip(),
            "accept": bool(self.v_u_accept.get()),
        }
        try:
            if not cfg["host"]:
                raise SetupError("请填写 Ubuntu IP")
            if not cfg["user"] or not cfg["password"]:
                raise SetupError("请填写 Ubuntu SSH 账号和密码")
            parse_server(cfg["server"])
            parse_routes(cfg["routes"])
            if not cfg["key"]:
                raise SetupError("请填写预授权密钥")
            int(cfg["ssh_port"])
        except SetupError as exc:
            self.append("错误: " + str(exc))
            return
        except ValueError:
            self.append("错误: SSH 端口必须是数字")
            return
        self._run_worker(configure_ubuntu, cfg, "[Ubuntu] ")

    def _run_worker(self, func, cfg, prefix):
        self.set_running(True)
        self.append("")
        self.append("=" * 60)
        self.append(time.strftime("%Y-%m-%d %H:%M:%S") + " 开始")

        def worker():
            try:
                func(cfg, lambda m: self.log(prefix + str(m)))
            except SetupError as exc:
                self.log(prefix + "错误: " + str(exc))
            except Exception as exc:
                self.log(prefix + "未预期错误: %r" % exc)
            finally:
                self.queue.put(("done", ""))

        threading.Thread(target=worker, daemon=True).start()

    def status_windows(self):
        if self.running:
            return
        self.set_running(True)

        def worker():
            try:
                ts, _ = find_tailscale()
                if not ts:
                    self.log("[Windows] 未找到 Tailscale")
                    return
                rc, out, err = run_cmd([ts, "status"], 30)
                self.log("[Windows] --- tailscale status ---")
                for line in out.strip().splitlines()[:12]:
                    self.log("[Windows]   " + line)
                rc, out, err = run_cmd([ts, "ip", "-4"], 30)
                self.log("[Windows] IP: " + (out.strip() or "(无)"))
            except Exception as exc:
                self.log("[Windows] 错误: %r" % exc)
            finally:
                self.queue.put(("done", ""))

        threading.Thread(target=worker, daemon=True).start()

    def status_ubuntu(self):
        if self.running:
            return
        host = self.v_u_host.get().strip()
        port = self.v_u_port.get().strip() or "22"
        user = self.v_u_user.get().strip()
        password = self.v_u_pass.get()
        sudo_password = self.v_u_sudo.get().strip() or password
        if not host or not user or not password:
            self.append("错误: 请填写 Ubuntu SSH IP、账号和密码")
            return
        self.set_running(True)

        def worker():
            ssh = None
            try:
                ssh = UbuntuSSH(host, port, user, password)
                rc, out, err = ssh.exec("tailscale status", 30, sudo=True, sudo_password=sudo_password)
                self.log("[Ubuntu] --- tailscale status ---")
                for line in out.strip().splitlines()[:12]:
                    self.log("[Ubuntu]   " + line)
                rc, out, err = ssh.exec("tailscale ip -4", 30, sudo=True, sudo_password=sudo_password)
                self.log("[Ubuntu] IP: " + (out.strip() or "(无)"))
            except Exception as exc:
                self.log("[Ubuntu] 错误: %s" % exc)
            finally:
                if ssh:
                    ssh.close()
                self.queue.put(("done", ""))

        threading.Thread(target=worker, daemon=True).start()


def main():
    test_ui = "--test-ui" in sys.argv
    if os.name == "nt" and not is_admin() and not test_ui:
        if relaunch_as_admin():
            return 0
        return 1
    root = tk.Tk()
    App(root, test_ui=test_ui)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())