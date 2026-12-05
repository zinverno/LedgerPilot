document.addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-url]");
  if (!button) return;
  const notice = document.getElementById("message");
  const route = button.dataset.url;
  if (
    route.endsWith("/run") &&
    !window.confirm("Запустить AI Investigator с расходом бюджета RouterAI?")
  )
    return;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  notice.textContent = "Выполняется проверка…";
  const body = button.dataset.seal
    ? {
        revision: Number(button.dataset.revision),
        digest: button.dataset.seal,
        approve: button.dataset.approve === "true",
      }
    : {};
  try {
    const data = await ConsoleUI.post("/api/integrity/" + route, body);
    if (data.incomplete_orders)
      throw Error(
        "Часть заказов недоступна для сверки: " + data.incomplete_orders,
      );
    if (route.endsWith("/execute")) {
      location.search = new URLSearchParams({
        selected: button.closest("aside").dataset.case,
        state: "",
      });
    } else {
      ConsoleUI.reload(
        route.endsWith("/decision")
          ? "Решение оператора сохранено"
          : "Проверка завершена",
      );
    }
  } catch (error) {
    notice.textContent = error.message;
    button.disabled = false;
    button.removeAttribute("aria-busy");
  }
});
