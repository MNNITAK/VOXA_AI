/**
 * Whether this deployment checks who is signed in.
 *
 * Always, except under `next dev` with no Clerk keys, so the dashboard can be
 * worked on without a Clerk account. The control plane makes the same
 * exception (`AUTH_PROVIDER=none`, development only) and refuses the request
 * otherwise, so a mistake here does not expose data.
 */
export const authRequired =
  process.env.NODE_ENV !== "development" ||
  Boolean(process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY && process.env.CLERK_SECRET_KEY);
