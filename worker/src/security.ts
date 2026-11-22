import { timingSafeEqual } from "node:crypto";

/**
 * Constant-time secret verification using SHA-256 digests and timingSafeEqual.
 * Hashing to a fixed 32-byte buffer prevents length-leaking side channels.
 */
export async function verifySecret(
  provided: string | null | undefined,
  expected: string | undefined,
): Promise<boolean> {
  const a = (provided ?? "").trim();
  const b = (expected ?? "").trim();
  if (!a || !b) {
    return false;
  }

  const encoder = new TextEncoder();
  const [digestA, digestB] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(a)),
    crypto.subtle.digest("SHA-256", encoder.encode(b)),
  ]);

  return timingSafeEqual(new Uint8Array(digestA), new Uint8Array(digestB));
}
