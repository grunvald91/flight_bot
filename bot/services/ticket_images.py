"""Lazy shared Chromium renderer with bounded concurrency, memory and recovery."""
import asyncio
import hashlib
import json
import logging
from collections import OrderedDict

logger = logging.getLogger(__name__)


class TicketImages:
    def __init__(self, *, capacity=32, max_bytes=8_000_000, timeout=12):
        self.capacity = capacity
        self.max_bytes = max_bytes
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self._renderer = None
        self._cache = OrderedDict()
        self._bytes = 0

    async def _stop(self):
        renderer, self._renderer = self._renderer, None
        if renderer is not None:
            try:
                await asyncio.wait_for(renderer.close(), 5)
            except Exception:
                logger.warning("Ticket renderer shutdown failed")

    async def close(self):
        async with self._lock:
            await self._stop()
            self._cache.clear()
            self._bytes = 0

    async def render(self, card):
        return await self._render(card, "ticket")

    async def render_html(self, html):
        return await self._render(html, "diagram")

    async def _render(self, card, kind):
        key = kind + ":" + hashlib.sha256(json.dumps(card, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        try:
            async with asyncio.timeout(self.timeout):
                async with self._lock:
                    cached = self._cache.get(key)
                    if cached is not None:
                        self._cache.move_to_end(key)
                        return cached
                    try:
                        if self._renderer is None:
                            from bot.services.ticket_card import CardRenderer
                            self._renderer = CardRenderer()
                            await self._renderer.start()
                        png = await (self._renderer.render(card) if kind == "ticket" else self._renderer.render_html(card))
                    except (Exception, asyncio.CancelledError):
                        await self._stop()
                        raise
                    if not png.startswith(b"\x89PNG\r\n\x1a\n") or len(png)>self.max_bytes:
                        return None
                    if self.capacity > 0:
                        self._cache[key] = png
                        self._bytes += len(png)
                        while len(self._cache)>self.capacity or self._bytes>self.max_bytes:
                            _, old = self._cache.popitem(last=False)
                            self._bytes -= len(old)
                    return png
        except Exception:
            logger.warning("Ticket image unavailable; retaining text result")
            return None


ticket_images = TicketImages()
