import type { MetadataRoute } from "next";

import { isPublicSignupEnabled } from "@/lib/exposure";
import { getSiteBaseUrl } from "@/lib/site-url";

const BASE_URL = getSiteBaseUrl();

export default function sitemap(): MetadataRoute.Sitemap {
  const publicSignupEnabled = isPublicSignupEnabled();
  return [
    {
      url: BASE_URL,
      lastModified: new Date(),
      changeFrequency: "weekly",
      priority: 1,
    },
    {
      url: `${BASE_URL}/login`,
      lastModified: new Date(),
      changeFrequency: "monthly",
      priority: 0.4,
    },
    ...(publicSignupEnabled
      ? [
          {
            url: `${BASE_URL}/signup`,
            lastModified: new Date(),
            changeFrequency: "monthly" as const,
            priority: 0.8,
          },
        ]
      : []),
    {
      url: `${BASE_URL}/inquiry`,
      lastModified: new Date(),
      changeFrequency: "monthly",
      priority: 0.7,
    },
  ];
}
