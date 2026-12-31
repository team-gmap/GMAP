import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Files for AI tools stay out of this public repo, so stop `next dev` from writing AGENTS.md.
  agentRules: false,
  experimental: {
    agentUpgrade: false,
  },
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
