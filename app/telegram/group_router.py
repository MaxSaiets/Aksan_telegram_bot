"""
Commands that work in groups (the main router is private-chat only).

  /chatid         — show this chat's id
  /newskus_here   — make this chat the target of the daily new-products report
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
