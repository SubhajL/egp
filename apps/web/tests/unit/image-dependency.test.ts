import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { describe, expect, it } from "vitest";
import sharp from "sharp";

const require = createRequire(import.meta.url);

function readInstalledSharpVersion(): string {
  let dir = path.dirname(require.resolve("sharp"));
  for (let i = 0; i < 4; i += 1) {
    const candidate = path.join(dir, "package.json");
    try {
      const parsed = JSON.parse(readFileSync(candidate, "utf8")) as {
        name?: string;
        version?: string;
      };
      if (parsed.name === "sharp" && parsed.version) {
        return parsed.version;
      }
    } catch {
      // walk up to package root
    }
    dir = path.dirname(dir);
  }
  throw new Error("Unable to locate installed sharp package.json");
}

function parseSemver(version: string): [number, number, number] {
  const match = /^(\d+)\.(\d+)\.(\d+)(?:-.+)?$/.exec(version.trim());
  if (!match) {
    throw new Error(`Unexpected sharp version format: ${version}`);
  }
  return [Number(match[1]), Number(match[2]), Number(match[3])];
}

function isAtLeast(version: string, floor: [number, number, number]): boolean {
  const [major, minor, patch] = parseSemver(version);
  if (major !== floor[0]) return major > floor[0];
  if (minor !== floor[1]) return minor > floor[1];
  return patch >= floor[2] && !version.includes("-");
}

describe("sharp native image dependency", () => {
  it("resolves a patched non-prerelease sharp version (>= 0.35.5)", () => {
    const version = readInstalledSharpVersion();
    expect(isAtLeast(version, [0, 35, 5]), `installed sharp=${version}`).toBe(true);
  });

  it("loads the platform-native sharp binding and round-trips RGB PNG pixels", async () => {
    const image = sharp({
      create: {
        width: 2,
        height: 3,
        channels: 3,
        background: { r: 20, g: 40, b: 60 },
      },
    });
    const png = await image.png().toBuffer();
    expect(await sharp(png).metadata()).toEqual(
      expect.objectContaining({
        format: "png",
        width: 2,
        height: 3,
      }),
    );
    expect(await sharp(png).removeAlpha().raw().toBuffer()).toEqual(
      Buffer.from(Array.from({ length: 6 }, () => [20, 40, 60]).flat()),
    );
  });

  it("round-trips RGBA PNG pixels with alpha channel intact", async () => {
    const image = sharp({
      create: {
        width: 2,
        height: 2,
        channels: 4,
        background: { r: 10, g: 20, b: 30, alpha: 0.5 },
      },
    });
    const png = await image.png().toBuffer();
    expect(await sharp(png).metadata()).toEqual(
      expect.objectContaining({
        format: "png",
        width: 2,
        height: 2,
        channels: 4,
      }),
    );
    const raw = await sharp(png).ensureAlpha().raw().toBuffer();
    expect(raw.length).toBe(16);
    expect(raw[0]).toBe(10);
    expect(raw[1]).toBe(20);
    expect(raw[2]).toBe(30);
    expect(raw[3]).toBeGreaterThan(120);
    expect(raw[3]).toBeLessThan(135);
  });
});
