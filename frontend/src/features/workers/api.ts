import { request, runtimeConfig } from "../../shared/api/client";
import type { WorkerCreatePayload, WorkerItem, WorkerResetResult, WorkerUpdatePayload } from "./types";

export function listWorkers(signal?: AbortSignal) {
  return request<{ items: WorkerItem[] }>("/workers", { signal });
}

export function getWorker(workerId: string, signal?: AbortSignal) {
  return request<WorkerItem>(`/workers/${workerId}`, { signal, query: runtimeConfig.readOnly ? { include_token: false } : undefined });
}

export function createWorker(payload: WorkerCreatePayload) {
  return request<WorkerItem>("/workers", {
    method: "POST",
    body: payload,
  });
}

export function updateWorker(workerId: string, payload: WorkerUpdatePayload) {
  return request<WorkerItem>(`/workers/${workerId}`, {
    method: "PUT",
    body: payload,
  });
}

export type ResetMode = "same_account" | "switch_account";

export function resetWorkerBinding(workerId: string, mode: ResetMode, bindingRevision?: string) {
  return request<WorkerResetResult>(`/workers/${workerId}/reset-binding`, {
    method: "POST",
    body: { force: true, mode, binding_revision: bindingRevision },
  });
}
