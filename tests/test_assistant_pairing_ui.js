"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(process.env.PAIRING_JS ||
    path.join(__dirname, "../bot/static/assistant_pairing.js"), "utf8");

function element() {
    return {
        events: {}, isConnected: true, children: [],
        addEventListener(name, fn) { this.events[name] = fn; },
        setAttribute(name, val) { this[name] = val; },
        append(...nodes) { this.children.push(...nodes); },
        replaceChildren(...nodes) { this.children = nodes; },
    };
}

function fixture(receipts, {hangFirstStatus = false} = {}) {
    let statusCalls = 0;
    const timers = new Map(), elements = new Map(), calls = [];
    let timerId = 0;
    const context = vm.createContext({
        AbortController, URL, Date,
        document: {
            createElement: element,
            getElementById(id) {
                if (!elements.has(id)) elements.set(id, element());
                return elements.get(id);
            },
        },
        setTimeout(fn, delay) { timers.set(++timerId, {fn, delay}); return timerId; },
        clearTimeout(id) { timers.delete(id); },
        fetch: async (url, opts) => {
            calls.push([url, opts]);
            if (url.endsWith("/status") && ++statusCalls === 1 && hangFirstStatus) {
                return new Promise((_, reject) => opts.signal.addEventListener("abort", () => reject(new Error("aborted"))));
            }
            const data = url.endsWith("/status") ? {connected: true} :
                url.endsWith("/select") ? {review_url: "https://synthetic.invalid/assistant/review#quote=exact"} :
                receipts.shift();
            assert.ok(data, `Unexpected request to ${url}`);
            return {ok: !data.httpStatus, status: data.httpStatus || 200, json: async () => data};
        },
    });
    vm.runInContext(source, context);
    async function flush() { await new Promise(resolve => setImmediate(resolve)); }
    return {
        calls, timers, elements,
        async prepare() {
            const row = element(), button = element();
            await vm.runInContext("prepareReview", context)("exact", row, button);
            await flush();
            return {row, check: row.children[3], output: row.children[5]};
        },
        async tick(delay) {
            const entry = [...timers].find(([, timer]) => timer.delay === delay);
            assert.ok(entry, `No poll scheduled for ${delay} ms`);
            timers.delete(entry[0]);
            entry[1].fn();
            await flush();
        },
    };
}

test("automatically displays the exact ready link, but never opens it", async () => {
    const payUrl = "https://checkout.tutu.ru/synthetic";
    const f = fixture([{state: "waiting"}, {state: "ready", pay_url: payUrl}]);
    const {check, output} = await f.prepare();
    assert.match(output.textContent, /Ожидается/);
    await f.tick(5000);
    assert.equal(output.children[0].href, payUrl);
    assert.equal(output.children[0].textContent, "Оплатить на Туту");
    assert.equal(check.hidden, true);
    assert.equal(f.timers.size, 0);
    const polls = f.calls.filter(([url]) => url.endsWith("/receipt"));
    assert.deepEqual(polls.map(([, opts]) => JSON.parse(opts.body)), [{quote_id: "exact"}, {quote_id: "exact"}]);
    assert.ok(!f.calls.some(([url]) => url === payUrl));
});

for (const [label, result, message] of [
    ["expired quote", {httpStatus: 404}, /истекло/],
    ["expired payment", {state: "expired"}, /Срок ссылки/],
    ["unconfirmed booking", {state: "unknown"}, /Не бронируйте повторно/],
    ["failed booking", {state: "failed"}, /Бронь не отправлена/],
    ["malformed payment URL", {state: "ready", pay_url: "javascript:alert(1)"}, /Не удалось/],
]) {
    test(`stops without a pay link for ${label}`, async () => {
        const f = fixture([{state: "waiting"}, result]);
        const {output} = await f.prepare();
        await f.tick(5000);
        assert.equal(output.children.length, 0);
        assert.match(output.textContent, message);
        assert.equal(f.timers.size, 0);
    });
}

test("rate limit backs off without asking the owner to refresh", async () => {
    const f = fixture([{httpStatus: 429}, {state: "waiting"}]);
    const {output} = await f.prepare();
    await f.tick(60000);
    assert.match(output.textContent, /Ожидается/);
    assert.equal(f.calls.filter(([url]) => url.endsWith("/receipt")).length, 2);
});

test("stops a previous monitor when reviewing a new quote", async () => {
    const f = fixture([{state: "waiting"}, {state: "waiting"}, {state: "expired"}]);
    const first = await f.prepare();
    const second = await f.prepare();
    assert.equal(f.timers.size, 1);
    await f.tick(5000);
    assert.match(first.output.textContent, /Ожидается/);
    assert.match(second.output.textContent, /Срок ссылки/);
    assert.equal(f.timers.size, 0);
});


test("connection timeout leaves the existing link intact and re-enables status check", async () => {
    const f = fixture([], {hangFirstStatus: true});
    assert.equal(f.elements.get("check").disabled, true);
    await f.tick(9000);
    assert.match(f.elements.get("status").textContent, /не ответила/);
    assert.equal(f.elements.get("check").disabled, false);
    assert.equal(f.elements.get("flight-search").hidden, true);
    await f.elements.get("check").events.click();
    assert.equal(f.elements.get("status").textContent, "Подключено.");
    assert.equal(f.elements.get("flight-search").hidden, false);
    assert.deepEqual(f.calls.map(([url]) => url), ["/api/assistant/status", "/api/assistant/status"]);
});
