"""FastAPI application factory and development entrypoint."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.responses import FileResponse
from starlette.staticfiles import StaticFiles

from chatwaifu_runtime.api.agent_routes import router as agent_router
from chatwaifu_runtime.api.channel_group_routes import router as channel_group_router
from chatwaifu_runtime.api.channel_pairing_routes import router as channel_pairing_router
from chatwaifu_runtime.api.channel_proactive_routes import router as channel_proactive_router
from chatwaifu_runtime.api.channel_settings_routes import router as channel_settings_router
from chatwaifu_runtime.api.guard import LocalClientGuardMiddleware
from chatwaifu_runtime.api.harness_routes import router as harness_router
from chatwaifu_runtime.api.home_assistant_routes import router as home_assistant_router
from chatwaifu_runtime.api.information_routes import router as information_router
from chatwaifu_runtime.api.interaction_diagnostics_routes import (
    router as interaction_diagnostics_router,
)
from chatwaifu_runtime.api.knowledge_routes import router as knowledge_router
from chatwaifu_runtime.api.knowledge_routes import sync_router
from chatwaifu_runtime.api.password_routes import router as password_router
from chatwaifu_runtime.api.personal_assistant_routes import router as personal_assistant_router
from chatwaifu_runtime.api.photo_memory_routes import router as photo_memory_router
from chatwaifu_runtime.api.rk_display_routes import router as rk_display_router
from chatwaifu_runtime.api.routes import router
from chatwaifu_runtime.api.sticker_library_routes import router as sticker_library_router
from chatwaifu_runtime.api.web_client import mount_web_client
from chatwaifu_runtime.bootstrap.container import (
    RuntimeCleanupError,
    RuntimeContainer,
    RuntimeLifecycleError,
)
from chatwaifu_runtime.config.settings import Settings, load_settings
from chatwaifu_runtime.mcp_server import RuntimeMcpServer
from chatwaifu_runtime.observability.logging import configure_logging

DESKTOP_WEB_ORIGINS = (
    "http://tauri.localhost",
    "tauri://localhost",
    "https://tauri.localhost",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
)


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved_settings = settings or load_settings()
    container = RuntimeContainer(resolved_settings)
    mcp_server = RuntimeMcpServer(container)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        app.state.container = container
        app.state.mcp_server = mcp_server
        primary: BaseException | None = None
        try:
            await container.start()
            await mcp_server.start()
            yield
        except BaseException as error:
            primary = error

        cleanup_errors: list[BaseException] = []
        for name, callback in (
            ("mcp_server", mcp_server.stop),
            ("runtime_container", container.stop),
        ):
            try:
                await callback()
            except BaseException as error:
                cleanup_errors.append(
                    RuntimeCleanupError(name, error) if isinstance(error, Exception) else error
                )

        if primary is not None and not cleanup_errors:
            raise primary
        errors = ([primary] if primary is not None else []) + cleanup_errors
        if not errors:
            return
        if all(isinstance(error, Exception) for error in errors):
            raise RuntimeLifecycleError(
                "application lifespan and cleanup failed",
                [error for error in errors if isinstance(error, Exception)],
            )
        raise BaseExceptionGroup("application lifespan and cleanup failed", errors)

    app = FastAPI(title="ChatWaifu NEXT Runtime", version="0.1.0", lifespan=lifespan)
    app.state.container = container
    app.state.mcp_server = mcp_server

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        if _request.url.path.startswith(("/v1/personal-information/", "/v1/knowledge/")):
            return JSONResponse(status_code=422, content={"detail": "information_request_invalid"})
        if _request.url.path.startswith("/v1/personal-assistant/oauth/"):
            return JSONResponse(status_code=422, content={"detail": "授权请求格式无效"})
        if _request.url.path.startswith("/v1/channel-pairing-sessions"):
            return JSONResponse(status_code=422, content={"detail": "QQ 配对请求格式无效。"})
        if _request.url.path.startswith("/v1/runtime/password"):
            return JSONResponse(
                status_code=422,
                content={"detail": "密码请求格式无效，请使用 12-128 个字符的新密码。"},
                headers={"Cache-Control": "no-store"},
            )
        if _request.url.path != "/v1/realtime/configuration":
            return await request_validation_exception_handler(_request, exc)
        # Both error locations and custom messages can contain submitted text.
        # Return a fixed message rather than serializing any validation payload.
        return JSONResponse(
            status_code=422, content={"detail": "实时语音配置格式无效，请检查输入。"}
        )

    _ = validation_exception_handler

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(
            dict.fromkeys(
                (
                    resolved_settings.runtime.web_origin,
                    *DESKTOP_WEB_ORIGINS,
                    *resolved_settings.security.allowed_origins,
                )
            )
        ),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Accept",
            "Authorization",
            "Content-Type",
            "Last-Event-ID",
            "MCP-Protocol-Version",
            "MCP-Session-Id",
        ],
        expose_headers=["MCP-Protocol-Version", "MCP-Session-Id"],
    )
    app.add_middleware(
        LocalClientGuardMiddleware,
        settings=resolved_settings,
        capability_token=container.capability_token,
        ticket_store=container.ws_ticket_store,
        password_auth=container.password_auth,
        knowledge_viewer=container.knowledge.repository.validate_viewer,
    )
    knowledge_web = resolved_settings.knowledge.web_dir
    if resolved_settings.knowledge.enabled and knowledge_web is not None:
        if not (knowledge_web / "index.html").is_file():
            raise ValueError("knowledge_web_build_missing")
        app.mount(
            "/knowledge-assets", StaticFiles(directory=knowledge_web), name="knowledge-assets"
        )

        async def knowledge_page() -> FileResponse:
            return FileResponse(
                knowledge_web / "index.html",
                headers={
                    "Cache-Control": "no-store",
                    "Content-Security-Policy": "default-src 'self'; script-src 'self'; "
                    "style-src 'self' "
                    "'unsafe-inline'; img-src 'self' data: blob:; connect-src "
                    "'self'; frame-ancestors 'none'; object-src 'none'; base-uri "
                    "'none'",
                    "Referrer-Policy": "no-referrer",
                },
            )

        app.add_api_route("/knowledge", knowledge_page, methods=["GET"], include_in_schema=False)

    mount_web_client(app, resolved_settings)

    app.include_router(router)
    app.include_router(password_router)
    app.include_router(agent_router)
    app.include_router(channel_pairing_router)
    app.include_router(channel_proactive_router)
    app.include_router(channel_group_router)
    app.include_router(channel_settings_router)
    app.include_router(interaction_diagnostics_router)
    app.include_router(personal_assistant_router)
    app.include_router(information_router)
    app.include_router(harness_router)
    app.include_router(home_assistant_router)
    app.include_router(rk_display_router)
    app.include_router(sync_router)
    app.include_router(knowledge_router)
    app.include_router(sticker_library_router)
    app.include_router(photo_memory_router)
    # Keep this catch-all mount last so existing /v1 and documentation routes
    # retain precedence while the official MCP app owns the exact /mcp path.
    app.mount("/", mcp_server.app, name="mcp")
    return app


def run() -> None:
    settings = load_settings()
    configure_logging(settings.log_level)
    uvicorn.run(
        create_app(settings),
        host=settings.runtime.host,
        port=settings.runtime.port,
        log_config=None,
    )


if __name__ == "__main__":
    run()
