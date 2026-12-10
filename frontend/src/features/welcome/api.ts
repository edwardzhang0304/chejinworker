import { request } from "../../shared/api/client";

export type WelcomeMode = "ai" | "custom";
export type WelcomeSettings = { mode: WelcomeMode; body: string; version: number };

const path = "/welcome-settings";
export const readWelcome = (signal?: AbortSignal) => request<WelcomeSettings>(path, { signal });
export const applyWelcome = (mode: WelcomeMode, body: string, version: number) =>
  request<WelcomeSettings>(path, { method: "PUT", body: { mode, body, expected_version: version } });
export const draftWelcome = () => request<{ body: string }>(path + "/candidate", { method: "POST" });
