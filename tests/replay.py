"""Replay Night_Watch_Night_0.json against the app and diff graded fields."""
import asyncio
import json
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.main import app  # noqa: E402

FILE = Path(sys.argv[1] if len(sys.argv) > 1 else "problem_set/Night_Watch_Night_0.json")
GRADED = ["decision", "reason_codes", "matched_rules", "actions", "balance_after"]


def diff(exp, got):
    bad = []
    for k in GRADED:
        if k in exp and exp.get(k) != got.get(k):
            bad.append((k, exp.get(k), got.get(k)))
    for k, v in (exp.get("facts") or {}).items():
        if (got.get("facts") or {}).get(k) != v:
            bad.append(("facts." + k, v, (got.get("facts") or {}).get(k)))
    return bad


async def main():
    night = json.loads(FILE.read_text(encoding="utf-8"))
    dels = night["deliveries"]
    order = {s: i for w in night.get("waves", []) for i, s in enumerate(w["order"])}
    ok = fail = 0
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as cl:
        async def send(d, delay=0.0):
            await asyncio.sleep(delay)
            r = await cl.post("/decide", json=d["event"])
            return d, r

        i = 0
        while i < len(dels):
            if dels[i]["wave"] == "seq":
                batch = [dels[i]]
                i += 1
                res = [await send(batch[0])]
            else:
                batch = []
                while i < len(dels) and dels[i]["wave"] != "seq":
                    batch.append(dels[i])
                    i += 1
                res = await asyncio.gather(*[
                    send(d, 0.02 * order.get(d["event"]["seq"], 0)) for d in batch])
            for d, r in res:
                exp = d["body"]
                got = r.json()
                bad = [] if r.status_code == d["status"] else [("status", d["status"], r.status_code)]
                if r.status_code == d["status"]:
                    bad += diff(exp, got)
                seq = d["event"]["seq"]
                if bad:
                    fail += 1
                    print(f"seq {seq} FAIL", bad)
                else:
                    ok += 1
                    print(f"seq {seq} ok")
    print(f"{ok} ok, {fail} failed")


asyncio.run(main())
