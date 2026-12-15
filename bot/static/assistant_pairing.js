"use strict";
const statusNode = document.getElementById("status");
const searchSection = document.getElementById("flight-search");
const pair = document.getElementById("pair");
const telegram = document.getElementById("telegram");
const reconnect = document.getElementById("reconnect");
const checkConnection = document.getElementById("check");
let checkingConnection = false;
async function refresh() {
    if (checkingConnection) return;
    checkingConnection = checkConnection.disabled = true;
    statusNode.textContent = "Проверяю подключение…";
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 9000);
    try {
        const res = await fetch("/api/assistant/status", {cache: "no-store", signal: controller.signal});
        if (!res.ok) throw new Error();
        const {connected} = await res.json();
        if (typeof connected !== "boolean") throw new Error();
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
        searchSection.hidden = true;
        reconnect.hidden = true;
        statusNode.textContent = "Проверка подключения не ответила. Нажмите «Проверить подключение».";
        pair.disabled = true;
    } finally {
        clearTimeout(timeout);
        checkingConnection = checkConnection.disabled = false;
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
checkConnection.addEventListener("click", refresh);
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
            select.addEventListener("click", () => prepareReview(q.quote_id, row, select, q.transport === "rail"));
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
async function prepareReview(quoteId, row, button, rail) {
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
        if (data.chat_order) addChatOrder(row, monitor, rail);
        startReceiptWatch(monitor);
    } catch {
        flightStatus.textContent = "Не удалось подготовить сверку. Проверьте подключение и актуальность рейса.";
        button.disabled = false;
    }
}

function addChatOrder(row, monitor, rail) {
    const quoteId = monitor.quoteId;
    const panel = document.createElement("section");
    const open = document.createElement("button");
    open.type = "button";
    open.textContent = "Подготовить заказ для чата";
    const note = document.createElement("p");
    note.setAttribute("role", "status");
    panel.append(open, note);
    row.append(panel);
    if (!rail) {
        const manual = document.createElement("button");
        manual.type = "button";
        manual.textContent = "Белорусский паспорт: ссылка на этот рейс";
        const manualResult = document.createElement("p");
        manualResult.setAttribute("role", "status");
        const outside = document.createElement("section");
        outside.append(manual, manualResult);
        row.append(outside);
        manual.addEventListener("click", async () => {
            manual.disabled = true;
            manualResult.textContent = "Проверяю выбранный рейс…";
            try {
                const result = await request("manual-avia", {});
                const url = new URL(result.checkout_url);
                if (url.protocol !== "https:" || url.hostname !== "mtp-deeplink.tutu.ru" || (url.port && url.port !== "443") || url.hash
                    || url.pathname.replace(/\/+$/, "") !== "/api/v1/deeplink/explicit/avia") {
                    throw new Error("Не удалось проверить ссылку Туту.");
                }
                const link = document.createElement("a");
                link.href = url.href;
                link.rel = "noopener noreferrer";
                link.textContent = "Открыть выбранный рейс на Туту";
                manualResult.replaceChildren(link, " · На Туту выберите «Нероссийский документ». Паспорт не передан, бронь не создана.");
            } catch (error) {
                manualResult.textContent = error.message;
            } finally {
                manual.disabled = false;
            }
        });
    }
    async function request(step, data) {
        const res = await fetch("/api/assistant/order/" + step, {
            method: "POST", cache: "no-store", headers: {"Content-Type": "application/json"},
            body: JSON.stringify({quote_id: quoteId, ...data}),
        });
        const result = await res.json();
        if (!res.ok) {
            const error = new Error(typeof result.detail === "string" ? result.detail : result.detail?.message || "Не удалось выполнить запрос.");
            error.status = res.status;
            error.code = result.detail?.code;
            throw error;
        }
        return result;
    }

    open.addEventListener("click", async () => {
        open.disabled = true;
        panel.replaceChildren(open, note);
        note.textContent = "Проверяю сохранённые документы…";
        try {
            const saved = await request("documents", {});
            if (!saved.profiles.length) {
                note.textContent = "Нет подходящего сохранённого документа. Можно оформить напрямую на Туту.";
                open.disabled = false;
                return;
            }
            const picker = document.createElement("select");
            picker.setAttribute("aria-label", "Документ для заказа");
            const empty = document.createElement("option");
            empty.textContent = "Выберите документ";
            empty.value = "";
            picker.append(empty);
            for (const profile of saved.profiles) {
                const option = document.createElement("option");
                option.textContent = [profile.name, profile.document_type, profile.document].join(" · ");
                option.value = profile.id;
                picker.append(option);
            }
            const prepare = document.createElement("button");
            prepare.type = "button";
            prepare.textContent = "Сверить цену и паспорт";
            prepare.disabled = true;
            picker.addEventListener("change", () => { prepare.disabled = !picker.value; });
            note.textContent = "";
            panel.append(picker, prepare);
            prepare.addEventListener("click", async () => {
                const profileId = picker.value;
                if (!profileId) return;
                picker.disabled = prepare.disabled = true;
                note.textContent = "Сверяю актуальные условия…";
                try {
                    const order = await request("prepare", {profile_id: profileId, expected_version: saved.profile_version});
                    const offer = order.offer_summary;
                    const person = order.profile_masked;
                    const summary = document.createElement("p");
                    summary.textContent = [offer.from + " → " + offer.to, offer.departure_at,
                        (offer.segments || []).map(x => x.flight).join(" / "),
                        offer.car_number ? "вагон " + offer.car_number : "",
                        offer.seat_number ? "место " + offer.seat_number : "",
                        offer.price_amount + " " + offer.price_currency, person.name,
                        person.document_type + " " + person.document, person.email].filter(Boolean).join(" · ");
                    note.textContent = "Брони пока нет. Сначала покажите эти условия в чате и получите явное подтверждение заказа.";
                    const tag = document.createElement("label");
                    const approved = document.createElement("input");
                    approved.type = "checkbox";
                    tag.append(approved, " Пользователь подтвердил этот заказ в чате");
                    const submit = document.createElement("button");
                    submit.type = "button";
                    submit.textContent = "Создать бронь без оплаты";
                    submit.disabled = true;
                    approved.addEventListener("change", () => { submit.disabled = !approved.checked; });
                    panel.replaceChildren(open, note, summary, tag, submit);
                    submit.addEventListener("click", async () => {
                        if (!approved.checked || submit.disabled) return;
                        submit.disabled = approved.disabled = true;
                        note.textContent = "Отправляю бронь…";
                        try {
                            const result = await request("confirm", {
                                confirmed: true, profile_id: profileId, confirmation_token: order.confirmation_token,
                            });
                            note.textContent = result.state === "ready" ? "Бронь создана, не оплачена." :
                                "Не удалось получить ссылку. Проверьте статус, не создавайте дубль.";
                        } catch (error) {
                            if (error.code === "PRICE_CHANGED") {
                                note.textContent = "Цена изменилась. Сверьте заново и получите новое подтверждение.";
                                open.disabled = false;
                            } else {
                                note.textContent = error.message + " Не отправляйте заказ повторно без проверки статуса.";
                            }
                        } finally {
                            startReceiptWatch(monitor);
                        }
                    });
                } catch (error) {
                    note.textContent = error.message;
                    open.disabled = false;
                }
            });
        } catch (error) {
            note.textContent = error.message;
            open.disabled = false;
        }
    });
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
