import { defineConfig } from "vite";
const proxy = { "/api": "http://127.0.0.1:8765" };
export default defineConfig({
  server: { host: "127.0.0.1", proxy },
  preview: { host: "127.0.0.1", proxy },
  build: {
    rollupOptions: {
      maxParallelFileOps: 20,
    },
  },
});
