import { defineConfig, loadEnv, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

// Production Content-Security-Policy. The access token lives in localStorage, so limiting
// where scripts may come from and where data may be sent is the main defence against XSS.
// Applied to builds only: the dev server relies on inline scripts for hot reloading.
function contentSecurityPolicy(apiUrl: string): Plugin {
  const apiOrigin = new URL(apiUrl).origin;
  const policy = [
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com",
    "img-src 'self' data:",
    `connect-src 'self' ${apiOrigin}`,
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
  ].join("; ");
  return {
    name: "mosaic-content-security-policy",
    apply: "build",
    transformIndexHtml: () => [
      { tag: "meta", attrs: { "http-equiv": "Content-Security-Policy", content: policy }, injectTo: "head-prepend" },
    ],
  };
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, ".", "VITE_");
  const apiUrl = env.VITE_API_URL || "http://localhost:8000";
  return { plugins: [react(), contentSecurityPolicy(apiUrl)], server: { port: 5173 } };
});
