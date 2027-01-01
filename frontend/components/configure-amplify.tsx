"use client";

import { Amplify } from "aws-amplify";

// No `ssr: true`: it keeps the tokens in cookies, and the browser would then send all of them, the refresh token
// included, with every /v1 request. Only the browser needs them, so they stay in localStorage, the default.
Amplify.configure({
  Auth: {
    Cognito: {
      userPoolId: process.env.NEXT_PUBLIC_USER_POOL_ID!,
      userPoolClientId: process.env.NEXT_PUBLIC_USER_POOL_CLIENT_ID!,
    },
  },
});

// Shows nothing. The root layout renders it so that Amplify is configured on every page.
export default function ConfigureAmplify() {
  return null;
}
