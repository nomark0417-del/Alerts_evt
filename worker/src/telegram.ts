import type { AppEnv } from "./types.js";

export const TELEGRAM_MAX_LENGTH = 3800;
const TELEGRAM_ALLOWED_TAGS = new Set(["b", "i", "code", "tg-spoiler"]);
const VALID_TAG_RE = /(<\/?(?:b|i|code|tg-spoiler)\s*>)/gi;

/** Escape special HTML characters for Telegram HTML parse_mode text segments. */
export function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

/** Decode common HTML entities back to plain text before re-escaping. */
export function unescapeHtml(text: string): string {
  return text
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;|&apos;/g, "'")
    .replace(/&#(\d+);/g, (_, dec) => String.fromCodePoint(Number(dec)))
    .replace(/&#x([0-9a-fA-F]+);/g, (_, hex) => String.fromCodePoint(parseInt(hex, 16)));
}

/** Strip all HTML tags and decode entities into clean plain text. */
export function stripHtmlTags(htmlText: string): string {
  return unescapeHtml(htmlText.replace(/<[^>]+>/g, ""));
}

/**
 * Sanitize AI output into valid Telegram HTML (only <b>, <i>, <code>, <tg-spoiler>),
 * escaping stray &, <, > outside valid tags and closing any unclosed tags.
 */
export function sanitizeTelegramHtml(text: string): string {
  if (!text) {
    return "";
  }

  let cleaned = text.trim();
  cleaned = cleaned.replace(/^```(?:html)?\s*\n?/i, "");
  cleaned = cleaned.replace(/\n?```\s*$/, "");

  cleaned = cleaned.replace(/<(\/?)strong\b[^>]*>/gi, "<$1b>");
  cleaned = cleaned.replace(/<(\/?)em\b[^>]*>/gi, "<$1i>");
  cleaned = cleaned.replace(/<br\s*\/?>/gi, "\n");
  cleaned = cleaned.replace(/<\/(?:p|div|h[1-6]|li|tr)>/gi, "\n");
  cleaned = cleaned.replace(/<li\b[^>]*>/gi, "• ");
  cleaned = cleaned.replace(
    /<\/?(?:p|div|span|u|s|del|ins|pre|blockquote|ul|ol|h[1-6]|a|hr|table|td|th|thead|tbody)(?:\s+[^>]*)?>/gi,
    "",
  );

  // Convert accidental markdown headings or **bold**
  cleaned = cleaned.replace(/^#{1,6}\s+(.+)$/gm, "<b>$1</b>");
  cleaned = cleaned.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>");

  const tokens = cleaned.split(VALID_TAG_RE);
  const out: string[] = [];
  const openStack: string[] = [];

  for (const token of tokens) {
    if (!token) {
      continue;
    }
    if (/^<\/?(?:b|i|code|tg-spoiler)\s*>$/i.test(token)) {
      const inner = token.slice(1, -1).trim().toLowerCase();
      if (inner.startsWith("/")) {
        const tagName = inner.slice(1).trim();
        if (openStack.includes(tagName)) {
          while (openStack.length > 0) {
            const top = openStack.pop()!;
            out.push(`</${top}>`);
            if (top === tagName) {
              break;
            }
          }
        }
      } else if (TELEGRAM_ALLOWED_TAGS.has(inner)) {
        openStack.push(inner);
        out.push(`<${inner}>`);
      }
    } else {
      out.push(escapeHtml(unescapeHtml(token)));
    }
  }

  while (openStack.length > 0) {
    out.push(`</${openStack.pop()}>`);
  }

  return out
    .join("")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

function advanceTagStack(segment: string, stack: string[]): string[] {
  const next = [...stack];
  const matcher = new RegExp(VALID_TAG_RE.source, "gi");
  let match: RegExpExecArray | null;
  while ((match = matcher.exec(segment)) !== null) {
    const inner = match[1].slice(1, -1).trim().toLowerCase();
    if (inner.startsWith("/")) {
      const tagName = inner.slice(1).trim();
      if (next.includes(tagName)) {
        while (next.length > 0) {
          const top = next.pop()!;
          if (top === tagName) {
            break;
          }
        }
      }
    } else if (TELEGRAM_ALLOWED_TAGS.has(inner)) {
      next.push(inner);
    }
  }
  return next;
}

function buildSplitUnits(text: string, maxLength: number): Array<[string, string]> {
  const units: Array<[string, string]> = [];
  const spoilerRe = /(<tg-spoiler>[\s\S]*?<\/tg-spoiler>)/gi;
  const segments = text.split(spoilerRe);

  for (const seg of segments) {
    if (!seg) {
      continue;
    }
    if (/^<tg-spoiler>[\s\S]*<\/tg-spoiler>$/i.test(seg) && seg.length <= maxLength - 100) {
      units.push([seg, "\n\n"]);
      continue;
    }

    for (const para of seg.split("\n\n")) {
      if (para.length <= maxLength - 100) {
        units.push([para, "\n\n"]);
      } else {
        const lines = para.split("\n");
        lines.forEach((line, idx) => {
          units.push([line, idx === 0 ? "\n\n" : "\n"]);
        });
      }
    }
  }

  return units;
}

function safeSliceEnd(text: string, start: number, limit: number): number {
  const end = Math.min(text.length, start + limit);
  if (end === text.length) {
    return end;
  }

  const lastLt = text.lastIndexOf("<", end - 1);
  const lastGt = text.lastIndexOf(">", end - 1);
  if (lastLt > lastGt && lastLt > start) {
    return lastLt;
  }

  const lastAmp = text.lastIndexOf("&", end - 1);
  const lastSemi = text.lastIndexOf(";", end - 1);
  if (lastAmp > lastSemi && end - lastAmp <= 10 && lastAmp > start) {
    return lastAmp;
  }

  return end;
}

/**
 * Split HTML text into Telegram-safe chunks while preserving <tg-spoiler> blocks
 * and balancing open HTML tags across chunk boundaries.
 */
export function splitMessage(text: string, maxLength: number = TELEGRAM_MAX_LENGTH): string[] {
  if (!text) {
    return [];
  }

  const units = buildSplitUnits(text, maxLength);
  const chunks: string[] = [];
  let openStack: string[] = [];
  let currentParts: string[] = [];
  let currentLen = 0;

  const prefixLen = (stack: string[]) => stack.reduce((acc, t) => acc + t.length + 2, 0);
  const suffixLen = (stack: string[]) => stack.reduce((acc, t) => acc + t.length + 3, 0);

  const hasRealContent = () => {
    const reopen = openStack.map((t) => `<${t}>`).join("");
    return currentParts.length > 0 && (currentParts.length > 1 || currentParts[0] !== reopen);
  };

  const flushCurrent = () => {
    if (!hasRealContent()) {
      return;
    }
    const body = currentParts.join("");
    const closing = [...openStack]
      .reverse()
      .map((t) => `</${t}>`)
      .join("");
    const candidate = (body + closing).trim();
    if (stripHtmlTags(candidate).trim()) {
      chunks.push(candidate);
    }
    const reopen = openStack.map((t) => `<${t}>`).join("");
    currentParts = reopen ? [reopen] : [];
    currentLen = reopen.length;
  };

  for (const [rawUnit, unitSep] of units) {
    let unit = rawUnit;
    while (true) {
      const hasContent = hasRealContent();
      const sep = hasContent ? unitSep : "";
      const candidateStack = advanceTagStack(unit, openStack);
      const projectedLen = currentLen + sep.length + unit.length + suffixLen(candidateStack);

      if (projectedLen <= maxLength) {
        if (sep) {
          currentParts.push(sep);
          currentLen += sep.length;
        }
        currentParts.push(unit);
        currentLen += unit.length;
        openStack = candidateStack;
        break;
      }

      if (hasContent) {
        flushCurrent();
        continue;
      }

      const avail = Math.max(50, maxLength - prefixLen(openStack) - suffixLen(openStack) - 32);
      const cut = safeSliceEnd(unit, 0, avail);
      const head = unit.slice(0, cut);
      unit = unit.slice(cut);
      currentParts.push(head);
      currentLen += head.length;
      openStack = advanceTagStack(head, openStack);
      flushCurrent();
    }
  }

  flushCurrent();
  return chunks.filter((c) => c.length > 0);
}

function normalizeBotToken(rawToken: string): string {
  const token = rawToken.trim();
  if (token.toLowerCase().startsWith("bot") && token.includes(":")) {
    return token.slice(3);
  }
  return token;
}

/** Show "typing..." status in Telegram while generating an answer. */
export async function sendChatAction(
  env: AppEnv,
  chatId: string,
  action: string = "typing",
): Promise<void> {
  const token = normalizeBotToken(env.TELEGRAM_TOKEN);
  if (!token) {
    return;
  }
  try {
    await fetch(`https://api.telegram.org/bot${token}/sendChatAction`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: chatId, action }),
      signal: AbortSignal.timeout(5000),
    });
  } catch {
    // Non-critical UX indicator; ignore failures
  }
}

/** Send sanitized HTML reply to Telegram with 429 retry and clean plain-text 400 fallback. */
export async function sendTelegramMessage(
  env: AppEnv,
  chatId: string,
  rawText: string,
): Promise<boolean> {
  const token = normalizeBotToken(env.TELEGRAM_TOKEN);
  if (!token) {
    throw new Error("TELEGRAM_TOKEN is not configured");
  }

  const sanitized = sanitizeTelegramHtml(rawText);
  const parts = splitMessage(sanitized, TELEGRAM_MAX_LENGTH);
  if (parts.length === 0) {
    return false;
  }

  const url = `https://api.telegram.org/bot${token}/sendMessage`;
  let allSuccess = true;

  for (const part of parts) {
    let sent = false;
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const resp = await fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            chat_id: chatId,
            text: part,
            parse_mode: "HTML",
            disable_web_page_preview: true,
          }),
          signal: AbortSignal.timeout(15000),
        });

        if (resp.status === 429 && attempt === 0) {
          const body = (await resp.json().catch(() => ({}))) as {
            parameters?: { retry_after?: number };
          };
          const retryAfterMs = Math.min(5000, ((body.parameters?.retry_after ?? 2) || 2) * 1000);
          await new Promise((resolve) => setTimeout(resolve, retryAfterMs));
          continue;
        }

        if (resp.status === 400) {
          const errText = await resp.text();
          console.error(
            JSON.stringify({ message: "telegram_html_rejected", status: 400, detail: errText }),
          );
          const fallbackResp = await fetch(url, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              chat_id: chatId,
              text: stripHtmlTags(part),
              disable_web_page_preview: true,
            }),
            signal: AbortSignal.timeout(15000),
          });
          sent = fallbackResp.ok;
          break;
        }

        if (resp.ok) {
          sent = true;
          break;
        }

        const errDetail = await resp.text().catch(() => "");
        console.error(
          JSON.stringify({ message: "telegram_send_failed", status: resp.status, detail: errDetail }),
        );
      } catch (err) {
        console.error(
          JSON.stringify({
            message: "telegram_send_exception",
            attempt,
            error: err instanceof Error ? err.message : String(err),
          }),
        );
      }
    }

    if (!sent) {
      allSuccess = false;
    }
  }

  return allSuccess;
}
