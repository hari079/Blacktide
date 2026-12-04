/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    // Sharp geometry: everything is square-cornered except dots and status pills.
    borderRadius: {
      none: "0", sm: "2px", DEFAULT: "2px", md: "3px", lg: "3px", xl: "4px", "2xl": "4px", "3xl": "4px", "4xl": "4px",
      full: "9999px",
    },
    extend: {
      fontFamily: {
        sans: ["Geist", "Inter", "system-ui", "sans-serif"],
        mono: ["Geist Mono", "JetBrains Mono", "ui-monospace", "monospace"],
      },
      colors: {
        // Every colour is a CSS variable (src/index.css): dark by default, light under [data-theme="light"].
        // Text: primary, secondary, muted.
        ink: { DEFAULT: "rgb(var(--ink) / <alpha-value>)", 2: "rgb(var(--ink-2) / <alpha-value>)", 3: "rgb(var(--ink-3) / <alpha-value>)" },
        // Surfaces.
        canvas: "rgb(var(--canvas) / <alpha-value>)",
        panel: { DEFAULT: "rgb(var(--panel) / <alpha-value>)", 2: "rgb(var(--panel-2) / <alpha-value>)", 3: "rgb(var(--panel-3) / <alpha-value>)" },
        line: { DEFAULT: "rgb(var(--line) / <alpha-value>)", 2: "rgb(var(--line-2) / <alpha-value>)", 3: "rgb(var(--line-3) / <alpha-value>)" },
        // Monochrome accent (ink on canvas), with subtle tints for selection.
        brand: { 50: "rgb(var(--brand-50) / <alpha-value>)", 100: "rgb(var(--brand-100) / <alpha-value>)", 200: "rgb(var(--brand-200) / <alpha-value>)", 400: "rgb(var(--brand-400) / <alpha-value>)",
                 500: "rgb(var(--brand-500) / <alpha-value>)", 600: "rgb(var(--brand-600) / <alpha-value>)", 700: "rgb(var(--brand-700) / <alpha-value>)", 900: "rgb(var(--brand-700) / <alpha-value>)" },
        // Chart roles (validated categorical order) and status colours.
        s1: "rgb(var(--s1) / <alpha-value>)", s2: "rgb(var(--s2) / <alpha-value>)", s3: "rgb(var(--s3) / <alpha-value>)", s4: "rgb(var(--s4) / <alpha-value>)",
        good: "rgb(var(--good) / <alpha-value>)", warning: "rgb(var(--warning) / <alpha-value>)", serious: "rgb(var(--serious) / <alpha-value>)", critical: "rgb(var(--critical) / <alpha-value>)",
      },
      boxShadow: {
        card: "var(--shadow-card)",
        glow: "var(--shadow-glow)",
      },
      keyframes: {
        rise: { "0%": { opacity: "0", transform: "translateY(10px)" }, "100%": { opacity: "1", transform: "none" } },
        fade: { "0%": { opacity: "0" }, "100%": { opacity: "1" } },
        sweep: { to: { transform: "rotate(360deg)" } },
        ping2: { "0%": { transform: "scale(.6)", opacity: ".9" }, "100%": { transform: "scale(2.4)", opacity: "0" } },
        blink: { "0%,100%": { opacity: "1" }, "50%": { opacity: ".25" } },
        grow: { "0%": { transform: "scaleY(0)" }, "100%": { transform: "scaleY(1)" } },
        growx: { "0%": { transform: "scaleX(0)" }, "100%": { transform: "scaleX(1)" } },
        scan: { "0%": { transform: "translateY(-100%)" }, "100%": { transform: "translateY(100%)" } },
        marquee: { "0%": { transform: "translateX(0)" }, "100%": { transform: "translateX(-50%)" } },
        dash: { to: { strokeDashoffset: "-24" } },
        float: { "0%,100%": { transform: "translateY(0)" }, "50%": { transform: "translateY(-6px)" } },
      },
      animation: {
        rise: "rise .6s cubic-bezier(.2,.7,.2,1) both",
        fade: "fade .8s ease both",
        sweep: "sweep 4s linear infinite",
        ping2: "ping2 2.2s cubic-bezier(0,0,.2,1) infinite",
        blink: "blink 1.6s ease-in-out infinite",
        grow: "grow .9s cubic-bezier(.2,.7,.2,1) both",
        growx: "growx 1.1s cubic-bezier(.2,.7,.2,1) both",
        scan: "scan 6s linear infinite",
        marquee: "marquee 40s linear infinite",
        dash: "dash 1.2s linear infinite",
        float: "float 6s ease-in-out infinite",
      },
    },
  },
  plugins: [],
};
