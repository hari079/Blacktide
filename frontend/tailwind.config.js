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
        // Text on the dark canvas: primary, secondary, muted.
        ink: { DEFAULT: "#ededef", 2: "#a1a1aa", 3: "#71717a" },
        // Surfaces.
        canvas: "#08080a",
        panel: { DEFAULT: "#0f0f12", 2: "#141418", 3: "#1b1b20" },
        line: { DEFAULT: "#26262c", 2: "#34343c" },
        // Monochrome accent (white on black), with subtle tints for selection.
        brand: { 50: "#17171b", 100: "#1f1f24", 200: "#2c2c33", 400: "#a1a1aa", 500: "#d4d4d8", 600: "#ededef", 700: "#ffffff", 900: "#ffffff" },
        // Chart roles (validated categorical order).
        s1: "#3b8ff0", s2: "#f07a45", s3: "#22c48a", s4: "#f2b01e",
        good: "#22c55e", warning: "#f2b01e", serious: "#f07a45", critical: "#ef4444",
      },
      boxShadow: {
        card: "0 0 0 1px rgba(255,255,255,0.02), 0 24px 48px -32px rgba(0,0,0,0.9)",
        glow: "0 0 0 1px rgba(255,255,255,0.06), 0 0 40px -12px rgba(255,255,255,0.18)",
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
