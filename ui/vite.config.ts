import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// base "./" makes the build work from any sub-path (GitHub Pages project sites included).
export default defineConfig({
  base: "./",
  plugins: [react()],
  build: { outDir: "dist", sourcemap: false, chunkSizeWarningLimit: 700 },
  // `npm run dev` proxies the workspace API to scripts/serve.py (default port 8765)
  server: { host: "127.0.0.1", proxy: { "/api": "http://127.0.0.1:8765" } },
});
