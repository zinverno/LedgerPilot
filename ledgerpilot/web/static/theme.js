(() => {
  const root = document.documentElement;
  try {
    root.dataset.theme =
      localStorage.getItem("ledgerpilot.theme") === "dark" ? "dark" : "light";
  } catch {}
  document.addEventListener("DOMContentLoaded", () => {
    const button = document.querySelector("#theme");
    function label() {
      const dark = root.dataset.theme === "dark";
      button.textContent = dark ? "Светлая тема" : "Тёмная тема";
      button.setAttribute("aria-pressed", String(dark));
    }
    label();
    button.hidden = false;
    button.onclick = () => {
      root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
      try {
        localStorage.setItem("ledgerpilot.theme", root.dataset.theme);
      } catch {}
      label();
    };
  });
})();
