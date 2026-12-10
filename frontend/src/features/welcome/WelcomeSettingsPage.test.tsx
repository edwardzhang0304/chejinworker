import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import WelcomeSettingsPage from "./WelcomeSettingsPage";
import { applyWelcome, draftWelcome, readWelcome } from "./api";
import { ApiError } from "../../shared/api/client";

vi.mock("./api", () => ({ applyWelcome: vi.fn(), readWelcome: vi.fn(), draftWelcome: vi.fn() }));
afterEach(() => { cleanup(); vi.resetAllMocks(); });

const initial = { mode: "ai", body: "", version: 0 } as const;
const button = (name: string) => screen.getByRole("button", { name }) as HTMLButtonElement;
const editor = () => screen.getByRole("textbox", { name: "欢迎语正文" }) as HTMLTextAreaElement;

it("首次读取失败可重试；候选可编辑，应用失败仍保留原文", async () => {
  vi.mocked(readWelcome).mockRejectedValueOnce(Error()).mockResolvedValue(initial);
  vi.mocked(draftWelcome).mockResolvedValue({ body: "候选" });
  render(<WelcomeSettingsPage />);
  fireEvent.click(await screen.findByRole("button", { name: "重试" }));
  fireEvent.click(await screen.findByRole("radio", { name: "自定义欢迎语" }));
  fireEvent.change(editor(), { target: { value: "   " } });
  expect(button("应用").disabled).toBe(true);
  fireEvent.click(button("让 AI 帮我拟"));
  await waitFor(() => expect(editor().value).toBe("候选"));
  expect(applyWelcome).not.toHaveBeenCalled();
  const body = "  原文  欢迎\n你  ";
  fireEvent.change(editor(), { target: { value: body } });
  expect(screen.getByRole("region", { name: "客户收到的消息 · 预览" }).querySelector("p")?.textContent).toBe(body);
  vi.mocked(applyWelcome).mockRejectedValueOnce(Error()).mockResolvedValue({ mode: "custom", body, version: 1 });
  fireEvent.click(button("应用"));
  await screen.findByText("暂未确认应用结果，请重试。");
  expect(editor().value).toBe(body);
  expect(document.querySelector(".welcome-live strong")?.textContent).toBe("默认 AI 欢迎语");
  fireEvent.click(button("应用"));
  await screen.findByText("已应用，仅对本单位后续符合条件的新好友生效。");
  expect(applyWelcome).toHaveBeenLastCalledWith("custom", body, 0);
  expect(button("应用").disabled).toBe(true);
});

it("其他运营先应用时，保留草稿并在核对后使用新版本", async () => {
  vi.mocked(readWelcome).mockResolvedValueOnce(initial).mockResolvedValue({ mode: "custom", body: "其他运营", version: 1 });
  vi.mocked(applyWelcome).mockRejectedValueOnce(new ApiError({ code: "WELCOME_VERSION_CHANGED", message: "设置已变更", status: 409, data: {} }))
    .mockResolvedValue({ mode: "custom", body: "我的草稿", version: 2 });
  render(<WelcomeSettingsPage />);
  fireEvent.click(await screen.findByRole("radio", { name: "自定义欢迎语" }));
  fireEvent.change(editor(), { target: { value: "我的草稿" } });
  fireEvent.click(button("应用"));
  fireEvent.click(await screen.findByRole("button", { name: "重新读取当前设置" }));
  await screen.findByText(/当前生效原文：其他运营/);
  expect(editor().value).toBe("我的草稿");
  fireEvent.click(button("应用"));
  await screen.findByText("已应用，仅对本单位后续符合条件的新好友生效。");
  expect(applyWelcome).toHaveBeenLastCalledWith("custom", "我的草稿", 1);
});

it("模型中断时保留正在编辑的原稿，运营可重新拟稿", async () => {
  const message = "模型未返回完整欢迎语，已保留原稿，请重试。";
  const original = "  我的草稿\n欢迎！  ";
  vi.mocked(readWelcome).mockResolvedValue(initial);
  vi.mocked(draftWelcome).mockRejectedValueOnce(new ApiError({
    code: "WELCOME_CANDIDATE_INCOMPLETE", message, status: 503, data: {},
  })).mockResolvedValueOnce({ body: "重新生成的欢迎语" });
  render(<WelcomeSettingsPage />);
  fireEvent.click(await screen.findByRole("radio", { name: "自定义欢迎语" }));
  fireEvent.change(editor(), { target: { value: original } });
  fireEvent.click(button("让 AI 帮我拟"));
  await screen.findByText(message);
  expect(editor().value).toBe(original);
  fireEvent.click(button("让 AI 帮我拟"));
  await waitFor(() => expect(editor().value).toBe("重新生成的欢迎语"));
  expect(applyWelcome).not.toHaveBeenCalled();
});
