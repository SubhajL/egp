import type { MetadataRoute } from "next";

import { isPublicSignupEnabled } from "@/lib/exposure";
import { getSiteBaseUrl } from "@/lib/site-url";

const BASE_URL = getSiteBaseUrl();

export default function robots(): MetadataRoute.Robots {
  const publicSignupEnabled = isPublicSignupEnabled();
  const allow = publicSignupEnabled
    ? ["/", "/login", "/signup", "/forgot-password"]
    : ["/", "/login", "/forgot-password"];
  const disallow = [
    ...(publicSignupEnabled ? [] : ["/signup"]),
    "/dashboard",
    "/projects",
    "/runs",
    "/rules",
    "/billing",
    "/security",
    "/admin",
    "/invite",
    "/reset-password",
    "/verify-email",
    "/api/",
  ];

  return {
    rules: [
      {
        userAgent: "*",
        allow,
        disallow,
      },
    ],
    sitemap: `${BASE_URL}/sitemap.xml`,
    host: BASE_URL,
  };
}
