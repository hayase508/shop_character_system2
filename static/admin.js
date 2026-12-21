const period = document.querySelector("#period");
const statusText = document.querySelector("#status");
const download = document.querySelector("#download");
const adminPathname = String(globalThis.location?.pathname || "/").replace(/\/+$/, "");
const adminBasePath = adminPathname.endsWith("/admin")
  ? adminPathname.slice(0, -"/admin".length)
  : adminPathname;
const adminAppPath = path => `${adminBasePath}${path.startsWith("/") ? path : `/${path}`}`;

function setCount(id, value) {
  document.querySelector(id).textContent = Number(value).toLocaleString("ja-JP");
}

async function loadReport() {
  const days = period.value;
  statusText.textContent = "集計中です…";
  download.href = adminAppPath(`/api/admin/visitor-counts.csv?days=${encodeURIComponent(days)}`);
  try {
    const response = await fetch(adminAppPath(`/api/admin/visitor-summary?days=${encodeURIComponent(days)}`), {
      cache: "no-store",
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const report = await response.json();
    setCount("#new-count", report.new);
    setCount("#returning-count", report.returning);
    setCount("#total-count", report.total);
    const rows = document.querySelector("#daily-rows");
    rows.replaceChildren();
    [...report.daily].reverse().forEach((day) => {
      const row = document.createElement("tr");
      [day.date, day.new, day.returning, day.total].forEach((value) => {
        const cell = document.createElement("td");
        cell.textContent = value;
        row.append(cell);
      });
      rows.append(row);
    });
    statusText.textContent = `${report.period.start_date} ～ ${report.period.end_date}（日本時間）`;
  } catch (error) {
    console.error("Failed to load visitor report", error);
    statusText.textContent = "集計を読み込めませんでした。サーバーの状態を確認してください。";
  }
}

document.querySelector("#refresh").addEventListener("click", loadReport);
period.addEventListener("change", loadReport);
loadReport();
