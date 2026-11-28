/** @type {import('next').NextConfig} */
const API_BASE = process.env.BP_API_BASE || "http://localhost:8000";

const nextConfig = {
  output: "standalone",
  cacheComponents: true,
  reactStrictMode: true,
  experimental: {
    proxyTimeout: 600_000,
  },
  async rewrites() {
    return [
      { source: "/mcp", destination: `${API_BASE}/mcp` },
      {
        source: "/api/:path*",
        destination: `${API_BASE}/api/:path*`,
      },
    ];
  },
};

export default nextConfig;
