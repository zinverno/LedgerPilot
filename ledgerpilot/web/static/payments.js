const orderKey = crypto.randomUUID();
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!["order-form", "checkout"].includes(form.id)) return;
  event.preventDefault();
  const data = new FormData(form);
  ConsoleUI.perform(event.submitter, async () => {
    if (form.id === "order-form") {
      const row = await ConsoleUI.post("/api/payments/orders", {
        id: orderKey,
        customer: data.get("customer"),
        rubles: data.get("rubles").replace(",", "."),
      });
      location.search = new URLSearchParams({ order: row.id });
    } else {
      await ConsoleUI.post(
        "/api/payments/orders/" +
          encodeURIComponent(form.dataset.order) +
          "/operations",
        {
          request_id: form.dataset.order,
          kind: data.get("kind"),
          confirmed: data.has("confirmed"),
          email: data.get("email"),
        },
      );
      location.reload();
    }
  });
});
document.addEventListener("click", (event) => {
  const b = event.target.closest("[data-refresh]");
  if (b)
    ConsoleUI.perform(b, async () => {
      const data = await ConsoleUI.post(
        "/api/payments/operations/" +
          encodeURIComponent(b.dataset.refresh) +
          (b.dataset.linked === "1" ? "/refresh" : "/recover"),
      );
      ConsoleUI.reload(
        data.receipt
          ? "Сверка завершена. Статус чека · " + data.receipt
          : "Сверка операции завершена",
      );
    });
});
