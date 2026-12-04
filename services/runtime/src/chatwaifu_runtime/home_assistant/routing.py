"""Resolve committed owner requests against a bounded device inventory."""

import re
from dataclasses import dataclass
from typing import cast

from chatwaifu_protocol.base import JsonValue
from chatwaifu_runtime.conversation.models import ComfortFeeling
from chatwaifu_runtime.home_assistant.catalog import (
    HOUSEHOLD,
    Category,
    EntityPreference,
    HomeEntity,
    normalize,
    service_area,
)
from chatwaifu_runtime.home_assistant.commands import resolve_command, summarize_result
from chatwaifu_runtime.home_assistant.config import HomeAction, HomeDevice
from chatwaifu_runtime.home_assistant.service import DeviceRequest, HomeGrants

_DELAY = re.compile(
    r"半[个]?小时后|(?:一会儿|待会儿|稍后|明天|今晚|到时候|以后|[0-9一二两三四五六七八九十百]+(?:分钟|小时|秒|点钟)(?:之?后)?)"
)
_HOME_WORD = re.compile(
    r"灯|空调|窗帘|风速|风调|风小|风大|摆风|向上吹|向下吹|温度|湿度|热不热|几度|多少度|插座|音箱|拓竹|打印机|ubuntu|服务器|虚拟机|负载"
)
_WRITE = re.compile(
    r"打开|开启|关掉|关闭|关上|关灯|开灯|开空调|关空调|关(?=.{0,12}灯)|切到|切成|设为|(?<!空)调|固定|停止|开机|关机|重启"
)
_NEGATED = re.compile(
    r"不要|不用|不许|别[关开调动]|取消|如果|的话|假如|例如|比如|怎么|如何|怎样|教程|能不能|能否|是否"
)
_BRIGHTNESS = re.compile(r"亮度|调[暗亮]|[暗亮]一点|[暗亮]点")
_COMFORT = re.compile(
    # The ASR sometimes renders the vocative "宁宁" as "0.0". This pattern
    # recognizes a first-person observation only, after normal voice admission.
    r"(?:(?:宁宁|凝凝|0[.-]0)[,，、]?)?"
    r"(?:(?:这里|屋里|房间里?|室内|我(?:现在)?在[^,。！？!?]{1,12}|[^,。！？!?]{1,8}(?:里|里头))[,，]?)?"
    r"(?:我(?:现在)?(?:觉得|感觉)?|感觉)?(?:有一?点(?:儿)?|好|太|挺|有些)(?P<feeling>热|冷|闷)(?:了|啊|呀|呢)?"
)
_YES = re.compile(
    r"(?:好(?:的|啊|呀)?|嗯(?:嗯)?|可以|行|对|就那个|就这个|确认)(?:[,，、]?(?:调小一点|切低档|切到低档|切吧|就那个|就这个))?"
)
_CANCEL = re.compile(r"(?:先)?(?:别动|不要|不用了?|算了|取消|别调了)")
_HOME_QUERY = re.compile(
    r"再[开关](?:一次|一遍)|状态|开着吗|开了吗|查一下|现在怎么样|调暗|调亮|亮度|调小一点|调低一点|开关|多久打完|打开|关闭|关掉|开启|重启|关机"
)


def comfort_feeling(query: str) -> ComfortFeeling | None:
    match = _COMFORT.fullmatch(normalize(query).strip("。！!？?"))
    return cast(ComfortFeeling, match["feeling"]) if match else None


def home_cue(query: str) -> bool:
    text = normalize(query).strip("。！!？?")
    return bool(
        _HOME_WORD.search(text)
        or _HOME_QUERY.search(text)
        or _COMFORT.fullmatch(text)
        or re.fullmatch(r"(?:帮我|请)?[开关停][^，。]{1,30}", text)
    )


def confirmation(query: str) -> bool:
    return bool(_YES.fullmatch(normalize(query).strip("。！!？?")))


def cancellation(query: str) -> bool:
    return bool(_CANCEL.fullmatch(normalize(query).strip("。！!？?")))


_CATEGORY_NAMES = {
    "lighting": "照明",
    "climate": "空调",
    "environment": "温湿度传感器",
    "cover": "窗帘",
    "speaker": "音箱",
    "outlet": "插座",
    "computer": "电脑",
    "printer": "打印机",
}


@dataclass(frozen=True)
class Operation:
    entity: HomeEntity
    request: DeviceRequest
    label: str
    area: str


@dataclass(frozen=True)
class HomePlan:
    operations: tuple[Operation, ...] = ()
    reply: str | None = None
    companion: bool = False
    question: str = ""
    choices: tuple[Operation, ...] = ()
    ask_room: bool = False


def _names(item: HomeEntity, preference: EntityPreference) -> set[str]:
    names = {
        token
        for word in (item.name, item.display_name, item.device_name, preference.name, *item.aliases)
        if word and len(token := normalize(word)) >= 2
    }
    return names | {name.replace("server", "服务器") for name in names if "server" in name}


def _find_room(text: str, entities: tuple[HomeEntity, ...], state: HomeGrants) -> str:
    areas = {
        (normalize(alias), room)
        for item in entities
        if (room := service_area(item, state.preferences.get(item.entity_id, EntityPreference())))
        for alias in ((room, *item.area_aliases) if room == item.area else (room,))
        if alias and "server" not in normalize(alias)
    }
    rooms = {room for alias, room in areas if alias in text}
    return rooms.pop() if len(rooms) == 1 else ""


def _previous_room(text: str, entities: tuple[HomeEntity, ...], state: HomeGrants) -> str:
    room = _find_room(text, entities, state)
    if room and (
        text == normalize(room)
        or re.fullmatch(
            r"(?:宁宁[,，]?)?我(?:现在)?在" + re.escape(normalize(room)) + r"(?:里)?", text
        )
        or (re.search(r"多少度|湿度|热不热", text) and not _NEGATED.search(text))
    ):
        return room
    return ""


def _kind(item: HomeEntity, state: HomeGrants) -> Category:
    return state.preferences.get(item.entity_id, EntityPreference()).category or item.category


def _matches(text: str, items: list[HomeEntity], state: HomeGrants) -> list[HomeEntity]:
    matches = [
        (len(name), item)
        for item in items
        for name in _names(item, state.preferences.get(item.entity_id, EntityPreference()))
        if name in text
    ]
    longest = max((score for score, _ in matches), default=0)
    matched = {item.entity_id for score, item in matches if score == longest}
    return [item for item in items if item.entity_id in matched]


def _operation(
    item: HomeEntity,
    action: HomeAction,
    state: HomeGrants,
    *,
    option: str | None = None,
    hold: bool = False,
    request: DeviceRequest | None = None,
) -> Operation:
    preference = state.preferences.get(item.entity_id, EntityPreference())
    label = preference.name or (
        item.display_name
        if action
        in {
            "fan_speed",
            "vertical_swing",
            "horizontal_swing",
            "dim",
            "brighten",
            "cooler",
            "warmer",
        }
        else item.name
    )
    return Operation(
        item,
        request
        or DeviceRequest(
            target=label[:64],
            action=action,
            option=option,
            hold_cool=hold,
        ),
        label,
        service_area(item, preference),
    )


def _choose(
    text: str,
    previous: str,
    choices: list[HomeEntity],
    state: HomeGrants,
) -> list[HomeEntity]:
    matched = _matches(text, choices, state) or _matches(previous, choices, state)
    if matched:
        return matched
    preferred = [
        item
        for item in choices
        if state.preferences.get(item.entity_id, EntityPreference()).priority == "favorite"
    ]
    return preferred or choices


def _single(
    choices: list[HomeEntity],
    category: str,
    state: HomeGrants,
) -> HomeEntity | HomePlan:
    if not choices:
        return HomePlan(reply=f"家居目录里没有找到{category}。")
    if len(choices) == 1:
        return choices[0]
    names = [
        state.preferences.get(item.entity_id, EntityPreference()).name or item.name
        for item in choices[:3]
    ]
    return HomePlan(reply=f"你说的是{'、'.join(names)}里的哪一个？")


def _action_plan(
    text: str,
    prior: str,
    devices: list[HomeEntity],
    state: HomeGrants,
    category: Category,
    action: HomeAction,
) -> HomePlan:
    selected = _single(_choose(text, prior, devices, state), _CATEGORY_NAMES[category], state)
    return (
        selected
        if isinstance(selected, HomePlan)
        else HomePlan((_operation(selected, action, state),))
    )


def _climate_adjustment(
    text: str,
    prior: str,
    members: list[HomeEntity],
    state: HomeGrants,
) -> HomePlan:
    action: HomeAction
    hint = "风速"
    option = None
    if re.search(r"向上吹|向下吹|上下摆|上吹|下吹", text):
        action, hint = "vertical_swing", "上下摆风"
    elif re.search(r"左右摆|向左吹|向右吹", text):
        action, hint = "horizontal_swing", "左右摆风"
    else:
        action = "fan_speed"
    group = _choose(text, prior, members, state)
    group_ids = {item.display_group for item in group}
    if group_ids and not any(action in item.capabilities for item in group):
        group = [item for item in members if item.display_group in group_ids]
    selected = _single(
        [item for item in group if action in item.capabilities], "空调" + hint, state
    )
    if isinstance(selected, HomePlan):
        return selected
    if action == "fan_speed":
        if re.search(r"低档|调到低|切低|切到低", text):
            option = next(
                (entry for entry in selected.options if normalize(entry) in {"低", "low"}), None
            )
        elif re.search(r"调低|小一点|小点|降低|减小", text):
            option = "lower"
        else:
            for word, valid in (
                ("高速", {"高", "high"}),
                ("中速", {"中", "medium"}),
                ("自动", {"自动", "auto"}),
            ):
                if word in text:
                    option = next(
                        (entry for entry in selected.options if normalize(entry) in valid), None
                    )
                    break
    else:
        exact = [entry for entry in selected.options if normalize(entry) in text]
        if exact:
            option = max(exact, key=len)
        elif "上吹" in text or "向上吹" in text:
            option = next((entry for entry in selected.options if "上吹" in entry), None)
        elif "自动" in text:
            option = next((entry for entry in selected.options if "自动" in entry), None)
    if re.search(r"能不能|能否|是否|可以吗|支持|有哪些", text) or option is None:
        if option and action != "fan_speed":
            question = f"要把{selected.display_name}切到「{option}」吗？"
            return HomePlan(
                reply=f"空调有「{option}」选项。实际风叶角度需现场确认。",
                question=question,
                choices=(_operation(selected, action, state, option=option),),
            )
        if not selected.options:
            return HomePlan(reply=f"暂时没有读到空调的{hint}选项。")
        return HomePlan(reply=f"空调{hint}有{'、'.join(selected.options[:8])}。你想选哪一项？")
    return HomePlan(
        (
            _operation(
                selected,
                action,
                state,
                option=option,
                hold=action == "fan_speed" and "保持制冷" in text,
            ),
        )
    )


def comfort_plan(room: str, entities: tuple[HomeEntity, ...], state: HomeGrants) -> HomePlan:
    members = [
        item
        for item in entities
        if normalize(service_area(item, state.preferences.get(item.entity_id, EntityPreference())))
        == normalize(room)
    ]
    readings: list[Operation] = []
    for kind in ("temperature", "humidity"):
        sensors = [
            item
            for item in members
            if _kind(item, state) == "environment" and item.device_class == kind
        ]
        candidates = _choose("", "", sensors, state)
        if len(candidates) == 1:
            readings.append(_operation(candidates[0], "read", state))
    fans = [
        item
        for item in members
        if _kind(item, state) == "climate"
        and "fan_speed" in item.connected
        and item.exposed
        and item.enabled
        and "fan_speed" in state.grants.get(item.entity_id, frozenset())
    ]
    if len(fans) == 1:
        fan = _operation(fans[0], "fan_speed", state, option="lower")
        return HomePlan(
            tuple(readings),
            companion=True,
            question=f"要把{fan.label}的风调小一点吗？",
            choices=(fan,),
        )
    return HomePlan(tuple(readings), companion=True)


def reply_to_offer(
    query: str,
    question: str,
    choices: tuple[Operation, ...],
    ask_room: bool,
    entities: tuple[HomeEntity, ...],
    state: HomeGrants,
    previous: str | None,
    legacy: tuple[HomeDevice, ...],
) -> HomePlan | None:
    text = normalize(query).strip("。！!？?")
    if cancellation(text):
        return HomePlan(reply="好，先不动。")
    if ask_room:
        room = _find_room(text, entities, state)
        if room and text in {normalize(room), "我在" + normalize(room), "在" + normalize(room)}:
            if previous and not _COMFORT.fullmatch(normalize(previous).strip("。！!？?")):
                return plan_home(
                    re.sub(r"房间|屋里|室内", lambda _: room, previous),
                    None,
                    entities,
                    state,
                    legacy,
                )
            return comfort_plan(room, entities, state)
        return None
    if not choices:
        return None
    if confirmation(text) and len(choices) == 1:
        selected = choices[0]
        if ("调小" in text or "低档" in text) and selected.request.action != "fan_speed":
            return HomePlan(reply="先确认一下，你想调整哪台设备的风速？")
    else:
        possible = [
            op
            for idx, op in enumerate(choices)
            if text
            in {
                normalize(op.label),
                *_names(op.entity, state.preferences.get(op.entity.entity_id, EntityPreference())),
                ("第一个", "第二个", "第三个")[idx],
            }
        ]
        if len(possible) != 1:
            if confirmation(text):
                return HomePlan(question=question, choices=choices)
            return None
        selected = possible[0]
    current = next((item for item in entities if item.entity_id == selected.entity.entity_id), None)
    if (
        current is None
        or current.display_group != selected.entity.display_group
        or service_area(current, state.preferences.get(current.entity_id, EntityPreference()))
        != selected.area
    ):
        return HomePlan(reply="设备目录已变化，请重新说一下要操作哪台设备。")
    return HomePlan((Operation(current, selected.request, selected.label, selected.area),))


def plan_home(
    query: str,
    previous: str | None,
    entities: tuple[HomeEntity, ...],
    state: HomeGrants,
    legacy: tuple[HomeDevice, ...],
    *,
    previous_room: str = "",
    previous_group: str = "",
) -> HomePlan | None:
    text = normalize(query).strip("。？！?!")
    prior = normalize(previous or "").strip("。？！?!")
    if re.fullmatch(r"再(?:关|开)(?:一次|一遍)", text):
        verb = text[1]
        if prior.startswith(verb):
            return plan_home(prior, None, entities, state, legacy)
        return HomePlan(reply="你想再操作哪台设备？")
    if re.search(r"提醒我|叫我|闹钟|hamcp|homeassistantmcp|assistmcp", text):
        return None
    if _COMFORT.fullmatch(text):
        room = _find_room(text, entities, state)
        location_given = bool(re.search(r"我(?:现在)?在", text))
        if not room and not location_given:
            room = previous_room or _previous_room(prior, entities, state)
        if not room:
            return HomePlan(
                reply="当前房间未知，未读取传感器。",
                companion=True,
                question="你现在在哪个房间？",
                ask_room=True,
            )
        return comfort_plan(room, entities, state)
    household = bool(_HOME_WORD.search(text))
    if household and _DELAY.search(text) and _WRITE.search(text):
        return HomePlan(reply="这次没有安排空调或其他家电定时执行。需要的话，我可以到时提醒你。")
    if (
        _NEGATED.search(text)
        and _WRITE.search(text)
        and not re.search(r"(?:能不能|能否|是否).*(?:吹|摆风)", text)
    ):
        return HomePlan(reply="这句话还不够明确，我没有发出设备指令。") if household else None
    named = _matches(text, list(entities), state)
    prior_devices = (
        (
            [item for item in entities if item.display_group == previous_group]
            or _matches(prior, list(entities), state)
        )
        if _BRIGHTNESS.search(text)
        else []
    )
    relative_groups = {
        item.display_group
        for item in (named or prior_devices)
        if item.domain == "button" and _kind(item, state) == "lighting"
    }
    if not (
        household or named or relative_groups or (_BRIGHTNESS.search(text) and "挂灯" in prior)
    ):
        return None
    if _WRITE.search(text) and re.search(r"(?:[,。;]|然后|再把|并且)(?!保持制冷(?:$|[。]))", text):
        return HomePlan(reply="请一次告诉我要控制的设备和动作。")
    if re.search(r"别|不要|不用|取消", text):
        return HomePlan(reply="我没有发出设备指令。")
    if re.search(r"重启|关机|开机", text) and any(
        _kind(item, state) in {"computer", "network"} for item in named
    ):
        return HomePlan(reply="这些设备在智能家居里只提供已接入并授权的状态查询。")

    room = _find_room(text, entities, state)
    if not room and re.search(r"房间|屋里|室内", text):
        room = previous_room or _previous_room(prior, entities, state)
        if not room:
            return HomePlan(question="你说的是哪个房间？", ask_room=True)
    if not room and re.match(r"那|它|这台|湿度呢|风调|把风", text):
        candidate_room = previous_room or _previous_room(prior, entities, state)
        if candidate_room and (
            not named
            or any(
                service_area(item, state.preferences.get(item.entity_id, EntityPreference()))
                == candidate_room
                for item in named
            )
        ):
            room = candidate_room
    by_room = [
        item
        for item in entities
        if not room
        or normalize(service_area(item, state.preferences.get(item.entity_id, EntityPreference())))
        == normalize(room)
    ]
    named_ids = {item.entity_id for item in named}
    selection = [item for item in by_room if item.enabled or item.entity_id in named_ids]
    climate = [item for item in selection if _kind(item, state) == "climate"]
    lighting = [item for item in selection if _kind(item, state) == "lighting"]
    explicit_printer = (
        "拓竹" in text or "打印机" in text or any(_kind(item, state) == "printer" for item in named)
    )
    explicit_computer = re.search(r"ubuntu|服务器|虚拟机|负载", text) or any(
        _kind(item, state) == "computer" for item in named
    )
    if explicit_printer or explicit_computer:
        category: Category = "printer" if explicit_printer else "computer"
        if _WRITE.search(text) and not re.search(r"打完|还有多久", text):
            return HomePlan(reply="这里可以查询这类设备已授权的状态。")
        key = (
            r"剩余时间|remaining_time"
            if explicit_printer and re.search(r"多久|打完|进度", text)
            else r"风扇|fan_speed"
            if explicit_printer and "风扇" in text
            else r"负载|cpu_load"
            if explicit_computer and "负载" in text
            else None
        )
        monitors = [
            item
            for item in selection
            if _kind(item, state) == category
            and item.domain in {"sensor", "binary_sensor", "switch"}
            and (key is None or re.search(key, item.index_text))
        ]
        # Device names travel with every member. Preserve explicit device scope
        # even when the named entity itself measures a different quantity.
        if named:
            groups = {item.display_group for item in named}
            monitors = [item for item in monitors if item.display_group in groups]
        if explicit_computer and key is None:
            status = [
                item
                for item in monitors
                if item.domain == "switch"
                or re.search(r"power_state|running_state|运行状态|电源状态", item.index_text)
            ]
            monitors = status or monitors
        return _action_plan(text, prior, monitors, state, category, "read")
    if re.search(r"风速|摆风|向[上下左右]吹|风调|风小|风大|风.*小一点|风.*小点|上吹", text):
        if not room and not any(item in climate for item in named):
            remembered = [item for item in climate if item.display_group == previous_group]
            climate = (
                remembered
                or [
                    item
                    for item in climate
                    if previous_room
                    and service_area(
                        item, state.preferences.get(item.entity_id, EntityPreference())
                    )
                    == previous_room
                ]
                or climate
            )
        return _climate_adjustment(text, prior, climate, state)
    if re.search(r"温度|湿度|热不热|多少度|几度", text) and not _WRITE.search(text):
        if re.search(r"空调.*(设|几度|多少度|温度)|设定温度", text):
            return _action_plan(
                text,
                prior,
                [item for item in climate if item.domain == "climate"],
                state,
                "climate",
                "read",
            )
        classes = [
            cls
            for cls, pattern in (
                ("temperature", r"温度|热不热|多少度|几度"),
                ("humidity", r"湿度"),
            )
            if re.search(pattern, text)
        ]
        if len(classes) == 1 and not room and previous and "湿度" in text:
            inherited_room = _find_room(prior, entities, state)
            if inherited_room:
                selection = [
                    item
                    for item in selection
                    if service_area(item, state.preferences.get(item.entity_id, EntityPreference()))
                    == inherited_room
                ]
        operations: list[Operation] = []
        for cls in classes:
            choice = _single(
                _choose(
                    text,
                    prior,
                    [
                        item
                        for item in selection
                        if _kind(item, state) == "environment" and item.device_class == cls
                    ],
                    state,
                ),
                "温度传感器" if cls == "temperature" else "湿度传感器",
                state,
            )
            if isinstance(choice, HomePlan):
                return choice
            operations.append(_operation(choice, "read", state))
        return HomePlan(tuple(operations))
    if "挂灯" in text or relative_groups or ("挂灯" in prior and _BRIGHTNESS.search(text)):
        button_actions: tuple[tuple[str, HomeAction], ...] = (
            (r"调暗|暗一点|暗点", "dim"),
            (r"调亮|亮一点|亮点", "brighten"),
            (r"调冷|冷一点", "cooler"),
            (r"调暖|暖一点", "warmer"),
            (r"切换开关", "toggle"),
        )
        for words, action in button_actions:
            if re.search(words, text):
                return _action_plan(
                    text,
                    prior,
                    [
                        item
                        for item in lighting
                        if action in item.capabilities
                        and (not relative_groups or item.display_group in relative_groups)
                    ],
                    state,
                    "lighting",
                    action,
                )
        if _BRIGHTNESS.search(text):
            return HomePlan(reply="屏幕挂灯只提供相对调节按钮，读不到当前亮度百分比。")
    if group_match := re.fullmatch(
        r"(?:请|帮我)?(?:把)?(?:关掉|关闭|关|打开|开)(?:所有|全部)?(?:(?P<scope>[^,，。]{1,12})的)?灯",
        text,
    ):
        if group_match["scope"] and not room:
            return HomePlan(
                reply=f"没找到「{group_match['scope']}」对应的照明范围。请再说一次房间和灯名。"
            )
        action = "off" if "关" in text else "on"
        if room or re.search("所有|全部", text):
            if room:
                targets = [
                    item
                    for item in lighting
                    if item.domain == "light" and item.category == "lighting"
                ]
            else:
                ids = {item.entity_id for item in legacy}
                targets = [
                    item for item in lighting if item.domain == "light" and item.entity_id in ids
                ]
            if not targets:
                return HomePlan(reply="没有找到这个范围内的照明。")
            if len(targets) > 24:
                return HomePlan(reply="这个范围内灯具较多，你想控制哪个房间？")
            return HomePlan(tuple(_operation(item, action, state) for item in targets))
        candidates = _choose(
            text, prior, [item for item in lighting if item.domain == "light"], state
        )
        selected = _single(candidates, "照明", state)
        if isinstance(selected, HomePlan):
            if len(candidates) > 1:
                return HomePlan(
                    question=selected.reply or "",
                    choices=tuple(_operation(item, action, state) for item in candidates[:3]),
                )
            return selected
        return HomePlan((_operation(selected, action, state),))

    # Preserve absolute light, setpoint and cover behavior through the existing parser.
    request = resolve_command(text, legacy, prior)
    if request:
        compatible = [
            item
            for item in selection
            if item.name == request.target and request.action in item.capabilities
        ]
        selected = _single(compatible, request.target, state)
        return (
            selected
            if isinstance(selected, HomePlan)
            else HomePlan((_operation(selected, request.action, state, request=request),))
        )
    power = re.fullmatch(
        r"(?:请|帮我)?(?:把)?(?P<verb>打开|开启|关掉|关闭|关上|停止|开|关)(?P<target>[^，。]{1,32})",
        text,
    )
    if power:
        power_candidates = [
            item
            for item in named
            if item in selection
            and item.enabled
            and (
                power["target"]
                in _names(item, state.preferences.get(item.entity_id, EntityPreference()))
                or (
                    room
                    and power["target"].removeprefix(normalize(room)).lstrip("的")
                    in _names(item, state.preferences.get(item.entity_id, EntityPreference()))
                )
            )
            and _kind(item, state) in HOUSEHOLD
            and item.domain in {"light", "climate", "cover", "switch", "media_player"}
        ]
        if power_candidates:
            item = _single(power_candidates, power["target"], state)
            if isinstance(item, HomePlan):
                return item
            opening = power["verb"] in {"打开", "开启", "开"}
            if power["verb"] == "停止":
                return (
                    HomePlan((_operation(item, "stop", state),))
                    if item.domain == "cover"
                    else HomePlan(reply="这台设备不支持停止动作。")
                )
            action = (
                ("open" if opening else "close")
                if item.domain == "cover"
                else ("on" if opening else "off")
            )
            return HomePlan((_operation(item, action, state),))
        if household:
            return HomePlan(reply=f"家居目录里没有找到「{power['target']}」。")
    if named and re.search(r"状态|开着吗|关着吗|怎么样|查一下", text):
        choices = [
            item
            for item in named
            if item.enabled and "read" in item.capabilities and _kind(item, state) in HOUSEHOLD
        ]
        item = _single(choices, "对应的设备", state)
        return item if isinstance(item, HomePlan) else HomePlan((_operation(item, "read", state),))
    return None


_STATUS_TEXT = {
    "not_connected": "尚未接入 CW2",
    "not_granted": "这个动作尚未授权",
    "not_exposed": "该实体尚未向 HA Assist 暴露",
    "unavailable": "设备当前离线或没有读数",
    "connection_unavailable": "暂时连不上 HA",
    "unsupported": "设备当前不支持这个动作",
    "unconfirmed": "设备未确认结果",
    "not_attempted": "这次未操作",
    "mode_mismatch": "目前未处于制冷，未调风速",
    "mode_changed": "风速已回读，制冷状态发生变化，请检查空调",
    "clarify": "当前是自动风速，要切到低档吗？",
}


def summarize_operation(operation: Operation, result: dict[str, JsonValue]) -> str:
    label = operation.label
    status = str(result.get("status"))
    if status in _STATUS_TEXT:
        ending = "" if status == "clarify" else "。"
        return f"{label}，{_STATUS_TEXT[status]}{ending}"
    if status == "accepted" and operation.entity.domain == "button":
        return f"已发送{label}的相对调节指令，设备没有回报调节结果。"
    if status == "verified":
        if isinstance(option := result.get("option"), str):
            suffix = "，保持制冷" if operation.request.hold_cool else ""
            return f"{label}回读为「{option}」{suffix}。"
        if (reading := result.get("reading")) is not None:
            displayed = (
                f"{reading:.2f}".rstrip("0").rstrip(".")
                if isinstance(reading, float)
                else str(reading)
            )
            unit = result.get("unit") or ""
            return f"{label}是 {displayed}{unit}。"
    return summarize_result(operation.request, {"devices": [result]})
