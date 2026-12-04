import { afterEach, describe, expect, it, vi } from "vitest";
import { generateChatReply } from "../src/gemini.js";
import worker from "../src/index.js";
import { verifySecret } from "../src/security.js";
import { sanitizeTelegramHtml, splitMessage, stripHtmlTags } from "../src/telegram.js";
import type { AppEnv } from "../src/types.js";

function createMockKV(): KVNamespace {
  const store = new Map<string, string>();
  return {
    get: async (key: string, type?: unknown) => {
      const val = store.get(key) ?? null;
      if (val === null) return null;
      if (type === "json") return JSON.parse(val);
      return val;
    },
    put: async (key: string, value: string) => {
      store.set(key, value);
    },
    delete: async (key: string) => {
      store.delete(key);
    },
    list: async () => ({ keys: [], list_complete: true, cacheStatus: null }),
    getWithMetadata: async () => ({ value: null, metadata: null, cacheStatus: null }),
  } as unknown as KVNamespace;
}

function createMockEnv(overrides: Partial<AppEnv> = {}): AppEnv {
  return {
    REPORT_KV: createMockKV(),
    TELEGRAM_TOKEN: "123456:TEST_TOKEN",
    TELEGRAM_CHAT_ID: "999888777",
    GEMINI_API_KEY: "test_gemini_key",
    WEBHOOK_SECRET: "super-secret-webhook-token",
    REPORT_SYNC_SECRET: "super-secret-sync-token",
    ...overrides,
  };
}

function createMockContext(): { ctx: ExecutionContext; pending: Promise<unknown>[] } {
  const pending: Promise<unknown>[] = [];
  const ctx = {
    waitUntil(promise: Promise<unknown>) {
      pending.push(promise);
    },
    passThroughOnException() {},
  } as unknown as ExecutionContext;
  return { ctx, pending };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("verifySecret", () => {
  it("matches identical secrets and trims outer whitespace", async () => {
    expect(await verifySecret("abc123", "abc123")).toBe(true);
    expect(await verifySecret(" abc123 ", "abc123\n")).toBe(true);
  });

  it("rejects mismatched, empty, or different-length secrets", async () => {
    expect(await verifySecret("abc123", "abc124")).toBe(false);
    expect(await verifySecret("short", "much-longer-secret")).toBe(false);
    expect(await verifySecret("", "abc123")).toBe(false);
    expect(await verifySecret(null, "abc123")).toBe(false);
    expect(await verifySecret("abc123", "")).toBe(false);
  });
});

describe("telegram HTML sanitizer and splitter", () => {
  it("escapes special characters and closes unclosed tags", () => {
    const raw =
      "### 시황\n**S&P 500**: A < B & C > D\n<p>본문 <strong>강조</strong></p>\n<tg-spoiler>숨김 <b>미닫힘";
    const cleaned = sanitizeTelegramHtml(raw);
    expect(cleaned).toContain("<b>시황</b>");
    expect(cleaned).toContain("<b>S&amp;P 500</b>: A &lt; B &amp; C &gt; D");
    expect(cleaned).toContain("<b>강조</b>");
    expect(cleaned).toContain("<tg-spoiler>숨김 <b>미닫힘</b></tg-spoiler>");
  });

  it("balances tags across split chunks without creating empty tag chunks", () => {
    const text = `<b>헤더</b>\n\n<tg-spoiler>${"가나다라마바사아자차카타파하 ".repeat(14).trim()}</tg-spoiler>`;
    const chunks = splitMessage(text, 120);
    expect(chunks.length).toBeGreaterThan(1);
    for (const chunk of chunks) {
      expect(chunk.length).toBeLessThanOrEqual(120);
      expect(stripHtmlTags(chunk).trim().length).toBeGreaterThan(0);
      const openCount = (chunk.match(/<tg-spoiler>/g) ?? []).length;
      const closeCount = (chunk.match(/<\/tg-spoiler>/g) ?? []).length;
      expect(openCount).toBe(closeCount);
    }
  });
});

describe("worker routes", () => {
  it("returns health status and syncs report into KV", async () => {
    const env = createMockEnv();
    const { ctx } = createMockContext();

    const healthBefore = await worker.fetch(new Request("https://bot.test/health"), env, ctx);
    expect(healthBefore.status).toBe(200);
    expect(await healthBefore.json()).toMatchObject({ ok: true, has_latest_report: false });

    const unauthSync = await worker.fetch(
      new Request("https://bot.test/sync-report", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Report-Sync-Secret": "wrong" },
        body: JSON.stringify({ date: "2026년 11월 22일 (일)", report: "본문" }),
      }),
      env,
      ctx,
    );
    expect(unauthSync.status).toBe(401);

    const validSync = await worker.fetch(
      new Request("https://bot.test/sync-report", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Report-Sync-Secret": "super-secret-sync-token",
        },
        body: JSON.stringify({
          date: "2026년 11월 22일 (일)",
          mode: "daily",
          market_summary: "S&P 500: 6,910.39",
          news_summary: "주요 뉴스",
          report: "오늘 아침 브리핑 전문입니다.",
        }),
      }),
      env,
      ctx,
    );
    expect(validSync.status).toBe(200);
    expect(await validSync.json()).toEqual({ ok: true, saved_date: "2026-11-22" });

    const healthAfter = await worker.fetch(new Request("https://bot.test/health"), env, ctx);
    expect(await healthAfter.json()).toMatchObject({
      ok: true,
      has_latest_report: true,
      latest_report_date: "2026년 11월 22일 (일)",
    });

    const unauthLatest = await worker.fetch(
      new Request("https://bot.test/latest-report", {
        headers: { "X-Report-Sync-Secret": "wrong" },
      }),
      env,
      ctx,
    );
    expect(unauthLatest.status).toBe(401);

    const validLatest = await worker.fetch(
      new Request("https://bot.test/latest-report", {
        headers: { "X-Report-Sync-Secret": "super-secret-sync-token" },
      }),
      env,
      ctx,
    );
    expect(validLatest.status).toBe(200);
    expect(await validLatest.json()).toMatchObject({
      ok: true,
      report: {
        date: "2026년 11월 22일 (일)",
        report: "오늘 아침 브리핑 전문입니다.",
      },
    });

    const unauthRecent = await worker.fetch(
      new Request("https://bot.test/recent-reports?days=7", {
        headers: { "X-Report-Sync-Secret": "wrong" },
      }),
      env,
      ctx,
    );
    expect(unauthRecent.status).toBe(401);

    const todayKstIso = new Date(Date.now() + 9 * 3600 * 1000).toISOString().slice(0, 10);
    await env.REPORT_KV.put(
      `report:${todayKstIso}`,
      JSON.stringify({
        date: "테스트 리포트",
        mode: "daily",
        market_summary: "S&P 500",
        news_summary: "뉴스",
        report: "1. ⚡ 주간 아카이브 테스트",
        synced_at: new Date().toISOString(),
      }),
    );

    const validRecent = await worker.fetch(
      new Request("https://bot.test/recent-reports?days=7", {
        headers: { "X-Report-Sync-Secret": "super-secret-sync-token" },
      }),
      env,
      ctx,
    );
    expect(validRecent.status).toBe(200);
    const recentBody = (await validRecent.json()) as { ok: boolean; reports: Array<{ date: string }> };
    expect(recentBody.ok).toBe(true);
    expect(recentBody.reports.some((r) => r.date === "테스트 리포트")).toBe(true);
  });

  it("authenticates webhook secret, ignores unauthorized chats, and answers /리포트", async () => {
    const env = createMockEnv();
    const sentPayloads: Array<{ url: string; body: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      sentPayloads.push({ url, body });
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    // Sync a report first
    const syncCtx = createMockContext();
    await worker.fetch(
      new Request("https://bot.test/sync-report", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Report-Sync-Secret": "super-secret-sync-token",
        },
        body: JSON.stringify({
          date: "2026년 11월 22일 (일)",
          mode: "daily",
          report: "아침 리포트 테스트 본문 & S&P 500",
        }),
      }),
      env,
      syncCtx.ctx,
    );

    // 1. Unauthorized webhook secret -> 401
    const badWebhook = await worker.fetch(
      new Request("https://bot.test/webhook", {
        method: "POST",
        headers: { "X-Telegram-Bot-Api-Secret-Token": "wrong" },
        body: JSON.stringify({ update_id: 1 }),
      }),
      env,
      createMockContext().ctx,
    );
    expect(badWebhook.status).toBe(401);

    // 2. Unauthorized chat ID -> 200 OK and sends zero Telegram replies
    const callsBeforeIgnored = sentPayloads.length;
    const otherChatResp = await worker.fetch(
      new Request("https://bot.test/webhook", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Telegram-Bot-Api-Secret-Token": "super-secret-webhook-token",
        },
        body: JSON.stringify({
          update_id: 2,
          message: {
            message_id: 10,
            chat: { id: 111222333, type: "private" },
            date: 1795340000,
            text: "/리포트",
          },
        }),
      }),
      env,
      createMockContext().ctx,
    );
    expect(otherChatResp.status).toBe(200);
    expect(sentPayloads.length).toBe(callsBeforeIgnored);

    // 3. Authorized chat ID requesting /리포트 -> replies before fetch resolves
    const ownerResp = await worker.fetch(
      new Request("https://bot.test/webhook", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Telegram-Bot-Api-Secret-Token": "super-secret-webhook-token",
        },
        body: JSON.stringify({
          update_id: 3,
          message: {
            message_id: 11,
            chat: { id: 999888777, type: "private" },
            date: 1795340001,
            text: "/리포트",
          },
        }),
      }),
      env,
      createMockContext().ctx,
    );
    expect(ownerResp.status).toBe(200);

    const msgCall = sentPayloads.find((p) => p.url.endsWith("/sendMessage"));
    expect(msgCall).toBeDefined();
    expect(String(msgCall!.body.text)).toContain("아침 리포트 테스트 본문 &amp; S&amp;P 500");
  });
});

describe("generateChatReply", () => {
  it("falls back to next candidate and caches working model config in KV", async () => {
    const env = createMockEnv();
    const calledModels: Array<{ url: string; body: Record<string, unknown> }> = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calledModels.push({ url, body });

      // Simulate first attempt (gemini-3.6-flash no-thinking) returning 400
      if (calledModels.length === 1) {
        return new Response(JSON.stringify({ error: "unsupported thinkingBudget" }), { status: 400 });
      }
      // Second attempt (gemini-flash-lite-latest) succeeds
      return new Response(
        JSON.stringify({
          candidates: [
            {
              content: {
                parts: [
                  { thought: true, text: "internal reasoning" },
                  { text: "<b>답변</b> 테스트 완료" },
                ],
              },
            },
          ],
        }),
        { status: 200 },
      );
    });

    const reply = await generateChatReply(env, "system", [], "안녕?");
    expect(reply).toBe("<b>답변</b> 테스트 완료");
    expect(calledModels[0].url).toContain("gemini-3.6-flash:generateContent");
    expect(calledModels[1].url).toContain("gemini-flash-lite-latest:generateContent");

    const cachedRaw = await env.REPORT_KV.get("working_gemini_model");
    expect(JSON.parse(String(cachedRaw))).toEqual({
      model: "gemini-flash-lite-latest",
      disableThinking: false,
    });
  });
});
