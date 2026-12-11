import type { NextConfig } from "next";

// Tarayıcı API'ye aynı kökenden (/api) ulaşır: oturum çerezi httpOnly ve SameSite=Lax kalır.
const API_ORIGIN = process.env.API_ORIGIN ?? "http://127.0.0.1:8000";

const config: NextConfig = {
  poweredByHeader: false,
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${API_ORIGIN}/api/:path*` }];
  },
};

export default config;
