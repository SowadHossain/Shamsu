/* Runs before the first paint, so a chosen look never flashes the other one. */
try {
  const look = localStorage.getItem("shamsu-theme");
  if (look === "light" || look === "dark") document.documentElement.dataset.theme = look;
} catch {
  /* Storage is off: follow the computer's setting. */
}
