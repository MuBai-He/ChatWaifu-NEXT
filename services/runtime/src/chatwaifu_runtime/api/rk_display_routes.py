"""Owner-only display controls for the Runtime's configured RK device."""

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, ValidationError

from chatwaifu_runtime.bootstrap.container import RuntimeContainer

router = APIRouter(prefix="/v1/devices/rk-display", tags=["devices"])


class DisplayState(BaseModel):
    model_config = ConfigDict(strict=True)
    autostart: bool
    running: bool
    online: bool


class Autostart(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


async def _operate(request: Request, action: str) -> DisplayState:
    container: RuntimeContainer = request.app.state.container
    device = container.rk_device
    if device is None:
        raise HTTPException(404, "当前服务未连接 RK3588 桌宠")
    try:
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=httpx.Timeout(22, connect=2)
        ) as client:
            response = await client.post(
                f"{device.base_url}/display", json={"action": action}, headers=device.headers()
            )
        if response.status_code == 409:
            raise HTTPException(409, str(response.json().get("message", "板端尚未确认操作"))[:120])
        response.raise_for_status()
        return DisplayState.model_validate_json(response.content)
    except (httpx.HTTPError, ValidationError, ValueError) as error:
        raise HTTPException(503, "暂时无法连接板端桌宠控制服务") from error


@router.get("")
async def read_display(request: Request) -> DisplayState:
    return await _operate(request, "status")


@router.put("/autostart")
async def set_autostart(request: Request, body: Autostart) -> DisplayState:
    return await _operate(request, "enable" if body.enabled else "disable")


@router.post("/reload")
async def reload_display(request: Request) -> DisplayState:
    return await _operate(request, "reload")
