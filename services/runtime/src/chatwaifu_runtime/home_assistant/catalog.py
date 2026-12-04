"""Merge Home Assistant discovery with owner display preferences."""

import re
import unicodedata
from collections.abc import Iterable
from typing import Literal, cast

from chatwaifu_runtime.home_assistant.config import HomeAction, HomeDevice
from pydantic import BaseModel, ConfigDict, Field, field_validator

type Category = Literal[
    "lighting",
    "environment",
    "climate",
    "cover",
    "outlet",
    "speaker",
    "printer",
    "computer",
    "network",
    "diagnostic",
    "other",
]
HOUSEHOLD = frozenset({"lighting", "environment", "climate", "cover", "outlet", "speaker"})
ENTITY_ID = r"^[a-z_][a-z0-9_]*\.[a-z0-9_]+$"


class EntityPreference(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)

    name: str | None = Field(default=None, min_length=1, max_length=64)
    category: Category | None = None
    area: str | None = Field(default=None, min_length=1, max_length=64)
    priority: Literal["default", "favorite", "secondary"] = "default"


class HomeEntity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entity_id: str = Field(pattern=ENTITY_ID, max_length=150)
    name: str = Field(min_length=1, max_length=255)
    aliases: tuple[str, ...] = ()
    device_id: str | None = None
    device_name: str | None = None
    area: str | None = None
    area_aliases: tuple[str, ...] = ()
    device_class: str | None = None
    entity_category: str | None = None
    platform: str = ""
    exposed: bool | None = None
    enabled: bool = True
    available: bool | None = None
    ha_actions: tuple[str, ...] = ()
    connected: tuple[HomeAction, ...] = ()
    options: tuple[str, ...] = ()

    @field_validator("aliases", "area_aliases", mode="before")
    @classmethod
    def discard_non_string_alias_metadata(cls, value: object) -> tuple[str, ...]:
        # Some HA registry versions expose numeric alias metadata. It is not
        # usable as a spoken name, so keep only actual text aliases.
        if not isinstance(value, (list, tuple)):
            return ()
        aliases = cast(Iterable[object], value)
        return tuple(alias for alias in aliases if isinstance(alias, str) and alias.strip())

    @property
    def domain(self) -> str:
        return self.entity_id.partition(".")[0]

    @property
    def index_text(self) -> str:
        return normalize(
            " ".join((self.entity_id, self.name, self.device_name or "", *self.aliases))
        )

    @property
    def category(self) -> Category:
        if (
            self.entity_category in {"diagnostic", "config"}
            or self.domain == "update"
            or re.search("指示灯|indicator", self.index_text)
        ):
            return "diagnostic"
        if "bambu" in self.platform or re.search(
            "拓竹|打印仓|chamberlight|3dprinter", self.index_text
        ):
            return "printer"
        if self.platform in {"glances", "vmware", "proxmoxve"} or re.search(
            "ubuntu|virtualmachine|负载|cpuload|vm[.:_]", self.index_text
        ):
            return "computer"
        if self.platform in {"snmp", "unifi", "netbird", "asuswrt", "ping"}:
            return "network"
        if self.domain == "light" or re.search("lightbar|屏幕挂灯", self.index_text):
            return "lighting"
        if self.domain == "climate" or re.search("空调|aircondition", self.index_text):
            return "climate"
        if self.domain == "cover":
            return "cover"
        if self.domain == "sensor" and self.device_class in {"temperature", "humidity"}:
            return "environment"
        if self.domain == "switch" and (
            self.device_class == "outlet" or re.search("插座|smartplug", self.index_text)
        ):
            return "outlet"
        if self.domain == "media_player":
            return "speaker"
        return "other"

    @property
    def display_group(self) -> str:
        if self.domain == "light" or not self.device_id:
            return self.entity_id
        return self.device_id

    @property
    def display_name(self) -> str:
        if (
            self.category == "climate"
            and self.device_name in {"空调", "Air Conditioner"}
            and self.area
        ):
            return self.area + self.device_name
        return (
            self.device_name
            if self.display_group != self.entity_id and self.device_name
            else self.name
        )

    @property
    def capabilities(self) -> tuple[str, ...]:
        # Extra actions remain visible as requiring setup even before a binding exists.
        inferred = None
        if self.domain == "select" and self.category == "climate":
            inferred = next(
                (
                    action
                    for term, action in (
                        ("风速", "fan_speed"),
                        ("上下摆", "vertical_swing"),
                        ("左右摆", "horizontal_swing"),
                    )
                    if term in self.index_text
                ),
                None,
            )
        if self.domain == "button" and self.category == "lighting":
            inferred = next(
                (
                    action
                    for term, action in (
                        ("dimmer", "dim"),
                        ("brighter", "brighten"),
                        ("cooler", "cooler"),
                        ("warmer", "warmer"),
                        ("toggle", "toggle"),
                    )
                    if term in self.index_text
                ),
                None,
            )
        return tuple(dict.fromkeys((*self.ha_actions, inferred))) if inferred else self.ha_actions


class CatalogPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[HomeEntity] = Field(max_length=200)
    next_cursor: str | None = Field(max_length=150)


def service_area(item: HomeEntity, preference: EntityPreference) -> str:
    if preference.area:
        return preference.area
    if item.domain == "light" and item.name.startswith(("走廊", "过道")):
        return "走廊"
    return item.area or ""


# Chinese STT may return either script. Fold household vocabulary for matching
# only. Keep original labels, native enum values and the committed transcript.
_HOME_SCRIPT = str.maketrans(
    {
        pair[0]: pair[1]
        for pair in (
            "關关 開开 燈灯 臥卧 寧宁 熱热 調调 風风 濕湿 溫温 間间 廳厅 "
            "廚厨 書书 裡里 這这 個个 現现 點点 麼么 幾几 設设 檔档 擺摆 "
            "動动 讀读 數数 機机 時时 長长 還还 網网 絡络 壓压 負负 載载 "
            "傳传 詢询 態态 顯显 幕幕 簾帘 請请 幫帮 對对 覺觉 悶闷 確确 "
            "認认 選选 擇择 檢检 測测 後后 鐘钟 鬧闹 聲声 體体 啟启 閉闭 "
            "處处 涼凉 電电 腦脑 氣气 餘余 將将"
        ).split()
    }
)


def normalize(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().translate(_HOME_SCRIPT).split())


def merge_legacy(
    discovered: tuple[HomeEntity, ...] | None,
    legacy: tuple[HomeDevice, ...],
) -> tuple[HomeEntity, ...]:
    entities = {item.entity_id: item for item in discovered or ()}
    for device in legacy:
        old = entities.get(device.entity_id)
        if old is None:
            entities[device.entity_id] = HomeEntity(
                entity_id=device.entity_id,
                name=device.name,
                aliases=device.aliases,
                connected=device.actions if discovered is None else (),
                ha_actions=device.actions,
            )
            continue
        entities[device.entity_id] = old.model_copy(
            update={
                "name": device.name,
                "aliases": tuple(dict.fromkeys((old.name, *old.aliases, *device.aliases))),
                "connected": tuple(action for action in old.connected if action in device.actions),
            }
        )
    return tuple(entities.values())
