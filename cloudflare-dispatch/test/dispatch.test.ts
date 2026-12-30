import { afterEach, describe, expect, it, vi } from "vitest";

import worker, {
  dispatchWorkflow,
  isSundayKst,
  kstParts,
  normalizeMode,
} from "../src/index";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("kstParts / sunday guard", () => {
  it("UTC 일~금 22:12 = KST 월~토 07:12 (발송 대상)", () => {
    const kst = kstParts(new Date("2026-12-29T22:12:00Z")); // 화 UTC → 수 KST
    expect(kst.isoDate).toBe("2026-12-30");
    expect(kst.hour).toBe(7);
    expect(kst.minute).toBe(12);
    expect(kst.weekday).toBe(3);
    expect(isSundayKst(new Date("2026-12-29T22:12:00Z"))).toBe(false);
    expect(isSundayKst(new Date("2027-01-01T22:12:00Z"))).toBe(false); // KST 토 07:12 (금요일 미국장 마감)
  });

  it("KST 일요일만 건너뛰도록 판정", () => {
    expect(isSundayKst(new Date("2027-01-02T22:12:00Z"))).toBe(true); // KST 일 07:12
  });
});

describe("normalizeMode", () => {
  it("허용된 모드만 통과, 나머지는 auto", () => {
    expect(normalizeMode("WEEKLY")).toBe("weekly");
    expect(normalizeMode(" daily ")).toBe("daily");
    expect(normalizeMode(undefined)).toBe("auto");
    expect(normalizeMode("nonsense")).toBe("auto");
  });
});

describe("dispatchWorkflow", () => {
  it("정시 디스패치: URL·본문·헤더가 GitHub API 규격과 일치", async () => {
    const fetchMock = vi.fn(async () => new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);

    const result = await dispatchWorkflow(
      {
        GITHUB_DISPATCH_TOKEN: "tok",
        GITHUB_REPO: "nomark0417-del/Alerts_evt",
        GITHUB_WORKFLOW_FILE: "daily_report.yml",
        GITHUB_REF: "main",
      },
      { trigger: "cron:12 22 * * SUN-FRI" }
    );

    expect(result.ok).toBe(true);
    expect(result.status).toBe(204);
    expect(result.attempts).toBe(1);

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(
      "https://api.github.com/repos/nomark0417-del/Alerts_evt/actions/workflows/daily_report.yml/dispatches"
    );
    // force 입력은 워크플로에 정의되기 전까지 보내지 않는다(422 방지)
    expect(init.body).toBe(JSON.stringify({ ref: "main", inputs: { mode: "auto" } }));
    const headers = init.headers as Record<string, string>;
    expect(headers.Authorization).toBe("Bearer tok");
    expect(headers["X-GitHub-Api-Version"]).toBe("2022-11-28");
    expect(headers["User-Agent"]).toBeTruthy();
  });

  it("토큰이 없으면 GitHub을 호출하지 않고 건너뛴다", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    const result = await dispatchWorkflow({}, { trigger: "cron" });
    expect(result.ok).toBe(false);
    expect(result.reason).toBe("missing_token");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("422(정의되지 않은 입력 등)는 재시도하지 않고 즉시 실패", async () => {
    const fetchMock = vi.fn(
      async () => new Response('{"message":"Unexpected inputs"}', { status: 422 })
    );
    vi.stubGlobal("fetch", fetchMock);

    const result = await dispatchWorkflow({ GITHUB_DISPATCH_TOKEN: "tok" }, { trigger: "manual" });
    expect(result.ok).toBe(false);
    expect(result.status).toBe(422);
    expect(result.reason).toBe("github_error");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("5xx는 잠시 뒤 한 번 더 시도해 성공한다", async () => {
    let calls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        calls += 1;
        return calls === 1
          ? new Response("upstream error", { status: 500 })
          : new Response(null, { status: 204 });
      })
    );

    const result = await dispatchWorkflow({ GITHUB_DISPATCH_TOKEN: "tok" }, { trigger: "cron" });
    expect(result.ok).toBe(true);
    expect(result.attempts).toBe(2);
    expect(calls).toBe(2);
  }, 20_000);
});

describe("fetch 핸들러", () => {
  it("/health는 설정 상태와 KST 시각을 돌려준다", async () => {
    const res = await worker.fetch(new Request("https://x.test/health"), {
      GITHUB_DISPATCH_TOKEN: "tok",
      DISPATCH_MODE: "auto",
    });
    expect(res.status).toBe(200);
    const body = (await res.json()) as Record<string, unknown>;
    expect(body.ok).toBe(true);
    expect(body.has_token).toBe(true);
    expect(String(body.cron_kst)).toContain("07:12");
  });

  it("POST /dispatch는 DISPATCH_SECRET이 설정되면 헤더를 요구한다", async () => {
    const unauthorized = await worker.fetch(new Request("https://x.test/dispatch", { method: "POST" }), {
      GITHUB_DISPATCH_TOKEN: "tok",
      DISPATCH_SECRET: "s3cret",
    });
    expect(unauthorized.status).toBe(401);

    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 204 })));
    const ok = await worker.fetch(
      new Request("https://x.test/dispatch?mode=weekly", {
        method: "POST",
        headers: { "X-Dispatch-Secret": "s3cret" },
      }),
      { GITHUB_DISPATCH_TOKEN: "tok", DISPATCH_SECRET: "s3cret" }
    );
    expect(ok.status).toBe(200);
  });

  it("그 밖의 경로는 404", async () => {
    const res = await worker.fetch(new Request("https://x.test/nope"), {});
    expect(res.status).toBe(404);
  });
});
