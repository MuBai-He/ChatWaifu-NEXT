"""Exact owner voice commands for configured Home Assistant devices."""

import re

from chatwaifu_protocol.base import JsonValue
from chatwaifu_runtime.home_assistant.catalog import normalize
from chatwaifu_runtime.home_assistant.config import HomeClimate, HomeCover, HomeDevice
from chatwaifu_runtime.home_assistant.service import DeviceRequest

_QUERY = re.compile(
    r"(?:查询|查看)?(?:现在|当前)?(?P<target>[^，,。]{1,32}?)"
    r"(?:的)?(?:现在|当前)?(?:是什么状态|状态|开着吗|关着吗|开了吗|关了吗|"
    r"设定(?:温度)?(?:是)?(?:多少度|几度)|"
    r"(?:开度|温度)(?:现在|当前)?(?:是)?(?:多少度|几度|多少)|多少度|几度|开了多少)"
)
_POWER = re.compile(r"(?P<verb>打开|开启|关掉|关闭|关上|停止|开|关)(?P<target>[^，,。]{1,32})")
_VALUE = re.compile(
    r"(?:把|将)?(?P<target>[^，,。]{1,32}?)"
    r"(?:设置|调节|调|设)(?:到|为)(?P<value>[0-9]{1,3})(?P<unit>度|%)"
)
_FOLLOW = re.compile(r"(?:再)?(?:调|设)(?:到|为)(?P<value>[0-9]{1,3})(?P<unit>度|%)")
_HALF_OPEN = re.compile(r"(?:把|将)?(?P<target>[^，,。]{1,32}?)打开一半")
_MODE = re.compile(
    r"(?:把|将)?(?P<target>[^，,。]{1,32}?)(?:切到|调到|设为)(?P<mode>制冷|制热|除湿|送风|自动)"
)
_MODES = {"制冷": "cool", "制热": "heat", "除湿": "dry", "送风": "fan_only", "自动": "auto"}
_STATES = {
    "off": "已关闭",
    "on": "已打开",
    "open": "已打开",
    "closed": "已关闭",
    "opening": "正在打开",
    "closing": "正在关闭",
    **{value: key for key, value in _MODES.items()},
}
_ENDINGS = "。！？?! "


def resolve_command(
    text: str, devices: tuple[HomeDevice, ...], previous: str | None = None
) -> DeviceRequest | None:
    text = text.replace("％", "%").strip(_ENDINGS)  # noqa: RUF001
    candidates = (_QUERY, _POWER, _VALUE, _HALF_OPEN, _MODE)
    for pattern in candidates:
        match = pattern.fullmatch(text)
        if match is None:
            continue
        target = match["target"]
        matching = [
            d
            for d in devices
            if normalize(target) in {normalize(label) for label in (d.name, *d.aliases)}
        ]
        if len(matching) != 1:
            continue
        device = matching[0]
        if pattern is _QUERY:
            return DeviceRequest(target=device.name, action="read")
        if pattern is _POWER:
            return _power(device, match["verb"])
        if pattern is _VALUE:
            return _adjust(device, int(match["value"]), match["unit"])
        if pattern is _HALF_OPEN and isinstance(device, HomeCover):
            return DeviceRequest(target=device.name, action="position", value=50)
        if pattern is _MODE and isinstance(device, HomeClimate):
            return DeviceRequest.model_validate(
                {"target": device.name, "action": "mode", "mode": _MODES[match["mode"]]}
            )
    if previous and (follow := _FOLLOW.fullmatch(text)):
        antecedent = resolve_command(previous, devices)
        if antecedent:
            return _adjust(
                next(d for d in devices if d.name == antecedent.target),
                int(follow["value"]),
                follow["unit"],
            )
    return None


def _power(device: HomeDevice, verb: str) -> DeviceRequest | None:
    if verb == "停止":
        if isinstance(device, HomeCover):
            return DeviceRequest(target=device.name, action="stop")
        return None
    opening = verb in {"打开", "开启", "开"}
    if isinstance(device, HomeCover):
        return DeviceRequest(target=device.name, action="open" if opening else "close")
    return DeviceRequest(target=device.name, action="on" if opening else "off")


def _adjust(device: HomeDevice, value: int, unit: str) -> DeviceRequest | None:
    if isinstance(device, HomeClimate) and unit == "度" and 16 <= value <= 30:
        return DeviceRequest(target=device.name, action="setpoint", value=value)
    if isinstance(device, HomeCover) and unit == "%" and 0 <= value <= 100:
        return DeviceRequest(target=device.name, action="position", value=value)
    if "brightness" in device.actions and unit == "%" and 1 <= value <= 100:
        return DeviceRequest(target=device.name, action="brightness", value=value)
    return None


def summarize_result(request: DeviceRequest, data: JsonValue) -> str:
    if not isinstance(data, dict):
        return f"{request.target}的状态暂时无法确认。"
    results = data.get("devices")
    if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict):
        return f"{request.target}的状态暂时无法确认。"
    result = results[0]
    status = result.get("status")
    label = request.target
    if status == "accepted":
        return f"已发送停止{label}的指令。"
    if status not in ("verified", "moving"):
        return f"{label}的状态暂时无法确认。"
    state = result.get("state")
    summary = _STATES.get(state, "") if isinstance(state, str) else ""
    reading = result.get("setpoint")
    if isinstance(reading, (int, float)):
        return f"{label}{summary}，设定温度{reading:g}度。"
    position = result.get("position")
    if type(position) is int and status == "verified":
        return f"{label}{summary}，开度是百分之{position}。"
    brightness = result.get("brightness")
    if type(brightness) is int:
        return f"{label}{summary}，亮度是百分之{brightness}。"
    return f"{label}{summary}。" if summary else f"{label}已回报当前状态。"
