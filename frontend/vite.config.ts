import { defineConfig, loadEnv, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

// Production Content-Security-Policy. The access token lives in localStorage, so limiting
// where scripts may come from and where data may be sent is the main defence against XSS.
// Applied to builds only: the dev server relies on inline scripts for hot reloading.
// A relative VITE_API_URL ("/", "/backend") is same-origin and already covered by 'self'.
function apiConnectSource(apiUrl: string): string {
  return /^[a-z][a-z0-9+.-]*:/i.test(apiUrl) ? ` ${new URL(apiUrl).origin}` : "";
}

function contentSecurityPolicy(apiUrl: string): Plugin {
  const policy = [
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com",
    "img-src 'self' data:",
    `connect-src 'self'${apiConnectSource(apiUrl)}`,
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
  // Same fallback as main.tsx, so an explicitly empty value means same-origin in both.
  const apiUrl = env.VITE_API_URL ?? "http://localhost:8000";
  return { plugins: [react(), contentSecurityPolicy(apiUrl)], server: { port: 5173 } };
});
