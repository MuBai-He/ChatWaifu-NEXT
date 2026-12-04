import "./home-request.css";
import { useRef, useState } from "react";
import { homeActionLabels } from "./homeDeviceSearch";

export type HomeRequest = { sessionId: string; text: string };
export function HomeRequestPreview({
  text,
  onSend,
  onCancel,
  disabled,
}: {
  text: string;
  onSend: () => Promise<void>;
  onCancel: () => void;
  disabled: boolean;
}) {
  const sending = useRef(false);
  async function confirm() {
    if (sending.current || disabled) return;
    sending.current = true;
    try {
      await onSend();
    } finally {
      sending.current = false;
    }
  }
  return (
    <div
      className="home-request-preview"
      role="group"
      aria-label="待发送的家居请求"
    >
      <span>{text}</span>
      <button type="button" disabled={disabled} onClick={() => void confirm()}>
        发送家居请求
      </button>
      <button type="button" onClick={onCancel}>
        取消
      </button>
    </div>
  );
}
function deviceRequest(name: string, action: string, value: string) {
  switch (action) {
    case "read":
      return "查询" + name + "当前状态";
    case "brightness":
      return "把" + name + "亮度调到" + value + "%";
    case "temperature":
      return "把" + name + "色温设为" + value + "K";
    case "setpoint":
      return "把" + name + "设为" + value + "度";
    case "position":
      return "把" + name + "开度调到" + value + "%";
    case "mode":
      return "把" + name + "切到" + value;
    case "fan_speed":
      return "把" + name + "风速调到" + value;
    case "vertical_swing":
      return "把" + name + "上下摆风设为" + value;
    case "horizontal_swing":
      return "把" + name + "左右摆风设为" + value;
    default:
      return (homeActionLabels[action] ?? action) + name;
  }
}
const units: Record<string, string> = {
  brightness: "%",
  temperature: "K",
  setpoint: "°C",
  position: "%",
};
export function HomeConversationActions({
  name,
  actions,
  options,
  onAsk,
}: {
  name: string;
  actions: string[];
  options: string[];
  onAsk: (text: string) => Promise<void>;
}) {
  const [selected, setSelected] = useState("");
  const [value, setValue] = useState("");
  const [error, setError] = useState("");
  const pending = useRef(false);
  const action = actions.includes(selected)
    ? selected
    : actions.includes("read")
      ? "read"
      : actions[0];
  if (!action)
    return <p>当前没有可通过对话使用的动作。可展开下方授权核对接入状态。</p>;
  const needsValue = [
    "brightness",
    "temperature",
    "mode",
    "setpoint",
    "position",
    "fan_speed",
    "vertical_swing",
    "horizontal_swing",
  ].includes(action);
  const choices = units[action] ? [] : options;
  const validValue =
    !needsValue ||
    (choices.length
      ? choices.includes(value)
      : Boolean(value.trim()) &&
        (!units[action] || Number.isFinite(Number(value))));
  const request = deviceRequest(name, action, value.trim());
  async function ask() {
    if (pending.current) return;
    pending.current = true;
    setError("");
    try {
      await onAsk(request);
    } catch {
      setError("未能打开对话，请重试。");
    } finally {
      pending.current = false;
    }
  }
  return (
    <div className="home-conversation-actions">
      <label>
        要做什么
        <select
          value={action}
          onChange={(e) => {
            setSelected(e.target.value);
            setValue("");
            setError("");
          }}
        >
          {actions.map((id) => (
            <option key={id} value={id}>
              {homeActionLabels[id] ?? id}
            </option>
          ))}
        </select>
      </label>
      {needsValue && (
        <label>
          {units[action] ? "目标值（" + units[action] + "）" : "目标值"}
          {choices.length ? (
            <select value={value} onChange={(e) => setValue(e.target.value)}>
              <option value="">选择</option>
              {choices.map((o) => (
                <option key={o}>{o}</option>
              ))}
            </select>
          ) : (
            <input value={value} onChange={(e) => setValue(e.target.value)} />
          )}
        </label>
      )}
      <button type="button" disabled={!validValue} onClick={() => void ask()}>
        去对话确认
      </button>
      {error && <p role="alert">{error}</p>}
    </div>
  );
}
