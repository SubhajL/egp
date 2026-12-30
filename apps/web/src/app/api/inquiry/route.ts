import { NextRequest, NextResponse } from "next/server";
import {
  INQUIRY_LIMITS,
  InquiryValidationError,
  SmtpConfigurationError,
  sendInquiryNotification,
  validateInquiryData,
  type InquiryData,
} from "../../../lib/mailer";

const SUPPORTED_CONTENT_TYPES = ["multipart/form-data", "application/x-www-form-urlencoded"];
const FILE_COUNT_RE = /^(?:[0-9]|10)$/;
const APPROVED_REF_TYPES = new Set(["number", "files"]);
const KNOWN_INQUIRY_FIELDS = new Set([
  "services",
  "packageSize",
  "refType",
  "projectRef",
  "companyName",
  "contactName",
  "email",
  "phone",
  "notes",
  "fileCount",
]);
const LOGGABLE_VALIDATION_FIELDS = new Set([...KNOWN_INQUIRY_FIELDS, "body", "files"]);

async function bestEffortCancelReader(reader: ReadableStreamDefaultReader<Uint8Array>): Promise<void> {
  try {
    await reader.cancel();
  } catch {
    // Best-effort cleanup; never mask the caller's HTTP status classification.
  }
}

class RequestPayloadTooLargeError extends Error {
  constructor() {
    super("Request body exceeds maximum allowed size");
    this.name = "RequestPayloadTooLargeError";
  }
}

async function readBoundedBody(req: NextRequest, maxBytes: number): Promise<Uint8Array> {
  const rawLength = req.headers.get("content-length");
  if (rawLength !== null) {
    const trimmedLength = rawLength.trim();
    if (!/^\d+$/.test(trimmedLength)) {
      throw new InquiryValidationError("Invalid Content-Length header", "body", "invalid_length");
    }
    if (Number(trimmedLength) > maxBytes) {
      throw new RequestPayloadTooLargeError();
    }
  }

  if (!req.body) {
    return new Uint8Array(0);
  }

  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let totalBytes = 0;

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      if (!value || value.byteLength === 0) {
        continue;
      }
      totalBytes += value.byteLength;
      if (totalBytes > maxBytes) {
        await bestEffortCancelReader(reader);
        throw new RequestPayloadTooLargeError();
      }
      chunks.push(value);
    }
  } catch (err) {
    await bestEffortCancelReader(reader);
    throw err;
  } finally {
    reader.releaseLock();
  }

  const combined = new Uint8Array(totalBytes);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return combined;
}

function parseFormFields(formData: FormData): InquiryData {
  const seenFields = new Map<string, string>();

  for (const [key, value] of formData.entries()) {
    if (typeof value !== "string") {
      throw new InquiryValidationError(
        "Binary file uploads are not accepted on this endpoint",
        "files",
        "file_upload_unsupported",
      );
    }
    if (seenFields.has(key)) {
      const safeField = KNOWN_INQUIRY_FIELDS.has(key) ? key : "unknown";
      throw new InquiryValidationError("Duplicate form field", safeField, "duplicate_field");
    }
    seenFields.set(key, value);
  }

  const rawRefType = seenFields.get("refType");
  if (rawRefType !== undefined && rawRefType !== "") {
    if (!APPROVED_REF_TYPES.has(rawRefType)) {
      throw new InquiryValidationError("Unsupported refType value", "refType", "invalid_value");
    }
  }

  const rawFileCount = seenFields.get("fileCount");
  let fileCount = 0;
  if (rawFileCount !== undefined && rawFileCount !== "") {
    if (!FILE_COUNT_RE.test(rawFileCount)) {
      throw new InquiryValidationError(
        `fileCount must be an integer between 0 and ${INQUIRY_LIMITS.maxFileCount}`,
        "fileCount",
        "invalid_value",
      );
    }
    fileCount = Number(rawFileCount);
  }

  return {
    services: seenFields.get("services") ?? "",
    packageSize: seenFields.get("packageSize") ?? "",
    projectRef: seenFields.get("projectRef") ?? "",
    companyName: seenFields.get("companyName") ?? "",
    contactName: seenFields.get("contactName") ?? "",
    email: seenFields.get("email") ?? "",
    phone: seenFields.get("phone") ?? "",
    notes: seenFields.get("notes") ?? "",
    fileCount,
  };
}

/**
 * POST /api/inquiry
 *
 * Accepts a bounded multipart/form-data or application/x-www-form-urlencoded submission
 * from the /inquiry page. Attachment handling is count-only (`fileCount` 0..10); raw
 * binary file uploads are rejected with 400.
 */
export async function POST(req: NextRequest): Promise<NextResponse> {
  try {
    const contentEncoding = (req.headers.get("content-encoding") ?? "").trim().toLowerCase();
    if (contentEncoding !== "" && contentEncoding !== "identity") {
      return NextResponse.json(
        { ok: false, error: "Unsupported content encoding" },
        { status: 415 },
      );
    }

    const contentType = req.headers.get("content-type") ?? "";
    const mediaType = contentType.split(";")[0]?.trim().toLowerCase() ?? "";
    if (!SUPPORTED_CONTENT_TYPES.includes(mediaType)) {
      return NextResponse.json(
        { ok: false, error: "Unsupported content type" },
        { status: 415 },
      );
    }

    const bodyBytes = await readBoundedBody(req, INQUIRY_LIMITS.maxBodyBytes);

    let formData: FormData;
    try {
      const bodyBuffer = bodyBytes.buffer.slice(
        bodyBytes.byteOffset,
        bodyBytes.byteOffset + bodyBytes.byteLength,
      ) as ArrayBuffer;
      formData = await new Response(bodyBuffer, {
        headers: { "content-type": contentType },
      }).formData();
    } catch {
      throw new InquiryValidationError("Malformed form payload", "body", "malformed_form");
    }

    const rawInquiry = parseFormFields(formData);
    const validated = validateInquiryData(rawInquiry);

    console.info("[Inquiry] Accepted submission", {
      services: validated.services,
      packageSize: validated.packageSize,
      fileCount: validated.fileCount,
      hasProjectRef: Boolean(validated.projectRef),
      hasPhone: Boolean(validated.phone),
      hasNotes: Boolean(validated.notes),
    });

    await sendInquiryNotification(validated);

    return NextResponse.json({ ok: true });
  } catch (err) {
    if (err instanceof RequestPayloadTooLargeError) {
      console.warn("[Inquiry] Rejected oversized submission");
      return NextResponse.json(
        { ok: false, error: "Request body exceeds maximum allowed size" },
        { status: 413 },
      );
    }
    if (err instanceof InquiryValidationError) {
      const safeField = LOGGABLE_VALIDATION_FIELDS.has(err.field) ? err.field : "unknown";
      console.warn("[Inquiry] Rejected invalid submission", {
        code: err.code,
        field: safeField,
      });
      return NextResponse.json(
        { ok: false, error: "Invalid inquiry submission" },
        { status: 400 },
      );
    }
    const errorType = err instanceof Error ? err.name : "UnknownError";
    const errorCode = err instanceof SmtpConfigurationError ? err.code : undefined;
    console.error("[Inquiry] Delivery failed", { errorType, errorCode });
    return NextResponse.json(
      { ok: false, error: "Failed to process submission" },
      { status: 500 },
    );
  }
}
