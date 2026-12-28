"""Authenticated owner-only information proposals. Provider keys stay in Runtime."""

from fastapi import APIRouter, HTTPException, Request, Response

from chatwaifu_runtime.information.contracts import (
    AnalyzeInformationRequest,
    AnalyzeInformationResponse,
)
from chatwaifu_runtime.information.service import (
    InformationRateLimited,
    InformationUnavailable,
    InvalidInformationOutput,
    PersonalInformationService,
    SensitiveInformation,
)
from chatwaifu_runtime.personal_assistant.repository import AssistantAccessError
from chatwaifu_runtime.providers.failures import ModelInputTooLarge

router = APIRouter(prefix="/v1/personal-information", tags=["personal-information"])


def _service(request: Request) -> PersonalInformationService:
    return request.app.state.container.information


@router.get("/status")
async def information_status(request: Request, response: Response) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    return _service(request).status()


@router.post("/analyze", response_model=AnalyzeInformationResponse)
async def analyze_information(
    request: Request, response: Response, body: AnalyzeInformationRequest
) -> AnalyzeInformationResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        return await _service(request).analyze(body)
    except AssistantAccessError:
        raise HTTPException(403, "owner_session_required") from None
    except ModelInputTooLarge:
        raise HTTPException(413, "information_input_too_large") from None
    except SensitiveInformation:
        raise HTTPException(422, "information_review_required") from None
    except InformationRateLimited as error:
        raise HTTPException(
            503,
            str(error),
            headers={"Retry-After": str(error.retry_seconds), "Cache-Control": "no-store"},
        ) from None
    except InformationUnavailable as error:
        raise HTTPException(503, str(error)) from None
    except InvalidInformationOutput:
        raise HTTPException(502, "information_model_output_invalid") from None
