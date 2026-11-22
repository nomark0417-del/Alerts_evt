import { escapeHtml } from "./telegram.js";

interface YahooChartResponse {
  chart?: {
    result?: Array<{
      timestamp?: number[];
      indicators?: {
        quote?: Array<{
          close?: Array<number | null>;
        }>;
      };
    }>;
  };
}

interface ClosePoint {
  dateLabel: string;
  value: number;
}

const YAHOO_NON_RATE_GROUPS: Array<{
  title: string;
  items: Array<{ label: string; ticker: string }>;
}> = [
  {
    title: "[증시 & 심리]",
    items: [
      { label: "🇺🇸 S&P 500", ticker: "^GSPC" },
      { label: "💻 나스닥", ticker: "^IXIC" },
      { label: "🔌 필라델피아 반도체", ticker: "^SOX" },
      { label: "🇰🇷 코스피", ticker: "^KS11" },
      { label: "📊 VIX (공포지수)", ticker: "^VIX" },
    ],
  },
  {
    title: "[외환]",
    items: [
      { label: "💵 달러 인덱스 (DXY)", ticker: "DX-Y.NYB" },
      { label: "🇰🇷 원/달러 환율", ticker: "KRW=X" },
    ],
  },
  {
    title: "[원자재 & 위험자산]",
    items: [
      { label: "🛢️ WTI 국제유가", ticker: "CL=F" },
      { label: "🥇 금 선물", ticker: "GC=F" },
      { label: "₿ 비트코인 (BTC)", ticker: "BTC-USD" },
    ],
  },
];

function formatNumber(val: number, decimals: number): string {
  return val.toLocaleString("en-US", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

function formatMetricLine(
  label: string,
  ticker: string,
  points: ClosePoint[],
  isRate: boolean,
): string {
  if (points.length === 0) {
    return `- ${label}: 데이터 수신 없음`;
  }
  const latest = points[points.length - 1];
  if (points.length === 1) {
    const valStr = isRate
      ? `${latest.value.toFixed(2)}%`
      : formatNumber(latest.value, ticker === "BTC-USD" ? 0 : 2);
    return `- ${label}: ${valStr} (비교 데이터 부족) [${latest.dateLabel}]`;
  }

  const prev = points[points.length - 2];
  const prev5d = points.length >= 6 ? points[points.length - 6] : null;

  if (isRate) {
    const bp = (latest.value - prev.value) * 100;
    const sign = bp > 0 ? "+" : "";
    let trend = "";
    if (prev5d) {
      const bp5 = (latest.value - prev5d.value) * 100;
      const sign5 = bp5 > 0 ? "+" : "";
      trend = ` | 5D ${sign5}${bp5.toFixed(0)}bp`;
    }
    return `- ${label}: ${latest.value.toFixed(2)}% (${sign}${bp.toFixed(1)}bp${trend}) [${latest.dateLabel}]`;
  }

  const valStr = formatNumber(latest.value, ticker === "BTC-USD" ? 0 : 2);
  const pct = prev.value !== 0 ? ((latest.value - prev.value) / prev.value) * 100 : 0;
  const sign = pct > 0 ? "+" : "";
  let trend = "";
  if (prev5d && prev5d.value !== 0) {
    const pct5 = ((latest.value - prev5d.value) / prev5d.value) * 100;
    const sign5 = pct5 > 0 ? "+" : "";
    trend = ` | 5D ${sign5}${pct5.toFixed(1)}%`;
  }
  return `- ${label}: ${valStr} (${sign}${pct.toFixed(2)}%${trend}) [${latest.dateLabel}]`;
}

function formatSpreadLine(
  longCurr: number,
  longPrev: number,
  shortCurr: number,
  shortPrev: number,
  label: string,
): string | null {
  if (!(longCurr > 0 && longCurr < 25 && shortCurr > 0 && shortCurr < 25)) {
    return null;
  }
  const round2 = (n: number) => Math.round(n * 100) / 100;
  const spreadNow = round2(round2(longCurr) - round2(shortCurr));
  const spreadPrev = round2(round2(longPrev) - round2(shortPrev));
  const deltaBp = Math.round((spreadNow - spreadPrev) * 1000) / 10;
  const sign = spreadNow > 0 ? "+" : "";
  const deltaSign = deltaBp > 0 ? "+" : "";
  const state = spreadNow >= 0 ? "정상" : "역전";
  return `- 📐 ${label}: ${sign}${spreadNow.toFixed(2)}%p (${deltaSign}${deltaBp.toFixed(1)}bp, ${state})`;
}

async function fetchYahooSeries(ticker: string): Promise<ClosePoint[]> {
  const url = `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(ticker)}?range=10d&interval=1d`;
  const resp = await fetch(url, {
    headers: { "User-Agent": "Mozilla/5.0" },
    signal: AbortSignal.timeout(6000),
  });
  if (!resp.ok) {
    throw new Error(`HTTP ${resp.status}`);
  }
  const data = (await resp.json()) as YahooChartResponse;
  const result = data.chart?.result?.[0];
  const timestamps = result?.timestamp ?? [];
  const closes = result?.indicators?.quote?.[0]?.close ?? [];

  const points: ClosePoint[] = [];
  for (let i = 0; i < Math.min(timestamps.length, closes.length); i++) {
    const closeVal = closes[i];
    if (typeof closeVal !== "number" || !Number.isFinite(closeVal)) {
      continue;
    }
    const dt = new Date(timestamps[i] * 1000);
    const mm = String(dt.getUTCMonth() + 1).padStart(2, "0");
    const dd = String(dt.getUTCDate()).padStart(2, "0");
    points.push({ dateLabel: `${mm}/${dd}`, value: closeVal });
  }
  return points;
}

function parseCsvLine(line: string): string[] {
  const result: string[] = [];
  let current = "";
  let inQuotes = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (ch === '"') {
      inQuotes = !inQuotes;
    } else if (ch === "," && !inQuotes) {
      result.push(current.trim());
      current = "";
    } else {
      current += ch;
    }
  }
  result.push(current.trim());
  return result;
}

async function fetchTreasuryCsvYear(
  year: number,
): Promise<Array<{ ts: number; dateLabel: string; y10: number; y2: number }>> {
  const url = `https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/${year}/all?type=daily_treasury_yield_curve&field_tdr_date_value=${year}&page&_format=csv`;
  const resp = await fetch(url, {
    headers: { "User-Agent": "Mozilla/5.0" },
    signal: AbortSignal.timeout(6000),
  });
  if (!resp.ok) {
    throw new Error(`Treasury HTTP ${resp.status}`);
  }
  const text = await resp.text();
  const lines = text.trim().split(/\r?\n/);
  if (lines.length < 2) {
    return [];
  }

  const headers = parseCsvLine(lines[0]);
  const dateIdx = headers.indexOf("Date");
  const idx10 = headers.indexOf("10 Yr");
  const idx2 = headers.indexOf("2 Yr");
  if (dateIdx < 0 || idx10 < 0 || idx2 < 0) {
    return [];
  }

  const rows: Array<{ ts: number; dateLabel: string; y10: number; y2: number }> = [];
  for (const line of lines.slice(1)) {
    const cols = parseCsvLine(line);
    const dateStr = cols[dateIdx] ?? "";
    const y10 = Number(cols[idx10]);
    const y2 = Number(cols[idx2]);
    const parts = dateStr.split("/");
    if (parts.length !== 3 || !Number.isFinite(y10) || !Number.isFinite(y2)) {
      continue;
    }
    const [mm, dd, yyyy] = parts.map(Number);
    const ts = Date.UTC(yyyy, mm - 1, dd);
    rows.push({
      ts,
      dateLabel: `${String(mm).padStart(2, "0")}/${String(dd).padStart(2, "0")}`,
      y10,
      y2,
    });
  }
  return rows;
}

async function fetchRatesSection(): Promise<string[]> {
  const kstYear = new Date(Date.now() + 9 * 3600 * 1000).getUTCFullYear();
  try {
    const rows = await fetchTreasuryCsvYear(kstYear);
    if (rows.length < 6) {
      const prevRows = await fetchTreasuryCsvYear(kstYear - 1).catch(() => []);
      rows.push(...prevRows);
    }

    const dedup = new Map<number, { dateLabel: string; y10: number; y2: number }>();
    for (const row of rows) {
      dedup.set(row.ts, { dateLabel: row.dateLabel, y10: row.y10, y2: row.y2 });
    }
    const ordered = [...dedup.entries()].sort((a, b) => a[0] - b[0]).map((e) => e[1]);

    if (ordered.length >= 2) {
      const s10: ClosePoint[] = ordered.map((r) => ({ dateLabel: r.dateLabel, value: r.y10 }));
      const s2: ClosePoint[] = ordered.map((r) => ({ dateLabel: r.dateLabel, value: r.y2 }));
      const lines = [
        "[금리]",
        formatMetricLine("🇺🇸 미 국채 10년물", "US10Y", s10, true),
        formatMetricLine("🇺🇸 미 국채 2년물", "US2Y", s2, true),
      ];
      const spread = formatSpreadLine(
        s10[s10.length - 1].value,
        s10[s10.length - 2].value,
        s2[s2.length - 1].value,
        s2[s2.length - 2].value,
        "10Y-2Y 금리차",
      );
      if (spread) {
        lines.push(spread);
      }
      return lines;
    }
  } catch {
    // Fallback to Yahoo Finance ^TNX & ^IRX
  }

  const [res10, res3m] = await Promise.allSettled([
    fetchYahooSeries("^TNX"),
    fetchYahooSeries("^IRX"),
  ]);
  const s10 = res10.status === "fulfilled" ? res10.value : [];
  const s3m = res3m.status === "fulfilled" ? res3m.value : [];
  const lines = [
    "[금리]",
    formatMetricLine("🇺🇸 미 국채 10년물", "^TNX", s10, true),
    formatMetricLine("🇺🇸 미 국채 3개월물", "^IRX", s3m, true),
  ];
  if (s10.length >= 2 && s3m.length >= 2) {
    const spread = formatSpreadLine(
      s10[s10.length - 1].value,
      s10[s10.length - 2].value,
      s3m[s3m.length - 1].value,
      s3m[s3m.length - 2].value,
      "10Y-3M 금리차",
    );
    if (spread) {
      lines.push(spread);
    }
  }
  return lines;
}

/** Fetch live market indicators across all 4 asset groups in parallel and format as Telegram HTML. */
export async function fetchLiveMarketSnapshot(): Promise<string> {
  const allNonRateItems = YAHOO_NON_RATE_GROUPS.flatMap((g) => g.items);

  const [ratesLines, ...yahooResults] = await Promise.all([
    fetchRatesSection(),
    ...allNonRateItems.map((item) => fetchYahooSeries(item.ticker).catch(() => [] as ClosePoint[])),
  ]);

  const seriesByTicker = new Map<string, ClosePoint[]>();
  allNonRateItems.forEach((item, idx) => {
    seriesByTicker.set(item.ticker, yahooResults[idx] ?? []);
  });

  const sections: string[] = [];
  for (const group of YAHOO_NON_RATE_GROUPS) {
    const lines = [group.title];
    for (const item of group.items) {
      lines.push(formatMetricLine(item.label, item.ticker, seriesByTicker.get(item.ticker) ?? [], false));
    }
    sections.push(lines.join("\n"));
    if (group.title === "[증시 & 심리]") {
      sections.push(ratesLines.join("\n"));
    }
  }

  const nowKst = new Date(Date.now() + 9 * 3600 * 1000);
  const hh = String(nowKst.getUTCHours()).padStart(2, "0");
  const mm = String(nowKst.getUTCMinutes()).padStart(2, "0");

  return `📊 <b>실시간 매크로 지표 조회</b> (${hh}:${mm} KST 기준)\n\n${escapeHtml(sections.join("\n\n"))}`;
}
