/**
 * Hardened SMTP mailer for the Next.js inquiry flow.
 *
 * Reads the same env vars used by the Python notification-core package:
 *
 *   EGP_SMTP_HOST        — SMTP server hostname (required)
 *   EGP_SMTP_PORT        — SMTP port 1..65535 (defaults to 587; 465 uses implicit TLS)
 *   EGP_SMTP_USERNAME    — SMTP login (required)
 *   EGP_SMTP_PASSWORD    — SMTP password / app password (required)
 *   EGP_SMTP_FROM        — envelope/header From address, e.g. "e-GP Platform <no-reply@example.com>"
 *   EGP_SMTP_USE_TLS     — "true" | "1" | "yes" | "on" (authenticated SMTP requires TLS)
 *   OPS_EMAIL            — ops inbox that receives new inquiry notifications (required)
 */

import net from "node:net";
import nodemailer, { type Transporter } from "nodemailer";
import type SMTPTransport from "nodemailer/lib/smtp-transport";

// ---------------------------------------------------------------------------
// Constants & Errors
// ---------------------------------------------------------------------------

export const INQUIRY_LIMITS = {
  services: 100,
  packageSize: 64,
  projectRef: 500,
  companyName: 200,
  contactName: 200,
  email: 254,
  phone: 40,
  notes: 4000,
  maxFileCount: 10,
  maxBodyBytes: 65_536,
  maxSubjectLength: 250,
} as const;

const SMTP_TIMEOUTS_MS = {
  connectionTimeout: 10_000,
  greetingTimeout: 10_000,
  socketTimeout: 15_000,
  dnsTimeout: 5_000,
} as const;

const FORBIDDEN_ANY_CONTROL_RE = /[\x00-\x1f\x7f-\x9f\u2028\u2029]/;
const FORBIDDEN_MULTILINE_CONTROL_RE = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]/;
const FORBIDDEN_EMAIL_CHARS_RE = /[\s,;<>()"'\\:]/;
const FORBIDDEN_DISPLAY_NAME_CHARS_RE = /[<>()"\\,;:[\]@]/;
const LOCAL_PART_RE = /^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+$/;
const DOMAIN_LABEL_RE = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$/;
const TLD_RE = /^(?:[A-Za-z]{2,63}|xn--[A-Za-z0-9-]{2,59})$/;
const PORT_DIGITS_RE = /^\d{1,5}$/;

export class InquiryValidationError extends Error {
  readonly field: string;
  readonly code: string;

  constructor(message: string, field: string, code: string) {
    super(message);
    this.name = "InquiryValidationError";
    this.field = field;
    this.code = code;
  }
}

export class SmtpConfigurationError extends Error {
  readonly code: string;

  constructor(message: string, code: string) {
    super(message);
    this.name = "SmtpConfigurationError";
    this.code = code;
  }
}

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface InquiryData {
  services: string;
  packageSize: string;
  projectRef: string;
  companyName: string;
  contactName: string;
  email: string;
  phone: string;
  notes: string;
  fileCount: number;
}

interface HardenedSmtpTransportOptions extends SMTPTransport.Options {
  dnsTimeout?: number;
}

export interface TestSmtpOverrides {
  tlsCa?: string | Buffer;
  implicitTls?: boolean;
  timeouts?: {
    connectionTimeoutMs?: number;
    greetingTimeoutMs?: number;
    socketTimeoutMs?: number;
    dnsTimeoutMs?: number;
  };
}

interface ValidatedSmtpConfig {
  host: string;
  port: number;
  user: string;
  pass: string;
  from: string | { name: string; address: string };
  opsEmail: string;
}

// ---------------------------------------------------------------------------
// Labels
// ---------------------------------------------------------------------------

const SERVICE_LABELS: Record<string, string> = {
  proposal: "จัดทำข้อเสนอ",
  tor: "จัดทำข้อเสนอ TOR",
  poc: "พัฒนา POC / Pilot",
  both: "จัดทำข้อเสนอ + พัฒนา POC",
};

const PACKAGE_LABELS: Record<string, string> = {
  small: "แพ็กเกจ S — วงเงิน < 5M บาท (฿50,000 / 7 วัน)",
  medium: "แพ็กเกจ M — วงเงิน < 10M บาท (฿100,000 / 10 วัน)",
};

const APPROVED_SERVICES = new Set(Object.keys(SERVICE_LABELS));
const APPROVED_PACKAGES = new Set(Object.keys(PACKAGE_LABELS));

// ---------------------------------------------------------------------------
// Validation & Escaping
// ---------------------------------------------------------------------------

export function escapeHtml(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function escapeMultilineHtml(value: string): string {
  return escapeHtml(value).replaceAll("\n", "<br />");
}

function isValidSingleEmailAddress(candidate: string): boolean {
  if (candidate.length === 0 || candidate.length > INQUIRY_LIMITS.email) {
    return false;
  }
  if (FORBIDDEN_ANY_CONTROL_RE.test(candidate) || FORBIDDEN_EMAIL_CHARS_RE.test(candidate)) {
    return false;
  }
  const parts = candidate.split("@");
  if (parts.length !== 2) {
    return false;
  }
  const [local, domain] = parts;
  if (
    local.length === 0 ||
    local.length > 64 ||
    local.startsWith(".") ||
    local.endsWith(".") ||
    local.includes("..") ||
    !LOCAL_PART_RE.test(local)
  ) {
    return false;
  }
  if (domain.length < 3 || domain.length > 253) {
    return false;
  }
  const labels = domain.split(".");
  if (labels.length < 2) {
    return false;
  }
  if (!labels.every((label) => DOMAIN_LABEL_RE.test(label))) {
    return false;
  }
  return TLD_RE.test(labels[labels.length - 1]);
}

function normalizeSingleLineField(
  raw: unknown,
  field: string,
  maxLength: number,
  required: boolean,
): string {
  if (typeof raw !== "string") {
    throw new InquiryValidationError(`${field} must be a string`, field, "invalid_type");
  }
  if (FORBIDDEN_ANY_CONTROL_RE.test(raw)) {
    throw new InquiryValidationError(
      `${field} contains forbidden control characters`,
      field,
      "control_characters",
    );
  }
  const trimmed = raw.trim();
  if (required && trimmed.length === 0) {
    throw new InquiryValidationError(`${field} is required`, field, "required");
  }
  if (trimmed.length > maxLength) {
    throw new InquiryValidationError(
      `${field} exceeds maximum length of ${maxLength}`,
      field,
      "max_length",
    );
  }
  return trimmed;
}

function normalizeMultilineField(raw: unknown, field: string, maxLength: number): string {
  if (typeof raw !== "string") {
    throw new InquiryValidationError(`${field} must be a string`, field, "invalid_type");
  }
  const normalized = raw.replaceAll("\r\n", "\n").replaceAll("\r", "\n");
  if (FORBIDDEN_MULTILINE_CONTROL_RE.test(normalized)) {
    throw new InquiryValidationError(
      `${field} contains forbidden control characters`,
      field,
      "control_characters",
    );
  }
  const trimmed = normalized.trim();
  if (trimmed.length > maxLength) {
    throw new InquiryValidationError(
      `${field} exceeds maximum length of ${maxLength}`,
      field,
      "max_length",
    );
  }
  return trimmed;
}

export function validateInquiryData(data: InquiryData): InquiryData {
  const rawServices = normalizeSingleLineField(
    data.services,
    "services",
    INQUIRY_LIMITS.services,
    true,
  );
  const serviceTokens = rawServices
    .split(",")
    .map((token) => token.trim())
    .filter((token) => token.length > 0);
  if (serviceTokens.length === 0 || serviceTokens.length > 3) {
    throw new InquiryValidationError("Invalid services selection", "services", "invalid_value");
  }
  const uniqueServices: string[] = [];
  for (const token of serviceTokens) {
    if (!APPROVED_SERVICES.has(token)) {
      throw new InquiryValidationError("Unsupported service option", "services", "invalid_value");
    }
    if (!uniqueServices.includes(token)) {
      uniqueServices.push(token);
    }
  }

  const packageSize = normalizeSingleLineField(
    data.packageSize,
    "packageSize",
    INQUIRY_LIMITS.packageSize,
    true,
  );
  if (!APPROVED_PACKAGES.has(packageSize)) {
    throw new InquiryValidationError(
      "Unsupported packageSize option",
      "packageSize",
      "invalid_value",
    );
  }

  const projectRef = normalizeMultilineField(
    data.projectRef,
    "projectRef",
    INQUIRY_LIMITS.projectRef,
  );
  const companyName = normalizeSingleLineField(
    data.companyName,
    "companyName",
    INQUIRY_LIMITS.companyName,
    true,
  );
  const contactName = normalizeSingleLineField(
    data.contactName,
    "contactName",
    INQUIRY_LIMITS.contactName,
    true,
  );

  const email = normalizeSingleLineField(data.email, "email", INQUIRY_LIMITS.email, true);
  if (!isValidSingleEmailAddress(email)) {
    throw new InquiryValidationError(
      "Email must be a single valid address",
      "email",
      "invalid_email",
    );
  }

  const phone = normalizeSingleLineField(data.phone, "phone", INQUIRY_LIMITS.phone, false);
  if (phone.includes("<") || phone.includes(">")) {
    throw new InquiryValidationError("Phone contains invalid characters", "phone", "invalid_value");
  }

  const notes = normalizeMultilineField(data.notes, "notes", INQUIRY_LIMITS.notes);

  if (
    typeof data.fileCount !== "number" ||
    !Number.isInteger(data.fileCount) ||
    data.fileCount < 0 ||
    data.fileCount > INQUIRY_LIMITS.maxFileCount
  ) {
    throw new InquiryValidationError(
      `fileCount must be an integer between 0 and ${INQUIRY_LIMITS.maxFileCount}`,
      "fileCount",
      "invalid_value",
    );
  }

  return {
    services: uniqueServices.join(","),
    packageSize,
    projectRef,
    companyName,
    contactName,
    email,
    phone,
    notes,
    fileCount: data.fileCount,
  };
}

// ---------------------------------------------------------------------------
// SMTP Config & Transport
// ---------------------------------------------------------------------------

function parseCanonicalUseTls(raw: string | undefined): boolean {
  if (raw === undefined) {
    return true;
  }
  if (FORBIDDEN_ANY_CONTROL_RE.test(raw)) {
    throw new SmtpConfigurationError(
      "EGP_SMTP_USE_TLS contains control characters",
      "invalid_tls_flag",
    );
  }
  const normalized = raw.trim().toLowerCase();
  if (normalized === "" || ["true", "1", "yes", "on"].includes(normalized)) {
    return true;
  }
  if (["false", "0", "no", "off"].includes(normalized)) {
    return false;
  }
  throw new SmtpConfigurationError(
    "EGP_SMTP_USE_TLS must be a valid boolean value",
    "invalid_tls_flag",
  );
}

function parseSmtpPort(raw: string | undefined): number {
  const value = raw === undefined ? "587" : raw;
  if (FORBIDDEN_ANY_CONTROL_RE.test(value)) {
    throw new SmtpConfigurationError("EGP_SMTP_PORT contains control characters", "invalid_port");
  }
  const trimmed = value.trim() || "587";
  if (!PORT_DIGITS_RE.test(trimmed)) {
    throw new SmtpConfigurationError("EGP_SMTP_PORT must be an integer 1..65535", "invalid_port");
  }
  const parsed = Number(trimmed);
  if (!Number.isInteger(parsed) || parsed < 1 || parsed > 65_535) {
    throw new SmtpConfigurationError("EGP_SMTP_PORT must be an integer 1..65535", "invalid_port");
  }
  return parsed;
}

function validateConfiguredFrom(raw: string): string | { name: string; address: string } {
  if (FORBIDDEN_ANY_CONTROL_RE.test(raw)) {
    throw new SmtpConfigurationError("EGP_SMTP_FROM contains control characters", "invalid_from");
  }
  const trimmed = raw.trim();
  if (trimmed.length === 0 || trimmed.includes(",") || trimmed.includes(";")) {
    throw new SmtpConfigurationError("EGP_SMTP_FROM must be a single sender address", "invalid_from");
  }
  if (isValidSingleEmailAddress(trimmed)) {
    return trimmed;
  }
  const angleMatch = /^([^<>]{1,128})\s*<([^<>]+)>$/.exec(trimmed);
  if (angleMatch) {
    const displayName = angleMatch[1].trim();
    const mailbox = angleMatch[2].trim();
    if (
      displayName.length > 0 &&
      !FORBIDDEN_DISPLAY_NAME_CHARS_RE.test(displayName) &&
      isValidSingleEmailAddress(mailbox)
    ) {
      return { name: displayName, address: mailbox };
    }
  }
  throw new SmtpConfigurationError("EGP_SMTP_FROM is not a valid sender address", "invalid_from");
}

function readValidatedSmtpConfig(): ValidatedSmtpConfig {
  const rawHost = process.env.EGP_SMTP_HOST;
  const rawUser = process.env.EGP_SMTP_USERNAME;
  const rawPass = process.env.EGP_SMTP_PASSWORD;

  if (!rawHost || !rawUser || !rawPass) {
    throw new SmtpConfigurationError(
      "SMTP is not configured. Set EGP_SMTP_HOST, EGP_SMTP_USERNAME, and EGP_SMTP_PASSWORD.",
      "smtp_not_configured",
    );
  }
  if (FORBIDDEN_ANY_CONTROL_RE.test(rawHost) || /\s/.test(rawHost.trim())) {
    throw new SmtpConfigurationError("EGP_SMTP_HOST is invalid", "invalid_host");
  }
  const host = rawHost.trim();
  if (!host) {
    throw new SmtpConfigurationError(
      "SMTP is not configured. Set EGP_SMTP_HOST, EGP_SMTP_USERNAME, and EGP_SMTP_PASSWORD.",
      "smtp_not_configured",
    );
  }
  if (FORBIDDEN_ANY_CONTROL_RE.test(rawUser)) {
    throw new SmtpConfigurationError("EGP_SMTP_USERNAME is invalid", "invalid_credentials");
  }
  const user = rawUser.trim();
  if (!user || rawPass.length === 0) {
    throw new SmtpConfigurationError(
      "SMTP is not configured. Set EGP_SMTP_HOST, EGP_SMTP_USERNAME, and EGP_SMTP_PASSWORD.",
      "smtp_not_configured",
    );
  }

  const port = parseSmtpPort(process.env.EGP_SMTP_PORT);
  const useTls = parseCanonicalUseTls(process.env.EGP_SMTP_USE_TLS);
  if (!useTls) {
    throw new SmtpConfigurationError(
      "Authenticated SMTP requires TLS; EGP_SMTP_USE_TLS cannot be disabled.",
      "tls_required",
    );
  }

  const rawOpsEmail = process.env.OPS_EMAIL ?? "";
  if (FORBIDDEN_ANY_CONTROL_RE.test(rawOpsEmail) || !isValidSingleEmailAddress(rawOpsEmail.trim())) {
    throw new SmtpConfigurationError(
      "OPS_EMAIL must be configured with a single valid email address.",
      "invalid_ops_email",
    );
  }
  const opsEmail = rawOpsEmail.trim();

  const rawFromEnv = process.env.EGP_SMTP_FROM;
  if (rawFromEnv !== undefined && FORBIDDEN_ANY_CONTROL_RE.test(rawFromEnv)) {
    throw new SmtpConfigurationError("EGP_SMTP_FROM contains control characters", "invalid_from");
  }
  const effectiveFromRaw = rawFromEnv && rawFromEnv.trim().length > 0 ? rawFromEnv : user;
  const from = validateConfiguredFrom(effectiveFromRaw);

  return {
    host,
    port,
    user,
    pass: rawPass,
    from,
    opsEmail,
  };
}

function createSmtpTransporter(
  config: ValidatedSmtpConfig,
  testOverrides?: TestSmtpOverrides,
): Transporter {
  const isImplicitTls = testOverrides?.implicitTls === true || config.port === 465;
  const isIpHost = net.isIP(config.host) !== 0;

  const tlsOptions: NonNullable<SMTPTransport.Options["tls"]> = {
    rejectUnauthorized: true,
    minVersion: "TLSv1.2",
    ...(isIpHost ? {} : { servername: config.host }),
    ...(testOverrides?.tlsCa ? { ca: testOverrides.tlsCa } : {}),
  };

  const transportOptions: HardenedSmtpTransportOptions = {
    host: config.host,
    port: config.port,
    secure: isImplicitTls,
    requireTLS: !isImplicitTls,
    auth: { user: config.user, pass: config.pass },
    disableFileAccess: true,
    disableUrlAccess: true,
    connectionTimeout: testOverrides?.timeouts?.connectionTimeoutMs ?? SMTP_TIMEOUTS_MS.connectionTimeout,
    greetingTimeout: testOverrides?.timeouts?.greetingTimeoutMs ?? SMTP_TIMEOUTS_MS.greetingTimeout,
    socketTimeout: testOverrides?.timeouts?.socketTimeoutMs ?? SMTP_TIMEOUTS_MS.socketTimeout,
    dnsTimeout: testOverrides?.timeouts?.dnsTimeoutMs ?? SMTP_TIMEOUTS_MS.dnsTimeout,
    tls: tlsOptions,
  };

  return nodemailer.createTransport(transportOptions);
}

// ---------------------------------------------------------------------------
// Email Builders
// ---------------------------------------------------------------------------

function formatServiceLabel(services: string): string {
  return services
    .split(",")
    .map((s) => SERVICE_LABELS[s.trim()] ?? s.trim())
    .join(", ");
}

function buildOpsSubject(d: InquiryData): string {
  const serviceLabel = formatServiceLabel(d.services);
  const raw = `[e-GP] คำขอใหม่: ${serviceLabel} — ${d.companyName}`;
  if (FORBIDDEN_ANY_CONTROL_RE.test(raw)) {
    throw new InquiryValidationError("Invalid subject characters", "companyName", "control_characters");
  }
  return raw.length > INQUIRY_LIMITS.maxSubjectLength
    ? raw.slice(0, INQUIRY_LIMITS.maxSubjectLength)
    : raw;
}

function buildOpsHtml(d: InquiryData): string {
  const serviceLabel = escapeHtml(formatServiceLabel(d.services));
  const packageLabel = escapeHtml(PACKAGE_LABELS[d.packageSize] ?? d.packageSize);
  const projectRefHtml = d.projectRef ? escapeMultilineHtml(d.projectRef) : "-";
  const companyHtml = escapeHtml(d.companyName);
  const contactHtml = escapeHtml(d.contactName);
  const emailHtml = escapeHtml(d.email);
  const phoneHtml = d.phone ? escapeHtml(d.phone) : "-";
  const notesRow = d.notes
    ? `<tr><td style="padding:8px;background:#f8fafc;font-weight:600;vertical-align:top">หมายเหตุ</td>
      <td style="padding:8px;border-bottom:1px solid #e2e8f0">${escapeMultilineHtml(d.notes)}</td></tr>`
    : "";

  return `
<html><body style="font-family:sans-serif;font-size:14px;color:#1e293b">
<h2 style="color:#4f46e5">📋 คำขอใช้บริการที่ปรึกษาใหม่</h2>
<table cellpadding="6" cellspacing="0" style="border-collapse:collapse;width:100%;max-width:600px">
  <tr><td style="padding:8px;background:#f8fafc;font-weight:600;width:160px">บริการที่เลือก</td>
      <td style="padding:8px;border-bottom:1px solid #e2e8f0">${serviceLabel}</td></tr>
  <tr><td style="padding:8px;background:#f8fafc;font-weight:600">แพ็กเกจ</td>
      <td style="padding:8px;border-bottom:1px solid #e2e8f0">${packageLabel}</td></tr>
  <tr><td style="padding:8px;background:#f8fafc;font-weight:600">เลขที่โครงการ / TOR</td>
      <td style="padding:8px;border-bottom:1px solid #e2e8f0">${projectRefHtml}</td></tr>
  <tr><td style="padding:8px;background:#f8fafc;font-weight:600">บริษัท / หน่วยงาน</td>
      <td style="padding:8px;border-bottom:1px solid #e2e8f0">${companyHtml}</td></tr>
  <tr><td style="padding:8px;background:#f8fafc;font-weight:600">ผู้ติดต่อ</td>
      <td style="padding:8px;border-bottom:1px solid #e2e8f0">${contactHtml}</td></tr>
  <tr><td style="padding:8px;background:#f8fafc;font-weight:600">อีเมล</td>
      <td style="padding:8px;border-bottom:1px solid #e2e8f0">${emailHtml}</td></tr>
  <tr><td style="padding:8px;background:#f8fafc;font-weight:600">โทรศัพท์</td>
      <td style="padding:8px;border-bottom:1px solid #e2e8f0">${phoneHtml}</td></tr>
  <tr><td style="padding:8px;background:#f8fafc;font-weight:600">จำนวนไฟล์ที่ผู้ติดต่อแจ้ง</td>
      <td style="padding:8px;border-bottom:1px solid #e2e8f0">${d.fileCount} ไฟล์ (ยังไม่ได้แนบ/อัปโหลดไฟล์)</td></tr>
  ${notesRow}
</table>
<p style="margin-top:24px;color:#64748b;font-size:12px">ส่งโดยอัตโนมัติจาก e-GP Intelligence Platform</p>
</body></html>
  `.trim();
}

function buildConfirmationHtml(d: InquiryData): string {
  const serviceLabel = escapeHtml(formatServiceLabel(d.services));
  const packageLabel = escapeHtml(PACKAGE_LABELS[d.packageSize] ?? d.packageSize);
  const contactHtml = escapeHtml(d.contactName);
  const companyHtml = escapeHtml(d.companyName);

  return `
<html><body style="font-family:sans-serif;font-size:14px;color:#1e293b">
<h2 style="color:#4f46e5">ขอบคุณสำหรับคำขอของคุณ</h2>
<p>เรียน คุณ${contactHtml},</p>
<p>เราได้รับคำขอใช้บริการที่ปรึกษาของคุณเรียบร้อยแล้ว ทีมงานจะติดต่อกลับภายใน <strong>1 วันทำการ</strong> เพื่อยืนยันรายละเอียดและตกลงกำหนดการ</p>
<h3 style="color:#4f46e5;margin-top:24px">สรุปคำขอ</h3>
<ul style="padding-left:20px;line-height:1.8">
  <li><strong>บริการ:</strong> ${serviceLabel}</li>
  <li><strong>แพ็กเกจ:</strong> ${packageLabel}</li>
  <li><strong>บริษัท:</strong> ${companyHtml}</li>
</ul>
<p style="margin-top:24px">หากมีข้อสงสัยเพิ่มเติม กรุณาตอบกลับอีเมลนี้</p>
<p>ขอบคุณที่ไว้วางใจ e-GP Intelligence Platform</p>
<p style="color:#64748b;font-size:12px;margin-top:32px">อีเมลนี้ส่งโดยอัตโนมัติ กรุณาอย่าตอบกลับหากไม่ได้ส่งคำขอ</p>
</body></html>
  `.trim();
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

async function sendInquiryNotificationInternal(
  data: InquiryData,
  testOverrides?: TestSmtpOverrides,
): Promise<void> {
  const validated = validateInquiryData(data);
  const config = readValidatedSmtpConfig();
  const transporter = createSmtpTransporter(config, testOverrides);

  try {
    // 1. Deliver ops notification first; failure fails the inquiry closed.
    await transporter.sendMail({
      from: config.from,
      to: config.opsEmail,
      subject: buildOpsSubject(validated),
      html: buildOpsHtml(validated),
    });

    // 2. Deliver submitter confirmation after ops acceptance.
    // If confirmation fails, log a sanitized warning without failing the accepted inquiry.
    try {
      await transporter.sendMail({
        from: config.from,
        to: validated.email,
        subject: "e-GP Platform: เราได้รับคำขอของคุณแล้ว",
        html: buildConfirmationHtml(validated),
      });
    } catch (err) {
      const errorName = err instanceof Error ? err.name : "UnknownError";
      console.warn("[Inquiry] Confirmation delivery failed after ops acceptance", {
        errorName,
      });
    }
  } finally {
    if (typeof transporter.close === "function") {
      transporter.close();
    }
  }
}

/**
 * Validates inquiry data and SMTP configuration, then delivers the ops notification
 * followed by the submitter confirmation over verified TLS.
 */
export async function sendInquiryNotification(d: InquiryData): Promise<void> {
  await sendInquiryNotificationInternal(d);
}

/**
 * @internal Controlled local loopback TLS test seam. Always enforces verified TLS
 * (rejectUnauthorized: true, TLSv1.2+) and never allows disabling verification.
 */
export async function __testOnlySendInquiryNotification(
  d: InquiryData,
  testOverrides: TestSmtpOverrides,
): Promise<void> {
  await sendInquiryNotificationInternal(d, testOverrides);
}
