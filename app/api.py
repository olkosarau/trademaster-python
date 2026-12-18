import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import academy, admin, cabinet, mentor, security, storage

DOCS = os.getenv("ENABLE_DOCS") == "1"
app = FastAPI(title="TradeMaster API", version="0.2.0",
              docs_url="/docs" if DOCS else None, redoc_url=None, openapi_url="/openapi.json" if DOCS else None)
limiter = security.Limiter()


@app.get("/health")
def health():
    try:
        if storage.ready():
            return {"status": "ready"}
    except Exception:
        pass
    raise HTTPException(503, "Database or migration unavailable")


app.include_router(cabinet.router)
from . import trading_api
app.include_router(trading_api.router)
from . import robot_api
app.include_router(robot_api.router)


@app.exception_handler(RequestValidationError)
async def invalid_input(request, exc):
    # Validation details can contain submitted secrets.
    return JSONResponse(status_code=422, content={"detail":"Проверьте формат полей запроса."})


@app.middleware("http")
async def private_responses(request, call_next):
    response = await call_next(request)
    for name, value in security.headers().items():
        response.headers[name] = value
    return response


@app.middleware("http")
async def rate_limit(request, call_next):
    # Включается в compose (RATE_LIMIT=1); Telegram-вебхук и проверка здоровья не ограничиваются.
    if os.getenv("RATE_LIMIT") == "1":
        wait = limiter.check(request.method, request.url.path, security.client_ip(request.scope))
        if wait:
            return JSONResponse(status_code=429, content={"detail": "Слишком много запросов. Повторите позже."},
                                headers={**security.headers(), "Retry-After": str(wait)})
    return await call_next(request)


from . import research
app.include_router(research.router)
from . import position_ops
app.include_router(position_ops.router)
from . import telegram_ops
app.include_router(telegram_ops.router)
app.include_router(academy.router)
app.include_router(mentor.router)
app.include_router(admin.router)

app.mount("/", StaticFiles(directory=Path(__file__).with_name("static"), html=True), name="cabinet")
