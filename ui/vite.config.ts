/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { NodePackageImporter } from "sass";

// base "./" makes the build work from any sub-path (GitHub Pages project sites included).
export default defineConfig({
  base: "./",
  plugins: [react()],
  css: {
    // GOV.UK Frontend and MOJ Frontend load each other with pkg: URLs
    preprocessorOptions: { scss: { importers: [new NodePackageImporter()], quietDeps: true } },
    // GOV.UK Frontend still ships an old-IE media hack the minifier rejects; drop those rules
    lightningcss: { errorRecovery: true },
  },
  build: { outDir: "dist", sourcemap: false, chunkSizeWarningLimit: 700 },
  // `npm run dev` proxies the workspace API to scripts/serve.py (default port 8765)
  server: { host: "127.0.0.1", proxy: { "/api": "http://127.0.0.1:8765" } },
  // unit tests (src/**/*.test.ts) run in node against the recorded cases in public/cases
  test: { include: ["src/**/*.test.ts"], environment: "node" },
});
