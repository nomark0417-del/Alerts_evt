import { buildChatSystemPrompt, generateChatReply } from "./gemini.js";
import { fetchLiveMarketSnapshot } from "./market.js";
import { verifySecret } from "./security.js";
import { escapeHtml, sendChatAction, sendTelegramMessage } from "./telegram.js";
import type { AppEnv, ChatTurn, StoredReport, TelegramUpdate } from "./types.js";

const LATEST_REPORT_KEY = "latest_report";
const LATEST_REPORT_TTL_SECONDS = 7 * 24 * 3600;
const ARCHIVED_REPORT_TTL_SECONDS = 30 * 24 * 3600;
const CHAT_HISTORY_TTL_SECONDS = 24 * 3600;
const MAX_CHAT_HISTORY_MESSAGES = 12; // 6 user+model turns
const DEDUP_TTL_SECONDS = 120;

function extractIsoDate(dateStr: string, syncedAt: string): string {
  const krMatch = dateStr.match(/(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일/);
  if (krMatch) {
    const [, y, m, d] = krMatch;
    return `${y}-${m.padStart(2, "0")}-${d.padStart(2, "0")}`;
  }
  const isoMatch = syncedAt.match(/(\d{4}-\d{2}-\d{2})/);
  if (isoMatch) {
    return isoMatch[1];
  }
  return new Date(Date.now() + 9 * 3600 * 1000).toISOString().slice(0, 10);
}

function buildHelpMessage(): string {
  return [
    "🤖 <b>개인투자 · 글로벌 매크로 AI 챗봇</b>",
    "",
    "매일 아침 발송된 리포트 내용을 기억하고 있어, 채팅방에서 바로 후속 질문을 하실 수 있습니다.",
    "",
    "<b>사용 가능한 명령어</b>",
    "• <code>/리포트</code> — 기억 중인 최신 아침 리포트 다시 보기",
    "• <code>/지표</code> — 현재 기준 실시간 증시·금리·환율·원자재 조회",
    "• <code>/초기화</code> — 현재 대화 문맥 초기화",
    "• <code>/도움말</code> — 명령어 안내 보기",
    "",
    "<b>질문 예시</b>",
    "• <i>\"오늘 아침 리포트에서 10Y-2Y 금리차가 내 채권 ETF에 어떤 의미야?\"</i>",
    "• <i>\"VIX가 급등할 때 개인투자자가 체크할 리스크 3가지만 알려줘\"</i>",
  ].join("\n");
}

function formatStoredReportForTelegram(stored: StoredReport): string {
  const modeLabel = stored.mode === "weekly" ? "주간 리뷰" : "데일리 브리핑";
  return [
    `🗂️ <b>저장된 최신 아침 리포트 (${escapeHtml(stored.date)} · ${modeLabel})</b>`,
    "",
    escapeHtml(stored.report),
  ].join("\n");
}

async function handleSyncReport(request: Request, env: AppEnv): Promise<Response> {
  const provided = request.headers.get("X-Report-Sync-Secret");
  if (!(await verifySecret(provided, env.REPORT_SYNC_SECRET))) {
    return Response.json({ ok: false, error: "Unauthorized" }, { status: 401 });
  }

  let body: Partial<StoredReport>;
  try {
    body = (await request.json()) as Partial<StoredReport>;
  } catch {
    return Response.json({ ok: false, error: "Invalid JSON body" }, { status: 400 });
  }

  if (!body.date || !body.report) {
    return Response.json(
      { ok: false, error: "Missing required fields: date, report" },
      { status: 400 },
    );
  }

  const syncedAt = body.synced_at || new Date().toISOString();
  const payload: StoredReport = {
    date: String(body.date),
    mode: String(body.mode || "daily"),
    market_summary: String(body.market_summary || ""),
    news_summary: String(body.news_summary || ""),
    report: String(body.report),
    synced_at: syncedAt,
  };

  const isoDate = extractIsoDate(payload.date, payload.synced_at);
  const serialized = JSON.stringify(payload);

  await Promise.all([
    env.REPORT_KV.put(LATEST_REPORT_KEY, serialized, {
      expirationTtl: LATEST_REPORT_TTL_SECONDS,
    }),
    env.REPORT_KV.put(`report:${isoDate}`, serialized, {
      expirationTtl: ARCHIVED_REPORT_TTL_SECONDS,
    }),
  ]);

  console.log(
    JSON.stringify({
      message: "report_synced",
      date: payload.date,
      iso_date: isoDate,
      mode: payload.mode,
      report_len: payload.report.length,
    }),
  );

  return Response.json({ ok: true, saved_date: isoDate });
}

async function handleTelegramUpdate(update: TelegramUpdate, env: AppEnv): Promise<void> {
  const msg = update.message;
  if (!msg?.text) {
    return;
  }

  const chatId = String(msg.chat.id);
  const text = msg.text.trim();
  if (!text) {
    return;
  }

  const dedupKey = `dedup:${update.update_id}`;
  try {
    const alreadySeen = await env.REPORT_KV.get(dedupKey);
    if (alreadySeen) {
      return;
    }
    await env.REPORT_KV.put(dedupKey, "1", { expirationTtl: DEDUP_TTL_SECONDS });
  } catch (err) {
    console.error(
      JSON.stringify({
        message: "dedup_kv_error",
        error: err instanceof Error ? err.message : String(err),
      }),
    );
  }

  try {
    await sendChatAction(env, chatId, "typing");

    const command = text.split(/\s+/)[0].split("@")[0].toLowerCase();
    const historyKey = `chat_history:${chatId}`;

    if (command === "/start" || command === "/help" || command === "/도움말") {
      await sendTelegramMessage(env, chatId, buildHelpMessage());
      return;
    }

    if (command === "/초기화" || command === "/clear") {
      await env.REPORT_KV.delete(historyKey);
      await sendTelegramMessage(
        env,
        chatId,
        "🧹 <b>대화 기록을 초기화했습니다.</b>\n저장된 최신 아침 리포트 기준에서 새 질문을 이어가실 수 있습니다.",
      );
      return;
    }

    if (command === "/리포트" || command === "/report") {
      const latestReport = await env.REPORT_KV.get<StoredReport>(LATEST_REPORT_KEY, "json");
      if (!latestReport) {
        await sendTelegramMessage(
          env,
          chatId,
          "ℹ️ 아직 저장된 아침 리포트가 없습니다. 아침 정기 리포트(또는 GitHub Actions 수동 실행) 이후부터 이 명령어로 확인하실 수 있습니다.",
        );
        return;
      }
      await sendTelegramMessage(env, chatId, formatStoredReportForTelegram(latestReport));
      return;
    }

    if (command === "/지표" || command === "/market") {
      const snapshot = await fetchLiveMarketSnapshot();
      await sendTelegramMessage(env, chatId, snapshot);
      return;
    }

    const [latestReport, existingHistory] = await Promise.all([
      env.REPORT_KV.get<StoredReport>(LATEST_REPORT_KEY, "json"),
      env.REPORT_KV.get<ChatTurn[]>(historyKey, "json"),
    ]);

    const history = Array.isArray(existingHistory) ? existingHistory : [];
    const systemPrompt = buildChatSystemPrompt(latestReport);
    const reply = await generateChatReply(env, systemPrompt, history, text);

    await sendTelegramMessage(env, chatId, reply);

    const nowIso = new Date().toISOString();
    const updatedHistory: ChatTurn[] = [
      ...history,
      { role: "user" as const, text, ts: nowIso },
      { role: "model" as const, text: reply, ts: nowIso },
    ].slice(-MAX_CHAT_HISTORY_MESSAGES);

    await env.REPORT_KV.put(historyKey, JSON.stringify(updatedHistory), {
      expirationTtl: CHAT_HISTORY_TTL_SECONDS,
    });
  } catch (err) {
    console.error(
      JSON.stringify({
        message: "webhook_processing_error",
        update_id: update.update_id,
        error: err instanceof Error ? err.message : String(err),
      }),
    );
    await sendTelegramMessage(
      env,
      chatId,
      "⚠️ 답변 생성 중 일시적인 오류가 발생했습니다. 잠시 후 다시 질문해 주세요.",
    ).catch(() => undefined);
  }
}

export default {
  async fetch(request: Request, env: AppEnv, ctx: ExecutionContext): Promise<Response> {
    try {
      const url = new URL(request.url);

      if (request.method === "GET" && url.pathname === "/health") {
        const latestReport = await env.REPORT_KV.get<StoredReport>(LATEST_REPORT_KEY, "json");
        return Response.json({
          ok: true,
          service: "alerts-evt-bot",
          has_latest_report: Boolean(latestReport),
          latest_report_date: latestReport?.date ?? null,
        });
      }

      if (request.method === "POST" && url.pathname === "/sync-report") {
        return await handleSyncReport(request, env);
      }

      if (request.method === "GET" && url.pathname === "/latest-report") {
        const provided = request.headers.get("X-Report-Sync-Secret");
        if (!(await verifySecret(provided, env.REPORT_SYNC_SECRET))) {
          return Response.json({ ok: false, error: "Unauthorized" }, { status: 401 });
        }
        const latestReport = await env.REPORT_KV.get<StoredReport>(LATEST_REPORT_KEY, "json");
        return Response.json({ ok: true, report: latestReport ?? null });
      }

      if (request.method === "GET" && url.pathname === "/recent-reports") {
        const provided = request.headers.get("X-Report-Sync-Secret");
        if (!(await verifySecret(provided, env.REPORT_SYNC_SECRET))) {
          return Response.json({ ok: false, error: "Unauthorized" }, { status: 401 });
        }
        const rawDays = Number.parseInt(url.searchParams.get("days") || "7", 10);
        const days = Number.isFinite(rawDays) ? Math.min(Math.max(rawDays, 1), 14) : 7;
        const nowKstMs = Date.now() + 9 * 3600 * 1000;
        const dateKeys: string[] = [];
        for (let i = 0; i < days; i += 1) {
          const iso = new Date(nowKstMs - i * 24 * 3600 * 1000).toISOString().slice(0, 10);
          dateKeys.push(`report:${iso}`);
        }
        const fetched = await Promise.all(
          dateKeys.map((key) => env.REPORT_KV.get<StoredReport>(key, "json")),
        );
        const reports = fetched.filter((item): item is StoredReport => Boolean(item));
        return Response.json({ ok: true, reports });
      }

      if (request.method === "POST" && url.pathname === "/webhook") {
        const providedSecret = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
        if (!(await verifySecret(providedSecret, env.WEBHOOK_SECRET))) {
          return Response.json({ ok: false, error: "Unauthorized" }, { status: 401 });
        }

        let update: TelegramUpdate;
        try {
          update = (await request.json()) as TelegramUpdate;
        } catch {
          return Response.json({ ok: false, error: "Invalid JSON" }, { status: 400 });
        }

        const msg = update.message;
        const allowedChatId = (env.TELEGRAM_CHAT_ID ?? "").trim();
        if (!msg?.text || !allowedChatId || String(msg.chat.id) !== allowedChatId) {
          console.log(
            JSON.stringify({
              message: "webhook_ignored",
              update_id: update.update_id,
              has_text: Boolean(msg?.text),
            }),
          );
          return new Response("OK", { status: 200 });
        }

        await handleTelegramUpdate(update, env);
        return new Response("OK", { status: 200 });
      }

      return Response.json({ ok: false, error: "Not found" }, { status: 404 });
    } catch (err) {
      console.error(
        JSON.stringify({
          message: "unhandled_fetch_error",
          error: err instanceof Error ? err.message : String(err),
        }),
      );
      return Response.json({ ok: false, error: "Internal server error" }, { status: 500 });
    }
  },
} satisfies ExportedHandler<AppEnv>;
