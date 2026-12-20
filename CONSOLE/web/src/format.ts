// Number and date formatting, matching the server's narratives (whymoved/narrate.py) so text and charts agree.

export function amount(value: number, unit: string, signed = false): string {
  const sign = value > 0 ? (signed ? "+" : "") : value < 0 ? "−" : "";
  const v = Math.abs(value);
  let text = v < 100 ? v.toPrecision(3).replace(/\.?0+$/, "") : v.toFixed(0);
  for (const [size, suffix] of [
    [1e9, "B"],
    [1e6, "M"],
    [1e3, "K"],
  ] as const) {
    if (v >= size) {
      const scaled = v / size;
      text = (scaled < 100 ? scaled.toPrecision(3).replace(/\.?0+$/, "") : scaled.toFixed(0)) + suffix;
      break;
    }
  }
  return unit === "USD" ? `${sign}$${text}` : `${sign}${text} ${unit}`;
}

export function percent(value: number, signed = true): string {
  const sign = signed ? (value > 0 ? "+" : value < 0 ? "−" : "") : "";
  const v = Math.abs(value) * 100;
  return `${sign}${v < 10 ? v.toFixed(1) : v.toFixed(0)}%`;
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

/** "2026-10-20" -> "Tue 20 Oct 2026"; dates are calendar days, so no time zone may shift them. */
export function day(iso: string, withWeekday = true): string {
  const [y, m, d] = iso.split("-").map(Number);
  const weekday = DAYS[new Date(Date.UTC(y, m - 1, d)).getUTCDay()];
  return `${withWeekday ? weekday + " " : ""}${d} ${MONTHS[m - 1]} ${y}`;
}

export const period = (iso: string, grain: "day" | "week"): string => (grain === "week" ? `week of ${day(iso, false)}` : day(iso));

export function age(hours: number | null): string {
  if (hours === null) return "never loaded";
  if (hours < 1) return "under an hour old";
  if (hours < 48) return `${Math.round(hours)} h old`;
  return `${Math.round(hours / 24)} days old`;
}

export const KIND_LABEL = { data_issue: "Data issue", real_change: "Real change", event: "Event" } as const;
