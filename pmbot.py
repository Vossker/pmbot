#!/usr/bin/env python3
"""
Telegram 双向私聊 bot —— 话题群版(服务化)

配置不再写在代码里, 而是由 systemd 通过 EnvironmentFile 注入环境变量
(配置文件位于 /opt/pmbot/pmbot.env, 请用 `pmbot` 管理命令修改):

  PMBOT_TOKEN      BotFather 下发的 bot token
  PMBOT_GROUP_ID   话题群 ID (-100 开头)
  PMBOT_LOG_LEVEL  DEBUG / INFO / WARNING / ERROR, 默认 INFO

依赖: python-telegram-bot >= 21
"""

import asyncio
import html
import logging
import os
import sqlite3
import sys
from pathlib import Path

from telegram import ReplyParameters, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ============ 从环境变量读取配置 ============
TOKEN = os.environ.get("PMBOT_TOKEN", "").strip()
try:
    GROUP_ID = int(os.environ.get("PMBOT_GROUP_ID", "").strip() or "0")
except ValueError:
    GROUP_ID = 0
LOG_LEVEL = os.environ.get("PMBOT_LOG_LEVEL", "INFO").strip().upper()

# 数据库随脚本自身定位, 不依赖启动时的工作目录
DB_PATH = str(Path(__file__).resolve().parent / "pmbot.db")
# ===========================================

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=getattr(logging, LOG_LEVEL, logging.INFO),
)
# httpx 在 INFO 级别会给每次 getUpdates 长轮询打一行日志, 非调试时压掉
logging.getLogger("httpx").setLevel(
    logging.INFO if LOG_LEVEL == "DEBUG" else logging.WARNING
)
log = logging.getLogger("pmbot")

db = sqlite3.connect(DB_PATH)
db.execute(
    "CREATE TABLE IF NOT EXISTS topics ("
    "user_id INTEGER PRIMARY KEY, thread_id INTEGER UNIQUE)"
)
db.execute(
    "CREATE TABLE IF NOT EXISTS blocked_users ("
    "user_id INTEGER PRIMARY KEY)"
)
db.execute("CREATE TABLE IF NOT EXISTS keywords (word TEXT PRIMARY KEY)")
db.commit()

# 防止同一访客连发多条消息时并发创建多个话题
_create_lock = asyncio.Lock()


# ---------- 映射表读写 ----------

def thread_of(user_id: int) -> int | None:
    row = db.execute(
        "SELECT thread_id FROM topics WHERE user_id=?", (user_id,)
    ).fetchone()
    return row[0] if row else None


def user_of(thread_id: int) -> int | None:
    row = db.execute(
        "SELECT user_id FROM topics WHERE thread_id=?", (thread_id,)
    ).fetchone()
    return row[0] if row else None


def save_mapping(user_id: int, thread_id: int) -> None:
    db.execute("INSERT OR REPLACE INTO topics VALUES (?, ?)", (user_id, thread_id))
    db.commit()


def drop_mapping(user_id: int) -> None:
    db.execute("DELETE FROM topics WHERE user_id=?", (user_id,))
    db.commit()


def is_blocked(user_id: int) -> bool:
    row = db.execute(
        "SELECT 1 FROM blocked_users WHERE user_id=?", (user_id,)
    ).fetchone()
    return row is not None


def block_user(user_id: int) -> bool:
    with db:
        cursor = db.execute(
            "INSERT OR IGNORE INTO blocked_users (user_id) VALUES (?)", (user_id,)
        )
    return cursor.rowcount > 0


def unblock_user(user_id: int) -> bool:
    cursor = db.execute("DELETE FROM blocked_users WHERE user_id=?", (user_id,))
    db.commit()
    return cursor.rowcount > 0


def normalize_keyword(word: str) -> str:
    """关键词统一去首尾空白并 casefold, 匹配时不区分大小写."""
    return word.strip().casefold()


def add_keyword(word: str) -> bool:
    word = normalize_keyword(word)
    if not word:
        return False
    with db:
        cursor = db.execute(
            "INSERT OR IGNORE INTO keywords (word) VALUES (?)", (word,)
        )
    return cursor.rowcount > 0


def remove_keyword(word: str) -> bool:
    with db:
        cursor = db.execute(
            "DELETE FROM keywords WHERE word=?", (normalize_keyword(word),)
        )
    return cursor.rowcount > 0


def list_keywords() -> list[str]:
    return [
        row[0] for row in db.execute("SELECT word FROM keywords ORDER BY word")
    ]


def match_keyword(text: str) -> str | None:
    """返回 text 中命中的第一个关键词(子串匹配, 忽略大小写), 未命中返回 None."""
    if not text:
        return None
    folded = text.casefold()
    for word in list_keywords():
        if word in folded:
            return word
    return None


# ---------- 核心逻辑 ----------

async def ensure_topic(user, bot) -> int:
    """返回访客对应话题的 thread_id, 不存在则新建并发一张访客名片."""
    async with _create_lock:
        thread_id = thread_of(user.id)
        if thread_id is not None:
            return thread_id

        name = (user.full_name or str(user.id))[:64]
        topic = await bot.create_forum_topic(chat_id=GROUP_ID, name=name)
        thread_id = topic.message_thread_id
        save_mapping(user.id, thread_id)
        log.info("为 %s(%d) 新建话题 thread_id=%d", name, user.id, thread_id)

        username = f"@{user.username}" if user.username else "无用户名"
        # full_name 由访客自定, 必须转义后才能进 HTML parse_mode
        card = (
            f"👤 <b>{html.escape(user.full_name)}</b>\n"
            f"🆔 <code>{user.id}</code>\n"
            f"🔗 {username}\n"
            f"🌐 语言: {user.language_code or '未知'}"
        )
        try:
            await bot.send_message(
                GROUP_ID, card, message_thread_id=thread_id, parse_mode=ParseMode.HTML
            )
        except BadRequest:
            # 名片只是辅助信息, 发送失败不应阻断该访客的消息转发
            log.exception("发送访客名片失败 (话题已建, 转发不受影响)")
        return thread_id


async def auto_block(user, msg, keyword: str, bot) -> None:
    """访客消息命中关键词: 拉黑、删除其话题, 并在 General 区通知管理员."""
    # 先拉黑: 后续任何一步失败, 该访客也已被挡住
    block_user(user.id)
    log.info("访客 %d 命中关键词 %r, 已自动拉黑", user.id, keyword)

    topic_note = ""
    thread_id = thread_of(user.id)
    if thread_id is not None:
        try:
            await bot.delete_forum_topic(GROUP_ID, thread_id)
        except TelegramError as e:
            if "thread not found" in str(e).lower():
                drop_mapping(user.id)  # 话题早已不在
            else:
                log.error(
                    "删除访客 %d 的话题失败 (%s): "
                    "请确认 bot 在话题群中拥有「删除消息」权限",
                    user.id,
                    e,
                )
                topic_note = "\n⚠️ 话题删除失败，请检查 bot 的「删除消息」权限后手动删除。"
        else:
            drop_mapping(user.id)

    content = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
    snippet = content[:200] + ("…" if len(content) > 200 else "")
    username = f"@{user.username}" if user.username else "无用户名"
    name = user.full_name or str(user.id)
    notice = (
        "🚫 <b>关键词自动拉黑</b>\n"
        f"👤 {html.escape(name)}\n"
        f"🆔 <code>{user.id}</code>\n"
        f"🔗 {username}\n"
        f"🔑 关键词: <code>{html.escape(keyword)}</code>\n"
        f"💬 {html.escape(snippet)}"
        f"{topic_note}\n\n"
        f"误杀可发送 <code>/unblock {user.id}</code> 恢复。"
    )
    try:
        # 不带 message_thread_id, 即发到 General 区
        await bot.send_message(GROUP_ID, notice, parse_mode=ParseMode.HTML)
    except TelegramError:
        log.exception("发送自动拉黑通知失败 (访客 %d 已拉黑)", user.id)


async def from_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """访客私聊 -> 转发进群里对应话题."""
    msg = update.message
    user = update.effective_user

    if is_blocked(user.id):
        log.debug("忽略已拉黑访客 %d 的消息", user.id)
        return

    if GROUP_ID >= 0:
        log.warning("收到访客消息但 PMBOT_GROUP_ID 未配置, 已忽略")
        return

    hit = match_keyword(
        getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
    )
    if hit:
        await auto_block(user, msg, hit, context.bot)
        return

    for attempt in (1, 2):
        try:
            thread_id = await ensure_topic(user, context.bot)
            await msg.forward(chat_id=GROUP_ID, message_thread_id=thread_id)
            return
        except BadRequest as e:
            err = str(e).lower()
            # 话题被手动删除过: 清掉旧映射, 重建一次再试
            if "thread not found" in err and attempt == 1:
                log.warning("访客 %d 的话题已不存在, 重建", user.id)
                drop_mapping(user.id)
                continue
            if "not enough rights" in err:
                log.error(
                    "bot 权限不足, 无法创建话题或转发: "
                    "请在话题群中将 bot 提升为管理员并勾选「管理话题」权限"
                )
                return
            log.exception("转发访客消息失败")
            return
        except Forbidden:
            log.error("bot 已被移出话题群或被限制发言, 无法转发访客消息")
            return


async def from_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """群内话题下的消息 -> 转达给对应访客."""
    msg = update.message
    if not msg.is_topic_message or msg.message_thread_id is None:
        return  # General 区或非话题消息, 忽略

    target = user_of(msg.message_thread_id)
    if target is None:
        return  # 不是本 bot 管理的话题
    if is_blocked(target):
        await msg.reply_text("⚠️ 该访客已被拉黑，请先发送 /unblock 再回复。")
        return

    try:
        # copy 而非 forward: 访客看到的是 bot 发来的普通消息, 不暴露群和你的账号
        await msg.copy(chat_id=target)
    except Forbidden:
        await msg.reply_text("⚠️ 发送失败: 对方已屏蔽或删除了 bot")
    except BadRequest as e:
        await msg.reply_text(f"⚠️ 发送失败: {e.message}")


# ---------- 命令 ----------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.type == ChatType.PRIVATE:
        if is_blocked(update.effective_user.id):
            return
        await update.message.reply_text("你好，直接发消息即可，我会转达。")


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """在任意会话中返回 chat_id(以及所在话题的 thread_id), 用于初始配置."""
    if (
        update.effective_chat.type == ChatType.PRIVATE
        and is_blocked(update.effective_user.id)
    ):
        return

    msg = update.message
    text = f"chat_id: <code>{update.effective_chat.id}</code>"
    if msg.message_thread_id is not None:
        text += f"\nthread_id: <code>{msg.message_thread_id}</code>"
    await msg.reply_text(text, parse_mode=ParseMode.HTML)


async def is_group_admin(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    """校验命令发送者是否为配置群管理员（兼容匿名管理员）."""
    msg = update.effective_message
    if msg.sender_chat is not None and msg.sender_chat.id == GROUP_ID:
        return True

    user = update.effective_user
    if user is None:
        return False
    try:
        member = await context.bot.get_chat_member(GROUP_ID, user.id)
    except TelegramError:
        log.exception("无法校验用户 %d 的群管理员身份", user.id)
        return False
    return member.status in (
        ChatMemberStatus.OWNER,
        ChatMemberStatus.ADMINISTRATOR,
    )


async def require_group_admin(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    """命令必须由管理员在配置群内发出；不满足时回复原因并返回 False."""
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None or chat.id != GROUP_ID:
        if msg is not None:
            await msg.reply_text("⚠️ 请在已配置的话题群内使用此命令。")
        return False

    if not await is_group_admin(update, context):
        await msg.reply_text("⚠️ 只有群管理员可以使用此命令。")
        return False
    return True


async def blacklist_command_target(
    update: Update, context: ContextTypes.DEFAULT_TYPE, command: str
) -> int | None:
    """解析黑名单命令的目标 user_id；位置、参数或权限不合法时回复并返回 None."""
    if not await require_group_admin(update, context):
        return None
    msg = update.effective_message

    args = getattr(context, "args", ()) or ()
    if args:
        if len(args) == 1:
            try:
                target = int(args[0])
            except ValueError:
                target = 0
            if 0 < target <= 9_223_372_036_854_775_807:
                return target
        await msg.reply_text(f"⚠️ 用法：/{command} <用户数字 ID>")
        return None

    if not msg.is_topic_message or msg.message_thread_id is None:
        await msg.reply_text(
            f"⚠️ 请在访客话题内使用 /{command}，"
            f"或发送 /{command} <用户数字 ID>。"
        )
        return None

    target = user_of(msg.message_thread_id)
    if target is None:
        await msg.reply_text("⚠️ 当前话题不是本 bot 管理的访客话题。")
        return None
    return target


async def cmd_block(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """拉黑当前访客话题或命令参数指定的访客."""
    target = await blacklist_command_target(update, context, "block")
    if target is None:
        return

    try:
        added = block_user(target)
    except sqlite3.Error:
        log.exception("保存访客 %d 的拉黑状态失败", target)
        text = f"⚠️ 无法确认访客 {target} 的拉黑状态，请稍后重试。"
    else:
        if added:
            actor = update.effective_user
            log.info("管理员 %s 拉黑访客 %d", actor.id if actor else "匿名", target)
            text = f"✅ 已拉黑访客 {target}，双向转发已停止。"
        else:
            text = f"ℹ️ 访客 {target} 已在黑名单中，无需重复拉黑。"

    # 在发起命令的位置回复管理员，即使命令已被删除也可发送回执。
    msg = update.effective_message
    await msg.reply_text(
        text,
        message_thread_id=msg.message_thread_id if msg.is_topic_message else None,
        reply_parameters=ReplyParameters(
            message_id=msg.message_id, allow_sending_without_reply=True
        ),
    )


async def cmd_unblock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """解除当前访客话题或命令参数指定访客的黑名单状态."""
    target = await blacklist_command_target(update, context, "unblock")
    if target is None:
        return

    if unblock_user(target):
        actor = update.effective_user
        log.info(
            "管理员 %s 解除访客 %d 的黑名单",
            actor.id if actor else "匿名",
            target,
        )
        text = f"✅ 已解除访客 {target} 的黑名单，可继续双向转发。"
    else:
        text = f"ℹ️ 访客 {target} 不在黑名单中。"
    await update.effective_message.reply_text(text)


async def cmd_addkw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """添加一个自动拉黑关键词."""
    if not await require_group_admin(update, context):
        return
    msg = update.effective_message
    word = normalize_keyword(" ".join(getattr(context, "args", None) or ()))
    if not word:
        await msg.reply_text("⚠️ 用法：/addkw <关键词>")
        return
    if add_keyword(word):
        log.info("新增自动拉黑关键词 %r", word)
        await msg.reply_text(f"✅ 已添加关键词：{word}")
    else:
        await msg.reply_text(f"ℹ️ 关键词已存在：{word}")


async def cmd_delkw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """删除一个自动拉黑关键词."""
    if not await require_group_admin(update, context):
        return
    msg = update.effective_message
    word = normalize_keyword(" ".join(getattr(context, "args", None) or ()))
    if not word:
        await msg.reply_text("⚠️ 用法：/delkw <关键词>")
        return
    if remove_keyword(word):
        log.info("删除自动拉黑关键词 %r", word)
        await msg.reply_text(f"✅ 已删除关键词：{word}")
    else:
        await msg.reply_text(f"ℹ️ 关键词不存在：{word}")


async def cmd_listkw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """列出全部自动拉黑关键词."""
    if not await require_group_admin(update, context):
        return
    words = list_keywords()
    if words:
        text = f"🔑 自动拉黑关键词（{len(words)} 个）：\n" + "\n".join(words)
    else:
        text = "ℹ️ 尚未设置关键词，自动拉黑未启用。用 /addkw <关键词> 添加。"
    await update.effective_message.reply_text(text)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """兜底: 任何 handler 漏掉的异常都记进日志, 避免 PTB 的裸 traceback."""
    log.error("处理更新时出现未捕获异常", exc_info=context.error)


# ---------- 入口 ----------

def main() -> None:
    if not TOKEN:
        log.error("PMBOT_TOKEN 未配置。请运行 `pmbot` 命令完成配置后再启动。")
        sys.exit(1)
    if GROUP_ID >= 0:
        log.warning(
            "PMBOT_GROUP_ID 未配置: 访客消息暂不转发。"
            "请把 bot 拉进话题群并提升为管理员, 在群里发 /id 获取群 ID, "
            "然后用 `pmbot` 命令写入配置并重启。"
        )

    app = Application.builder().token(TOKEN).build()

    app.add_error_handler(on_error)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))

    # 仅配置群的管理员可在访客话题内拉黑/解除拉黑；ban/unban 为兼容别名
    if GROUP_ID < 0:
        app.add_handler(
            CommandHandler(
                ("block", "ban"), cmd_block, filters=filters.Chat(GROUP_ID)
            )
        )
        app.add_handler(
            CommandHandler(
                ("unblock", "unban"), cmd_unblock, filters=filters.Chat(GROUP_ID)
            )
        )
        # 自动拉黑关键词的增删查
        for name, callback in (
            ("addkw", cmd_addkw),
            ("delkw", cmd_delkw),
            ("listkw", cmd_listkw),
        ):
            app.add_handler(
                CommandHandler(name, callback, filters=filters.Chat(GROUP_ID))
            )

    # 访客私聊 -> 群话题
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE
            & filters.UpdateType.MESSAGE
            & ~filters.COMMAND,
            from_user,
        )
    )

    # 群话题 -> 访客 (排除服务消息, 如"话题已创建"); 群 ID 配好后才挂载
    if GROUP_ID < 0:
        app.add_handler(
            MessageHandler(
                filters.Chat(GROUP_ID)
                & filters.UpdateType.MESSAGE
                & ~filters.COMMAND
                & ~filters.StatusUpdate.ALL,
                from_group,
            )
        )

    log.info("bot 启动, 开始轮询… (日志级别: %s)", LOG_LEVEL)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
