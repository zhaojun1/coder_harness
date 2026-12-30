import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 开发期不启用 CORS 跨域：前端只请求同源 /api，由 Vite 代理到后端
// （docs/07-frontend.md 第 9 节）
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
    },
  },
});
