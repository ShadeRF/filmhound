// The sign-in page. Kept in its own file so the page can forbid inline scripts.
document.getElementById("f").onsubmit = async e => {
  e.preventDefault();
  const err = document.getElementById("e");
  const r = await fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json", "X-Hound": "1" },
    body: JSON.stringify(Object.fromEntries(new FormData(e.target))) });
  if (r.ok) { location.href = "/"; return; }
  const body = await r.json().catch(() => ({}));
  err.textContent = r.status === 429 && body.detail ? body.detail : "Wrong username or password";   // locked out: say for how long
};
