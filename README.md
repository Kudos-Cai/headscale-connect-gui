# Headscale Connect GUI

用于把 Windows / Ubuntu 主机快速加入自建 Headscale 的图形化工具。

## 功能

**Windows 本机**

- 自动创建 `127.0.0.1` 回环代理，Headscale 控制地址只需填 `host:port`
- 未安装 Tailscale 时，使用 exe 内置的 MSI 静默安装（可完全离线）
- 支持切换到自建 Headscale（会退出当前 tailnet）
- 支持发布子网路由、接受其他节点发布的子网路由

**Ubuntu (SSH)**

- 通过 SSH 远程配置，不需要在 Ubuntu 上运行本程序
- 未安装 Tailscale 时，优先上传内置的 amd64 deb 离线安装
- 自动安装 systemd 回环代理，重启后仍然生效
- 支持发布子网路由，并自动启用 IP 转发

## 下载

到本仓库的 **Releases** 页面下载 `Headscale-Connect-GUI.exe`。

## 使用

1. 双击 exe，UAC 选择“是”。
2. 填写 Headscale 地址（格式 `host:port`）和预授权密钥。
3. 可选填写子网路由，逗号分隔，例如 `192.168.1.0/24,10.0.0.0/8`。
4. Windows 标签页点“连接并应用”；Ubuntu 标签页填写 SSH 信息后点“连接并配置”。
5. 发布子网路由后，还需要在 Headscale 服务器上审批：

   ```bash
   headscale nodes list-routes
   headscale nodes approve-routes -i <节点ID> -r "<网段>" --force
   ```

预授权密钥在界面中手动填写，程序不会保存到文件。

## 注意

- 切换控制服务器会先退出当前 tailnet（官方或自建），请确认后再操作。
- 目标 Ubuntu 必须能访问 Headscale 控制地址。如果日志出现 `Connection reset`，通常是网络策略拦截，需要网络管理员放行；本工具不会绕过任何访问控制。
- 内置 Windows MSI 版本为 1.104.7；如需其他版本，把对应 MSI 放到 exe 同目录，程序会优先使用。
- 内置 Linux deb 为 amd64 1.106.4；arm64 等架构会退回安装脚本，需要能访问镜像源。
- exe 未签名，Windows SmartScreen 可能提示“未知发布者”，选择“仍要运行”即可。
- 仅用于你自己的设备，并请遵守所在网络的安全策略。

## 从源码运行 / 打包

直接运行：

```bash
python headscale-connect-gui.py
```

打包（先把 Tailscale 官方 MSI、deb 和安装脚本放到同目录）：

```bash
python -m PyInstaller --noconfirm --clean --onefile --noconsole \
  --name Headscale-Connect-GUI \
  --add-data "tailscale-setup-<version>-amd64.msi;." \
  --add-data "tailscale_<version>_amd64.deb;." \
  --add-data "tailscale-archive-keyring_<version>_all.deb;." \
  --add-data "ts-install.sh;." \
  headscale-connect-gui.py
```

## 内置组件

内置的 Tailscale 安装包版权归 Tailscale Inc.，遵循 BSD-3-Clause；其余组件遵循各自许可证。

## 免责声明

本工具会修改系统网络配置并切换 Tailscale 控制服务器。使用前请确认你拥有目标设备的授权，并自行承担配置变更的风险。