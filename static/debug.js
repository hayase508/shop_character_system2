"use strict";
const debugPathname = String(globalThis.location?.pathname || "/").replace(/\/+$/, "");
const debugBasePath = debugPathname.endsWith("/debug")
  ? debugPathname.slice(0, -"/debug".length)
  : debugPathname;
async function request(url, method = "POST") {
  try {
    const response = await fetch(`${debugBasePath}${url}`, { method });
    document.getElementById("result").textContent =
      response.status + "\n" + JSON.stringify(await response.json(), null, 2);
  } catch (error) { document.getElementById("result").textContent = String(error); }
}
document.querySelectorAll("[data-url]").forEach(button => {
  button.addEventListener("click", () => void request(button.dataset.url));
});
document.getElementById("returning").addEventListener("click", () => {
  void request("/api/debug/returning-customer?days_since_last_visit=" +
    encodeURIComponent(document.getElementById("days").value));
});
document.getElementById("health").addEventListener("click", () => void request("/api/debug/health", "GET"));
document.getElementById("question-answer").addEventListener("click", () => {
  void request("/api/debug/question-answer?text=" +
    encodeURIComponent(document.getElementById("question").value));
});
document.getElementById("gemini-answer").addEventListener("click", () => {
  void request("/api/debug/question-answer?allow_gemini=true&text=" +
    encodeURIComponent(document.getElementById("question").value));
});
