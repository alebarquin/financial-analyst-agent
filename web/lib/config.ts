/** Public build-time configuration (NEXT_PUBLIC_* values are inlined by Next.js). */

export const API_URL = (process.env.NEXT_PUBLIC_API_URL ?? "").trim().replace(/\/+$/, "");

export const COGNITO_REGION = (process.env.NEXT_PUBLIC_COGNITO_REGION ?? "").trim();
export const COGNITO_CLIENT_ID = (process.env.NEXT_PUBLIC_COGNITO_CLIENT_ID ?? "").trim();

export const REPO_URL =
  (process.env.NEXT_PUBLIC_REPO_URL ?? "").trim() ||
  "https://github.com/alebarquin/financial-analyst-agent";

export const isApiConfigured = API_URL.length > 0;
export const isAuthConfigured = COGNITO_REGION.length > 0 && COGNITO_CLIENT_ID.length > 0;
