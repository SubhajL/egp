import { spawn, type ChildProcess } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";

import { expect, test } from "@playwright/test";

const REPO_ROOT = path.resolve(__dirname, "../../../..");
const LAUNCHER_SCRIPT = path.join(REPO_ROOT, "tests", "support", "cookie_origin_api.py");
const TRUSTED_ORIGIN = "http://127.0.0.1:3100";
const OWNER_EMAIL = "owner@acme.example";
const OWNER_PASSWORD = "correct horse battery staple";
const TENANT_SLUG = "acme-intelligence";

interface RequestObservation {
  method: string;
  path: string;
  origin: string | null;
  has_session_cookie: boolean;
  status_code: number;
  error_code: string | null;
  has_acao: boolean;
}

interface MfaState {
  has_mfa_secret: boolean;
  mfa_enabled: boolean;
}

async function allocateEphemeralPort(): Promise<number> {
  return await new Promise<number>((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      if (!address || typeof address === "string") {
        server.close();
        reject(new Error("failed to allocate ephemeral TCP port"));
        return;
      }
      const { port } = address;
      server.close((err) => {
        if (err) reject(err);
        else resolve(port);
      });
    });
  });
}

function resolvePythonBin(): string {
  const configured = process.env.EGP_PYTHON_BIN?.trim();
  const candidate = configured || path.join(REPO_ROOT, ".venv", "bin", "python");
  if (!fs.existsSync(candidate)) {
    throw new Error(
      `PR-1D real-API browser test requires Python venv at ${candidate} ` +
        "(run uv sync --frozen --all-packages --all-extras or set EGP_PYTHON_BIN).",
    );
  }
  return candidate;
}

async function waitForApiReady(apiOrigin: string, child: ChildProcess, stderrChunks: string[]): Promise<void> {
  const deadline = Date.now() + 20_000;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(
        `Real API launcher exited early with code ${child.exitCode}:\n${stderrChunks.join("")}`,
      );
    }
    try {
      const res = await fetch(`${apiOrigin}/health`);
      if (res.ok) return;
    } catch {
      // Server still booting.
    }
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  throw new Error(
    `Timed out waiting for real API at ${apiOrigin}/health:\n${stderrChunks.join("")}`,
  );
}

async function stopChildProcess(child: ChildProcess | null): Promise<void> {
  if (!child || child.exitCode !== null) return;
  child.kill("SIGTERM");
  await new Promise<void>((resolve) => {
    const timer = setTimeout(() => {
      if (child.exitCode === null) child.kill("SIGKILL");
      resolve();
    }, 5_000);
    child.once("exit", () => {
      clearTimeout(timer);
      resolve();
    });
  });
}

async function startHostileOriginServer(apiOrigin: string): Promise<{
  server: http.Server;
  origin: string;
}> {
  const port = await allocateEphemeralPort();
  const server = http.createServer((req, res) => {
    if (req.url === "/sandbox-null-origin") {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      res.end(`<!doctype html>
<html>
<body>
  <iframe
    id="sandbox-frame"
    sandbox="allow-scripts allow-forms"
    srcdoc="<!doctype html><html><body><script>
      fetch('${apiOrigin}/v1/auth/logout', {
        method: 'POST',
        mode: 'no-cors',
        credentials: 'include'
      }).finally(() => { window.parent.postMessage('sandbox-done', '*'); });
    </script></body></html>"
  ></iframe>
</body>
</html>`);
      return;
    }

    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(`<!doctype html>
<html>
<body>
  <h1>Hostile Cross-Origin Attacker Page</h1>
  <iframe name="logout-sink" style="display:none"></iframe>
  <form
    id="logout-csrf-form"
    method="POST"
    action="${apiOrigin}/v1/auth/logout"
    target="logout-sink"
  ></form>
  <button id="run-mfa-csrf" type="button">Run MFA CSRF</button>
  <button id="run-logout-csrf" type="button">Run Logout CSRF</button>
  <script>
    document.getElementById('run-mfa-csrf').addEventListener('click', () => {
      fetch('${apiOrigin}/v1/auth/mfa/setup', {
        method: 'POST',
        mode: 'no-cors',
        credentials: 'include'
      }).catch(() => {});
    });
    document.getElementById('run-logout-csrf').addEventListener('click', () => {
      document.getElementById('logout-csrf-form').submit();
    });
  </script>
</body>
</html>`);
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, "127.0.0.1", () => resolve());
  });

  return { server, origin: `http://127.0.0.1:${port}` };
}

test.describe("PR-1D real-API cookie request-origin CSRF enforcement", () => {
  let apiChild: ChildProcess | null = null;
  let hostileServer: http.Server | null = null;
  let tempDir: string | null = null;
  let apiOrigin = "";
  let hostileOrigin = "";

  test.beforeEach(async () => {
    const pythonBin = resolvePythonBin();
    expect(fs.existsSync(LAUNCHER_SCRIPT)).toBeTruthy();

    tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "egp-pr1d-browser-csrf-"));
    const apiPort = await allocateEphemeralPort();
    apiOrigin = `http://127.0.0.1:${apiPort}`;

    const stderrChunks: string[] = [];
    const childEnv: NodeJS.ProcessEnv = {
      ...process.env,
      EGP_SESSION_COOKIE_SECURE: "false",
      EGP_SESSION_COOKIE_SAMESITE: "lax",
    };
    delete childEnv.EGP_WEB_ALLOWED_ORIGINS;
    delete childEnv.EGP_WEB_ALLOW_ORIGIN_REGEX;

    apiChild = spawn(
      pythonBin,
      [
        LAUNCHER_SCRIPT,
        "--host",
        "127.0.0.1",
        "--port",
        String(apiPort),
        "--work-dir",
        tempDir,
        "--trusted-origin",
        TRUSTED_ORIGIN,
      ],
      { cwd: REPO_ROOT, env: childEnv, stdio: ["ignore", "pipe", "pipe"] },
    );
    apiChild.stderr?.on("data", (chunk: Buffer) => {
      stderrChunks.push(chunk.toString("utf-8"));
    });

    await waitForApiReady(apiOrigin, apiChild, stderrChunks);
    const hostile = await startHostileOriginServer(apiOrigin);
    hostileServer = hostile.server;
    hostileOrigin = hostile.origin;
  });

  test.afterEach(async () => {
    if (hostileServer) {
      await new Promise<void>((resolve) => hostileServer?.close(() => resolve()));
      hostileServer = null;
    }
    await stopChildProcess(apiChild);
    apiChild = null;
    if (tempDir) {
      fs.rmSync(tempDir, { recursive: true, force: true });
      tempDir = null;
    }
  });

  test("rejects hostile same-site origin and null-origin CSRF while preserving trusted cookie flows", async ({
    page,
  }) => {
    // 1. Navigate to the real trusted Next.js origin and log in against the real FastAPI server.
    await page.goto(`${TRUSTED_ORIGIN}/login`);

    const loginResult = await page.evaluate(
      async ({ apiUrl, tenantSlug, email, password }) => {
        const res = await fetch(`${apiUrl}/v1/auth/login`, {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ tenant_slug: tenantSlug, email, password }),
        });
        return { status: res.status, body: await res.json() };
      },
      {
        apiUrl: apiOrigin,
        tenantSlug: TENANT_SLUG,
        email: OWNER_EMAIL,
        password: OWNER_PASSWORD,
      },
    );
    expect(loginResult.status).toBe(200);
    expect(loginResult.body.user.email).toBe(OWNER_EMAIL);

    // Verify HttpOnly SameSite=Lax cookie is stored in Chromium for the API host.
    const cookies = await page.context().cookies(apiOrigin);
    const sessionCookie = cookies.find((cookie) => cookie.name === "egp_session");
    expect(sessionCookie).toBeDefined();
    expect(sessionCookie?.httpOnly).toBe(true);
    expect(sessionCookie?.sameSite).toBe("Lax");

    // Verify trusted cookie-authenticated unsafe mutation creates a disabled profile (201 Created).
    const trustedMutation = await page.evaluate(async (apiUrl) => {
      const createRes = await fetch(`${apiUrl}/v1/rules/profiles`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: "Trusted Browser Profile",
          keywords: ["solar"],
          enabled_by_user: false,
        }),
      });
      const listRes = await fetch(`${apiUrl}/v1/rules`, { credentials: "include" });
      return {
        createStatus: createRes.status,
        listStatus: listRes.status,
        profiles: (await listRes.json()).profiles as Array<{ name: string }>,
      };
    }, apiOrigin);
    expect(trustedMutation.createStatus).toBe(201);
    expect(trustedMutation.listStatus).toBe(200);
    expect(trustedMutation.profiles.map((p) => p.name)).toEqual(["Trusted Browser Profile"]);

    // 2. Navigate to the hostile same-site cross-origin attacker page (127.0.0.1:<hostilePort>).
    // Because both share loopback host 127.0.0.1, Chromium attaches the SameSite=Lax cookie.
    await page.goto(hostileOrigin);

    // 2a. CORS-simple no-cors POST to /v1/auth/mfa/setup (no preflight!).
    const mfaResponsePromise = page.waitForResponse(
      (res) => res.url() === `${apiOrigin}/v1/auth/mfa/setup` && res.request().method() === "POST",
    );
    await page.click("#run-mfa-csrf");
    const mfaResponse = await mfaResponsePromise;
    expect(mfaResponse.status()).toBe(403);
    expect(mfaResponse.headers()["access-control-allow-origin"]).toBeUndefined();

    // 2b. Classic HTML <form method="POST"> CSRF to /v1/auth/logout.
    const logoutFormResponsePromise = page.waitForResponse(
      (res) => res.url() === `${apiOrigin}/v1/auth/logout` && res.request().method() === "POST",
    );
    await page.click("#run-logout-csrf");
    const logoutFormResponse = await logoutFormResponsePromise;
    expect(logoutFormResponse.status()).toBe(403);
    expect(logoutFormResponse.headers()["access-control-allow-origin"]).toBeUndefined();

    // Confirm via test-only API observer that BOTH hostile requests actually delivered the session
    // cookie at the real API boundary and were rejected with untrusted_request_origin.
    const obsRes = await fetch(`${apiOrigin}/__test/observations`);
    expect(obsRes.ok).toBe(true);
    const { observations } = (await obsRes.json()) as { observations: RequestObservation[] };

    const hostileMfaObs = observations.find(
      (o) => o.method === "POST" && o.path === "/v1/auth/mfa/setup" && o.origin === hostileOrigin,
    );
    expect(hostileMfaObs).toBeDefined();
    expect(hostileMfaObs?.has_session_cookie).toBe(true);
    expect(hostileMfaObs?.status_code).toBe(403);
    expect(hostileMfaObs?.error_code).toBe("untrusted_request_origin");
    expect(hostileMfaObs?.has_acao).toBe(false);

    const hostileLogoutObs = observations.find(
      (o) => o.method === "POST" && o.path === "/v1/auth/logout" && o.origin === hostileOrigin,
    );
    expect(hostileLogoutObs).toBeDefined();
    expect(hostileLogoutObs?.has_session_cookie).toBe(true);
    expect(hostileLogoutObs?.status_code).toBe(403);
    expect(hostileLogoutObs?.error_code).toBe("untrusted_request_origin");
    expect(hostileLogoutObs?.has_acao).toBe(false);

    // Confirm MFA secret was NOT written in DB (non-vacuous check against setup_mfa side effect).
    const mfaStateRes = await fetch(`${apiOrigin}/__test/mfa-state`);
    expect(mfaStateRes.ok).toBe(true);
    const mfaState = (await mfaStateRes.json()) as MfaState;
    expect(mfaState).toEqual({ has_mfa_secret: false, mfa_enabled: false });

    // 3. Sandboxed iframe sending Origin: null -> rejected 403.
    const nullOriginLogoutPromise = page.waitForResponse(
      (res) => res.url() === `${apiOrigin}/v1/auth/logout` && res.request().method() === "POST",
    );
    await page.goto(`${hostileOrigin}/sandbox-null-origin`);
    const nullOriginLogout = await nullOriginLogoutPromise;
    expect(nullOriginLogout.status()).toBe(403);
    expect(nullOriginLogout.headers()["access-control-allow-origin"]).toBeUndefined();

    const obsAfterNullRes = await fetch(`${apiOrigin}/__test/observations`);
    const { observations: obsAfterNull } = (await obsAfterNullRes.json()) as {
      observations: RequestObservation[];
    };
    const nullOriginObs = obsAfterNull.find(
      (o) => o.method === "POST" && o.path === "/v1/auth/logout" && o.origin === "null",
    );
    expect(nullOriginObs).toBeDefined();
    expect(nullOriginObs?.status_code).toBe(403);
    expect(nullOriginObs?.error_code).toBe("untrusted_request_origin");
    expect(nullOriginObs?.has_acao).toBe(false);

    // 4. Return to trusted origin: session must still be valid (hostile logouts were blocked),
    // and trusted logout must cleanly revoke it.
    await page.goto(`${TRUSTED_ORIGIN}/login`);
    const postAttackCheck = await page.evaluate(async (apiUrl) => {
      const meBefore = await fetch(`${apiUrl}/v1/me`, { credentials: "include" });
      const logoutRes = await fetch(`${apiUrl}/v1/auth/logout`, {
        method: "POST",
        credentials: "include",
      });
      const meAfter = await fetch(`${apiUrl}/v1/me`, { credentials: "include" });
      return {
        meBeforeStatus: meBefore.status,
        logoutStatus: logoutRes.status,
        meAfterStatus: meAfter.status,
      };
    }, apiOrigin);
    expect(postAttackCheck.meBeforeStatus).toBe(200);
    expect(postAttackCheck.logoutStatus).toBe(204);
    expect(postAttackCheck.meAfterStatus).toBe(401);
  });
});
