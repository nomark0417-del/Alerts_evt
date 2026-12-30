/**
 * Alerts_evt 07:12 KST 정시 발송 트리거
 *
 * GitHub Actions의 `schedule`은 수십 분씩 밀리기 때문에(실측: 07:12 트리거가 10:13~13:14 KST에 실행),
 * Cloudflare Worker cron이 정시에 GitHub `workflow_dispatch`를 호출해 리포트를 제시간에 띄웁니다.
 * (`workflow_dispatch`는 분 단위 정시 실행이 확인됨)
 *
 * cron: "12 22 * * 0-4" (UTC) = KST 월~금 07:12
 *   UTC 일 22:12 = KST 월 07:12 … UTC 목 22:12 = KST 금 07:12
 *   (기존 daily_report.yml의 `12 22 * * 1-5` + `12 22 * * 0` 두 줄과 같은 요일 범위)
 *
 * 필요한 시크릿: GITHUB_DISPATCH_TOKEN
 *   - fine-grained PAT, 대상 저장소 nomark0417-del/Alerts_evt, 권한 Actions: Read and write
 *   - `wrangler secret put GITHUB_DISPATCH_TOKEN`
 */

interface Env {
  GITHUB_DISPATCH_TOKEN?: string;
  GITHUB_REPO?: string;
  GITHUB_WORKFLOW_FILE?: string;
  GITHUB_REF?: string;
  DISPATCH_MODE?: string;
  DISPATCH_SECRET?: string;
}

interface ScheduledControllerLike {
  cron?: string;
  scheduledTime?: number;
  noRetry?: () => void;
}

interface ExecutionContextLike {
  waitUntil(promise: Promise<unknown>): void;
}

type ReportMode = "auto" | "daily" | "weekly";

interface DispatchResult {
  ok: boolean;
  status: number;
  attempts: number;
  repo: string;
  workflow: string;
  ref: string;
  mode: ReportMode;
  reason?: string;
  detail?: string;
}

const DEFAULT_REPO = "nomark0417-del/Alerts_evt";
const DEFAULT_WORKFLOW_FILE = "daily_report.yml";
const DEFAULT_REF = "main";
const KST_OFFSET_MS = 9 * 60 * 60 * 1000;
const RETRY_DELAYS_MS = [5_000, 10_000];
const GITHUB_API_VERSION = "2022-11-28";

function clean(value: string | undefined): string {
  return (value ?? "").trim();
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function kstParts(now: Date = new Date()): {
  isoDate: string;
  weekday: number;
  hour: number;
  minute: number;
} {
  const shifted = new Date(now.getTime() + KST_OFFSET_MS);
  return {
    isoDate: shifted.toISOString().slice(0, 10),
    weekday: shifted.getUTCDay(),
    hour: shifted.getUTCHours(),
    minute: shifted.getUTCMinutes(),
  };
}

/** KST 토·일은 리포트를 보내지 않습니다(화~토 daily, 월 weekly 편성). */
export function isWeekendKst(now: Date = new Date()): boolean {
  const { weekday } = kstParts(now);
  return weekday === 0 || weekday === 6;
}

export function normalizeMode(value: string | undefined): ReportMode {
  const normalized = clean(value).toLowerCase();
  if (normalized === "daily" || normalized === "weekly" || normalized === "auto") {
    return normalized;
  }
  return "auto";
}

function describeFailure(status: number): string {
  if (status === 401) return "토큰이 유효하지 않습니다(GITHUB_DISPATCH_TOKEN 확인)";
  if (status === 403) return "토큰 권한 부족(Actions: Read and write 필요)";
  if (status === 404) return "저장소·워크플로를 찾을 수 없음(저장소명/파일명 확인)";
  if (status === 422) return "ref 또는 inputs 값이 워크플로 정의와 맞지 않음";
  return `HTTP ${status}`;
}

async function readBodySnippet(resp: Response, limit = 300): Promise<string> {
  try {
    const text = await resp.text();
    return text.replace(/\s+/g, " ").trim().slice(0, limit);
  } catch {
    return "";
  }
}

export async function dispatchWorkflow(
  env: Env,
  options: { trigger: string; mode?: string }
): Promise<DispatchResult> {
  const repo = clean(env.GITHUB_REPO) || DEFAULT_REPO;
  const workflow = clean(env.GITHUB_WORKFLOW_FILE) || DEFAULT_WORKFLOW_FILE;
  const ref = clean(env.GITHUB_REF) || DEFAULT_REF;
  const mode = normalizeMode(options.mode ?? env.DISPATCH_MODE);
  const token = clean(env.GITHUB_DISPATCH_TOKEN);

  const base: DispatchResult = {
    ok: false,
    status: 0,
    attempts: 0,
    repo,
    workflow,
    ref,
    mode,
  };

  if (!token) {
    const result = { ...base, reason: "missing_token" };
    console.error(JSON.stringify({ message: "dispatch_skipped", trigger: options.trigger, ...result }));
    return result;
  }

  const url = `https://api.github.com/repos/${repo}/actions/workflows/${workflow}/dispatches`;
  const payload = JSON.stringify({ ref, inputs: { mode } });

  let lastStatus = 0;
  let lastDetail = "";
  const maxAttempts = RETRY_DELAYS_MS.length + 1;

  for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
    try {
      const resp = await fetch(url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": GITHUB_API_VERSION,
          "Content-Type": "application/json",
          // GitHub API는 User-Agent를 요구합니다.
          "User-Agent": "alerts-evt-dispatch-cron",
        },
        body: payload,
      });

      lastStatus = resp.status;
      if (resp.ok) {
        console.log(
          JSON.stringify({
            message: "dispatch_ok",
            trigger: options.trigger,
            repo,
            workflow,
            ref,
            mode,
            status: resp.status,
            attempts: attempt,
            kst: kstParts(),
          })
        );
        return { ...base, ok: true, status: resp.status, attempts: attempt };
      }

      lastDetail = await readBodySnippet(resp);
      const retryable = resp.status === 429 || resp.status >= 500;
      console.error(
        JSON.stringify({
          message: retryable ? "dispatch_retryable_error" : "dispatch_failed",
          trigger: options.trigger,
          status: resp.status,
          detail: describeFailure(resp.status),
          body: lastDetail,
          attempts: attempt,
        })
      );
      if (!retryable) {
        return {
          ...base,
          ok: false,
          status: resp.status,
          attempts: attempt,
          reason: "github_error",
          detail: `${describeFailure(resp.status)} ${lastDetail}`.trim(),
        };
      }
    } catch (err) {
      lastDetail = err instanceof Error ? err.message : String(err);
      console.error(
        JSON.stringify({
          message: "dispatch_network_error",
          trigger: options.trigger,
          detail: lastDetail,
          attempts: attempt,
        })
      );
    }

    if (attempt < maxAttempts) {
      await sleep(RETRY_DELAYS_MS[attempt - 1] ?? 10_000);
    }
  }

  return {
    ...base,
    ok: false,
    status: lastStatus,
    attempts: maxAttempts,
    reason: "exhausted",
    detail: lastDetail,
  };
}

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data, null, 2), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}

export default {
  async scheduled(
    controller: ScheduledControllerLike,
    env: Env,
    ctx: ExecutionContextLike
  ): Promise<void> {
    if (isWeekendKst(new Date())) {
      console.log(JSON.stringify({ message: "dispatch_skipped_weekend", cron: controller.cron }));
      return;
    }
    ctx.waitUntil(
      dispatchWorkflow(env, { trigger: `cron:${controller.cron ?? "manual"}` }).catch((err) => {
        console.error(
          JSON.stringify({
            message: "dispatch_unhandled_error",
            error: err instanceof Error ? err.message : String(err),
          })
        );
      })
    );
  },

  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);

    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      const kst = kstParts();
      return jsonResponse({
        ok: true,
        service: "alerts-evt-dispatch",
        repo: clean(env.GITHUB_REPO) || DEFAULT_REPO,
        workflow: clean(env.GITHUB_WORKFLOW_FILE) || DEFAULT_WORKFLOW_FILE,
        ref: clean(env.GITHUB_REF) || DEFAULT_REF,
        mode: normalizeMode(env.DISPATCH_MODE),
        has_token: Boolean(clean(env.GITHUB_DISPATCH_TOKEN)),
        kst_now: `${kst.isoDate} ${String(kst.hour).padStart(2, "0")}:${String(
          kst.minute
        ).padStart(2, "0")}`,
        cron_kst: "매주 월~금 07:12 KST (UTC 22:12 일~목)",
      });
    }

    if (request.method === "POST" && url.pathname === "/dispatch") {
      const expected = clean(env.DISPATCH_SECRET);
      if (expected && request.headers.get("X-Dispatch-Secret") !== expected) {
        return jsonResponse({ ok: false, error: "Unauthorized" }, 401);
      }
      const mode = normalizeMode(url.searchParams.get("mode") ?? env.DISPATCH_MODE);
      const result = await dispatchWorkflow(env, { trigger: "manual", mode });
      return jsonResponse(result, result.ok ? 200 : 502);
    }

    return jsonResponse({ ok: false, error: "Not found" }, 404);
  },
};
