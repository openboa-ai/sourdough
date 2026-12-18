import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "[::1]"]);

function resolveLoopbackTarget(rawTarget: string): string {
  const parsed = new URL(rawTarget);
  if (parsed.protocol !== "http:" || !LOOPBACK_HOSTS.has(parsed.hostname)) {
    throw new Error(`Refusing non-loopback SOURDOUGH_API_URL '${rawTarget}'.`);
  }
  return parsed.origin;
}

const target = resolveLoopbackTarget(process.env.SOURDOUGH_API_URL ?? "http://127.0.0.1:4310");
const proxy = {
  "/api": { target, changeOrigin: false },
  "/healthz": { target, changeOrigin: false },
};

export default defineConfig({
  plugins: [react()],
  server: { host: "127.0.0.1", port: 5173, strictPort: false, cors: false, proxy },
  preview: { host: "127.0.0.1", port: 4173, cors: false, proxy },
});
