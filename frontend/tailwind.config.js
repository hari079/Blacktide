/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      fontFamily: { sans: ["Inter", "system-ui", "sans-serif"], mono: ["JetBrains Mono", "monospace"] },
      colors: {
        ink: { DEFAULT: "#0b0b14", 2: "#4b4a5c", 3: "#8a89a0" },
        brand: { 50: "#f3f1ff", 100: "#e8e4ff", 200: "#d4ccff", 400: "#8f7cf5", 500: "#6c4ef0", 600: "#5a3be0", 700: "#4527b8", 900: "#24145f" },
        // Chart roles (validated reference palette; categorical order is fixed).
        s1: "#2a78d6", s2: "#eb6834", s3: "#1baf7a", s4: "#eda100",
        good: "#0ca30c", warning: "#fab219", serious: "#ec835a", critical: "#d03b3b",
      },
      boxShadow: {
        card: "0 1px 2px rgba(20,16,60,0.04), 0 8px 24px -12px rgba(40,30,120,0.12)",
        glow: "0 10px 40px -10px rgba(108,78,240,0.55)",
      },
      borderRadius: { "4xl": "28px" },
    },
  },
  plugins: [],
};
