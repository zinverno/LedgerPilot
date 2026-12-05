document.addEventListener("click", async event => {
  const button = event.target.closest("button[data-url]");
  if (!button) return;
  const notice = document.getElementById("message");
  const route = button.dataset.url;
  button.disabled = true;
  notice.textContent = "Выполняется проверка…";
  const body = button.dataset.seal ? {
    revision: Number(button.dataset.revision),
    digest: button.dataset.seal,
    approve: button.dataset.approve === "true",
  } : {};
  try {
    const response = await fetch("/api/integrity/" + route, {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-LedgerPilot-Operator": "1"},
      body: JSON.stringify(body),
    });
    const data = await response.json();
    if (!response.ok) throw Error(data.detail || "Ошибка операции");
    if (data.incomplete_orders) throw Error("Часть заказов недоступна для сверки: " + data.incomplete_orders);
    if (route.endsWith("/execute")) {
      location.search = new URLSearchParams({selected: button.closest("aside").dataset.case, state: ""});
    } else {
      location.reload();
    }
  } catch (error) {
    notice.textContent = error.message;
    button.disabled = false;
  }
});
