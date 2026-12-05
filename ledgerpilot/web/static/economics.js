const main = document.querySelector("main[data-customer]");
const tid = main.dataset.task;
const customer = main.dataset.customer;
const taskPath = "tasks/" + encodeURIComponent(tid) + "/";

const post = (route, data = {}) =>
  ConsoleUI.post("/api/economics/" + route, data);
const perform = ConsoleUI.perform;

document.addEventListener("click", (event) => {
  const button = event.target.closest(
    "button[data-route], button[data-task-route]",
  );
  if (!button) return;
  if (
    button.dataset.taskRoute === "run" &&
    !window.confirm(main.dataset.demo ? "Выполнить задачу на локальной фикстуре?" : "Выполнить платную задачу в пределах показанного резерва?")
  )
    return;
  perform(button, async () => {
    const route = button.dataset.route || taskPath + button.dataset.taskRoute;
    const reply = await post(route);
    if (reply.url) {
      const link = document.createElement("a");
      link.textContent = "Открыть форму пополнения RouterAI";
      link.href = reply.url;
      link.rel = "noreferrer";
      document.querySelector("#provider-link").replaceChildren(link);
    } else if (reply.operator_review) {
      throw Error(
        "Нет подтверждённого ID генерации. Резерв сохранён для сверки оператором.",
      );
    } else {
      ConsoleUI.reload(
        route === "refresh"
          ? "Баланс и каталог обновлены"
          : "Состояние задачи обновлено",
      );
    }
  });
});

document.addEventListener("submit", (event) => {
  const form = event.target;
  if (
    !["create", "offer", "limits"].includes(form.id) &&
    !form.classList.contains("authorize")
  )
    return;
  event.preventDefault();
  const data = new FormData(form);
  perform(event.submitter, async () => {
    if (form.id === "create") {
      const job = await post("tasks", {
        id: form.dataset.key,
        customer,
        spec: {
          kind: data.get("kind"),
          strategy: data.get("strategy"),
          text: data.get("text"),
          allowed: data.getAll("model"),
          cap_rub: data.get("cap"),
          max_tokens: Number(data.get("tokens")),
          tools: data.has("tools"),
          markup_pct: Number(data.get("markup")),
        },
      });
      location.search = new URLSearchParams({ customer, selected: job.task });
      return;
    }
    if (form.id === "offer")
      await post(taskPath + "funding", { kind: data.get("kind") });
    else if (form.id === "limits")
      await post("customers/" + encodeURIComponent(customer) + "/limits", {
        threshold_k: Number(data.get("threshold_k")),
        single_k: Number(data.get("single_k")),
        total_k: Number(data.get("total_k")),
        autopay: data.has("autopay"),
        source: data.get("source") || null,
      });
    else
      await post(taskPath + "funding/" + form.dataset.id + "/authorize", {
        amount_k: Number(form.dataset.amount),
        version: Number(form.dataset.version),
        kind: form.dataset.kind,
        email: data.get("email"),
        confirmed: data.has("confirmed"),
      });
    ConsoleUI.reload("Состояние пополнения и настройки обновлены");
  });
});
