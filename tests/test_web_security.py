"""Boundary checks that do not require a live database or passenger credentials."""
import asyncio
import os

import httpx


os.environ.setdefault("BOT_TOKEN", "123456:test-token")
from bot.passenger_web import EXPECTED_ORIGIN, app


def test_streamed_oversize_profile_request_is_rejected_without_content_length():
    async def check():
        async def stream():
            yield b"x" * 9000

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=EXPECTED_ORIGIN) as client:
            response = await client.post(
                "/api/profile", content=stream(),
                headers={"Origin": EXPECTED_ORIGIN, "Content-Type": "application/json"},
            )
        assert response.status_code == 413

    asyncio.run(check())


def test_small_streamed_json_reaches_validation_without_leaking_input():
    async def check():
        async def stream():
            yield b'{"document_number":"SYNTHETICDOC"}'

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=EXPECTED_ORIGIN) as client:
            response = await client.post(
                "/api/profile", content=stream(),
                headers={"Origin": EXPECTED_ORIGIN, "Content-Type": "application/json"},
            )
        assert response.status_code == 422
        assert "SYNTHETICDOC" not in response.text

    asyncio.run(check())


def test_public_privacy_notice_is_readable_without_profile_session():
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=EXPECTED_ORIGIN) as client:
            response = await client.get("/privacy")
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/html")
            assert "no-store" in response.headers["cache-control"]
            assert "Политика обработки персональных данных" in response.text
            assert "mailto:Grunvaldlab@gmail.com" in response.text
            assert 'href="/assets/passenger-privacy.css"' in response.text
            assert "<script" not in response.text
            assert "set-cookie" not in response.headers
            css = await client.get("/assets/passenger-privacy.css")
            assert css.status_code == 200
            assert css.headers["content-type"].startswith("text/css")
            profile = await client.get("/")
            assert 'href="/privacy"' in profile.text

    asyncio.run(check())
