import type { NextConfig } from "next";
import { PHASE_DEVELOPMENT_SERVER } from "next/constants";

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

// Local development only: forward /v1 to API Gateway, so the browser makes no cross-origin requests.
const developmentConfig: NextConfig = {
  ...nextConfig,
  // Away from the Send button at the bottom of the chat page.
  devIndicators: { position: "top-right" },
  async rewrites() {
    return [
      {
        source: "/v1/:path*",
        destination: `${process.env.API_URL}/v1/:path*`,
      },
    ];
  },
};

// `npm run build`: write the site to out/ as plain files, for S3. This cannot be combined with rewrites.
const productionConfig: NextConfig = {
  ...nextConfig,
  output: "export",
};

export default function config(phase: string): NextConfig {
  if (phase === PHASE_DEVELOPMENT_SERVER) {
    return developmentConfig;
  }
  return productionConfig;
}
