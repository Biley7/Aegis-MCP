import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev proxy: same-origin /api -> local FastAPI bridge. Timeouts are disabled
// so long-running SSE audit streams are never cut by the proxy.
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: false,
        timeout: 0,
        proxyTimeout: 0,
      },
    },
  },
});
