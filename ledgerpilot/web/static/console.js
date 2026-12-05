window.ConsoleUI = (() => {
  const feedback = () => document.querySelector("#feedback, #message, #notice");
  async function post(url, body = {}) {
    const reply = await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-LedgerPilot-Operator": "1",
      },
      body: JSON.stringify(body),
    });
    const data = await reply.json().catch(() => ({}));
    if (!reply.ok)
      throw Error(
        typeof data.detail === "string"
          ? data.detail
          : "Запрос не выполнен. Проверьте параметры или доступность подключения.",
      );
    return data;
  }
  async function perform(button, fn) {
    if (!button || button.disabled) return;
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    const status = feedback();
    if (status) {
      status.textContent = "Выполняется…";
      status.classList.remove("error");
    }
    try {
      await fn();
      if (status) status.textContent = "Готово";
    } catch (e) {
      if (status) {
        status.textContent = e.message;
        status.classList.add("error");
      }
    } finally {
      button.disabled = false;
      button.removeAttribute("aria-busy");
    }
  }
  function reload(message) {
    try {
      sessionStorage.setItem("lp.result", message);
    } catch {}
    location.reload();
  }
  return { post, perform, reload };
})();
try {
  const msg = sessionStorage.getItem("lp.result");
  if (msg) {
    const status = document.querySelector("#feedback,#message,#notice");
    if (status) status.textContent = msg;
    sessionStorage.removeItem("lp.result");
  }
} catch {}
document.addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.hasAttribute("data-scan"))
    ConsoleUI.perform(button, async () => {
      const r = await ConsoleUI.post("/api/integrity/scan");
      ConsoleUI.reload(
        r.incomplete_orders
          ? "Часть заказов недоступна · " + r.incomplete_orders
          : "Сверка завершена",
      );
    });
  async function probe(b) {
    await ConsoleUI.perform(b, async () => {
      const out = document.getElementById("status-" + b.dataset.probe);
      out.className = "check-status";
      out.textContent = "Проверяется…";
      try {
        const r = await ConsoleUI.post(
          "/api/integrations/" + b.dataset.probe + "/check",
        );
        out.textContent = r.detail + " · " + r.time;
        out.classList.add(r.state === "ok" ? "good" : "danger");
      } catch {
        out.textContent = "Ошибка подключения";
        out.classList.add("danger");
      }
    });
  }
  if (button.dataset.probe) probe(button);
  if (button.id === "check-all")
    ConsoleUI.perform(button, () =>
      Promise.all(
        Array.from(document.querySelectorAll("[data-probe]:enabled"), probe),
      ),
    );
});
const strategies = [...document.querySelectorAll("input.strategy")];
if (strategies.length) {
  function count() {
    document.getElementById("strategy-count").textContent = strategies.filter(
      (b) => b.checked,
    ).length;
  }
  try {
    const saved = JSON.parse(localStorage.getItem("lp.benchmark.strategies"));
    if (Array.isArray(saved))
      strategies.forEach((b) => (b.checked = saved.includes(b.value)));
  } catch {}
  count();
  strategies.forEach((b) =>
    b.addEventListener("change", () => {
      count();
      try {
        localStorage.setItem(
          "lp.benchmark.strategies",
          JSON.stringify(
            strategies.filter((b) => b.checked).map((b) => b.value),
          ),
        );
      } catch {}
      document.querySelector("#bench-status").textContent =
        "Конфигурация обновлена. Эксперимент не запущен.";
    }),
  );
}
