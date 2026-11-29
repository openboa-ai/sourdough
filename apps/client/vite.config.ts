import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "dist",
    emptyOutDir: true,
    sourcemap: false,
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            {
              name: "react-vendor",
              test: /node_modules\/(react|react-dom|scheduler)\//,
              priority: 30,
            },
            {
              name: "ui-sdk-vendor",
              test: /node_modules\/@ui-sdk\//,
              priority: 20,
            },
            {
              name: "yogurt-vendor",
              test: /node_modules\/@openboa\/yogurt\//,
              priority: 10,
              maxSize: 350_000,
            },
          ],
        },
      },
    },
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
  },
});
