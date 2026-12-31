const TRUE_VALUES = new Set(["1", "true", "yes", "on"]);

export function isPublicSignupEnabled(configured?: string): boolean {
  const raw =
    configured !== undefined
      ? configured
      : typeof process !== "undefined"
        ? process.env.NEXT_PUBLIC_EGP_PUBLIC_SIGNUP_ENABLED
        : undefined;
  if (!raw) {
    return false;
  }
  return TRUE_VALUES.has(raw.trim().toLowerCase());
}
