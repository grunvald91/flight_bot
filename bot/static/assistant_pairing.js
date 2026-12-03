"use strict";
const statusNode = document.getElementById("status");
const searchSection = document.getElementById("flight-search");
const pair = document.getElementById("pair");
const telegram = document.getElementById("telegram");
async function refresh() {
    try {
        const res = await fetch("/api/assistant/status", {cache: "no-store"});
        if (!res.ok) throw new Error();
        const {connected} = await res.json();
        searchSection.hidden = !connected;
        if (connected) {
            statusNode.textContent = "Подключено.";
            telegram.hidden = true;
            pair.disabled = true;
        } else if (telegram.hidden) {
            statusNode.textContent = "Браузер пока не подключён.";
            pair.disabled = false;
        }
    } catch {
        statusNode.textContent = "Не удалось проверить подключение.";
        pair.disabled = true;
    }
}
pair.addEventListener("click", async () => {
    pair.disabled = true;
    telegram.hidden = true;
    try {
        const res = await fetch("/api/assistant/pair", {
            method: "POST", headers: {"Content-Type": "application/json"}, body: "{}",
        });
        if (!res.ok) throw new Error();
        const data = await res.json();
        const url = new URL(data.telegram_url);
        if (url.origin !== "https://t.me" || !/^\d{6}$/.test(data.code)) throw new Error();
        telegram.href = url.href;
        telegram.hidden = false;
        statusNode.textContent = "Код для сверки в Telegram: " + data.code;
    } catch {
        statusNode.textContent = "Не удалось начать подключение. Проверьте подключение и повторите.";
    } finally {
        pair.disabled = false;
    }
});
document.getElementById("check").addEventListener("click", refresh);
refresh();

const flightForm = document.getElementById("flight-form");
const flightStatus = document.getElementById("flight-status");
const flightQuotes = document.getElementById("flight-quotes");
const flightButton = document.getElementById("search-flights");
const ticketMode = document.getElementById("ticket-mode");
const railSeat = document.getElementById("rail-seat");
ticketMode.addEventListener("change", () => {
    railSeat.hidden = ticketMode.value !== "rail";
    railSeat.disabled = railSeat.hidden;
});
flightForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    flightButton.disabled = true;
    flightQuotes.replaceChildren();
    flightStatus.textContent = "Ищу рейсы на Туту…";
    try {
        const input = Object.fromEntries(new FormData(flightForm));
        const mode = input.mode;
        delete input.mode;
        const endpoint = mode === "rail" ? "/api/assistant/rail-search" : "/api/assistant/flight-search";
        const res = await fetch(endpoint, {
            method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(input),
        });
        if (res.status === 401) {
            flightStatus.textContent = "Доступ истёк. Подключите браузер заново.";
            await refresh();
            return;
        }
        if (!res.ok) {
            flightStatus.textContent = res.status === 422 ? "Проверьте маршрут и параметры." :
                res.status === 409 ? "Не удалось подтвердить, что выбранное место свободно." : res.status === 429 ? "Слишком много запросов. Подождите минуту." : "Поиск сейчас недоступен.";
            return;
        }
        const {quotes} = await res.json();
        flightStatus.textContent = quotes.length ? "Цены на момент поиска; предложения действуют недолго." :
            "В этой выдаче нет рейсов, доступных для оформления через помощника.";
        for (const q of quotes) {
            const row = document.createElement("li");
            row.dataset.quoteId = q.quote_id;
            row.textContent = q.from + " → " + q.to + ", " + q.departure_at +
                ", " + q.segments.map((seg) => seg.flight).join(" / ") +
                ", " + q.price_amount + " " + q.price_currency;
            if (q.transport === "rail") {
                row.textContent += "; вагон " + q.car_number + ", место " + q.seat_number + ". " + q.price_note;
            }
            const select = document.createElement("button");
            select.type = "button";
            select.textContent = "Подготовить подтверждение";
            select.addEventListener("click", () => prepareReview(q.quote_id, row, select));
            row.append(" ", select);
            flightQuotes.append(row);
        }
    } catch {
        flightStatus.textContent = "Не удалось получить предложения.";
    } finally {
        flightButton.disabled = false;
    }
});

async function quoteRequest(path, quoteId) {
    const res = await fetch(path, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({quote_id: quoteId}),
    });
    if (!res.ok) throw new Error();
    return res.json();
}
async function prepareReview(quoteId, row, button) {
    button.disabled = true;
    try {
        const data = await quoteRequest("/api/assistant/select", quoteId);
        const link = document.createElement("a");
        link.href = data.review_url;
        link.textContent = "Личная ссылка на сверку";
        link.rel = "noopener noreferrer";
        const check = document.createElement("button");
        check.type = "button";
        check.textContent = "Проверить оплату";
        const output = document.createElement("span");
        output.setAttribute("role", "status");
        check.addEventListener("click", async () => {
            check.disabled = true;
            output.replaceChildren();
            try {
                const state = await quoteRequest("/api/assistant/receipt", quoteId);
                if (state.state === "ready") {
                    const pay = document.createElement("a");
                    pay.href = state.pay_url;
                    pay.textContent = "Оплатить на Туту";
                    pay.rel = "noopener noreferrer";
                    output.append(pay);
                } else {
                    output.textContent = {unknown: "Итог не подтверждён. Не бронируйте повторно.",
                        failed: "Бронь не отправлена.", waiting: "Ожидается личное подтверждение."}[state.state];
                }
            } catch {
                output.textContent = "Не удалось получить статус.";
            } finally {
                check.disabled = false;
            }
        });
        row.append(" ", link, " ", check, " ", output);
    } catch {
        flightStatus.textContent = "Не удалось подготовить сверку. Проверьте подключение и актуальность рейса.";
        button.disabled = false;
    }
}
