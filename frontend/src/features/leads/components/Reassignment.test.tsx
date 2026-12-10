import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { request } from "../../../shared/api/client";
import { Reassignment } from "./Reassignment";

vi.mock("../../../shared/api/client", () => ({ request: vi.fn() }));

afterEach(() => {
  cleanup();
  vi.mocked(request).mockReset();
  vi.restoreAllMocks();
});

it("同一批次逐条显示后台核准的改派资格，保留原销售选项", async () => {
  vi.spyOn(window, "scrollTo").mockImplementation(() => {});
  vi.mocked(request).mockResolvedValueOnce({
    items: [
      { id: "stopped", name: "客户甲", sales: "原销售", progress: "发送失败", eligible: true, outcome_reason: "已确认未提交好友申请" },
      { id: "unknown", name: "客户乙", sales: "原销售", progress: "结果待核对", eligible: false, reason: "结果待核对" },
    ],
    sales: [{ id: "original", name: "原销售" }, { id: "other", name: "接手销售" }],
  });
  render(<Reassignment ids={["stopped", "unknown"]} close={vi.fn()} done={vi.fn()} pendingKey="test-preview" />);

  fireEvent.click(await screen.findByText("查看逐条结果"));
  expect(screen.getByText("客户甲").closest("p")).toHaveTextContent("可重新分配");
  expect(screen.getByText("客户乙").closest("p")).not.toHaveTextContent("可重新分配");
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "original" } });
  expect(screen.getByRole("button", { name: "确认分配 1 条" })).toBeEnabled();
});

const mixedPreview = {
  items: [
    { id: "friend", name: "客户甲", sales: "原销售", progress: "好友身份待核对", eligible: true, previous_task: "prior" },
    { id: "unknown", name: "客户乙", sales: "原销售", progress: "结果待核对", eligible: false, previous_task: "unknown-prior" },
  ],
  sales: [{ id: "original", name: "原销售" }, { id: "other", name: "其他销售" }],
};

it.each(["original", "other"])("好友身份待核对可由运营确认交给所选销售 %s", async (salesId) => {
  vi.spyOn(window, "scrollTo").mockImplementation(() => {});
  vi.mocked(request).mockResolvedValueOnce(mixedPreview).mockResolvedValueOnce({
    batch_id: "batch", succeeded: 1, skipped: 1, failed: 0, items: [],
  });
  const done = vi.fn();
  render(<Reassignment ids={["friend", "unknown"]} close={vi.fn()} done={done} pendingKey={salesId} />);
  await screen.findByText(/确认分配后会给接手销售新建加好友任务/);
  const confirm = screen.getByRole("button", { name: "确认分配 1 条" });
  expect(confirm).toBeDisabled();
  fireEvent.change(screen.getByRole("combobox"), { target: { value: salesId } });
  expect(request).toHaveBeenCalledTimes(1);
  fireEvent.click(confirm);
  const finish = await screen.findByRole("button", { name: "完成" });
  expect(request).toHaveBeenLastCalledWith("/assignment/confirm", {
    method: "POST",
    body: {
      batch_id: expect.any(String), lead_ids: ["friend", "unknown"],
      sales_id: salesId, expected_tasks: { friend: "prior" },
    },
  });
  expect(done).toHaveBeenCalledTimes(1);
  fireEvent.click(finish);
});

it("运营取消好友身份待核对的改派时只读取预览", async () => {
  vi.spyOn(window, "scrollTo").mockImplementation(() => {});
  vi.mocked(request).mockResolvedValueOnce(mixedPreview);
  const close = vi.fn();
  render(<Reassignment ids={["friend", "unknown"]} close={close} done={vi.fn()} pendingKey="cancel" />);
  fireEvent.change(await screen.findByRole("combobox"), { target: { value: "original" } });
  fireEvent.click(screen.getByRole("button", { name: "取消" }));
  expect(close).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledWith("/assignment/preview", expect.anything());
});
