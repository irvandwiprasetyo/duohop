import json
import os
import uuid
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")

FEEDBACK_FILE = "feedback_data.json"
ADMIN_PIN = os.getenv("ADMIN_PIN", "1234")

waiting_queues: dict[str, list[dict]] = {
    "male": [],
    "female": [],
}
clients: dict[str, dict] = {}


class FeedbackCreate(BaseModel):
    nickname: str = "Anonymous"
    message: str


class FeedbackReply(BaseModel):
    pin: str
    reply: str


def load_feedback() -> list[dict]:
    if not os.path.exists(FEEDBACK_FILE):
        return []
    try:
        with open(FEEDBACK_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_feedback(items: list[dict]):
    with open(FEEDBACK_FILE, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)


def opposite_gender(gender: str) -> str:
    return "female" if gender == "male" else "male"


def remove_from_queues(client_id: str):
    for g in ("male", "female"):
        waiting_queues[g] = [item for item in waiting_queues[g] if item["id"] != client_id]


async def try_match(client_id: str):
    me = clients.get(client_id)
    if not me or me["partner_id"] is not None:
        return

    target = opposite_gender(me["gender"])
    queue = waiting_queues[target]

    while queue:
        candidate = queue.pop(0)
        partner_id = candidate["id"]
        partner = clients.get(partner_id)

        if partner and partner["partner_id"] is None and partner_id != client_id:
            me["partner_id"] = partner_id
            partner["partner_id"] = client_id
            await me["ws"].send_json({"type": "matched", "role": "caller"})
            await partner["ws"].send_json({"type": "matched", "role": "callee"})
            return

    remove_from_queues(client_id)
    waiting_queues[me["gender"]].append({"id": client_id})
    await me["ws"].send_json({"type": "waiting"})


async def unpair(client_id: str, requeue_self: bool = False):
    me = clients.get(client_id)
    if not me:
        return

    remove_from_queues(client_id)
    partner_id = me.get("partner_id")
    me["partner_id"] = None

    if partner_id and partner_id in clients:
        partner = clients[partner_id]
        partner["partner_id"] = None
        try:
            await partner["ws"].send_json({"type": "partner_left"})
        except Exception:
            pass
        await try_match(partner_id)

    if requeue_self:
        await try_match(client_id)

@app.get("/manifest.webmanifest")
async def manifest_webmanifest():
    return FileResponse("static/manifest.webmanifest", media_type="application/manifest+json")

@app.get("/sw.js")
async def service_worker():
    return FileResponse("static/sw.js", media_type="application/javascript")


@app.get("/")
async def home():
    return FileResponse("static/index.html")


@app.get("/feedback")
async def feedback_page():
    return FileResponse("static/feedback.html")


@app.get("/api/feedback")
async def get_feedback():
    return load_feedback()


@app.post("/api/feedback")
async def post_feedback(item: FeedbackCreate):
    text = item.message.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Feedback message cannot be empty.")
    nick = (item.nickname or "Anonymous").strip()[:30] or "Anonymous"

    items = load_feedback()
    entry = {
        "id": str(uuid.uuid4())[:8],
        "nickname": nick,
        "message": text[:600],
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "replies": [],
    }
    items.insert(0, entry)
    save_feedback(items[:100])
    return entry


@app.post("/api/feedback/{item_id}/reply")
async def reply_feedback(item_id: str, body: FeedbackReply):
    if body.pin != ADMIN_PIN:
        raise HTTPException(status_code=403, detail="Invalid Admin PIN.")
    reply_text = body.reply.strip()
    if not reply_text:
        raise HTTPException(status_code=400, detail="Reply cannot be empty.")

    items = load_feedback()
    for entry in items:
        if entry["id"] == item_id:
            entry["replies"].append({
                "author": "Creator",
                "text": reply_text[:600],
                "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            })
            save_feedback(items)
            return entry

    raise HTTPException(status_code=404, detail="Feedback item not found.")


def public_base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc or "").split(",")[0].strip()
    if not proto:
        if host.endswith(".up.railway.app"):
            proto = "https"
        else:
            proto = request.url.scheme or "http"
    return f"{proto}://{host}".rstrip("/")


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt(request: Request):
    base_url = public_base_url(request)
    return f"User-agent: *\nAllow: /\n\nSitemap: {base_url}/sitemap.xml\n"


@app.get("/sitemap.xml")
async def sitemap_xml(request: Request):
    base_url = public_base_url(request)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "  <url>\n"
        f"    <loc>{base_url}/</loc>\n"
        "    <changefreq>daily</changefreq>\n"
        "    <priority>1.0</priority>\n"
        "  </url>\n"
        "  <url>\n"
        f"    <loc>{base_url}/feedback</loc>\n"
        "    <changefreq>daily</changefreq>\n"
        "    <priority>0.7</priority>\n"
        "  </url>\n"
        "</urlset>"
    )
    return Response(content=xml, media_type="application/xml")


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    client_id = str(uuid.uuid4())
    clients[client_id] = {"id": client_id, "ws": ws, "gender": None, "partner_id": None}

    try:
        while True:
            data = await ws.receive_json()
            msg_type = data.get("type")

            if msg_type == "find_match":
                gender = data.get("gender")
                if gender not in ("male", "female"):
                    await ws.send_json({"type": "error", "message": "Pick Male or Female first."})
                    continue
                await unpair(client_id, requeue_self=False)
                clients[client_id]["gender"] = gender
                await try_match(client_id)

            elif msg_type == "next":
                await unpair(client_id, requeue_self=True)

            elif msg_type == "stop":
                await unpair(client_id, requeue_self=False)
                await ws.send_json({"type": "stopped"})

            elif msg_type == "chat":
                text = str(data.get("text", "")).strip()
                partner_id = clients[client_id].get("partner_id")
                if text and partner_id and partner_id in clients:
                    await clients[partner_id]["ws"].send_json({
                        "type": "chat",
                        "text": text[:400],
                    })

            elif msg_type in ("offer", "answer", "ice"):
                partner_id = clients[client_id].get("partner_id")
                if partner_id and partner_id in clients:
                    await clients[partner_id]["ws"].send_json({
                        "type": msg_type,
                        "payload": data.get("payload"),
                    })

    except WebSocketDisconnect:
        await unpair(client_id, requeue_self=False)
        clients.pop(client_id, None)
    except Exception:
        await unpair(client_id, requeue_self=False)
        clients.pop(client_id, None)
