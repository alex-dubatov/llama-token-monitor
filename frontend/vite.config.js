import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev server: serves the React app and proxies /api to the FastAPI backend.
// For production, `npm run build` outputs dist/ which the backend can serve,
// or any static host works if /api is same-origin.
export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": { target: "http://127.0.0.1:8123", changeOrigin: true },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
  },
});
