const result = document.getElementById("result");
const rub = value => value.replace(".", ",") + " ₽";
async function api(path, body) {
  const options = body === undefined ? {} : {method: "POST", headers: {
    "Content-Type": "application/json", "X-LedgerPilot-Operator": "1"}, body: JSON.stringify(body)};
  const response = await fetch("/api/payments/" + path, options);
  const data = await response.json();
  if (!response.ok) throw Error(typeof data.detail === "string" ? data.detail : "Ошибка запроса");
  return data;
}
function action(text, fn) {
  const button = document.createElement("button");
  button.type = "button"; button.textContent = text;
  button.onclick = async () => {
    button.disabled = true;
    try { await fn(); await load(); } catch (e) { result.textContent = e.message; }
    finally { button.disabled = false; }
  };
  return button;
}
async function load() {
  const data = await api("ledger");
  const list = document.getElementById("orders");
  list.replaceChildren();
  for (const order of data.orders) {
    const row = document.createElement("section");
    const title = document.createElement("h3");
    title.textContent = order.customer_id + " · " + rub(order.amount_rub);
    const id = document.createElement("small"); id.textContent = order.id;
    row.append(title, id);
    const op = data.operations.find(o => o.order_id === order.id && o.kind !== "refund");
    if (!op) {
      row.append(action("Получить ссылку на оплату", async () => {
        if (!window.confirm("Создать один тестовый платёж на " + rub(order.amount_rub) + " с чеком на buyer@example.com?")) return;
        const created = await api("orders/" + encodeURIComponent(order.id) + "/operations", {
          request_id: order.id, email: "buyer@example.com", kind: "payment", confirmed: true});
        result.textContent = created.state === "linked" ? "Платёж создан." : "Результат неопределён. Доступна сверка.";
      }));
    } else {
      const state = document.createElement("span");
      state.textContent = op.provider_status || op.state;
      row.append(state);
      if (op.payment_url && op.provider_status === "pending") {
        const a = document.createElement("a"); a.href = op.payment_url; a.textContent = "Оплатить тестовой картой";
        a.rel = "noreferrer"; row.append(a);
      }
      row.append(action(op.state === "linked" ? "Проверить статус и чек" : "Найти отправленную операцию", async () => {
        const v = await api("operations/" + encodeURIComponent(op.request_id) + (op.state === "linked" ? "/refresh" : "/recover"), {});
        result.textContent = v.status ? "Статус: " + v.status + ". Чек: " + v.receipt + "." : "Состояние: " + v.state;
      }));
    }
    list.append(row);
  }
  document.getElementById("balance").textContent = "Общий остаток магазина: " + rub(data.balance_rub);
  document.getElementById("entries").replaceChildren(...data.entries.map(e => {
    const li = document.createElement("li"); li.textContent = e.customer_id + " · " + e.order_id + " · " + rub(e.delta_rub); return li;
  }));
}
const form = document.getElementById("order-form");
let intentId = crypto.randomUUID();
form.onsubmit = async event => {
  event.preventDefault();
  const button = form.querySelector("button"); button.disabled = true;
  try {
    await api("orders",{id:intentId,customer:form.elements.customer.value,rubles:form.elements.rubles.value});
    intentId = crypto.randomUUID(); result.textContent = "Заказ создан."; await load();
  } catch(e) { result.textContent = e.message; }
  finally { button.disabled = false; }
};
load().catch(e => { result.textContent = e.message; });
