import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const ALLOWED_LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "[::1]"]);

function resolveLoopbackTarget(rawTarget: string): string {
  let parsed: URL;
  try {
    parsed = new URL(rawTarget);
  } catch {
    throw new Error(`Invalid SOURDOUGH_API_URL: '${rawTarget}'. Expected loopback http:// URL.`);
  }
  if (parsed.protocol !== "http:" || !ALLOWED_LOOPBACK_HOSTS.has(parsed.hostname)) {
    throw new Error(
      `Refusing non-loopback SOURDOUGH_API_URL '${rawTarget}'. Only http://127.0.0.1, http://localhost, or http://[::1] are permitted.`,
    );
  }
  return parsed.origin;
}

const target = resolveLoopbackTarget(process.env.SOURDOUGH_API_URL ?? "http://127.0.0.1:4310");

const proxy = {
  "/api": {
    target,
    changeOrigin: false,
  },
  "/healthz": {
    target,
    changeOrigin: false,
  },
};

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: false,
    cors: false,
    proxy,
  },
  preview: {
    host: "127.0.0.1",
    port: 4173,
    cors: false,
    proxy,
  },
});
