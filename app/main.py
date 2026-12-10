import asyncio
from contextlib import asynccontextmanager
import json
import logging
import time

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

load_dotenv()

from . import compiler, engine  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nightwatch.http")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(compiler.warmup())
    yield
    if not task.done():
        task.cancel()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health():
    return {"status": "ok"}


def _bad_json_const(val: str):
    raise ValueError(f"Non-standard JSON constant: {val}")


@app.post("/decide")
async def decide(request: Request):
    t0 = time.monotonic()
    raw = await request.body()
    try:
        obj = json.loads(raw, parse_constant=_bad_json_const)
    except Exception:
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    if not isinstance(obj, dict):
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    status, body = await engine.handle(obj)
    ms = int((time.monotonic() - t0) * 1000)
    outcome = body.get("decision") or body.get("error")
    log.info("sid=%s seq=%s type=%s status=%s out=%s ms=%d",
             obj.get("session_id"), obj.get("seq"), obj.get("type"), status, outcome, ms)
    return JSONResponse(body, status_code=status)
