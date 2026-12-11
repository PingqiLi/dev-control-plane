(function (global) {
  function formatElapsedShort(seconds) {
    const val = Number(seconds);
    if (!Number.isFinite(val)) return "";
    const totalMins = Math.floor(Math.max(0, val) / 60);
    if (totalMins < 1) return "<1m";
    if (totalMins < 60) return `${totalMins}m`;
    if (totalMins < 1440) {
      const hrs = Math.floor(totalMins / 60);
      const remM = totalMins % 60;
      return remM > 0 ? `${hrs}h ${remM}m` : `${hrs}h`;
    }
    const days = Math.floor(totalMins / 1440);
    const hrs = Math.floor((totalMins % 1440) / 60);
    return hrs > 0 ? `${days}d ${hrs}h` : `${days}d`;
  }

  function formatStartClock(claimedAtSec, nowSec) {
    const ts = Number(claimedAtSec);
    if (!Number.isFinite(ts) || ts <= 0) return "";
    const d = new Date(ts * 1000);
    if (Number.isNaN(d.getTime())) return "";
    const refSec = Number.isFinite(Number(nowSec)) && Number(nowSec) > 0 ? Number(nowSec) : Date.now() / 1000;
    const nowD = new Date(refSec * 1000);
    const pad2 = (n) => String(n).padStart(2, "0");
    const hm = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
    if (
      d.getFullYear() === nowD.getFullYear() &&
      d.getMonth() === nowD.getMonth() &&
      d.getDate() === nowD.getDate()
    ) {
      return hm;
    }
    return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${hm}`;
  }

  function buildElapsedTooltip(claimedAtSec, elapsedTxt, opts) {
    if (!elapsedTxt) return "";
    const o = opts || {};
    const approx = o.approx ? "约 " : "";
    const prefix = o.expired
      ? `租约已到期 · 已持续 ${approx}${elapsedTxt}`
      : `已执行 ${approx}${elapsedTxt}`;
    const clock = formatStartClock(claimedAtSec, o.nowSec);
    return clock ? `${prefix}（始于 ${clock}）` : prefix;
  }

  global.DcpTime = { formatElapsedShort, formatStartClock, buildElapsedTooltip };
})(typeof window !== "undefined" ? window : globalThis);
