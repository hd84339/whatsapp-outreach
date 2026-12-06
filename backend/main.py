from datetime import datetime
import json
import os
import urllib.request

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
import google.generativeai as genai
from pydantic import BaseModel
from sqlalchemy import Column, Integer, String, create_engine, text
from sqlalchemy.orm import declarative_base, sessionmaker

GEMINI_MODEL = "gemini-3.8-flash"
BOT_SERVER_URL = "http://localhost:3001"
DEFAULT_AI_SYSTEM_PROMPT = (
    "You are an intelligent, polite, and helpful WhatsApp AI assistant replying automatically on behalf of the account owner. "
    "Write natural, concise WhatsApp-style replies that directly address the sender's message using the conversation context. "
    "Match the sender's language and tone. Never invent facts, prices, or firm commitments you don't know; if specific owner input is needed, politely let them know the owner will follow up."
)

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# -------------------------
# Database
# -------------------------

DATABASE_URL = "sqlite:///./contacts.db"

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False}
)

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine
)

Base = declarative_base()


# -------------------------
# Contact Model
# -------------------------


class Contact(Base):
    __tablename__ = "contacts"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=True)
    phone = Column(String, unique=True, index=True)

class Message(Base):
    __tablename__ = "messages"

    id = Column(Integer, primary_key=True, index=True)
    sender_name = Column(String, default="Unknown")
    sender_phone = Column(String)
    text = Column(String)
    timestamp = Column(String)
    direction = Column(String, default="incoming")
    is_ai_reply = Column(Integer, default=0)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key = Column(String, primary_key=True, index=True)
    value = Column(String)


Base.metadata.create_all(bind=engine)


def ensure_schema():
    """Add new columns to existing SQLite tables if migrating from an older schema."""
    with engine.begin() as conn:
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(messages)")).fetchall()}
        if "direction" not in cols:
            conn.execute(text("ALTER TABLE messages ADD COLUMN direction TEXT DEFAULT 'incoming'"))
        if "is_ai_reply" not in cols:
            conn.execute(text("ALTER TABLE messages ADD COLUMN is_ai_reply INTEGER DEFAULT 0"))


ensure_schema()


def get_setting(db, key: str, default: str = "") -> str:
    row = db.query(AppSetting).filter(AppSetting.key == key).first()
    return row.value if row and row.value is not None else default


def set_setting(db, key: str, value: str):
    row = db.query(AppSetting).filter(AppSetting.key == key).first()
    if row:
        row.value = value
    else:
        db.add(AppSetting(key=key, value=value))
    db.commit()


def send_via_bot(message: str, phone: str | None = None, chat_id: str | None = None) -> None:
    """Send a WhatsApp message through the local Node.js bot server."""
    payload = {"message": message}
    if chat_id:
        payload["chatId"] = chat_id
    if phone:
        payload["number"] = phone

    req = urllib.request.Request(
        f"{BOT_SERVER_URL}/send",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15):
        return


# -------------------------
# Request Schema
# -------------------------

class ContactItem(BaseModel):
    name: str | None = None
    phone: str

class ContactRequest(BaseModel):
    contacts: list[ContactItem]

class BulkSendRequest(BaseModel):
    prompt: str
    numbers: list[str]

class IncomingMessage(BaseModel):
    sender_name: str
    sender_phone: str
    text: str
    chat_id: str | None = None
    is_group: bool = False

class AiModeUpdateRequest(BaseModel):
    enabled: bool | None = None
    system_prompt: str | None = None


# -------------------------
# Routes
# -------------------------

@app.get("/")
def home():
    return {
        "message": "WhatsApp Outreach API is running"
    }


@app.post("/contacts")
def create_contacts(data: ContactRequest):

    db = SessionLocal()

    added = []
    skipped = []
    seen = set()

    for item in data.contacts:
        if item.phone in seen:
            skipped.append(item.phone)
            continue

        existing = (
            db.query(Contact)
            .filter(Contact.phone == item.phone)
            .first()
        )

        if existing:
            skipped.append(item.phone)
            seen.add(item.phone)
        else:
            contact = Contact(name=item.name, phone=item.phone)
            db.add(contact)
            added.append(item.phone)
            seen.add(item.phone)

    db.commit()
    db.close()

    return {
        "message": "Contacts processed",
        "added": added,
        "skipped": skipped
    }


@app.get("/contacts")
def get_contacts():

    db = SessionLocal()

    contacts = db.query(Contact).all()

    db.close()

    return [
        {
            "id": contact.id,
            "name": contact.name,
            "phone": contact.phone
        }
        for contact in contacts
    ]


def generate_and_send_ai_reply(
    sender_name: str,
    sender_phone: str,
    incoming_text: str,
    chat_id: str | None = None,
):
    """Generate a contextual Gemini reply for an incoming WhatsApp message and send it automatically."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("AI Auto-Reply skipped: GEMINI_API_KEY is not configured.")
        return

    db = SessionLocal()
    try:
        if get_setting(db, "ai_mode_enabled", "false") != "true":
            return

        system_prompt = get_setting(db, "ai_system_prompt", DEFAULT_AI_SYSTEM_PROMPT)

        contact = db.query(Contact).filter(Contact.phone == sender_phone).first()
        display_name = (
            contact.name
            if (contact and contact.name and contact.name != "Unknown")
            else sender_name
        )

        # Fetch recent conversation turns with this contact for contextual continuity.
        recent_msgs = (
            db.query(Message)
            .filter(Message.sender_phone == sender_phone)
            .order_by(Message.id.desc())
            .limit(10)
            .all()
        )
        history_lines = []
        for m in reversed(recent_msgs):
            speaker = "You (AI)" if m.direction == "outgoing" else (display_name or sender_phone)
            history_lines.append(f"{speaker}: {m.text}")

        conversation_block = "\n".join(history_lines) if history_lines else f"{display_name}: {incoming_text}"
        prompt = (
            f"Contact Name: {display_name}\n"
            f"Contact Phone: {sender_phone}\n\n"
            f"Recent conversation:\n{conversation_block}\n\n"
            "Write only the exact reply message to send back on WhatsApp (no meta commentary or quotes)."
        )

        genai.configure(api_key=api_key)
        reply_model = genai.GenerativeModel(
            model_name=GEMINI_MODEL,
            system_instruction=system_prompt,
        )
        response = reply_model.generate_content(prompt)
        reply_text = (response.text or "").strip()
        if not reply_text:
            return

        send_via_bot(reply_text, phone=sender_phone, chat_id=chat_id)

        ai_msg = Message(
            sender_name=display_name,
            sender_phone=sender_phone,
            text=reply_text,
            timestamp=datetime.now().strftime("%I:%M %p"),
            direction="outgoing",
            is_ai_reply=1,
        )
        db.add(ai_msg)
        db.commit()
    except Exception as exc:
        print(f"AI Auto-Reply error for {sender_phone}: {exc}")
    finally:
        db.close()


@app.get("/ai-mode")
def get_ai_mode():
    db = SessionLocal()
    enabled = get_setting(db, "ai_mode_enabled", "false") == "true"
    system_prompt = get_setting(db, "ai_system_prompt", DEFAULT_AI_SYSTEM_PROMPT)
    db.close()
    return {
        "enabled": enabled,
        "system_prompt": system_prompt,
        "gemini_configured": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
    }


@app.post("/ai-mode")
def update_ai_mode(data: AiModeUpdateRequest):
    db = SessionLocal()
    if data.enabled is not None:
        set_setting(db, "ai_mode_enabled", "true" if data.enabled else "false")
    if data.system_prompt is not None:
        cleaned_prompt = data.system_prompt.strip() or DEFAULT_AI_SYSTEM_PROMPT
        set_setting(db, "ai_system_prompt", cleaned_prompt)

    enabled = get_setting(db, "ai_mode_enabled", "false") == "true"
    system_prompt = get_setting(db, "ai_system_prompt", DEFAULT_AI_SYSTEM_PROMPT)
    db.close()
    return {
        "enabled": enabled,
        "system_prompt": system_prompt,
        "gemini_configured": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
    }


@app.post("/incoming-message")
def save_incoming_message(msg: IncomingMessage, background_tasks: BackgroundTasks):
    db = SessionLocal()
    new_msg = Message(
        sender_name=msg.sender_name,
        sender_phone=msg.sender_phone,
        text=msg.text,
        timestamp=datetime.now().strftime("%I:%M %p"),
        direction="incoming",
        is_ai_reply=0,
    )
    db.add(new_msg)
    db.commit()

    should_auto_reply = (
        get_setting(db, "ai_mode_enabled", "false") == "true"
        and not msg.is_group
        and bool(msg.text and msg.text.strip())
    )
    db.close()

    if should_auto_reply:
        background_tasks.add_task(
            generate_and_send_ai_reply,
            msg.sender_name,
            msg.sender_phone,
            msg.text,
            msg.chat_id,
        )

    return {"status": "ok", "auto_reply_queued": should_auto_reply}

@app.get("/messages")
def get_messages():
    db = SessionLocal()
    msgs = db.query(Message).order_by(Message.id.desc()).all()
    db.close()
    return msgs

@app.get("/export-vcard")
def export_vcard():
    db = SessionLocal()
    contacts = db.query(Contact).all()
    db.close()

    vcard_lines = []
    for c in contacts:
        contact_name = c.name if c.name else f"WA Contact {c.phone}"
        vcard_lines.append("BEGIN:VCARD")
        vcard_lines.append("VERSION:3.0")
        vcard_lines.append(f"FN:{contact_name}")
        vcard_lines.append(f"TEL;TYPE=CELL:{c.phone}")
        vcard_lines.append("END:VCARD")
    
    vcard_content = "\n".join(vcard_lines)
    
    return Response(
        content=vcard_content,
        media_type="text/vcard",
        headers={"Content-Disposition": "attachment; filename=whatsapp_contacts.vcf"}
    )

@app.post("/send-bulk")
def send_bulk(data: BulkSendRequest):
    db = SessionLocal()
    
    results = []
    
    for phone in data.numbers:
        # Try to find their name in our database
        contact = db.query(Contact).filter(Contact.phone == phone).first()
        name = contact.name if (contact and contact.name and contact.name != "Unknown") else "there"
        
        # This is where we will plug in the actual LLM API later.
        message = f"Hey {name}!\n\n{data.prompt}"
        
        try:
            send_via_bot(message, phone=phone)
            results.append({"phone": phone, "status": "sent"})
        except Exception as e:
            results.append({"phone": phone, "status": "error", "error": str(e)})

    db.close()
    return {"results": results}

# -------------------------
# AI Agent (Gemini)
# -------------------------

load_dotenv()
if "GEMINI_API_KEY" in os.environ:
    genai.configure(api_key=os.environ["GEMINI_API_KEY"])

def add_contact(name: str, phone: str) -> str:
    """Adds a new contact to the database. Use this when the user asks to save or add someone."""
    db = SessionLocal()
    existing = db.query(Contact).filter(Contact.phone == phone).first()
    if existing:
        db.close()
        return "Contact already exists."
    contact = Contact(name=name, phone=phone)
    db.add(contact)
    db.commit()
    db.close()
    return f"Successfully added {name} with phone {phone}."

def delete_contact(phone: str) -> str:
    """Deletes a contact from the database by phone number. Use this when the user asks to delete someone."""
    db = SessionLocal()
    contact = db.query(Contact).filter(Contact.phone == phone).first()
    if contact:
        db.delete(contact)
        db.commit()
        db.close()
        return f"Successfully deleted contact {phone}."
    db.close()
    return "Contact not found in the database."

def send_whatsapp_message(phone: str, message: str) -> str:
    """Sends a WhatsApp message to a specific phone number. Use this when the user asks to message someone."""
    try:
        send_via_bot(message, phone=phone)
        return "Message sent successfully via WhatsApp."
    except Exception as e:
        return f"Failed to send message: {e}"

def get_all_contacts() -> str:
    """Retrieves a list of all contacts in the database. Use this to find contacts, count them, or search for a specific person's name or number."""
    db = SessionLocal()
    contacts = db.query(Contact).all()
    db.close()
    if not contacts:
        return "The contact list is empty."
    result = []
    for c in contacts:
        result.append(f"Name: {c.name}, Phone: {c.phone}")
    return "Here are all the contacts:\n" + "\n".join(result)

agent_chat = None
if "GEMINI_API_KEY" in os.environ:
    # We use enable_automatic_function_calling=True so Gemini executes the python functions for us automatically!
    agent_model = genai.GenerativeModel(
        model_name='gemini-3.8-flash', 
        tools=[add_contact, delete_contact, send_whatsapp_message, get_all_contacts]
    )
    agent_chat = agent_model.start_chat(enable_automatic_function_calling=True)

class ChatRequest(BaseModel):
    message: str

@app.post("/chat")
def chat_with_agent(data: ChatRequest):
    if not agent_chat:
        return {"reply": "Gemini API is not configured or missing from .env"}
    
    try:
        # Gemini will decide internally whether it needs to call a tool, call it, and return the final text to us.
        response = agent_chat.send_message(data.message)
        return {"reply": response.text}
    except Exception as e:
        return {"reply": f"Error communicating with Gemini: {e}"}

