import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    // Keep the API and privacy page on the same origin in development.
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/privacy": "http://127.0.0.1:8000",
    },
  },
  // Build into webapp/dist so FastAPI can serve it from the same origin.
  build: {
    outDir: "dist",
  },
});
