import type { AppEnv, ChatTurn, StoredReport } from "./types.js";

const WORKING_MODEL_KEY = "working_gemini_model";
const WORKING_MODEL_TTL_SECONDS = 21600; // 6 hours

interface ModelAttempt {
  model: string;
  disableThinking: boolean;
  timeoutMs: number;
}

interface CachedModelConfig {
  model: string;
  disableThinking: boolean;
}

const STATIC_MODEL_ATTEMPTS: ModelAttempt[] = [
  { model: "gemini-3.6-flash", disableThinking: true, timeoutMs: 12000 },
  { model: "gemini-flash-lite-latest", disableThinking: false, timeoutMs: 20000 },
  { model: "gemini-3.6-flash", disableThinking: false, timeoutMs: 25000 },
  { model: "gemini-flash-latest", disableThinking: false, timeoutMs: 20000 },
];

const EXCLUDED_MODEL_KEYWORDS = [
  "embedding",
  "vision",
  "tts",
  "image",
  "audio",
  "robotics",
  "computer-use",
  "deep-research",
  "gemma",
  "learnlm",
  "aqa",
  "bison",
];

function truncateText(text: string, maxChars: number): string {
  if (text.length <= maxChars) {
    return text;
  }
  return `${text.slice(0, maxChars - 3).trimEnd()}...`;
}

/** Build Gemini system prompt grounded in the latest morning report stored in KV. */
export function buildChatSystemPrompt(latestReport: StoredReport | null): string {
  const baseRules = `당신은 글로벌 매크로 전략가이자 개인투자자 전담 애널리스트 AI입니다.
매일 아침 사용자에게 보낸 거시경제·투자 브리핑을 바탕으로 텔레그램 채팅방에서 후속 질문에 즉시 답변합니다.

[엄격한 답변 원칙]
1. 환각 금지: 확인되지 않은 최신 수치·발표 일정·실적 수치를 지어내지 마세요. 아래 저장된 아침 리포트 이후 실시간 시세가 궁금한 경우 /지표 명령어를 안내할 수 있습니다.
2. 투자 리딩 금지: 특정 종목 매수·매도 추천 대신 매크로 인과관계, 자산배분, 리스크 관리 관점으로 설명하세요.
3. 텔레그램 HTML 전용 출력:
   - 오직 <b>, <i>, <code>, <tg-spoiler> 태그만 사용하세요.
   - 마크다운(**, ##, *, _, \`)은 절대 사용하지 마세요.
   - 특수기호 &, <, > 는 HTML 태그 외에는 &amp;, &lt;, &gt; 로 쓰거나 →, ·, vs 로 대체하세요.
4. 깊이 있는 답변: 분량을 인위적으로 줄이지 말고, 질문의 맥락에 맞춰 핵심 근거와 매크로 인과관계를 충분히 깊이 있게 설명하세요. 단, 불필요한 반복은 피하고 문단과 굵게(<b>)를 활용해 모바일에서도 읽기 좋게 구성하세요.`;

  if (!latestReport) {
    return `${baseRules}

[아침 리포트 컨텍스트]
아직 저장된 최신 아침 리포트가 없습니다. 일반적인 거시경제·투자 원리 위주로 친절하게 답변하고, 아침 브리핑이 실행된 후에는 리포트 내용 기반 질문도 가능하다고 안내하세요.`;
  }

  return `${baseRules}

[기억 중인 최신 아침 리포트]
- 기준일: ${latestReport.date} (${latestReport.mode === "weekly" ? "주간 리뷰" : "데일리 브리핑"})
- 동기화 시각: ${latestReport.synced_at}

[아침 리포트 지표 요약]
${truncateText(latestReport.market_summary, 1800)}

[아침 리포트 핵심 뉴스]
${truncateText(latestReport.news_summary, 2200)}

[아침 리포트 전문]
${truncateText(latestReport.report, 12000)}`;
}

function scoreGeminiModel(name: string): number {
  const lower = name.toLowerCase();
  let tier = 4;
  if (lower === "gemini-flash-latest") tier = 0;
  else if (lower.includes("flash") && !lower.includes("lite")) tier = 1;
  else if (lower === "gemini-pro-latest" || (lower.includes("pro") && !lower.includes("lite"))) {
    tier = 2;
  } else if (lower === "gemini-flash-lite-latest" || lower.includes("lite")) tier = 3;

  const verMatch = lower.match(/gemini-(\d+)(?:\.(\d+))?/);
  const major = verMatch ? Number(verMatch[1]) : 0;
  const minor = verMatch?.[2] ? Number(verMatch[2]) : 0;
  const unstablePenalty = lower.includes("preview") || lower.includes("exp") ? 1 : 0;

  return tier * 10000 - (major * 100 + minor) * 10 + unstablePenalty;
}

async function discoverFallbackModels(apiKey: string): Promise<string[]> {
  try {
    const resp = await fetch("https://generativelanguage.googleapis.com/v1beta/models", {
      headers: { "x-goog-api-key": apiKey },
      signal: AbortSignal.timeout(8000),
    });
    if (!resp.ok) {
      return [];
    }
    const data = (await resp.json()) as {
      models?: Array<{ name?: string; supportedGenerationMethods?: string[] }>;
    };

    const models: string[] = [];
    for (const item of data.models ?? []) {
      const name = item.name ?? "";
      const methods = item.supportedGenerationMethods ?? [];
      if (!methods.includes("generateContent") || !name.toLowerCase().includes("gemini")) {
        continue;
      }
      const shortName = name.replace(/^models\//, "");
      if (EXCLUDED_MODEL_KEYWORDS.some((kw) => shortName.toLowerCase().includes(kw))) {
        continue;
      }
      models.push(shortName);
    }

    models.sort((a, b) => scoreGeminiModel(a) - scoreGeminiModel(b));
    return models;
  } catch {
    return [];
  }
}

interface GeminiResponse {
  candidates?: Array<{
    content?: {
      parts?: Array<{ text?: string; thought?: boolean }>;
    };
  }>;
}

async function callGeminiModel(
  apiKey: string,
  attempt: ModelAttempt,
  systemInstruction: string,
  contents: Array<{ role: "user" | "model"; parts: Array<{ text: string }> }>,
): Promise<string | null> {
  const startedAt = Date.now();
  const url = `https://generativelanguage.googleapis.com/v1beta/models/${attempt.model}:generateContent`;
  const generationConfig: Record<string, unknown> = {
    temperature: 0.4,
    topP: 0.9,
    maxOutputTokens: 4096,
  };
  if (attempt.disableThinking) {
    generationConfig.thinkingConfig = { thinkingBudget: 0 };
  }

  const resp = await fetch(url, {
    method: "POST",
    headers: {
      "x-goog-api-key": apiKey,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      systemInstruction: {
        parts: [{ text: systemInstruction }],
      },
      contents,
      generationConfig,
    }),
    signal: AbortSignal.timeout(attempt.timeoutMs),
  });

  if (!resp.ok) {
    console.log(
      JSON.stringify({
        message: "gemini_model_skipped",
        model: attempt.model,
        disable_thinking: attempt.disableThinking,
        status: resp.status,
        elapsed_ms: Date.now() - startedAt,
      }),
    );
    return null;
  }

  const data = (await resp.json()) as GeminiResponse;
  const parts = data.candidates?.[0]?.content?.parts ?? [];
  const text = parts
    .filter((part) => !part.thought && typeof part.text === "string")
    .map((part) => part.text ?? "")
    .join("")
    .trim();

  if (!text) {
    return null;
  }

  console.log(
    JSON.stringify({
      message: "gemini_reply_ok",
      model: attempt.model,
      disable_thinking: attempt.disableThinking,
      elapsed_ms: Date.now() - startedAt,
      reply_len: text.length,
    }),
  );
  return text;
}

function parseCachedModel(raw: string | null): CachedModelConfig | null {
  if (!raw) {
    return null;
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = JSON.parse(trimmed) as Partial<CachedModelConfig>;
    if (typeof parsed.model === "string" && parsed.model.trim()) {
      return {
        model: parsed.model.trim(),
        disableThinking: Boolean(parsed.disableThinking),
      };
    }
  } catch {
    return { model: trimmed, disableThinking: false };
  }
  return null;
}

/** Generate multi-turn Gemini reply using KV model cache and fast non-thinking/lite fallback. */
export async function generateChatReply(
  env: AppEnv,
  systemInstruction: string,
  history: ChatTurn[],
  userText: string,
): Promise<string> {
  const apiKey = env.GEMINI_API_KEY.trim();
  if (!apiKey) {
    throw new Error("GEMINI_API_KEY is not configured");
  }

  const contents = [
    ...history.map((turn) => ({
      role: turn.role,
      parts: [{ text: turn.text }],
    })),
    {
      role: "user" as const,
      parts: [{ text: userText }],
    },
  ];

  const cached = parseCachedModel(await env.REPORT_KV.get(WORKING_MODEL_KEY));
  const explicitModel = (env.GEMINI_MODEL ?? "").trim();

  const attempts: ModelAttempt[] = [];
  const seenKeys = new Set<string>();
  const addAttempt = (attempt: ModelAttempt) => {
    const key = `${attempt.model}:${attempt.disableThinking}`;
    if (!seenKeys.has(key)) {
      seenKeys.add(key);
      attempts.push(attempt);
    }
  };

  if (cached) {
    addAttempt({ model: cached.model, disableThinking: cached.disableThinking, timeoutMs: 20000 });
  }
  if (explicitModel) {
    addAttempt({ model: explicitModel, disableThinking: false, timeoutMs: 20000 });
  }
  for (const item of STATIC_MODEL_ATTEMPTS) {
    addAttempt(item);
  }

  const tryAttempts = async (list: ModelAttempt[]): Promise<string | null> => {
    for (const attempt of list) {
      const startedAt = Date.now();
      try {
        const reply = await callGeminiModel(apiKey, attempt, systemInstruction, contents);
        if (reply) {
          const sameAsCached =
            cached &&
            cached.model === attempt.model &&
            cached.disableThinking === attempt.disableThinking;
          if (!sameAsCached) {
            const payload: CachedModelConfig = {
              model: attempt.model,
              disableThinking: attempt.disableThinking,
            };
            await env.REPORT_KV.put(WORKING_MODEL_KEY, JSON.stringify(payload), {
              expirationTtl: WORKING_MODEL_TTL_SECONDS,
            }).catch(() => undefined);
          }
          return reply;
        }
      } catch (err) {
        console.log(
          JSON.stringify({
            message: "gemini_model_error",
            model: attempt.model,
            disable_thinking: attempt.disableThinking,
            elapsed_ms: Date.now() - startedAt,
            error: err instanceof Error ? err.message : String(err),
          }),
        );
      }
    }
    return null;
  };

  const primaryReply = await tryAttempts(attempts);
  if (primaryReply) {
    return primaryReply;
  }

  const discovered = (await discoverFallbackModels(apiKey))
    .map((model) => ({ model, disableThinking: false, timeoutMs: 20000 }))
    .filter((item) => !seenKeys.has(`${item.model}:${item.disableThinking}`));

  if (discovered.length > 0) {
    const fallbackReply = await tryAttempts(discovered.slice(0, 5));
    if (fallbackReply) {
      return fallbackReply;
    }
  }

  throw new Error("All Gemini model candidates failed");
}
