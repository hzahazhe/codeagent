/**
 * Vite 配置。
 *
 * 注意这里从 "vitest/config" 而不是 "vite" 导入 defineConfig：
 * 只有 vitest 的版本才认识 `test` 字段。用 vite 的 defineConfig
 * 会报 "Object literal may only specify known properties, and 'test' does not exist"。
 */
import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { fileURLToPath } from "url";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      // 用 import.meta.url 而不是 __dirname：
      // package.json 里是 "type": "module"，配置文件按 ESM 执行，
      // ESM 里没有 __dirname，直接用会 ReferenceError。
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: {
    port: 5173,
    proxy: {
      "/api": {
        // 本地开发默认指向 127.0.0.1:8000；Docker Compose 下自动读取 VITE_API_URL=http://api:8000
        target: process.env.VITE_API_URL || "http://127.0.0.1:8000",
        changeOrigin: true,
      },
    },
  },
  test: {
    globals: true,
    environment: "jsdom",
    setupFiles: ["./src/shared/test/setup.ts"],
  },
});