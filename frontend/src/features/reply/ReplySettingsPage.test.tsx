import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { request } from "../../shared/api/client";
import ReplySettingsPage from "./ReplySettingsPage";

vi.mock("../../shared/api/client", async (load) => ({
  ...(await load<typeof import("../../shared/api/client")>()),
  request: vi.fn(),
}));
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

it("人设入口按人设、风格分组，切换分类只显示所选分类的问题", async () => {
  const section = "我们店的风格"; // Operators may rename the category.
  const question = (id: string, category: string, title: string) => ({
    id,
    title,
    category,
    options: ["答法"],
    selected: "答法",
    examples: [],
  });
  vi.mocked(request).mockResolvedValue({
    version: 2,
    categories: [section, "价格沟通"],
    persona_section: {
      category: section,
      question_ids: ["advisor", "expertise"],
    },
    questions: [
      question("price", "价格沟通", "问底价怎么回？"),
      question("advisor", section, "希望 AI 像哪种销售顾问？"),
      question("expertise", section, "介绍车辆时，希望体现什么专长？"),
      question("opening", section, "具体问题怎么开场？"),
    ],
    history: {},
    suggestions: [],
  });
  render(<ReplySettingsPage />);
  await screen.findByRole("heading", { name: "销售顾问人设" });
  const headings = screen
    .getAllByRole("heading", { level: 3 })
    .map((el) => el.textContent);
  expect(headings.indexOf("日常说话风格")).toBeGreaterThan(
    headings.indexOf("销售顾问人设"),
  );
  expect(
    screen
      .getByRole("button", { name: "希望 AI 像哪种销售顾问？" })
      .getAttribute("aria-expanded"),
  ).toBe("true");
  fireEvent.click(
    screen.getByRole("button", { name: "介绍车辆时，希望体现什么专长？" }),
  );
  expect(
    screen
      .getByRole("button", { name: "介绍车辆时，希望体现什么专长？" })
      .getAttribute("aria-expanded"),
  ).toBe("true");
  fireEvent.click(screen.getByRole("button", { name: /^价格沟通/ }));
  expect(screen.queryByRole("heading", { name: "日常说话风格" })).toBeNull();
  expect(
    screen
      .getByRole("button", { name: "问底价怎么回？" })
      .getAttribute("aria-expanded"),
  ).toBe("true");
});

it("题库按钮使用后台公共样式，切换后选中样式跟随当前视图", async () => {
  vi.mocked(request).mockResolvedValue({
    version: 1,
    categories: ["选车推荐"],
    history: {},
    suggestions: [],
    questions: [
      {
        id: "q",
        title: "怎么推荐？",
        category: "选车推荐",
        options: ["按用途推荐"],
        selected: "按用途推荐",
        examples: [],
      },
    ],
  });
  render(<ReplySettingsPage />);
  const bank = await screen.findByRole("button", { name: "问题与答法" });
  const suggestions = screen.getByRole("button", { name: /待确认建议/ });
  expect(bank.closest("nav")?.classList.contains("tabs")).toBe(true);
  expect(bank.classList.contains("active")).toBe(true);
  for (const [name, style] of [
    ["新增问题", "primary-button"],
    ["新增分类", "reply-icon"],
    ["重命名分类：选车推荐", "reply-rename"],
    ["新增答法", "text-button"],
    ["新增示例", "text-button"],
    ["编辑答法 1", "reply-icon"],
    ["刷新预览", "text-button"],
    ["应用记录", "secondary-button"],
    ["应用此题", "primary-button"],
  ]) {
    expect(
      screen.getByRole("button", { name }).classList.contains(style),
      name,
    ).toBe(true);
  }
  fireEvent.click(suggestions);
  expect(suggestions.classList.contains("active")).toBe(true);
  expect(bank.classList.contains("active")).toBe(false);
  expect(screen.queryByRole("button", { name: "新增问题" })).toBeNull();
});

it("改分类名失败时仍在原行，保留输入供重试；待分类没有改名入口", async () => {
  const bank = {
    version: 2,
    categories: ["询价", "待分类"],
    questions: [],
    history: {},
    suggestions: [],
  };
  const api = vi.mocked(request);
  api
    .mockResolvedValueOnce(bank)
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce({
      ...bank,
      version: 3,
      categories: ["价格咨询", "待分类"],
    });
  render(<ReplySettingsPage />);
  fireEvent.click(
    await screen.findByRole("button", { name: "重命名分类：询价" }),
  );
  const input = screen.getByRole("textbox", {
    name: "分类名称",
  }) as HTMLInputElement;
  fireEvent.change(input, { target: { value: "待分类" } });
  fireEvent.click(screen.getByRole("button", { name: "保存名称" }));
  await screen.findByText("已有同名分类。");
  expect(api).toHaveBeenCalledTimes(1);
  fireEvent.change(input, { target: { value: "价格咨询" } });
  fireEvent.click(screen.getByRole("button", { name: "保存名称" }));
  await screen.findByRole("alert");
  expect(input.value).toBe("价格咨询");
  fireEvent.click(screen.getByRole("button", { name: "保存名称" }));
  await screen.findByRole("heading", { name: "价格咨询" });
  expect(
    screen.queryByRole("button", { name: "重命名分类：待分类" }),
  ).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
});
