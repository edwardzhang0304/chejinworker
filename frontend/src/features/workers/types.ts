export type WorkerItem = {
  id: string;
  worker_name: string;
  device_name: string | null;
  platform: string;
  enabled: boolean;
  operational_status?: "running" | "paused" | "faulted" | "offline" | "unbound" | "unavailable";
  online_status: string;
  run_status: string;
  running_status: string;
  current_task: string | null;
  last_heartbeat_at: string | null;
  binding_revision?: string;
  client_instance_id?: string | null;
  client_binding_state: string | null;
  remark: string | null;
  bound_sales_id: string | null;
  bound_sales_name: string | null;
  created_at?: string;
  updated_at?: string;
  worker_token?: string;
  hook_context?: { reset_mode?: "same_account" | "switch_account"; rdv_required?: boolean; self_wxid?: string | null; blocked: boolean; reason_code?: string | null; rebind_required?: boolean; wechat_file_version?: string };
  fault_recovery?: { ready: boolean; reason: string | null };
  vision_configured?: boolean;
  vision_credential_updated_at?: string | null;
};

export type WorkerCreatePayload = {
  worker_name: string;
  device_name?: string | null;
  platform?: string;
  enabled: boolean;
  remark?: string | null;
};

export type WorkerUpdatePayload = Partial<WorkerCreatePayload>;

export type WorkerResetResult = WorkerItem & {
  worker_token: string;
  has_running_task: boolean;
  warning: string | null;
  reset_allowed: boolean;
};
