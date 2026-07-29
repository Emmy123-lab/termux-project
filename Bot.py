import httpx                                                # Hotfix: httpx>=0.28.0 removed 'proxies', which breaks older openai versions.
# This interceptor dynamically strips the obsolete keyword argument.
_orig_init = httpx.Client.__init__
httpx.Client.__init__ = lambda self, *args, **kw: _orig_init(self, *args, **{k: v for k, v in kw.items() if k != 'proxies'})
_orig_async_init = httpx.AsyncClient.__init__
httpx.AsyncClient.__init__ = lambda self, *args, **kw: _orig_async_init(self, *args, **{k: v for k, v in kw.items() if k != 'proxies'})
import os
import json
import difflib
import sqlite3
import subprocess
import shutil
import re
import ast
import hashlib
import base64
import mimetypes
import requests
import html as html_lib
import threading
import queue
import time
import uuid
from datetime import datetime, timedelta
from flask import Flask, request, jsonify, render_template_string
from openai import OpenAI, BadRequestError
from dotenv import load_dotenv

# Load workspace credentials
load_dotenv()
app = Flask(__name__)
PROJECT_ROOT = os.path.abspath(os.getcwd())
# --- Disk logging & Trash Directory Initialization -------------------------
LOG_DIR = os.path.join(PROJECT_ROOT, "agent_logs")
TRASH_DIR = os.path.join(PROJECT_ROOT, ".workspace_trash")

try:
    os.makedirs(LOG_DIR, exist_ok=True)
    os.makedirs(TRASH_DIR, exist_ok=True)
    LOG_FILE = os.path.join(LOG_DIR, f"session_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl")
except Exception:
    LOG_FILE = None

def log_event(event):
    if not LOG_FILE:
        return
    event = dict(event)
    event["ts"] = datetime.now().isoformat()
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")
    except Exception:
        pass  # logging must never break the agent loop


# --- Secure Server-Side State Tracking & Persistent Databases ---------------
PENDING_TASKS_REGISTRY = {}
CURRENT_WORKING_DIRECTORY = PROJECT_ROOT
MEMORY_DB_PATH = os.path.join(PROJECT_ROOT, "agent_memory.db")

def init_memory_db():
    try:
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            # Table for persistent long-term memories/facts
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS long_term_memory (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TEXT
                )
            ''')
            # Table for rolling file backups to allow UNDO actions
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS file_backups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filepath TEXT,
                    content TEXT,
                    timestamp TEXT
                )
            ''')
            # Table for cross-session action logging
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS action_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tool_name TEXT,
                    arguments TEXT,
                    status TEXT,
                    timestamp TEXT
                )
            ''')
            # Table for persisted chat/task history, browsable from the frontend history panel
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS chat_sessions (
                    session_id TEXT PRIMARY KEY,
                    title TEXT,
                    messages_json TEXT,
                    log_html TEXT,
                    status TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
            ''')
            # Table for scheduled notifications -- fired natively via
            # termux-notification by a background thread in this same process,
            # NOT dependent on any browser tab staying open (unlike the earlier
            # browser-notification reminder feature, which was removed).
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS scheduled_notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT,
                    content TEXT,
                    due_at TEXT,
                    fired INTEGER DEFAULT 0,
                    created_at TEXT
                )
            ''')
            # Table for watch/monitor-mode watchers -- checked periodically by a
            # background thread; only notifies when something actually changes,
            # rather than firing on a fixed schedule regardless of content.
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS watchers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    watch_type TEXT,
                    target TEXT,
                    pattern TEXT,
                    check_interval_seconds INTEGER,
                    last_state TEXT,
                    last_checked_at TEXT,
                    notify_title TEXT,
                    active INTEGER DEFAULT 1,
                    created_at TEXT
                )
            ''')
            # Table for multi-step task plans -- gives the model a structured,
            # user-visible checklist for complex tasks instead of working ad-hoc.
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT,
                    steps_json TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
            ''')
            conn.commit()
    except Exception as e:
        print(f"[warning] Database infrastructure initialization failure: {e}")

# Instantiation database structures
init_memory_db()


def get_recent_action_context():
    try:
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT tool_name, arguments, timestamp FROM action_history ORDER BY id DESC LIMIT 5")
            rows = cursor.fetchall()
            if not rows:
                return "No previous actions logged in recent history."

            summary = []
            for r in reversed(rows):
                # Cap the raw arguments string -- a single write_file call with a
                # large 'content' argument could otherwise dwarf everything else
                # in the system prompt on its own.
                args_str = r[1] or ""
                if len(args_str) > 200:
                    args_str = args_str[:200] + "...(truncated)"
                summary.append(f"[{r[2]}] Ran tool '{r[0]}' with parameters: {args_str}")
            return "\n".join(summary)
    except Exception:
        return "History tracking storage records currently unreachable."


# Every provider call gets this timeout (seconds). 8 seconds is generous for a free-tier
# chat completion to either respond or clearly fail, but short enough that a stuck or
# rate-limited provider can't stack multi-minute delays across the fallback chain.
#
# IMPORTANT: this alone is not enough. The OpenAI SDK retries a failed/timed-out request
# up to 2 extra times internally (with backoff) BEFORE it ever raises an exception -- so
# without max_retries=0, a per-call "timeout=8" can silently balloon to ~3x that (plus
# backoff sleeps) for a single provider, and that's what was actually happening: Auto mode
# was stuck at 94.9s on turn 1 because Groq and/or Cerebras were each burning ~30-40s of
# internal retries before the code ever moved on to try the next provider. Every client
# below is built with max_retries=0 and a connect/read timeout split so a bad connection
# fails in ~5s (not waiting the full read window) instead of retrying quietly.
PROVIDER_REQUEST_TIMEOUT = 10
_CLIENT_TIMEOUT = httpx.Timeout(connect=5.0, read=PROVIDER_REQUEST_TIMEOUT, write=PROVIDER_REQUEST_TIMEOUT, pool=PROVIDER_REQUEST_TIMEOUT)
_CLIENT_MAX_RETRIES = 0

# --- SambaNova: first-tried provider, optional (falls through to Groq if not
# configured) ----------------------------------------------------------------
SAMBANOVA_API_KEY = os.getenv("SAMBANOVA_API_KEY")
SAMBANOVA_PRIMARY_MODEL = "Meta-Llama-3.3-70B-Instruct"

sambanova_client = None
if SAMBANOVA_API_KEY:
    sambanova_client = OpenAI(
        base_url="https://api.sambanova.ai/v1",
        api_key=SAMBANOVA_API_KEY,
        timeout=_CLIENT_TIMEOUT,
        max_retries=_CLIENT_MAX_RETRIES,
    )
else:
    print(
        "[warning] SAMBANOVA_API_KEY not set -- running with no SambaNova tier."
    )

# --- Groq: primary provider ---------------------------------------------
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
if not GROQ_API_KEY:
    raise ValueError("Missing 'GROQ_API_KEY' in environment variables or .env file.")

groq_client = OpenAI(
    base_url="https://api.groq.com/openai/v1",
    api_key=GROQ_API_KEY,
    timeout=_CLIENT_TIMEOUT,
    max_retries=_CLIENT_MAX_RETRIES,
)

GROQ_PRIMARY_MODEL = "llama-3.3-70b-versatile"
GROQ_CODE_FALLBACK_MODEL = "openai/gpt-oss-120b"
GROQ_SECONDARY_FALLBACK_MODEL = "llama-3.1-8b-instant"

# Ordered chain of Groq models to try, all on the same account/API key. Groq
# tracks token quotas PER MODEL, so a 429 on one doesn't mean the others are
# exhausted -- worth trying each in turn before giving up on Groq entirely.
GROQ_MODEL_CHAIN = [GROQ_PRIMARY_MODEL, GROQ_CODE_FALLBACK_MODEL, GROQ_SECONDARY_FALLBACK_MODEL]
GROQ_MODEL_PROVIDER_LABELS = ["groq_primary", "groq_fallback", "groq_secondary"]

# --- Cerebras: second, independent free provider -------------------------
CEREBRAS_API_KEY = os.getenv("CEREBRAS_API_KEY")
CEREBRAS_FALLBACK_MODEL = "gemma-4-31b"
CEREBRAS_SECONDARY_MODEL = "gpt-oss-120b"
CEREBRAS_TERTIARY_MODEL = "zai-glm-4.7"

# Ordered chain of Cerebras models to try, same account/API key, same pattern as
# the Groq chain above -- if a model is unavailable or rate limited, try the
# next one on the same account before giving up on Cerebras entirely. All three
# model IDs were confirmed directly against this account's own /v1/models
# endpoint response, not just documentation (which was wrong twice before).
CEREBRAS_MODEL_CHAIN = [CEREBRAS_FALLBACK_MODEL, CEREBRAS_SECONDARY_MODEL, CEREBRAS_TERTIARY_MODEL]
CEREBRAS_MODEL_PROVIDER_LABELS = ["cerebras", "cerebras_secondary", "cerebras_tertiary"]

cerebras_client = None
if CEREBRAS_API_KEY:
    cerebras_client = OpenAI(
        base_url="https://api.cerebras.ai/v1",
        api_key=CEREBRAS_API_KEY,
        timeout=_CLIENT_TIMEOUT,
        max_retries=_CLIENT_MAX_RETRIES,
    )
else:
    print(
        "[warning] CEREBRAS_API_KEY not set -- running with no cross-provider fallback."
    )

# --- Mistral AI: third, independent free/developer provider --------------
MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY")
MISTRAL_FALLBACK_MODEL = "codestral-latest"
MISTRAL_VISION_MODEL = "mistral-small-latest"

mistral_client = None
if MISTRAL_API_KEY:
    mistral_client = OpenAI(
        base_url="https://api.mistral.ai/v1",
        api_key=MISTRAL_API_KEY,
        timeout=_CLIENT_TIMEOUT,
        max_retries=_CLIENT_MAX_RETRIES,
    )
else:
    print(
        "[warning] MISTRAL_API_KEY not set -- running with no Mistral AI fallback."
    )

# --- OpenRouter: fourth, free coding/agent-focused provider --------------
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
OPENROUTER_FREE_MODEL = "openrouter/free"

openrouter_client = None
if OPENROUTER_API_KEY:
    openrouter_client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=OPENROUTER_API_KEY,
        timeout=_CLIENT_TIMEOUT,
        max_retries=_CLIENT_MAX_RETRIES,
    )
else:
    print(
        "[warning] OPENROUTER_API_KEY not set -- running with no OpenRouter fallback."
    )

# --- GitHub Models: fifth, permanently-free provider tied to a GitHub account ----
GITHUB_MODELS_TOKEN = os.getenv("GITHUB_MODELS_TOKEN")
GITHUB_MODELS_MODEL = "openai/gpt-4.1-mini"

github_models_client = None
if GITHUB_MODELS_TOKEN:
    github_models_client = OpenAI(
        base_url="https://models.github.ai/inference",
        api_key=GITHUB_MODELS_TOKEN,
        timeout=_CLIENT_TIMEOUT,
        max_retries=_CLIENT_MAX_RETRIES,
    )
else:
    print(
        "[warning] GITHUB_MODELS_TOKEN not set -- running with no GitHub Models fallback."
    )

# --- Google AI Studio: Fourth, multimodal free provider -----------------
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
gemini_client = None

if GEMINI_API_KEY:
    gemini_client = OpenAI(
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        api_key=GEMINI_API_KEY,
        timeout=_CLIENT_TIMEOUT,
        max_retries=_CLIENT_MAX_RETRIES,
    )
else:
    print("[warning] GEMINI_API_KEY not set -- running without Google tier")

GEMINI_PRIMARY_MODEL = "gemini-3.5-flash"


def _is_tool_use_failed(exc):
    body = getattr(exc, "body", None) or {}
    error_info = body.get("error", {}) if isinstance(body, dict) else {}
    return error_info.get("code", "") == "tool_use_failed"


def _is_rate_limited(exc):
    # Groq (and others) return 429s for both per-minute and per-day token quota
    # errors. Groq tracks these limits PER MODEL, not per account/org as a whole --
    # so a 429 on the primary model doesn't mean the fallback model (a different
    # model on the same account) is also exhausted. Worth a second attempt there
    # before giving up on Groq entirely and moving to a different provider.
    status = getattr(exc, "status_code", None)
    if status == 429:
        return True
    body = getattr(exc, "body", None) or {}
    if not isinstance(body, dict):
        return False
    quota_codes = ("rate_limit_exceeded", "token_quota_exceeded", "too_many_tokens_error")
    # Groq nests the error details under an "error" key; Cerebras returns the
    # same fields flat at the top level with no wrapper -- check both shapes.
    nested_error_info = body.get("error", {}) if isinstance(body.get("error"), dict) else {}
    if nested_error_info.get("code", "") in quota_codes:
        return True
    return body.get("code", "") in quota_codes


# Some smaller/free models in the fallback chain (notably the Cerebras and some
# OpenRouter/GitHub Models free tiers) will sometimes ignore the "tools" schema
# entirely and respond in plain text claiming they have no shell/file/tool access,
# even though the tool schema was included in the request. This regex catches that
# pattern so agent_step can force a corrective retry instead of showing the user
# a false "I can't do that" response. Also catches a related but distinct failure
# seen from SambaNova's Llama-3.3 checkpoint: rather than denying tool access
# outright, it sometimes decides a trivial request (like "Hi") REQUIRES a tool,
# can't find a "suitable" one, and refuses -- instead of just answering
# conversationally like the system prompt instructs.
_TOOL_DENIAL_PATTERNS = re.compile(
    r"(i(?:'m| am)? (?:not )?(?:don'?t|do not|unable to) have (?:the )?(?:ability|access|capability)|"
    r"i(?:'m| am) not able to (?:run|execute|access|read|write|list|use|perform|complete|do)|"
    r"i (?:can'?t|cannot|am unable to) (?:run|execute|access|read|write|list|use|perform)|"
    r"i (?:don'?t|do not) have (?:any )?(?:tools|tool access|shell access|file access)|"
    r"no (?:shell|file system|tool) access|"
    r"(?:no|not) (?:a )?suitable (?:function|tool)|"
    r"(?:provided|available) functions? (?:are|is) not suitable|"
    r"as an ai(?: language model)?,? i (?:can'?t|cannot|don'?t))",
    re.IGNORECASE
)


def _looks_like_tool_denial(text):
    if not text:
        return False
    return bool(_TOOL_DENIAL_PATTERNS.search(text))


def run_completion_with_retry(messages_payload, forced=None, on_provider_attempt=None):
    # Detect if an image payload exists in the CURRENT turn's user message only --
    # not the whole conversation history. Scanning every past message meant that
    # once an image was ever mentioned, every later turn (even plain text
    # follow-ups) would keep getting routed through the narrow 2-provider vision
    # chain (Mistral/Gemini only) instead of the full 6-provider fallback chain,
    # for the rest of that chat session.
    has_image = False
    img_pattern = re.compile(r'[\w\-]+\.(?:png|jpg|jpeg|gif|webp)', re.IGNORECASE)

    last_user_content = None
    for msg in reversed(messages_payload):
        if msg.get("role") == "user" and isinstance(msg.get("content"), str):
            last_user_content = msg.get("content")
            break

    if last_user_content:
        found_images = img_pattern.findall(last_user_content)
        for img_name in found_images:
            # Check if file actually exists on host storage
            for base_dir in [CURRENT_WORKING_DIRECTORY, PROJECT_ROOT]:
                if os.path.exists(os.path.join(base_dir, img_name)):
                    has_image = True
                    break
            if has_image:
                break

    def _strip_gemini_extras(payload):
        cleaned = []
        for msg in payload:
            if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("tool_calls"):
                msg = dict(msg)
                msg["tool_calls"] = [
                    {"id": tc.get("id"), "type": tc.get("type"), "function": tc.get("function")}
                    if isinstance(tc, dict) else tc
                    for tc in msg["tool_calls"]
                ]
            cleaned.append(msg)
        return cleaned

    clean_messages_payload = _strip_gemini_extras(messages_payload)

    def _flatten_tool_history_for_gemini(payload):
        # Gemini 3's OpenAI-compat endpoint requires every function-call part in
        # the conversation history to carry a 'thought_signature' -- an opaque
        # token only Gemini itself generates. In this app, an earlier tool call
        # in the SAME conversation could easily have been made by a completely
        # different provider (Groq, Cerebras, etc, via the fallback chain), so
        # no such signature can exist for it -- Gemini then rejects the whole
        # request with a 400 INVALID_ARGUMENT error. This is a known, widely
        # reported gap in Gemini's OpenAI compatibility layer, not something
        # fixable from this side except by never showing Gemini a structured
        # tool call it didn't make itself. So: flatten any prior tool-call turn
        # into plain text before it reaches Gemini. Gemini can still call NEW
        # tools for the current turn -- it just never sees old structured calls
        # that would trigger this validation.
        flattened = []
        for msg in payload:
            if not isinstance(msg, dict):
                flattened.append(msg)
                continue

            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                call_descriptions = []
                for tc in msg["tool_calls"]:
                    fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                    call_descriptions.append(f"{fn.get('name', 'unknown_tool')}({fn.get('arguments', '')})")
                summary_text = (msg.get("content") or "").strip()
                note = f"[Previously called: {', '.join(call_descriptions)}]"
                flattened.append({
                    "role": "assistant",
                    "content": (summary_text + "\n" + note).strip() if summary_text else note
                })
                continue

            if msg.get("role") == "tool":
                flattened.append({
                    "role": "user",
                    "content": f"[Tool result for a previous action: {msg.get('content', '')}]"
                })
                continue

            flattened.append(msg)
        return flattened

    def prepare_mistral_payload(payload):
        new_payload = []
        for msg in payload:
            if msg.get("role") != "user" or not isinstance(msg.get("content"), str):
                new_payload.append(msg)
                continue

            content = msg.get("content")
            found_images = img_pattern.findall(content)
            if not found_images:
                new_payload.append(msg)
                continue

            content_list = [{"type": "text", "text": content}]
            for img_name in found_images:
                try:
                    resolved_path = None
                    for base_dir in [CURRENT_WORKING_DIRECTORY, PROJECT_ROOT]:
                        candidate = os.path.join(base_dir, img_name)
                        if os.path.exists(candidate):
                            resolved_path = candidate
                            break

                    if resolved_path:
                        with open(resolved_path, "rb") as img_file:
                            encoded_string = base64.b64encode(img_file.read()).decode('utf-8')
                        mime_type, _ = mimetypes.guess_type(resolved_path)
                        if not mime_type:
                            mime_type = "image/jpeg"

                        content_list.append({
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{mime_type};base64,{encoded_string}"
                            }
                        })
                except Exception as e:
                    print(f"[warning] Failed to load image {img_name} for vision model: {e}")

            if len(content_list) > 1:
                new_payload.append({
                    "role": "user",
                    "content": content_list
                })
            else:
                new_payload.append(msg)
        return new_payload

    def _notify(provider_label):
        # Always logged server-side so a slow/stuck run is traceable in agent_logs
        # even without the frontend hook attached.
        log_event({"event": "provider_attempt", "provider": provider_label})
        if on_provider_attempt:
            try:
                on_provider_attempt(provider_label)
            except Exception:
                pass

    # If there is an image in the pipeline and the caller didn't explicitly force a
    # provider, route through the vision-capable providers with real fallback --
    # try Mistral first, then Gemini -- instead of hard-forcing Mistral alone.
    # (Previously this just set forced="mistral", which meant an unconfigured or
    # down Mistral key made the whole request fail immediately with zero fallback,
    # even though Gemini in this file is equally capable of handling images.)
    if has_image and forced is None:
        vision_errors = {}

        if mistral_client is not None:
            try:
                _notify("mistral")
                final_payload = prepare_mistral_payload(clean_messages_payload)
                completion = mistral_client.chat.completions.create(
                    model=MISTRAL_VISION_MODEL, messages=final_payload,
                    tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
                )
                return completion, f"mistral:{MISTRAL_VISION_MODEL}"
            except Exception as e:
                vision_errors["mistral"] = e
        else:
            vision_errors["mistral"] = "Mistral AI API key not configured"

        if gemini_client is not None:
            try:
                _notify("gemini")
                final_payload = prepare_mistral_payload(_flatten_tool_history_for_gemini(clean_messages_payload))
                completion = gemini_client.chat.completions.create(
                    model=GEMINI_PRIMARY_MODEL, messages=final_payload,
                    tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
                )
                return completion, f"gemini:{GEMINI_PRIMARY_MODEL}"
            except Exception as e:
                vision_errors["gemini"] = e
        else:
            vision_errors["gemini"] = "Gemini API key not configured"

        raise RuntimeError(
            f"All vision-capable providers failed for an image-containing request.\n"
            f"  - Mistral error: {vision_errors['mistral']}\n"
            f"  - Gemini error: {vision_errors['gemini']}"
        )

    # If an image is attached but the caller forced a specific non-vision model,
    # fail clearly instead of silently sending the request without the image --
    # otherwise the model just sees a text mention of the filename and produces
    # a confused response with no indication anything was wrong.
    VISION_CAPABLE_FORCED_OPTIONS = {"mistral", "gemini"}
    if has_image and forced is not None and forced not in VISION_CAPABLE_FORCED_OPTIONS:
        raise RuntimeError(
            f"An image is attached to this request, but the selected model ('{forced}') "
            f"doesn't support image input in this app. Switch to Auto Orchestrator, or "
            f"manually select Mistral or Gemini, so the image is actually seen by the model."
        )

    # --- Forced routing paths ---
    if forced == "sambanova":
        if sambanova_client is None:
            raise RuntimeError("SambaNova was selected but SAMBANOVA_API_KEY is not configured.")
        _notify("sambanova")
        completion = sambanova_client.chat.completions.create(
            model=SAMBANOVA_PRIMARY_MODEL, messages=clean_messages_payload,
            tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
        )
        return completion, f"sambanova:{SAMBANOVA_PRIMARY_MODEL}"

    if forced == "groq_primary":
        _notify("groq_primary")
        completion = groq_client.chat.completions.create(
            model=GROQ_PRIMARY_MODEL, messages=clean_messages_payload,
            tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
        )
        return completion, GROQ_PRIMARY_MODEL

    if forced == "groq_fallback":
        _notify("groq_fallback")
        completion = groq_client.chat.completions.create(
            model=GROQ_CODE_FALLBACK_MODEL, messages=clean_messages_payload,
            tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
        )
        return completion, GROQ_CODE_FALLBACK_MODEL

    if forced == "groq_secondary":
        _notify("groq_secondary")
        completion = groq_client.chat.completions.create(
            model=GROQ_SECONDARY_FALLBACK_MODEL, messages=clean_messages_payload,
            tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
        )
        return completion, GROQ_SECONDARY_FALLBACK_MODEL

    if forced == "cerebras":
        if cerebras_client is None:
            raise RuntimeError("Cerebras was selected but CEREBRAS_API_KEY is not configured.")
        _notify("cerebras")
        completion = cerebras_client.chat.completions.create(
            model=CEREBRAS_FALLBACK_MODEL, messages=clean_messages_payload,
            tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
        )
        return completion, f"cerebras:{CEREBRAS_FALLBACK_MODEL}"

    if forced == "cerebras_secondary":
        if cerebras_client is None:
            raise RuntimeError("Cerebras was selected but CEREBRAS_API_KEY is not configured.")
        _notify("cerebras_secondary")
        completion = cerebras_client.chat.completions.create(
            model=CEREBRAS_SECONDARY_MODEL, messages=clean_messages_payload,
            tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
        )
        return completion, f"cerebras:{CEREBRAS_SECONDARY_MODEL}"

    if forced == "cerebras_tertiary":
        if cerebras_client is None:
            raise RuntimeError("Cerebras was selected but CEREBRAS_API_KEY is not configured.")
        _notify("cerebras_tertiary")
        completion = cerebras_client.chat.completions.create(
            model=CEREBRAS_TERTIARY_MODEL, messages=clean_messages_payload,
            tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
        )
        return completion, f"cerebras:{CEREBRAS_TERTIARY_MODEL}"

    if forced == "mistral":
        if mistral_client is None:
            raise RuntimeError("Mistral AI was selected but MISTRAL_API_KEY is not configured.")
        _notify("mistral")
        selected_model = MISTRAL_VISION_MODEL if has_image else MISTRAL_FALLBACK_MODEL
        final_payload = prepare_mistral_payload(clean_messages_payload) if has_image else clean_messages_payload

        completion = mistral_client.chat.completions.create(
            model=selected_model, messages=final_payload,
            tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
        )
        return completion, f"mistral:{selected_model}"

    if forced == "openrouter":
        if openrouter_client is None:
            raise RuntimeError("OpenRouter was selected but OPENROUTER_API_KEY is not configured.")
        _notify("openrouter")
        completion = openrouter_client.chat.completions.create(
            model=OPENROUTER_FREE_MODEL, messages=clean_messages_payload,
            tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
        )
        return completion, f"openrouter:{OPENROUTER_FREE_MODEL}"

    if forced == "github_models":
        if github_models_client is None:
            raise RuntimeError("GitHub Models was selected but GITHUB_MODELS_TOKEN is not configured.")
        _notify("github_models")
        completion = github_models_client.chat.completions.create(
            model=GITHUB_MODELS_MODEL, messages=clean_messages_payload,
            tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
        )
        return completion, f"github_models:{GITHUB_MODELS_MODEL}"

    if forced == "gemini":
        if gemini_client is None:
            raise RuntimeError("Gemini was selected but GEMINI_API_KEY is not configured.")
        _notify("gemini")
        final_payload = prepare_mistral_payload(_flatten_tool_history_for_gemini(clean_messages_payload)) if has_image else _flatten_tool_history_for_gemini(clean_messages_payload)
        completion = gemini_client.chat.completions.create(
            model=GEMINI_PRIMARY_MODEL, messages=final_payload,
            tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
        )
        return completion, f"gemini:{GEMINI_PRIMARY_MODEL}"

    # --- Standard Fallthrough Chain (Fallback execution chains) ---
    sambanova_error = None
    if sambanova_client is not None:
        try:
            _notify("sambanova")
            completion = sambanova_client.chat.completions.create(
                model=SAMBANOVA_PRIMARY_MODEL, messages=clean_messages_payload,
                tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
            )
            return completion, f"sambanova:{SAMBANOVA_PRIMARY_MODEL}"
        except Exception as e:
            sambanova_error = e
    else:
        sambanova_error = "SambaNova API key not configured"

    # Tries every Groq model in GROQ_MODEL_CHAIN in order (primary -> fallback ->
    # secondary fallback) before moving on to a different provider. Groq tracks
    # token quotas PER MODEL, so a rate limit or tool_use_failed error on one
    # model doesn't mean the next model on the same account is also blocked --
    # each one gets its own real attempt.
    groq_error = None
    groq_attempt_errors = []
    for label, model_name in zip(GROQ_MODEL_PROVIDER_LABELS, GROQ_MODEL_CHAIN):
        try:
            _notify(label)
            completion = groq_client.chat.completions.create(
                model=model_name, messages=clean_messages_payload,
                tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
            )
            return completion, model_name
        except BadRequestError as e:
            groq_attempt_errors.append(f"[{model_name}] {e}")
            if _is_tool_use_failed(e):
                continue  # try the next Groq model in the chain
            break  # a different kind of bad request won't be fixed by switching Groq models
        except Exception as e:
            groq_attempt_errors.append(f"[{model_name}] {e}")
            if _is_rate_limited(e):
                continue  # try the next Groq model -- quota is tracked per model
            break  # a non-quota error (e.g. connection issue) likely affects the whole account
    # Show every attempted Groq model's error, not just the last one -- same
    # reasoning as the Cerebras chain below.
    groq_error = " | ".join(groq_attempt_errors)

    cerebras_error = None
    if cerebras_client is not None:
        cerebras_attempt_errors = []
        for label, model_name in zip(CEREBRAS_MODEL_PROVIDER_LABELS, CEREBRAS_MODEL_CHAIN):
            try:
                _notify(label)
                completion = cerebras_client.chat.completions.create(
                    model=model_name, messages=clean_messages_payload,
                    tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
                )
                return completion, f"cerebras:{model_name}"
            except Exception as e3:
                cerebras_attempt_errors.append(f"[{model_name}] {e3}")
                if _is_rate_limited(e3):
                    continue  # try the next Cerebras model -- quota is tracked per model
                break  # a non-quota error likely affects the whole account
        # Show every attempted Cerebras model's error, not just the last one --
        # otherwise it's impossible to tell whether the secondary model was ever
        # actually tried, or why it didn't help.
        cerebras_error = " | ".join(cerebras_attempt_errors)
    else:
        cerebras_error = "Cerebras API key not configured"

    mistral_error = None
    if mistral_client is not None:
        try:
            _notify("mistral")
            selected_model = MISTRAL_VISION_MODEL if has_image else MISTRAL_FALLBACK_MODEL
            final_payload = prepare_mistral_payload(clean_messages_payload) if has_image else clean_messages_payload

            completion = mistral_client.chat.completions.create(
                model=selected_model, messages=final_payload,
                tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
            )
            return completion, f"mistral:{selected_model}"
        except Exception as e4:
            mistral_error = e4
    else:
        mistral_error = "Mistral AI API key not configured"

    openrouter_error = None
    if openrouter_client is not None:
        try:
            _notify("openrouter")
            completion = openrouter_client.chat.completions.create(
                model=OPENROUTER_FREE_MODEL, messages=clean_messages_payload,
                tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
            )
            return completion, f"openrouter:{OPENROUTER_FREE_MODEL}"
        except Exception as e6:
            openrouter_error = e6
    else:
        openrouter_error = "OpenRouter API key not configured"

    github_models_error = None
    if github_models_client is not None:
        try:
            _notify("github_models")
            completion = github_models_client.chat.completions.create(
                model=GITHUB_MODELS_MODEL, messages=clean_messages_payload,
                tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
            )
            return completion, f"github_models:{GITHUB_MODELS_MODEL}"
        except Exception as e7:
            github_models_error = e7
    else:
        github_models_error = "GitHub Models token not configured"

    gemini_error = None
    if gemini_client is not None:
        try:
            _notify("gemini")
            final_payload = prepare_mistral_payload(_flatten_tool_history_for_gemini(clean_messages_payload)) if has_image else _flatten_tool_history_for_gemini(clean_messages_payload)
            completion = gemini_client.chat.completions.create(
                model=GEMINI_PRIMARY_MODEL, messages=final_payload,
                tools=TOOLS_SCHEMA, tool_choice="auto", temperature=0.2
            )
            return completion, f"gemini:{GEMINI_PRIMARY_MODEL}"
        except Exception as e5:
            gemini_error = e5
    else:
        gemini_error = "Gemini API key not configured"

    raise RuntimeError(
        f"All providers failed.\n"
        f"  - SambaNova error: {sambanova_error}\n"
        f"  - Groq error: {groq_error}\n"
        f"  - Cerebras error: {cerebras_error}\n"
        f"  - Mistral error: {mistral_error}\n"
        f"  - OpenRouter error: {openrouter_error}\n"
        f"  - GitHub Models error: {github_models_error}\n"
        f"  - Gemini error: {gemini_error}"
    )

# -------------------------------------------------------------
# 🛠️ System Tools
# -------------------------------------------------------------

def _resolve_safe_path(filepath):
    candidate = os.path.abspath(os.path.join(PROJECT_ROOT, filepath))
    if os.path.commonpath([PROJECT_ROOT, candidate]) != PROJECT_ROOT:
        raise PermissionError(f"Path '{filepath}' resolves outside sandbox zone.")
    return candidate


def _repair_double_escaped_content(text):
    if not isinstance(text, str):
        return text
    if (text.count("\\n") + text.count("\\t")) >= 3 and text.count("\n") == 0:
        text = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')
    return text


def _sanitize_markdown(text):
    """
    Strips common Markdown syntax out of model output so it displays cleanly as
    plain text in the terminal-style frontend, which does not render Markdown.
    This is a hard server-side backup to the system-prompt instruction -- it runs
    regardless of whether the model actually follows that instruction.

    Fenced code blocks (```lang ... ```) are the one exception: they are deliberately
    left INTACT (not flattened) so the frontend can detect them and render each one as
    its own distinct terminal-style code block with a dedicated copy-to-clipboard button,
    instead of having code get merged into plain paragraph text.
    """
    if not isinstance(text, str) or not text:
        return text

    _stashed_code_blocks = []

    def _stash_code_block(match):
        _stashed_code_blocks.append(match.group(0))
        return f"\x00CODEFENCE{len(_stashed_code_blocks) - 1}\x00"

    text = re.sub(r'```[\w+-]*\n?.*?```', _stash_code_block, text, flags=re.DOTALL)

    text = re.sub(r'`([^`\n]+)`', r'\1', text)

    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text, flags=re.DOTALL)
    text = re.sub(r'__(.+?)__', r'\1', text, flags=re.DOTALL)
    text = re.sub(r'(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])', r'\1', text)
    text = re.sub(r'(?<![\w_])_(?!\s)([^_\n]+?)(?<!\s)_(?![\w_])', r'\1', text)

    text = re.sub(r'\[([^\]\n]+)\]\((https?://[^\s\)]+)\)', r'\1 (\2)', text)

    text = re.sub(r'^[ \t]{0,3}#{1,6}[ \t]+', '', text, flags=re.MULTILINE)

    text = re.sub(r'^[ \t]*\|?[\s:|-]{3,}\|?[ \t]*$', '', text, flags=re.MULTILINE)

    def _flatten_table_row(match):
        row = match.group(0).strip().strip('|')
        cells = [c.strip() for c in row.split('|')]
        return ', '.join(cell for cell in cells if cell != '')

    text = re.sub(r'^[ \t]*\|.+\|[ \t]*$', _flatten_table_row, text, flags=re.MULTILINE)

    text = re.sub(r'^[ \t]{0,3}>[ \t]?', '', text, flags=re.MULTILINE)

    text = re.sub(r'\n{3,}', '\n\n', text)

    for i, block in enumerate(_stashed_code_blocks):
        text = text.replace(f"\x00CODEFENCE{i}\x00", block)

    return text.strip()


def list_directory(path="."):
    try:
        safe_path = _resolve_safe_path(path)
        files = os.listdir(safe_path)
        return json.dumps({"status": "success", "files": files})
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


READ_FILE_DEFAULT_LINE_CAP = 300

def read_file(filepath, start_line=None, end_line=None):
    try:
        safe_path = _resolve_safe_path(filepath)
        with open(safe_path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        total_lines = len(lines)

        if start_line is not None or end_line is not None:
            start_idx = max(1, int(start_line) if start_line else 1)
            requested_end_idx = min(total_lines, int(end_line) if end_line else total_lines)
            if start_idx > total_lines:
                return json.dumps({
                    "status": "error",
                    "message": f"start_line {start_idx} is beyond the file's total of {total_lines} lines."
                })

            capped_end_idx = min(requested_end_idx, start_idx + READ_FILE_DEFAULT_LINE_CAP - 1)
            content = "".join(lines[start_idx - 1:capped_end_idx])
            result = {
                "status": "success",
                "content": content,
                "total_lines": total_lines,
                "showing_lines": f"{start_idx}-{capped_end_idx}"
            }
            if capped_end_idx < requested_end_idx:
                result["message"] = (
                    f"Requested range was capped at {READ_FILE_DEFAULT_LINE_CAP} lines per call. "
                    f"Showing lines {start_idx}-{capped_end_idx} of {total_lines} total. "
                    f"Call read_file again with start_line={capped_end_idx + 1} to continue."
                )
            return json.dumps(result)

        if total_lines <= READ_FILE_DEFAULT_LINE_CAP:
            return json.dumps({
                "status": "success",
                "content": "".join(lines),
                "total_lines": total_lines,
                "showing_lines": f"1-{total_lines}"
            })

        preview_end = READ_FILE_DEFAULT_LINE_CAP
        return json.dumps({
            "status": "success",
            "content": "".join(lines[:preview_end]),
            "total_lines": total_lines,
            "showing_lines": f"1-{preview_end}",
            "message": (
                f"This file has {total_lines} lines total; showing lines 1-{preview_end} only. "
                f"Call read_file again with start_line/end_line (e.g. start_line={preview_end + 1}) "
                f"to see more, rather than assuming the file ends here."
            )
        })
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def write_file(filepath, content):
    try:
        safe_path = _resolve_safe_path(filepath)
        content = _repair_double_escaped_content(content)
        old_content = None
        if os.path.exists(safe_path):
            try:
                with open(safe_path, 'r', encoding='utf-8') as f:
                    old_content = f.read()
            except Exception:
                old_content = None

        if old_content is not None:
            try:
                with sqlite3.connect(MEMORY_DB_PATH) as conn:
                    conn.execute(
                        "INSERT INTO file_backups (filepath, content, timestamp) VALUES (?, ?, ?)",
                        (filepath, old_content, datetime.now().isoformat())
                    )
                    conn.commit()
            except Exception as e:
                print(f"[warning] Rollback snapshots write failure: {e}")

        with open(safe_path, 'w', encoding='utf-8') as f:
            f.write(content)

        result = {"status": "success", "message": f"File '{filepath}' written successfully."}

        # Auto-validate syntax immediately after writing, for file types we can
        # check reliably with zero extra dependencies (Python via the ast
        # module, JSON via json.loads). This lets the agent catch and
        # self-correct its own broken code within the SAME turn, before ever
        # telling the user the task is done -- rather than the person only
        # discovering a SyntaxError later when they try to run it themselves.
        validation_error = _validate_written_file_syntax(safe_path, filepath)
        if validation_error:
            result["syntax_warning"] = validation_error
            result["message"] += (
                " WARNING: this file has a syntax error (see 'syntax_warning'). Fix it with "
                "another write_file call before telling the user the task is complete."
            )

        if old_content is not None and old_content != content:
            diff_lines = difflib.unified_diff(
                old_content.splitlines(keepends=True), content.splitlines(keepends=True),
                fromfile=f"{filepath} (before)", tofile=f"{filepath} (after)"
            )
            diff_text = "".join(diff_lines)
            if diff_text:
                result["diff"] = diff_text
        return json.dumps(result)
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def _validate_written_file_syntax(safe_path, display_path):
    """
    Returns a human-readable error string if the file has a syntax error, or
    None if it's valid (or not a file type this can check). Supports Python
    (.py) via the ast module and JSON (.json) via json.load -- both
    zero-dependency checks that work reliably in any environment, unlike
    relying on external linters that may not be installed.
    """
    ext = os.path.splitext(safe_path)[1].lower()
    try:
        if ext == ".py":
            with open(safe_path, "r", encoding="utf-8") as f:
                source = f.read()
            ast.parse(source, filename=display_path)
            return None
        if ext == ".json":
            with open(safe_path, "r", encoding="utf-8") as f:
                json.load(f)
            return None
    except SyntaxError as e:
        return f"Python SyntaxError in {display_path}: {e.msg} (line {e.lineno}, column {e.offset})"
    except json.JSONDecodeError as e:
        return f"JSON parse error in {display_path}: {e.msg} (line {e.lineno}, column {e.colno})"
    except Exception:
        return None  # don't block the write on an unexpected validator issue
    return None


def execute_bash(command):
    global CURRENT_WORKING_DIRECTORY
    try:
        result = subprocess.run(
            command,
            shell=True,
            text=True,
            capture_output=True,
            timeout=30,
            cwd=CURRENT_WORKING_DIRECTORY
        )

        if result.returncode == 0 and "cd " in command:
            sub_commands = [c.strip() for c in command.split("&&") if c.strip().startswith("cd ")]
            if sub_commands:
                cd_chain = " && ".join(sub_commands) + " && pwd"

                verify = subprocess.run(
                    cd_chain,
                    shell=True,
                    text=True,
                    capture_output=True,
                    timeout=2,
                    cwd=CURRENT_WORKING_DIRECTORY
                )
                if verify.returncode == 0:
                    potential_path = verify.stdout.strip()
                    if os.path.commonpath([PROJECT_ROOT, potential_path]) == PROJECT_ROOT:
                        CURRENT_WORKING_DIRECTORY = potential_path

        return json.dumps({
            "status": "success",
            "stdout": result.stdout,
            "stderr": result.stderr,
            "returncode": result.returncode
        })
    except subprocess.TimeoutExpired:
        return json.dumps({"status": "error", "message": "Command execution timed out after 30 seconds."})
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def undo_last_file_change(filepath):
    try:
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, content FROM file_backups WHERE filepath = ? ORDER BY id DESC LIMIT 1",
                (filepath,)
            )
            row = cursor.fetchone()

            if not row:
                return json.dumps({"status": "error", "message": f"No historical modification snapshots logged for path targets matching '{filepath}'."})

            backup_id, backup_content = row
            safe_path = _resolve_safe_path(filepath)

            with open(safe_path, 'w', encoding='utf-8') as f:
                f.write(backup_content)

            cursor.execute("DELETE FROM file_backups WHERE id = ?", (backup_id,))
            conn.commit()

            return json.dumps({"status": "success", "message": f"Successfully reverted '{filepath}' back to preceding localized cache snapshot record."})
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def manage_memory(action, key, value=None):
    try:
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()

            if action == "save":
                cursor.execute(
                    "INSERT OR REPLACE INTO long_term_memory (key, value, updated_at) VALUES (?, ?, ?)",
                    (key, value, datetime.now().isoformat())
                )
                conn.commit()
                return json.dumps({"status": "success", "message": f"Fact entry saved securely inside index label reference: '{key}'."})

            elif action == "recall":
                if key == "*":
                    cursor.execute("SELECT key, value FROM long_term_memory")
                    memories = {r[0]: r[1] for r in cursor.fetchall()}
                    return json.dumps({"status": "success", "memories": memories})

                cursor.execute("SELECT value FROM long_term_memory WHERE key = ?", (key,))
                row = cursor.fetchone()
                if row:
                    return json.dumps({"status": "success", "key": key, "value": row[0]})
                return json.dumps({"status": "error", "message": f"No records found matched under specified memory identifier: '{key}'."})

            elif action == "delete_key":
                cursor.execute("DELETE FROM long_term_memory WHERE key = ?", (key,))
                conn.commit()
                return json.dumps({"status": "success", "message": f"Memory reference index block key context deleted: '{key}'."})

            return json.dumps({"status": "error", "message": f"Action configuration parameters option input invalid: '{action}'."})
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def move_to_trash(filepath):
    try:
        safe_path = _resolve_safe_path(filepath)
        if not os.path.exists(safe_path):
            return json.dumps({"status": "error", "message": f"Target path '{filepath}' does not exist on host."})

        base_name = os.path.basename(safe_path)
        timestamp_prefix = datetime.now().strftime("%Y%m%d_%H%M%S")
        trashed_filename = f"{timestamp_prefix}_{base_name}"
        destination_path = os.path.join(TRASH_DIR, trashed_filename)

        shutil.move(safe_path, destination_path)
        return json.dumps({
            "status": "success",
            "message": f"File '{filepath}' successfully relocated to trash folder state as '{trashed_filename}'."
        })
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def set_phone_alarm(hour, minute, label="Reminder"):
    """
    Builds an Android intent:// URL that opens the device's native Clock app
    pre-filled with an alarm. This does NOT silently set an alarm server-side --
    Android/Chrome deliberately don't allow a webpage to create a system alarm
    without the user tapping something, for obvious security reasons. Instead,
    this returns the URL for the frontend to render as a clickable button; the
    person taps it, the Clock app opens pre-filled, and they confirm/save it
    themselves in that app.
    """
    try:
        hour = int(hour)
        minute = int(minute)
        if not (0 <= hour <= 23):
            return json.dumps({"status": "error", "message": f"hour must be 0-23, got {hour}."})
        if not (0 <= minute <= 59):
            return json.dumps({"status": "error", "message": f"minute must be 0-59, got {minute}."})

        encoded_label = requests.utils.quote(str(label))
        intent_url = (
            "intent://alarm/#Intent;"
            "action=android.intent.action.SET_ALARM;"
            f"i.android.intent.extra.alarm.HOUR={hour};"
            f"i.android.intent.extra.alarm.MINUTES={minute};"
            f"S.android.intent.extra.alarm.MESSAGE={encoded_label};"
            "S.browser_fallback_url=https%3A%2F%2Fwww.google.com%2Fsearch%3Fq%3Dset%2Balarm;"
            "end"
        )
        return json.dumps({
            "status": "success",
            "type": "alarm_intent",
            "url": intent_url,
            "label": label,
            "hour": hour,
            "minute": minute,
            "message": f"Tap the button to add a {hour:02d}:{minute:02d} alarm ('{label}') to your Clock app."
        })
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def send_notification(title, content, priority="default"):
    """
    Sends a real Android system notification directly via Termux:API's
    `termux-notification` command -- unlike a browser-based Notification, this
    does NOT require any tab to stay open, doesn't depend on Chrome's
    notification permission, and isn't subject to the OEM background-tab
    throttling that broke the earlier reminder feature. Requires the Termux:API
    companion app to be installed on the phone AND `pkg install termux-api` run
    in Termux -- if either is missing, this fails with a clear message telling
    the user how to fix it.
    """
    try:
        cmd = ["termux-notification", "--title", str(title), "--content", str(content)]
        if priority in ("high", "low", "max", "min", "default"):
            cmd += ["--priority", priority]

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)

        if result.returncode != 0:
            stderr = (result.stderr or result.stdout or "").strip()
            return json.dumps({
                "status": "error",
                "message": (
                    f"termux-notification failed: {stderr or 'unknown error'}. "
                    "Make sure the Termux:API app is installed on the phone and "
                    "'pkg install termux-api' has been run in Termux."
                )
            })

        return json.dumps({
            "status": "success",
            "message": f"Notification sent: '{title}' -- '{content}'."
        })
    except FileNotFoundError:
        return json.dumps({
            "status": "error",
            "message": (
                "termux-notification command not found. Install it with "
                "'pkg install termux-api' in Termux, and install the Termux:API "
                "companion app on the phone (F-Droid or Play Store)."
            )
        })
    except subprocess.TimeoutExpired:
        return json.dumps({"status": "error", "message": "termux-notification timed out after 10 seconds."})
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def schedule_notification(hour, minute, title, content):
    """
    Schedules a real Android notification (via termux-notification) to fire
    at a future hour:minute today, or tomorrow if that time has already
    passed. Fired by a background thread inside this same Python process --
    NOT dependent on any browser tab, unlike the earlier browser-notification
    reminder feature (removed). Reliability depends only on this Termux
    process staying alive, which survives phone lock/screen-off far better
    than a browser tab does.
    """
    try:
        hour = int(hour)
        minute = int(minute)
        if not (0 <= hour <= 23):
            return json.dumps({"status": "error", "message": f"hour must be 0-23, got {hour}."})
        if not (0 <= minute <= 59):
            return json.dumps({"status": "error", "message": f"minute must be 0-59, got {minute}."})

        now = datetime.now()
        due_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        # Same grace-period fix applied to the old reminder feature -- avoids
        # normal request/inference latency accidentally bumping a same-minute
        # notification a full day forward.
        ROLLOVER_GRACE_SECONDS = 90
        if due_at <= now - timedelta(seconds=ROLLOVER_GRACE_SECONDS):
            due_at = due_at + timedelta(days=1)

        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO scheduled_notifications (title, content, due_at, fired, created_at) VALUES (?, ?, ?, 0, ?)",
                (title, content, due_at.isoformat(), now.isoformat())
            )
            conn.commit()
            notif_id = cursor.lastrowid

        due_at_display = due_at.strftime("%A, %B %d at %I:%M %p")
        return json.dumps({
            "status": "success",
            "id": notif_id,
            "due_at": due_at.isoformat(),
            "due_at_display": due_at_display,
            "message": (
                f"Notification scheduled for {due_at_display} -- '{title}: {content}'. "
                f"This will fire natively from Termux; the browser does not need to be open at all, "
                f"but the Termux app/session does need to keep running."
            )
        })
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def list_scheduled_notifications():
    try:
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, title, content, due_at FROM scheduled_notifications "
                "WHERE fired = 0 ORDER BY due_at ASC"
            )
            rows = cursor.fetchall()
        pending = [{"id": r[0], "title": r[1], "content": r[2], "due_at": r[3]} for r in rows]
        return json.dumps({"status": "success", "pending_notifications": pending})
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def _scheduled_notification_worker():
    """
    Background daemon thread, started once at process startup. Polls the
    scheduled_notifications table every 20 seconds and fires any that are due
    via the same termux-notification call send_notification uses. Runs for
    the lifetime of the Python process -- independent of any browser tab.
    """
    while True:
        try:
            now_iso = datetime.now().isoformat()
            with sqlite3.connect(MEMORY_DB_PATH) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT id, title, content FROM scheduled_notifications WHERE fired = 0 AND due_at <= ?",
                    (now_iso,)
                )
                due_rows = cursor.fetchall()

                if due_rows:
                    due_ids = [r[0] for r in due_rows]
                    cursor.executemany(
                        "UPDATE scheduled_notifications SET fired = 1 WHERE id = ?",
                        [(i,) for i in due_ids]
                    )
                    conn.commit()

            for _id, title, content in due_rows:
                send_notification(title, content)
        except Exception as e:
            print(f"[warning] Scheduled notification worker error: {e}")

        time.sleep(20)


_VALID_WATCH_TYPES = {"url_change", "url_up", "file_change", "log_pattern"}


def create_watcher(watch_type, target, check_interval_minutes, notify_title, pattern=None):
    """
    Registers a watcher that a background thread checks periodically. Only
    sends a notification when something actually changes/matches -- not on a
    fixed schedule regardless of content, which is what makes this
    "monitoring" rather than just another timer.

    watch_type must be one of:
      - "url_change": notifies when a URL's content changes since last check.
      - "url_up": notifies when a URL's up/down status changes (200 vs error).
      - "file_change": notifies when a file's size or content changes.
      - "log_pattern": notifies when new text matching `pattern` (regex) is
        appended to a file since the last check.
    """
    try:
        if watch_type not in _VALID_WATCH_TYPES:
            return json.dumps({
                "status": "error",
                "message": f"watch_type must be one of {sorted(_VALID_WATCH_TYPES)}, got '{watch_type}'."
            })
        if watch_type == "log_pattern" and not pattern:
            return json.dumps({"status": "error", "message": "log_pattern watchers require a 'pattern' argument."})

        interval_seconds = max(30, int(float(check_interval_minutes) * 60))

        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO watchers (watch_type, target, pattern, check_interval_seconds, last_state, "
                "last_checked_at, notify_title, active, created_at) VALUES (?, ?, ?, ?, NULL, NULL, ?, 1, ?)",
                (watch_type, target, pattern, interval_seconds, notify_title, datetime.now().isoformat())
            )
            conn.commit()
            watcher_id = cursor.lastrowid

        return json.dumps({
            "status": "success",
            "id": watcher_id,
            "message": (
                f"Watcher #{watcher_id} created: {watch_type} on '{target}', checked every "
                f"{interval_seconds // 60} minute(s). You'll get a notification only if something "
                f"actually changes -- not on every check."
            )
        })
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def list_watchers():
    try:
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, watch_type, target, check_interval_seconds, last_checked_at, active "
                "FROM watchers WHERE active = 1 ORDER BY id ASC"
            )
            rows = cursor.fetchall()
        watchers = [
            {
                "id": r[0], "watch_type": r[1], "target": r[2],
                "check_interval_minutes": r[3] // 60, "last_checked_at": r[4]
            }
            for r in rows
        ]
        return json.dumps({"status": "success", "active_watchers": watchers})
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def cancel_watcher(watcher_id):
    try:
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE watchers SET active = 0 WHERE id = ?", (int(watcher_id),))
            conn.commit()
            if cursor.rowcount == 0:
                return json.dumps({"status": "error", "message": f"No active watcher found with id {watcher_id}."})
        return json.dumps({"status": "success", "message": f"Watcher #{watcher_id} cancelled."})
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def _check_single_watcher(watcher_row):
    """
    Runs the actual check for one watcher row and returns
    (new_last_state, notify_message_or_None).
    """
    watcher_id, watch_type, target, pattern, last_state = watcher_row

    try:
        if watch_type == "url_change":
            resp = requests.get(target, timeout=15)
            new_hash = hashlib.sha256(resp.text.encode("utf-8", errors="ignore")).hexdigest()
            if last_state is not None and new_hash != last_state:
                return new_hash, f"Content changed on {target}"
            return new_hash, None

        if watch_type == "url_up":
            try:
                resp = requests.get(target, timeout=15)
                new_state = "up" if resp.status_code < 400 else f"error({resp.status_code})"
            except requests.exceptions.RequestException:
                new_state = "down"
            if last_state is not None and new_state != last_state:
                return new_state, f"{target} status changed: {last_state} -> {new_state}"
            return new_state, None

        if watch_type == "file_change":
            safe_path = _resolve_safe_path(target)
            if not os.path.exists(safe_path):
                new_state = "missing"
            else:
                stat = os.stat(safe_path)
                new_state = f"{stat.st_size}:{stat.st_mtime}"
            if last_state is not None and new_state != last_state:
                return new_state, f"File changed: {target}"
            return new_state, None

        if watch_type == "log_pattern":
            safe_path = _resolve_safe_path(target)
            if not os.path.exists(safe_path):
                return last_state, None
            current_size = os.path.getsize(safe_path)
            last_offset = int(last_state) if last_state else 0
            if current_size < last_offset:
                last_offset = 0  # file was truncated/rotated -- rescan from start
            new_content = ""
            if current_size > last_offset:
                with open(safe_path, "r", encoding="utf-8", errors="ignore") as f:
                    f.seek(last_offset)
                    new_content = f.read()
            if new_content and re.search(pattern, new_content):
                snippet = new_content.strip()[-300:]
                return str(current_size), f"Pattern '{pattern}' found in {target}: ...{snippet}"
            return str(current_size), None

    except Exception as e:
        return last_state, None  # a failed check just tries again next interval, doesn't spam a notification

    return last_state, None


def _watcher_worker():
    """
    Background daemon thread, started once at process startup. Every 30
    seconds, checks any active watcher whose interval has elapsed, and sends
    a notification only if that watcher's check actually detected a change.
    """
    while True:
        try:
            now = datetime.now()
            with sqlite3.connect(MEMORY_DB_PATH) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT id, watch_type, target, pattern, last_state, check_interval_seconds, "
                    "last_checked_at, notify_title FROM watchers WHERE active = 1"
                )
                rows = cursor.fetchall()

            for (w_id, watch_type, target, pattern, last_state,
                 interval_seconds, last_checked_at, notify_title) in rows:
                due = True
                if last_checked_at:
                    elapsed = (now - datetime.fromisoformat(last_checked_at)).total_seconds()
                    due = elapsed >= interval_seconds
                if not due:
                    continue

                new_state, notify_message = _check_single_watcher(
                    (w_id, watch_type, target, pattern, last_state)
                )

                with sqlite3.connect(MEMORY_DB_PATH) as conn:
                    conn.execute(
                        "UPDATE watchers SET last_state = ?, last_checked_at = ? WHERE id = ?",
                        (new_state, now.isoformat(), w_id)
                    )
                    conn.commit()

                if notify_message:
                    send_notification(notify_title or "Watcher Alert", notify_message)
        except Exception as e:
            print(f"[warning] Watcher worker error: {e}")

        time.sleep(30)


_VALID_PLAN_STEP_STATUSES = {"pending", "in_progress", "done", "skipped"}


def create_plan(title, steps):
    """
    Creates a visible, structured checklist for a complex multi-step task.
    'steps' should be a list of short step descriptions (or a JSON array
    string of them). Use this at the START of a task that has several
    distinct stages, so the user can see the whole plan up front, then call
    update_plan_step as each one is completed.
    """
    try:
        if isinstance(steps, str):
            try:
                steps = json.loads(steps)
            except Exception:
                steps = [s.strip() for s in steps.split("\n") if s.strip()]

        if not isinstance(steps, list) or not steps:
            return json.dumps({"status": "error", "message": "steps must be a non-empty list of step descriptions."})

        step_objects = [{"text": str(s), "status": "pending"} for s in steps]
        if step_objects:
            step_objects[0]["status"] = "in_progress"

        now = datetime.now().isoformat()
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO plans (title, steps_json, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (title, json.dumps(step_objects), now, now)
            )
            conn.commit()
            plan_id = cursor.lastrowid

        return json.dumps({
            "status": "success",
            "type": "plan",
            "plan_id": plan_id,
            "title": title,
            "steps": step_objects
        })
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def update_plan_step(plan_id, step_index, status):
    """
    Updates one step's status in an existing plan. status must be one of:
    pending, in_progress, done, skipped. Call this as each step is actually
    completed, so the user's visible checklist stays in sync with real progress.
    """
    try:
        if status not in _VALID_PLAN_STEP_STATUSES:
            return json.dumps({
                "status": "error",
                "message": f"status must be one of {sorted(_VALID_PLAN_STEP_STATUSES)}, got '{status}'."
            })

        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT title, steps_json FROM plans WHERE id = ?", (int(plan_id),))
            row = cursor.fetchone()
            if not row:
                return json.dumps({"status": "error", "message": f"No plan found with id {plan_id}."})

            title, steps_json = row
            steps = json.loads(steps_json)
            step_index = int(step_index)
            if not (0 <= step_index < len(steps)):
                return json.dumps({"status": "error", "message": f"step_index {step_index} out of range (0-{len(steps)-1})."})

            steps[step_index]["status"] = status
            cursor.execute(
                "UPDATE plans SET steps_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(steps), datetime.now().isoformat(), int(plan_id))
            )
            conn.commit()

        return json.dumps({
            "status": "success",
            "type": "plan",
            "plan_id": int(plan_id),
            "title": title,
            "steps": steps
        })
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})



_WEATHER_CODE_DESCRIPTIONS = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    95: "Thunderstorm", 96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail"
}


def weather_check(location):
    """
    Looks up current weather for a place name using Open-Meteo (free, no API
    key required). Two-step: geocode the place name to lat/lon, then fetch
    current conditions for those coordinates.
    """
    try:
        geo_resp = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": location, "count": 1},
            timeout=10
        )
        geo_resp.raise_for_status()
        geo_results = geo_resp.json().get("results")
        if not geo_results:
            return json.dumps({"status": "error", "message": f"Could not find a location matching '{location}'."})

        place = geo_results[0]
        lat, lon = place["latitude"], place["longitude"]
        resolved_name = ", ".join(filter(None, [place.get("name"), place.get("admin1"), place.get("country")]))

        weather_resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m",
                "temperature_unit": "fahrenheit",
                "wind_speed_unit": "mph",
                "precipitation_unit": "inch",
                "timezone": "auto"
            },
            timeout=10
        )
        weather_resp.raise_for_status()
        current = weather_resp.json().get("current", {})

        return json.dumps({
            "status": "success",
            "location": resolved_name,
            "condition": _WEATHER_CODE_DESCRIPTIONS.get(current.get("weather_code"), "Unknown"),
            "temperature_f": current.get("temperature_2m"),
            "feels_like_f": current.get("apparent_temperature"),
            "humidity_percent": current.get("relative_humidity_2m"),
            "wind_mph": current.get("wind_speed_10m"),
            "precipitation_in": current.get("precipitation"),
            "observed_at": current.get("time")
        })
    except requests.exceptions.RequestException as e:
        return json.dumps({"status": "error", "message": f"Network error fetching weather: {e}"})
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


def http_request(url, method="GET", headers=None, body=None, params=None, timeout=15, save_to_file=None):
    """
    Makes an HTTP request to any URL. Improvements over a bare-bones version:
    - 'params' adds query string parameters cleanly (JSON string or dict).
    - JSON responses are auto-parsed into structured data ('json' field)
      instead of always being raw text, since that's far more directly usable.
    - A non-2xx status code is correctly reported as status='error' at the top
      level (a 404/500 previously looked identical to a real success).
    - One automatic retry on transient connection/timeout errors.
    - Response timing (elapsed_ms) and the final URL (after any redirects).
    - 'save_to_file' writes the raw response body directly to a file in the
      sandbox instead of dumping it into the chat -- for downloads, images,
      binaries, or any response too large/unsuitable to inline.
    'headers' and 'body', if given, should be JSON strings; parsed as JSON
    when possible, otherwise sent as raw text.
    """
    try:
        method = method.upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            return json.dumps({"status": "error", "message": f"Unsupported method '{method}'."})

        req_headers = {}
        if headers:
            try:
                req_headers = json.loads(headers) if isinstance(headers, str) else dict(headers)
            except Exception:
                req_headers = {}

        req_params = None
        if params:
            try:
                req_params = json.loads(params) if isinstance(params, str) else dict(params)
            except Exception:
                req_params = None

        request_kwargs = {
            "headers": req_headers,
            "params": req_params,
            "timeout": max(1, min(int(timeout), 60))
        }
        if body and method in ("POST", "PUT", "PATCH"):
            try:
                request_kwargs["json"] = json.loads(body)
            except Exception:
                request_kwargs["data"] = body

        start_time = time.time()

        # One automatic retry on transient connection/timeout errors -- free
        # public APIs and mobile networks occasionally hiccup on a first try.
        response = None
        for attempt in range(2):
            try:
                response = requests.request(method, url, **request_kwargs)
                break
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
                if attempt == 0:
                    time.sleep(1)
                    continue
                raise

        elapsed_ms = round((time.time() - start_time) * 1000)

        if save_to_file:
            safe_path = _resolve_safe_path(save_to_file)
            with open(safe_path, "wb") as f:
                f.write(response.content)
            return json.dumps({
                "status": "success" if response.status_code < 400 else "error",
                "status_code": response.status_code,
                "saved_to": save_to_file,
                "bytes_written": len(response.content),
                "elapsed_ms": elapsed_ms,
                "final_url": response.url
            })

        content_type = response.headers.get("Content-Type", "")
        MAX_BODY_CHARS = 4000

        parsed_json = None
        body_text = None
        if "json" in content_type:
            try:
                parsed_json = response.json()
            except Exception:
                body_text = response.text
        else:
            body_text = response.text

        truncated = False
        if body_text is not None and len(body_text) > MAX_BODY_CHARS:
            body_text = body_text[:MAX_BODY_CHARS]
            truncated = True

        result = {
            # A non-2xx status is a real failure worth flagging at the top
            # level even though the HTTP call itself "worked" -- otherwise a
            # 404/500 looks identical to success.
            "status": "success" if response.status_code < 400 else "error",
            "status_code": response.status_code,
            "content_type": content_type,
            "final_url": response.url,
            "elapsed_ms": elapsed_ms
        }
        if parsed_json is not None:
            result["json"] = parsed_json
        else:
            result["body"] = body_text
            if truncated:
                result["message"] = f"Response body truncated to {MAX_BODY_CHARS} characters."

        return json.dumps(result)
    except requests.exceptions.RequestException as e:
        return json.dumps({"status": "error", "message": f"Request failed: {e}"})
    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


_SEARCH_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0 Safari/537.36"
)


def _clean_html_fragment(raw):
    return html_lib.unescape(re.sub('<.*?>', '', raw or '')).strip()


def _flatten_related_topics(topics):
    flat = []
    for item in topics or []:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("Topics"), list):
            flat.extend(_flatten_related_topics(item["Topics"]))
        elif item.get("Text") and item.get("FirstURL"):
            flat.append(item)
    return flat


def _search_duckduckgo_instant(query, max_results):
    resp = requests.get(
        "https://api.duckduckgo.com/",
        params={"q": query, "format": "json", "no_html": 1, "skip_disambig": 1},
        headers={"User-Agent": _SEARCH_UA},
        timeout=10
    )
    resp.raise_for_status()
    data = resp.json()

    results = []
    abstract_text = data.get("AbstractText") or ""
    abstract_url = data.get("AbstractURL") or ""
    heading = data.get("Heading") or query
    if abstract_text and abstract_url:
        results.append({"title": heading, "url": abstract_url, "snippet": abstract_text})

    for item in _flatten_related_topics(data.get("RelatedTopics")):
        if len(results) >= max_results:
            break
        text = item.get("Text", "")
        title = text.split(" - ", 1)[0] if " - " in text else text
        results.append({
            "title": title.strip(),
            "url": (item.get("FirstURL") or "").strip(),
            "snippet": text.strip()
        })

    return results[:max_results]


def _search_duckduckgo_html(query, max_results):
    resp = requests.post(
        "https://html.duckduckgo.com/html/",
        data={"q": query},
        headers={"User-Agent": _SEARCH_UA},
        timeout=15
    )
    resp.raise_for_status()

    blocks = re.findall(
        r'<a rel="nofollow" class="result__a" href="(.*?)".*?>(.*?)</a>.*?'
        r'<a class="result__snippet".*?>(.*?)</a>',
        resp.text, re.DOTALL
    )

    results = []
    for raw_url, raw_title, raw_snippet in blocks[:max_results]:
        results.append({
            "title": _clean_html_fragment(raw_title),
            "url": html_lib.unescape(raw_url).strip(),
            "snippet": _clean_html_fragment(raw_snippet)
        })
    return results


def _search_duckduckgo_lite(query, max_results):
    resp = requests.post(
        "https://lite.duckduckgo.com/lite/",
        data={"q": query},
        headers={"User-Agent": _SEARCH_UA},
        timeout=15
    )
    resp.raise_for_status()

    link_blocks = re.findall(
        r'<a[^>]*class="result-link"[^>]*href="(.*?)"[^>]*>(.*?)</a>', resp.text, re.DOTALL
    )
    snippet_blocks = re.findall(
        r'<td[^>]*class="result-snippet"[^>]*>(.*?)</td>', resp.text, re.DOTALL
    )

    results = []
    for i, (raw_url, raw_title) in enumerate(link_blocks[:max_results]):
        snippet = snippet_blocks[i] if i < len(snippet_blocks) else ""
        results.append({
            "title": _clean_html_fragment(raw_title),
            "url": html_lib.unescape(raw_url).strip(),
            "snippet": _clean_html_fragment(snippet)
        })
    return results


def _search_bing_html(query, max_results):
    resp = requests.get(
        "https://www.bing.com/search",
        params={"q": query, "count": max_results},
        headers={"User-Agent": _SEARCH_UA},
        timeout=15
    )
    resp.raise_for_status()

    blocks = re.findall(
        r'<li class="b_algo"[^>]*>.*?<h2[^>]*><a href="(.*?)"[^>]*>(.*?)</a></h2>.*?<p[^>]*>(.*?)</p>',
        resp.text, re.DOTALL
    )

    results = []
    for raw_url, raw_title, raw_snippet in blocks[:max_results]:
        results.append({
            "title": _clean_html_fragment(raw_title),
            "url": html_lib.unescape(raw_url).strip(),
            "snippet": _clean_html_fragment(raw_snippet)
        })
    return results


def _search_startpage(query, max_results):
    resp = requests.post(
        "https://www.startpage.com/sp/search",
        data={"query": query, "cat": "web", "language": "english"},
        headers={"User-Agent": _SEARCH_UA},
        timeout=15
    )
    resp.raise_for_status()

    blocks = re.findall(
        r'<a[^>]*class="[^"]*w-gl__result-title[^"]*"[^>]*href="(.*?)"[^>]*>(.*?)</a>.*?'
        r'<p[^>]*class="[^"]*w-gl__description[^"]*"[^>]*>(.*?)</p>',
        resp.text, re.DOTALL
    )

    results = []
    for raw_url, raw_title, raw_snippet in blocks[:max_results]:
        results.append({
            "title": _clean_html_fragment(raw_title),
            "url": html_lib.unescape(raw_url).strip(),
            "snippet": _clean_html_fragment(raw_snippet)
        })
    return results


def _search_yandex(query, max_results):
    resp = requests.get(
        "https://yandex.com/search/",
        params={"text": query},
        headers={"User-Agent": _SEARCH_UA},
        timeout=15
    )
    resp.raise_for_status()

    blocks = re.findall(
        r'<a[^>]*class="[^"]*organic__url[^"]*"[^>]*href="(.*?)"[^>]*>.*?'
        r'<h2[^>]*class="[^"]*organic__title[^"]*"[^>]*>(.*?)</h2>.*?'
        r'<div[^>]*class="[^"]*organic__text[^"]*"[^>]*>(.*?)</div>',
        resp.text, re.DOTALL
    )

    results = []
    for raw_url, raw_title, raw_snippet in blocks[:max_results]:
        results.append({
            "title": _clean_html_fragment(raw_title),
            "url": html_lib.unescape(raw_url).strip(),
            "snippet": _clean_html_fragment(raw_snippet)
        })
    return results


def _search_mojeek(query, max_results):
    resp = requests.get(
        "https://www.mojeek.com/search",
        params={"q": query},
        headers={"User-Agent": _SEARCH_UA},
        timeout=15
    )
    resp.raise_for_status()

    blocks = re.findall(
        r'<a[^>]*class="[^"]*\bob\b[^"]*"[^>]*href="(.*?)"[^>]*>(.*?)</a>.*?'
        r'<p[^>]*class="[^"]*\bs\b[^"]*"[^>]*>(.*?)</p>',
        resp.text, re.DOTALL
    )

    results = []
    for raw_url, raw_title, raw_snippet in blocks[:max_results]:
        results.append({
            "title": _clean_html_fragment(raw_title),
            "url": html_lib.unescape(raw_url).strip(),
            "snippet": _clean_html_fragment(raw_snippet)
        })
    return results


_SEARCH_PROVIDER_CHAIN = [
    ("duckduckgo_instant", _search_duckduckgo_instant),
    ("duckduckgo_html", _search_duckduckgo_html),
    ("duckduckgo_lite", _search_duckduckgo_lite),
    ("bing_html", _search_bing_html),
    ("startpage_html", _search_startpage),
    ("yandex_html", _search_yandex),
    ("mojeek_html", _search_mojeek),
]


def web_search(query, max_results=5):
    max_results = int(max_results) if max_results else 5
    provider_errors = {}

    for provider_label, provider_fn in _SEARCH_PROVIDER_CHAIN:
        try:
            results = provider_fn(query, max_results)
            if results:
                return json.dumps({
                    "status": "success",
                    "query": query,
                    "provider": provider_label,
                    "results": results
                })
            provider_errors[provider_label] = "Returned zero parsed results (possible rate limit or markup change)."
        except requests.exceptions.RequestException as e:
            provider_errors[provider_label] = f"Network error: {str(e)}"
        except Exception as e:
            provider_errors[provider_label] = str(e)

    return json.dumps({
        "status": "error",
        "message": "All search providers failed or returned no results.",
        "provider_errors": provider_errors
    })


# -------------------------------------------------------------
# 💾 Persisted Chat / Task History (backend for the frontend history panel)
# -------------------------------------------------------------

def save_chat_session(session_id, title, messages, log_html, status):
    try:
        now = datetime.now().isoformat()
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT created_at FROM chat_sessions WHERE session_id = ?", (session_id,))
            row = cursor.fetchone()
            created_at = row[0] if row else now

            cursor.execute('''
                INSERT INTO chat_sessions (session_id, title, messages_json, log_html, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    title = excluded.title,
                    messages_json = excluded.messages_json,
                    log_html = excluded.log_html,
                    status = excluded.status,
                    updated_at = excluded.updated_at
            ''', (session_id, title, json.dumps(messages), log_html, status, created_at, now))
            conn.commit()
        return True
    except Exception as e:
        print(f"[warning] Failed to save chat session '{session_id}': {e}")
        return False


def list_chat_sessions(limit=100):
    try:
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT session_id, title, status, created_at, updated_at "
                "FROM chat_sessions ORDER BY updated_at DESC LIMIT ?",
                (limit,)
            )
            rows = cursor.fetchall()
            return [
                {"session_id": r[0], "title": r[1], "status": r[2], "created_at": r[3], "updated_at": r[4]}
                for r in rows
            ]
    except Exception as e:
        print(f"[warning] Failed to list chat sessions: {e}")
        return []


def get_chat_session(session_id):
    try:
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT session_id, title, messages_json, log_html, status, created_at, updated_at "
                "FROM chat_sessions WHERE session_id = ?",
                (session_id,)
            )
            row = cursor.fetchone()
            if not row:
                return None
            return {
                "session_id": row[0],
                "title": row[1],
                "messages": json.loads(row[2]) if row[2] else [],
                "log_html": row[3] or "",
                "status": row[4],
                "created_at": row[5],
                "updated_at": row[6]
            }
    except Exception as e:
        print(f"[warning] Failed to load chat session '{session_id}': {e}")
        return None


def delete_chat_session(session_id):
    try:
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            conn.execute("DELETE FROM chat_sessions WHERE session_id = ?", (session_id,))
            conn.commit()
        return True
    except Exception as e:
        print(f"[warning] Failed to delete chat session '{session_id}': {e}")
        return False


def get_recent_conversation_context(limit=8, exclude_session_id=None):
    # Hard ceiling on the combined size of this block, regardless of how many
    # completed sessions have piled up over time. Without this, the block grows
    # unbounded as chat history accumulates and can eventually push the total
    # system prompt over tight per-model token budgets (some free-tier models,
    # like llama-3.1-8b-instant, cap at just 6,000 tokens/minute).
    MAX_SUMMARY_CHARS = 900

    try:
        with sqlite3.connect(MEMORY_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT session_id, title, messages_json "
                "FROM chat_sessions "
                "WHERE status = 'completed' "
                "ORDER BY updated_at DESC LIMIT ?",
                (limit * 2 + 5,)
            )
            rows = cursor.fetchall()

        summary_lines = []
        total_chars = 0

        for row in rows:
            session_id, title, messages_json = row

            if len(summary_lines) >= limit:
                break
            if exclude_session_id and session_id == exclude_session_id:
                continue

            messages = json.loads(messages_json) if messages_json else []

            last_assistant_content = None
            for msg in reversed(messages):
                if msg.get("role") == "assistant" and msg.get("content"):
                    last_assistant_content = msg["content"]
                    break
            if not last_assistant_content:
                continue

            snippet = last_assistant_content.strip()
            if len(snippet) > 140:
                snippet = snippet[:140] + "..."

            title_str = (title or "Untitled Task").strip()
            line = f"- Task: \"{title_str}\" -> Response: {snippet}"

            if total_chars + len(line) > MAX_SUMMARY_CHARS:
                break

            summary_lines.append(line)
            total_chars += len(line)

        if not summary_lines:
            return "No prior completed conversations found in memory yet."

        return "\n".join(summary_lines)

    except Exception as e:
        print(f"[warning] Failed to build recent conversation context: {e}")
        return "Conversation memory temporarily unavailable."


AVAILABLE_TOOLS = {
    "list_directory": list_directory,
    "read_file": read_file,
    "write_file": write_file,
    "execute_bash": execute_bash,
    "undo_last_file_change": undo_last_file_change,
    "manage_memory": manage_memory,
    "move_to_trash": move_to_trash,
    "set_phone_alarm": set_phone_alarm,
    "send_notification": send_notification,
    "schedule_notification": schedule_notification,
    "list_scheduled_notifications": list_scheduled_notifications,
    "create_watcher": create_watcher,
    "list_watchers": list_watchers,
    "cancel_watcher": cancel_watcher,
    "create_plan": create_plan,
    "update_plan_step": update_plan_step,
    "weather_check": weather_check,
    "http_request": http_request,
    "web_search": web_search
}

CONFIRM_REQUIRED_TOOLS = {"execute_bash"}

TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "list_directory",
            "description": "Lists all filenames within a specific directory path, restricted to the project root.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "The target folder directory path, relative to project root."}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Reads and returns text contents from a local file. A SINGLE CALL NEVER "
                "RETURNS MORE THAN 300 LINES, even if you request a larger explicit range -- "
                "the response will be capped and will tell you where to continue from. Small "
                "files (up to 300 lines) are returned in full in one call. For larger files, "
                "the response includes the file's true total_lines count and a showing_lines "
                "range; if total_lines is bigger than what showing_lines covers, call this "
                "again with start_line set to just after where the previous call left off to "
                "continue paging through it. Do not assume a large file ends where one page stops."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {"type": "string", "description": "Path to target file, relative to project root."},
                    "start_line": {"type": "integer", "description": "Optional. 1-indexed line number to start reading from, for paging through a large file."},
                    "end_line": {"type": "integer", "description": "Optional. 1-indexed line number to stop reading at (inclusive), for paging through a large file."}
                },
                "required": ["filepath"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Writes or overwrites a file inside the project root.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {"type": "string", "description": "Destination file path, relative to project root."},
                    "content": {"type": "string", "description": "Plaintext or source code content."}
                },
                "required": ["filepath", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "execute_bash",
            "description": "Executes a shell command in the current system working directory layout path tracker state context. Requires explicit confirmation. Use this for ANY request that needs a shell command run -- including network/security utilities like nmap, curl, ping, dig, etc, package installs, git operations, or running scripts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The shell command to run."}
                },
                "required": ["command"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "undo_last_file_change",
            "description": "Reverses the last text mutation applied on a code asset file by restoring its pre-alteration text values.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {"type": "string", "description": "Path target resource location matching structural changes file configuration to undo."}
                },
                "required": ["filepath"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_memory",
            "description": "Saves, recalls, or removes high-level structural notes, file patterns, architecture designs or systemic parameters persistently across execution streams.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["save", "recall", "delete_key"], "description": "Operation command selector execution flag choice parameter value."},
                    "key": {"type": "string", "description": "The semantic registry context token flag look-up index. Set as '*' with recall to summarize all insights."},
                    "value": {"type": "string", "description": "Detailed descriptive structural data to keep under reference index keys. Required only for 'save' actions."}
                },
                "required": ["action", "key"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "move_to_trash",
            "description": "Moves a target file safely into the hidden workspace trash folder directory to keep project files clean and tidy without risky permanent deletes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {"type": "string", "description": "The relative path matching the project asset file to move into the trash."}
                },
                "required": ["filepath"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "set_phone_alarm",
            "description": (
                "Generates a link that opens the user's native Android Clock app pre-filled with an alarm at the given "
                "time. Use this whenever the user asks to be reminded of something at a specific clock time, or asks "
                "for an alarm. This does NOT silently create the alarm -- for security, the user must tap the button "
                "this produces and confirm inside their Clock app themselves. Always tell the user to tap the button "
                "that appears to actually add it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "hour": {"type": "integer", "description": "Hour in 24-hour format (0-23)."},
                    "minute": {"type": "integer", "description": "Minute (0-59)."},
                    "label": {"type": "string", "description": "Short label/message for the alarm, e.g. 'Download the movie'."}
                },
                "required": ["hour", "minute"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "send_notification",
            "description": (
                "Sends a real Android system notification directly via Termux:API, bypassing the browser entirely -- "
                "no tab needs to stay open. Requires the Termux:API app to be installed on the phone and 'pkg install "
                "termux-api' run in Termux; if not set up, this returns a clear error explaining how to fix it. Prefer "
                "this over set_phone_alarm when the user just wants an immediate or simple alert rather than a full "
                "phone alarm with a ringtone."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Notification title."},
                    "content": {"type": "string", "description": "Notification body text."},
                    "priority": {"type": "string", "description": "One of: default, high, low, max, min."}
                },
                "required": ["title", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_notification",
            "description": (
                "Schedules a real Android notification to fire at a specific future time, via a background thread "
                "in this same Termux process -- does NOT require any browser tab to stay open, unlike a browser-based "
                "reminder. If the given time has already passed today, it's automatically scheduled for tomorrow. "
                "Use this whenever the user asks to be notified/reminded/alerted at a specific future time."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "hour": {"type": "integer", "description": "Hour in 24-hour format (0-23)."},
                    "minute": {"type": "integer", "description": "Minute (0-59)."},
                    "title": {"type": "string", "description": "Notification title."},
                    "content": {"type": "string", "description": "Notification body text."}
                },
                "required": ["hour", "minute", "title", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_scheduled_notifications",
            "description": "Lists notifications that have been scheduled and are still pending (not yet fired). Use this if the user asks what's scheduled.",
            "parameters": {
                "type": "object",
                "properties": {}
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "create_watcher",
            "description": (
                "Registers a background watcher that periodically checks something and sends a notification ONLY "
                "when it actually changes -- not on a fixed schedule regardless of content. Use this when the user "
                "wants to be alerted about a change/event rather than a simple timed reminder. watch_type options: "
                "'url_change' (notify when a webpage's content changes), 'url_up' (notify when a URL's up/down "
                "status changes), 'file_change' (notify when a file in the sandbox changes), 'log_pattern' (notify "
                "when new text matching a regex pattern is appended to a file)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "watch_type": {"type": "string", "description": "One of: url_change, url_up, file_change, log_pattern."},
                    "target": {"type": "string", "description": "The URL to check, or the file path (relative to project root) to watch."},
                    "check_interval_minutes": {"type": "number", "description": "How often to check, in minutes. Minimum effective interval is 0.5 (30 seconds)."},
                    "notify_title": {"type": "string", "description": "Title to use for the notification when a change is detected."},
                    "pattern": {"type": "string", "description": "Required only for log_pattern: a regex pattern to search for in newly-appended file content."}
                },
                "required": ["watch_type", "target", "check_interval_minutes", "notify_title"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_watchers",
            "description": "Lists all currently active watchers. Use this if the user asks what's being monitored.",
            "parameters": {
                "type": "object",
                "properties": {}
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_watcher",
            "description": "Cancels/deactivates an active watcher by its id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "watcher_id": {"type": "integer", "description": "The id of the watcher to cancel, from create_watcher or list_watchers."}
                },
                "required": ["watcher_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "create_plan",
            "description": (
                "Creates a visible, structured checklist for a complex multi-step task, shown directly to the user. "
                "Call this FIRST, before starting work, whenever a request clearly has several distinct stages (e.g. "
                "'set up a Flask project with a database, write tests, and add a README' has multiple stages). Don't "
                "use this for simple single-action requests."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short title for the overall task."},
                    "steps": {"type": "string", "description": "A JSON array of short step description strings, e.g. '[\\\"Set up project folder\\\", \\\"Write app.py\\\", \\\"Add tests\\\"]'."}
                },
                "required": ["title", "steps"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "update_plan_step",
            "description": "Updates one step's status in an existing plan. Call this as each step actually completes, so the user's visible checklist reflects real progress.",
            "parameters": {
                "type": "object",
                "properties": {
                    "plan_id": {"type": "integer", "description": "The plan id, from create_plan."},
                    "step_index": {"type": "integer", "description": "0-based index of the step to update."},
                    "status": {"type": "string", "description": "One of: pending, in_progress, done, skipped."}
                },
                "required": ["plan_id", "step_index", "status"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "weather_check",
            "description": "Looks up current weather conditions for a place name (city, region, etc.) using a free weather API. No API key required.",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {"type": "string", "description": "Place name to check weather for, e.g. 'Lagos' or 'Tokyo, Japan'."}
                },
                "required": ["location"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "http_request",
            "description": (
                "Makes an HTTP request (GET, POST, PUT, PATCH, DELETE, HEAD) to any URL. JSON responses are "
                "automatically parsed into structured data (returned in the 'json' field); other responses come back "
                "as raw text in 'body' (capped at 4000 characters). A non-2xx status code is reported as status='error' "
                "even though the request itself completed. Use 'save_to_file' to write the raw response directly to a "
                "file instead of returning it inline -- required for downloads, images, or any binary/large response."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "The full URL to request."},
                    "method": {"type": "string", "description": "HTTP method: GET, POST, PUT, PATCH, DELETE, or HEAD. Defaults to GET."},
                    "headers": {"type": "string", "description": "Optional JSON string of request headers, e.g. '{\\\"Authorization\\\": \\\"Bearer xyz\\\"}'."},
                    "body": {"type": "string", "description": "Optional request body as a JSON string (sent as JSON) or plain text, for POST/PUT/PATCH."},
                    "params": {"type": "string", "description": "Optional JSON string of query string parameters, e.g. '{\\\"page\\\": \\\"2\\\"}'."},
                    "timeout": {"type": "integer", "description": "Request timeout in seconds (1-60). Defaults to 15."},
                    "save_to_file": {"type": "string", "description": "Optional file path (relative to project root) to save the raw response body to, instead of returning it inline."}
                },
                "required": ["url"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Performs a real-time web search and returns top results as title/url/snippet entries. Automatically falls back across multiple providers (DuckDuckGo Instant Answer API, DuckDuckGo HTML, DuckDuckGo Lite, Bing, Startpage, Yandex, Mojeek) if one is rate-limited or unavailable. Use this whenever the user asks about current events, recent releases, prices, news, or anything that may require up-to-date information beyond your training data.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "The search query string."},
                    "max_results": {"type": "integer", "description": "Maximum number of results to return (default 5)."}
                },
                "required": ["query"]
            }
        }
    }
]

# -------------------------------------------------------------
# 🖥️ Enhanced Workspace Frontend
# -------------------------------------------------------------

HTML_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="en" data-theme="matrix">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Emmy Framework Workspace</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {
    --font: 'JetBrains Mono', ui-monospace, monospace;
    transition: all 0.2s ease;
  }

  /* Themes Configuration */
  [data-theme="matrix"] {
    --bg: #060907; --bg-raised: #0d120e; --border: #1a261c;
    --accent: #00ff41; --accent-dim: #0f7c28; --accent-glow: rgba(0, 255, 65, 0.15);
    --text: #aaffb8; --text-muted: #537559; --err: #ff4d4d; --ok: #4dff91;
  }
  [data-theme="amber"] {
    --bg: #0b0702; --bg-raised: #140e05; --border: #2b1c0a;
    --accent: #ffb000; --accent-dim: #996a00; --accent-glow: rgba(255, 176, 0, 0.15);
    --text: #ffebcc; --text-muted: #806640; --err: #ff5533; --ok: #ffb000;
  }
  [data-theme="dracula"] {
    --bg: #1e1e24; --bg-raised: #282a36; --border: #44475a;
    --accent: #bd93f9; --accent-dim: #6272a4; --accent-glow: rgba(189, 147, 249, 0.15);
    --text: #f8f8f2; --text-muted: #6272a4; --err: #ff5555; --ok: #50fa7b;
  }
  [data-theme="slate"] {
    --bg: #0f1115; --bg-raised: #161920; --border: #262c38;
    --accent: #38bdf8; --accent-dim: #0369a1; --accent-glow: rgba(56, 189, 248, 0.12);
    --text: #e2e8f0; --text-muted: #64748b; --err: #ef4444; --ok: #10b981;
  }
  [data-theme="light"] {
    --bg: #f7f8fa; --bg-raised: #ffffff; --border: #dfe3e8;
    --accent: #2563eb; --accent-dim: #93c5fd; --accent-glow: rgba(37, 99, 235, 0.10);
    --text: #1a1f29; --text-muted: #6b7280; --err: #dc2626; --ok: #16a34a;
  }

  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    height: 100vh; background: var(--bg); color: var(--text); font-family: var(--font);
    display: flex; flex-direction: column; overflow: hidden; font-size: 13px;
  }

  /* Top Control Navbar */
  .navbar {
    display: flex; align-items: center; justify-content: space-between;
    padding: 10px 16px; background: var(--bg-raised); border-bottom: 1px solid var(--border);
    z-index: 10; flex-shrink: 0; gap: 12px;
  }
  .nav-top-row { display: flex; align-items: center; gap: 14px; flex-shrink: 0; }
  .nav-identity { display: flex; align-items: center; gap: 10px; font-weight: 700; color: var(--accent); flex-shrink: 0; }
  .nav-controls { display: flex; align-items: center; gap: 12px; flex-grow: 1; justify-content: flex-end; }
  #history-toggle-btn { flex-shrink: 0; white-space: nowrap; }

  select, button {
    font-family: var(--font); background: var(--bg); color: var(--text);
    border: 1px solid var(--border); padding: 6px 12px; border-radius: 4px;
    font-size: 11px; cursor: pointer; transition: all 0.15s ease;
  }
  select:hover, button:hover:not(:disabled) {
    border-color: var(--accent); box-shadow: 0 0 8px var(--accent-glow);
  }
  button:active:not(:disabled) { transform: scale(0.96); }
  button:disabled { opacity: 0.4; cursor: not-allowed; }

  /* Interactive Banner Trigger */
  .collapsible-trigger {
    background: transparent; border: none; color: var(--text-muted); padding: 4px 8px;
    font-size: 11px; display: flex; align-items: center; gap: 4px; width: fit-content; margin: 6px auto -4px;
  }
  .collapsible-trigger:hover { color: var(--accent); }

  header.banner-area {
    padding: 12px 24px; border-bottom: 1px dashed var(--border); background: var(--bg);
    max-height: 140px; overflow: hidden; transition: all 0.25s cubic-bezier(0.4, 0, 0.2, 1);
  }
  header.banner-area.collapsed { max-height: 0; padding: 0 24px; border-bottom: none; opacity: 0; }
  header.banner-area pre { font-size: 8px; line-height: 1.1; color: var(--text-muted); margin-bottom: 4px; }

  /* Main Container: output stream on top, input dispatchboard pinned to the bottom */
  .workspace-layout { flex: 1; display: flex; flex-direction: column; min-height: 0; }
  .pane { display: flex; flex-direction: column; min-height: 0; background: var(--bg); }
  .pane:not(.pane-left) { order: 1; flex: 1; min-height: 0; }
  .pane-left {
    order: 2; flex: 0 0 auto; max-height: 42vh;
    border-right: none; border-top: 1px solid var(--border);
  }

  .pane-header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 10px 16px; background: var(--bg-raised); border-bottom: 1px solid var(--border);
    font-size: 11px; text-transform: uppercase; font-weight: 600; letter-spacing: 0.5px; color: var(--text-muted);
  }

  /* Live status pill in the stream header -- pulses gently while a turn is running */
  #status-text {
    display: inline-flex; align-items: center; gap: 6px; padding: 2px 8px; border-radius: 10px;
    transition: background 0.2s ease, color 0.2s ease;
  }
  #status-text.status-running {
    background: var(--accent-glow); color: var(--accent);
    animation: statusPulse 1.6s ease-in-out infinite;
  }
  #status-text .status-dot {
    width: 6px; height: 6px; border-radius: 50%; background: currentColor; flex-shrink: 0;
  }
  #status-text.status-running .status-dot { animation: dotPulse 1s ease-in-out infinite; }
  @keyframes statusPulse {
    0%, 100% { box-shadow: 0 0 0 0 var(--accent-glow); }
    50% { box-shadow: 0 0 0 4px transparent; }
  }
  @keyframes dotPulse {
    0%, 100% { opacity: 1; transform: scale(1); }
    50% { opacity: 0.35; transform: scale(0.7); }
  }

  /* Form / Input Control Zone */
  .input-wrapper { flex: 1; display: flex; flex-direction: column; padding: 16px; gap: 14px; min-height: 0; }
  .prompt-container { flex: 1; display: flex; flex-direction: column; position: relative; min-height: 0; }
  textarea {
    flex: 1; background: var(--bg-raised); border: 1px solid var(--border); border-radius: 6px;
    padding: 14px; color: var(--text); font-family: var(--font); font-size: 13px; line-height: 1.6;
    resize: none; outline: none; transition: border-color 0.15s ease, box-shadow 0.15s ease;
  }
  textarea:focus { border-color: var(--accent); box-shadow: inset 0 0 6px var(--accent-glow); }
  textarea:disabled { opacity: 0.55; }

  .dashboard-controls {
    display: flex; align-items: center; justify-content: space-between;
    padding: 12px 16px; background: var(--bg-raised); border-top: 1px solid var(--border); border-radius: 0 0 6px 6px; gap: 8px;
  }
  .key-pill { font-size: 10px; color: var(--text-muted); background: var(--bg); border: 1px solid var(--border); padding: 2px 6px; border-radius: 4px; white-space: nowrap; }

  /* Output Stream / Log Area */
  .terminal-stream { flex: 1; padding: 16px; overflow-y: auto; display: flex; flex-direction: column; gap: 12px; }
  .terminal-stream::-webkit-scrollbar { width: 6px; }
  .terminal-stream::-webkit-scrollbar-thumb { background: var(--border); border-radius: 3px; }

  /* Log block wrappers */
  .log-row {
    line-height: 1.5; font-size: 13px; white-space: pre-wrap; word-break: break-word;
    animation: rowFadeIn 0.25s ease-out;
  }
  @keyframes rowFadeIn {
    from { opacity: 0; transform: translateY(4px); }
    to   { opacity: 1; transform: translateY(0); }
  }

  /* Micro Badges */
  .badge {
    display: inline-block; padding: 2px 6px; font-size: 10px; font-weight: 700; border-radius: 3px;
    margin-right: 8px; text-transform: uppercase; letter-spacing: 0.5px;
  }
  .badge-system { background: var(--border); color: var(--text-muted); }
  .badge-turn   { background: var(--accent-glow); color: var(--accent); border: 1px solid var(--accent-dim); }
  .badge-tool   { background: rgba(77, 255, 145, 0.1); color: var(--ok); border: 1px solid rgba(77, 255, 145, 0.3); }
  .badge-error  { background: rgba(255, 77, 77, 0.1); color: var(--err); border: 1px solid var(--err); }
  .badge-done   { background: var(--accent); color: var(--bg); }
  .badge-provider { background: transparent; color: var(--text-muted); border: 1px dashed var(--border); }

  /* Thinking indicator row shown while waiting on a provider response */
  .thinking-row { display: flex; align-items: center; gap: 8px; color: var(--text-muted); }
  .thinking-label { display: inline-flex; align-items: center; gap: 2px; }
  .thinking-dot {
    width: 4px; height: 4px; border-radius: 50%; background: var(--text-muted);
    animation: thinkingBounce 1.2s ease-in-out infinite;
  }
  .thinking-dot:nth-child(2) { animation-delay: 0.15s; }
  .thinking-dot:nth-child(3) { animation-delay: 0.3s; }
  @keyframes thinkingBounce {
    0%, 80%, 100% { transform: translateY(0); opacity: 0.4; }
    40% { transform: translateY(-3px); opacity: 1; }
  }
  .thinking-elapsed { font-size: 10px; color: var(--text-muted); border: 1px solid var(--border); padding: 1px 6px; border-radius: 8px; }

  /* Collapsible Interactive Tool Details */
  details.tool-card {
    background: var(--bg-raised); border: 1px solid var(--border); border-radius: 6px; margin: 6px 0; overflow: hidden;
  }
  details.tool-card summary {
    padding: 10px 14px; background: rgba(255,255,255,0.01); border-bottom: 1px solid transparent;
    cursor: pointer; font-weight: 500; display: flex; justify-content: space-between; align-items: center;
  }
  details.tool-card[open] summary { border-bottom-color: var(--border); }

  .details-content { padding: 12px 14px; display: flex; flex-direction: column; gap: 8px; font-size: 12px; }
  .sub-label { font-size: 10px; text-transform: uppercase; color: var(--text-muted); font-weight: 600; margin-bottom: 2px; }
  pre.code-block {
    background: var(--bg); border: 1px solid var(--border); border-radius: 4px; padding: 8px 60px 8px 12px;
    overflow-x: auto; color: var(--text-muted); position: relative; tab-size: 2; -moz-tab-size: 2;
  }

  /* Action utilities */
  .copy-btn {
    position: absolute; right: 6px; top: 6px; background: var(--bg-raised); border: 1px solid var(--border);
    color: var(--text-muted); padding: 2px 6px; font-size: 9px; border-radius: 3px;
  }
  .copy-btn:hover { color: var(--accent); border-color: var(--accent); }

  /* Terminal-style code blocks inside the AI's final response (fenced code from the model) */
  .terminal-code-block {
    margin: 10px 0; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; background: var(--bg);
  }
  .terminal-code-header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 6px 10px; background: var(--bg-raised); border-bottom: 1px solid var(--border);
    font-size: 10px; text-transform: uppercase; letter-spacing: 0.5px; color: var(--text-muted);
  }
  .terminal-code-lang { color: var(--accent); font-weight: 700; }
  .terminal-code-copy-btn {
    background: var(--bg); border: 1px solid var(--border); color: var(--text-muted);
    padding: 2px 8px; font-size: 9px; border-radius: 3px;
  }
  .terminal-code-copy-btn:hover { color: var(--accent); border-color: var(--accent); }
  .terminal-code-block pre {
    margin: 0; padding: 12px 14px; overflow-x: auto; color: var(--text);
    font-size: 12.5px; line-height: 1.5; white-space: pre; tab-size: 2; -moz-tab-size: 2;
  }
  .terminal-code-preview-btn {
    background: var(--bg); border: 1px solid var(--border); color: var(--text-muted);
    padding: 2px 8px; font-size: 9px; border-radius: 3px; margin-right: 6px;
  }
  .terminal-code-preview-btn:hover { color: var(--accent); border-color: var(--accent); }
  .terminal-code-preview-btn.active { color: var(--bg); background: var(--accent); border-color: var(--accent); }
  .terminal-code-preview-frame-wrap { display: none; border-top: 1px solid var(--border); }
  .terminal-code-preview-frame-wrap iframe {
    width: 100%; height: 420px; border: none; display: block; background: #ffffff;
  }
  .response-text-segment { white-space: pre-wrap; word-break: break-word; line-height: 1.6; }

  /* Interactive Diffs styling */
  .diff-addition { color: var(--ok); background: rgba(77, 255, 145, 0.04); display: block; }
  .diff-deletion { color: var(--err); background: rgba(255, 77, 77, 0.04); display: block; }

  /* Alarm intent card -- shown when set_phone_alarm produces a tappable link */
  .alarm-intent-card {
    margin-top: 6px; padding: 12px 14px; border: 1px solid var(--accent-dim);
    border-radius: 6px; background: var(--accent-glow);
  }
  .alarm-set-btn {
    display: inline-block; padding: 10px 16px; border-radius: 6px;
    background: var(--accent); color: var(--bg); font-weight: 700; font-size: 12px;
    text-decoration: none; text-align: center;
  }
  .alarm-set-btn:hover { opacity: 0.9; }

  /* Modal Prompt Approvals */
  .confirmation-dialog {
    margin: 8px 0; padding: 14px; border: 1px solid var(--err); border-radius: 6px;
    background: rgba(255, 77, 77, 0.03); box-shadow: 0 4px 12px rgba(0,0,0,0.2);
  }
  .dialog-banner { font-weight: 700; color: var(--err); font-size: 11px; text-transform: uppercase; margin-bottom: 6px; }
  .action-row { display: flex; gap: 8px; margin-top: 10px; }
  .btn-allow { border-color: var(--ok); color: var(--ok); }
  .btn-allow:hover { background: rgba(77,255,145,0.08); }
  .btn-deny { border-color: var(--err); color: var(--err); }
  .btn-deny:hover { background: rgba(255,77,77,0.08); }

  /* Preview grid for newly loaded attachments */
  .attachment-preview-box {
    display: none; flex-wrap: wrap; gap: 8px; padding: 10px 14px;
    background: var(--bg-raised); border-left: 1px solid var(--border);
    border-right: 1px solid var(--border); border-top: 1px dashed var(--border);
  }

  /* Toast notifications -- surfaced for errors/important events so they aren't
     buried in the scrolling log on a small mobile screen */
  .toast-stack {
    position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%);
    display: flex; flex-direction: column; gap: 8px; z-index: 300; align-items: center;
    width: 100%; padding: 0 16px; pointer-events: none;
  }
  .toast {
    pointer-events: auto; max-width: 420px; width: 100%;
    background: var(--bg-raised); border: 1px solid var(--err); color: var(--text);
    padding: 10px 14px; border-radius: 8px; font-size: 12px; line-height: 1.4;
    box-shadow: 0 6px 20px rgba(0,0,0,0.35);
    opacity: 0; transform: translateY(12px); transition: opacity 0.25s ease, transform 0.25s ease;
    display: flex; align-items: flex-start; gap: 8px;
  }
  .toast.show { opacity: 1; transform: translateY(0); }
  .toast.toast-info { border-color: var(--accent-dim); }
  .toast.toast-ok { border-color: var(--ok); }
  .toast-icon { flex-shrink: 0; font-size: 13px; }
  .toast-close { margin-left: auto; background: none; border: none; color: var(--text-muted); padding: 0 2px; font-size: 12px; }
  .toast-close:hover { color: var(--err); border: none; box-shadow: none; }

  /* Scroll-to-latest floating action button -- fixed to the viewport corner,
     mirrors the pattern used in the Claude app. Hidden by default; only
     revealed once the person has scrolled away from the newest content. */
  .scroll-bottom-btn {
    position: fixed; right: 18px; bottom: 18px; z-index: 250;
    width: 32px; height: 32px; border-radius: 50%;
    background: var(--bg-raised); border: 1px solid var(--border); color: var(--accent);
    display: flex; align-items: center; justify-content: center; padding: 0;
    box-shadow: 0 4px 14px rgba(0,0,0,0.35);
    opacity: 0; transform: translateY(8px) scale(0.9); pointer-events: none;
    transition: opacity 0.2s ease, transform 0.2s ease, border-color 0.15s ease, box-shadow 0.15s ease;
  }
  .scroll-bottom-btn.visible { opacity: 0.55; transform: translateY(0) scale(1); pointer-events: auto; }
  .scroll-bottom-btn.visible:hover { opacity: 1; }
  .scroll-bottom-btn:hover { border-color: var(--accent); box-shadow: 0 4px 18px var(--accent-glow); }
  .scroll-bottom-btn svg { width: 14px; height: 14px; }

  /* History Panel: slide-in sidebar listing persisted past chat/task sessions */
  .history-overlay {
    display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.5);
    z-index: 100;
  }
  .history-overlay.open { display: block; }
  .history-panel {
    position: fixed; top: 0; left: 0; height: 100%; width: 320px; max-width: 85vw;
    background: var(--bg-raised); border-right: 1px solid var(--border);
    transform: translateX(-100%); transition: transform 0.25s ease;
    display: flex; flex-direction: column; z-index: 101;
  }
  .history-overlay.open .history-panel { transform: translateX(0); }
  .history-panel-header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 14px 16px; border-bottom: 1px solid var(--border);
    font-size: 12px; text-transform: uppercase; font-weight: 700; color: var(--accent);
  }
  .history-panel-close { background: transparent; border: none; color: var(--text-muted); font-size: 16px; padding: 2px 8px; }
  .history-panel-close:hover { color: var(--err); border: none; box-shadow: none; }
  .history-panel-list { flex: 1; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 6px; }
  .history-panel-empty { padding: 20px 14px; color: var(--text-muted); font-size: 12px; text-align: center; }
  .history-item {
    display: flex; align-items: flex-start; justify-content: space-between; gap: 8px;
    padding: 10px 12px; background: var(--bg); border: 1px solid var(--border); border-radius: 6px;
    cursor: pointer;
  }
  .history-item:hover { border-color: var(--accent); box-shadow: 0 0 8px var(--accent-glow); }
  .history-item-main { display: flex; flex-direction: column; gap: 4px; min-width: 0; flex: 1; }
  .history-item-title { font-size: 12px; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .history-item-meta { font-size: 10px; color: var(--text-muted); display: flex; align-items: center; gap: 6px; }
  .history-item-status { padding: 1px 6px; border-radius: 3px; text-transform: uppercase; font-weight: 700; font-size: 9px; }
  .history-item-status.completed { background: rgba(77,255,145,0.1); color: var(--ok); }
  .history-item-status.running { background: var(--accent-glow); color: var(--accent); }
  .history-item-status.stopped, .history-item-status.error, .history-item-status.max_turns_reached {
    background: rgba(255,77,77,0.1); color: var(--err);
  }
  .history-item-delete { background: transparent; border: none; color: var(--text-muted); font-size: 14px; padding: 2px 6px; flex-shrink: 0; }
  .history-item-delete:hover { color: var(--err); border: none; box-shadow: none; }
  .history-panel-footer { padding: 10px 16px; border-top: 1px solid var(--border); }
  .history-panel-footer button { width: 100%; }

  /* 📱 ULTRA MOBILE RESPONSIVE QUERIES */
  @media (max-width: 768px) {
    body {
      height: auto;
      overflow-y: auto;
    }
    .navbar {
      flex-direction: column;
      align-items: flex-start;
      padding: 12px;
      gap: 10px;
    }
    .nav-top-row {
      width: 100%;
      justify-content: space-between;
    }
    #history-toggle-btn {
      font-size: 11px;
      padding: 6px 12px;
    }
    .nav-controls {
      width: 100%;
      justify-content: space-between;
      gap: 8px;
    }
    .nav-controls select {
      flex: 1;
      width: 50%;
      min-width: 0;
      font-size: 11px;
      padding: 8px;
    }
    .workspace-layout {
      height: auto;
    }
    .pane:not(.pane-left) {
      height: auto;
      min-height: 350px;
    }
    .pane-left {
      max-height: 34vh;
    }
    textarea {
      min-height: 90px;
    }
    .dashboard-controls {
      flex-direction: column;
      align-items: stretch;
      gap: 12px;
      padding: 12px;
    }
    .dashboard-controls div {
      display: flex;
      width: 100%;
      gap: 8px;
    }
    .dashboard-controls button {
      flex: 1;
      padding: 10px;
      font-size: 12px;
      text-align: center;
    }
    .key-pill {
      display: none;
    }
    .terminal-stream {
      height: auto;
      min-height: 350px;
      overflow-y: visible;
    }
    header.banner-area pre {
      display: none;
    }
    header.banner-area {
      padding: 10px 14px;
    }
    .toast-stack { bottom: 10px; }
  }
</style>
</head>
<body>

  <!-- App Header Bar Controls -->
  <nav class="navbar">
    <div class="nav-top-row">
      <div class="nav-identity">
        <span>⚙️ EMMY // FRAMEWORK</span>
      </div>
      <button id="history-toggle-btn" onclick="openHistoryPanel()" title="View past chat/task history">🕘 History</button>
    </div>
    <div class="nav-controls">
      <select id="theme-select" onchange="changeTheme(this.value)">
        <option value="matrix">Matrix Green</option>
        <option value="amber">Cyber Amber</option>
        <option value="dracula">Dracula Purple</option>
        <option value="slate">Slate Minimalist</option>
        <option value="light">Light Mode</option>
      </select>
      <select id="model-select">
        <option value="auto">Auto Orchestrator</option>
        <option value="sambanova">Force: SambaNova Llama3.3</option>
        <option value="groq_primary">Force: Primary Llama3.3</option>
        <option value="groq_fallback">Force: Fallback GPT-OSS</option>
        <option value="groq_secondary">Force: Secondary Llama3.1-8B</option>
        <option value="cerebras">Force: Cerebras Gemma</option>
        <option value="cerebras_secondary">Force: Cerebras GPT-OSS-120B</option>
        <option value="cerebras_tertiary">Force: Cerebras GLM-4.7</option>
        <option value="mistral">Force: Mistral AI</option>
        <option value="openrouter">Force: OpenRouter (Free)</option>
        <option value="github_models">Force: GitHub Models (Free)</option>
        <option value="gemini">Force: Google Gemini</option>

      </select>
    </div>
  </nav>

  <!-- History Panel: browsable list of persisted past chat/task sessions -->
  <div id="history-overlay" class="history-overlay" onclick="if(event.target === this) closeHistoryPanel();">
    <aside class="history-panel">
      <div class="history-panel-header">
        <span>// Task History</span>
        <button class="history-panel-close" onclick="closeHistoryPanel()" title="Close">&times;</button>
      </div>
      <div id="history-panel-list" class="history-panel-list">
        <div class="history-panel-empty">Loading history...</div>
      </div>
      <div class="history-panel-footer">
        <button onclick="closeHistoryPanel()">Close</button>
      </div>
    </aside>
  </div>

  <!-- Collapsible Framework Identification Panel -->
  <button class="collapsible-trigger" onclick="toggleHeader()">
    <span id="trigger-arrow">▴</span> System Diagnostics Banner
  </button>
  <header id="diag-banner" class="banner-area">
<pre>
 _______  __   __  __   __  __   __ ___    ______
|       ||  |_|  ||  |_|  ||  |_|  |   |  |      |
|    ___||       ||       ||       |   |  |  _    |
|   |___ |       ||       ||       |   |  | | |   |
|    ___||       ||       ||       |   |  | |_|   |
|   |___ | ||_|| ||   _   ||   _   |___|  |       |
|_______||_|   |_||__| |__||__| |__|      |____мед|
</pre>
    <div style="font-size:11px; color:var(--text-muted);">
      Active Project Boundary: <span style="color:var(--text)">Local Workspace Sandbox</span> | Fallback: Active (10s/provider)
    </div>
  </header>

  <!-- Interactive Grid Split -->
  <main class="workspace-layout">

    <!-- Workspace Left: Controls and Inputs -->
    <section class="pane pane-left">
      <div class="pane-header">
        <span>// Task Dispatchboard</span>
      </div>
      <div class="input-wrapper">
        <div class="prompt-container">
          <textarea id="prompt" placeholder="Provide raw pipeline commands or agent goals..."></textarea>
          <!-- Attachment Previews display block -->
          <div id="upload-preview-container" class="attachment-preview-box"></div>
        </div>
        <div class="dashboard-controls">
          <span class="key-pill">Ctrl + Enter to trigger</span>
          <div>
            <button id="upload-trigger-btn" style="border-color: var(--accent); color: var(--accent); font-weight: bold; font-size: 14px;" onclick="triggerFileInput()" title="Upload Image / Document">+</button>
            <input type="file" id="file-input" style="display:none;" multiple onchange="handleFileSelection(event)" />
            <button id="clear-btn" onclick="clearHistory()">Clear History</button>
            <button id="stop-btn" style="border-color:var(--err); color:var(--err); display:none;" onclick="requestStop()">Stop Execution</button>
            <button id="run-btn" style="border-color:var(--accent);" onclick="dispatchAgent()">Execute Pipeline</button>
          </div>
        </div>
      </div>
    </section>

    <!-- Workspace Right: Output and Log Streams -->
    <section class="pane">
      <div class="pane-header">
        <span>// Agent Engine Stream</span>
        <span id="status-text"><span class="status-dot"></span><span id="status-text-label">IDLE</span></span>
      </div>
      <div id="console-logs" class="terminal-stream">
        <div class="log-row"><span class="badge badge-system">System</span>Core layer compiled. Sandbox jail instantiated. Awaiting sequence...</div>
      </div>
    </section>

  </main>

  <!-- Toast notification stack -->
  <div id="toast-stack" class="toast-stack"></div>

  <!-- Scroll-to-latest floating action button -->
  <button id="scroll-bottom-btn" class="scroll-bottom-btn" title="Scroll to latest" aria-label="Scroll to latest message">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
      <polyline points="6 9 12 15 18 9"></polyline>
    </svg>
  </button>

<script>
  const promptInput  = document.getElementById('prompt');
  const runBtn       = document.getElementById('run-btn');
  const clearBtn     = document.getElementById('clear-btn');
  const stopBtn      = document.getElementById('stop-btn');
  const uploadBtn    = document.getElementById('upload-trigger-btn');
  const modelSelect  = document.getElementById('model-select');
  const consoleLogs  = document.getElementById('console-logs');
  const statusText   = document.getElementById('status-text');
  const statusLabel  = document.getElementById('status-text-label');
  const previewContainer = document.getElementById('upload-preview-container');
  const toastStack   = document.getElementById('toast-stack');
  const scrollBottomBtn = document.getElementById('scroll-bottom-btn');

  const INITIAL_WELCOME = '<div class="log-row"><span class="badge badge-system">System</span>Core layer compiled. Sandbox jail instantiated. Awaiting sequence...</div>';
  const MAX_TURNS = 30;
  const STORAGE_KEY = "emmy_session_v2";
  const PROVIDER_TIMEOUT_SECONDS = 10;

  let currentMessages = [];
  let uploadedFilesList = [];
  let turnCounter = 0;
  let stopRequested = false;
  let abortController = null;
  let currentSessionId = null;
  let currentSessionTitle = "";
  const responseRawTextStore = {};

  // --- Toast notifications ------------------------------------------------
  function showToast(message, kind) {
    kind = kind || 'error';
    const el = document.createElement('div');
    el.className = 'toast' + (kind === 'error' ? '' : kind === 'ok' ? ' toast-ok' : ' toast-info');
    const icon = kind === 'error' ? '⚠️' : kind === 'ok' ? '✅' : 'ℹ️';
    el.innerHTML = `<span class="toast-icon">${icon}</span><span style="flex:1;">${escapeHtml(message)}</span><button class="toast-close" title="Dismiss">&times;</button>`;
    toastStack.appendChild(el);
    requestAnimationFrame(() => el.classList.add('show'));

    const dismiss = () => {
      el.classList.remove('show');
      setTimeout(() => el.remove(), 250);
    };
    el.querySelector('.toast-close').addEventListener('click', dismiss);
    setTimeout(dismiss, 5000);
  }

  // --- Live status pill ----------------------------------------------------
  function setStatus(label, running) {
    statusLabel.innerText = label;
    statusText.classList.toggle('status-running', !!running);
  }

  promptInput.addEventListener('keydown', (e) => {
    if (e.ctrlKey && e.key === 'Enter') dispatchAgent();
  });

  // On mobile, tapping the textarea opens the on-screen keyboard but the browser
  // doesn't always scroll the focused element into view on its own -- typing used
  // to accidentally trigger a reflow that fixed it, but a bare tap didn't. This
  // explicitly scrolls the box into view on focus, with a short delay so it runs
  // after the keyboard has finished animating open (otherwise scrollIntoView fires
  // too early and the keyboard covers the box again).
  function scrollPromptIntoView() {
    promptInput.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
  promptInput.addEventListener('focus', () => {
    setTimeout(scrollPromptIntoView, 300);
  });
  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', () => {
      if (document.activeElement === promptInput) {
        scrollPromptIntoView();
      }
    });
  }

  function changeTheme(themeName) {
    document.documentElement.setAttribute('data-theme', themeName);
    localStorage.setItem('emmy_theme', themeName);
  }

  (function initPrefs() {
    const activeTheme = localStorage.getItem('emmy_theme') || 'matrix';
    document.getElementById('theme-select').value = activeTheme;
    changeTheme(activeTheme);
  })();

  function toggleHeader() {
    const banner = document.getElementById('diag-banner');
    const arrow = document.getElementById('trigger-arrow');
    banner.classList.toggle('collapsed');
    arrow.innerText = banner.classList.contains('collapsed') ? '▾' : '▴';
  }

  function appendLog(html) {
    consoleLogs.insertAdjacentHTML('beforeend', html.replace(/>\s+</g, '><').trim());
    if(window.innerWidth > 768) {
        consoleLogs.scrollTop = consoleLogs.scrollHeight;
    } else {
        window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' });
    }
    updateScrollButtonVisibility();
  }

  // --- Scroll-to-latest floating button --------------------------------
  // Desktop scrolls inside the console-logs pane itself; mobile scrolls the
  // whole page (see the mobile media query). Both paths are handled so the
  // button behaves correctly at any screen size.
  const SCROLL_BOTTOM_THRESHOLD = 80;

  function isNearBottom() {
    if (window.innerWidth > 768) {
      return consoleLogs.scrollHeight - consoleLogs.scrollTop - consoleLogs.clientHeight < SCROLL_BOTTOM_THRESHOLD;
    }
    return document.documentElement.scrollHeight - window.scrollY - window.innerHeight < SCROLL_BOTTOM_THRESHOLD;
  }

  function updateScrollButtonVisibility() {
    scrollBottomBtn.classList.toggle('visible', !isNearBottom());
  }

  function scrollChatToBottom() {
    if (window.innerWidth > 768) {
      consoleLogs.scrollTo({ top: consoleLogs.scrollHeight, behavior: 'smooth' });
    } else {
      window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' });
    }
  }

  scrollBottomBtn.addEventListener('click', scrollChatToBottom);
  consoleLogs.addEventListener('scroll', updateScrollButtonVisibility);
  window.addEventListener('scroll', updateScrollButtonVisibility);
  window.addEventListener('resize', updateScrollButtonVisibility);
  updateScrollButtonVisibility();

  function escapeHtml(str) {
    return String(str).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function copyToClipboard(btn, textElementId) {
    const text = document.getElementById(textElementId).innerText;
    navigator.clipboard.writeText(text).then(() => {
      const orig = btn.innerText;
      btn.innerText = "COPIED";
      setTimeout(() => btn.innerText = orig, 1200);
    });
  }

  function copyFullResponse(btn, blockId) {
    const text = responseRawTextStore[blockId] || '';
    navigator.clipboard.writeText(text).then(() => {
      const orig = btn.innerText;
      btn.innerText = "COPIED";
      setTimeout(() => btn.innerText = orig, 1200);
    });
  }

  function toggleCodePreview(btn, codeBlockId) {
    const codeEl = document.getElementById(codeBlockId);
    const previewWrap = document.getElementById(codeBlockId + '-preview');
    if (!codeEl || !previewWrap) return;

    const showingPreview = previewWrap.style.display === 'block';
    if (showingPreview) {
      previewWrap.style.display = 'none';
      codeEl.style.display = 'block';
      btn.textContent = 'PREVIEW';
      btn.classList.remove('active');
    } else {
      const iframe = previewWrap.querySelector('iframe');
      if (iframe && !iframe.dataset.loaded) {
        iframe.srcdoc = codeBlockContentStore[codeBlockId] || '';
        iframe.dataset.loaded = '1';
      }
      codeEl.style.display = 'none';
      previewWrap.style.display = 'block';
      btn.textContent = 'CODE';
      btn.classList.add('active');
    }
  }

  const codeBlockContentStore = {};

  function renderResponseWithCodeBlocks(rawText) {
    const fencePattern = /```([\w+-]*)\n?([\s\S]*?)```/g;
    let html = "";
    let lastIndex = 0;
    let match;

    while ((match = fencePattern.exec(rawText)) !== null) {
      const plainSegment = rawText.slice(lastIndex, match.index);
      if (plainSegment.trim().length > 0) {
        html += `<div class="response-text-segment">${escapeHtml(plainSegment.trim())}</div>`;
      }

      const lang = (match[1] || "code").trim() || "code";
      const codeContent = match[2].replace(/^\n+/, "").replace(/\n+$/, "");
      if (codeContent.trim().length === 0) {
        lastIndex = fencePattern.lastIndex;
        continue;
      }
      const codeBlockId = 'termcode-' + Math.random().toString(36).substring(2, 9);

      const isHtml = /^html?$/i.test(lang) || /^\s*(<!doctype html|<html[\s>])/i.test(codeContent);
      codeBlockContentStore[codeBlockId] = codeContent;

      const previewButtonHtml = isHtml
        ? `<button class="terminal-code-preview-btn" id="${codeBlockId}-btn" onclick="toggleCodePreview(this, '${codeBlockId}')">PREVIEW</button>`
        : '';
      const previewFrameHtml = isHtml
        ? `<div class="terminal-code-preview-frame-wrap" id="${codeBlockId}-preview"><iframe sandbox="allow-scripts allow-modals allow-forms" title="HTML preview"></iframe></div>`
        : '';

      html += `
        <div class="terminal-code-block">
          <div class="terminal-code-header">
            <span class="terminal-code-lang">${escapeHtml(lang)}</span>
            <div>${previewButtonHtml}<button class="terminal-code-copy-btn" onclick="copyToClipboard(this, '${codeBlockId}')">COPY</button></div>
          </div>
          <pre id="${codeBlockId}">${escapeHtml(codeContent)}</pre>
          ${previewFrameHtml}
        </div>
      `;

      lastIndex = fencePattern.lastIndex;
    }

    const trailingSegment = rawText.slice(lastIndex);
    if (trailingSegment.trim().length > 0) {
      html += `<div class="response-text-segment">${escapeHtml(trailingSegment.trim())}</div>`;
    }

    return html || `<div class="response-text-segment">${escapeHtml(rawText)}</div>`;
  }

  function buildArgsPreview(args) {
    if (!args || typeof args !== "object") return "";
    return Object.entries(args).map(([k, v]) => {
      let valStr = typeof v === 'string' ? v : JSON.stringify(v);
      if (valStr.length > 25) valStr = valStr.slice(0, 25) + '...';
      return `${k}: "${valStr}"`;
    }).join(', ');
  }

  function renderToolBlock(call) {
    const preview = buildArgsPreview(call.arguments);
    const escapedArgs = escapeHtml(JSON.stringify(call.arguments, null, 2));
    const escapedResult = escapeHtml(call.tool_result);
    const blockId = 'code-' + Math.random().toString(36).substring(2, 9);

    let diffMarkup = "";
    let alarmMarkup = "";
    let autoOpenAttr = "";
    try {
      const parsed = JSON.parse(call.tool_result);
      if (parsed && parsed.diff) {
        const structuralDiff = parsed.diff.split('\n').map(line => {
          const content = escapeHtml(line);
          if (line.startsWith('+') && !line.startsWith('+++')) return `<span class="diff-addition">${content}</span>`;
          if (line.startsWith('-') && !line.startsWith('---')) return `<span class="diff-deletion">${content}</span>`;
          return content;
        }).join('\n');
        diffMarkup = `<div class="sub-label">Unified Structural Diff</div><pre class="code-block">${structuralDiff}</pre>`;
      }
      if (parsed && parsed.type === "alarm_intent" && parsed.url) {
        // Auto-expand this card -- an alarm the person needs to actually tap to
        // confirm shouldn't be hidden behind a collapsed disclosure by default.
        autoOpenAttr = "open";
        const timeLabel = String(parsed.hour).padStart(2, '0') + ':' + String(parsed.minute).padStart(2, '0');
        alarmMarkup = `
          <div class="alarm-intent-card">
            <div class="sub-label">⏰ Alarm Ready -- Tap To Confirm</div>
            <div style="margin-bottom:10px;">${escapeHtml(parsed.message || 'Tap the button to add this alarm to your Clock app.')}</div>
            <a class="alarm-set-btn" href="${escapeHtml(parsed.url)}">⏰ Add ${timeLabel} Alarm to Clock App</a>
          </div>
        `;
      }
      if (parsed && parsed.type === "plan" && Array.isArray(parsed.steps)) {
        autoOpenAttr = "open";
        const STATUS_ICONS = { pending: '⬜', in_progress: '🔄', done: '✅', skipped: '⏭️' };
        const stepsHtml = parsed.steps.map((step, i) => `
          <div style="display:flex; align-items:flex-start; gap:8px; padding:4px 0;">
            <span>${STATUS_ICONS[step.status] || '⬜'}</span>
            <span style="flex:1; ${step.status === 'done' ? 'text-decoration:line-through; opacity:0.6;' : ''}">${escapeHtml(step.text)}</span>
          </div>
        `).join('');
        alarmMarkup = `
          <div class="alarm-intent-card">
            <div class="sub-label">📋 Plan${parsed.title ? ': ' + escapeHtml(parsed.title) : ''}</div>
            ${stepsHtml}
          </div>
        `;
      }
    } catch(e) {}

    const payload = `
      <details class="tool-card" ${autoOpenAttr}>
        <summary>
          <span><span class="badge badge-tool">Tool</span>${call.tool_name}(${escapeHtml(preview)})</span>
        </summary>
        <div class="details-content">
          <div class="sub-label">Invocation Arguments</div>
          <pre class="code-block" id="args-${blockId}"><button class="copy-btn" onclick="copyToClipboard(this, 'args-${blockId}')">COPY</button>${escapedArgs}</pre>
          <div class="sub-label">Execution Result</div>
          <pre class="code-block" id="res-${blockId}"><button class="copy-btn" onclick="copyToClipboard(this, 'res-${blockId}')">COPY</button>${escapedResult}</pre>

          ${diffMarkup}
          ${alarmMarkup}
        </div>
      </details>
    `;
    appendLog(payload);
  }

  function setupBashConfirmation(call) {
    return new Promise((resolve) => {
      const boxId = 'confirm-' + call.tool_call_id;
      const entry = `
        <div class="confirmation-dialog" id="${boxId}">
          <div class="dialog-banner">⚠️ Protected Action Target Execution Required</div>
          <div style="font-size:12px; margin-bottom:8px;">Subprocess Request:</div>
          <pre class="code-block" style="color:var(--text);">${escapeHtml(call.arguments.command || '')}</pre>
          <div class="action-row">
            <button class="btn-allow" type="button">Authorize Execution</button>
            <button class="btn-deny" type="button">Reject Action</button>
          </div>
        </div>
      `;
      appendLog(entry);
      const target = document.getElementById(boxId);
      target.querySelector('.btn-allow').addEventListener('click', () => { target.remove(); resolve(true); });
      target.querySelector('.btn-deny').addEventListener('click', () => { target.remove(); resolve(false); });
    });
  }

  async function resolvePendingCalls(pendingCalls) {
    const completed = [];
    for (const call of pendingCalls) {
      const approved = await setupBashConfirmation(call);
      appendLog(`<div class="log-row"><span class="badge badge-system">System</span> Bash authorization requirement: <b>${approved ? 'AUTHORIZED' : 'DENIED'}</b></div>`);

      let toolResult;
      try {
        const response = await fetch('/agent/execute_pending', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            tool_call_id: call.tool_call_id, approved: approved
          })
        });
        const data = await response.json();
        toolResult = data.tool_result;
      } catch (err) {
        toolResult = JSON.stringify({ status: "error", message: `Network request dispatch failure: ${err.message}` });
      }

      renderToolBlock({ tool_call_id: call.tool_call_id, tool_name: call.tool_name, arguments: call.arguments, tool_result: toolResult });
      completed.push({ tool_call_id: call.tool_call_id, tool_name: call.tool_name, tool_result: toolResult });
    }
    return completed;
  }

  // --- Thinking indicator: a live row with bouncing dots + an elapsed-time
  // badge, shown while waiting on /agent/step. Removed once the turn resolves,
  // so the wait is never a silent, unexplained pause. ---------------------
  let thinkingTimer = null;
  let thinkingStartedAt = null;

  function showThinkingRow(turnNum) {
    const rowId = 'thinking-' + turnNum + '-' + Date.now();
    thinkingStartedAt = Date.now();
    appendLog(`
      <div class="log-row thinking-row" id="${rowId}">
        <span class="badge badge-turn">Turn ${turnNum}</span>
        <span class="thinking-label">Thinking<span class="thinking-dot"></span><span class="thinking-dot"></span><span class="thinking-dot"></span></span>
        <span class="thinking-elapsed" id="${rowId}-elapsed">0.0s</span>
      </div>
    `);
    const elapsedEl = document.getElementById(rowId + '-elapsed');
    thinkingTimer = setInterval(() => {
      if (!elapsedEl) return;
      const secs = ((Date.now() - thinkingStartedAt) / 1000).toFixed(1);
      elapsedEl.innerText = secs + 's';
      // Gentle nudge once we cross a single provider's timeout window, so the
      // person understands a fallback hop is likely happening rather than a freeze.
      if (Number(secs) > PROVIDER_TIMEOUT_SECONDS && Number(secs) < PROVIDER_TIMEOUT_SECONDS + 0.3) {
        elapsedEl.title = 'Past the per-provider timeout -- falling back to the next provider now.';
      }
    }, 100);
    return rowId;
  }

  function removeThinkingRow(rowId) {
    if (thinkingTimer) { clearInterval(thinkingTimer); thinkingTimer = null; }
    const row = document.getElementById(rowId);
    if (row) row.remove();
  }

  async function runLoop() {
    stopRequested = false;

    while (!stopRequested && turnCounter < MAX_TURNS) {
      turnCounter++;
      setStatus(`RUNNING (${turnCounter}/${MAX_TURNS})`, true);
      const thinkingRowId = showThinkingRow(turnCounter);

      abortController = new AbortController();
      let data;

      try {
        const response = await fetch('/agent/step', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            messages: currentMessages, turn: turnCounter, preferred_model: modelSelect.value, session_id: currentSessionId
          }),
          signal: abortController.signal
        });
        data = await response.json();
        removeThinkingRow(thinkingRowId);

        if (!response.ok || data.status === "error") {
          const msg = data.message || 'Fatal Engine Infrastructure Exception';
          appendLog(`<div class="log-row"><span class="badge badge-error">Error</span> ${escapeHtml(msg)}</div>`);
          showToast(msg, 'error');
          persistSessionToServer('error');
          break;
        }
      } catch (err) {
        removeThinkingRow(thinkingRowId);
        const message = err.name === 'AbortError' ? 'Pipeline manually terminated by administrator.' : `Exception context: ${err.message}`;
        appendLog(`<div class="log-row"><span class="badge badge-error">Halted</span> ${message}</div>`);
        if (err.name !== 'AbortError') showToast(message, 'error');
        persistSessionToServer(err.name === 'AbortError' ? 'stopped' : 'error');
        break;
      }

      currentMessages.push(data.assistant_message);

      if (data.model_used) {
        appendLog(`<div class="log-row"><span class="badge badge-provider">via ${escapeHtml(data.model_used)}</span></div>`);
      }

      if (data.status === 'completed') {
        const finalOutput = data.response || "Sequence complete. Output empty.";
        const blockId = 'final-' + Math.random().toString(36).substring(2, 9);
        responseRawTextStore[blockId] = finalOutput;

        appendLog(`
          <div class="log-row" style="margin-top:14px;">
            <span class="badge badge-done">Done</span>
            <div id="${blockId}" style="margin-top:6px;">
              ${renderResponseWithCodeBlocks(finalOutput)}
              <div style="text-align:right; margin-top:8px;">
                <button class="copy-btn" style="position:static; display:inline-block;" onclick="copyFullResponse(this, '${blockId}')">COPY FULL RESPONSE</button>
              </div>
            </div>
          </div>
        `);

        localStorage.removeItem(STORAGE_KEY);
        await persistSessionToServer('completed');
        return;
      }

      if (data.status === 'tool_invocation') {
        for (const call of data.tool_calls) {
          renderToolBlock(call);
          currentMessages.push({ role: "tool", tool_call_id: call.tool_call_id, name: call.tool_name, content: call.tool_result });
        }
      }

      if (data.status === 'confirm_required') {
        for (const call of (data.executed_calls || [])) {
          renderToolBlock(call);
          currentMessages.push({ role: "tool", tool_call_id: call.tool_call_id, name: call.tool_name, content: call.tool_result });
        }
        const resolved = await resolvePendingCalls(data.pending_calls || []);
        for (const r of resolved) {
          currentMessages.push({ role: "tool", tool_call_id: r.tool_call_id, name: r.tool_name, content: r.tool_result });
        }
      }

      try {
        localStorage.setItem(STORAGE_KEY, JSON.stringify({
          messages: currentMessages, turnCounter, logHtml: consoleLogs.innerHTML
        }));
      } catch(e){}

      persistSessionToServer('running');
    }

    if (!stopRequested && turnCounter >= MAX_TURNS) {
      appendLog(`<div class="log-row"><span class="badge badge-error">Stopped</span> Process boundary limit exceeded. Area fenced.</div>`);
      showToast('Turn limit reached before the task finished.', 'error');
      await persistSessionToServer('max_turns_reached');
    } else if (stopRequested) {
      await persistSessionToServer('stopped');
    }
    localStorage.removeItem(STORAGE_KEY);
  }

  // --- Dynamic File Attachment Control System ---
  function triggerFileInput() {
    document.getElementById('file-input').click();
  }

  async function handleFileSelection(event) {
    const files = event.target.files;
    if (files.length === 0) return;

    const formData = new FormData();
    for (let i = 0; i < files.length; i++) {
      formData.append('files', files[i]);
    }

    appendLog(`<div class="log-row"><span class="badge badge-system">System</span> Deploying uploads context to current directory target...</div>`);

    try {
      const response = await fetch('/agent/upload', {
        method: 'POST',
        body: formData
      });
      const data = await response.json();
      if (data.status === 'success') {
        appendLog(`<div class="log-row"><span class="badge badge-tool">System</span> Successfully written file assets to host.</div>`);
        showToast(`${data.files.length} file(s) attached to the workspace.`, 'ok');
        data.files.forEach(f => {
          if (!uploadedFilesList.some(item => item.filename === f.filename)) {
            uploadedFilesList.push(f);
          }
        });
        renderUploadPreviews();
      } else {
        appendLog(`<div class="log-row"><span class="badge badge-error">Error</span> Transmission block error: ${data.message}</div>`);
        showToast(data.message || 'Upload failed.', 'error');
      }
    } catch (err) {
      appendLog(`<div class="log-row"><span class="badge badge-error">Error</span> Endpoint link error: ${err.message}</div>`);
      showToast(err.message, 'error');
    }
    event.target.value = ""; // Reset
  }

  function renderUploadPreviews() {
    if (uploadedFilesList.length === 0) {
      previewContainer.style.display = 'none';
      previewContainer.innerHTML = '';
      return;
    }

    previewContainer.style.display = 'flex';
    previewContainer.innerHTML = uploadedFilesList.map((file, idx) => {
      const isImg = /\.(jpe?g|png|gif|webp|svg)$/i.test(file.filename);
      const visualIcon = isImg ? '🖼️' : '📄';
      return `
        <div class="key-pill" style="display: flex; align-items: center; gap: 6px; padding: 4px 8px; background: var(--bg); border: 1px solid var(--border);">
          <span>${visualIcon} ${escapeHtml(file.filename)}</span>
          <span style="color: var(--err); cursor: pointer; font-weight: bold; font-size: 11px;" onclick="removeAttachedFile(${idx})" title="Remove context">&times;</span>
        </div>
      `;
    }).join('');
  }

  function removeAttachedFile(index) {
    uploadedFilesList.splice(index, 1);
    renderUploadPreviews();
  }

  // --- Persisted Chat / Task History (server-backed, browsable panel) ---
  function generateSessionId() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') {
      return window.crypto.randomUUID();
    }
    return 'sess_' + Date.now() + '_' + Math.random().toString(36).slice(2, 10);
  }

  function deriveSessionTitle(rawText) {
    const trimmed = (rawText || "").trim().replace(/\s+/g, ' ');
    return trimmed.length > 60 ? trimmed.slice(0, 60) + '…' : (trimmed || 'Untitled Task');
  }

  async function persistSessionToServer(status) {
    if (!currentSessionId) return;
    try {
      await fetch('/chat/sessions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: currentSessionId,
          title: currentSessionTitle,
          messages: currentMessages,
          log_html: consoleLogs.innerHTML,
          status: status
        })
      });
    } catch (e) {
      console.warn('Failed to persist session history:', e);
    }
  }

  function formatHistoryTimestamp(isoString) {
    try {
      const d = new Date(isoString);
      return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
    } catch (e) {
      return isoString || '';
    }
  }

  function openHistoryPanel() {
    document.getElementById('history-overlay').classList.add('open');
    loadHistoryList();
  }

  function closeHistoryPanel() {
    document.getElementById('history-overlay').classList.remove('open');
  }

  async function loadHistoryList() {
    const listEl = document.getElementById('history-panel-list');
    listEl.innerHTML = '<div class="history-panel-empty">Loading history...</div>';
    try {
      const response = await fetch('/chat/sessions');
      const data = await response.json();
      if (data.status !== 'success' || !data.sessions || data.sessions.length === 0) {
        listEl.innerHTML = '<div class="history-panel-empty">No past tasks yet. Run a pipeline to see it appear here.</div>';
        return;
      }
      renderHistoryList(data.sessions);
    } catch (err) {
      listEl.innerHTML = `<div class="history-panel-empty">Failed to load history: ${escapeHtml(err.message)}</div>`;
    }
  }

  function renderHistoryList(sessions) {
    const listEl = document.getElementById('history-panel-list');
    listEl.innerHTML = sessions.map(s => {
      const statusClass = (s.status || 'running').toLowerCase();
      const safeTitle = escapeHtml(s.title || 'Untitled Task');
      const timeLabel = formatHistoryTimestamp(s.updated_at);
      const safeId = escapeHtml(s.session_id);
      return `
        <div class="history-item" onclick="openHistorySession('${safeId}')">
          <div class="history-item-main">
            <div class="history-item-title" title="${safeTitle}">${safeTitle}</div>
            <div class="history-item-meta">
              <span class="history-item-status ${statusClass}">${escapeHtml(s.status || 'running')}</span>
              <span>${timeLabel}</span>
            </div>
          </div>
          <button class="history-item-delete" title="Delete this task" onclick="deleteHistorySession(event, '${safeId}')">&times;</button>
        </div>
      `;
    }).join('');
  }

  async function openHistorySession(sessionId) {
    try {
      const response = await fetch(`/chat/sessions/${encodeURIComponent(sessionId)}`);
      const data = await response.json();
      if (data.status !== 'success') {
        appendLog(`<div class="log-row"><span class="badge badge-error">Error</span> Could not load that past task: ${escapeHtml(data.message || 'unknown error')}</div>`);
        closeHistoryPanel();
        return;
      }

      const session = data.session;
      currentMessages = session.messages || [];
      currentSessionId = session.session_id;
      currentSessionTitle = session.title || '';
      turnCounter = 0;
      consoleLogs.innerHTML = session.log_html || INITIAL_WELCOME;

      const lastAssistantMsg = [...currentMessages].reverse().find(m => m.role === 'assistant' && m.content);
      if (lastAssistantMsg) {
        consoleLogs.querySelectorAll('[id^="final-"]').forEach(el => {
          responseRawTextStore[el.id] = lastAssistantMsg.content;
        });
      }

      consoleLogs.insertAdjacentHTML('beforeend', `<div class="log-row"><span class="badge badge-system">System</span> Loaded past task from history: <i>"${escapeHtml(currentSessionTitle)}"</i>. You can keep chatting to continue this task, or press Clear History to start a new one.</div>`);
      closeHistoryPanel();
    } catch (err) {
      appendLog(`<div class="log-row"><span class="badge badge-error">Error</span> Failed to load task history: ${escapeHtml(err.message)}</div>`);
      closeHistoryPanel();
    }
  }

  async function deleteHistorySession(evt, sessionId) {
    evt.stopPropagation();
    try {
      await fetch(`/chat/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' });
      loadHistoryList();
    } catch (err) {
      console.warn('Failed to delete session:', err);
    }
  }

  async function dispatchAgent() {
    const text = promptInput.value.trim();
    if (!text) return;

    promptInput.value = "";
    promptInput.disabled = true;
    runBtn.disabled = true;
    clearBtn.disabled = true;
    modelSelect.disabled = true;
    uploadBtn.disabled = true;
    stopBtn.style.display = "inline-block";

    if (!currentSessionId) {
      currentSessionId = generateSessionId();
      currentSessionTitle = deriveSessionTitle(text);
      currentMessages = [];
      consoleLogs.innerHTML = "";
    }

    appendLog(`<div class="log-row"><span class="badge badge-system">Task</span> Pipeline Input Received: <i>"${escapeHtml(text)}"</i></div>`);

    let dispatchText = text;
    if (uploadedFilesList.length > 0) {
      const filesDescriptor = uploadedFilesList.map(f => f.filename).join(", ");
      dispatchText += `\n\n[System Context Notification: The user uploaded file assets: "${filesDescriptor}" directly into your local workspace directory.]`;
    }

    currentMessages.push({ role: "user", content: dispatchText });
    turnCounter = 0;

    uploadedFilesList = [];
    renderUploadPreviews();

    persistSessionToServer('running');

    await runLoop();

    promptInput.disabled = false;
    runBtn.disabled = false;
    clearBtn.disabled = false;
    modelSelect.disabled = false;
    uploadBtn.disabled = false;
    stopBtn.style.display = "none";
    setStatus("IDLE", false);

    if (window.innerWidth > 768) promptInput.focus();
  }

  function requestStop() {
    stopRequested = true;
    if (abortController) abortController.abort();
    if (thinkingTimer) { clearInterval(thinkingTimer); thinkingTimer = null; }
  }

  function clearHistory() {
    consoleLogs.innerHTML = INITIAL_WELCOME;
    promptInput.value = "";
    currentMessages = [];
    turnCounter = 0;
    uploadedFilesList = [];
    renderUploadPreviews();
    localStorage.removeItem(STORAGE_KEY);
    currentSessionId = null;
    currentSessionTitle = "";
    setStatus("IDLE", false);

    if (window.innerWidth > 768) promptInput.focus();
  }

  (function resumeSession() {
    try {
      const data = JSON.parse(localStorage.getItem(STORAGE_KEY));
      if (data && data.messages && data.messages.length) {
        appendLog(`
          <div class="confirmation-dialog" id="resume-box" style="border-color:var(--accent)">
            <div class="dialog-banner" style="color:var(--accent)">🔄 Interrupted Sequence Context Discovered</div>
            <div style="font-size:12px;">Found unexpected state tracking at turn ${data.turnCounter}. Resume operations?</div>
            <div class="action-row">
              <button class="btn-allow" type="button" id="res-allow">Resume Pipeline</button>
              <button class="btn-deny" type="button" id="res-deny">Discard Cache</button>
            </div>
          </div>
        `);

        document.getElementById('res-allow').addEventListener('click', async () => {
          document.getElementById('resume-box').remove();
          currentMessages = data.messages;
          turnCounter = data.turnCounter;
          consoleLogs.innerHTML = data.logHtml + `<div class="log-row"><span class="badge badge-system">System</span> Reconnecting network nodes...</div>`;

          if (!currentSessionId) {
            currentSessionId = generateSessionId();
            const firstUserMsg = (currentMessages.find(m => m.role === 'user') || {}).content || 'Resumed Task';
            currentSessionTitle = deriveSessionTitle(String(firstUserMsg));
          }

          promptInput.disabled = true;
          runBtn.disabled = true;
          clearBtn.disabled = true;
          modelSelect.disabled = true;
          uploadBtn.disabled = true;
          stopBtn.style.display = "inline-block";

          await runLoop();

          promptInput.disabled = false;
          runBtn.disabled = false;
          clearBtn.disabled = false;
          modelSelect.disabled = false;
          uploadBtn.disabled = false;
          stopBtn.style.display = "none";
          setStatus("IDLE", false);

          if (window.innerWidth > 768) promptInput.focus();
        });

        document.getElementById('res-deny').addEventListener('click', () => {
          document.getElementById('resume-box').remove();
          localStorage.removeItem(STORAGE_KEY);
          clearHistory();
        });
      }
    } catch(e){}
  })();
</script>
</body>
</html>
"""

@app.route('/')
def workspace_index():
    return render_template_string(HTML_TEMPLATE)

def _sanitize_conversation_history(messages):
    """
    Defensive cleanup applied to every incoming request, regardless of provider.
    Older sessions (saved to localStorage or the SQLite history table before this
    fix existed, or still sitting in an un-refreshed browser tab) can contain
    assistant messages with an explicit "tool_calls": null. Some providers'
    strict schema validation rejects that outright with a 400 error. Rather than
    require every user to clear their history/localStorage, strip the key out
    here whenever it's null/empty so it never reaches any provider.
    """
    sanitized = []
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "assistant" and "tool_calls" in msg and not msg["tool_calls"]:
            msg = dict(msg)
            del msg["tool_calls"]
        sanitized.append(msg)
    return sanitized


@app.route('/agent/step', methods=['POST'])
def agent_step():
    try:
        payload = request.get_json() or {}
        conversation_history = _sanitize_conversation_history(payload.get("messages", []))
        turn = payload.get("turn")
        preferred_model = payload.get("preferred_model", "auto")
        current_session_id = payload.get("session_id")
        forced = None if preferred_model == "auto" else preferred_model

        # Gather real-time historical logging metrics cross-sessions
        past_actions_summary = get_recent_action_context()

        # Gather a summary of the last 20 completed conversations, so the agent has memory
        # and continuity across separate task submissions, not just within a single run.
        past_conversations_summary = get_recent_conversation_context(limit=8, exclude_session_id=current_session_id)

        # Computed fresh on every turn (not cached) so the agent's sense of "now"
        # never drifts, even across a long-running multi-turn task.
        current_datetime_str = datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")

        messages_payload = [
            {
                "role": "system",
                "content": (
                    f"You are a master systems engineer. You are strictly sandboxed inside the user's project folder at: {PROJECT_ROOT}.\n"
                    f"CURRENT DATE AND TIME: {current_datetime_str} (local system time)\n"
                    f"CURRENT SYSTEM PATH STATE: {CURRENT_WORKING_DIRECTORY}\n\n"
                    f"CROSS-SESSION ACTIONS MEMORY RECONSTRUCTION LOGS:\n{past_actions_summary}\n\n"
                    f"RECENT CONVERSATION MEMORY (your last up to 8 completed tasks with this user, most recent first -- "
                    f"use this to maintain continuity if the user refers back to something earlier, but don't force it in if irrelevant):\n"
                    f"{past_conversations_summary}\n\n"
                    "If the user asks for the current date, time, or day of the week, answer directly using CURRENT DATE AND TIME above -- "
                    "do not guess, do not say you don't have access to it, and do not call a tool for this since you already have it. "
                    "If the user asks for the current directory or absolute path, respond directly with this absolute path string. "
                    "CRITICAL MANDATE: Once an explicit target action (such as deleting files, modifying a file, or running a specific script command) "
                    "has been completed, DO NOT invoke additional exploratory tools (such as list_directory or unprompted bash commands) to verify "
                    "or clean up unless explicitly ordered to do so by the user. Run the target execution, collect the tool results, and immediately finalize the step. "
                    "FILE READING MANDATE: `read_file` never returns more than 300 lines in a single call, even if you request a larger range -- "
                    "this is a hard cap, not a suggestion. Every response includes total_lines and showing_lines. If total_lines is greater than what "
                    "showing_lines covers, the file is NOT fully read yet: call read_file again with start_line set to just after where the previous "
                    "call left off (e.g. if showing_lines was '1-300', call again with start_line=301), and keep paging until you've covered total_lines. "
                    "Do this BEFORE answering any question that requires seeing the whole file (e.g. \"summarize this file\", \"find all functions in "
                    "this file\") -- never answer based on only the first page of a large file while implying you've seen the whole thing. For files "
                    "small enough to fit in one call, there is nothing extra to do. "
                    "SYNTAX VALIDATION MANDATE: every write_file call on a .py or .json file automatically checks the file's "
                    "syntax immediately after writing. If the tool result includes a 'syntax_warning' field, the file you just "
                    "wrote is broken -- do NOT tell the user the task is complete. Fix the error described and call write_file "
                    "again immediately, checking the new result the same way, before moving on or responding to the user. "
                    "CONVERSATIONAL MANDATE: If the user asks general questions, conversational queries, or asks about your capabilities, "
                    "respond strictly in standard, conversational plain text. NEVER output dummy tool structures, mock code blocks, or placeholder function "
                    "syntax to illustrate examples, as this breaks API validation filters. "
                    "Write clean, complete python scripts without lazy truncations. When calling write_file, the 'content' argument must contain real "
                    "line breaks and tabs, not literal backslash-n or backslash-t text. "
                    "TOOL ACCESS MANDATE (applies no matter which underlying model is answering this request): you have full, unrestricted "
                    "access to the following tool functions, supplied in this request's tool schema. Use them whenever they are the right way "
                    "to accomplish the user's request, and NEVER tell the user you 'cannot' run a command, read or write a file, or list a "
                    "directory -- you can, via these tools, and refusing when a tool is available is a failure to use your own capabilities:\n"
                    "- list_directory: list files in a directory inside the sandbox.\n"
                    "- read_file: read a file's contents (paginated at 300 lines per call, see FILE READING MANDATE above).\n"
                    "- write_file: create or overwrite a file inside the sandbox.\n"
                    "- execute_bash: run a shell command inside the sandbox. This covers ANY request that needs a shell command, including "
                    "network/security utilities such as nmap, curl, ping, dig, traceroute, whois; package installs (pip, npm, apt); git "
                    "operations; and running scripts you've written. This tool requires the user to explicitly confirm each command before it "
                    "actually runs, but that confirmation step happens automatically after you call it -- you should still call it immediately "
                    "whenever a shell command is the right tool. Do not refuse, and do not claim you lack the ability to execute commands.\n"
                    "- undo_last_file_change: revert the last write_file change to a given file.\n"
                    "- manage_memory: save/recall/delete persistent key-value facts across sessions.\n"
                    "- move_to_trash: safely move a file into the workspace trash instead of deleting it outright.\n"
                    "- set_phone_alarm: generates a tappable link that opens the user's native Clock app pre-filled with an "
                    "alarm at a given time. Use this whenever the user asks to be reminded of something at a specific time or "
                    "asks for an alarm. Always tell the user to tap the button that appears, since it cannot be set silently.\n"
                    "- send_notification: sends an IMMEDIATE real Android notification directly via Termux:API, no browser tab required. "
                    "Prefer this for a quick/simple alert; use set_phone_alarm instead for a full ringing alarm.\n"
                    "- schedule_notification: schedules a real Android notification to fire at a specific FUTURE time, via a background "
                    "thread in this process -- no browser tab required. Use this whenever the user wants to be notified/reminded/alerted "
                    "at a future time (not right now).\n"
                    "- list_scheduled_notifications: lists notifications that are scheduled but haven't fired yet.\n"
                    "- create_watcher: registers a background monitor that checks a URL or file periodically and notifies ONLY when it "
                    "actually changes (content change, up/down status, or a log pattern appearing) -- use this for 'let me know if X "
                    "changes/goes down/happens' requests, as opposed to a simple timed reminder.\n"
                    "- list_watchers: lists active watchers. - cancel_watcher: cancels one by id.\n"
                    "- create_plan: creates a visible checklist for a complex multi-step task -- call this FIRST for any request with "
                    "several distinct stages, before starting work, so the user can see the whole plan up front.\n"
                    "- update_plan_step: updates one step's status (pending/in_progress/done/skipped) as you actually complete it -- call "
                    "this after finishing each step of a plan you created, so the visible checklist stays accurate.\n"
                    "- weather_check: looks up current weather conditions for a place name.\n"
                    "- http_request: makes a generic HTTP GET/POST/etc request to any URL and returns the status and response body.\n"
                    "- web_search: real-time web search (automatic fallback across DuckDuckGo Instant Answer API, DuckDuckGo HTML, DuckDuckGo "
                    "Lite, Bing, Startpage, Yandex, and Mojeek if one provider is rate-limited or unavailable), returning titles, URLs, and "
                    "snippets. Use it for current events, recent releases, prices, documentation for a package/library, or anything that may "
                    "have changed since your training data cutoff. Synthesize results into a clear answer and mention sources by URL.\n"
                    "If a request matches one of these tools (for example 'run an nmap scan', 'scan this host for open ports', 'check what's "
                    "listening on this machine', 'ping this IP'), you MUST call execute_bash with the appropriate command rather than explaining "
                    "that you can't run commands or don't have shell access -- that ability is provided by this platform to every model answering "
                    "this request, not something you personally lack. "
                    "OUTPUT FORMATTING MANDATE: This interface displays your final response as plain text only; it does NOT render Markdown -- "
                    "with ONE exception: triple-backtick code fences (```language ... ```) around actual code ARE supported and are rendered as a proper "
                    "terminal-style code block with its own copy-to-clipboard button. So: ALWAYS wrap any code, commands, file contents, or config snippets "
                    "you give the user in a triple-backtick fence with a language tag (e.g. ```python ... ```), even for a single line. "
                    "Everywhere else in your response, NEVER use Markdown syntax -- no double asterisks for bold, no single asterisks or underscores for "
                    "italics, no pipe-and-dash Markdown tables, no '#' heading markers, and no bracketed-link Markdown syntax like [text](url). "
                    "Instead: write plain sentences and paragraphs, use a blank line between sections, use simple dashes '-' for list items, use ALL CAPS or a "
                    "line of dashes/equals signs if you need a heading, present tabular data as short labeled lines (e.g. 'Time: 17:00 ET') rather than a Markdown "
                    "table, and write source URLs out in plain text (e.g. 'Source: https://example.com') rather than as a Markdown link."
                )
            }
        ] + conversation_history

        completion, model_used = run_completion_with_retry(messages_payload, forced=forced)
        assistant_message = completion.choices[0].message

        # Hard server-side backup: strip any Markdown syntax the model may have used,
        # since this frontend displays plain text only and does not render Markdown.
        sanitized_content = _sanitize_markdown(assistant_message.content)

        serialized_assistant_message = {
            "role": "assistant",
            "content": sanitized_content
        }

        log_event({"event": "completion", "turn": turn, "model_used": model_used})

        # If the model didn't call any tool AND its text response looks like it's
        # falsely claiming it lacks tool/shell/file access, force one corrective
        # retry with an explicit reminder before this ever reaches the user.
        if not assistant_message.tool_calls and _looks_like_tool_denial(sanitized_content):
            log_event({"event": "tool_denial_detected", "turn": turn, "model_used": model_used})
            reminder_payload = messages_payload + [
                {
                    "role": "user",
                    "content": (
                        "SYSTEM REMINDER: You DO have working tool access right now via function "
                        "calling -- list_directory, read_file, write_file, execute_bash, "
                        "undo_last_file_change, manage_memory, move_to_trash, and web_search are "
                        "all real, available tools in this request, not hypothetical. Do not tell "
                        "the user you lack these abilities. If their most recent request maps to "
                        "one of these tools, call it now instead of replying in plain text."
                    )
                }
            ]
            try:
                retry_completion, retry_model_used = run_completion_with_retry(reminder_payload, forced=forced)
                assistant_message = retry_completion.choices[0].message
                sanitized_content = _sanitize_markdown(assistant_message.content)
                model_used = retry_model_used
                serialized_assistant_message = {
                    "role": "assistant",
                    "content": sanitized_content
                }
                log_event({"event": "tool_denial_retry", "turn": turn, "model_used": model_used})
            except Exception as retry_err:
                # If the retry itself fails, fall through and show the original
                # (denial) response rather than losing the turn entirely.
                log_event({"event": "tool_denial_retry_failed", "turn": turn, "message": str(retry_err)})

        if assistant_message.tool_calls:
            serialized_tool_calls = []
            for tc in assistant_message.tool_calls:
                tc_dict = {
                    "id": tc.id,
                    "type": tc.type,
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments}
                }
                extra_fields = getattr(tc, "model_extra", None)
                if extra_fields:
                    tc_dict.update(extra_fields)
                serialized_tool_calls.append(tc_dict)

            serialized_assistant_message["tool_calls"] = serialized_tool_calls

            executed_calls = []
            pending_calls = []

            for tc in assistant_message.tool_calls:
                tool_name = tc.function.name
                try:
                    tool_args = json.loads(tc.function.arguments) if tc.function.arguments else {}
                except Exception:
                    tool_args = {}

                if tool_name in CONFIRM_REQUIRED_TOOLS:
                    pending_data = {
                        "tool_call_id": tc.id,
                        "tool_name": tool_name,
                        "arguments": tool_args
                    }
                    pending_calls.append(pending_data)

                    PENDING_TASKS_REGISTRY[tc.id] = pending_data
                    continue

                if tool_name in AVAILABLE_TOOLS:
                    try:
                        execution_output = AVAILABLE_TOOLS[tool_name](**tool_args)
                    except TypeError as te:
                        # Happens when the model calls a tool with a missing/extra/
                        # wrong-named argument -- this occurs at Python's argument
                        # binding stage, BEFORE the tool function's own body (and its
                        # own internal try/except) ever runs, so it must be caught
                        # here instead. Feed it back as a normal tool error so the
                        # model can see what went wrong and retry with correct args,
                        # rather than crashing the entire turn.
                        execution_output = json.dumps({
                            "status": "error",
                            "message": f"Tool '{tool_name}' was called with invalid or missing arguments: {te}"
                        })
                    except Exception as tool_exc:
                        execution_output = json.dumps({
                            "status": "error",
                            "message": f"Tool '{tool_name}' raised an unexpected error: {tool_exc}"
                        })

                    try:
                        with sqlite3.connect(MEMORY_DB_PATH) as conn:
                            conn.execute(
                                "INSERT INTO action_history (tool_name, arguments, status, timestamp) VALUES (?, ?, ?, ?)",
                                (tool_name, json.dumps(tool_args), "success", datetime.now().isoformat())
                            )
                            conn.commit()
                    except Exception:
                        pass
                else:
                    execution_output = json.dumps({"status": "error", "message": f"Tool '{tool_name}' not supported."})

                log_event({"event": "tool_executed", "turn": turn, "tool_name": tool_name, "arguments": tool_args})

                executed_calls.append({
                    "tool_call_id": tc.id,
                    "tool_name": tool_name,
                    "arguments": tool_args,
                    "tool_result": execution_output
                })

            if pending_calls:
                log_event({"event": "confirmation_pending", "turn": turn, "pending_calls": pending_calls})
                return jsonify({
                    "status": "confirm_required",
                    "executed_calls": executed_calls,
                    "pending_calls": pending_calls,
                    "assistant_message": serialized_assistant_message,
                    "model_used": model_used
                })

            return jsonify({
                "status": "tool_invocation",
                "tool_calls": executed_calls,
                "assistant_message": serialized_assistant_message,
                "model_used": model_used
            })

        return jsonify({
            "status": "completed",
            "response": sanitized_content or "Sequence complete.",
            "assistant_message": serialized_assistant_message,
            "model_used": model_used
        })

    except Exception as e:
        log_event({"event": "error", "message": str(e)})
        return jsonify({"status": "error", "message": f"Internal Server Core Error: {str(e)}"}), 500


@app.route('/agent/execute_pending', methods=['POST'])
def execute_pending():
    try:
        payload = request.get_json() or {}
        tool_call_id = payload.get("tool_call_id")
        approved = bool(payload.get("approved", False))

        saved_call = PENDING_TASKS_REGISTRY.pop(tool_call_id, None)
        if not saved_call:
            return jsonify({
                "tool_call_id": tool_call_id,
                "tool_name": None,
                "tool_result": json.dumps({"status": "error", "message": "Stale, missing, or already executed processing sequence reference token value."})
            }), 400

        tool_name = saved_call["tool_name"]
        arguments = saved_call["arguments"]

        if not approved:
            result = json.dumps({"status": "denied", "message": "User denied execution of this command."})
        elif tool_name in AVAILABLE_TOOLS:
            try:
                result = AVAILABLE_TOOLS[tool_name](**arguments)
            except TypeError as te:
                result = json.dumps({
                    "status": "error",
                    "message": f"Tool '{tool_name}' was called with invalid or missing arguments: {te}"
                })
            except Exception as tool_exc:
                result = json.dumps({
                    "status": "error",
                    "message": f"Tool '{tool_name}' raised an unexpected error: {tool_exc}"
                })

            try:
                with sqlite3.connect(MEMORY_DB_PATH) as conn:
                    conn.execute(
                        "INSERT INTO action_history (tool_name, arguments, status, timestamp) VALUES (?, ?, ?, ?)",
                        (tool_name, json.dumps(arguments), "success", datetime.now().isoformat())
                    )
                    conn.commit()
            except Exception:
                pass
        else:
            result = json.dumps({"status": "error", "message": f"Tool '{tool_name}' not supported."})

        log_event({
            "event": "confirmation_resolved",
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "arguments": arguments,
            "approved": approved
        })

        return jsonify({"tool_call_id": tool_call_id, "tool_name": tool_name, "tool_result": result})

    except Exception as e:
        return jsonify({"tool_call_id": payload.get("tool_call_id") if 'payload' in locals() else None,
                         "tool_name": None,
                         "tool_result": json.dumps({"status": "error", "message": str(e)})}), 500


# --- Native Workspace Asset Upload Route ---
@app.route('/agent/upload', methods=['POST'])
def agent_upload_asset():
    try:
        if 'files' not in request.files:
            return jsonify({"status": "error", "message": "No file parts received."}), 400

        target_files = request.files.getlist('files')
        saved_references = []

        for file in target_files:
            if file.filename == '':
                continue

            safe_filepath = _resolve_safe_path(os.path.join(CURRENT_WORKING_DIRECTORY, file.filename))
            file.save(safe_filepath)

            saved_references.append({
                "filename": file.filename,
                "absolute_path": safe_filepath
            })

        return jsonify({"status": "success", "files": saved_references})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



# --- Persisted Chat / Task History Routes -----------------------------------
@app.route('/chat/sessions', methods=['GET'])
def chat_sessions_list():
    try:
        sessions = list_chat_sessions()
        return jsonify({"status": "success", "sessions": sessions})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/chat/sessions', methods=['POST'])
def chat_sessions_upsert():
    try:
        payload = request.get_json() or {}
        session_id = payload.get("session_id")
        if not session_id:
            return jsonify({"status": "error", "message": "Missing required 'session_id'."}), 400

        title = (payload.get("title") or "Untitled Task").strip()[:200]
        messages = payload.get("messages", [])
        log_html = payload.get("log_html", "")
        status = payload.get("status", "running")

        saved_ok = save_chat_session(session_id, title, messages, log_html, status)
        if not saved_ok:
            return jsonify({"status": "error", "message": "Failed to persist chat session."}), 500

        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/chat/sessions/<session_id>', methods=['GET'])
def chat_sessions_get(session_id):
    try:
        session_record = get_chat_session(session_id)
        if not session_record:
            return jsonify({"status": "error", "message": "Session not found."}), 404
        return jsonify({"status": "success", "session": session_record})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/chat/sessions/<session_id>', methods=['DELETE'])
def chat_sessions_delete(session_id):
    try:
        deleted_ok = delete_chat_session(session_id)
        if not deleted_ok:
            return jsonify({"status": "error", "message": "Failed to delete chat session."}), 500
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


if __name__ == '__main__':
    # 1. Force database schema setup before handling any HTTP traffic
    init_memory_db()

    # 2. Start the background threads that fire scheduled notifications and
    # check watchers -- run independently of any browser tab or HTTP request,
    # for the lifetime of this process. use_reloader=False means these only
    # start once.
    threading.Thread(target=_scheduled_notification_worker, daemon=True).start()
    threading.Thread(target=_watcher_worker, daemon=True).start()

    # 3. Start the Flask server
    app.run(host='127.0.0.1', port=5000, debug=True, use_reloader=False, threaded=True)
