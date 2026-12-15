"""Exercise the actual private-review HTML/CSS/JS with synthetic owner API responses."""
import os
import asyncio
import httpx

import pytest

playwright = pytest.importorskip("playwright.sync_api")
from bot import passenger_web as web

HOST = "https://review.example.invalid"
TOKEN = "r" * 32
INVITATION = "i" * 32
PAY_URL = "https://checkout.tutu.ru/synthetic-order"
DOCUMENT = "0000111122"


@pytest.mark.parametrize("rail,width,height", [(True, 360, 800), (False, 1280, 900)])
@pytest.mark.parametrize("final_state", ["paid", "expired", "not_sent", "unknown"])
def test_private_owner_review(monkeypatch, rail, width, height, final_state):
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
    pending = []
    finished = {
        "paid": ("SUCCEEDED", {"pay_url":PAY_URL, "expires_at":"2090-12-04T10:30:00+03:00"}),
        "expired": ("SUCCEEDED", {"expires_at":"2000-12-04T10:30:00+03:00"}),
        "not_sent": ("FAILED_DEFINITE", {}),
        "unknown": ("UNKNOWN", {}),
    }[final_state]
    updated = {**offer, "price_amount":"2372.25"}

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
            elif path == "/api/assistant/owner/redeem":
                assert request.post_data_json == {"invitation": INVITATION}
                route.fulfill(status=401, json={"detail": "Already redeemed"})
            elif path == "/api/assistant/owner/quote":
                assert request.post_data_json == {"quote_id": TOKEN}
                route.fulfill(json={
                    "state": finished[0] if len(confirm) == 2 else "DRAFT",
                    "offer": updated if confirm else offer, "profile_version": 1, "profiles": [traveler],
                    **(finished[1] if len(confirm) == 2 else {}),
                })
            elif path == "/api/assistant/owner/prepare":
                assert request.post_data_json["expected_version"] == 1
                route.fulfill(json={"review": form, "confirmation_token": TOKEN, "offer_summary": updated if confirm else offer})
            elif path == "/api/assistant/owner/confirm":
                pending.append(page.locator("#owner-screen").get_attribute("data-state"))
                confirm.append(request.post_data_json)
                if len(confirm) == 1:
                    route.fulfill(status=409, json={"detail": {"code": "PRICE_CHANGED",
                        "price":{"amount":updated["price_amount"],"currency":"RUB"}}})
                elif final_state in {"paid","expired"}:
                    route.fulfill(json={"ok": True, "state": "ready" if final_state == "paid" else "unavailable",
                                        **finished[1]})
                elif final_state == "not_sent":
                    route.fulfill(status=503, json={"detail":{"code":"BOOKING_NOT_SENT"}})
                else:
                    route.fulfill(status=502, json={"detail":"Unknown provider result"})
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
        page.goto(url + f"&invite={INVITATION}" if rail else url)
        expect = playwright.expect
        expect(page.locator("#owner-trip")).to_contain_text(f'Москва → {offer["to"]}')
        assert page.url == url
        assert page.locator("body").evaluate("(e) => getComputedStyle(e).fontFamily").startswith("system-ui")
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        expect(page.get_by_text("01:45", exact=True)).to_be_visible()
        expect(page.locator(".stop-date").first).to_contain_text("UTC+03")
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

        expect(page.get_by_role("combobox")).not_to_contain_text(traveler["name"])
        expect(page.get_by_role("checkbox")).to_be_disabled()
        page.get_by_role("button", name="Показать данные").click()
        expect(page.locator("#owner-fields")).to_contain_text(DOCUMENT)
        expect(page.locator("#owner-email-notice")).to_be_visible()
        expect(page.locator("#owner-email-notice")).to_contain_text("на указанный email")
        page.get_by_role("checkbox").check()
        page.get_by_role("button", name="Скрыть данные").click()
        expect(page.locator("#owner-fields")).not_to_contain_text(DOCUMENT)
        expect(page.get_by_role("checkbox")).not_to_be_checked()
        expect(page.get_by_role("button", name="Подтвердить и получить ссылку")).to_be_disabled()
        for step in range(2):
            page.get_by_role("button", name="Сверить заново" if step else "Показать данные").click()
            expect(page.locator("#owner-private-title")).to_be_focused()
            expect(page.locator("#owner-fields")).to_contain_text(DOCUMENT)
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            submit = page.get_by_role("button", name="Подтвердить и получить ссылку")
            expect(submit).to_be_disabled()
            page.get_by_role("checkbox").check()
            expect(submit).to_be_enabled()
            submit.click()
            if step == 0:
                expect(page.get_by_role("heading", name="Цена изменилась")).to_be_focused()
                expect(page.get_by_role("status")).to_contain_text("Бронь не отправлена")
                expect(page.locator("#owner-price")).to_contain_text("372,25")
                expect(page.locator("#owner-price-old")).to_contain_text("112,98")
                expect(page.locator("body")).not_to_contain_text(DOCUMENT)
                expect(page.locator("#owner-pay")).to_be_hidden()
        if final_state == "paid":
            expect(page.get_by_role("heading", name="Бронь создана")).to_be_focused()
            expect(page.get_by_role("link", name="Оплатить на Туту")).to_have_attribute("href", PAY_URL)
            expect(page.locator("#owner-payment-expiry")).to_contain_text("10:30")
            expect(page.locator("#owner-email-payment")).to_be_visible()
        else:
            expect(page.get_by_role("heading", name="Оплата недоступна")).to_be_focused()
            expected = {"expired":"Ссылка истекла","not_sent":"Бронь точно не отправлена","unknown":"Итог неизвестен"}
            expect(page.get_by_role("status")).to_contain_text(expected[final_state])
            expect(page.locator("#owner-pay")).to_be_hidden()
            if final_state != "not_sent":
                status_check = page.get_by_role("button", name="Проверить статус")
                status_check.click()
                expect(status_check).to_be_enabled()
                expect(page.get_by_role("status")).to_contain_text(expected[final_state])
                assert len(confirm)==2
        expect(page.locator("body")).not_to_contain_text(DOCUMENT)
        assert page.url == url
        assert pending == ["pending", "pending"]
        assert confirm == [{
            "quote_id": TOKEN, "profile_id": "test-profile", "confirmation_token": TOKEN,
            "confirmed": True, "reviewed_full": True,
        }] * 2

        page.reload()
        assert page.url == url
        if final_state == "paid":
            expect(page.get_by_role("link", name="Оплатить на Туту")).to_have_attribute("href", PAY_URL)
        else:
            expect(page.get_by_role("heading", name="Оплата недоступна")).to_be_visible()
            expect(page.locator("#owner-pay")).to_be_hidden()
        expect(page.locator("body")).not_to_contain_text(DOCUMENT)
        assert len(confirm) == 2
        assert not errors
        browser.close()


def test_public_ticket_preview_on_mobile_without_a_paired_browser(monkeypatch):
    monkeypatch.setattr(web, "_enabled_pairing_bot", lambda: "test_bot")
    async def load_assets():
        paths = ("/assistant/review", "/assets/assistant-owner-review.css", "/assets/assistant-owner-review.js")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url=HOST) as client:
            return {path: await client.get(path) for path in paths}

    assets = asyncio.run(load_assets())
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("REVIEW_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 360, "height": 800}, is_mobile=True, has_touch=True)
        requested = []

        def dispatch(route):
            path = route.request.url.removeprefix(HOST)
            requested.append(path)
            if path in assets:
                r = assets[path]
                route.fulfill(status=r.status_code, headers=dict(r.headers), body=r.text)
            elif path == "/api/assistant/owner/status":
                route.fulfill(json={"connected": False})
            elif path == "/api/assistant/preview":
                assert route.request.post_data_json == {"quote_id": TOKEN}
                route.fulfill(json={"offer": {
                    "transport": "rail", "from": "Брест", "to": "Минск",
                    "train_number": "728Б", "car_number": "1", "seat_number": "18",
                    "price_amount": "1159.13", "price_currency": "RUB",
                    "segments": [{"from": "Брест", "to": "Минск", "flight": "728Б"}],
                }})
            else:
                route.abort()

        page.route("**/*", dispatch)
        url = f"{HOST}/assistant/review#quote={TOKEN}"
        page.goto(url)
        expect = playwright.expect
        expect(page.locator("#owner-trip")).to_contain_text("Брест → Минск")
        expect(page.get_by_text("Место 18", exact=True)).to_be_visible()
        expect(page.get_by_role("link", name="Открыть Туту")).to_have_attribute("href", "https://www.tutu.ru/poezda/")
        expect(page.locator("#owner-passenger")).to_be_hidden()
        expect(page.locator("#owner-send")).to_be_hidden()
        page.reload()
        expect(page.locator("#owner-trip")).to_contain_text("Брест → Минск")
        assert page.url == url
        assert not any(path in requested for path in ("/api/assistant/owner/quote", "/api/assistant/owner/prepare",
                                                       "/api/assistant/owner/confirm"))
        browser.close()
