const button = document.getElementById("theme");
function setTheme(dark) {
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  button.setAttribute("aria-pressed", String(dark));
}
try { setTheme(localStorage.getItem("ledgerpilot.theme") === "dark"); } catch { setTheme(false); }
button.hidden = false;
button.addEventListener("click", () => {
  setTheme(document.documentElement.dataset.theme !== "dark");
  try { localStorage.setItem("ledgerpilot.theme", document.documentElement.dataset.theme); } catch {}
});
