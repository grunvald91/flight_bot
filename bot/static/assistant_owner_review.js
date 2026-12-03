"use strict";
const node = (id) => document.getElementById(id);
const ownerStatus = node("owner-status");
let quote = null, viewGeneration = 0;
const validToken = (token) => /^[A-Za-z0-9_-]{32}$/.test(token || "");
let profileVersion, confirmationToken, selectedDocument;
const ownerQuote = node("owner-quote");
const ownerPrivate = node("owner-private");
const ownerFields = node("owner-fields");
const ownerDocument = node("owner-document");
const ownerPrepare = node("owner-prepare");
const ownerConfirmed = node("owner-confirmed");
const ownerSend = node("owner-send");
let transport = "avia";
const ownerPassenger = node("owner-passenger-title").closest("section");
const ownerReady = node("owner-ready");
const ownerPay = node("owner-pay");
const months = ["января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря"];
const seatTypes = new Map([
    ["TOP", "Верхнее"], ["UPPER", "Верхнее"], ["BOTTOM", "Нижнее"], ["LOWER", "Нижнее"],
    ["SIDE_TOP", "Боковое верхнее"], ["SIDE_UPPER", "Боковое верхнее"],
    ["SIDE_BOTTOM", "Боковое нижнее"], ["SIDE_LOWER", "Боковое нижнее"],
]);
function setStatus(message, tone = "info", focus = false) {
    ownerStatus.dataset.tone = tone;
    ownerStatus.textContent = message;
    if (focus) ownerStatus.focus();
}
function element(tag, className, value) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (value) el.textContent = value;
    return el;
}
function formattedAmount(amount, currency) {
    const value = Number(amount);
    if (!Number.isFinite(value)) return [amount, currency].filter(Boolean).join(" ");
    try {
        return new Intl.NumberFormat("ru-RU", {
            style: "currency", currency, maximumFractionDigits: 2, minimumFractionDigits: 0,
        }).format(value);
    } catch {
        return [amount, currency].filter(Boolean).join(" ");
    }
}
function stop(place, iso) {
    const row = element("div", "stop");
    const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(Z|[+-]\d{2}:\d{2})?$/.exec(iso || "");
    const time = element("time", "", match ? match[4] : iso);
    if (iso) time.dateTime = iso;
    row.append(element("p", "stop-destination", place), time);
    if (match) {
        const zone = match[5] === "Z" ? " · UTC" : match[5] ? " · UTC" + match[5] : "";
        const month = months[Number(match[2]) - 1];
        const stamp = month ? Number(match[3]) + " " + month + " " + match[1] : iso.slice(0, 10);
        row.append(element("p", "stop-date", stamp + zone));
    }
    return row;
}
function renderOffer(o) {
    const rail = o.transport === "rail";
    transport = rail ? "rail" : "avia";
    node("owner-mode").textContent = rail ? "Поезд · 1 пассажир" : "Самолёт · 1 пассажир";
    node("owner-trip").textContent = o.from + " → " + o.to;
    node("owner-price-label").textContent = rail ? "Цена места по схеме" : "Цена билета";
    node("owner-price").textContent = formattedAmount(o.price_amount, o.price_currency);
    node("owner-price-note").textContent = rail ? "Итоговую сумму покажет Туту." : "Цена будет проверена перед бронированием.";
    const legs = node("owner-legs");
    legs.replaceChildren();
    for (const leg of o.segments || []) {
        const li = element("li", "leg");
        const service = rail ? "Поезд № " + leg.flight : [leg.flight, leg.carrier].filter(Boolean).join(" · ");
        if (service) li.append(element("p", "leg-label", service));
        li.append(stop(leg.from, leg.departure_at), stop(leg.to, leg.arrival_at));
        legs.append(li);
    }
    const facts = node("owner-facts");
    const labels = rail
        ? ["Вагон " + o.car_number, "Место " + o.seat_number, seatTypes.get(o.seat_type), o.service_class && "Класс " + o.service_class]
        : [o.service_class && "Класс " + o.service_class, o.fare_family];
    facts.replaceChildren(...labels.filter(Boolean).map((label) => element("li", "", label)));
    const bedding = node("owner-bedding");
    bedding.hidden = !rail;
    bedding.textContent = !rail ? "" : o.bedding_status === "available_not_confirmed"
        ? "Бельё указано для вагона, но не подтверждено в цене. Отдельно здесь не добавляется."
        : "В заказе бельё не подтверждено. Отдельно здесь не добавляется.";
}
function showPayment(result, focus = false) {
    try {
        const payment = new URL(result.pay_url);
        const hosts = ["tutu.ru", "www.tutu.ru", "avia.tutu.ru", "checkout.tutu.ru", "secure.tutu.ru"];
        if (payment.protocol !== "https:" || !hosts.includes(payment.hostname) || payment.port ||
                payment.username || payment.password) return false;
        ownerPay.href = payment.href;
    } catch {
        return false;
    }
    ownerPassenger.hidden = true;
    ownerReady.hidden = false;
    setStatus("Данные подтверждены. Деньги ещё не списаны.", "success");
    if (focus) node("owner-ready-title").focus();
    return true;
}
function showPaymentUnavailable(result, focus = false) {
    ownerPassenger.hidden = true;
    const expiry = result.expires_at;
    const expired = typeof expiry === "string" && /(?:Z|[+-]\d{2}:\d{2})$/i.test(expiry) && Date.parse(expiry) <= Date.now();
    setStatus(expired ? "Срок ссылки на оплату истёк. Бронь повторно не отправлена." :
        "Не удалось показать ссылку на оплату. Не повторяйте оформление без проверки статуса.", "error", focus);
}
async function post(path, body) {
    return fetch(path, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body), cache: "no-store",
    });
}
function clearPrivate() {
    confirmationToken = null;
    ownerFields.replaceChildren();
    ownerPrivate.hidden = true;
    ownerConfirmed.checked = false;
    ownerSend.disabled = true;
}
async function loadQuote(generation) {
    const res = await post("/api/assistant/owner/quote", {quote_id: quote});
    if (generation !== viewGeneration) return;
    if (!res.ok) {
        ownerStatus.textContent = "Предложение истекло или не относится к вашему браузеру.";
        return;
    }
    const data = await res.json();
    if (generation !== viewGeneration) return;
    if (data.state === "SUCCEEDED") {
        renderOffer(data.offer);
        ownerQuote.hidden = false;
        if (!showPayment(data)) showPaymentUnavailable(data);
        return;
    }
    if (data.state !== "DRAFT" && data.state !== "READY") {
        ownerStatus.textContent = "Это предложение уже обрабатывается или обработано. Повторять оформление не нужно.";
        return;
    }
    profileVersion = data.profile_version;
    renderOffer(data.offer);
    for (const profile of data.profiles) {
        if ((transport !== "rail" && !profile.avia_ready) || !profile.single_booking_supported) continue;
        const option = document.createElement("option");
        option.value = profile.id;
        option.textContent = profile.name + " · " + profile.document_type + " " + profile.document;
        ownerDocument.append(option);
    }
    ownerPrepare.disabled = ownerDocument.disabled = !ownerDocument.options.length;
    setStatus(ownerPrepare.disabled ? "Нет подходящего сохранённого документа." :
        "Сначала проверьте поездку и цену, затем откройте данные пассажира.",
        ownerPrepare.disabled ? "error" : "info");
    ownerQuote.hidden = false;
}
async function setupOwnerReview() {
    const generation = ++viewGeneration;
    const params = new URLSearchParams(location.hash.slice(1));
    const invitation = params.get("invite");
    quote = params.get("quote");
    history.replaceState(null, "", location.pathname);
    clearPrivate();
    ownerQuote.hidden = true;
    ownerReady.hidden = true;
    ownerPay.removeAttribute("href");
    ownerPassenger.hidden = false;
    ownerDocument.disabled = false;
    ownerDocument.replaceChildren();
    node("owner-legs").replaceChildren();
    setStatus("Проверяю подключение…");
    try {
        if (validToken(invitation)) {
            const res = await post("/api/assistant/owner/redeem", {invitation});
            if (generation !== viewGeneration) return;
            if (!res.ok) {
                ownerStatus.textContent = "Не удалось подключиться. Ссылка могла истечь или уже быть использована.";
                return;
            }
        }
        const res = await fetch("/api/assistant/owner/status", {cache: "no-store"});
        const connected = res.ok && (await res.json()).connected;
        if (generation !== viewGeneration) return;
        if (!connected) {
            ownerStatus.textContent = "Откройте личную ссылку, полученную в Telegram, в этом же браузере.";
            return;
        }
        if (validToken(quote)) {
            await loadQuote(generation);
        } else {
            ownerStatus.textContent = "Личный браузер подключён. Следующую ссылку на сверку открывайте здесь.";
        }
    } catch {
        if (generation === viewGeneration) ownerStatus.textContent = "Не удалось проверить подключение.";
    }
}
ownerDocument.addEventListener("change", clearPrivate);
ownerConfirmed.addEventListener("change", () => { ownerSend.disabled = !ownerConfirmed.checked; });
ownerPrepare.addEventListener("click", async () => {
    const generation = viewGeneration;
    ownerPrepare.disabled = true;
    setStatus("Уточняю цену и подготавливаю данные…");
    clearPrivate();
    try {
        selectedDocument = ownerDocument.value;
        const res = await post("/api/assistant/owner/prepare", {
            quote_id: quote, profile_id: selectedDocument, expected_version: profileVersion,
        });
        if (!res.ok) throw new Error();
        const result = await res.json();
        if (generation !== viewGeneration || selectedDocument !== ownerDocument.value) return;
        confirmationToken = result.confirmation_token;
        const r = result.review;
        const current = result.offer_summary;
        renderOffer(current);
        const fullName = (prefix) => ["last_name", "first_name", "middle_name"]
            .map((key) => r[prefix + key]).filter(Boolean).join(" ");
        for (const [label, value] of [
            ["ФИО для билета", fullName("")], ["ФИО в документе", fullName("document_")],
            ["Дата рождения", r.birthday], ["Пол", r.sex], ["Категория", "Взрослый"],
            ["Документ", r.document_type + " " + r.document_number],
            ["Действителен до", r.expires_at], ["Покупатель", fullName("customer_")],
            ["Электронная почта", r.email], ["Телефон", r.phone],
        ]) {
            if (!value) continue;
            const key = document.createElement("dt");
            key.textContent = label;
            const val = document.createElement("dd");
            val.textContent = value;
            const field = element("div", "field");
            field.append(key, val);
            ownerFields.append(field);
        }
        ownerPrivate.hidden = false;
        setStatus("Цена обновлена. Сверьте документ перед подтверждением.");
        node("owner-private-title").focus();
    } catch {
        if (generation === viewGeneration) setStatus("Не удалось подготовить данные. Проверьте документ или начните новый поиск.", "error", true);
    } finally {
        if (generation === viewGeneration) ownerPrepare.disabled = false;
    }
});
ownerSend.addEventListener("click", async () => {
    if (!ownerConfirmed.checked || !confirmationToken || ownerDocument.value !== selectedDocument) return;
    const generation = viewGeneration;
    const token = confirmationToken;
    const profile = selectedDocument;
    clearPrivate();
    ownerPrepare.disabled = true;
    ownerDocument.disabled = true;
    setStatus("Проверяю цену и подготавливаю бронь…", "info", true);
    try {
        const res = await post("/api/assistant/owner/confirm", {
            quote_id: quote, profile_id: profile, confirmation_token: token, confirmed: true, reviewed_full: true,
        });
        if (generation !== viewGeneration) return;
        if (res.ok) {
            const result = await res.json();
            if (generation !== viewGeneration) return;
            if (!showPayment(result, true)) showPaymentUnavailable(result, true);
        } else if (res.status === 409) {
            const problem = await res.json();
            if (generation !== viewGeneration) return;
            if (problem.detail?.code === "PRICE_CHANGED") {
                ownerDocument.disabled = false;
                ownerPrepare.disabled = false;
                setStatus("Цена изменилась. Бронь не отправлена. Сверьте актуальную цену и данные заново.", "error", true);
            } else {
                setStatus("Оформление не подтверждено. Проверьте статус в чате перед новой попыткой.", "error", true);
            }
        } else {
            setStatus("Результат не подтверждён. Не повторяйте оформление без проверки статуса.", "error", true);
        }
    } catch {
        if (generation === viewGeneration) setStatus("Результат неизвестен. Не повторяйте оформление без проверки статуса.", "error", true);
    }
});
window.addEventListener("pagehide", clearPrivate);
window.addEventListener("hashchange", setupOwnerReview);
setupOwnerReview();
