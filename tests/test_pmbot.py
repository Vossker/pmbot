from __future__ import annotations

import importlib.util
import os
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_MODULE = PROJECT_ROOT / "pmbot.py"
GROUP_ID = -1001234567890
_MISSING = object()


def _telegram_stubs() -> dict[str, types.ModuleType]:
    """Return the minimal python-telegram-bot module surface pmbot imports."""
    telegram = types.ModuleType("telegram")
    telegram.__path__ = []
    constants = types.ModuleType("telegram.constants")
    error = types.ModuleType("telegram.error")
    ext = types.ModuleType("telegram.ext")
    ext.__path__ = []
    filters = types.ModuleType("telegram.ext.filters")

    class Update:
        ALL_TYPES = object()

    class ChatMemberStatus:
        OWNER = "owner"
        ADMINISTRATOR = "administrator"

    class ChatType:
        PRIVATE = "private"

    class ParseMode:
        HTML = "HTML"

    class TelegramError(Exception):
        pass

    class BadRequest(TelegramError):
        def __init__(self, message: str = "") -> None:
            super().__init__(message)
            self.message = message

    class Forbidden(TelegramError):
        pass

    class ContextTypes:
        DEFAULT_TYPE = object

    class Application:
        pass

    class CommandHandler:
        pass

    class MessageHandler:
        pass

    telegram.Update = Update
    telegram.ReplyParameters = SimpleNamespace
    constants.ChatMemberStatus = ChatMemberStatus
    constants.ChatType = ChatType
    constants.ParseMode = ParseMode
    error.BadRequest = BadRequest
    error.Forbidden = Forbidden
    error.TelegramError = TelegramError
    ext.Application = Application
    ext.CommandHandler = CommandHandler
    ext.ContextTypes = ContextTypes
    ext.MessageHandler = MessageHandler
    ext.filters = filters

    return {
        "telegram": telegram,
        "telegram.constants": constants,
        "telegram.error": error,
        "telegram.ext": ext,
        "telegram.ext.filters": filters,
    }


class PMBotTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._temp_dir = tempfile.TemporaryDirectory()
        cls.temp_path = Path(cls._temp_dir.name)
        cls.module_path = cls.temp_path / "pmbot.py"
        shutil.copy2(SOURCE_MODULE, cls.module_path)

        cls._stub_modules = _telegram_stubs()
        cls._saved_modules = {
            name: sys.modules.get(name, _MISSING) for name in cls._stub_modules
        }
        sys.modules.update(cls._stub_modules)

        cls.module_name = "pmbot_under_test"
        spec = importlib.util.spec_from_file_location(cls.module_name, cls.module_path)
        if spec is None or spec.loader is None:
            raise RuntimeError("unable to load pmbot.py for tests")
        module = importlib.util.module_from_spec(spec)
        sys.modules[cls.module_name] = module
        with patch.dict(
            os.environ,
            {"PMBOT_TOKEN": "test-token", "PMBOT_GROUP_ID": str(GROUP_ID)},
        ):
            spec.loader.exec_module(module)
        cls.pmbot = module

    @classmethod
    def tearDownClass(cls) -> None:
        cls.pmbot.db.close()
        sys.modules.pop(cls.module_name, None)
        for name, previous in cls._saved_modules.items():
            if previous is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
        cls._temp_dir.cleanup()
        super().tearDownClass()

    def setUp(self) -> None:
        self.pmbot.GROUP_ID = GROUP_ID
        self.pmbot.db.execute("DELETE FROM blocked_users")
        self.pmbot.db.execute("DELETE FROM topics")
        self.pmbot.db.execute("DELETE FROM keywords")
        self.pmbot.db.commit()

    def _visitor_update(self, user_id: int, text=None, caption=None):
        message = SimpleNamespace(text=text, caption=caption, forward=AsyncMock())
        user = SimpleNamespace(
            id=user_id, full_name="Spam <b>Bot</b>", username="spammer"
        )
        update = SimpleNamespace(message=message, effective_user=user)
        bot = SimpleNamespace(
            delete_forum_topic=AsyncMock(), send_message=AsyncMock()
        )
        return update, message, SimpleNamespace(bot=bot), bot

    def test_keyword_storage_normalizes_case(self) -> None:
        self.assertTrue(self.pmbot.add_keyword("  ViP群 "))
        self.assertFalse(self.pmbot.add_keyword("vip群"))
        self.assertFalse(self.pmbot.add_keyword("   "))
        self.assertEqual(self.pmbot.list_keywords(), ["vip群"])
        self.assertTrue(self.pmbot.remove_keyword("VIP群"))
        self.assertFalse(self.pmbot.remove_keyword("vip群"))
        self.assertEqual(self.pmbot.list_keywords(), [])

    def test_match_keyword_is_case_insensitive_substring(self) -> None:
        self.assertIsNone(self.pmbot.match_keyword("加我 Telegram"))
        self.pmbot.add_keyword("telegram")
        self.assertEqual(self.pmbot.match_keyword("加我 TeleGram 号"), "telegram")
        self.assertIsNone(self.pmbot.match_keyword("你好"))
        self.assertIsNone(self.pmbot.match_keyword(""))

    async def test_keyword_hit_blocks_and_deletes_existing_topic(self) -> None:
        self.pmbot.add_keyword("兼职")
        self.pmbot.save_mapping(111, 3111)
        update, message, context, bot = self._visitor_update(111, text="日结兼职<点我>")
        ensure_topic = AsyncMock()

        with patch.object(self.pmbot, "ensure_topic", ensure_topic):
            await self.pmbot.from_user(update, context)

        self.assertTrue(self.pmbot.is_blocked(111))
        bot.delete_forum_topic.assert_awaited_once_with(GROUP_ID, 3111)
        self.assertIsNone(self.pmbot.thread_of(111))
        ensure_topic.assert_not_awaited()
        message.forward.assert_not_awaited()
        bot.send_message.assert_awaited_once()
        notice = bot.send_message.await_args
        self.assertEqual(notice.args[0], GROUP_ID)
        self.assertNotIn("message_thread_id", notice.kwargs)
        self.assertIn("/unblock 111", notice.args[1])
        self.assertIn("兼职", notice.args[1])
        self.assertIn("Spam &lt;b&gt;Bot&lt;/b&gt;", notice.args[1])
        self.assertIn("&lt;点我&gt;", notice.args[1])
        self.assertNotIn("话题删除失败", notice.args[1])

    async def test_keyword_hit_from_new_visitor_creates_no_topic(self) -> None:
        self.pmbot.add_keyword("兼职")
        update, message, context, bot = self._visitor_update(112, caption="高薪兼职")
        ensure_topic = AsyncMock()

        with patch.object(self.pmbot, "ensure_topic", ensure_topic):
            await self.pmbot.from_user(update, context)

        self.assertTrue(self.pmbot.is_blocked(112))
        bot.delete_forum_topic.assert_not_awaited()
        ensure_topic.assert_not_awaited()
        message.forward.assert_not_awaited()
        bot.send_message.assert_awaited_once()

    async def test_keyword_hit_keeps_mapping_when_topic_delete_fails(self) -> None:
        self.pmbot.add_keyword("兼职")
        self.pmbot.save_mapping(113, 3113)
        update, message, context, bot = self._visitor_update(113, text="兼职")
        bot.delete_forum_topic.side_effect = self.pmbot.BadRequest(
            "Not enough rights to delete the topic"
        )

        with self.assertLogs("pmbot", level="ERROR"):
            await self.pmbot.from_user(update, context)

        self.assertTrue(self.pmbot.is_blocked(113))
        self.assertEqual(self.pmbot.thread_of(113), 3113)
        message.forward.assert_not_awaited()
        self.assertIn("话题删除失败", bot.send_message.await_args.args[1])

    async def test_keyword_hit_drops_mapping_when_topic_already_gone(self) -> None:
        self.pmbot.add_keyword("兼职")
        self.pmbot.save_mapping(114, 3114)
        update, _, context, bot = self._visitor_update(114, text="兼职")
        bot.delete_forum_topic.side_effect = self.pmbot.BadRequest(
            "Message thread not found"
        )

        await self.pmbot.from_user(update, context)

        self.assertTrue(self.pmbot.is_blocked(114))
        self.assertIsNone(self.pmbot.thread_of(114))
        self.assertNotIn("话题删除失败", bot.send_message.await_args.args[1])

    async def test_message_without_keyword_is_forwarded(self) -> None:
        self.pmbot.add_keyword("兼职")
        update, message, context, bot = self._visitor_update(115, text="你好")
        ensure_topic = AsyncMock(return_value=3115)

        with patch.object(self.pmbot, "ensure_topic", ensure_topic):
            await self.pmbot.from_user(update, context)

        self.assertFalse(self.pmbot.is_blocked(115))
        message.forward.assert_awaited_once_with(
            chat_id=GROUP_ID, message_thread_id=3115
        )
        bot.send_message.assert_not_awaited()

    async def test_keyword_commands_require_admin(self) -> None:
        update, message = self._topic_update(3505, 9002)
        bot = SimpleNamespace(
            get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member"))
        )
        context = SimpleNamespace(bot=bot, args=["兼职"])

        await self.pmbot.cmd_addkw(update, context)

        self.assertEqual(self.pmbot.list_keywords(), [])
        self.assertIn("只有群管理员", message.reply_text.await_args.args[0])

    async def test_admin_manages_keywords_with_commands(self) -> None:
        update, message = self._topic_update(3505, 9001)
        bot = SimpleNamespace(
            get_chat_member=AsyncMock(
                return_value=SimpleNamespace(status="administrator")
            )
        )
        context = SimpleNamespace(bot=bot, args=["Free", "USDT"])

        await self.pmbot.cmd_addkw(update, context)
        self.assertEqual(self.pmbot.list_keywords(), ["free usdt"])

        await self.pmbot.cmd_listkw(update, context)
        self.assertIn("free usdt", message.reply_text.await_args.args[0])

        await self.pmbot.cmd_delkw(update, context)
        self.assertEqual(self.pmbot.list_keywords(), [])

        context.args = []
        await self.pmbot.cmd_addkw(update, context)
        self.assertIn("用法", message.reply_text.await_args.args[0])

    def _topic_update(self, thread_id: int, sender_id: int):
        message = SimpleNamespace(
            message_id=91,
            sender_chat=None,
            is_topic_message=True,
            message_thread_id=thread_id,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=GROUP_ID, type="supergroup"),
            effective_user=SimpleNamespace(id=sender_id),
        )
        return update, message

    def test_blacklist_storage_is_idempotent_and_committed(self) -> None:
        user_id = 101

        self.assertTrue(self.pmbot.block_user(user_id))
        self.assertFalse(self.pmbot.block_user(user_id))
        self.assertTrue(self.pmbot.is_blocked(user_id))

        with sqlite3.connect(self.pmbot.DB_PATH) as second_connection:
            stored = second_connection.execute(
                "SELECT user_id FROM blocked_users WHERE user_id=?", (user_id,)
            ).fetchone()
        self.assertEqual(stored, (user_id,))

        self.assertTrue(self.pmbot.unblock_user(user_id))
        self.assertFalse(self.pmbot.unblock_user(user_id))
        self.assertFalse(self.pmbot.is_blocked(user_id))

    def test_blocking_preserves_topic_mapping(self) -> None:
        user_id = 202
        thread_id = 3202
        self.pmbot.save_mapping(user_id, thread_id)

        self.pmbot.block_user(user_id)
        self.assertEqual(self.pmbot.thread_of(user_id), thread_id)
        self.assertEqual(self.pmbot.user_of(thread_id), user_id)

        self.pmbot.unblock_user(user_id)
        self.assertEqual(self.pmbot.thread_of(user_id), thread_id)
        self.assertEqual(self.pmbot.user_of(thread_id), user_id)

    async def test_from_user_does_not_forward_blocked_visitor(self) -> None:
        user_id = 303
        self.pmbot.block_user(user_id)
        message = SimpleNamespace(forward=AsyncMock())
        update = SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=user_id),
        )
        context = SimpleNamespace(bot=SimpleNamespace())
        ensure_topic = AsyncMock()

        with patch.object(self.pmbot, "ensure_topic", ensure_topic):
            await self.pmbot.from_user(update, context)

        ensure_topic.assert_not_awaited()
        message.forward.assert_not_awaited()

    async def test_from_group_does_not_copy_to_blocked_visitor(self) -> None:
        user_id = 404
        thread_id = 3404
        self.pmbot.save_mapping(user_id, thread_id)
        self.pmbot.block_user(user_id)
        message = SimpleNamespace(
            is_topic_message=True,
            message_thread_id=thread_id,
            copy=AsyncMock(),
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(message=message)

        await self.pmbot.from_group(update, SimpleNamespace())

        message.copy.assert_not_awaited()
        message.reply_text.assert_awaited_once()
        self.assertIn("已被拉黑", message.reply_text.await_args.args[0])

    async def test_admin_can_block_and_unblock_topic_visitor(self) -> None:
        user_id = 505
        thread_id = 3505
        admin_id = 9001
        self.pmbot.save_mapping(user_id, thread_id)
        update, message = self._topic_update(thread_id, admin_id)
        get_chat_member = AsyncMock(
            return_value=SimpleNamespace(
                status=self.pmbot.ChatMemberStatus.ADMINISTRATOR
            )
        )
        context = SimpleNamespace(bot=SimpleNamespace(get_chat_member=get_chat_member))

        await self.pmbot.cmd_block(update, context)

        self.assertTrue(self.pmbot.is_blocked(user_id))
        get_chat_member.assert_awaited_once_with(GROUP_ID, admin_id)
        message.reply_text.assert_awaited_once()
        receipt = message.reply_text.await_args
        self.assertIn(f"已拉黑访客 {user_id}", receipt.args[0])
        self.assertEqual(receipt.kwargs["message_thread_id"], thread_id)
        reply = receipt.kwargs["reply_parameters"]
        self.assertEqual(reply.message_id, message.message_id)
        self.assertTrue(reply.allow_sending_without_reply)

        message.reply_text.reset_mock()
        get_chat_member.reset_mock()
        await self.pmbot.cmd_unblock(update, context)

        self.assertFalse(self.pmbot.is_blocked(user_id))
        get_chat_member.assert_awaited_once_with(GROUP_ID, admin_id)
        self.assertIn("已解除", message.reply_text.await_args.args[0])

    async def test_block_by_id_replies_in_general_even_on_repeat(self) -> None:
        update, message = self._topic_update(3505, 9001)
        message.is_topic_message = False
        message.message_thread_id = None
        self.pmbot.save_mapping(505, 3505)
        bot = SimpleNamespace(send_message=AsyncMock())
        bot.get_chat_member = AsyncMock(
            return_value=SimpleNamespace(status="administrator")
        )
        context = SimpleNamespace(bot=bot, args=["505"])

        for expected in ("已拉黑访客 505", "访客 505 已在黑名单中"):
            message.reply_text.reset_mock()
            await self.pmbot.cmd_block(update, context)
            message.reply_text.assert_awaited_once()
            receipt = message.reply_text.await_args
            self.assertIn(expected, receipt.args[0])
            self.assertIsNone(receipt.kwargs["message_thread_id"])
        bot.send_message.assert_not_awaited()

    async def test_failed_block_write_does_not_report_success(self) -> None:
        self.pmbot.save_mapping(505, 3505)
        update, message = self._topic_update(3505, 9001)
        message.sender_chat = update.effective_chat
        self.pmbot.db.execute("PRAGMA query_only = ON")
        try:
            with self.assertLogs("pmbot", level="ERROR"):
                await self.pmbot.cmd_block(update, SimpleNamespace())
        finally:
            self.pmbot.db.execute("PRAGMA query_only = OFF")

        self.assertFalse(self.pmbot.is_blocked(505))
        message.reply_text.assert_awaited_once()
        receipt = message.reply_text.await_args
        self.assertIn("无法确认访客 505", receipt.args[0])
        self.assertNotIn("已拉黑", receipt.args[0])
        self.assertEqual(receipt.kwargs["message_thread_id"], 3505)

    async def test_non_admin_cannot_block_topic_visitor(self) -> None:
        user_id = 606
        thread_id = 3606
        sender_id = 9002
        self.pmbot.save_mapping(user_id, thread_id)
        update, message = self._topic_update(thread_id, sender_id)
        get_chat_member = AsyncMock(
            return_value=SimpleNamespace(status="member")
        )
        context = SimpleNamespace(bot=SimpleNamespace(get_chat_member=get_chat_member))

        await self.pmbot.cmd_block(update, context)

        self.assertFalse(self.pmbot.is_blocked(user_id))
        get_chat_member.assert_awaited_once_with(GROUP_ID, sender_id)
        message.reply_text.assert_awaited_once()
        self.assertIn("只有群管理员", message.reply_text.await_args.args[0])

    async def test_admin_can_unblock_by_id_without_visitor_topic(self) -> None:
        user_id = 707
        admin_id = 9003
        self.pmbot.block_user(user_id)
        message = SimpleNamespace(
            sender_chat=None,
            is_topic_message=False,
            message_thread_id=None,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=GROUP_ID, type="supergroup"),
            effective_user=SimpleNamespace(id=admin_id),
        )
        get_chat_member = AsyncMock(
            return_value=SimpleNamespace(
                status=self.pmbot.ChatMemberStatus.ADMINISTRATOR
            )
        )
        context = SimpleNamespace(
            bot=SimpleNamespace(get_chat_member=get_chat_member),
            args=[str(user_id)],
        )

        await self.pmbot.cmd_unblock(update, context)

        self.assertFalse(self.pmbot.is_blocked(user_id))
        self.assertIn("已解除", message.reply_text.await_args.args[0])

    async def test_blocked_visitor_gets_no_private_command_reply(self) -> None:
        user_id = 808
        self.pmbot.block_user(user_id)
        message = SimpleNamespace(
            message_thread_id=None,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            message=message,
            effective_chat=SimpleNamespace(type=self.pmbot.ChatType.PRIVATE),
            effective_user=SimpleNamespace(id=user_id),
        )

        await self.pmbot.cmd_start(update, SimpleNamespace())
        await self.pmbot.cmd_id(update, SimpleNamespace())

        message.reply_text.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
