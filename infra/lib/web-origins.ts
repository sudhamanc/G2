/**
 * Public addresses of the hosted web apps (add-web-hosting, ADR-0048).
 *
 * CloudFront assigns them when the distributions are first created. They are
 * constants because the sign-in client and the documents bucket need them, and
 * the hosting stack already depends on both stacks: a reference would be a cycle.
 * If a distribution is ever recreated, copy the new addresses from the
 * `Galaxy-dev-WebHosting` outputs and release again. The smoke test compares them.
 */
export const STUDIO_ORIGIN: string | null = 'https://d3ilccxboutahx.cloudfront.net';
export const PORTAL_ORIGIN: string | null = 'https://d1c89ifg7dyng9.cloudfront.net';

export const webOrigins = (...origins: (string | null)[]): string[] =>
  origins.filter((o): o is string => o !== null);
