# pmbot

Telegram 双向私聊机器人（话题群版）。访客私聊 bot，消息自动转入你的私有话题群，**每个访客一个独立话题**；你在话题里回复，bot 以自己的名义转达给对方——全程不暴露你的个人账号。

## 特性

- 🗂 **话题隔离**：每个访客自动创建独立话题，以其昵称命名，首条消息附访客名片（昵称 / 数字 ID / 用户名 / 语言）
- 🔁 **双向全类型转发**：文字、图片、语音、贴纸、文件均可双向传递；回复走 `copy` 而非 `forward`，不泄露你的账号与群
- 💾 **持久化映射**：访客与话题的对应关系存于 SQLite，重启不丢；话题被手动删除后自动重建
- 🚫 **访客拉黑**：管理员可在访客话题内持久拉黑或解除拉黑，拉黑期间停止该访客的双向转发
- 📥 **断线补发**：服务中断期间的访客消息由 Telegram 服务器暂存（上限 24 小时），恢复后自动补收
- 🛡 **隐私路由**：按话题 ID 路由而非解析转发来源，访客开启「隐藏转发来源」也不影响回复
- ⚙️ **一键安装 + 菜单管理**：`pmbot` 命令提供交互式配置（token 在线验证、群 ID 校验、日志级别）与服务管理

## 工作原理

```
访客 ──私聊──▶ bot ──forward──▶ 话题群（该访客的专属话题）
访客 ◀──copy── bot ◀──────────  你在话题内发送的消息
```

## 环境要求

- Debian 11+ / Ubuntu 20.04+（依赖 apt 与 systemd）
- 一台能直连 `api.telegram.org` 的服务器
- root 权限（安装时创建专用低权限用户 `pmbot` 运行服务）

## 一键安装

```bash
bash <(curl -Ls https://raw.githubusercontent.com/Vossker/pmbot/main/install.sh)
```

安装完成后自动进入配置菜单，之后可随时输入 `pmbot` 再次打开。

## 首次配置

1. **创建 bot**：Telegram 中找 [@BotFather](https://t.me/BotFather) 发送 `/newbot`，获得 token
2. **创建话题群**：新建一个**私有群**，在群设置中开启「话题 (Topics)」
3. **授权 bot**：把 bot 拉进群，提升为**管理员**并勾选「管理话题」权限（必须，否则无法建话题，也收不到群内命令）
4. **填 token**：运行 `pmbot`，菜单第 1 项输入 token（会现场调用 getMe 验证），启动服务
5. **填群 ID**：在群里发送 `/id`，bot 会回复群的 chat_id（`-100` 开头），填入菜单第 2 项并重启

至此配置完成。用自己的账号私聊 bot 发条消息即可验证双向链路（无需小号，主人账号同样走访客链路）。

## 管理命令

运行 `pmbot` 进入交互菜单，或直接使用子命令：

| 命令 | 说明 |
|---|---|
| `pmbot` | 打开交互式管理菜单 |
| `pmbot start` / `stop` / `restart` | 启动 / 停止 / 重启服务 |
| `pmbot status` | 查看 systemd 服务详情 |
| `pmbot log` | 实时日志（`journalctl -f`） |
| `pmbot config` | 查看当前配置与运行状态（token 脱敏显示） |
| `pmbot update` | 从 GitHub 拉取最新版并重启（配置与数据保留） |
| `pmbot uninstall` | 卸载（可选是否保留数据目录） |

### 群内访客话题命令

以下命令仅限话题群管理员在对应访客的话题内使用：

| 命令 | 说明 |
|---|---|
| `/block`（别名 `/ban`） | 持久拉黑当前话题对应的访客，并停止该访客与话题之间的双向转发 |
| `/unblock`（别名 `/unban`） | 解除当前访客的拉黑，恢复双向转发 |

拉黑成功后，bot 会在你发送命令的位置回复「✅ 已拉黑访客 123456789，双向转发已停止。」
重复拉黑会提示该访客已在黑名单中。回执在群内可见，bot 不会通知被拉黑的访客。

两条命令也可在配置群内显式指定用户数字 ID，例如 `/block 123456789` 或
`/unblock 123456789`；即使原访客话题已被删除，也能按 ID 解除拉黑。黑名单与访客映射
一同保存在 `pmbot.db`，服务重启及执行 `pmbot update` 升级后均会保留。

## 配置文件

配置位于 `/opt/pmbot/pmbot.env`（权限 `root:600`），由 systemd 以环境变量注入。建议通过 `pmbot` 菜单修改；手动编辑后需 `pmbot restart` 生效。

| 变量 | 说明 |
|---|---|
| `PMBOT_TOKEN` | BotFather 下发的 bot token |
| `PMBOT_GROUP_ID` | 话题群 ID，`-100` 开头的负数 |
| `PMBOT_LOG_LEVEL` | `DEBUG` / `INFO`（默认）/ `WARNING` / `ERROR`；DEBUG 会额外输出每次轮询的 HTTP 请求日志，仅排障时使用 |

## 文件布局

```
/opt/pmbot/
├── pmbot.py      # bot 主程序
├── pmbot.env     # 配置文件 (root:600)
├── pmbot.db      # 访客映射与黑名单 (SQLite)
└── venv/         # Python 虚拟环境
/usr/local/bin/pmbot                  # 管理脚本
/etc/systemd/system/pmbot.service     # systemd unit
```

备份只需保存 `pmbot.env` 和 `pmbot.db` 两个文件。

## 常见问题

**群里发 `/id` 没反应？**
bot 尚未成为管理员时，默认的隐私模式（privacy mode）会拦截群内裸命令。解决：把 bot 提升为管理员（推荐，配置流程本就需要），或发送显式指名的 `/id@你的bot用户名`。

**服务挂了，期间的消息会丢吗？**
不会立即丢。未取走的更新在 Telegram 服务器保留 **24 小时**，服务恢复后自动补收并正常转发（补发消息保留原始发送时间）。超过 24 小时的部分永久丢失，systemd 已配置 `Restart=always` 将宕机窗口压至秒级。

**访客能看到我的账号或群吗？**
不能。你的回复通过 `copy` 发出，访客只能看到来自 bot 的普通消息。

**只填了 token、还没拿到群 ID，服务能启动吗？**
能。此时 `/id` 命令可用（用于获取群 ID），仅访客转发暂不生效，日志中会有提示；填入群 ID 重启后全量工作。

**访客编辑过的消息会同步吗？**
不会，只转发新消息。消息删除同理（Bot API 不提供删除事件）。

**bot 能主动私聊别人吗？**
不能。Telegram 限制 bot 只能回复主动 `/start` 过它的用户，本项目定位是"来信信箱"。

## 安全说明

- 服务以专用无登录用户 `pmbot` 运行，unit 启用 `NoNewPrivileges` / `PrivateTmp` / `ProtectSystem=full`
- token 存于 `root:600` 的配置文件，运行用户亦不可读（由 systemd 在降权前注入）
- 群内任何成员的话题回复都会被转达给访客，请仅在**可信的私有群**中使用

## License

MIT
