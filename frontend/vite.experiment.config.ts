import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL(".", import.meta.url));
export default defineConfig({
  plugins: [react()],
  base: "./",
  publicDir: "public",
  build: {
    outDir: fileURLToPath(new URL("../experiments/phase182_preview_window/dist", import.meta.url)),
    emptyOutDir: true,
    sourcemap: false,
    target: "chrome120",
    rollupOptions: { input: fileURLToPath(new URL("./experiment-preview.html", import.meta.url)) },
  },
});
