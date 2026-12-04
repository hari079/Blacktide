import { Moon, Sun } from "lucide-react";
import { useSyncExternalStore } from "react";
import { flushSync } from "react-dom";

/* Dark is the house style; light is opt-in and remembered. index.html applies the saved choice before
   React loads, so the page never flashes the wrong theme. */
export type Theme = "dark" | "light";
const KEY = "blacktide-theme";
const listeners = new Set<() => void>();

export const getTheme = (): Theme => (document.documentElement.dataset.theme === "light" ? "light" : "dark");

function apply(t: Theme) {
  const root = document.documentElement;
  root.dataset.theme = t;
  root.style.colorScheme = t;
  document.querySelector('meta[name="theme-color"]')?.setAttribute("content", t === "light" ? "#f7f7f8" : "#08080a");
  try { localStorage.setItem(KEY, t); } catch { /* private mode: the choice just isn't remembered */ }
  listeners.forEach((l) => l());
}

type ViewTransitionDoc = Document & { startViewTransition?: (cb: () => void) => { ready: Promise<void> } };

/** Switch themes. With View Transitions the new theme is revealed as a circle growing from the
 *  toggle; otherwise colours cross-fade. Reduced motion switches instantly. */
export function setTheme(t: Theme, from?: { x: number; y: number }) {
  if (t === getTheme()) return;
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const doc = document as ViewTransitionDoc;
  if (reduce) return apply(t);
  if (doc.startViewTransition) {
    const x = from?.x ?? window.innerWidth / 2, y = from?.y ?? 0;
    const r = Math.hypot(Math.max(x, window.innerWidth - x), Math.max(y, window.innerHeight - y));
    const vt = doc.startViewTransition(() => flushSync(() => apply(t)));
    vt.ready.then(() => {
      document.documentElement.animate(
        { clipPath: [`circle(0px at ${x}px ${y}px)`, `circle(${r}px at ${x}px ${y}px)`] },
        { duration: 650, easing: "cubic-bezier(.2,.7,.2,1)", pseudoElement: "::view-transition-new(root)" },
      );
    }).catch(() => undefined);
    return;
  }
  const root = document.documentElement;
  root.classList.add("theme-fade");
  apply(t);
  window.setTimeout(() => root.classList.remove("theme-fade"), 450);
}

export function useTheme(): Theme {
  return useSyncExternalStore((l) => { listeners.add(l); return () => listeners.delete(l); }, getTheme, () => "dark");
}

// Vector basemaps per theme (CARTO Dark Matter / Positron, OSM data; attribution rendered by the style).
export const MAP_STYLES: Record<Theme, string> = {
  dark: "https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json",
  light: "https://basemaps.cartocdn.com/gl/positron-gl-style/style.json",
};

/** A palette colour as a concrete rgb() string, for code that cannot use CSS (map paint, canvas). */
export function cssColor(name: string, alpha = 1): string {
  const v = getComputedStyle(document.documentElement).getPropertyValue(`--${name}`).trim().split(/\s+/).join(",");
  return alpha === 1 ? `rgb(${v})` : `rgba(${v},${alpha})`;
}

export function ThemeToggle({ className }: { className?: string }) {
  const t = useTheme();
  const next: Theme = t === "dark" ? "light" : "dark";
  return (
    <button type="button" className={className ?? "icon-btn"} aria-label={`Switch to ${next} mode`} title={`Switch to ${next} mode`}
      onClick={(e) => setTheme(next, { x: e.clientX, y: e.clientY })}>
      <span className="relative grid h-[15px] w-[15px] place-items-center">
        <Sun size={15} className={`absolute transition-all duration-500 ${t === "light" ? "rotate-0 scale-100 opacity-100" : "-rotate-90 scale-50 opacity-0"}`} />
        <Moon size={14} className={`absolute transition-all duration-500 ${t === "dark" ? "rotate-0 scale-100 opacity-100" : "rotate-90 scale-50 opacity-0"}`} />
      </span>
    </button>
  );
}
