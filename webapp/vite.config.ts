import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    // In dev, proxy /api/* to the local FastAPI server so we avoid CORS.
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
    },
  },
  // Build into webapp/dist so FastAPI can serve it from the same origin.
  build: {
    outDir: "dist",
  },
});
