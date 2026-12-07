const KV_KEY = "snapshot:latest";
const MAX_BODY_BYTES = 262_144; // 256 KB
const KV_CACHE_TTL_SECONDS = 60;
const MAX_JSON_DEPTH = 16;
const MAX_ARRAY_LENGTH = 500;

const ALLOWED_TOP_LEVEL_KEYS = new Set([
  "schema_version",
  "generated_at",
  "push_interval_seconds",
  "status",
  "quality",
  "history",
]);

const FORBIDDEN_KEYS = new Set([
  "wan_ip",
  "router_lan_ip",
  "entity_id",
  "target",
  "summary",
  "token",
  "password",
  "email",
  "webhook",
  "error",
  "detail",
  "host",
  "hostname",
  "ip",
  "ip_address",
  "previous_ip",
  "address",
]);

const IPV4_LITERAL_RE =
  /(?<![.\d])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![.\d])/;

const IPV6_CANDIDATE_RE =
  /(?<![0-9a-fA-F:])(?:(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}|(?:[0-9a-fA-F]{1,4}:){6}(?:\d{1,3}\.){3}\d{1,3}|(?:[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{1,4})*)?::(?:[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{1,4})*)?(?::(?:\d{1,3}\.){3}\d{1,3})?)(?![0-9a-fA-F:])/g;

const CSP_HEADER =
  "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; object-src 'none'";

const SECURITY_HEADERS: Record<string, string> = {
  "Content-Security-Policy": CSP_HEADER,
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "no-referrer",
};

interface SnapshotKvMetadata {
  received_at?: string;
}

interface PublicSnapshot {
  schema_version: 1;
  generated_at: string;
  push_interval_seconds: number;
  status: Record<string, unknown>;
  quality: Record<string, unknown>;
  history: Record<string, unknown>;
}

function logInfo(message: string, fields: Record<string, unknown> = {}): void {
  console.log(JSON.stringify({ level: "info", message, ...fields }));
}

function logError(message: string, fields: Record<string, unknown> = {}): void {
  console.error(JSON.stringify({ level: "error", message, ...fields }));
}

function jsonResponse(
  body: unknown,
  status: number,
  extraHeaders: Record<string, string> = {},
  method = "GET"
): Response {
  const headers = new Headers({
    "Content-Type": "application/json; charset=utf-8",
    ...SECURITY_HEADERS,
    ...extraHeaders,
  });
  return new Response(method === "HEAD" ? null : JSON.stringify(body), {
    status,
    headers,
  });
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function matchesIfNoneMatch(headerValue: string | null, currentEtag: string): boolean {
  if (!headerValue) return false;
  const trimmed = headerValue.trim();
  if (!trimmed) return false;
  if (trimmed === "*") return true;

  const normalizedCurrent = currentEtag.trim().replace(/^W\//, "");
  for (const part of trimmed.split(",")) {
    const candidate = part.trim();
    if (!candidate) continue;
    if (candidate === "*") return true;
    if (candidate.replace(/^W\//, "") === normalizedCurrent) {
      return true;
    }
  }
  return false;
}

async function sha256Hex(input: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(input));
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

async function verifyBearerToken(authHeader: string | null, expectedToken: string): Promise<boolean> {
  if (!authHeader) return false;
  const match = /^Bearer\s+(.+)$/i.exec(authHeader.trim());
  if (!match) return false;
  const providedToken = match[1];
  if (!providedToken) return false;

  const encoder = new TextEncoder();
  const [providedHash, expectedHash] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(providedToken)),
    crypto.subtle.digest("SHA-256", encoder.encode(expectedToken)),
  ]);
  return crypto.subtle.timingSafeEqual(providedHash, expectedHash);
}

async function readBoundedUtf8Body(
  request: Request,
  maxBytes: number
): Promise<{ ok: true; text: string } | { ok: false; status: 400 | 413; error: string }> {
  if (!request.body) {
    return { ok: false, status: 400, error: "empty request body" };
  }

  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let totalBytes = 0;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    totalBytes += value.byteLength;
    if (totalBytes > maxBytes) {
      await reader.cancel();
      return { ok: false, status: 413, error: "payload exceeds 256 KB limit" };
    }
    chunks.push(value);
  }

  const combined = new Uint8Array(totalBytes);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }

  try {
    const text = new TextDecoder("utf-8", { fatal: true, ignoreBOM: false }).decode(combined);
    return { ok: true, text };
  } catch {
    return { ok: false, status: 400, error: "invalid UTF-8 body" };
  }
}

function isValidIpv6Literal(candidate: string): boolean {
  if (candidate === "::") return true;
  const doubleColonParts = candidate.split("::");
  if (doubleColonParts.length > 2) return false;

  const hasCompression = doubleColonParts.length === 2;
  const leftGroups = doubleColonParts[0] ? doubleColonParts[0].split(":") : [];
  const rightGroups = hasCompression && doubleColonParts[1] ? doubleColonParts[1].split(":") : [];

  const allGroups = [...leftGroups, ...rightGroups];
  if (allGroups.length === 0) return hasCompression;

  let groupCount = 0;
  for (let i = 0; i < allGroups.length; i++) {
    const group = allGroups[i];
    const isLast = i === allGroups.length - 1;
    if (isLast && group.includes(".")) {
      if (!IPV4_LITERAL_RE.test(group)) return false;
      groupCount += 2;
    } else if (/^[0-9a-fA-F]{1,4}$/.test(group)) {
      groupCount += 1;
    } else {
      return false;
    }
  }

  return hasCompression ? groupCount < 8 : groupCount === 8;
}

function containsIpLiteral(text: string): boolean {
  if (IPV4_LITERAL_RE.test(text)) {
    return true;
  }
  IPV6_CANDIDATE_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = IPV6_CANDIDATE_RE.exec(text)) !== null) {
    if (isValidIpv6Literal(match[0])) {
      return true;
    }
  }
  return false;
}

function inspectSnapshotTree(value: unknown, path = "$", depth = 0): string | null {
  if (depth > MAX_JSON_DEPTH) {
    return `snapshot exceeds maximum nesting depth (${MAX_JSON_DEPTH}) at ${path}`;
  }
  if (typeof value === "string") {
    if (containsIpLiteral(value)) {
      return "private or restricted IP literal detected in payload";
    }
    return null;
  }
  if (Array.isArray(value)) {
    if (value.length > MAX_ARRAY_LENGTH) {
      return `snapshot array exceeds maximum length (${MAX_ARRAY_LENGTH}) at ${path}`;
    }
    for (let i = 0; i < value.length; i++) {
      const hit = inspectSnapshotTree(value[i], `${path}[${i}]`, depth + 1);
      if (hit) return hit;
    }
    return null;
  }
  if (isPlainObject(value)) {
    for (const [key, val] of Object.entries(value)) {
      if (FORBIDDEN_KEYS.has(key.toLowerCase())) {
        return `forbidden key detected at ${path}.${key}`;
      }
      if (containsIpLiteral(key)) {
        return "private or restricted IP literal detected in payload";
      }
      const hit = inspectSnapshotTree(val, `${path}.${key}`, depth + 1);
      if (hit) return hit;
    }
  }
  return null;
}

function validateSnapshot(raw: unknown): { ok: true; snapshot: PublicSnapshot; normalized: string } | { ok: false; error: string } {
  if (!isPlainObject(raw)) {
    return { ok: false, error: "snapshot must be a JSON object" };
  }

  const keys = Object.keys(raw);
  for (const key of keys) {
    if (!ALLOWED_TOP_LEVEL_KEYS.has(key)) {
      return { ok: false, error: `unexpected top-level key: ${key}` };
    }
  }
  for (const requiredKey of ALLOWED_TOP_LEVEL_KEYS) {
    if (!(requiredKey in raw)) {
      return { ok: false, error: `missing top-level key: ${requiredKey}` };
    }
  }

  if (raw.schema_version !== 1) {
    return { ok: false, error: "schema_version must be 1" };
  }

  if (
    typeof raw.generated_at !== "string" ||
    !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}/.test(raw.generated_at) ||
    Number.isNaN(Date.parse(raw.generated_at))
  ) {
    return { ok: false, error: "generated_at must be a valid ISO 8601 timestamp" };
  }

  if (
    typeof raw.push_interval_seconds !== "number" ||
    !Number.isInteger(raw.push_interval_seconds) ||
    raw.push_interval_seconds < 60 ||
    raw.push_interval_seconds > 86_400
  ) {
    return { ok: false, error: "push_interval_seconds must be an integer between 60 and 86400" };
  }

  if (!isPlainObject(raw.status) || !isPlainObject(raw.quality) || !isPlainObject(raw.history)) {
    return { ok: false, error: "status, quality, and history must be objects" };
  }

  const treeError = inspectSnapshotTree(raw);
  if (treeError) {
    return { ok: false, error: treeError };
  }

  const normalized = JSON.stringify(raw);

  if (new TextEncoder().encode(normalized).byteLength > MAX_BODY_BYTES) {
    return { ok: false, error: "normalized snapshot exceeds 256 KB limit" };
  }

  return {
    ok: true,
    snapshot: raw as unknown as PublicSnapshot,
    normalized,
  };
}

function getPublicStatusCacheKey(requestUrl: string): Request {
  const canonicalUrl = new URL("/api/public/status", requestUrl);
  return new Request(canonicalUrl.toString(), { method: "GET" });
}

function getEdgeCache(): Cache | null {
  if (typeof caches === "undefined" || !caches.default) {
    return null;
  }
  return caches.default;
}

async function handlePutSnapshot(
  request: Request,
  env: Env,
  ctx: ExecutionContext
): Promise<Response> {
  const pushToken = env.PUSH_TOKEN;
  if (typeof pushToken !== "string" || pushToken.trim() === "") {
    logError("push token not configured");
    return jsonResponse({ error: "service unavailable" }, 503);
  }

  const authorized = await verifyBearerToken(request.headers.get("Authorization"), pushToken);
  if (!authorized) {
    logInfo("unauthorized snapshot push rejected", { path: "/api/internal/snapshot" });
    return jsonResponse({ error: "unauthorized" }, 401);
  }

  const contentType = request.headers.get("Content-Type") ?? "";
  const mediaType = contentType.split(";")[0]?.trim().toLowerCase();
  if (mediaType !== "application/json") {
    return jsonResponse({ error: "Content-Type must be application/json" }, 415);
  }

  const contentLengthHeader = request.headers.get("Content-Length");
  if (contentLengthHeader !== null) {
    const declaredLength = Number(contentLengthHeader);
    if (Number.isFinite(declaredLength) && declaredLength > MAX_BODY_BYTES) {
      return jsonResponse({ error: "payload exceeds 256 KB limit" }, 413);
    }
  }

  const bodyResult = await readBoundedUtf8Body(request, MAX_BODY_BYTES);
  if (!bodyResult.ok) {
    return jsonResponse({ error: bodyResult.error }, bodyResult.status);
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(bodyResult.text);
  } catch {
    return jsonResponse({ error: "invalid JSON" }, 400);
  }

  const validation = validateSnapshot(parsed);
  if (!validation.ok) {
    logInfo("snapshot validation failed", { reason: validation.error });
    return jsonResponse({ error: validation.error }, 400);
  }

  const receivedAtIso = new Date().toISOString();
  await env.STATUS_KV.put(KV_KEY, validation.normalized, {
    metadata: { received_at: receivedAtIso } satisfies SnapshotKvMetadata,
  });
  const edgeCache = getEdgeCache();
  if (edgeCache) {
    ctx.waitUntil(edgeCache.delete(getPublicStatusCacheKey(request.url)));
  }
  const bytes = new TextEncoder().encode(validation.normalized).byteLength;

  logInfo("snapshot updated", {
    bytes,
    generated_at: validation.snapshot.generated_at,
    received_at: receivedAtIso,
    push_interval_seconds: validation.snapshot.push_interval_seconds,
  });

  return jsonResponse(
    {
      ok: true,
      bytes,
      generated_at: validation.snapshot.generated_at,
      received_at: receivedAtIso,
    },
    200,
    { "Cache-Control": "no-store" }
  );
}

const CACHE_RECEIVED_AT_HEADER = "X-Snapshot-Received-At";

async function renderPublicStatusResponse(
  raw: string,
  receivedAt: string | null,
  request: Request,
  method: string
): Promise<Response> {
  let snapshot: PublicSnapshot;
  try {
    snapshot = JSON.parse(raw) as PublicSnapshot;
  } catch (err) {
    logError("corrupt snapshot in KV", {
      error: err instanceof Error ? err.message : String(err),
    });
    return jsonResponse(
      {
        available: false,
        stale: true,
        error: "status snapshot unavailable",
      },
      503,
      { "Cache-Control": "no-store" },
      method
    );
  }

  const nowMs = Date.now();
  const validReceivedAt =
    receivedAt !== null && !Number.isNaN(Date.parse(receivedAt)) ? receivedAt : null;
  const referenceMs =
    validReceivedAt !== null ? Date.parse(validReceivedAt) : Date.parse(snapshot.generated_at);
  const ageSeconds = Number.isFinite(referenceMs)
    ? Math.max(0, Math.round((nowMs - referenceMs) / 1000))
    : 0;
  const staleThreshold = Math.max(300, snapshot.push_interval_seconds * 3);
  const stale = ageSeconds > staleThreshold;

  const etag = `"${(await sha256Hex(`${raw}:${validReceivedAt ?? ""}:${stale ? "1" : "0"}`)).slice(0, 16)}"`;
  const cacheHeaders: Record<string, string> = {
    ETag: etag,
    "Cache-Control": "public, max-age=60, stale-while-revalidate=120",
  };

  if (matchesIfNoneMatch(request.headers.get("If-None-Match"), etag)) {
    return new Response(null, {
      status: 304,
      headers: {
        ...SECURITY_HEADERS,
        ...cacheHeaders,
      },
    });
  }

  return jsonResponse(
    {
      ...snapshot,
      ...(validReceivedAt !== null ? { received_at: validReceivedAt } : {}),
      server_time: new Date(nowMs).toISOString(),
      age_seconds: ageSeconds,
      stale,
    },
    200,
    cacheHeaders,
    method
  );
}

async function handleGetPublicStatus(
  request: Request,
  env: Env,
  ctx: ExecutionContext
): Promise<Response> {
  const method = request.method.toUpperCase();
  const edgeCache = getEdgeCache();
  const cacheKey = getPublicStatusCacheKey(request.url);

  if (edgeCache) {
    const cached = await edgeCache.match(cacheKey);
    if (cached) {
      const cachedRaw = await cached.text();
      const cachedReceivedAt = cached.headers.get(CACHE_RECEIVED_AT_HEADER);
      return await renderPublicStatusResponse(cachedRaw, cachedReceivedAt, request, method);
    }
  }

  const { value: raw, metadata } = await env.STATUS_KV.getWithMetadata<SnapshotKvMetadata>(KV_KEY, {
    type: "text",
    cacheTtl: KV_CACHE_TTL_SECONDS,
  });

  if (raw === null) {
    return jsonResponse(
      {
        available: false,
        stale: true,
        error: "status snapshot unavailable",
      },
      503,
      { "Cache-Control": "no-store" },
      method
    );
  }

  const receivedAt =
    typeof metadata?.received_at === "string" && !Number.isNaN(Date.parse(metadata.received_at))
      ? metadata.received_at
      : null;

  const response = await renderPublicStatusResponse(raw, receivedAt, request, method);
  if (edgeCache && (response.status === 200 || response.status === 304)) {
    const cacheEntryHeaders: Record<string, string> = {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": `public, max-age=${KV_CACHE_TTL_SECONDS}`,
    };
    if (receivedAt !== null) {
      cacheEntryHeaders[CACHE_RECEIVED_AT_HEADER] = receivedAt;
    }
    ctx.waitUntil(
      edgeCache.put(cacheKey, new Response(raw, { status: 200, headers: cacheEntryHeaders }))
    );
  }

  return response;
}

async function handleAssetRequest(request: Request, env: Env): Promise<Response> {
  const assetResponse = await env.ASSETS.fetch(request);
  const contentType = assetResponse.headers.get("Content-Type") ?? "";
  if (!contentType.toLowerCase().includes("text/html")) {
    return assetResponse;
  }

  const headers = new Headers(assetResponse.headers);
  for (const [key, value] of Object.entries(SECURITY_HEADERS)) {
    headers.set(key, value);
  }

  return new Response(assetResponse.body, {
    status: assetResponse.status,
    statusText: assetResponse.statusText,
    headers,
  });
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    try {
      const url = new URL(request.url);
      const method = request.method.toUpperCase();

      if (url.pathname === "/api/internal/snapshot") {
        if (method !== "PUT") {
          return jsonResponse({ error: "method not allowed" }, 405, { Allow: "PUT" }, method);
        }
        return await handlePutSnapshot(request, env, ctx);
      }

      if (url.pathname === "/api/public/status") {
        if (method !== "GET" && method !== "HEAD") {
          return jsonResponse({ error: "method not allowed" }, 405, { Allow: "GET, HEAD" }, method);
        }
        return await handleGetPublicStatus(request, env, ctx);
      }

      if (url.pathname.startsWith("/api/")) {
        return jsonResponse({ error: "not found" }, 404, {}, method);
      }

      return await handleAssetRequest(request, env);
    } catch (err) {
      logError("unhandled worker error", {
        error: err instanceof Error ? err.message : String(err),
        path: new URL(request.url).pathname,
      });
      return jsonResponse({ error: "internal server error" }, 500);
    }
  },
} satisfies ExportedHandler<Env>;
