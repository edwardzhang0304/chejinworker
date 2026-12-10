import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { request } from "../../shared/api/client";
import { LeadsPage } from "./LeadsPage";

vi.mock("../../shared/api/client", async (original) => ({
  ...await original<typeof import("../../shared/api/client")>(), request: vi.fn(),
}));
const api = vi.mocked(request);
const sale = { id: "sales", sales_name: "测试销售" };
function row(id: string, canReassign?: boolean) {
  return {
    id, customer_name: id, sales_name: sale.sales_name, status: "assigned", can_reassign: canReassign,
    updated_at: "2026-12-01T09:00:00Z",
  };
}
beforeEach(() => {
  vi.spyOn(window, "scrollTo").mockImplementation(() => {});
  api.mockReset();
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("筛选无结果时提示没有可重新分配的线索，取消筛选恢复普通空列表提示", async () => {
  api.mockImplementation(async (path) => {
    if (path === "/leads") return { items: [], total: 0 };
    if (path === "/leads/stats") return {};
    if (path === "/sales") return { items: [] };
    throw new Error(path);
  });
  render(<LeadsPage />);
  const ordinary = "暂无线索，请调整筛选条件或新增客户。";
  const filtered = "当前筛选下没有可重新分配的线索。";
  expect(await screen.findByText(ordinary)).toBeVisible();
  const filter = screen.getByRole("combobox", { name: "状态" });
  expect(within(filter).getAllByRole("option").map(option => option.textContent)).toEqual(
    ["全部状态", "已分配", "可重新分配", "无效"],
  );
  expect(screen.queryByRole("checkbox", { name: "可重新分配" })).not.toBeInTheDocument();
  fireEvent.change(filter, { target: { value: "reassignable" } });
  expect(await screen.findByText(filtered)).toBeVisible();
  expect(screen.queryByText(ordinary)).toBeNull();
  fireEvent.change(filter, { target: { value: "" } });
  expect(await screen.findByText(ordinary)).toBeVisible();
  expect(screen.queryByText(filtered)).toBeNull();
});

it("未分配指标保留首次分配入口，显示当前筛选，再点返回全部", async () => {
  const unassigned = { ...row("新客户"), status: "unassigned", display_status: "unassigned" };
  const eligible = { ...row("可改派客户"), display_status: "reassignable" };
  api.mockImplementation(async (path, options) => {
    if (path === "/leads/stats") return { unassigned_count: 1 };
    if (path === "/sales") return { items: [] };
    if (path === "/leads") {
      return options?.query?.display_status === "unassigned"
        ? { items: [unassigned], total: 1 }
        : { items: [unassigned, eligible], total: 2 };
    }
    throw new Error(path);
  });
  render(<LeadsPage />);
  await screen.findByRole("row", { name: /可改派客户/ });
  const filter = screen.getByRole("combobox", { name: "状态" });
  const metric = screen.getByRole("button", { name: "筛选未分配线索" });
  fireEvent.click(metric);
  expect(metric).toHaveAttribute("aria-pressed", "true");
  expect(filter).toHaveDisplayValue("未分配");
  expect(await screen.findByRole("row", { name: /新客户/ })).toHaveTextContent("未分配");
  expect(screen.queryByRole("row", { name: /可改派客户/ })).toBeNull();
  fireEvent.click(metric);
  expect(await screen.findByRole("row", { name: /可改派客户/ })).toBeVisible();
  expect(filter).toHaveDisplayValue("全部状态");
  expect(within(filter).queryByRole("option", { name: "未分配" })).toBeNull();
  expect(metric).toHaveAttribute("aria-pressed", "false");
});

it("列表合并可改派结果，原始原因在详情；组合筛选失败也不能改派已隐藏的勾选项", async () => {
  const eligible = { ...row("客户甲"), display_status: "reassignable" };
  const unknown = row("客户乙", false);
  let fail = true;
  api.mockImplementation(async (path, options) => {
    if (path === "/sales") return { items: [sale] };
    if (path === "/leads/stats") return {};
    if (path === "/leads") {
      if (options?.query?.display_status === "reassignable") {
        if (fail) throw new Error("筛选失败");
        return { items: [eligible], total: 1 };
      }
      if (options?.query?.display_status === "assigned") return { items: [unknown], total: 1 };
      return { items: [eligible, unknown], total: 2 };
    }
    if (path === "/leads/客户甲") return { ...eligible, contacts: [], notes: [], duplicate_events: [], task_nodes: [], invitation: {
      progress: "好友身份待核对", history: [{ task_id: "old-task", progress: "好友身份待核对", steps: [], reason: "无法核实聊天标题" }],
    } };
    if (path.endsWith("/wechat-bindings")) return { items: [] };
    if (path.endsWith("/wechat/transfer")) return { needs_review: false };
    throw new Error(path);
  });
  render(<LeadsPage />);
  const table = within(await screen.findByRole("table"));
  expect(table.queryByRole("columnheader", { name: "加好友进度" })).toBeNull();
  expect(table.getByRole("row", { name: /客户甲/ })).toHaveTextContent("可重新分配");
  expect(table.getByRole("row", { name: /客户乙/ })).toHaveTextContent("已分配");
  expect(table.queryByText("好友身份待核对")).toBeNull();
  fireEvent.click(table.getByRole("button", { name: "客户甲" }));
  expect(await screen.findByText("无法核实聊天标题")).toBeVisible();
  expect(within(screen.getByLabelText("线索详情")).getByText("可重新分配")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "关闭详情" }));
  fireEvent.change(screen.getByLabelText("状态"), { target: { value: "assigned" } });
  fireEvent.change(screen.getByLabelText("筛选销售"), { target: { value: sale.id } });
  fireEvent.change(screen.getByLabelText("搜索"), { target: { value: "客户" } });
  fireEvent.click(await screen.findByLabelText("选择客户乙"));
  const reassign = screen.getByRole("button", { name: "重新分配线索" });
  expect(reassign).toBeEnabled();
  const filter = screen.getByRole("combobox", { name: "状态" });
  fireEvent.change(filter, { target: { value: "reassignable" } });
  expect(await screen.findByText("线索列表加载失败，请稍后重试。")).toBeVisible();
  expect(reassign).toBeDisabled();
  expect(api).toHaveBeenCalledWith("/leads", expect.objectContaining({ query: {
    keyword: "客户", display_status: "reassignable", sales_id: sale.id, page: 1, page_size: 20,
  } }));
  fail = false;
  fireEvent.click(screen.getByRole("button", { name: "重试" }));
  await screen.findByRole("row", { name: /客户甲/ });
  expect(screen.queryByRole("row", { name: /客户乙/ })).toBeNull();
  fireEvent.change(filter, { target: { value: "" } });
  expect(await screen.findByRole("row", { name: /客户乙/ })).toBeVisible();
});

it("末页最后一条改派后刷新当前筛选、回到有效页并清除选择", async () => {
  const first = row("第一页客户", true);
  const last = row("末页客户", true);
  let confirmed = false;
  api.mockImplementation(async (path, options) => {
    if (path === "/leads/stats") return {};
    if (path === "/sales") return { items: [sale] };
    if (path === "/leads") {
      if (options?.query?.display_status !== "reassignable") return { items: [row("其他客户", false)], total: 1 };
      if (options.query.page === 2) return { items: confirmed ? [] : [last], total: confirmed ? 20 : 21 };
      return { items: [first], total: confirmed ? 20 : 21 };
    }
    if (path === "/assignment/preview") return { items: [{
      id: last.id, name: last.customer_name, eligible: true, progress: "发送失败", previous_task: "old-task",
    }], sales: [{ id: sale.id, name: sale.sales_name }] };
    if (path === "/assignment/confirm") {
      confirmed = true;
      return { batch_id: "batch", succeeded: 1, skipped: 0, failed: 0, items: [] };
    }
    throw new Error(path);
  });
  render(<LeadsPage />);
  await screen.findByRole("row", { name: /其他客户/ });
  fireEvent.change(screen.getByRole("combobox", { name: "状态" }), { target: { value: "reassignable" } });
  await screen.findByRole("row", { name: /第一页客户/ });
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  fireEvent.click(await screen.findByLabelText("选择末页客户"));
  fireEvent.click(screen.getByRole("button", { name: "重新分配线索" }));
  fireEvent.change(await screen.findByLabelText(/接手销售/), { target: { value: sale.id } });
  fireEvent.click(screen.getByRole("button", { name: "确认分配 1 条" }));
  fireEvent.click(await screen.findByRole("button", { name: "完成" }));
  expect(await screen.findByRole("row", { name: /第一页客户/ })).toBeVisible();
  expect(screen.queryByRole("row", { name: /末页客户/ })).toBeNull();
  expect(screen.queryByRole("row", { name: /其他客户/ })).toBeNull();
  expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
  expect(screen.getByRole("combobox", { name: "状态" })).toHaveValue("reassignable");
  expect(screen.getByRole("button", { name: "重新分配线索" })).toBeDisabled();
  await waitFor(() => expect(api.mock.calls.filter(([path]) => path === "/assignment/confirm")).toHaveLength(1));
});
