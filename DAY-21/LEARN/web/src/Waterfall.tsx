import type { Driver } from "./api";

export const LABELS: Record<string, string> = {
  age_years: "Age",
  odometer: "Mileage",
  miles_per_year: "Miles per year",
  condition_rank: "Condition",
  cylinders: "Cylinders",
  lat: "Location (latitude)",
  lon: "Location (longitude)",
  spec_displacement_l: "Engine size",
  spec_combined_mpg: "Fuel economy",
  make: "Make",
  model: "Model",
  trim: "Trim",
  fuel: "Fuel",
  title_status: "Title",
  transmission: "Transmission",
  drive: "Drive",
  size: "Size",
  body_type: "Body type",
  paint_color: "Colour",
  state: "State",
  spec_class: "Vehicle class",
  powertrain: "Powertrain",
};
export const label = (feature: string) => LABELS[feature] ?? feature;
export const dollars = (v: number) => `$${Math.round(v).toLocaleString("en-US")}`;
export const signed = (v: number) => `${v >= 0 ? "+" : "−"}${dollars(Math.abs(v))}`;

/** Keep the biggest drivers; fold the long tail into one step so the chart stays readable. The steps still sum. */
export function topDrivers(drivers: Driver[], keep = 7): Driver[] {
  if (drivers.length <= keep + 1) return drivers;
  const rest = drivers.slice(keep);
  const folded: Driver = {
    feature: "__rest__",
    value: `${rest.length} smaller effects`,
    log_effect: rest.reduce((s, d) => s + d.log_effect, 0),
    percent: 0,
    dollars: rest.reduce((s, d) => s + d.dollars, 0),
  };
  return [...drivers.slice(0, keep), folded];
}

/**
 * Waterfall from the model's average car to this car's estimate, one bar per driver, largest first.
 * Direction is carried by the arrow and the sign as well as the colour. The chart is decorative for screen readers:
 * the table next to it holds the same numbers.
 */
export function Waterfall({ base, value, drivers }: { base: number; value: number; drivers: Driver[] }) {
  const steps = topDrivers(drivers);
  const levels: number[] = [base];
  for (const d of steps) levels.push(levels[levels.length - 1] + d.dollars);
  const lo = Math.min(...levels, 0);
  const hi = Math.max(...levels, value) * 1.05;
  const row = 30;
  const left = 170;
  const width = 640;
  const plot = width - left - 70;
  const x = (v: number) => left + ((v - lo) / (hi - lo)) * plot;
  const rows: { name: string; from: number; to: number; kind: "total" | "up" | "down" }[] = [{ name: "Average car", from: lo, to: base, kind: "total" }];
  steps.forEach((d, i) => rows.push({ name: d.feature === "__rest__" ? "Everything else" : label(d.feature), from: levels[i], to: levels[i + 1], kind: d.dollars >= 0 ? "up" : "down" }));
  rows.push({ name: "This car", from: lo, to: value, kind: "total" });
  return (
    <svg className="waterfall" viewBox={`0 0 ${width} ${rows.length * row + 10}`} aria-hidden="true" focusable="false">
      {rows.map((r, i) => {
        const a = x(Math.min(r.from, r.to));
        const b = x(Math.max(r.from, r.to));
        const y = i * row + 5;
        const delta = r.to - r.from;
        return (
          <g key={i} className={`step ${r.kind}`}>
            <text x={left - 8} y={y + row / 2 + 4} textAnchor="end" className="axis-label">
              {r.name}
            </text>
            <rect x={a} y={y + 4} width={Math.max(b - a, 1.5)} height={row - 8} rx="2" />
            <text x={b + 6} y={y + row / 2 + 4} className="value-label">
              {r.kind === "total" ? dollars(r.to) : `${r.kind === "up" ? "▲" : "▼"} ${signed(delta)}`}
            </text>
            {i > 0 && i < rows.length - 1 && <line x1={x(r.to)} x2={x(r.to)} y1={y + row - 4} y2={y + row + 4} className="connector" />}
          </g>
        );
      })}
    </svg>
  );
}
