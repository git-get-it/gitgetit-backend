"""Optional tunnel target. Only the fixed webhook path reaches the desktop API."""
import httpx
from fastapi import FastAPI, Request, Response

app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)


@app.post("/webhooks/github")
async def forward(request: Request) -> Response:
    headers = {key: request.headers[key] for key in (
        "x-hub-signature-256", "x-github-event", "x-github-delivery"
    ) if key in request.headers}
    if "x-hub-signature-256" not in headers:
        return Response(status_code=401)
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=8) as client:
            result = await client.post("http://127.0.0.1:8000/webhooks/github",
                                       headers=headers, content=request.stream())
    except httpx.HTTPError:
        return Response(status_code=502)
    return Response(status_code=result.status_code)
