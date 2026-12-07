"""
Commands that work in groups (the main router is private-chat only).

  /chatid         — show this chat's id
  /newskus_here   — make this chat the target of the daily new-products report
  /del           — reply to a bot message to delete it
  /newskus        — preview: new products since the last daily report (does not
                    move the daily window)

Group privacy mode is fine: Telegram delivers commands to bots in groups.
"""
from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from config import settings
from app.services import new_products_report as report
from app.utils.logger import get_logger

logger = get_logger(__name__)
router = Router()


GROUP_COMMANDS = [
    ("newskus", "Нові картки зараз (роздріб + гурт)"),
    ("del", "Видалити повідомлення бота (відповіддю на нього)"),
    ("newskus_here", "Надсилати щоденний звіт у цей чат"),
    ("chatid", "Показати ID чату"),
]


async def register_group_commands(bot) -> None:
    """Show the group commands in the '/' menu of group chats (private menu unchanged)."""
    from aiogram.types import BotCommand, BotCommandScopeAllGroupChats

    try:
        await bot.set_my_commands(
            [BotCommand(command=c, description=d) for c, d in GROUP_COMMANDS],
            scope=BotCommandScopeAllGroupChats(),
        )
    except Exception as exc:
        logger.warning("Could not register group commands: %s", exc)


def _is_allowed(message: Message) -> bool:
    allowed = settings.allowed_users
    user = message.from_user
    return not allowed or (user is not None and user.id in allowed)


@router.message(Command("chatid"))
async def cmd_chat_id(message: Message) -> None:
    if not _is_allowed(message):
        return
    await message.reply(f"ID цього чату: <code>{message.chat.id}</code>", parse_mode="HTML")


@router.message(Command("newskus_here"))
async def cmd_newskus_here(message: Message) -> None:
    if not _is_allowed(message):
        return
    report.set_target_chat(message.chat.id)
    logger.info("New products report target set to %s", message.chat.id)
    await message.reply(
        "✅ Сюди щодня о "
        f"{report.report_time().strftime('%H:%M')} надходитимуть SKU нових товарів "
        "(роздріб + гурт).\nПереглянути зараз: /newskus"
    )


@router.message(Command("del"))
async def cmd_delete(message: Message) -> None:
    """Reply /del to one of the bot's own messages to delete it (and the command)."""
    if not _is_allowed(message):
        return
    target = message.reply_to_message
    me = await message.bot.me()
    if target is None or target.from_user is None or target.from_user.id != me.id:
        await message.reply("Відповідайте /del на повідомлення бота, яке треба видалити.")
        return
    try:
        await message.bot.delete_message(message.chat.id, target.message_id)
    except Exception as exc:
        logger.warning("Delete of bot message failed: %s", exc)
        await message.reply("⚠️ Не вдалося видалити (Telegram дозволяє лише протягом 48 год).")
        return
    try:  # removing the user's /del needs admin rights; skip silently otherwise
        await message.delete()
    except Exception:
        pass


@router.message(Command("newskus"))
async def cmd_newskus(message: Message) -> None:
    if not _is_allowed(message):
        return
    await message.reply("⏳ Завантажую фіди…")
    try:
        messages, _, _ = await report.make_report()
    except Exception as exc:
        logger.error("New products preview failed: %s", exc)
        await message.reply(f"⚠️ Помилка: {exc}")
        return
    await report.send_messages(message.bot, message.chat.id, messages)
