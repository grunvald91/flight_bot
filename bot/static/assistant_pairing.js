"use strict";
const status = document.getElementById("status");
const pair = document.getElementById("pair");
const telegram = document.getElementById("telegram");
async function refresh() {
    try {
        const res = await fetch("/api/assistant/status", {cache: "no-store"});
        if (!res.ok) throw new Error();
        const {connected} = await res.json();
        if (connected) {
            status.textContent = "Подключено.";
            telegram.hidden = true;
            pair.disabled = true;
        } else if (telegram.hidden) {
            status.textContent = "Браузер пока не подключён.";
            pair.disabled = false;
        }
    } catch {
        status.textContent = "Не удалось проверить подключение.";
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
        status.textContent = "Код для сверки в Telegram: " + data.code;
    } catch {
        status.textContent = "Не удалось начать подключение. Проверьте подключение и повторите.";
    } finally {
        pair.disabled = false;
    }
});
document.getElementById("check").addEventListener("click", refresh);
refresh();
