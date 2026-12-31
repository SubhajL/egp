import { afterEach, describe, expect, it } from "vitest";

import robots from "../../src/app/robots";
import sitemap from "../../src/app/sitemap";
import { isPublicSignupEnabled } from "../../src/lib/exposure";

describe("pilot exposure web helpers", () => {
  const originalEnv = process.env.NEXT_PUBLIC_EGP_PUBLIC_SIGNUP_ENABLED;

  afterEach(() => {
    if (originalEnv === undefined) {
      delete process.env.NEXT_PUBLIC_EGP_PUBLIC_SIGNUP_ENABLED;
    } else {
      process.env.NEXT_PUBLIC_EGP_PUBLIC_SIGNUP_ENABLED = originalEnv;
    }
  });

  it("defaults public signup to false (fail-closed)", () => {
    delete process.env.NEXT_PUBLIC_EGP_PUBLIC_SIGNUP_ENABLED;
    expect(isPublicSignupEnabled()).toBe(false);
    expect(isPublicSignupEnabled("")).toBe(false);
    expect(isPublicSignupEnabled("false")).toBe(false);
    expect(isPublicSignupEnabled("0")).toBe(false);
    expect(isPublicSignupEnabled("maybe")).toBe(false);
  });

  it("enables public signup only for explicit true values", () => {
    expect(isPublicSignupEnabled("true")).toBe(true);
    expect(isPublicSignupEnabled("TRUE")).toBe(true);
    expect(isPublicSignupEnabled("1")).toBe(true);
    expect(isPublicSignupEnabled("yes")).toBe(true);
    expect(isPublicSignupEnabled("on")).toBe(true);
  });

  it("disallows /signup in robots() and omits it from sitemap() by default", () => {
    delete process.env.NEXT_PUBLIC_EGP_PUBLIC_SIGNUP_ENABLED;
    const robotRules = robots();
    const firstRule = Array.isArray(robotRules.rules)
      ? robotRules.rules[0]
      : robotRules.rules;
    const allow = Array.isArray(firstRule.allow) ? firstRule.allow : [];
    const disallow = Array.isArray(firstRule.disallow) ? firstRule.disallow : [];

    expect(allow).not.toContain("/signup");
    expect(disallow).toContain("/signup");

    const sitemapUrls = sitemap().map((entry) => entry.url);
    expect(sitemapUrls.some((url) => url.endsWith("/signup"))).toBe(false);
  });

  it("allows /signup in robots() and includes it in sitemap() when explicitly enabled", () => {
    process.env.NEXT_PUBLIC_EGP_PUBLIC_SIGNUP_ENABLED = "true";
    const robotRules = robots();
    const firstRule = Array.isArray(robotRules.rules)
      ? robotRules.rules[0]
      : robotRules.rules;
    const allow = Array.isArray(firstRule.allow) ? firstRule.allow : [];
    const disallow = Array.isArray(firstRule.disallow) ? firstRule.disallow : [];

    expect(allow).toContain("/signup");
    expect(disallow).not.toContain("/signup");

    const sitemapUrls = sitemap().map((entry) => entry.url);
    expect(sitemapUrls.some((url) => url.endsWith("/signup"))).toBe(true);
  });
});
