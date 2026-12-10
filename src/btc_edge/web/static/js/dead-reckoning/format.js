// Display formatting. Prices arrive from the server as exact decimal strings;
// these helpers only format them for display (no financial math happens here).

export const num = v => (v === null || v === undefined || v === "" ? null : Number(v));

export function usd(v, dp = 2, sign = false) {
  const n = num(v);
  if (n === null || !Number.isFinite(n)) return "—";
  const s = Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: dp, maximumFractionDigits: dp });
  const pre = n < 0 ? "−$" : sign && n > 0 ? "+$" : "$";
  return pre + s;
}

export function cents(v, dp = 1) {
  const n = num(v);
  if (n === null || !Number.isFinite(n)) return "—";
  return (n * 100).toFixed(dp) + "¢";
}

export function pct(v, dp = 3, sign = true) {
  const n = num(v);
  if (n === null || !Number.isFinite(n)) return "—";
  return (sign && n > 0 ? "+" : "") + n.toFixed(dp) + "%";
}

export function qty(v, dp = 0) {
  const n = num(v);
  if (n === null || !Number.isFinite(n)) return "—";
  return n.toLocaleString("en-US", { minimumFractionDigits: dp, maximumFractionDigits: dp });
}

export function ms(v) {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  if (Math.abs(v) < 1000) return `${Math.round(v)} ms`;
  if (Math.abs(v) < 60_000) return `${(v / 1000).toFixed(1)} s`;
  return `${Math.floor(v / 60_000)}m ${Math.round((v % 60_000) / 1000)}s`;
}

export function countdown(msLeft) {
  if (msLeft === null || !Number.isFinite(msLeft)) return "--:--";
  const s = Math.max(0, Math.ceil(msLeft / 1000));
  return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
}

const fmtCache = {};
function dtf(tz, opts) {
  const k = tz + JSON.stringify(opts);
  return (fmtCache[k] ||= new Intl.DateTimeFormat("en-US", { timeZone: tz, hour12: false, ...opts }));
}
export const TZ = { UTC: "UTC", ET: "America/New_York" };

export function clock(epochMs, tz, seconds = true) {
  if (!Number.isFinite(epochMs)) return "—";
  return dtf(tz, { hour: "2-digit", minute: "2-digit", ...(seconds ? { second: "2-digit" } : {}) }).format(epochMs);
}

export function dateTime(epochMs, tz) {
  if (!Number.isFinite(epochMs)) return "—";
  return dtf(tz, { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit" }).format(epochMs);
}

export function tzAbbrev(epochMs, tz) {
  if (tz === "UTC") return "UTC";
  const part = new Intl.DateTimeFormat("en-US", { timeZone: tz, timeZoneName: "short" })
    .formatToParts(epochMs).find(p => p.type === "timeZoneName");
  return part ? part.value : "ET"; // EST / EDT — DST-correct via Intl
}

export function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
