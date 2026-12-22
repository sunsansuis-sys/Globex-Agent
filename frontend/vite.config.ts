import { defineConfig } from "vite";
import {localizeJsx} from "./i18nPlugin";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [localizeJsx(),react()],
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes("node_modules")) return;
          if (/\/(?:@ag-ui|rxjs|zod|fast-json-patch)\//.test(id))
            return "agent";
          return "ui-vendor";
        },
      },
    },
  },
  server: {
    host: process.env.DEV_LOCAL_ADMIN==="1" || process.env.VITE_DEV_LOCAL_ADMIN==="1" ? "127.0.0.1" : "0.0.0.0",
    port: 5173,
    proxy: {
      "/commerce": {
        target: process.env.API_PROXY_TARGET ?? "http://127.0.0.1:8000",
        changeOrigin: false,
        xfwd: process.env.DEV_LOCAL_ADMIN!=="1" && process.env.VITE_DEV_LOCAL_ADMIN!=="1",
        ws: true,
      },
      "/health": {
        target: process.env.API_PROXY_TARGET ?? "http://127.0.0.1:8000",
        changeOrigin: true,
      },
    },
  },
});
