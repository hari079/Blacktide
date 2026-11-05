import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import path from "node:path";

// The dev server proxies the API and the WebSocket stream, so the browser talks to one origin
// (no CORS, no tunnel). Override the backend with VITE_API_BASE_URL / VITE_WS_URL for deployments.
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const target = env.AQUATRACE_API ?? "http://localhost:8000";
  return {
    plugins: [react()],
    resolve: { alias: { "@contracts": path.resolve(__dirname, "../contracts") } },
    server: {
      port: 5173,
      fs: { allow: [".", "../contracts"] },
      proxy: {
        "/api": { target, changeOrigin: true },
        "/ws": { target: target.replace(/^http/, "ws"), ws: true, changeOrigin: true },
      },
    },
  };
});
