import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  base: '/mutark/docs/',
  plugins: [react()],
  build: {
    outDir: 'dist/mutark/docs',
    emptyOutDir: true,
    sourcemap: false,
  },
})
