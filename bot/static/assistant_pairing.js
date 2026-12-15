"use strict";
const statusNode = document.getElementById("status");
const searchSection = document.getElementById("flight-search");
const pair = document.getElementById("pair");
const telegram = document.getElementById("telegram");
const reconnect = document.getElementById("reconnect");
async function refresh() {
    try {
        const res = await fetch("/api/assistant/status", {cache: "no-store"});
        if (!res.ok) throw new Error();
        const {connected} = await res.json();
        searchSection.hidden = !connected;
        reconnect.hidden = !connected;
        if (connected) {
            statusNode.textContent = "Подключено.";
            telegram.hidden = true;
            pair.disabled = true;
        } else if (telegram.hidden) {
            statusNode.textContent = "Браузер пока не подключён.";
            pair.disabled = false;
        }
    } catch {
        reconnect.hidden = true;
        statusNode.textContent = "Не удалось проверить подключение.";
        pair.disabled = true;
    }
}
async function startPairing(renew) {
    pair.disabled = reconnect.disabled = true;
    telegram.hidden = true;
    try {
        const res = await fetch(renew ? "/api/assistant/pair?reconnect=true" : "/api/assistant/pair", {
            method: "POST", headers: {"Content-Type": "application/json"}, body: "{}",
        });
        if (!res.ok) throw new Error();
        const data = await res.json();
        const url = new URL(data.telegram_url);
        if (url.origin !== "https://t.me" || !/^\d{6}$/.test(data.code)) throw new Error();
        reconnect.hidden = true;
        searchSection.hidden = true;
        telegram.href = url.href;
        telegram.hidden = false;
        statusNode.textContent = "Код для сверки в Telegram: " + data.code;
    } catch {
        statusNode.textContent = "Не удалось начать подключение. Проверьте подключение и повторите.";
    } finally {
        pair.disabled = reconnect.disabled = false;
    }
}
pair.addEventListener("click", () => startPairing(false));
reconnect.addEventListener("click", () => startPairing(true));
document.getElementById("check").addEventListener("click", refresh);
refresh();

const flightForm = document.getElementById("flight-form");
const flightStatus = document.getElementById("flight-status");
const flightQuotes = document.getElementById("flight-quotes");
const flightButton = document.getElementById("search-flights");
const ticketMode = document.getElementById("ticket-mode");
const railSeat = document.getElementById("rail-seat");
const RECEIPT_INTERVAL_MS = 5000;
const RECEIPT_WATCH_MS = 10 * 60 * 1000;
let receiptWatch;

function stopReceiptWatch() {
    if (!receiptWatch) return;
    clearTimeout(receiptWatch.timer);
    receiptWatch.controller?.abort();
    receiptWatch.check.disabled = false;
    receiptWatch = undefined;
}
ticketMode.addEventListener("change", () => {
    railSeat.hidden = ticketMode.value !== "rail";
    railSeat.disabled = railSeat.hidden;
});
flightForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    flightButton.disabled = true;
    stopReceiptWatch();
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
        check.textContent = "Обновить статус";
        const output = document.createElement("span");
        output.setAttribute("role", "status");
        output.textContent = "Ожидается личное подтверждение.";
        const monitor = {quoteId, row, check, output};
        check.addEventListener("click", () => startReceiptWatch(monitor));
        row.append(" ", link, " ", check, " ", output);
        startReceiptWatch(monitor);
    } catch {
        flightStatus.textContent = "Не удалось подготовить сверку. Проверьте подключение и актуальность рейса.";
        button.disabled = false;
    }
}


function startReceiptWatch(monitor) {
    if (receiptWatch && receiptWatch !== monitor) stopReceiptWatch();
    if (monitor.controller || !monitor.row.isConnected) return;
    receiptWatch = monitor;
    clearTimeout(monitor.timer);
    monitor.deadline = Date.now() + RECEIPT_WATCH_MS;
    void readReceipt(monitor);
}

async function readReceipt(monitor) {
    if (receiptWatch !== monitor || !monitor.row.isConnected) return;
    if (Date.now() >= monitor.deadline) {
        monitor.output.textContent = "Автопроверка завершена. Статус можно обновить вручную.";
        stopReceiptWatch();
        return;
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    monitor.controller = controller;
    monitor.check.disabled = true;
    let delay = RECEIPT_INTERVAL_MS;
    let terminal = false;
    try {
        const res = await fetch("/api/assistant/receipt", {
            method: "POST", cache: "no-store", headers: {"Content-Type": "application/json"},
            body: JSON.stringify({quote_id: monitor.quoteId}), signal: controller.signal,
        });
        if (receiptWatch !== monitor || !monitor.row.isConnected) return;
        if (res.status === 401 || res.status === 404) {
            terminal = true;
            monitor.output.textContent = res.status === 401 ? "Доступ истёк. Подключите браузер заново." :
                "Предложение истекло или недоступно.";
            return;
        }
        if (res.status === 429) {
            delay = 60000;
            return;
        }
        if (!res.ok) throw new Error();
        const state = await res.json();
        if (receiptWatch !== monitor || !monitor.row.isConnected) return;
        if (state.state === "ready") {
            terminal = true;
            const url = new URL(state.pay_url);
            if (url.protocol !== "https:" || url.username || url.password) throw new Error();
            const pay = document.createElement("a");
            pay.href = url.href;
            pay.textContent = "Оплатить на Туту";
            pay.rel = "noopener noreferrer";
            monitor.output.replaceChildren(pay);
        } else if (state.state === "unknown" || state.state === "failed" || state.state === "expired") {
            terminal = true;
            monitor.output.textContent = state.state === "unknown" ?
                 "Итог не подтверждён. Не бронируйте повторно." :
                state.state === "expired" ? "Срок ссылки на оплату истёк." : "Бронь не отправлена.";
        } else if (state.state === "waiting") {
            const waiting = "Ожидается личное подтверждение.";
            if (monitor.output.textContent !== waiting) monitor.output.textContent = waiting;
        } else {
            throw new Error();
        }
    } catch {
        if (receiptWatch !== monitor) return;
        delay = 15000;
        monitor.output.textContent = "Не удалось получить статус.";
    } finally {
        clearTimeout(timeout);
        monitor.controller = undefined;
        if (receiptWatch === monitor) {
            if (terminal) {
                stopReceiptWatch();
                monitor.check.hidden = true;
            } else {
                monitor.check.disabled = false;
                monitor.timer = setTimeout(() => void readReceipt(monitor), delay);
            }
        }
    }
}
