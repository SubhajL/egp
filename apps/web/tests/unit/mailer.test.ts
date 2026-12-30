import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import tls from "node:tls";
import { NextRequest } from "next/server";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import nodemailer from "nodemailer";
import type StreamTransport from "nodemailer/lib/stream-transport";
import { POST } from "../../src/app/api/inquiry/route";
import {
  INQUIRY_LIMITS,
  InquiryValidationError,
  SmtpConfigurationError,
  __testOnlySendInquiryNotification,
  sendInquiryNotification,
  type InquiryData,
} from "../../src/lib/mailer";

interface EphemeralPki {
  dir: string;
  caCert: string;
  trustedLocalhost: { key: string; cert: string };
  trustedWrongHost: { key: string; cert: string };
  selfSignedUntrusted: { key: string; cert: string };
}

function generateEphemeralPki(): EphemeralPki {
  const dir = mkdtempSync(path.join(os.tmpdir(), "egp-web-smtp-pki-"));
  const run = (args: string[]) =>
    execFileSync("openssl", args, { cwd: dir, stdio: ["ignore", "pipe", "pipe"] });

  const caKeyPath = path.join(dir, "ca.key");
  const caCertPath = path.join(dir, "ca.crt");
  run([
    "req",
    "-x509",
    "-newkey",
    "rsa:2048",
    "-nodes",
    "-keyout",
    caKeyPath,
    "-out",
    caCertPath,
    "-days",
    "2",
    "-subj",
    "/CN=EGP Test Root CA",
    "-addext",
    "basicConstraints=critical,CA:TRUE",
    "-addext",
    "keyUsage=critical,keyCertSign,cRLSign",
  ]);

  const signServer = (name: string, cn: string, san: string) => {
    const keyPath = path.join(dir, `${name}.key`);
    const csrPath = path.join(dir, `${name}.csr`);
    const certPath = path.join(dir, `${name}.crt`);
    const extPath = path.join(dir, `${name}.ext`);
    writeFileSync(
      extPath,
      [
        "basicConstraints=CA:FALSE",
        "keyUsage=critical,digitalSignature,keyEncipherment",
        "extendedKeyUsage=serverAuth",
        `subjectAltName=${san}`,
      ].join("\n"),
    );
    run([
      "req",
      "-newkey",
      "rsa:2048",
      "-nodes",
      "-keyout",
      keyPath,
      "-out",
      csrPath,
      "-subj",
      `/CN=${cn}`,
    ]);
    run([
      "x509",
      "-req",
      "-in",
      csrPath,
      "-CA",
      caCertPath,
      "-CAkey",
      caKeyPath,
      "-CAcreateserial",
      "-out",
      certPath,
      "-days",
      "2",
      "-extfile",
      extPath,
    ]);
    return {
      key: readFileSync(keyPath, "utf8"),
      cert: readFileSync(certPath, "utf8"),
    };
  };

  const selfKeyPath = path.join(dir, "untrusted.key");
  const selfCertPath = path.join(dir, "untrusted.crt");
  run([
    "req",
    "-x509",
    "-newkey",
    "rsa:2048",
    "-nodes",
    "-keyout",
    selfKeyPath,
    "-out",
    selfCertPath,
    "-days",
    "2",
    "-subj",
    "/CN=localhost",
    "-addext",
    "subjectAltName=DNS:localhost,IP:127.0.0.1",
  ]);

  return {
    dir,
    caCert: readFileSync(caCertPath, "utf8"),
    trustedLocalhost: signServer("localhost", "localhost", "DNS:localhost,IP:127.0.0.1"),
    trustedWrongHost: signServer("wrong", "wrong-host.invalid", "DNS:wrong-host.invalid"),
    selfSignedUntrusted: {
      key: readFileSync(selfKeyPath, "utf8"),
      cert: readFileSync(selfCertPath, "utf8"),
    },
  };
}

type LocalSmtpMode =
  | "starttls_ok"
  | "implicit_tls_ok"
  | "no_starttls"
  | "starttls_fail_454"
  | "stall_greeting"
  | "stall_after_auth";

interface CapturedMail {
  tlsActive: boolean;
  mailFrom: string;
  rcptTo: string[];
  data: string;
}

interface LocalSmtpFixture {
  port: number;
  events: string[];
  plaintextAuthSeen: boolean;
  plaintextMailSeen: boolean;
  tlsEstablishedCount: number;
  received: CapturedMail[];
  close: () => Promise<void>;
}

async function startLocalSmtp(
  mode: LocalSmtpMode,
  certPair?: { key: string; cert: string },
): Promise<LocalSmtpFixture> {
  const events: string[] = [];
  const received: CapturedMail[] = [];
  const sockets = new Set<net.Socket>();
  let plaintextAuthSeen = false;
  let plaintextMailSeen = false;
  let tlsEstablishedCount = 0;

  const attachProtocol = (initialSocket: net.Socket, initialTls: boolean) => {
    sockets.add(initialSocket);
    initialSocket.on("close", () => sockets.delete(initialSocket));
    initialSocket.on("error", () => {});

    if (mode === "stall_greeting") {
      events.push("STALL_GREETING");
      return;
    }

    let sock: net.Socket = initialSocket;
    let isTls = initialTls;
    if (isTls) {
      tlsEstablishedCount += 1;
      events.push("TLS_OK");
    }

    let buffer = "";
    let inData = false;
    let dataLines: string[] = [];
    let currentFrom = "";
    let currentRcpts: string[] = [];

    const writeLine = (line: string) => {
      if (!sock.destroyed) {
        sock.write(`${line}\r\n`);
      }
    };

    const handleLine = (rawLine: string) => {
      if (inData) {
        if (rawLine === ".") {
          inData = false;
          received.push({
            tlsActive: isTls,
            mailFrom: currentFrom,
            rcptTo: [...currentRcpts],
            data: dataLines.join("\r\n"),
          });
          dataLines = [];
          events.push(isTls ? "DATA_TLS" : "DATA_PLAIN");
          if (mode === "stall_after_auth") {
            events.push("STALL_DATA");
            return;
          }
          writeLine("250 2.0.0 Ok");
        } else {
          dataLines.push(rawLine.startsWith("..") ? rawLine.slice(1) : rawLine);
        }
        return;
      }

      const upper = rawLine.toUpperCase();
      if (upper.startsWith("EHLO ") || upper.startsWith("HELO ")) {
        events.push(isTls ? "EHLO_TLS" : "EHLO_PLAIN");
        writeLine("250-localhost");
        if (!isTls && (mode === "starttls_ok" || mode === "starttls_fail_454" || mode === "stall_after_auth")) {
          writeLine("250-STARTTLS");
        }
        writeLine("250 AUTH PLAIN LOGIN");
        return;
      }

      if (upper === "STARTTLS") {
        events.push("STARTTLS_CMD");
        if (mode === "starttls_fail_454") {
          writeLine("454 4.7.0 TLS not available");
          return;
        }
        if (!certPair) {
          writeLine("454 4.7.0 No cert");
          return;
        }
        writeLine("220 2.0.0 Ready to start TLS");
        sock.removeAllListeners("data");
        const tlsSocket = new tls.TLSSocket(sock, {
          isServer: true,
          key: certPair.key,
          cert: certPair.cert,
        });
        sockets.add(tlsSocket);
        tlsSocket.on("close", () => sockets.delete(tlsSocket));
        tlsSocket.on("error", () => {
          events.push("TLS_HANDSHAKE_ERROR");
        });
        tlsSocket.on("secure", () => {
          isTls = true;
          tlsEstablishedCount += 1;
          events.push("TLS_OK");
        });
        sock = tlsSocket;
        buffer = "";
        sock.on("data", onData);
        return;
      }

      if (upper.startsWith("AUTH ")) {
        if (!isTls) plaintextAuthSeen = true;
        events.push(isTls ? "AUTH_TLS" : "AUTH_PLAIN");
        writeLine("235 2.7.0 Authentication successful");
        return;
      }

      if (upper.startsWith("MAIL FROM:")) {
        if (!isTls) plaintextMailSeen = true;
        events.push(isTls ? "MAIL_TLS" : "MAIL_PLAIN");
        currentFrom = rawLine.slice("MAIL FROM:".length).trim();
        currentRcpts = [];
        writeLine("250 2.1.0 Ok");
        return;
      }

      if (upper.startsWith("RCPT TO:")) {
        if (!isTls) plaintextMailSeen = true;
        currentRcpts.push(rawLine.slice("RCPT TO:".length).trim());
        writeLine("250 2.1.5 Ok");
        return;
      }

      if (upper === "DATA") {
        if (!isTls) plaintextMailSeen = true;
        inData = true;
        dataLines = [];
        writeLine("354 End data with <CR><LF>.<CR><LF>");
        return;
      }

      if (upper === "RSET" || upper === "NOOP") {
        writeLine("250 Ok");
        return;
      }

      if (upper === "QUIT") {
        events.push("QUIT");
        writeLine("221 2.0.0 Bye");
        sock.end();
        return;
      }

      writeLine("502 Command not implemented");
    };

    const onData = (chunk: Buffer | string) => {
      buffer += typeof chunk === "string" ? chunk : chunk.toString("utf8");
      while (buffer.includes("\r\n")) {
        const idx = buffer.indexOf("\r\n");
        const line = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        handleLine(line);
      }
    };

    sock.on("data", onData);
    writeLine("220 localhost ESMTP test");
  };

  const server =
    mode === "implicit_tls_ok"
      ? tls.createServer(
          {
            key: certPair!.key,
            cert: certPair!.cert,
          },
          (tlsSock) => attachProtocol(tlsSock, true),
        )
      : net.createServer((sock) => attachProtocol(sock, false));

  await new Promise<void>((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve());
  });
  const addr = server.address() as net.AddressInfo;

  return {
    port: addr.port,
    get events() {
      return events;
    },
    get plaintextAuthSeen() {
      return plaintextAuthSeen;
    },
    get plaintextMailSeen() {
      return plaintextMailSeen;
    },
    get tlsEstablishedCount() {
      return tlsEstablishedCount;
    },
    get received() {
      return received;
    },
    close: async () => {
      for (const s of sockets) {
        s.destroy();
      }
      await new Promise<void>((resolve) => server.close(() => resolve()));
    },
  };
}

const VALID_INQUIRY: InquiryData = {
  services: "proposal",
  packageSize: "small",
  projectRef: "68012345678",
  companyName: "Acme & Co <Test>",
  contactName: 'ผู้ทดสอบ "แอดมิน"',
  email: "submitter@example.com",
  phone: "0812345678",
  notes: "บรรทัด 1\n<script>alert('xss')</script>",
  fileCount: 2,
};

function streamMailer() {
  const transport = nodemailer.createTransport({
    streamTransport: true,
    buffer: true,
    newline: "unix",
  });
  const send = vi.spyOn(transport, "sendMail");
  const create = vi.spyOn(nodemailer, "createTransport").mockReturnValue(transport);
  return { create, send };
}

async function collectMessages(send: ReturnType<typeof streamMailer>["send"]) {
  return Promise.all(
    send.mock.results.map(async (result) => (await result.value) as StreamTransport.SentMessageInfo),
  );
}

let pki: EphemeralPki;

beforeAll(() => {
  pki = generateEphemeralPki();
});

afterAll(() => {
  rmSync(pki.dir, { recursive: true, force: true });
});

beforeEach(() => {
  vi.stubEnv("EGP_SMTP_HOST", "smtp.example.invalid");
  vi.stubEnv("EGP_SMTP_PORT", "587");
  vi.stubEnv("EGP_SMTP_USERNAME", "sender@example.com");
  vi.stubEnv("EGP_SMTP_PASSWORD", "fixture-only-password");
  vi.stubEnv("EGP_SMTP_FROM", "e-GP <sender@example.com>");
  vi.stubEnv("EGP_SMTP_USE_TLS", "true");
  vi.stubEnv("OPS_EMAIL", "ops@example.com");
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
});

describe("web inquiry mailer security and compatibility (PR-1C + PR-1E)", () => {
  it("enforces verified TLS, requireTLS, disabled file/URL access, and bounded timeouts", async () => {
    const { create } = streamMailer();
    await sendInquiryNotification({
      ...VALID_INQUIRY,
      companyName: "Fixture Company",
      contactName: "ผู้ทดสอบ",
      notes: "Fixture notes",
    });
    expect(create).toHaveBeenCalledWith(
      expect.objectContaining({
        host: "smtp.example.invalid",
        port: 587,
        secure: false,
        requireTLS: true,
        disableFileAccess: true,
        disableUrlAccess: true,
        connectionTimeout: expect.any(Number),
        greetingTimeout: expect.any(Number),
        socketTimeout: expect.any(Number),
        tls: expect.objectContaining({
          rejectUnauthorized: true,
          minVersion: "TLSv1.2",
          servername: "smtp.example.invalid",
        }),
      }),
    );
  });

  it("HTML-escapes all inquiry values in ops and confirmation emails and omits mailto href", async () => {
    const { send } = streamMailer();
    await sendInquiryNotification(VALID_INQUIRY);
    expect(send).toHaveBeenCalledTimes(2);
    const opsHtml = String(send.mock.calls[0][0].html);
    const confirmHtml = String(send.mock.calls[1][0].html);
    expect(opsHtml).not.toContain("<script>");
    expect(opsHtml).not.toContain("<Test>");
    expect(opsHtml).toContain("Acme &amp; Co &lt;Test&gt;");
    expect(opsHtml).toContain("ผู้ทดสอบ &quot;แอดมิน&quot;");
    expect(opsHtml).toContain("&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;");
    expect(opsHtml).not.toContain('href="mailto:');
    expect(confirmHtml).toContain("Acme &amp; Co &lt;Test&gt;");
    expect(confirmHtml).toContain("ผู้ทดสอบ &quot;แอดมิน&quot;");
    const delivered = await collectMessages(send);
    expect(delivered.map((m) => m.envelope)).toEqual([
      { from: "sender@example.com", to: ["ops@example.com"] },
      { from: "sender@example.com", to: ["submitter@example.com"] },
    ]);
  });

  it.each([
    "victim@example.com, attacker@evil.invalid",
    "victim@example.com; attacker@evil.invalid",
    "victim@example.com\r\nBcc: attacker@evil.invalid",
    "victim@example.com\nBcc: attacker@evil.invalid",
    '"display; text" <submitter@example.com>',
    "submitter@example.com (outer (inner) hidden@attacker.invalid)",
    '<"a@attacker.invalid>"@example.com>',
    "not-an-email",
    "",
  ])("rejects malformed/multi-recipient/CRLF submitter email before SMTP: %s", async (badEmail) => {
    const { create, send } = streamMailer();
    await expect(
      sendInquiryNotification({ ...VALID_INQUIRY, email: badEmail }),
    ).rejects.toThrow();
    expect(create).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
  });

  it("rejects oversized inquiry fields and CRLF in subject-derived fields before SMTP", async () => {
    const { create } = streamMailer();
    await expect(
      sendInquiryNotification({ ...VALID_INQUIRY, notes: "x".repeat(4001) }),
    ).rejects.toThrow();
    await expect(
      sendInquiryNotification({ ...VALID_INQUIRY, companyName: "Acme\r\nBcc: evil@example.com" }),
    ).rejects.toThrow();
    await expect(
      sendInquiryNotification({ ...VALID_INQUIRY, services: "unknown_service" }),
    ).rejects.toThrow();
    await expect(
      sendInquiryNotification({ ...VALID_INQUIRY, packageSize: "enterprise" }),
    ).rejects.toThrow();
    expect(create).not.toHaveBeenCalled();
  });

  it("fails closed when OPS_EMAIL is missing before sending confirmation", async () => {
    vi.stubEnv("OPS_EMAIL", "");
    const { create, send } = streamMailer();
    await expect(sendInquiryNotification(VALID_INQUIRY)).rejects.toThrow();
    expect(create).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
  });

  it("forbids authenticated plaintext when EGP_SMTP_USE_TLS=false", async () => {
    vi.stubEnv("EGP_SMTP_USE_TLS", "false");
    const { create } = streamMailer();
    await expect(sendInquiryNotification(VALID_INQUIRY)).rejects.toThrow();
    expect(create).not.toHaveBeenCalled();
  });

  it("rejects untrusted self-signed certificate on real local loopback STARTTLS server", async () => {
    const smtp = await startLocalSmtp("starttls_ok", pki.selfSignedUntrusted);
    try {
      vi.stubEnv("EGP_SMTP_HOST", "localhost");
      vi.stubEnv("EGP_SMTP_PORT", String(smtp.port));
      await expect(sendInquiryNotification(VALID_INQUIRY)).rejects.toThrow();
      expect(smtp.plaintextAuthSeen).toBe(false);
      expect(smtp.plaintextMailSeen).toBe(false);
      expect(smtp.received).toHaveLength(0);
    } finally {
      await smtp.close();
    }
  });

  it("refuses STARTTLS downgrade on real local loopback server without sending AUTH or MAIL", async () => {
    const smtp = await startLocalSmtp("no_starttls");
    try {
      vi.stubEnv("EGP_SMTP_HOST", "localhost");
      vi.stubEnv("EGP_SMTP_PORT", String(smtp.port));
      await expect(sendInquiryNotification(VALID_INQUIRY)).rejects.toThrow();
      expect(smtp.plaintextAuthSeen).toBe(false);
      expect(smtp.plaintextMailSeen).toBe(false);
      expect(smtp.received).toHaveLength(0);
    } finally {
      await smtp.close();
    }
  });

  it("refuses 454 STARTTLS failure without downgrading to plaintext AUTH", async () => {
    const smtp = await startLocalSmtp("starttls_fail_454");
    try {
      vi.stubEnv("EGP_SMTP_HOST", "localhost");
      vi.stubEnv("EGP_SMTP_PORT", String(smtp.port));
      await expect(sendInquiryNotification(VALID_INQUIRY)).rejects.toThrow();
      expect(smtp.events).toContain("STARTTLS_CMD");
      expect(smtp.plaintextAuthSeen).toBe(false);
      expect(smtp.plaintextMailSeen).toBe(false);
      expect(smtp.received).toHaveLength(0);
    } finally {
      await smtp.close();
    }
  });

  it("rejects a CA-trusted certificate issued for the wrong hostname before AUTH or DATA", async () => {
    const smtp = await startLocalSmtp("starttls_ok", pki.trustedWrongHost);
    try {
      vi.stubEnv("EGP_SMTP_HOST", "localhost");
      vi.stubEnv("EGP_SMTP_PORT", String(smtp.port));
      await expect(
        __testOnlySendInquiryNotification(VALID_INQUIRY, { tlsCa: pki.caCert }),
      ).rejects.toThrow();
      expect(smtp.plaintextAuthSeen).toBe(false);
      expect(smtp.plaintextMailSeen).toBe(false);
      expect(smtp.received).toHaveLength(0);
    } finally {
      await smtp.close();
    }
  });

  it("delivers ops and confirmation messages over CA-verified local loopback STARTTLS", async () => {
    const smtp = await startLocalSmtp("starttls_ok", pki.trustedLocalhost);
    try {
      vi.stubEnv("EGP_SMTP_HOST", "localhost");
      vi.stubEnv("EGP_SMTP_PORT", String(smtp.port));
      await __testOnlySendInquiryNotification(VALID_INQUIRY, { tlsCa: pki.caCert });
      expect(smtp.plaintextAuthSeen).toBe(false);
      expect(smtp.plaintextMailSeen).toBe(false);
      expect(smtp.tlsEstablishedCount).toBeGreaterThanOrEqual(1);
      expect(smtp.received).toHaveLength(2);
      expect(smtp.received[0].tlsActive).toBe(true);
      expect(smtp.received[0].rcptTo).toEqual(["<ops@example.com>"]);
      expect(smtp.received[1].tlsActive).toBe(true);
      expect(smtp.received[1].rcptTo).toEqual(["<submitter@example.com>"]);
      expect(smtp.events.indexOf("TLS_OK")).toBeLessThan(smtp.events.indexOf("AUTH_TLS"));
    } finally {
      await smtp.close();
    }
  });

  it("delivers over CA-verified implicit TLS and supports IP-literal host without DNS SNI", async () => {
    const smtp = await startLocalSmtp("implicit_tls_ok", pki.trustedLocalhost);
    try {
      vi.stubEnv("EGP_SMTP_HOST", "127.0.0.1");
      vi.stubEnv("EGP_SMTP_PORT", String(smtp.port));
      await __testOnlySendInquiryNotification(VALID_INQUIRY, {
        tlsCa: pki.caCert,
        implicitTls: true,
      });
      expect(smtp.plaintextAuthSeen).toBe(false);
      expect(smtp.received).toHaveLength(2);
      expect(smtp.received.every((m) => m.tlsActive)).toBe(true);
    } finally {
      await smtp.close();
    }
  });

  it("uses implicit TLS on port 465 and omits servername for IP literal hosts", async () => {
    vi.stubEnv("EGP_SMTP_HOST", "127.0.0.1");
    vi.stubEnv("EGP_SMTP_PORT", "465");
    const { create } = streamMailer();
    await sendInquiryNotification(VALID_INQUIRY);
    const callArg = create.mock.calls[0][0] as {
      port: number;
      secure: boolean;
      requireTLS: boolean;
      tls: Record<string, unknown>;
    };
    expect(callArg.port).toBe(465);
    expect(callArg.secure).toBe(true);
    expect(callArg.requireTLS).toBe(false);
    expect(callArg.tls.rejectUnauthorized).toBe(true);
    expect(callArg.tls.servername).toBeUndefined();
  });

  it("enforces bounded timeouts on stalled greeting and stalled post-AUTH DATA", async () => {
    const greetingStall = await startLocalSmtp("stall_greeting");
    try {
      vi.stubEnv("EGP_SMTP_HOST", "localhost");
      vi.stubEnv("EGP_SMTP_PORT", String(greetingStall.port));
      await expect(
        __testOnlySendInquiryNotification(VALID_INQUIRY, {
          tlsCa: pki.caCert,
          timeouts: { connectionTimeoutMs: 1000, greetingTimeoutMs: 250, socketTimeoutMs: 250 },
        }),
      ).rejects.toThrow(/greeting never received|timeout|timed out/i);
    } finally {
      await greetingStall.close();
    }

    const dataStall = await startLocalSmtp("stall_after_auth", pki.trustedLocalhost);
    try {
      vi.stubEnv("EGP_SMTP_HOST", "localhost");
      vi.stubEnv("EGP_SMTP_PORT", String(dataStall.port));
      await expect(
        __testOnlySendInquiryNotification(VALID_INQUIRY, {
          tlsCa: pki.caCert,
          timeouts: { connectionTimeoutMs: 1000, greetingTimeoutMs: 1000, socketTimeoutMs: 250 },
        }),
      ).rejects.toThrow(/timeout|timed out/i);
      expect(dataStall.events).toContain("STALL_DATA");
    } finally {
      await dataStall.close();
    }
  });

  it("delivers ops first, fails closed if ops fails, and tolerates confirmation-only failure", async () => {
    const { send } = streamMailer();
    send.mockRejectedValueOnce(new Error("ops delivery rejected"));
    await expect(sendInquiryNotification(VALID_INQUIRY)).rejects.toThrow("ops delivery rejected");
    expect(send).toHaveBeenCalledTimes(1);

    vi.restoreAllMocks();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const second = streamMailer();
    second.send
      .mockResolvedValueOnce({ messageId: "ops-ok" } as never)
      .mockRejectedValueOnce(new Error("confirmation mailbox unavailable"));
    await expect(sendInquiryNotification(VALID_INQUIRY)).resolves.toBeUndefined();
    expect(second.send).toHaveBeenCalledTimes(2);
    expect(warn).toHaveBeenCalledOnce();
    expect(JSON.stringify(warn.mock.calls)).not.toContain(VALID_INQUIRY.email);
  });

  it.each(["proposal", "poc", "both", "tor", "tor,poc"])(
    "supports approved service vocabulary: %s",
    async (services) => {
      const { send } = streamMailer();
      await sendInquiryNotification({ ...VALID_INQUIRY, services, packageSize: "medium" });
      expect(send).toHaveBeenCalledTimes(2);
    },
  );

  it("distinguishes SmtpConfigurationError from InquiryValidationError", async () => {
    vi.stubEnv("EGP_SMTP_PORT", "99999");
    await expect(sendInquiryNotification(VALID_INQUIRY)).rejects.toBeInstanceOf(
      SmtpConfigurationError,
    );
    vi.stubEnv("EGP_SMTP_PORT", "587");
    await expect(
      sendInquiryNotification({ ...VALID_INQUIRY, email: "bad" }),
    ).rejects.toBeInstanceOf(InquiryValidationError);
  });

  it.each([
    "Support (Test <real@example.com>",
    "Support )Test <real@example.com>",
    'Support "Quoted" <real@example.com>',
    "spoof@attacker.invalid <real@example.com>",
    "Test [1] <real@example.com>",
    "Test: Admin <real@example.com>",
  ])("rejects malformed EGP_SMTP_FROM display-name syntax before transport: %s", async (badFrom) => {
    vi.stubEnv("EGP_SMTP_FROM", badFrom);
    const { create, send } = streamMailer();
    await expect(sendInquiryNotification(VALID_INQUIRY)).rejects.toBeInstanceOf(
      SmtpConfigurationError,
    );
    expect(create).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
  });

  it("emits valid MIME From header and SMTP envelope for display-name senders", async () => {
    vi.stubEnv("EGP_SMTP_FROM", "e-GP.th Platform <sender@example.com>");
    const { send } = streamMailer();
    await sendInquiryNotification(VALID_INQUIRY);
    const delivered = await collectMessages(send);
    expect(delivered).toHaveLength(2);
    for (const msg of delivered) {
      expect(msg.envelope.from).toBe("sender@example.com");
      const rawMime = msg.message.toString("utf8");
      expect(rawMime).toMatch(/^From: .*<sender@example\.com>$/m);
    }
  });

  it.each(["\u0085", "\u009f", "\u2028", "\u2029"])(
    "rejects Unicode C1 and line-separator controls pre-trim: %j",
    async (ctrl) => {
      const { create } = streamMailer();
      await expect(
        sendInquiryNotification({ ...VALID_INQUIRY, companyName: `${ctrl}Acme Corp` }),
      ).rejects.toBeInstanceOf(InquiryValidationError);
      await expect(
        sendInquiryNotification({ ...VALID_INQUIRY, email: `${ctrl}submitter@example.com` }),
      ).rejects.toBeInstanceOf(InquiryValidationError);
      await expect(
        sendInquiryNotification({ ...VALID_INQUIRY, notes: `line1${ctrl}line2` }),
      ).rejects.toBeInstanceOf(InquiryValidationError);
      vi.stubEnv("EGP_SMTP_FROM", `${ctrl}sender@example.com`);
      await expect(sendInquiryNotification(VALID_INQUIRY)).rejects.toBeInstanceOf(
        SmtpConfigurationError,
      );
      expect(create).not.toHaveBeenCalled();
    },
  );
});

describe("POST /api/inquiry route boundary", () => {
  function buildFormRequest(
    fields: Record<string, string>,
    extraHeaders?: Record<string, string>,
  ): NextRequest {
    const form = new FormData();
    for (const [k, v] of Object.entries(fields)) {
      form.append(k, v);
    }
    return new NextRequest("http://localhost:3000/api/inquiry", {
      method: "POST",
      body: form,
      headers: extraHeaders,
    });
  }

  const VALID_FORM_FIELDS: Record<string, string> = {
    services: "proposal",
    packageSize: "small",
    refType: "files",
    projectRef: "68012345678",
    companyName: "Sensitive Co Ltd",
    contactName: "Somchai Secret",
    email: "private-user@example.com",
    phone: "0891112222",
    notes: "Confidential project note",
    fileCount: "3",
  };

  it("accepts valid count-only submission and logs zero raw PII", async () => {
    const { send } = streamMailer();
    const info = vi.spyOn(console, "info").mockImplementation(() => {});
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const error = vi.spyOn(console, "error").mockImplementation(() => {});

    const res = await POST(buildFormRequest(VALID_FORM_FIELDS));
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true });
    expect(send).toHaveBeenCalledTimes(2);

    const allLogs = JSON.stringify([
      ...info.mock.calls,
      ...log.mock.calls,
      ...warn.mock.calls,
      ...error.mock.calls,
    ]);
    expect(allLogs).not.toContain("Sensitive Co Ltd");
    expect(allLogs).not.toContain("Somchai Secret");
    expect(allLogs).not.toContain("private-user@example.com");
    expect(allLogs).not.toContain("0891112222");
    expect(allLogs).not.toContain("Confidential project note");
  });

  it("rejects unsupported Content-Type and Content-Encoding with 415", async () => {
    const { create } = streamMailer();
    const jsonReq = new NextRequest("http://localhost:3000/api/inquiry", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(VALID_FORM_FIELDS),
    });
    expect((await POST(jsonReq)).status).toBe(415);

    const gzipReq = buildFormRequest(VALID_FORM_FIELDS, { "content-encoding": "gzip" });
    expect((await POST(gzipReq)).status).toBe(415);
    expect(create).not.toHaveBeenCalled();
  });

  it("rejects declared and streamed bodies larger than 64 KiB with 413", async () => {
    const { create } = streamMailer();
    const declaredReq = new NextRequest("http://localhost:3000/api/inquiry", {
      method: "POST",
      headers: {
        "content-type": "application/x-www-form-urlencoded",
        "content-length": String(INQUIRY_LIMITS.maxBodyBytes + 1),
      },
      body: "a=b",
    });
    expect((await POST(declaredReq)).status).toBe(413);

    const oversizedPayload = new TextEncoder().encode(
      `notes=${"A".repeat(INQUIRY_LIMITS.maxBodyBytes + 1024)}`,
    );
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(oversizedPayload.subarray(0, 40_000));
        controller.enqueue(oversizedPayload.subarray(40_000));
        controller.close();
      },
    });
    const streamedReq = new NextRequest("http://localhost:3000/api/inquiry", {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: stream,
      duplex: "half",
    } as never);
    expect((await POST(streamedReq)).status).toBe(413);
    expect(create).not.toHaveBeenCalled();
  });

  it("rejects binary file parts, duplicate scalar fields, invalid fileCount, and malformed multipart with 400", async () => {
    const { create } = streamMailer();

    const withFile = new FormData();
    for (const [k, v] of Object.entries(VALID_FORM_FIELDS)) {
      withFile.append(k, v);
    }
    withFile.append("files", new File(["pdf-bytes"], "tor.pdf", { type: "application/pdf" }));
    const fileRes = await POST(
      new NextRequest("http://localhost:3000/api/inquiry", { method: "POST", body: withFile }),
    );
    expect(fileRes.status).toBe(400);

    const dupBody = new URLSearchParams(VALID_FORM_FIELDS);
    dupBody.append("email", "second@example.com");
    const dupRes = await POST(
      new NextRequest("http://localhost:3000/api/inquiry", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: dupBody.toString(),
      }),
    );
    expect(dupRes.status).toBe(400);

    const badCountRes = await POST(
      buildFormRequest({ ...VALID_FORM_FIELDS, fileCount: "11" }),
    );
    expect(badCountRes.status).toBe(400);

    const badRefTypeRes = await POST(
      buildFormRequest({ ...VALID_FORM_FIELDS, refType: "upload" }),
    );
    expect(badRefTypeRes.status).toBe(400);

    const brokenMultipart = new NextRequest("http://localhost:3000/api/inquiry", {
      method: "POST",
      headers: { "content-type": "multipart/form-data; boundary=missing-end" },
      body: "--wrong-boundary\r\nmalformed",
    });
    expect((await POST(brokenMultipart)).status).toBe(400);
    expect(create).not.toHaveBeenCalled();
  });

  it("maps SMTP configuration failure to generic 500 without leaking secrets or PII", async () => {
    vi.stubEnv("OPS_EMAIL", "");
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    const res = await POST(buildFormRequest(VALID_FORM_FIELDS));
    expect(res.status).toBe(500);
    expect(await res.json()).toEqual({ ok: false, error: "Failed to process submission" });
    const logged = JSON.stringify(errorSpy.mock.calls);
    expect(logged).not.toContain("private-user@example.com");
    expect(logged).not.toContain("fixture-only-password");
  });

  it("never logs attacker-controlled duplicate unknown field names in urlencoded or multipart payloads", async () => {
    const { create } = streamMailer();
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});

    const urlencodedReq = new NextRequest("http://localhost:3000/api/inquiry", {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: "private%40example.com=a&private%40example.com=b",
    });
    const urlRes = await POST(urlencodedReq);
    expect(urlRes.status).toBe(400);

    const multipartForm = new FormData();
    multipartForm.append("secret-phone-0891112222", "1");
    multipartForm.append("secret-phone-0891112222", "2");
    const multipartReq = new NextRequest("http://localhost:3000/api/inquiry", {
      method: "POST",
      body: multipartForm,
    });
    const mpRes = await POST(multipartReq);
    expect(mpRes.status).toBe(400);

    expect(create).not.toHaveBeenCalled();
    const warnLogs = JSON.stringify(warnSpy.mock.calls);
    expect(warnLogs).not.toContain("private@example.com");
    expect(warnLogs).not.toContain("secret-phone-0891112222");
    expect(warnSpy).toHaveBeenCalledWith(
      "[Inquiry] Rejected invalid submission",
      expect.objectContaining({ code: "duplicate_field", field: "unknown" }),
    );
  });

  it("preserves 413 status when cancelling an oversized request stream rejects", async () => {
    const { create } = streamMailer();
    const oversizedChunk = new TextEncoder().encode(
      `notes=${"X".repeat(INQUIRY_LIMITS.maxBodyBytes + 1)}`,
    );
    const cancelSpy = vi.fn(() => Promise.reject(new Error("simulated stream cancel failure")));
    const rejectingCancelStream = new ReadableStream<Uint8Array>({
      start(controller) {
        // Keep stream open after enqueueing the oversized chunk so reader.cancel() invokes cancel().
        controller.enqueue(oversizedChunk);
      },
      cancel: cancelSpy,
    });
    const req = new NextRequest("http://localhost:3000/api/inquiry", {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: rejectingCancelStream,
      duplex: "half",
    } as never);
    const res = await POST(req);
    expect(res.status).toBe(413);
    expect(cancelSpy).toHaveBeenCalledTimes(1);
    expect(create).not.toHaveBeenCalled();
  });
});
