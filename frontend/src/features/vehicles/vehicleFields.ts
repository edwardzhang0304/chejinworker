// Display choices mirror the vehicle API contract; persistence validation remains server-owned.
export const energyTypes = { fuel: "燃油", hybrid: "新能源混动", range_extended: "新能源增程", electric: "新能源纯电" };
export const seriesOptions = ["国产新能源", "合资新能源", "国产车", "德系车", "日系车", "美系车", "韩系车", "法系车", "其他"];
export const driveTypes = { front_wheel_drive: "前驱", rear_wheel_drive: "后驱", four_wheel_drive: "四驱" };

export const energyMeasurements = [
  { key: "battery_capacity_kwh", label: "电池容量", unit: "度", allowZero: false },
  { key: "fuel_consumption_l_per_100km", label: "油耗", unit: "升/百公里", allowZero: true },
  { key: "electric_consumption_kwh_per_100km", label: "电耗", unit: "度/百公里", allowZero: true },
] as const;

export function measurementError(field: typeof energyMeasurements[number], value: string): string | null {
  const text = value.trim();
  if (!text) return null;
  // Never convert this exact decimal text into a JS number.
  return text.length <= 100 && /^[0-9]+(?:\.[0-9]+)?$/.test(text) && (field.allowZero || /[1-9]/.test(text))
    ? null : `${field.label}必须是${field.allowZero ? "非负" : "大于 0 的"}十进制数字，最多 100 字符，不含单位或科学计数法。`;
}

export function vehicleOptionLabel(options: Record<string, string>, value: string | null): string {
  return value ? options[value] || "未填写" : "未填写";
}
