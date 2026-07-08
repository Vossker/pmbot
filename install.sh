#!/usr/bin/env bash
#
# pmbot 一键安装脚本
# 用法: bash <(curl -Ls https://raw.githubusercontent.com/Vossker/pmbot/main/install.sh)
#
# 适用: Debian 11+/Ubuntu 20.04+ (依赖 apt 与 systemd)

set -u

# ============ 配置 ============
REPO="Vossker/pmbot"
BRANCH="main"
INSTALL_DIR="/opt/pmbot"
BIN_PATH="/usr/local/bin/pmbot"
SERVICE_FILE="/etc/systemd/system/pmbot.service"
BASE_URL="https://raw.githubusercontent.com/${REPO}/${BRANCH}"
# ==============================

red()    { echo -e "\033[31m$*\033[0m"; }
green()  { echo -e "\033[32m$*\033[0m"; }
yellow() { echo -e "\033[33m$*\033[0m"; }

die() { red "错误: $*"; exit 1; }

[[ $EUID -eq 0 ]] || die "请以 root 运行本脚本"
command -v apt-get >/dev/null || die "仅支持 Debian/Ubuntu 系统 (未找到 apt)"
command -v systemctl >/dev/null || die "未找到 systemd"

green ">>> [1/6] 安装系统依赖 (python3-venv, curl)…"
apt-get update -qq
apt-get install -y -qq python3 python3-venv curl >/dev/null || die "依赖安装失败"

green ">>> [2/6] 创建运行用户与目录…"
id pmbot &>/dev/null || useradd -r -m -d "$INSTALL_DIR" -s /usr/sbin/nologin pmbot
mkdir -p "$INSTALL_DIR"

green ">>> [3/6] 下载 bot 程序与管理脚本…"
curl -fsSL "${BASE_URL}/pmbot.py" -o "${INSTALL_DIR}/pmbot.py" \
    || die "下载 pmbot.py 失败, 请检查仓库地址: ${BASE_URL}/pmbot.py"
curl -fsSL "${BASE_URL}/pmbot.sh" -o "$BIN_PATH" \
    || die "下载 pmbot.sh 失败"
chmod +x "$BIN_PATH"

green ">>> [4/6] 创建 Python 虚拟环境并安装依赖…"
[[ -d "${INSTALL_DIR}/venv" ]] || python3 -m venv "${INSTALL_DIR}/venv"
"${INSTALL_DIR}/venv/bin/pip" install -q -U pip "python-telegram-bot>=21" \
    || die "pip 安装 python-telegram-bot 失败"

green ">>> [5/6] 写入配置文件与 systemd unit…"
# 配置文件已存在则保留 (重装/升级不丢配置)
if [[ ! -f "${INSTALL_DIR}/pmbot.env" ]]; then
    cat > "${INSTALL_DIR}/pmbot.env" <<'EOF'
PMBOT_TOKEN=
PMBOT_GROUP_ID=
PMBOT_LOG_LEVEL=INFO
EOF
fi
chown root:root "${INSTALL_DIR}/pmbot.env"
chmod 600 "${INSTALL_DIR}/pmbot.env"
chown -R pmbot:pmbot "${INSTALL_DIR}/pmbot.py" "${INSTALL_DIR}/venv"
chown pmbot:pmbot "$INSTALL_DIR"

cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Telegram PM bot (topics)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=pmbot
Group=pmbot
WorkingDirectory=${INSTALL_DIR}
EnvironmentFile=-${INSTALL_DIR}/pmbot.env
ExecStart=${INSTALL_DIR}/venv/bin/python ${INSTALL_DIR}/pmbot.py
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable pmbot >/dev/null 2>&1

green ">>> [6/6] 安装完成!"
echo
yellow "接下来将进入配置菜单, 之后可随时输入 pmbot 命令再次打开。"
echo
exec "$BIN_PATH"
