"use strict";

const byId = (id) => document.getElementById(id);
const ui = Object.fromEntries([...document.querySelectorAll("[id]")].map((e) => [e.id, e]));
const screen = byId("owner-screen");
const title = byId("owner-title");
const statusPanel = byId("owner-status");
const quotePanel = byId("owner-quote");
const documentPicker = byId("owner-document");
const prepare = byId("owner-prepare");
const send = byId("owner-send");
const check = byId("owner-confirmed");
const fields = byId("owner-fields");
const revealed = byId("owner-private");
const pay = byId("owner-pay");
const statusCheck = byId("owner-check-status");
const recheck = byId("owner-recheck");
const shipHosts = new Set(["tutu.ru", "www.tutu.ru", "avia.tutu.ru", "checkout.tutu.ru", "secure.tutu.ru"]);
const TITLES = {
    loading: "Проверьте поездку", preview: "Проверьте поездку", offer: "Проверьте поездку", review: "Проверьте данные",
    pending: "Создаём бронь", changed: "Цена изменилась", paid: "Бронь создана",
    unavailable: "Оплата недоступна",
};
let quote, generation = 0, offer, version, selected, confirmation, paymentExpiry, expiryTimer;
let busy = false;
let unavailableReason = "";

function state(name, focus = false) {
    screen.dataset.state = name;
    title.textContent = TITLES[name];
    const full = name === "offer" || name === "preview";
    const checking = name === "offer" || name === "review";
    ui["owner-trip-card"].hidden = !full;
    ui["owner-price-card"].hidden = !full && name !== "changed";
    ui["owner-summary"].hidden = !offer || full;
    ui["owner-passenger"].hidden = !checking;
    ui["owner-bedding-card"].hidden = !full || offer?.transport !== "rail";
    ui["owner-actions"].hidden = !checking && name !== "pending";
    ui["owner-ready"].hidden = name !== "paid";
    ui["public-actions"].hidden = name !== "preview";
    statusCheck.hidden = name !== "unavailable" || unavailableReason === "not_sent";
    recheck.hidden = name !== "changed";
    check.disabled = name !== "review" || busy;
    send.disabled = !confirmation || !check.checked || busy || name !== "review";
    send.textContent = name === "pending" ? "Отправляем…" : "Подтвердить и получить ссылку";
    send.setAttribute("aria-busy", String(name === "pending"));
    if (focus) title.focus();
}

function notice(head, message, tone = "info", focus = false) {
    statusPanel.hidden = !head;
    statusPanel.dataset.tone = tone;
    statusPanel.querySelector(".icon").textContent = {info:"i",warn:"!",error:"?",success:"✓",pending:""}[tone];
    byId("owner-status-title").textContent = head || "";
    byId("owner-status-message").textContent = message || "";
    if (focus && head) statusPanel.focus();
}

function el(tag, cls, value) {
    const element = document.createElement(tag);
    if (cls) element.className = cls;
    if (value) element.textContent = value;
    return element;
}

function money(amount, currency) {
    if (typeof amount !== "number" && (typeof amount !== "string" || !amount.trim())) return "";
    const value = Number(amount);
    if (!Number.isFinite(value)) return "";
    try {
        return new Intl.NumberFormat("ru-RU", {
            style:"currency", currency, maximumFractionDigits:2, minimumFractionDigits:0,
        }).format(value);
    } catch { return [amount, currency].filter(Boolean).join(" "); }
}

function timeParts(iso) {
    const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(Z|[+-]\d{2}:\d{2})?$/.exec(iso || "");
    if (!match) return {clock:"", date:"", zone:""};
    const d = new Date(Date.UTC(+match[1], +match[2]-1, +match[3]));
    const date = new Intl.DateTimeFormat("ru-RU", {weekday:"short", month:"short", day:"numeric", timeZone:"UTC"}).format(d);
    const zone = match[5] ? (match[5] === "Z" ? "UTC" : "UTC" + match[5].replace(":00", "")) : "";
    return {clock:match[4], date, zone};
}

function stop(place, iso) {
    const row = el("div", "stop");
    const {clock, date, zone} = timeParts(iso);
    if (clock) {
        const t = el("time", "", clock);
        t.dateTime = iso;
        row.append(t, el("p", "stop-date", [date, zone].filter(Boolean).join(" · ")));
    }
    row.append(el("p", "stop-destination", place));
    return row;
}

const seats = new Map([
    ["TOP", "Верхнее"], ["UPPER", "Верхнее"], ["BOTTOM", "Нижнее"], ["LOWER", "Нижнее"],
    ["SIDE_TOP", "Боковое верхнее"], ["SIDE_UPPER", "Боковое верхнее"],
    ["SIDE_BOTTOM", "Боковое нижнее"], ["SIDE_LOWER", "Боковое нижнее"],
]);

function renderOffer(data, old = "") {
    offer = data;
    const rail = data.transport === "rail";
    const segments = data.segments || [];
    const trip = [data.from, data.to].filter(Boolean).join(" → ");
    const flight = rail ? data.train_number || segments[0]?.flight : segments.map((item) => item.flight).filter(Boolean).join(" · ");
    const total = money(data.price_amount, data.price_currency);
    ui["owner-trip"].textContent = [rail && flight ? "Поезд " + flight : flight, trip].filter(Boolean).join(" · ");
    ui["summary-trip"].textContent = [flight, trip].filter(Boolean).join(" · ");
    const start = timeParts(segments[0]?.departure_at || data.departure_at);
    ui["summary-time"].textContent = [
        [start.date, start.clock].filter(Boolean).join(", "),
        rail && data.car_number ? "вагон " + data.car_number : "",
        rail && data.seat_number ? "место " + data.seat_number : "",
    ].filter(Boolean).join(" · ");
    ui["summary-price"].textContent = total;
    ui["owner-price"].textContent = total;
    ui["owner-price-label"].textContent = rail ? "Цена места по схеме" : "Цена билета";
    ui["owner-price-note"].textContent = rail ? "Итоговую сумму покажет Туту" : "Цена будет проверена перед бронированием";
    ui["owner-price-old"].hidden = !old || old === total;
    ui["owner-price-old"].textContent = old && old !== total ? old : "";
    ui["owner-legs"].replaceChildren(...segments.map((seg) => {
        const li = el("li", "leg");
        const arrow = el("span", "leg-arrow", "→");
        arrow.setAttribute("aria-hidden", "true");
        if (segments.length > 1 && seg.flight) li.append(el("span", "leg-label", seg.flight));
        li.append(stop(seg.from, seg.departure_at), arrow, stop(seg.to, seg.arrival_at));
        return li;
    }));
    const labels = rail
        ? [data.car_number && "Вагон " + data.car_number, data.seat_number && "Место " + data.seat_number,
            seats.get(data.seat_type), data.service_class && "Класс " + data.service_class]
        : [data.service_class && "Класс " + data.service_class, data.fare_family];
    ui["owner-facts"].replaceChildren(...labels.filter(Boolean).map((label) => el("li", "", label)));
    ui["owner-bedding"].textContent = data.bedding_status === "available_not_confirmed"
        ? "В вагоне есть. Входит ли оно в тариф, не подтверждено."
        : "В заказе бельё не подтверждено. Отдельно здесь не добавляется.";
}

function clearPrivate() {
    confirmation = null;
    fields.replaceChildren();
    revealed.hidden = true;
    check.checked = false;
    check.disabled = true;
    send.disabled = true;
    prepare.textContent = "Показать данные";
    prepare.setAttribute("aria-expanded", "false");
    ui["owner-masked-note"].hidden = false;
}

function dropPayment() {
    clearTimeout(expiryTimer);
    paymentExpiry = null;
    pay.removeAttribute("href");
    ui["owner-payment-expiry"].textContent = "";
}

function unavailable(reason, focus = false) {
    unavailableReason = reason;
    dropPayment();
    clearPrivate();
    state("unavailable", focus);
    if (reason === "expired") {
        notice("Ссылка истекла", "Срок оплаты вышел. Проверьте статус брони.", "warn");
    } else if (reason === "not_sent") {
        notice("Бронь точно не отправлена", "Деньги не списаны. Вернитесь к поиску и откройте новое предложение для сверки.");
    } else {
        notice("Итог неизвестен", "Не повторяйте бронирование без проверки статуса.", "error");
    }
}

function absoluteExpiry(result) {
    const raw = result.expires_at;
    return typeof raw === "string" && /(?:Z|[+-]\d{2}:\d{2})$/i.test(raw) ? Date.parse(raw) : NaN;
}

function showPayment(result, focus = false) {
    dropPayment();
    clearPrivate();
    const expiry = absoluteExpiry(result);
    if (Number.isFinite(expiry) && expiry <= Date.now()) {
        unavailable("expired", focus);
        return;
    }
    try {
        const url = new URL(result.pay_url);
        if (url.protocol !== "https:" || !shipHosts.has(url.hostname) || url.port || url.username || url.password) throw new Error();
        pay.href = url.href;
    } catch {
        unavailable("unknown", focus);
        return;
    }
    state("paid", focus);
    notice("Осталось оплатить", "Полные данные скрыты. Деньги автоматически не списываются.", "success");
    const {clock, date, zone} = timeParts(result.expires_at);
    ui["owner-payment-expiry"].textContent = clock && Number.isFinite(expiry)
        ? "Ссылка действует до " + [date, clock, zone].filter(Boolean).join(" · ") +
          ". Повторное открытие личной ссылки не создаёт новую бронь."
        : "Повторное открытие личной ссылки не создаёт новую бронь.";
    if (Number.isFinite(expiry)) {
        paymentExpiry = expiry;
        const timer = Math.min(2147483647, expiry - Date.now());
        if (timer > 0) expiryTimer = setTimeout(() => {
            if (paymentExpiry && paymentExpiry <= Date.now()) unavailable("expired");
        }, timer);
    }
}

async function post(kind, body) {
    return fetch("/api/assistant/owner/" + kind, {
        method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body), cache:"no-store",
    });
}

async function showPublicPreview(epoch) {
    const res = await fetch("/api/assistant/preview", {
        method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({quote_id:quote}), cache:"no-store",
    });
    if (epoch !== generation) return;
    if (!res.ok) {
        quotePanel.hidden = true;
        if (res.status === 404) notice("Предложение недоступно", "Ссылка действует 8 минут. Попросите помощника обновить билет.", "warn");
        else notice("Не удалось загрузить билет", "Попробуйте обновить страницу.", "warn");
        return;
    }
    const result = await res.json();
    if (epoch !== generation) return;
    renderOffer(result.offer);
    clearPrivate();
    quotePanel.hidden = false;
    ui["public-tutu"].href = offer.transport === "rail" ? "https://www.tutu.ru/poezda/" : "https://avia.tutu.ru/";
    state("preview");
    notice();
}

async function refreshQuote(epoch, statusOnly = false) {
    const res = await post("quote", {quote_id:quote});
    if (epoch !== generation) return;
    if (!res.ok) {
        if (statusOnly) {
            notice("Статус недоступен", "Проверьте письмо от Туту или обратитесь в поддержку. Повторно не бронируйте.", "error", true);
        } else {
            await showPublicPreview(epoch);
        }
        return;
    }
    const result = await res.json();
    if (epoch !== generation) return;
    if (result.offer) renderOffer(result.offer);
    quotePanel.hidden = !offer;
    if (result.state === "SUCCEEDED") {
        showPayment(result, statusOnly);
        return;
    }
    if (result.state === "FAILED_DEFINITE") {
        unavailable("not_sent", statusOnly);
        return;
    }
    if (statusOnly || !["DRAFT","READY"].includes(result.state)) {
        unavailable("unknown", statusOnly);
        return;
    }
    version = result.profile_version;
    const rail = offer?.transport === "rail";
    documentPicker.replaceChildren(...(result.profiles || [])
        .filter((p) => p.single_booking_supported && (rail || p.avia_ready))
        .map((p) => {
            const option = el("option", "", [p.document_type, p.document].filter(Boolean).join(" · "));
            option.value = p.id;
            return option;
        }));
    prepare.disabled = documentPicker.disabled = !documentPicker.options.length;
    state("offer");
    if (prepare.disabled) notice("Нет подходящего документа", "Добавьте документ в защищённой форме пассажира.", "warn");
    else notice();
}

const ticketToken = (value) => /^[A-Za-z0-9_-]{32}$/.test(value || "");
const pendingReviewKey = "aticket.pending-owner-quote";

function reviewLink() {
    const params = new URLSearchParams(location.hash.slice(1));
    const invite = params.get("invite");
    const direct = params.get("quote");
    let pending = null;
    // Recover the ticket only during a connection return in this tab, not on a
    // generic visit. This ID locates an offer; it does not authorize checkout.
    if (!ticketToken(direct) && ticketToken(invite)) {
        try { pending = sessionStorage.getItem(pendingReviewKey); } catch {}
    }
    const selected = ticketToken(direct) ? direct : ticketToken(pending) ? pending : null;
    // Never leave a redeemable invitation in history. Keep the non-authorizing
    // ticket fragment so a reload or retry still opens the same offer.
    history.replaceState(null, "", location.pathname + (selected ? "#quote=" + selected : ""));
    return {invite: ticketToken(invite) ? invite : null, selected};
}

function rememberPendingReview(value) {
    try {
        if (value) sessionStorage.setItem(pendingReviewKey, value);
        else sessionStorage.removeItem(pendingReviewKey);
    } catch {}
}

async function start() {
    const epoch = ++generation;
    const {invite, selected: requestedQuote} = reviewLink();
    quote = requestedQuote;
    if (quote) rememberPendingReview(quote);
    offer = null;
    busy = false;
    clearPrivate();
    dropPayment();
    documentPicker.replaceChildren();
    quotePanel.hidden = true;
    state("loading");
    notice("Проверяем подключение", "", "pending");
    try {
        const redeemed = invite ? await post("redeem", {invitation:invite}) : null;
        if (epoch !== generation) return;
        const res = await fetch("/api/assistant/owner/status", {cache:"no-store"});
        const connected = res.ok && (await res.json()).connected;
        if (epoch !== generation) return;
        if (!connected) {
            if (quote) {
                await showPublicPreview(epoch);
            } else if (redeemed && !redeemed.ok) {
                notice("Не удалось подключиться", "Ссылка для подключения могла истечь. Сама ссылка на билет не изменилась.", "warn");
            } else {
                notice("Этот браузер не подключён", "Откройте ссылку на билет в том браузере, где подключали личный доступ.", "warn");
            }
        } else if (quote) {
            rememberPendingReview(null);
            await refreshQuote(epoch);
        } else {
            rememberPendingReview(null);
            notice("Личный браузер подключён", "Откройте в этом же браузере ссылку на конкретный билет из чата с помощником.", "success");
        }
    } catch {
        if (epoch === generation) notice("Не удалось проверить подключение", "Обновите эту страницу: ссылка на билет сохранена.", "error");
    }
}

async function prepareReview() {
    if (busy || !documentPicker.value) return;
    if (!revealed.hidden) {
        clearPrivate();
        state("offer");
        return;
    }
    const epoch = generation;
    selected = documentPicker.value;
    busy = true;
    prepare.disabled = documentPicker.disabled = recheck.disabled = true;
    clearPrivate();
    notice("Уточняем цену и данные", "", "pending");
    try {
        const res = await post("prepare", {quote_id:quote, profile_id:selected, expected_version:version});
        if (!res.ok) throw new Error();
        const result = await res.json();
        if (epoch !== generation || selected !== documentPicker.value) return;
        confirmation = result.confirmation_token;
        const r = result.review;
        renderOffer(result.offer_summary);
        const name = (prefix) => ["last_name","first_name","middle_name"].map((k) => r[prefix+k]).filter(Boolean).join(" ");
        for (const [label, value] of [
            ["ФИО для билета",name("")],["ФИО в документе",name("document_")],
            ["Дата рождения",r.birthday],["Пол",r.sex],["Категория","Взрослый"],
            ["Документ",[r.document_type,r.document_number].filter(Boolean).join(" ")],
            ["Действителен до",r.expires_at],["Покупатель",name("customer_")],["Телефон покупателя",r.phone],["Email получателя билета",r.email],
        ]) {
            if (!value) continue;
            const field = el("div","field");
            field.append(el("dt","",label),el("dd","",value));
            fields.append(field);
        }
        revealed.hidden = false;
        ui["owner-masked-note"].hidden = true;
        prepare.textContent = "Скрыть данные";
        prepare.setAttribute("aria-expanded","true");
        state("review");
        notice();
        byId("owner-private-title").focus();
    } catch {
        if (epoch === generation) notice("Не удалось показать данные", "Бронь не отправлена. Проверьте документ или начните новый поиск.", "error", true);
    } finally {
        if (epoch === generation) {
            busy = false;
            prepare.disabled = documentPicker.disabled = recheck.disabled = false;
            check.disabled = screen.dataset.state !== "review";
        }
    }
}

documentPicker.addEventListener("change", () => { clearPrivate(); state("offer"); });
check.addEventListener("change", () => { send.disabled = busy || !confirmation || !check.checked; });
prepare.addEventListener("click", prepareReview);
recheck.addEventListener("click", prepareReview);
statusCheck.addEventListener("click", async () => {
    const epoch = generation;
    statusCheck.disabled = true;
    try { await refreshQuote(epoch, true); }
    catch {
        if (epoch === generation) notice("Статус недоступен", "Не повторяйте бронирование без проверки.", "error", true);
    } finally { if (epoch === generation) statusCheck.disabled = false; }
});
pay.addEventListener("click", (event) => {
    if (paymentExpiry && paymentExpiry <= Date.now()) {
        event.preventDefault();
        unavailable("expired", true);
    }
});
send.addEventListener("click", async () => {
    if (busy || !confirmation || !check.checked || documentPicker.value !== selected) return;
    const epoch = generation;
    const token = confirmation;
    const profile = selected;
    busy = true;
    clearPrivate();
    state("pending", true);
    notice("Ждём ответ сервера", "Запрос отправлен один раз. Не закрывайте страницу.", "pending");
    try {
        const res = await post("confirm", {
            quote_id:quote, profile_id:profile, confirmation_token:token, confirmed:true, reviewed_full:true,
        });
        if (epoch !== generation) return;
        const result = await res.json();
        if (epoch !== generation) return;
        if (res.ok) {
            showPayment(result, true);
        } else if (result.detail?.code === "PRICE_CHANGED") {
            if (result.detail.price && offer) {
                const old = money(offer.price_amount, offer.price_currency);
                renderOffer({...offer, price_amount:result.detail.price.amount, price_currency:result.detail.price.currency}, old);
            } else {
                ui["owner-price-old"].hidden = true;
            }
            state("changed", true);
            if (!result.detail.price) ui["owner-price-card"].hidden = true;
            notice("Бронь не отправлена", "Деньги не списаны. Старое подтверждение сброшено. Сверьте актуальную цену заново.", "warn");
        } else if (result.detail?.code === "BOOKING_NOT_SENT") {
            unavailable("not_sent", true);
        } else {
            unavailable("unknown", true);
        }
    } catch {
        if (epoch === generation) unavailable("unknown", true);
    } finally { if (epoch === generation) busy = false; }
});
window.addEventListener("pagehide", clearPrivate);
window.addEventListener("pageshow", (event) => {
    if (event.persisted && screen.dataset.state === "review") state("offer");
});
window.addEventListener("hashchange", start);
start();
