"""
FastAPI HTTP bridge for Telegram functionality.
Exposes the existing Telethon client via REST API for the TypeScript agent.

УСТАРЕЛО: основной интерфейс теперь `uvicorn app.main:app --reload` (порт 8000),
он умеет всё то же самое под префиксом /api плюс веб-интерфейс и LLM.
Этот модуль оставлен для совместимости с внешними интеграциями на порту 8765.
"""

import os
import sys
import json
import asyncio
from datetime import datetime, timezone
from typing import List, Dict, Optional, Set, Union, Any
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from telethon import TelegramClient, functions, utils
from telethon.sessions import StringSession
from telethon.tl.types import User, Chat, Channel

# Консоль Windows (cp1251) иначе падает на эмодзи в print().
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

load_dotenv()

_RAW_API_ID = (os.getenv("TELEGRAM_API_ID") or "").strip()
if not _RAW_API_ID.isdigit() or not os.getenv("TELEGRAM_API_HASH"):
    # Раньше здесь был int(None) -> TypeError при импорте, без понятного сообщения.
    raise SystemExit("Заполните TELEGRAM_API_ID и TELEGRAM_API_HASH в .env")

TELEGRAM_API_ID = int(_RAW_API_ID)
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH")
TELEGRAM_SESSION_NAME = os.getenv("TELEGRAM_SESSION_NAME") or "telegram_session"
SESSION_STRING = (os.getenv("TELEGRAM_SESSION_STRING") or "").strip()
# В .env.example лежит заглушка — настоящая строка сессии заметно длиннее.
if len(SESSION_STRING) < 100:
    SESSION_STRING = ""

# Global client instance
client: TelegramClient = None

# Global storage for watched chats: chat_id -> набор очередей (по одной на подписчика).
watched_chats: Dict[str, Set[asyncio.Queue]] = {}


def chat_key(entity_or_id) -> str:
    """Канонический id чата — тот же, что отдаёт event.chat_id (у групп с -100…)."""
    return str(utils.get_peer_id(entity_or_id))


def json_serializer(obj):
    """Helper function to convert non-serializable objects for JSON serialization."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    raise TypeError(f"Object of type {type(obj)} is not JSON serializable")


def format_entity(entity) -> Dict[str, Any]:
    """Format entity information consistently."""
    result = {"id": entity.id}
    if isinstance(entity, User):
        result["type"] = "user"
        result["first_name"] = getattr(entity, "first_name", None)
        result["last_name"] = getattr(entity, "last_name", None)
        result["username"] = getattr(entity, "username", None)
        result["phone"] = getattr(entity, "phone", None)
    elif isinstance(entity, Chat):
        result["type"] = "chat"
        result["title"] = getattr(entity, "title", None)
    elif isinstance(entity, Channel):
        result["type"] = "channel"
        result["title"] = getattr(entity, "title", None)
        result["username"] = getattr(entity, "username", None)
    return result


def format_message(message, sender=None) -> Dict[str, Any]:
    """Format message information consistently."""
    result = {
        "id": message.id,
        "date": message.date.isoformat() if message.date else None,
        "text": message.message,
        "out": message.out,  # True if sent by us
    }
    
    # Sender info - try multiple ways to get sender name
    sender_name = "Unknown"
    sender_id = None
    
    # Try to get sender from message (или переданного явно — у message.sender нет сеттера)
    sender = sender or getattr(message, 'sender', None)
    if sender:
        sender_id = getattr(sender, 'id', None)
        
        if hasattr(sender, 'first_name'):
            first = getattr(sender, 'first_name', '') or ''
            last = getattr(sender, 'last_name', '') or ''
            sender_name = f"{first} {last}".strip()
        elif hasattr(sender, 'title'):
            sender_name = sender.title
        elif hasattr(sender, 'username'):
            sender_name = f"@{sender.username}"
    
    # Try sender_id attribute if sender object not available
    if sender_name == "Unknown" and hasattr(message, 'from_id'):
        from_id = message.from_id
        if hasattr(from_id, 'user_id'):
            sender_id = from_id.user_id
    
    # Fallback to peer_id if still unknown
    if sender_name == "Unknown" and hasattr(message, 'peer_id'):
        peer_id = message.peer_id
        if hasattr(peer_id, 'user_id'):
            sender_id = peer_id.user_id
            sender_name = f"User {sender_id}"
        elif hasattr(peer_id, 'channel_id'):
            sender_name = f"Channel {peer_id.channel_id}"
    
    result["sender_name"] = sender_name if sender_name else "Unknown"
    result["sender_id"] = sender_id
    
    # Reply info
    if message.reply_to and message.reply_to.reply_to_msg_id:
        result["reply_to_msg_id"] = message.reply_to.reply_to_msg_id
    
    # Media info
    if message.media:
        result["has_media"] = True
        result["media_type"] = type(message.media).__name__
    else:
        result["has_media"] = False
    
    return result


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage Telegram client lifecycle."""
    global client
    
    if SESSION_STRING:
        client = TelegramClient(StringSession(SESSION_STRING), TELEGRAM_API_ID, TELEGRAM_API_HASH)
    else:
        client = TelegramClient(TELEGRAM_SESSION_NAME, TELEGRAM_API_ID, TELEGRAM_API_HASH)
    
    await client.start()
    
    # Register event handler for new messages
    from telethon import events
    
    @client.on(events.NewMessage())
    async def handle_new_message(event):
        """Handle new messages for watched chats."""
        # Skip our own messages
        if event.out:
            print(f"⏭️  Skipping outgoing message")
            return
        
        # Get chat ID (event.chat_id уже в каноническом виде, с -100… у групп)
        chat_id = str(event.chat_id)

        # Check if this chat is being watched
        queues = watched_chats.get(chat_id)
        if not queues:
            return

        # Get sender info (event might not have it populated)
        sender = None
        try:
            sender = await event.get_sender()
        except Exception as e:
            print(f"   Warning: Could not get sender: {e}")

        message_data = format_message(event.message, sender=sender)
        print(f"📬 {chat_id} / {message_data.get('sender_name')}: {(message_data.get('text') or '')[:50]}")

        # Add message to every subscriber queue
        for queue in list(queues):
            try:
                queue.put_nowait(message_data)
            except asyncio.QueueFull:
                print(f"   ✗ Queue overflow for chat {chat_id}, message dropped")
    
    print("✅ Telegram client connected")
    
    yield
    
    await client.disconnect()
    print("👋 Telegram client disconnected")


app = FastAPI(
    title="Telegram API Bridge",
    description="HTTP API for Telegram operations",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    # allow_credentials=True вместе с "*" запрещено спецификацией CORS: браузер
    # отбрасывал такие ответы. Куки здесь не используются.
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Request/Response Models
class SendMessageRequest(BaseModel):
    message: str
    reply_to: Optional[int] = None


class ScheduleMessageRequest(BaseModel):
    message: str
    minutes_from_now: int


class SendFileRequest(BaseModel):
    caption: Optional[str] = None


# Endpoints

@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "ok", "connected": client.is_connected() if client else False}


@app.get("/me")
async def get_me():
    """Get current user info."""
    try:
        me = await client.get_me()
        return format_entity(me)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/chats")
async def get_chats(
    limit: int = Query(default=50, le=200),
    chat_type: Optional[str] = Query(default=None, description="Filter by type: user, chat, channel")
):
    """Get list of chats/dialogs."""
    try:
        dialogs = await client.get_dialogs(limit=limit)
        chats = []
        
        for dialog in dialogs:
            entity = dialog.entity
            chat_info = format_entity(entity)
            chat_info["unread_count"] = dialog.unread_count
            chat_info["last_message"] = dialog.message.message[:100] if dialog.message and dialog.message.message else None
            
            # Filter by type if specified
            if chat_type:
                if chat_type == "user" and isinstance(entity, User):
                    chats.append(chat_info)
                elif chat_type == "chat" and isinstance(entity, Chat):
                    chats.append(chat_info)
                elif chat_type == "channel" and isinstance(entity, Channel):
                    chats.append(chat_info)
            else:
                chats.append(chat_info)
        
        return {"chats": chats, "count": len(chats)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/chats/{chat_id}")
async def get_chat(chat_id: Union[int, str]):
    """Get detailed info about a specific chat."""
    try:
        # Handle string chat_id (username)
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        return format_entity(entity)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/chats/{chat_id}/messages")
async def get_messages(
    chat_id: Union[int, str],
    limit: int = Query(default=20, le=100),
    offset_id: Optional[int] = Query(default=None, description="Get messages before this ID")
):
    """Get messages from a chat."""
    try:
        # Handle string chat_id (username)
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        kwargs = {"limit": limit}
        if offset_id:
            kwargs["offset_id"] = offset_id
        
        messages = await client.get_messages(entity, **kwargs)
        
        return {
            "messages": [format_message(msg) for msg in messages],
            "count": len(messages)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/chats/{chat_id}/messages")
async def send_message(chat_id: Union[int, str], request: SendMessageRequest):
    """Send a message to a chat."""
    try:
        # Handle string chat_id (username)
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        kwargs = {}
        if request.reply_to:
            kwargs["reply_to"] = request.reply_to
        
        result = await client.send_message(entity, request.message, **kwargs)
        
        return {
            "success": True,
            "message_id": result.id,
            "date": result.date.isoformat() if result.date else None
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/chats/{chat_id}/schedule")
async def schedule_message(chat_id: Union[int, str], request: ScheduleMessageRequest):
    """Schedule a message to be sent at a future time."""
    from datetime import timedelta

    try:
        if request.minutes_from_now < 1:
            raise HTTPException(status_code=400, detail="minutes_from_now must be at least 1")
        if request.minutes_from_now > 525600:
            raise HTTPException(status_code=400, detail="minutes_from_now cannot exceed 525600 (1 year)")

        # Handle string chat_id (username)
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))

        # Telethon ждёт время в UTC; datetime.now() без tzinfo давал сдвиг на часовой пояс.
        schedule_time = datetime.now(timezone.utc) + timedelta(minutes=request.minutes_from_now)
        result = await client.send_message(entity, request.message, schedule=schedule_time)

        return {
            "success": True,
            "message_id": result.id,
            "scheduled_for": schedule_time.isoformat()
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/chats/{chat_id}/files")
async def send_file(
    chat_id: Union[int, str],
    file: UploadFile = File(...),
    caption: Optional[str] = Form(default=None),
    voice_note: bool = Form(default=False)
):
    """Send a file (photo, document, or voice note) to a chat."""
    try:
        # Handle string chat_id (username)
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        # Read file content
        content = await file.read()
        
        # Save temporarily
        import tempfile
        with tempfile.NamedTemporaryFile(delete=False, suffix=f"_{file.filename}") as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        
        try:
            result = await client.send_file(
                entity,
                tmp_path,
                caption=caption,
                voice_note=voice_note
            )
            
            return {
                "success": True,
                "message_id": result.id,
                "date": result.date.isoformat() if result.date else None
            }
        finally:
            # Clean up temp file
            import os
            os.unlink(tmp_path)
            
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/contacts")
async def get_contacts():
    """Get all contacts."""
    try:
        result = await client(functions.contacts.GetContactsRequest(hash=0))
        contacts = []
        
        for user in result.users:
            contacts.append({
                "id": user.id,
                "first_name": getattr(user, "first_name", None),
                "last_name": getattr(user, "last_name", None),
                "username": getattr(user, "username", None),
                "phone": getattr(user, "phone", None),
            })
        
        return {"contacts": contacts, "count": len(contacts)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/contacts/search")
async def search_contacts(query: str = Query(..., min_length=1)):
    """Search contacts by name, username, or phone."""
    try:
        result = await client(functions.contacts.SearchRequest(q=query, limit=20))
        contacts = []
        
        for user in result.users:
            if isinstance(user, User):
                contacts.append({
                    "id": user.id,
                    "first_name": getattr(user, "first_name", None),
                    "last_name": getattr(user, "last_name", None),
                    "username": getattr(user, "username", None),
                    "phone": getattr(user, "phone", None),
                })
        
        return {"contacts": contacts, "count": len(contacts)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============= NEW ENDPOINTS =============

class ReactionRequest(BaseModel):
    emoji: str
    big: bool = False


class EditMessageRequest(BaseModel):
    new_text: str


@app.get("/chats/{chat_id}/history")
async def get_history(chat_id: Union[int, str], limit: int = Query(default=100, le=500)):
    """Get full chat history."""
    try:
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        messages = await client.get_messages(entity, limit=limit)
        return {
            "messages": [format_message(msg) for msg in messages],
            "count": len(messages)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/chats/{chat_id}/messages/{message_id}/reaction")
async def send_reaction(chat_id: Union[int, str], message_id: int, request: ReactionRequest):
    """Send a reaction to a message."""
    try:
        from telethon.tl.types import ReactionEmoji
        
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        await client(functions.messages.SendReactionRequest(
            peer=entity,
            msg_id=message_id,
            big=request.big,
            reaction=[ReactionEmoji(emoticon=request.emoji)]
        ))
        
        return {"success": True, "emoji": request.emoji}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/chats/{chat_id}/messages/{message_id}/reply")
async def reply_to_message(chat_id: Union[int, str], message_id: int, request: SendMessageRequest):
    """Reply to a specific message."""
    try:
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        result = await client.send_message(entity, request.message, reply_to=message_id)
        
        return {
            "success": True,
            "message_id": result.id,
            "date": result.date.isoformat() if result.date else None
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/chats/{chat_id}/messages/{message_id}")
async def edit_message(chat_id: Union[int, str], message_id: int, request: EditMessageRequest):
    """Edit a message."""
    try:
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        result = await client.edit_message(entity, message_id, request.new_text)
        
        return {"success": True, "message_id": result.id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/chats/{chat_id}/messages/{message_id}")
async def delete_message(chat_id: Union[int, str], message_id: int):
    """Delete a message."""
    try:
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        await client.delete_messages(entity, [message_id])
        
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/chats/{chat_id}/messages/{message_id}/forward")
async def forward_message(chat_id: Union[int, str], message_id: int, to_chat_id: Union[int, str] = Query(...)):
    """Forward a message to another chat."""
    try:
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            from_entity = await client.get_entity(chat_id)
        else:
            from_entity = await client.get_entity(int(chat_id))
        
        if isinstance(to_chat_id, str) and not to_chat_id.lstrip('-').isdigit():
            to_entity = await client.get_entity(to_chat_id)
        else:
            to_entity = await client.get_entity(int(to_chat_id))
        
        result = await client.forward_messages(to_entity, message_id, from_entity)

        # forward_messages возвращает список сообщений — раньше здесь всегда был None.
        messages = result if isinstance(result, list) else [result]
        ids = [m.id for m in messages if m is not None]
        return {"success": True, "message_id": ids[0] if ids else None, "message_ids": ids}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/chats/{chat_id}/read")
async def mark_as_read(chat_id: Union[int, str]):
    """Mark all messages in chat as read."""
    try:
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        await client.send_read_acknowledge(entity)
        
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/chats/{chat_id}/messages/{message_id}/pin")
async def pin_message(chat_id: Union[int, str], message_id: int):
    """Pin a message."""
    try:
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        await client.pin_message(entity, message_id)
        
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/chats/{chat_id}/search")
async def search_messages(chat_id: Union[int, str], query: str = Query(...), limit: int = Query(default=20, le=100)):
    """Search messages in a chat."""
    try:
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        messages = await client.get_messages(entity, limit=limit, search=query)
        
        return {
            "messages": [format_message(msg) for msg in messages],
            "count": len(messages)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/users/{user_id}/status")
async def get_user_status(user_id: Union[int, str]):
    """Get user online status."""
    try:
        if isinstance(user_id, str) and not user_id.lstrip('-').isdigit():
            entity = await client.get_entity(user_id)
        else:
            entity = await client.get_entity(int(user_id))
        
        status = getattr(entity, "status", None)
        status_str = type(status).__name__ if status else "Unknown"
        
        # Parse status type
        if "Online" in status_str:
            result = "online"
        elif "Recently" in status_str:
            result = "recently"
        elif "LastWeek" in status_str:
            result = "last_week"
        elif "LastMonth" in status_str:
            result = "last_month"
        elif "Offline" in status_str:
            result = "offline"
        else:
            result = status_str.lower()
        
        return {"user_id": entity.id, "status": result, "raw_status": status_str}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/users/{user_id}/photos")
async def get_user_photos(user_id: Union[int, str], limit: int = Query(default=10, le=50)):
    """Get user profile photos."""
    try:
        if isinstance(user_id, str) and not user_id.lstrip('-').isdigit():
            entity = await client.get_entity(user_id)
        else:
            entity = await client.get_entity(int(user_id))
        
        photos = await client.get_profile_photos(entity, limit=limit)
        
        return {
            "photos": [{"id": p.id, "date": p.date.isoformat() if p.date else None} for p in photos],
            "count": len(photos)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/gifs/search")
async def search_gifs(query: str = Query(...), limit: int = Query(default=10, le=50)):
    """Search for GIFs."""
    try:
        from telethon.tl.types import InputBotInlineMessageID
        
        result = await client.inline_query("@gif", query)
        gifs = []
        
        for i, r in enumerate(result):
            if i >= limit:
                break
            gifs.append({
                "id": i,
                "title": getattr(r, "title", None),
                "description": getattr(r, "description", None),
            })
        
        return {"gifs": gifs, "count": len(gifs)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============= WATCH CHAT ENDPOINTS =============

from fastapi.responses import StreamingResponse
from starlette.requests import Request


@app.get("/chats/{chat_id}/watch")
async def watch_chat(chat_id: Union[int, str], request: Request):
    """Watch a chat for new messages in real-time using Server-Sent Events."""
    try:
        # Resolve entity and get chat ID
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        # Ключ должен совпадать с event.chat_id: у групп это -100…, а не entity.id,
        # из-за чего раньше события групп и каналов не доходили до подписчика.
        chat_id_str = chat_key(entity)

        # Своя очередь на каждого подписчика: раньше очередь была общей,
        # первый отключившийся клиент удалял её у всех остальных.
        queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        watched_chats.setdefault(chat_id_str, set()).add(queue)

        async def event_stream():
            """Stream new messages as Server-Sent Events."""
            try:
                while True:
                    # Check if client disconnected
                    if await request.is_disconnected():
                        break

                    # Wait for new message with timeout
                    try:
                        message = await asyncio.wait_for(queue.get(), timeout=30.0)
                        # Send message as SSE
                        yield f"data: {json.dumps(message, default=json_serializer)}\n\n"
                    except asyncio.TimeoutError:
                        # Send keep-alive ping
                        yield ": keep-alive\n\n"
            finally:
                # Cleanup when client disconnects
                subscribers = watched_chats.get(chat_id_str)
                if subscribers is not None:
                    subscribers.discard(queue)
                    if not subscribers:
                        watched_chats.pop(chat_id_str, None)
                print(f"📴 Stopped watching chat {chat_id_str}")
        
        print(f"👀 Started watching chat {chat_id_str}")
        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            }
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/chats/{chat_id}/unwatch")
async def unwatch_chat(chat_id: Union[int, str]):
    """Stop watching a chat."""
    try:
        # Resolve entity and get chat ID
        if isinstance(chat_id, str) and not chat_id.lstrip('-').isdigit():
            entity = await client.get_entity(chat_id)
        else:
            entity = await client.get_entity(int(chat_id))
        
        chat_id_str = chat_key(entity)

        # Remove from watched chats
        if chat_id_str in watched_chats:
            del watched_chats[chat_id_str]
            return {"success": True, "message": f"Stopped watching chat {chat_id_str}"}
        else:
            return {"success": False, "message": f"Chat {chat_id_str} was not being watched"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    import uvicorn

    # 127.0.0.1, а не 0.0.0.0: API даёт полный доступ к аккаунту Telegram
    # без какой-либо аутентификации, наружу его выставлять нельзя.
    uvicorn.run(app, host=os.getenv("BRIDGE_HOST", "127.0.0.1"), port=int(os.getenv("BRIDGE_PORT", "8765")))
