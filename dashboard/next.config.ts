import path from "node:path";
import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Pin the workspace root. Without this Next walks up looking for a lockfile
  // and can settle on the user's home directory, which breaks path resolution.
  turbopack: {
    root: path.resolve(__dirname),
  },
  // Standalone output keeps the Docker image small (no node_modules copy).
  output: "standalone",
  poweredByHeader: false,
  reactStrictMode: true,
};

export default nextConfig;
