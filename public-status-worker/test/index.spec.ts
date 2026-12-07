import { describe, it, expect, beforeEach } from "vitest";
import { SELF, env } from "cloudflare:test";

const TEST_TOKEN = "test-super-secret-push-token-123456";

function makeValidSnapshot(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    schema_version: 1,
    generated_at: new Date().toISOString(),
    push_interval_seconds: 180,
    status: {
      monitor_state: "ok",
      router_ok: true,
      external_ok: true,
      stability_level: "good",
      stability_label: "安定",
      today_date: "2026-12-04",
      today_success_rate: 99.95,
      today_cycles: 480,
      today_router_failures: 0,
      today_external_failures: 0,
      today_reboots: 0,
      month_reboots: 1,
      total_reboots: 4,
    },
    quality: {
      available: true,
      latest: {
        icmp_lan: { ts: 1796348400, ok: true, latency_ms: 1.2, loss_pct: 0, jitter_ms: 0.2 },
        icmp_ext_v4: { ts: 1796348400, ok: true, latency_ms: 12.4, loss_pct: 0, jitter_ms: 0.8 },
        icmp_ext_v6: { ts: 1796348400, ok: true, latency_ms: 13.1, loss_pct: 0, jitter_ms: 0.9 },
        dns_router: { ts: 1796348400, ok: true, latency_ms: 2.1, loss_pct: null, jitter_ms: null },
        dns_ext: { ts: 1796348400, ok: true, latency_ms: 9.8, loss_pct: null, jitter_ms: null },
        http_ext: { ts: 1796348400, ok: true, latency_ms: 42.5, loss_pct: null, jitter_ms: null },
      },
      status_bars_24h: {
        series: {
          icmp_lan: [{ ts: 1796346600, status: "ok", samples: 10, avg_latency_ms: 1.2, avg_loss_pct: 0 }],
        },
      },
      timeseries: {
        "24h": {
          icmp_lan: [{ ts: 1796348400, latency_ms: 1.2, loss_pct: 0, jitter_ms: 0.2, ok: true }],
        },
        "7d": {
          icmp_lan: [{ ts: 1796348400, latency_ms: 1.2, loss_pct: 0, jitter_ms: 0.2, ok: true }],
        },
      },
    },
    history: {
      recent_incidents: [
        {
          started_at: "2026-12-03T14:10:00+09:00",
          ended_at: "2026-12-03T14:12:00+09:00",
          duration_seconds: 120,
          kind: "external_loss",
          label: "外部回線パケットロス",
          severity: "warn",
          status: "resolved",
        },
      ],
      recent_reboots: [
        {
          ts_iso: "2026-12-01T03:05:00+09:00",
          reason_code: "external_unreachable",
          reason_label: "外部疎通不可",
        },
      ],
    },
    ...overrides,
  };
}

async function putSnapshot(
  body: unknown,
  options: { token?: string | null; contentType?: string } = {}
): Promise<Response> {
  const headers: Record<string, string> = {};
  if (options.contentType !== undefined) {
    headers["Content-Type"] = options.contentType;
  } else {
    headers["Content-Type"] = "application/json";
  }
  if (options.token !== null) {
    headers["Authorization"] = `Bearer ${options.token ?? TEST_TOKEN}`;
  }
  const serialized = typeof body === "string" ? body : JSON.stringify(body);
  return SELF.fetch("https://status-3.5mbps.net/api/internal/snapshot", {
    method: "PUT",
    headers,
    body: serialized,
  });
}

describe("router-monitor-public-status worker", () => {
  beforeEach(async () => {
    await env.STATUS_KV.delete("snapshot:latest");
    await caches.default.delete("https://status-3.5mbps.net/api/public/status");
    // Ensure PUSH_TOKEN is set for tests unless overridden
    (env as { PUSH_TOKEN?: string }).PUSH_TOKEN = TEST_TOKEN;
  });

  it("returns 503 when KV snapshot is unavailable", async () => {
    const res = await SELF.fetch("https://status-3.5mbps.net/api/public/status");
    expect(res.status).toBe(503);
    const data = await res.json<{ available: boolean; stale: boolean; error: string }>();
    expect(data).toEqual({
      available: false,
      stale: true,
      error: "status snapshot unavailable",
    });
    expect(res.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect(res.headers.get("X-Frame-Options")).toBe("DENY");
  });

  it("fails closed with 503 when PUSH_TOKEN is missing", async () => {
    (env as { PUSH_TOKEN?: string }).PUSH_TOKEN = "";
    const res = await putSnapshot(makeValidSnapshot());
    expect(res.status).toBe(503);
  });

  it("rejects unauthorized PUT with 401", async () => {
    const noAuth = await putSnapshot(makeValidSnapshot(), { token: null });
    expect(noAuth.status).toBe(401);

    const wrongAuth = await putSnapshot(makeValidSnapshot(), { token: "wrong-token" });
    expect(wrongAuth.status).toBe(401);
  });

  it("returns 405 for unsupported methods on /api/* and 404 for unknown /api/*", async () => {
    const postInternal = await SELF.fetch("https://status-3.5mbps.net/api/internal/snapshot", {
      method: "POST",
    });
    expect(postInternal.status).toBe(405);
    expect(postInternal.headers.get("Allow")).toBe("PUT");

    const delPublic = await SELF.fetch("https://status-3.5mbps.net/api/public/status", {
      method: "DELETE",
    });
    expect(delPublic.status).toBe(405);
    expect(delPublic.headers.get("Allow")).toBe("GET, HEAD");

    const unknownApi = await SELF.fetch("https://status-3.5mbps.net/api/does-not-exist");
    expect(unknownApi.status).toBe(404);
  });

  it("rejects non-JSON Content-Type with 415", async () => {
    const res = await putSnapshot(makeValidSnapshot(), { contentType: "text/plain" });
    expect(res.status).toBe(415);
  });

  it("rejects oversized body (> 256 KB) with 413", async () => {
    const largeString = "a".repeat(270_000);
    const res = await putSnapshot(
      makeValidSnapshot({
        status: { note: largeString },
      })
    );
    expect(res.status).toBe(413);
  });

  it("rejects forbidden keys and unexpected top-level keys with 400", async () => {
    const withForbiddenKey = makeValidSnapshot({
      history: {
        recent_incidents: [{ kind: "loss", target: "1.1.1.1" }],
        recent_reboots: [],
      },
    });
    const res1 = await putSnapshot(withForbiddenKey);
    expect(res1.status).toBe(400);

    const withWanIpKey = makeValidSnapshot({
      status: { wan_ip: "203.0.113.1" },
    });
    const res2 = await putSnapshot(withWanIpKey);
    expect(res2.status).toBe(400);

    for (const syncedKey of ["ip_address", "previous_ip"]) {
      const withSyncedKey = makeValidSnapshot({
        status: { [syncedKey]: "8.8.8.8" },
      });
      const resSynced = await putSnapshot(withSyncedKey);
      expect(resSynced.status).toBe(400);
    }

    const withExtraTopKey = { ...makeValidSnapshot(), extra_field: 123 };
    const res3 = await putSnapshot(withExtraTopKey);
    expect(res3.status).toBe(400);
  });

  it("rejects RFC1918, CGNAT, loopback, link-local, unspecified, IPv6, and global IP literals with 400", async () => {
    for (const ip of [
      "0.0.0.0",
      "192.168.1.1",
      "10.0.0.5",
      "172.16.12.3",
      "100.64.0.1",
      "127.0.0.1",
      "127.255.0.1",
      "169.254.169.254",
      "203.0.113.10",
      "::",
      "::1",
      "0::1",
      "::0001",
      "0:0:0:0:0:0:0:1",
      "0:0:0:0:0:ffff:c0a8:0101",
      "::ffff:127.0.0.1",
      "::ffff:7f00:1",
      "fe80::1",
      "fd12:3456:789a::1",
      "2001:db8::1",
    ]) {
      const payload = makeValidSnapshot({
        status: { monitor_state: `ok via ${ip}` },
      });
      const res = await putSnapshot(payload);
      expect(res.status).toBe(400);
    }
  });

  it("rejects deeply nested JSON payloads with 400 instead of crashing with 500", async () => {
    let deep: Record<string, unknown> = { leaf: "ok" };
    for (let i = 0; i < 25; i++) {
      deep = { child: deep };
    }
    const res = await putSnapshot(makeValidSnapshot({ status: deep }));
    expect(res.status).toBe(400);
    const body = await res.json<{ error: string }>();
    expect(body.error).toContain("nesting depth");
  });

  it("accepts valid PUT and serves GET/HEAD /api/public/status with ETag and 304", async () => {
    const snap = makeValidSnapshot();
    const putRes = await putSnapshot(snap);
    expect(putRes.status).toBe(200);
    const putBody = await putRes.json<{ ok: boolean; bytes: number; generated_at: string }>();
    expect(putBody.ok).toBe(true);
    expect(putBody.bytes).toBeGreaterThan(0);
    expect(putBody.generated_at).toBe(snap.generated_at);

    const getRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status");
    expect(getRes.status).toBe(200);
    const etag = getRes.headers.get("ETag");
    expect(etag).toBeTruthy();
    expect(getRes.headers.get("Cache-Control")).toBe("public, max-age=60, stale-while-revalidate=120");
    expect(getRes.headers.get("Content-Security-Policy")).toContain("default-src 'self'");
    expect(getRes.headers.get("Content-Security-Policy")).toContain("base-uri 'none'");
    expect(getRes.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect(getRes.headers.get("X-Frame-Options")).toBe("DENY");
    expect(getRes.headers.get("Referrer-Policy")).toBe("no-referrer");

    const statusJson = await getRes.json<{
      schema_version: number;
      server_time: string;
      age_seconds: number;
      stale: boolean;
    }>();
    expect(statusJson.schema_version).toBe(1);
    expect(typeof statusJson.server_time).toBe("string");
    expect(statusJson.age_seconds).toBeLessThan(30);
    expect(statusJson.stale).toBe(false);

    const notModRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status", {
      headers: { "If-None-Match": etag! },
    });
    expect(notModRes.status).toBe(304);

    const weakNotModRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status", {
      headers: { "If-None-Match": `W/${etag!}` },
    });
    expect(weakNotModRes.status).toBe(304);

    const multiNotModRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status", {
      headers: { "If-None-Match": `"other-etag", W/${etag!}, "another"` },
    });
    expect(multiNotModRes.status).toBe(304);

    const wildcardNotModRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status", {
      headers: { "If-None-Match": "*" },
    });
    expect(wildcardNotModRes.status).toBe(304);

    const mismatchRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status", {
      headers: { "If-None-Match": `"non-matching-etag"` },
    });
    expect(mismatchRes.status).toBe(200);

    const headRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status", {
      method: "HEAD",
    });
    expect(headRes.status).toBe(200);
    expect(await headRes.text()).toBe("");
  });

  it("computes freshness from worker received_at rather than skewed sender clock, with legacy fallback", async () => {
    const twentyMinutesAgo = new Date(Date.now() - 20 * 60 * 1000).toISOString();
    const skewedSnap = makeValidSnapshot({
      generated_at: twentyMinutesAgo,
      push_interval_seconds: 180,
    });
    const putRes = await putSnapshot(skewedSnap);
    expect(putRes.status).toBe(200);

    // Freshly received snapshot must not be marked stale even if sender clock was behind
    const freshRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status");
    expect(freshRes.status).toBe(200);
    const freshBody = await freshRes.json<{ stale: boolean; age_seconds: number; received_at?: string }>();
    expect(freshBody.stale).toBe(false);
    expect(freshBody.age_seconds).toBeLessThan(30);
    expect(typeof freshBody.received_at).toBe("string");

    // Stale when received_at metadata is older than threshold
    await env.STATUS_KV.put("snapshot:latest", JSON.stringify(makeValidSnapshot({ push_interval_seconds: 180 })), {
      metadata: { received_at: twentyMinutesAgo },
    });
    await caches.default.delete("https://status-3.5mbps.net/api/public/status");
    const staleRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status");
    expect(staleRes.status).toBe(200);
    const staleBody = await staleRes.json<{ stale: boolean; age_seconds: number }>();
    expect(staleBody.stale).toBe(true);
    expect(staleBody.age_seconds).toBeGreaterThanOrEqual(1190);

    // Legacy KV entry without metadata falls back to generated_at
    await env.STATUS_KV.put("snapshot:latest", JSON.stringify(skewedSnap));
    await caches.default.delete("https://status-3.5mbps.net/api/public/status");
    const legacyRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status");
    expect(legacyRes.status).toBe(200);
    const legacyBody = await legacyRes.json<{ stale: boolean; age_seconds: number }>();
    expect(legacyBody.stale).toBe(true);
    expect(legacyBody.age_seconds).toBeGreaterThanOrEqual(1190);
  });

  it("caches GET /api/public/status at edge across query strings and purges cache on PUT", async () => {
    const snap1 = makeValidSnapshot({ status: { monitor_state: "ok" } });
    expect((await putSnapshot(snap1)).status).toBe(200);

    const firstRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status");
    expect(firstRes.status).toBe(200);
    const firstEtag = firstRes.headers.get("ETag")!;

    // Delete KV underneath: cached edge response should still serve 200 (even with query bust) and 304
    await env.STATUS_KV.delete("snapshot:latest");
    const cachedRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status?bust=123");
    expect(cachedRes.status).toBe(200);
    expect(cachedRes.headers.get("ETag")).toBe(firstEtag);

    const cached304 = await SELF.fetch("https://status-3.5mbps.net/api/public/status", {
      headers: { "If-None-Match": `W/${firstEtag}` },
    });
    expect(cached304.status).toBe(304);

    // New PUT must purge edge cache so next GET serves fresh snapshot
    const snap2 = makeValidSnapshot({ status: { monitor_state: "degraded" } });
    expect((await putSnapshot(snap2)).status).toBe(200);
    const updatedRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status");
    expect(updatedRes.status).toBe(200);
    const updatedBody = await updatedRes.json<{ status: { monitor_state: string } }>();
    expect(updatedBody.status.monitor_state).toBe("degraded");

    // Recompute freshness even on edge cache hit (no frozen stale: false)
    const twentyMinutesAgo = new Date(Date.now() - 20 * 60 * 1000).toISOString();
    await caches.default.put(
      "https://status-3.5mbps.net/api/public/status",
      new Response(JSON.stringify(makeValidSnapshot({ push_interval_seconds: 180 })), {
        status: 200,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": "public, max-age=60",
          "X-Snapshot-Received-At": twentyMinutesAgo,
        },
      })
    );
    await env.STATUS_KV.delete("snapshot:latest");
    const recomputedRes = await SELF.fetch("https://status-3.5mbps.net/api/public/status");
    expect(recomputedRes.status).toBe(200);
    const recomputedBody = await recomputedRes.json<{ stale: boolean; age_seconds: number }>();
    expect(recomputedBody.stale).toBe(true);
    expect(recomputedBody.age_seconds).toBeGreaterThanOrEqual(1190);
  });

  it("serves static HTML with security headers on /", async () => {
    const res = await SELF.fetch("https://status-3.5mbps.net/");
    expect(res.status).toBe(200);
    expect(res.headers.get("Content-Type")).toContain("text/html");
    expect(res.headers.get("Content-Security-Policy")).toContain("default-src 'self'");
    expect(res.headers.get("Content-Security-Policy")).toContain("object-src 'none'");
    expect(res.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect(res.headers.get("X-Frame-Options")).toBe("DENY");
  });

  it("rejects oversized arrays (> 500 elements) in snapshot with 400", async () => {
    const hugeArraySnapshot = makeValidSnapshot({
      history: {
        recent_incidents: Array.from({ length: 501 }, () => ({ kind: "high_latency" })),
        recent_reboots: [],
      },
    });
    const res = await SELF.fetch("https://status-3.5mbps.net/api/internal/snapshot", {
      method: "PUT",
      headers: {
        Authorization: `Bearer ${TEST_TOKEN}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(hugeArraySnapshot),
    });
    expect(res.status).toBe(400);
    const body = await res.json<{ error: string }>();
    expect(body.error).toContain("exceeds maximum length");
  });
});
