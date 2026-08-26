import * as React from "react";

import { formatNumber } from "@/lib/format";
import { clampScore, riskColor, riskLevelFromScore } from "@/lib/risk";
import { cn } from "@/lib/utils";

/**
 * An SVG donut on the risk colour ramp — the health score's primary readout.
 *
 * ## Polarity is the whole game
 *
 * The ramp runs green → amber → orange → red as the *number* rises, which is right for a
 * risk score and exactly backwards for a health score. `polarity` picks which:
 *
 * - `"higher-is-better"` (**the default**, because `health_score`, `security_score` and
 *   `test_score` are the common case): 92 is green, 20 is red.
 * - `"higher-is-worse"`: for `risk_score` and `complexity_score`. 92 is red.
 *
 * Getting this wrong produces a confident, beautifully rendered lie, so pass it explicitly
 * whenever the value is a risk.
 *
 * ## Motion
 *
 * The stroke draws itself once, on the first render that has a value — which is the render
 * the data lands on, not the mount. The transition is then removed, so a later value change
 * snaps rather than sliding: this is a reading tool, and a number that animates every time it
 * refreshes is a number you cannot read. `prefers-reduced-motion` is honoured globally by
 * `index.css`.
 *
 * @example
 * <ScoreRing value={health.health_score} label="Health" size="lg" />
 * <ScoreRing value={pr.risk_score} label="Risk" polarity="higher-is-worse" />
 */
export interface ScoreRingProps {
  /** The score. `null`/`undefined` renders an empty ring and an em dash. */
  value: number | null | undefined;
  /** Upper bound of the scale. Default `100`. */
  max?: number;
  /** Caption under the number, e.g. `"Health"`. */
  label?: React.ReactNode;
  /** Named size, or an exact diameter in pixels. Default `"md"` (72px). */
  size?: "sm" | "md" | "lg" | "xl" | number;
  /** Which direction is good. Default `"higher-is-better"` — see above. */
  polarity?: "higher-is-better" | "higher-is-worse";
  /**
   * Force the ramp colour instead of deriving it, e.g. from an API-supplied `risk_level`.
   * When set, `polarity` is not consulted.
   */
  level?: string | null;
  /** Render the number in the middle. Default `true`. */
  showValue?: boolean;
  /** Appended to the number, e.g. `"%"`. */
  suffix?: string;
  /** Ring thickness in pixels. Defaults to 9% of the diameter. */
  thickness?: number;
  /** Accessible name. Defaults to the `label`, then to `"Score"`. */
  ariaLabel?: string;
  className?: string;
}

const NAMED_SIZES = {
  sm: 44,
  md: 72,
  lg: 104,
  xl: 144,
} as const;

/** Length of the draw animation (ms). */
const DRAW_DURATION_MS = 650;

type DrawPhase = "waiting" | "drawing" | "settled";

export const ScoreRing = React.forwardRef<HTMLDivElement, ScoreRingProps>(
  (
    {
      value,
      max = 100,
      label,
      size = "md",
      polarity = "higher-is-better",
      level,
      showValue = true,
      suffix,
      thickness,
      ariaLabel,
      className,
    },
    ref,
  ) => {
    const hasValue = typeof value === "number" && Number.isFinite(value);
    const safeMax = Number.isFinite(max) && max > 0 ? max : 100;

    /* -- geometry ------------------------------------------------------- */
    const diameter = typeof size === "number" ? Math.max(24, size) : NAMED_SIZES[size];
    const stroke = Math.max(2, thickness ?? Math.round(diameter * 0.09));
    const radius = (diameter - stroke) / 2;
    const circumference = 2 * Math.PI * radius;
    const centre = diameter / 2;

    const fraction = hasValue ? Math.min(1, Math.max(0, value / safeMax)) : 0;
    const targetOffset = circumference * (1 - fraction);

    /* -- colour --------------------------------------------------------- */
    // Normalise onto the 0..100 the risk ramp is defined over, then invert for a score where
    // a high number is a good thing.
    const normalised = clampScore(fraction * 100);
    const rampValue = polarity === "higher-is-better" ? 100 - normalised : normalised;
    const resolvedLevel = level ?? riskLevelFromScore(rampValue);
    const strokeColor = riskColor(resolvedLevel);

    /* -- draw once ------------------------------------------------------ */
    const [phase, setPhase] = React.useState<DrawPhase>("waiting");

    React.useEffect(() => {
      if (!hasValue || phase !== "waiting") {
        return;
      }
      // One frame at full offset first, so the browser has a start value to animate from.
      const frame = requestAnimationFrame(() => {
        setPhase("drawing");
      });
      return () => {
        cancelAnimationFrame(frame);
      };
    }, [hasValue, phase]);

    React.useEffect(() => {
      if (phase !== "drawing") {
        return;
      }
      const timer = setTimeout(() => {
        setPhase("settled");
      }, DRAW_DURATION_MS + 80);
      return () => {
        clearTimeout(timer);
      };
    }, [phase]);

    const dashOffset = phase === "waiting" ? circumference : targetOffset;

    /* -- typography ----------------------------------------------------- */
    const valueFontSize = Math.round(diameter * 0.3);
    const labelFontSize = Math.max(9, Math.round(diameter * 0.115));

    const displayValue = hasValue ? `${formatNumber(Math.round(value))}${suffix ?? ""}` : "—";
    const accessibleName =
      ariaLabel ?? (typeof label === "string" && label !== "" ? label : "Score");

    return (
      <div
        ref={ref}
        className={cn("relative inline-flex shrink-0 items-center justify-center", className)}
        style={{ width: diameter, height: diameter }}
      >
        <svg
          width={diameter}
          height={diameter}
          viewBox={`0 0 ${String(diameter)} ${String(diameter)}`}
          role="meter"
          aria-label={accessibleName}
          aria-valuenow={hasValue ? Math.round(value) : undefined}
          aria-valuemin={0}
          aria-valuemax={safeMax}
          aria-valuetext={
            hasValue ? `${String(Math.round(value))} of ${String(safeMax)}` : "Not measured"
          }
        >
          <circle
            cx={centre}
            cy={centre}
            r={radius}
            fill="none"
            strokeWidth={stroke}
            className="stroke-muted"
          />
          {hasValue ? (
            <circle
              cx={centre}
              cy={centre}
              r={radius}
              fill="none"
              stroke={strokeColor}
              strokeWidth={stroke}
              strokeLinecap="round"
              strokeDasharray={circumference}
              strokeDashoffset={dashOffset}
              // Start the arc at twelve o'clock instead of three.
              transform={`rotate(-90 ${String(centre)} ${String(centre)})`}
              style={
                phase === "drawing"
                  ? {
                      transition: `stroke-dashoffset ${String(DRAW_DURATION_MS)}ms cubic-bezier(0.16, 1, 0.3, 1)`,
                    }
                  : undefined
              }
            />
          ) : null}
        </svg>

        {showValue || label !== undefined ? (
          // The <svg> above carries the accessible value, so the visual text is decoration.
          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center"
          >
            {showValue ? (
              <span
                className="font-semibold leading-none tabular-nums text-foreground"
                style={{ fontSize: valueFontSize }}
              >
                {displayValue}
              </span>
            ) : null}
            {label !== undefined ? (
              <span
                className="mt-1 max-w-full truncate px-1 font-medium uppercase leading-none tracking-wide text-muted-foreground"
                style={{ fontSize: labelFontSize }}
              >
                {label}
              </span>
            ) : null}
          </div>
        ) : null}
      </div>
    );
  },
);
ScoreRing.displayName = "ScoreRing";
