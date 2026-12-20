import { Bar, BarChart, Cell, ComposedChart, LabelList, Line, ReferenceArea, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { Marker, Point, Segment } from "./api";
import { amount, day, percent } from "./format";

const short = (iso: string) => day(iso, false).replace(/ \d{4}$/, "");

/** A dot that says what it means by shape, not colour: ▲ significant rise, ▼ significant fall, hollow = partial. */
function Dot(props: { cx?: number; cy?: number; payload?: Point & { up?: boolean } }) {
  const { cx, cy, payload } = props;
  if (cx === undefined || cy === undefined || !payload) return null;
  if (payload.significant) {
    const up = payload.expected !== null && payload.value > payload.expected;
    const d = up ? `M${cx},${cy - 6} L${cx + 5},${cy + 3} L${cx - 5},${cy + 3}Z` : `M${cx},${cy + 6} L${cx + 5},${cy - 3} L${cx - 5},${cy - 3}Z`;
    return <path d={d} className={up ? "mark-up" : "mark-down"} />;
  }
  if (payload.partial) return <circle cx={cx} cy={cy} r={3} className="mark-partial" />;
  return null;
}

export function TrendChart({
  points,
  unit,
  target,
  annotations,
  height,
  detailed = false,
  label,
}: {
  points: Point[];
  unit: string;
  target: number | null;
  annotations: Marker[];
  height: number;
  detailed?: boolean;
  label: string;
}) {
  const first = points[0]?.period;
  const last = points[points.length - 1]?.period;
  const flagged = points.filter((p) => p.significant).length;
  const partial = points.filter((p) => p.partial).length;
  return (
    <figure className="chart" aria-label={label}>
      <ResponsiveContainer width="100%" height={height}>
        <ComposedChart data={points} margin={{ top: 8, right: 8, bottom: 0, left: detailed ? 8 : 0 }}>
          <XAxis dataKey="period" tickFormatter={short} hide={!detailed} minTickGap={40} stroke="var(--axis)" tick={{ fill: "var(--ink-2)", fontSize: 12 }} />
          <YAxis
            hide={!detailed}
            domain={["auto", "auto"]}
            tickFormatter={(v: number) => amount(v, unit).replace(` ${unit}`, "")}
            width={56}
            stroke="var(--axis)"
            tick={{ fill: "var(--ink-2)", fontSize: 12 }}
          />
          {annotations.map((a) => (
            <ReferenceArea
              key={a.id}
              x1={a.starts_on < (first ?? "") ? first : a.starts_on}
              x2={a.ends_on > (last ?? "") ? last : a.ends_on}
              className={`ann ann-${a.kind}`}
              ifOverflow="hidden"
              label={detailed ? { value: "✎", position: "insideTop", fill: "var(--ink-2)" } : undefined}
            />
          ))}
          {target !== null && <ReferenceLine y={target} className="target-line" strokeDasharray="5 4" ifOverflow="extendDomain" />}
          {detailed && <Line dataKey="expected" className="expected-line" dot={false} strokeDasharray="3 3" isAnimationActive={false} connectNulls={false} />}
          <Line dataKey="value" className="value-line" dot={<Dot />} activeDot={detailed} isAnimationActive={false} />
          {detailed && (
            <Tooltip
              formatter={(v, name) => [amount(Number(v), unit), name === "value" ? "Actual" : "Expected"]}
              labelFormatter={(l) => day(String(l))}
              contentStyle={{ background: "var(--surface)", border: "1px solid var(--axis)" }}
            />
          )}
        </ComposedChart>
      </ResponsiveContainer>
      <figcaption className="sr-only">
        {label}: {points.length} periods{first && last ? ` from ${day(first)} to ${day(last)}` : ""}. {flagged} significant change{flagged === 1 ? "" : "s"} marked
        with triangles, {partial} partial period{partial === 1 ? "" : "s"} marked with hollow circles
        {annotations.length ? `, ${annotations.length} annotated span${annotations.length === 1 ? "" : "s"} shaded` : ""}
        {target !== null ? `, target line at ${amount(target, unit)}` : ""}.
      </figcaption>
    </figure>
  );
}

export function AttributionBars({ segments, unit, label }: { segments: Segment[]; unit: string; label: string }) {
  const rows = segments.slice(0, 10);
  return (
    <figure className="chart" aria-hidden="true" title={label}>
      <ResponsiveContainer width="100%" height={Math.max(120, rows.length * 34)}>
        <BarChart data={rows} layout="vertical" margin={{ top: 4, right: 72, bottom: 4, left: 8 }}>
          <XAxis type="number" hide domain={["auto", "auto"]} />
          <YAxis type="category" dataKey="segment" width={110} stroke="var(--axis)" tick={{ fill: "var(--ink)", fontSize: 13 }} />
          <ReferenceLine x={0} stroke="var(--axis)" />
          <Bar dataKey="delta" isAnimationActive={false}>
            {rows.map((s) => (
              <Cell key={s.segment} className={s.delta >= 0 ? "bar-up" : "bar-down"} />
            ))}
            <LabelList dataKey="delta" position="right" formatter={(v: unknown) => `${Number(v) >= 0 ? "▲" : "▼"} ${amount(Number(v), unit, true)}`} className="bar-label" />
          </Bar>
        </BarChart>
      </ResponsiveContainer>
    </figure>
  );
}

export const shareText = (s: Segment) => percent(s.share, false);
