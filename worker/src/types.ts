/// <reference path="../worker-configuration.d.ts" />

export type AppEnv = Env & {
  TELEGRAM_TOKEN: string;
  TELEGRAM_CHAT_ID: string;
  GEMINI_API_KEY: string;
  WEBHOOK_SECRET: string;
  REPORT_SYNC_SECRET: string;
  GEMINI_MODEL?: string;
};

export interface StoredReport {
  date: string;
  mode: string;
  market_summary: string;
  news_summary: string;
  report: string;
  synced_at: string;
}

export interface ChatTurn {
  role: "user" | "model";
  text: string;
  ts: string;
}

export interface TelegramUser {
  id: number;
  first_name?: string;
  username?: string;
}

export interface TelegramChat {
  id: number;
  type: string;
}

export interface TelegramMessage {
  message_id: number;
  from?: TelegramUser;
  chat: TelegramChat;
  date: number;
  text?: string;
}

export interface TelegramUpdate {
  update_id: number;
  message?: TelegramMessage;
}
