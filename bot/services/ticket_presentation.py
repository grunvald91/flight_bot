"""Telegram text/photo result transitions. Native actions stay below the image."""
import logging
from datetime import datetime, timezone

from aiogram.types import Message, BufferedInputFile, InputMediaPhoto
from aiogram.exceptions import TelegramBadRequest
from bot.services.ticket_images import ticket_images
from bot.services.ticket_card_adapter import to_card

logger = logging.getLogger(__name__)


async def replace_text(message, text, **kwargs):
    # Telegram cannot turn a photo into a standalone text message via edit_text.
    # Send the new text first; only then retire the previous photo.
    if not isinstance(message, Message) or not message.photo:
        await message.edit_text(text, **kwargs)
        return message
    new = await message.answer(text, **kwargs)
    await retire(message)
    return new


async def retire(message):
    try:
        await message.delete()
    except Exception:
        try:
            await message.edit_reply_markup(reply_markup=None)
        except Exception:
            logger.warning("Could not retire old result message")


async def show_ticket(message, *, row, ctx, index, text, caption, keyboard,
                      provider="tutu", edit=True, flight_mode=None):
    """Render only the open offer. Fall back to the full existing text card."""
    if isinstance(message, Message):
        try:
            if provider=="tutu" and ctx.mode=="plane":
                from bot.services.flight_card_integration import flight_card_html
                png=await ticket_images.render_html(flight_card_html(row,ctx,mode=flight_mode))
            else:
                card = to_card(row, ctx, index, fetched_at=datetime.now(timezone.utc), provider=provider)
                png = await ticket_images.render(card)
            if png and len(caption.encode("utf-16-le")) // 2 <= 950:
                photo = BufferedInputFile(png, filename="ticket.png")
                if edit:
                    try:
                        await message.edit_media(InputMediaPhoto(media=photo, caption=caption, parse_mode="HTML"),
                                                 reply_markup=keyboard)
                        return message
                    except TelegramBadRequest as exc:
                        if "message is not modified" in str(exc).lower():
                            return message
                        if message.photo:
                            raise
                        new = await message.answer_photo(photo, caption=caption, parse_mode="HTML",
                                                         reply_markup=keyboard)
                        await retire(message)
                        return new
                else:
                    return await message.answer_photo(photo, caption=caption,
                                                      parse_mode="HTML", reply_markup=keyboard)
        except Exception:
            logger.warning("Graphic ticket unavailable; using text")
    if edit:
        return await replace_text(message, text, reply_markup=keyboard, disable_web_page_preview=True)
    return await message.answer(text, reply_markup=keyboard, disable_web_page_preview=True)
