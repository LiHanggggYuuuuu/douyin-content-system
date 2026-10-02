import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 后端**非 /api 前缀**的入口必须在这里逐一列出。
//
// 这是踩过的坑：代理没覆盖到的路径不会 404，而是被 dev server 当作前端路由
// 回退成 index.html（HTTP 200 + text/html）。前端若直接 resp.json() 就会抛出
// "Unexpected token '<'"，报错信息完全指不到真正原因（任务中心那条提示就是它）。
//
// 当前后端挂载点（backend/app/main.py + api/health.py）：
//   /health          权威健康检查（含 checks/degraded，任务中心降级横幅依赖它）
//   /media /thumbs   静态资源
//   /outs            成片输出（EditingCenter 使用）
// 新增后端挂载点时，务必同步这里。
const BACKEND = "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": { target: BACKEND, changeOrigin: true },
      "/health": { target: BACKEND, changeOrigin: true },
      "/media": { target: BACKEND, changeOrigin: true },
      "/thumbs": { target: BACKEND, changeOrigin: true },
      "/outs": { target: BACKEND, changeOrigin: true },
    },
  },
});
