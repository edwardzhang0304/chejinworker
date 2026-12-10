export type ContactSearchStep = {
  type: "phone" | "wechat";
  result: string;
  cleanup?: string | null;
};

const outcomes: Record<string, string> = {
  not_found: "查无此人",
  submitted_pending_recipient: "申请已发出，等待通过",
  already_friend: "原本就是好友",
  existing_friend_unconfirmed: "好友身份待核对",
  stopped_before_lookup: "联网查找前已停止",
  stopped: "搜索已停止",
};

function describeStep(step: ContactSearchStep, basis?: string | null) {
  if (step.result === "direct_friend" && basis === "matching_chat_title_and_added_notice")
    return "目标会话和添加提示均已核对";
  if (step.result === "remark_unconfirmed" && basis === "cancelled_before_submit")
    return "已取消，未提交申请";
  return outcomes[step.result] ?? "结果待核对";
}

export function ContactSearchSteps({ steps, observationBasis }: { steps: ContactSearchStep[]; observationBasis?: string | null }) {
  if (!steps.length) return null;
  return (
    <ol className="flow-list">
      {steps.map((step) => (
        <li key={step.type}>
          <strong>{step.type === "phone" ? "手机号" : "微信号"}</strong>
          <span>
            {describeStep(step, observationBasis)}
            {step.cleanup === "search_empty_verified"
              ? " · 已核实搜索框清空"
              : ""}
          </span>
        </li>
      ))}
    </ol>
  );
}
