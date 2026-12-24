import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  // file:// 加载时资源必须相对路径，否则 Electron 里 index.html 引用的
  // /assets/... 会解析到磁盘根目录导致页面空白
  base: './',
  plugins: [react()],
  server: {
    port: 5273,
    strictPort: true,
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    chunkSizeWarningLimit: 2200,
    rollupOptions: {
      onwarn(warning, warn) {
        if (warning.code === 'INEFFECTIVE_DYNAMIC_IMPORT') return
        warn(warning)
      },
    },
  },
})
