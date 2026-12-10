export type Mode = "daily" | "reply_only";
export const modeNames = { daily: "日常", reply_only: "仅回复" };
export function WorkMode({
  value,
  onChange,
}: {
  value: Mode;
  onChange: (mode: Mode) => void;
}) {
  return (
    <div role="radiogroup" aria-label="工作模式" className="phase-mode">
      {(["daily", "reply_only"] as const).map((mode) => (
        <label key={mode}>
          <input
            type="radio"
            name="work-mode"
            checked={value === mode}
            onChange={() => onChange(mode)}
          />
          {modeNames[mode]}
        </label>
      ))}
    </div>
  );
}
