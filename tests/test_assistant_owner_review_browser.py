"""Exercise the actual private-review HTML/CSS/JS with synthetic owner API responses."""
import os
import asyncio
import httpx

import pytest

playwright = pytest.importorskip("playwright.sync_api")
from bot import passenger_web as web

HOST = "https://review.example.invalid"
TOKEN = "r" * 32
PAY_URL = "https://checkout.tutu.ru/synthetic-order"
DOCUMENT = "0000111122"


@pytest.mark.parametrize("rail,width,height", [(True, 360, 800), (False, 1280, 900)])
def test_private_owner_review(monkeypatch, rail, width, height):
    monkeypatch.setattr(web, "_enabled_pairing_bot", lambda: "test_bot")
    offer = {
        "from": "Москва", "to": "Смоленск" if rail else "Казань",
        "price_amount": "2112.98", "price_currency": "RUB",
        "service_class": "3Б" if rail else "Y",
        "fare_family": "Обычный" if rail else "Стандарт",
    }
    offer["segments"] = [{
        "from": offer["from"], "to": offer["to"], "flight": "143Я" if rail else "SU 123",
        "carrier": "Перевозчик", "departure_at": "2090-12-04T01:45:00+03:00",
        "arrival_at": "2090-12-04T07:23:00+03:00",
    }]
    if rail:
        offer.update(transport="rail", seat_number="14", car_number="7", seat_type="UPPER",
                     bedding_status="available_not_confirmed")
    traveler = {
        "id": "test-profile", "name": "Тестовый пассажир", "document_type": "Паспорт РФ",
        "document": "••••1122", "avia_ready": True, "single_booking_supported": True,
    }
    form = {
        "last_name": "ПАССАЖИР", "first_name": "ТЕСТОВЫЙ", "birthday": "1990-01-01",
        "document_type": "Паспорт РФ", "document_number": DOCUMENT,
    }
    confirm = []
    errors = []

    async def load_assets():
        paths = ("/assistant/review", "/assets/assistant-owner-review.css", "/assets/assistant-owner-review.js")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url=HOST) as client:
            return {path: await client.get(path) for path in paths}

    # Playwright's sync route handler runs inside its event loop. Cache the
    # actual ASGI responses before starting Chromium instead of nesting a loop.
    assets = asyncio.run(load_assets())
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("REVIEW_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=rail, has_touch=rail)
        page.on("pageerror", lambda error: errors.append(str(error)))

        def dispatch(route):
            request = route.request
            assert request.url.startswith(HOST + "/"), "No external requests in review"
            path = request.url.removeprefix(HOST)
            if path == "/api/assistant/owner/status":
                route.fulfill(json={"connected": True})
            elif path == "/api/assistant/owner/quote":
                assert request.post_data_json == {"quote_id": TOKEN}
                route.fulfill(json={
                    "state": "SUCCEEDED" if len(confirm) == 2 else "DRAFT",
                    "offer": offer, "profile_version": 1, "profiles": [traveler],
                    **({"pay_url": PAY_URL} if len(confirm) == 2 else {}),
                })
            elif path == "/api/assistant/owner/prepare":
                assert request.post_data_json["expected_version"] == 1
                route.fulfill(json={"review": form, "confirmation_token": TOKEN, "offer_summary": offer})
            elif path == "/api/assistant/owner/confirm":
                confirm.append(request.post_data_json)
                if len(confirm) == 1:
                    route.fulfill(status=409, json={"detail": {"code": "PRICE_CHANGED"}})
                else:
                    route.fulfill(json={"ok": True, "state": "ready", "pay_url": PAY_URL})
            elif path in {"/assistant/review", "/assets/assistant-owner-review.css",
                           "/assets/assistant-owner-review.js"}:
                response = assets[path]
                assert response.status_code == 200
                assert "no-store" in response.headers["cache-control"]
                route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.text)
            else:
                route.abort()

        page.route("**/*", dispatch)
        url = f"{HOST}/assistant/review#quote={TOKEN}"
        page.goto(url)
        expect = playwright.expect
        expect(page.get_by_role("heading", name=f'Москва → {offer["to"]}')).to_be_visible()
        assert page.url == f"{HOST}/assistant/review"
        assert page.locator("body").evaluate("(e) => getComputedStyle(e).fontFamily").startswith("system-ui")
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        expect(page.get_by_text("01:45", exact=True)).to_be_visible()
        expect(page.get_by_text("4 декабря 2090 · UTC+03:00").first).to_be_visible()
        expect(page.locator("#owner-price")).to_contain_text("112,98")
        expect(page.locator("body")).not_to_contain_text(DOCUMENT)
        expect(page.locator("#owner-pay")).to_be_hidden()
        if rail:
            expect(page.get_by_text("Вагон 7", exact=True)).to_be_visible()
            expect(page.get_by_text("Место 14", exact=True)).to_be_visible()
            expect(page.locator("#owner-bedding")).to_contain_text("не подтверждено")
        else:
            expect(page.get_by_text("Класс Y", exact=True)).to_be_visible()
            expect(page.locator("#owner-bedding")).to_be_hidden()

        for step in range(2):
            page.get_by_role("button", name="Показать данные").click()
            expect(page.locator("#owner-private-title")).to_be_focused()
            expect(page.locator("#owner-fields")).to_contain_text(DOCUMENT)
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            submit = page.get_by_role("button", name="Подтвердить и получить ссылку")
            expect(submit).to_be_disabled()
            page.get_by_role("checkbox").check()
            expect(submit).to_be_enabled()
            submit.click()
            if step == 0:
                expect(page.get_by_role("status")).to_contain_text("Цена изменилась")
                expect(page.locator("body")).not_to_contain_text(DOCUMENT)
                expect(page.locator("#owner-pay")).to_be_hidden()
        expect(page.get_by_role("heading", name="Бронь готова к оплате")).to_be_focused()
        expect(page.get_by_role("link", name="Оплатить на Туту")).to_have_attribute("href", PAY_URL)
        expect(page.locator("body")).not_to_contain_text(DOCUMENT)
        assert page.url == f"{HOST}/assistant/review"
        assert confirm == [{
            "quote_id": TOKEN, "profile_id": "test-profile", "confirmation_token": TOKEN,
            "confirmed": True, "reviewed_full": True,
        }] * 2

        page.goto(url)
        expect(page.get_by_role("link", name="Оплатить на Туту")).to_have_attribute("href", PAY_URL)
        expect(page.locator("body")).not_to_contain_text(DOCUMENT)
        assert not errors
        browser.close()
