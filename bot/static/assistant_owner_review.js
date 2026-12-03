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
function routeText(o) {
    const base = o.from + " → " + o.to + ", " + o.price_amount + " " +
        o.price_currency + ", класс " + o.service_class + (o.fare_family ? ", " + o.fare_family : "");
    return o.transport === "rail" ? base + "; вагон " + o.car_number +
        ", место " + o.seat_number + ". " + o.price_note + ". Бельё отдельно не добавляется." : base;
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
    if (data.state !== "DRAFT" && data.state !== "READY") {
        ownerStatus.textContent = "Это предложение уже обрабатывается или обработано. Повторять оформление не нужно.";
        return;
    }
    profileVersion = data.profile_version;
    const o = data.offer;
    transport = o.transport || "avia";
    node("owner-trip").textContent = routeText(o);
    ownerSend.textContent = transport === "rail" ? "Удержать место и получить ссылку" : "Создать неоплаченную бронь";
    for (const leg of o.segments) {
        const li = document.createElement("li");
        li.textContent = leg.flight + ": " + leg.from + " " + leg.departure_at + " → " +
            leg.to + " " + leg.arrival_at;
        node("owner-legs").append(li);
    }
    for (const profile of data.profiles) {
        if ((transport !== "rail" && !profile.avia_ready) || !profile.single_booking_supported) continue;
        const option = document.createElement("option");
        option.value = profile.id;
        option.textContent = profile.name + " · " + profile.document_type + " " + profile.document;
        ownerDocument.append(option);
    }
    ownerPrepare.disabled = !ownerDocument.options.length;
    ownerStatus.textContent = ownerPrepare.disabled ? "Нет подходящего сохранённого документа." :
        "Документ виден только в этом личном браузере.";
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
    ownerDocument.disabled = false;
    ownerDocument.replaceChildren();
    node("owner-legs").replaceChildren();
    ownerStatus.textContent = "Проверяю подключение…";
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
        node("owner-trip").textContent = routeText(current);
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
            ownerFields.append(key, val);
        }
        ownerPrivate.hidden = false;
    } catch {
        if (generation === viewGeneration) ownerStatus.textContent = "Не удалось подготовить данные. Проверьте документ или начните новый поиск.";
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
    ownerStatus.textContent = "Проверяю цену и подготавливаю бронь…";
    try {
        const res = await post("/api/assistant/owner/confirm", {
            quote_id: quote, profile_id: profile, confirmation_token: token, confirmed: true, reviewed_full: true,
        });
        if (generation !== viewGeneration) return;
        if (res.ok) {
            ownerStatus.textContent = "Ссылка на оплату готова. Вернитесь в чат с помощником.";
        } else if (res.status === 409) {
            const problem = await res.json();
            if (generation !== viewGeneration) return;
            if (problem.detail?.code === "PRICE_CHANGED") {
                ownerDocument.disabled = false;
                ownerPrepare.disabled = false;
                ownerStatus.textContent = "Цена изменилась. Бронь не отправлена. Сверьте актуальную цену и данные заново.";
            } else {
                ownerStatus.textContent = "Оформление не подтверждено. Проверьте статус в чате перед новой попыткой.";
            }
        } else {
            ownerStatus.textContent = "Результат не подтверждён. Не повторяйте оформление без проверки статуса.";
        }
    } catch {
        if (generation === viewGeneration) ownerStatus.textContent = "Результат неизвестен. Не повторяйте оформление без проверки статуса.";
    }
});
window.addEventListener("pagehide", clearPrivate);
window.addEventListener("hashchange", setupOwnerReview);
setupOwnerReview();
