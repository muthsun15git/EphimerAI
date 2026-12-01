import type { NextConfig } from "next";

// Static export: the build in /out is served by Caddy (Docker) or FastAPI
// (native), on the same origin as /api and /ws.
const nextConfig: NextConfig = {
  output: "export",
  trailingSlash: true,
  images: { unoptimized: true },
  reactStrictMode: true,
};

export default nextConfig;
