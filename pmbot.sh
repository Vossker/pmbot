#!/usr/bin/env bash
#
# pmbot 管理脚本 —— 安装于 /usr/local/bin/pmbot
# 直接运行进入交互菜单, 也支持子命令:
#   pmbot start|stop|restart|status|log|config|update|uninstall

set -u

# ============ 配置 ============
REPO="Vossker/pmbot"
BRANCH="main"
INSTALL_DIR="/opt/pmbot"
ENV_FILE="${INSTALL_DIR}/pmbot.env"
SERVICE="pmbot"
BASE_URL="https://raw.githubusercontent.com/${REPO}/${BRANCH}"
# ==============================

red()    { echo -e "\033[31m$*\033[0m"; }
green()  { echo -e "\033[32m$*\033[0m"; }
yellow() { echo -e "\033[33m$*\033[0m"; }

[[ $EUID -eq 0 ]] || { red "请以 root 运行 pmbot 命令"; exit 1; }

# ---------- 配置文件读写 ----------

get_kv() { grep "^${1}=" "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2-; }

set_kv() {
    local key="$1" val="$2"
    touch "$ENV_FILE"
    if grep -q "^${key}=" "$ENV_FILE"; then
        sed -i "s|^${key}=.*|${key}=${val}|" "$ENV_FILE"
    else
        echo "${key}=${val}" >> "$ENV_FILE"
    fi
    chown root:root "$ENV_FILE"
    chmod 600 "$ENV_FILE"
}

restart_prompt() {
    read -rp "配置已保存, 是否立即重启服务使其生效? [Y/n]: " ans
    [[ ${ans:-Y} =~ ^[Nn]$ ]] || do_restart
}

# ---------- 配置项 ----------

set_token() {
    read -rp "请输入 Bot Token: " token
    [[ -z $token ]] && { red "未输入, 已取消"; return; }

    echo "正在通过 getMe 验证 token…"
    local resp
    resp=$(curl -s --max-time 10 "https://api.telegram.org/bot${token}/getMe" || true)
    if echo "$resp" | grep -q '"ok":true'; then
        local uname
        uname=$(echo "$resp" | sed -n 's/.*"username":"\([^"]*\)".*/\1/p')
        green "验证成功: @${uname}"
    elif echo "$resp" | grep -q '"ok":false'; then
        red "token 无效 (getMe 返回失败), 未保存"
        return
    else
        yellow "无法连接 api.telegram.org, 跳过在线验证, token 已保存"
    fi
    set_kv PMBOT_TOKEN "$token"
    restart_prompt
}

set_group() {
    yellow "提示: 先把 bot 拉进已开启话题的群并提升为管理员,"
    yellow "在群里发 /id 即可获得群 ID (通常为 -100 开头的负数)"
    read -rp "请输入群组 ID: " gid
    [[ "$gid" =~ ^-?[0-9]+$ ]] || { red "格式错误, 应为整数"; return; }
    [[ "$gid" == -100* ]] || yellow "警告: 话题群 ID 一般以 -100 开头, 请确认无误"
    set_kv PMBOT_GROUP_ID "$gid"
    restart_prompt
}

set_loglevel() {
    echo "1) DEBUG   (含每次轮询的 httpx 请求日志, 仅排障用)"
    echo "2) INFO    (默认: 新建话题等关键事件)"
    echo "3) WARNING (仅告警与错误)"
    echo "4) ERROR   (仅错误)"
    read -rp "请选择 [1-4]: " n
    local level
    case "$n" in
        1) level=DEBUG ;;
        2) level=INFO ;;
        3) level=WARNING ;;
        4) level=ERROR ;;
        *) red "无效选择"; return ;;
    esac
    set_kv PMBOT_LOG_LEVEL "$level"
    restart_prompt
}

show_config() {
    local token gid level
    token=$(get_kv PMBOT_TOKEN)
    gid=$(get_kv PMBOT_GROUP_ID)
    level=$(get_kv PMBOT_LOG_LEVEL)
    echo "----------------------------------------"
    if [[ -n $token ]]; then
        echo "Bot Token : ${token:0:10}***(已脱敏)"
    else
        red  "Bot Token : 未配置"
    fi
    if [[ -n $gid ]]; then
        echo "群组 ID   : ${gid}"
    else
        red  "群组 ID   : 未配置"
    fi
    echo "日志级别  : ${level:-INFO}"
    if systemctl is-active --quiet "$SERVICE"; then
        green "服务状态 : 运行中"
    else
        red   "服务状态 : 未运行"
    fi
    echo "开机自启  : $(systemctl is-enabled "$SERVICE" 2>/dev/null || echo 未知)"
    echo "----------------------------------------"
}

# ---------- 服务操作 ----------

check_configured() {
    if [[ -z $(get_kv PMBOT_TOKEN) ]]; then
        red "Bot Token 尚未配置, 请先完成配置 (菜单第 1 项)"
        return 1
    fi
    return 0
}

do_start()   { check_configured && systemctl start "$SERVICE" && green "已启动"; }
do_stop()    { systemctl stop "$SERVICE" && green "已停止"; }
do_restart() { check_configured && systemctl restart "$SERVICE" && green "已重启"; }
do_status()  { systemctl status "$SERVICE" --no-pager -l || true; }
do_log()     { yellow "实时日志 (Ctrl+C 退出):"; journalctl -u "$SERVICE" -f; }

do_update() {
    green "从 ${REPO}(${BRANCH}) 拉取最新版本…"
    curl -fsSL "${BASE_URL}/pmbot.py" -o "${INSTALL_DIR}/pmbot.py.new" \
        || { red "下载 pmbot.py 失败"; return; }
    mv "${INSTALL_DIR}/pmbot.py.new" "${INSTALL_DIR}/pmbot.py"
    chown pmbot:pmbot "${INSTALL_DIR}/pmbot.py"

    curl -fsSL "${BASE_URL}/pmbot.sh" -o /usr/local/bin/pmbot.new \
        || { red "下载 pmbot.sh 失败"; return; }
    mv /usr/local/bin/pmbot.new /usr/local/bin/pmbot
    chmod +x /usr/local/bin/pmbot

    "${INSTALL_DIR}/venv/bin/pip" install -q -U "python-telegram-bot>=21"
    systemctl restart "$SERVICE"
    green "更新完成并已重启服务"
}

do_uninstall() {
    read -rp "确认卸载 pmbot? [y/N]: " ans
    [[ ${ans:-N} =~ ^[Yy]$ ]] || { echo "已取消"; return; }
    systemctl stop "$SERVICE" 2>/dev/null
    systemctl disable "$SERVICE" 2>/dev/null
    rm -f /etc/systemd/system/pmbot.service
    systemctl daemon-reload
    rm -f /usr/local/bin/pmbot
    read -rp "是否同时删除数据目录 ${INSTALL_DIR}(含配置与访客话题映射库)? [y/N]: " ans2
    if [[ ${ans2:-N} =~ ^[Yy]$ ]]; then
        userdel pmbot 2>/dev/null
        rm -rf "$INSTALL_DIR"
        green "已卸载并清除全部数据"
    else
        green "已卸载, 数据保留在 ${INSTALL_DIR}"
    fi
    exit 0
}

# ---------- 菜单 ----------

show_menu() {
    while true; do
        echo
        green  "========= pmbot 管理菜单 ========="
        echo   "  1. 设置 Bot Token"
        echo   "  2. 设置群组 ID"
        echo   "  3. 设置日志级别"
        echo   "  4. 查看当前配置与状态"
        echo   "  --------------------------------"
        echo   "  5. 启动服务"
        echo   "  6. 停止服务"
        echo   "  7. 重启服务"
        echo   "  8. 查看服务详情"
        echo   "  9. 实时日志"
        echo   "  --------------------------------"
        echo   " 10. 更新 (从 GitHub 拉取最新)"
        echo   " 11. 卸载"
        echo   "  0. 退出"
        green  "=================================="
        read -rp "请选择: " choice
        case "$choice" in
            1) set_token ;;
            2) set_group ;;
            3) set_loglevel ;;
            4) show_config ;;
            5) do_start ;;
            6) do_stop ;;
            7) do_restart ;;
            8) do_status ;;
            9) do_log ;;
            10) do_update ;;
            11) do_uninstall ;;
            0) exit 0 ;;
            *) red "无效选择" ;;
        esac
    done
}

# ---------- 入口 ----------

case "${1:-menu}" in
    start)     do_start ;;
    stop)      do_stop ;;
    restart)   do_restart ;;
    status)    do_status ;;
    log)       do_log ;;
    config)    show_config ;;
    update)    do_update ;;
    uninstall) do_uninstall ;;
    menu|*)    show_menu ;;
esac
