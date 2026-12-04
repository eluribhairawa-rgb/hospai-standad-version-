import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { CSSProperties } from "react";

const MONTH_NAMES = [
  "January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December",
];
const WEEKDAYS = ["Su", "Mo", "Tu", "We", "Th", "Fr", "Sa"];

export function toIsoDate(date: Date) {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

export function parseIsoDate(value: string) {
  return new Date(`${value}T00:00:00`);
}

function safeParseIso(value: string | undefined, fallbackIso: string): Date {
  if (value && /^\d{4}-\d{2}-\d{2}$/.test(value)) {
    const parsed = parseIsoDate(value);
    if (!Number.isNaN(parsed.getTime())) return parsed;
  }
  return parseIsoDate(fallbackIso);
}

function formatDmy(iso: string): string {
  const [y, m, d] = iso.split("-");
  if (!y || !m || !d) return iso;
  return `${d}-${m}-${y}`;
}

type Props = {
  value: string; // ISO date, e.g. "2026-09-20" (or "" when allowEmpty)
  onChange: (iso: string) => void;
  formatLabel?: (iso: string) => string;
  variant?: "pill" | "input";
  allowEmpty?: boolean;
  placeholder?: string;
  min?: string;
  max?: string;
  disabled?: boolean;
  className?: string;
  style?: CSSProperties;
  ariaLabel?: string;
  title?: string;
};

/** Compact calendar pill/input + popover shared across all modules. */
export default function DateCalendarPicker({
  value,
  onChange,
  formatLabel,
  variant = "pill",
  allowEmpty = false,
  placeholder = "dd-mm-yyyy",
  min,
  max,
  disabled = false,
  className = "",
  style,
  ariaLabel,
  title,
}: Props) {
  const todayIso = toIsoDate(new Date());
  const initialDate = safeParseIso(value, todayIso);
  const [pending, setPending] = useState(value || todayIso);
  const [month, setMonth] = useState(initialDate.getMonth());
  const [year, setYear] = useState(initialDate.getFullYear());
  const [open, setOpen] = useState(false);
  const [popoverCoords, setPopoverCoords] = useState<{ top: number; left: number }>({ top: 0, left: 0 });
  const ref = useRef<HTMLDivElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  const label = value
    ? formatLabel
      ? formatLabel(value)
      : variant === "input"
        ? formatDmy(value)
        : new Intl.DateTimeFormat("en-IN", { day: "2-digit", month: "short", year: "numeric" }).format(safeParseIso(value, todayIso))
    : placeholder;

  const prevMonth = () => {
    if (month === 0) {
      setMonth(11);
      setYear((y) => y - 1);
    } else {
      setMonth((m) => m - 1);
    }
  };

  const nextMonth = () => {
    if (month === 11) {
      setMonth(0);
      setYear((y) => y + 1);
    } else {
      setMonth((m) => m + 1);
    }
  };

  const days = useMemo(() => {
    const first = new Date(year, month, 1);
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const previousMonthDays = new Date(year, month, 0).getDate();
    const cells: { date: Date; inMonth: boolean }[] = [];
    for (let index = first.getDay() - 1; index >= 0; index -= 1) {
      cells.push({ date: new Date(year, month - 1, previousMonthDays - index), inMonth: false });
    }
    for (let day = 1; day <= daysInMonth; day += 1) {
      cells.push({ date: new Date(year, month, day), inMonth: true });
    }
    while (cells.length % 7 !== 0) {
      const nextDay = cells.length - first.getDay() - daysInMonth + 1;
      cells.push({ date: new Date(year, month + 1, nextDay), inMonth: false });
    }
    return cells;
  }, [month, year]);

  const updatePosition = () => {
    if (!ref.current) return;
    const rect = ref.current.getBoundingClientRect();
    const width = 256;
    const estimatedHeight = 285;
    const alignRight = variant === "pill" || rect.left + width > window.innerWidth - 12;
    const left = alignRight
      ? Math.max(8, rect.right - width)
      : Math.min(rect.left, window.innerWidth - width - 8);
    const fitsBelow = rect.bottom + 6 + estimatedHeight <= window.innerHeight - 8;
    const top = fitsBelow || rect.top < estimatedHeight + 12
      ? rect.bottom + 6
      : Math.max(8, rect.top - estimatedHeight - 6);
    setPopoverCoords({ top, left });
  };

  useEffect(() => {
    const closeOverlay = (event: MouseEvent) => {
      const target = event.target as Node;
      if (ref.current?.contains(target) || popoverRef.current?.contains(target)) return;
      setOpen(false);
    };
    document.addEventListener("mousedown", closeOverlay);
    return () => document.removeEventListener("mousedown", closeOverlay);
  }, []);

  useEffect(() => {
    if (!open) return;
    updatePosition();
    const onScrollOrResize = () => updatePosition();
    window.addEventListener("scroll", onScrollOrResize, true);
    window.addEventListener("resize", onScrollOrResize);
    return () => {
      window.removeEventListener("scroll", onScrollOrResize, true);
      window.removeEventListener("resize", onScrollOrResize);
    };
  }, [open, variant]);

  const openCalendar = () => {
    if (disabled) return;
    const selected = safeParseIso(value, todayIso);
    setPending(value || todayIso);
    setMonth(selected.getMonth());
    setYear(selected.getFullYear());
    updatePosition();
    setOpen((o) => !o);
  };

  const selectDay = (date: Date) => {
    setPending(toIsoDate(date));
    setMonth(date.getMonth());
    setYear(date.getFullYear());
  };

  const confirm = () => {
    onChange(pending);
    setOpen(false);
  };

  const goToToday = () => {
    const today = parseIsoDate(todayIso);
    setPending(todayIso);
    setMonth(today.getMonth());
    setYear(today.getFullYear());
    onChange(todayIso);
    setOpen(false);
  };

  return (
    <div className="hosp-dashboard-calendar-wrap" ref={ref} style={variant === "input" ? { width: style?.width ?? "100%" } : undefined}>
      {variant === "input" ? (
        <button
          type="button"
          className={`ui-input hosp-date-input-trigger ${open ? "active" : ""} ${className}`}
          onClick={openCalendar}
          disabled={disabled}
          aria-expanded={open}
          aria-haspopup="dialog"
          aria-label={ariaLabel}
          title={title}
          style={style}
        >
          <span className={value ? "hosp-date-input-value" : "hosp-date-input-placeholder"}>{label}</span>
          <span className="hosp-date-input-icons">
            {allowEmpty && value && !disabled && (
              <span
                role="button"
                tabIndex={-1}
                className="hosp-date-input-clear"
                title="Clear date"
                onClick={(e) => {
                  e.stopPropagation();
                  onChange("");
                  setOpen(false);
                }}
              >
                ×
              </span>
            )}
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <rect x="3" y="4" width="18" height="18" rx="2" ry="2" />
              <line x1="16" y1="2" x2="16" y2="6" />
              <line x1="8" y1="2" x2="8" y2="6" />
              <line x1="3" y1="10" x2="21" y2="10" />
            </svg>
          </span>
        </button>
      ) : (
        <button
          type="button"
          className={`hosp-dashboard-pill hosp-dashboard-date-pill ${open ? "active" : ""} ${className}`}
          onClick={openCalendar}
          disabled={disabled}
          aria-expanded={open}
          aria-haspopup="dialog"
          aria-label={ariaLabel}
          title={title}
          style={style}
        >
          <span className="hosp-dashboard-action-icon">🗓️</span>
          <span>{label}</span>
        </button>
      )}
      {open &&
        typeof document !== "undefined" &&
        createPortal(
          <div
            ref={popoverRef}
            className="hosp-dashboard-calendar-popover hosp-dashboard-calendar-portal"
            role="dialog"
            aria-label="Calendar"
            style={{ position: "fixed", top: popoverCoords.top, left: popoverCoords.left, right: "auto", zIndex: 10050 }}
            onMouseDown={(event) => event.stopPropagation()}
          >
            <div className="hosp-dashboard-calendar-nav">
              <button type="button" className="hosp-dashboard-calendar-nav-btn" onClick={prevMonth} aria-label="Previous month">
                &lsaquo;
              </button>
              <span className="hosp-dashboard-calendar-month-label">
                {MONTH_NAMES[month]} {year}
              </span>
              <button type="button" className="hosp-dashboard-calendar-nav-btn" onClick={nextMonth} aria-label="Next month">
                &rsaquo;
              </button>
            </div>
            <div className="hosp-dashboard-calendar-grid">
              {WEEKDAYS.map((day) => <span key={day} className="calendar-weekday">{day}</span>)}
              {days.map(({ date, inMonth }) => {
                const iso = toIsoDate(date);
                const selected = iso === pending;
                const outOfRange = Boolean((min && iso < min) || (max && iso > max));
                return (
                  <button
                    key={iso}
                    type="button"
                    disabled={outOfRange}
                    className={`${inMonth ? "" : "muted"} ${selected ? "selected" : ""}`}
                    onClick={() => selectDay(date)}
                  >
                    {date.getDate()}
                  </button>
                );
              })}
            </div>
            <div className="hosp-dashboard-calendar-actions">
              <button type="button" className="hosp-dashboard-calendar-today" onClick={goToToday}>Today</button>
              <div className="hosp-dashboard-calendar-footer-right">
                <button type="button" className="hosp-dashboard-calendar-cancel" onClick={() => setOpen(false)}>Cancel</button>
                <button type="button" className="hosp-dashboard-calendar-apply" onClick={confirm}>Apply</button>
              </div>
            </div>
          </div>,
          document.body
        )}
    </div>
  );
}
