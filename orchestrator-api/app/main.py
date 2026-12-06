import asyncio
import contextlib
import html
import json
import logging
import os
import re
import shlex
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import aiosqlite
import google.generativeai as genai
import httpx
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler

try:
    from db import (
        complete_background_worker,
        create_approval_plan,
        get_approval_plan,
        get_chat_messages,
        get_checkpoints_db_path,
        get_db_path,
        get_notification_stats,
        get_notifications,
        get_scheduled_task_by_job_id,
        get_system_setting,
        get_telegram_id,
        get_user_mapping,
        init_db,
        insert_chat_message,
        list_active_scheduled_tasks,
        log_notification,
        register_background_worker,
        register_scheduled_task,
        register_user,
        set_system_setting,
        update_approval_plan_status,
        update_background_worker_progress,
        update_scheduled_task_status,
    )
    from memory_janitor import run_janitor_cycle
    from state_pruning import prune_state_if_needed
except ImportError:
    from app.db import (
        complete_background_worker,
        create_approval_plan,
        get_approval_plan,
        get_chat_messages,
        get_checkpoints_db_path,
        get_db_path,
        get_notification_stats,
        get_notifications,
        get_scheduled_task_by_job_id,
        get_system_setting,
        get_telegram_id,
        get_user_mapping,
        init_db,
        insert_chat_message,
        list_active_scheduled_tasks,
        log_notification,
        register_background_worker,
        register_scheduled_task,
        register_user,
        set_system_setting,
        update_approval_plan_status,
        update_background_worker_progress,
        update_scheduled_task_status,
    )
    from app.memory_janitor import run_janitor_cycle
    from app.state_pruning import prune_state_if_needed

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Header, Query, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import InjectedState, ToolNode
from llm_factory import get_chat_model
from models import AgentState, IntentClassifier
from pydantic import BaseModel

load_dotenv()

# Active Status Queues for Streaming Progress
ACTIVE_STATUS_QUEUES: dict[str, asyncio.Queue] = {}

# Thread-level locks to serialize graph execution and proactive state updates
THREAD_LOCKS: dict[str, asyncio.Lock] = {}


def get_thread_lock(thread_id: str) -> asyncio.Lock:
    """Retrieves or creates a dedicated asyncio.Lock for a given thread_id."""
    return THREAD_LOCKS.setdefault(str(thread_id), asyncio.Lock())


class JsonFormatter(logging.Formatter):
    """Custom formatter to output logs in JSON format for machine analysis."""

    def format(self, record):
        log_record = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "name": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            log_record["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_record)


LOG_FILE = "orchestrator.log"
log_level_name = os.getenv("LOG_LEVEL", "INFO").upper()
log_level = getattr(logging, log_level_name, logging.INFO)

stream_handler = logging.StreamHandler()
stream_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S"))

file_handler = logging.FileHandler(LOG_FILE)
file_handler.setFormatter(JsonFormatter(datefmt="%Y-%m-%dT%H:%M:%S%z"))

logging.basicConfig(level=log_level, force=True, handlers=[stream_handler, file_handler])
logger = logging.getLogger(__name__)

# Configuration
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
BIOMETRIC_API_URL = os.getenv("BIOMETRIC_API_URL", "http://localhost:8080/chat")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
EXOCORTEX_MCP_URL = os.getenv("EXOCORTEX_MCP_URL", "http://localhost:8765/mcp")
HOST_SSH_IP = os.getenv("HOST_SSH_IP", "127.0.0.1")
HOST_SSH_USER = os.getenv("HOST_SSH_USER", "worker")
SSH_KEY_PATH = os.getenv("SSH_KEY_PATH", "/root/.ssh/id_ed25519")
ALLOWED_WORKER_USERS = [u.strip().lower() for u in os.getenv("ALLOWED_WORKER_USERS", "fsirio").split(",") if u.strip()]


def parse_env_float(key: str, default: float) -> float:
    val = os.getenv(key)
    if val is None:
        return default
    try:
        parsed = float(val)
        if parsed <= 0:
            logger.warning(f"Invalid positive value for {key}='{val}', falling back to default {default}")
            return default
        return parsed
    except (ValueError, TypeError):
        logger.warning(f"Invalid numeric value for {key}='{val}', falling back to default {default}")
        return default


def get_worker_sync_timeout() -> float:
    return parse_env_float("WORKER_SYNC_TIMEOUT", 900.0)


def get_worker_async_timeout() -> float:
    return parse_env_float("WORKER_ASYNC_TIMEOUT", 14400.0)


def get_worker_progress_mode() -> str:
    mode = os.getenv("WORKER_PROGRESS_MODE", "final_only").strip().lower()
    if mode not in ("final_only", "periodic"):
        logger.warning(f"Invalid WORKER_PROGRESS_MODE='{mode}', falling back to default 'final_only'")
        return "final_only"
    return mode


def get_worker_heartbeat_interval() -> float:
    return parse_env_float("WORKER_HEARTBEAT_INTERVAL", 2700.0)


WORKER_SYNC_TIMEOUT = get_worker_sync_timeout()
WORKER_ASYNC_TIMEOUT = get_worker_async_timeout()
WORKER_PROGRESS_MODE = get_worker_progress_mode()
WORKER_HEARTBEAT_INTERVAL = get_worker_heartbeat_interval()


def format_duration_for_agy(seconds: float) -> str:
    sec = int(round(seconds))
    if sec <= 0:
        return "0s"
    if sec % 3600 == 0:
        return f"{sec // 3600}h"
    if sec % 60 == 0:
        return f"{sec // 60}m"
    return f"{sec}s"


def format_timeout_human(seconds: float) -> str:
    sec = int(round(seconds))
    if sec % 3600 == 0:
        hours = sec // 3600
        return f"{hours} hora" if hours == 1 else f"{hours} horas"
    if sec % 60 == 0:
        minutes = sec // 60
        return f"{minutes} minuto" if minutes == 1 else f"{minutes} minutos"
    return f"{sec} segundo" if sec == 1 else f"{sec} segundos"


NEEDS_INPUT_REGEX = re.compile(
    r"(?:\bapproval\b|needs\s+input|requiere\s+aprobaci[oó]n|\bconfirm\b|\bhitl\b|plan\s+para\s+aprobaci[oó]n|waiting_for_input|ask_question)",
    re.IGNORECASE,
)

CRITICAL_ERROR_REGEX = re.compile(
    r"(?:critical error|fatal error|error cr[ií]tico|panic:|segmentation fault)",
    re.IGNORECASE,
)


def check_needs_input(text: str) -> bool:
    if not text:
        return False
    return bool(NEEDS_INPUT_REGEX.search(text))


def check_critical_error(text: str) -> bool:
    if not text:
        return False
    return bool(CRITICAL_ERROR_REGEX.search(text))


# Initialize Database
init_db()

genai.configure(api_key=GOOGLE_API_KEY)
model_name = os.getenv("LLM_MODEL", "gemini-2.5-flash")

# --- Scheduler Setup ---
DB_PATH = get_db_path()
jobstores = {"default": SQLAlchemyJobStore(url=f"sqlite:///{DB_PATH.resolve()}")}
scheduler = AsyncIOScheduler(jobstores=jobstores, timezone="America/Argentina/Buenos_Aires")


async def heartbeat_loop():
    while True:
        logging.info("💓 Heartbeat: Orchestrator API is active and listening")
        await asyncio.sleep(600)


# --- Notification Helper ---
def split_text_into_chunks(text: str, max_chunk_size: int = 4000) -> list[str]:
    """Divide un texto en bloques de longitud máxima `max_chunk_size`.

    Respeta saltos de párrafo (\n\n), saltos de línea (\n) y espacios (' ')
    para evitar cortar palabras a la mitad siempre que sea posible.
    """
    if not text:
        return []

    normalized = text.replace("\r\n", "\n").strip()
    if not normalized:
        return []

    if len(normalized) <= max_chunk_size:
        return [normalized]

    chunks: list[str] = []
    remaining = normalized
    while remaining:
        if len(remaining) <= max_chunk_size:
            chunks.append(remaining)
            break

        p_para = remaining.rfind("\n\n", 0, max_chunk_size)
        p_line = remaining.rfind("\n", 0, max_chunk_size)
        p_space = remaining.rfind(" ", 0, max_chunk_size)

        if p_para != -1 and p_para >= int(max_chunk_size * 0.75):
            split_at, sep_len = p_para, 2
        elif p_line != -1 and p_line >= int(max_chunk_size * 0.75):
            split_at, sep_len = p_line, 1
        elif p_para != -1 and p_para >= int(max_chunk_size * 0.5):
            split_at, sep_len = p_para, 2
        elif p_line != -1 and p_line >= int(max_chunk_size * 0.5):
            split_at, sep_len = p_line, 1
        elif p_space != -1 and p_space >= int(max_chunk_size * 0.5):
            split_at, sep_len = p_space, 1
        elif p_para > 0:
            split_at, sep_len = p_para, 2
        elif p_line > 0:
            split_at, sep_len = p_line, 1
        elif p_space > 0:
            split_at, sep_len = p_space, 1
        else:
            split_at, sep_len = max_chunk_size, 0

        chunk = remaining[:split_at].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at + sep_len :].strip()

    return chunks


class TelegramNotificationResult(dict):
    """Result returned by send_telegram_notification containing delivery metadata."""

    def __init__(
        self,
        success: bool,
        chunks_sent: int = 0,
        chunks_total: int = 0,
        telegram_message_id: str | None = None,
        error: str | None = None,
        status: str = "failed",
        chat_id: str | None = None,
    ):
        super().__init__(
            success=success,
            chunks_sent=chunks_sent,
            chunks_total=chunks_total,
            telegram_message_id=telegram_message_id,
            error=error,
            status=status,
            chat_id=chat_id,
        )
        self.success = success
        self.chunks_sent = chunks_sent
        self.chunks_total = chunks_total
        self.telegram_message_id = telegram_message_id
        self.message_id = telegram_message_id
        self.error = error
        self.status = status
        self.chat_id = chat_id

    def __bool__(self) -> bool:
        return self.success

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, bool):
            return self.success is other
        return super().__eq__(other)


async def send_telegram_notification(
    target_user: str,
    message: str,
    inline_keyboard: list[list[dict]] | None = None,
    delay_between_chunks: float = 0.35,
    parse_mode: str | None = "HTML",
    disable_notification: bool = False,
) -> TelegramNotificationResult:
    """Envía notificación directa por Telegram a un usuario, dividiendo en chunks si excede 4000 caracteres."""
    chat_id = get_telegram_id(target_user)
    if not chat_id:
        # Check if target_user is already a numeric telegram chat_id
        if str(target_user).isdigit():
            chat_id = str(target_user)
        else:
            err = f"Cannot send notification: User {target_user} has no telegram_id mapped."
            logger.error(err)
            return TelegramNotificationResult(
                success=False,
                chunks_sent=0,
                chunks_total=0,
                telegram_message_id=None,
                error=err,
                status="failed",
                chat_id=None,
            )

    if not TELEGRAM_BOT_TOKEN:
        err = "TELEGRAM_BOT_TOKEN not configured"
        logger.error(err)
        return TelegramNotificationResult(
            success=False,
            chunks_sent=0,
            chunks_total=0,
            telegram_message_id=None,
            error=err,
            status="failed",
            chat_id=chat_id,
        )

    chunks = split_text_into_chunks(message, max_chunk_size=4000)
    if not chunks:
        err = f"Empty notification message for user {target_user}"
        logger.warning(err)
        return TelegramNotificationResult(
            success=False,
            chunks_sent=0,
            chunks_total=0,
            telegram_message_id=None,
            error=err,
            status="failed",
            chat_id=chat_id,
        )

    telegram_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    chunks_total = len(chunks)
    chunks_sent = 0
    last_message_id: str | None = None
    last_error: str | None = None

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            for i, chunk in enumerate(chunks):
                if i > 0 and delay_between_chunks > 0:
                    await asyncio.sleep(delay_between_chunks)

                payload: dict[str, Any] = {
                    "chat_id": chat_id,
                    "text": chunk,
                }
                if parse_mode:
                    payload["parse_mode"] = parse_mode
                if disable_notification:
                    payload["disable_notification"] = True

                # Attach inline_keyboard only to the last chunk
                if inline_keyboard and i == chunks_total - 1:
                    payload["reply_markup"] = {"inline_keyboard": inline_keyboard}

                resp = await client.post(telegram_url, json=payload)
                if resp.status_code != 200 and parse_mode:
                    error_desc = resp.text.lower()
                    if "can't parse entities" in error_desc or "entity" in error_desc:
                        logger.warning(
                            f"Telegram {parse_mode} parse failed ({resp.text}), retrying chunk {i + 1}/{chunks_total} as plain text..."
                        )
                        fallback_payload = dict(payload)
                        fallback_payload.pop("parse_mode", None)
                        resp = await client.post(telegram_url, json=fallback_payload)

                if resp.status_code == 200:
                    chunks_sent += 1
                    try:
                        resp_data = resp.json()
                        if isinstance(resp_data, dict):
                            result_obj = resp_data.get("result", {})
                            if isinstance(result_obj, dict) and "message_id" in result_obj:
                                last_message_id = str(result_obj["message_id"])
                    except Exception as json_err:
                        logger.debug(f"Could not parse message_id from Telegram response: {json_err}")

                    logger.info(
                        f"Notification chunk {i + 1}/{chunks_total} sent successfully to {target_user} ({chat_id})"
                    )
                else:
                    last_error = resp.text
                    logger.error(f"Failed to send Telegram notification chunk {i + 1}/{chunks_total}: {resp.text}")
                    break

        if chunks_sent == chunks_total and chunks_total > 0:
            status = "sent"
            success = True
        elif chunks_sent > 0:
            status = "partial"
            success = False
        else:
            status = "failed"
            success = False

        return TelegramNotificationResult(
            success=success,
            chunks_sent=chunks_sent,
            chunks_total=chunks_total,
            telegram_message_id=last_message_id,
            error=last_error,
            status=status,
            chat_id=chat_id,
        )
    except Exception as e:
        logger.error(f"Error sending Telegram notification: {e}")
        status = "partial" if chunks_sent > 0 else "failed"
        return TelegramNotificationResult(
            success=False,
            chunks_sent=chunks_sent,
            chunks_total=chunks_total,
            telegram_message_id=last_message_id,
            error=str(e),
            status=status,
            chat_id=chat_id,
        )


# --- Exocortex MCP Client Helper ---
async def _invoke_mcp_tool(
    tool_name: str,
    arguments: dict,
    thread_id: str | None = None,
    user_id: str | None = None,
) -> str:
    """Invoca una herramienta en el servidor MCP Streamable HTTP de Exocortex."""
    if user_id and "user_id" not in arguments:
        arguments["user_id"] = user_id
    if thread_id and str(thread_id) in ACTIVE_STATUS_QUEUES:
        with contextlib.suppress(Exception):
            tool_friendly = tool_name.replace("brain_", "").replace("_", " ").title()
            ACTIVE_STATUS_QUEUES[str(thread_id)].put_nowait(f"🧠 Exocortex Brain: {tool_friendly}...")
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": tool_name,
            "arguments": arguments,
        },
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(EXOCORTEX_MCP_URL, json=payload, headers=headers)
            if response.status_code != 200:
                return f"Error connecting to Exocortex MCP: HTTP {response.status_code} - {response.text}"

            result_data = None
            for line in response.text.splitlines():
                if line.startswith("data: "):
                    json_str = line[6:].strip()
                    try:
                        data = json.loads(json_str)
                        if "result" in data:
                            result_data = data["result"]
                            break
                        if "error" in data:
                            return f"Exocortex MCP Error: {data['error']}"
                    except json.JSONDecodeError:
                        continue

            if result_data:
                if "structuredContent" in result_data:
                    return json.dumps(result_data["structuredContent"], ensure_ascii=False, indent=2)
                if "content" in result_data and len(result_data["content"]) > 0:
                    return result_data["content"][0].get("text", str(result_data["content"]))
                return json.dumps(result_data, ensure_ascii=False)
            return response.text
    except httpx.TimeoutException:
        return "Exocortex MCP request timed out."
    except Exception as e:
        logger.error(f"Error calling Exocortex MCP tool '{tool_name}': {e}")
        return f"Error contacting Exocortex: {str(e)}"


# --- Tools ---


async def _request_biometric_expert(query: str, user_id: str) -> str:
    """Llama al servicio del Biometric Expert pasando la identidad del usuario sin defaults cableados."""
    if not user_id:
        return "Error: User ID no especificado para consultar al Biometric Expert."
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                BIOMETRIC_API_URL,
                json={"messages": [{"role": "user", "content": query}], "user": user_id},
                headers={"X-User-ID": user_id},
                timeout=300.0,
            )
            if response.status_code == 200:
                data = response.json()
                try:
                    return data["choices"][0]["message"]["content"]
                except (KeyError, IndexError):
                    return data.get("response", str(data))
            else:
                return f"Error from Biometric Expert: {response.status_code} - {response.text}"
    except httpx.TimeoutException:
        return "The Biometric Expert is taking too long to respond. Please wait a moment."
    except Exception as e:
        return f"An error occurred while reaching the Biometric Expert: {str(e)}"


@tool
async def call_biometric_expert(
    query: str,
    user_id: Annotated[str, InjectedState("user_id")],
) -> str:
    """Calls the Biometric Expert Agent to get health, Garmin, or profile data."""
    return await _request_biometric_expert(query, user_id)


# --- Exocortex Brain Tools ---


@tool
async def search_brain(
    query: str,
    user_id: Annotated[str, InjectedState("user_id")],
    space_id: str | None = None,
    limit: int = 5,
) -> str:
    """Busca conocimiento previo, decisiones históricas, notas de arquitectura o workflows en el Exocortex Brain.

    space_id puede ser 'personal', 'shared' o 'work' (opcional, por defecto busca en todos los espacios permitidos para el usuario).
    """
    args: dict[str, Any] = {"query": query, "limit": limit, "user_id": user_id}
    if space_id is not None:
        args["space_id"] = space_id
    return await _invoke_mcp_tool("brain_search", args, user_id=user_id)


@tool
async def remember_in_brain(
    content: str,
    title: str,
    user_id: Annotated[str, InjectedState("user_id")],
    space_id: str = "work",
) -> str:
    """Almacena conocimiento duradero, notas importantes o decisiones en el Vault del Exocortex Brain.

    space_id puede ser 'personal', 'shared' o 'work'. El backend resuelve el espacio real según la identidad del usuario.
    """
    return await _invoke_mcp_tool(
        "brain_remember",
        {"content": content, "title": title, "space_id": space_id, "user_id": user_id},
        user_id=user_id,
    )


@tool
async def get_brain_health() -> str:
    """Consulta el estado de salud de los componentes de Exocortex (Vault, Gateway y Neo4j)."""
    return await _invoke_mcp_tool("brain_health", {})


@tool
async def get_workflow(workflow_id: str) -> str:
    """Obtiene los detalles y referencias de un workflow específico del Exocortex Brain por su ID."""
    return await _invoke_mcp_tool("brain_get_workflow", {"workflow_id": workflow_id})


@tool
async def register_intent_in_brain(
    title: str,
    goal_description: str,
    target_event_timestamp: str,
    decision_horizon_hours: int = 24,
    eval_tool_target: str = "weather_check",
    eval_params: dict | None = None,
    space_id: str = "personal",
) -> str:
    """Registra una intención condicional o alerta preventiva en el Vault de Exocortex Brain para ejecución futura sin consumo de tokens."""
    args = {
        "title": title,
        "goal_description": goal_description,
        "target_event_timestamp": target_event_timestamp,
        "decision_horizon_hours": decision_horizon_hours,
        "eval_tool_target": eval_tool_target,
        "eval_params": eval_params or {},
        "space_id": space_id,
    }
    return await _invoke_mcp_tool("brain_register_intent", args)


@tool
async def get_intent_from_brain(intent_id: str) -> str:
    """Recupera los detalles de una intención registrada en el Exocortex Brain mediante su ID."""
    return await _invoke_mcp_tool("brain_get_intent", {"intent_id": intent_id})


@tool
async def update_intent_in_brain(intent_id: str, status: str, context_data: dict | None = None) -> str:
    """Actualiza el estado de una intención en el Brain ('active', 'notified', 'dismissed', 'expired')."""
    return await _invoke_mcp_tool(
        "brain_update_intent_status",
        {
            "intent_id": intent_id,
            "status": status,
            "context_data": context_data or {},
        },
    )


@tool
async def create_space_in_brain(name: str, owner: str, space_type: str = "work", description: str = "") -> str:
    """Crea un nuevo espacio de conocimiento en el Exocortex Brain (ej: work-dataart, work-consultora-x)."""
    return await _invoke_mcp_tool(
        "brain_create_space",
        {
            "name": name,
            "owner": owner,
            "space_type": space_type,
            "description": description,
        },
    )


async def get_user_allowed_spaces(user_id: str | None) -> list[str]:
    """Retrieve allowed knowledge spaces from Exocortex Brain or deterministic fallback."""
    if not user_id:
        return ["work"]
    try:
        res = await _invoke_mcp_tool("brain_list_spaces", {"user_id": user_id})
        data = json.loads(res)
        if isinstance(data, dict) and "spaces" in data:
            return [s["name"] if isinstance(s, dict) else str(s) for s in data["spaces"]]
        if isinstance(data, list):
            return [s["name"] if isinstance(s, dict) else str(s) for s in data]
    except Exception as e:
        logger.debug(f"Could not fetch spaces from brain MCP for {user_id}: {e}")

    normalized = user_id.strip().lower()
    if normalized == "fsirio":
        return ["personal-fsirio", "shared", "work"]
    if normalized == "mercedes":
        return ["personal-mercedes", "shared"]
    return ["work"]


# --- Weather Tool (Open-Meteo) ---


@tool
async def get_weather_forecast(location: str = "Tigre, Buenos Aires", days: int = 3) -> str:
    """Obtiene el pronóstico del clima determinista sin costo ni API key usando Open-Meteo. Ideal para evaluar asados, actividades al aire libre y deportes."""
    # Coordenadas Tigre / Rincón de Milberg por defecto
    lat, lon = -34.426, -58.579
    url = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&daily=temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,windspeed_10m_max&timezone=America/Argentina/Buenos_Aires&forecast_days={min(days, 7)}"

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return f"Error consultando el clima: HTTP {resp.status_code}"
            data = resp.json()
            daily = data.get("daily", {})
            dates = daily.get("time", [])
            t_max = daily.get("temperature_2m_max", [])
            t_min = daily.get("temperature_2m_min", [])
            precip = daily.get("precipitation_sum", [])
            prob = daily.get("precipitation_probability_max", [])
            wind = daily.get("windspeed_10m_max", [])

            lines = [f"🌤️ **Pronóstico Meteorológico para {location}**:"]
            for i, d in enumerate(dates):
                cond = "☀️ Despejado/Bueno"
                if prob[i] > 60 or precip[i] > 5:
                    cond = "🌧️ Lluvia probable"
                elif prob[i] > 30 or precip[i] > 1:
                    cond = "⛅ Inestable / Posibles lloviznas"

                lines.append(
                    f"📅 **{d}**: {cond} | Temp: {t_min[i]}°C a {t_max[i]}°C | Lluvia: {precip[i]}mm ({prob[i]}% prob) | Viento: {wind[i]} km/h"
                )
            return "\n\n".join(lines)
    except Exception as e:
        return f"Error obteniendo pronóstico del clima: {e}"


# --- Scheduled Tasks Engine Handler ---


async def execute_scheduled_job(
    job_id: str, task_type: str, user_id: str, chat_id: str, title: str, payload: dict, intent_id: str | None = None
):
    """Ejecutor disparado por APScheduler cuando llega el trigger_time."""
    logger.info(f"⏰ Ejecutando tarea programada [{job_id}] para {user_id}: {title} ({task_type})")

    if task_type == "weather_check":
        forecast = await get_weather_forecast.ainvoke(
            {"location": payload.get("location", "Tigre, Buenos Aires"), "days": 3}
        )
        msg = f"🔔 <b>Alerta Programada: {html.escape(title)}</b>\n\n{forecast}\n\n<i>Evaluación automática completada con cero tokens en espera.</i>"
        inline_kb = [
            [
                {"text": "🥩 Mantener Plan", "callback_data": f"keep_plan:{job_id}"},
                {"text": "❌ Cancelar/Cambiar", "callback_data": f"change_plan:{job_id}"},
            ]
        ]
        res = await send_telegram_notification(user_id, msg, inline_keyboard=inline_kb)
        r_chat_id = getattr(res, "chat_id", None) or chat_id
        log_notification(
            agent_id="scheduler:weather_check",
            user_id=user_id,
            chat_id=r_chat_id,
            message=msg,
            parse_mode="HTML",
            status=getattr(res, "status", "sent"),
            telegram_message_id=getattr(res, "telegram_message_id", None),
            error=getattr(res, "error", None),
            chunks_total=getattr(res, "chunks_total", 1),
            chunks_sent=getattr(res, "chunks_sent", 1),
        )
        await record_proactive_notification("scheduler", user_id, msg, chat_id=r_chat_id)
        if intent_id:
            await update_intent_in_brain.ainvoke(
                {"intent_id": intent_id, "status": "notified", "context_data": {"forecast_snippet": forecast[:200]}}
            )

    elif task_type == "reminder":
        rem_msg = payload.get("message", title)
        msg = f"⏰ <b>Recordatorio: {html.escape(title)}</b>\n\n{html.escape(rem_msg)}"
        res = await send_telegram_notification(user_id, msg)
        r_chat_id = getattr(res, "chat_id", None) or chat_id
        log_notification(
            agent_id="scheduler:reminder",
            user_id=user_id,
            chat_id=r_chat_id,
            message=msg,
            parse_mode="HTML",
            status=getattr(res, "status", "sent"),
            telegram_message_id=getattr(res, "telegram_message_id", None),
            error=getattr(res, "error", None),
            chunks_total=getattr(res, "chunks_total", 1),
            chunks_sent=getattr(res, "chunks_sent", 1),
        )
        await record_proactive_notification("scheduler", user_id, msg, chat_id=r_chat_id)
        if intent_id:
            await update_intent_in_brain.ainvoke({"intent_id": intent_id, "status": "notified"})

    elif task_type == "worker_execute":
        task_prompt = payload.get("task", title)
        target_project = payload.get("target_project", "")
        msg = f"🚀 <b>Ejecutando Tarea Programada de Worker</b>:\n\n<b>Tarea:</b> {html.escape(task_prompt)}\n<b>Proyecto:</b> {html.escape(target_project or 'default')}"
        res = await send_telegram_notification(user_id, msg)
        r_chat_id = getattr(res, "chat_id", None) or chat_id
        log_notification(
            agent_id="scheduler:worker_execute",
            user_id=user_id,
            chat_id=r_chat_id,
            message=msg,
            parse_mode="HTML",
            status=getattr(res, "status", "sent"),
            telegram_message_id=getattr(res, "telegram_message_id", None),
            error=getattr(res, "error", None),
            chunks_total=getattr(res, "chunks_total", 1),
            chunks_sent=getattr(res, "chunks_sent", 1),
        )
        await record_proactive_notification("scheduler", user_id, msg, chat_id=r_chat_id)
        # Launch async worker
        asyncio.create_task(
            run_background_worker_task(
                user_id=user_id, chat_id=chat_id, task=task_prompt, target_project=target_project
            )
        )

    update_scheduled_task_status(job_id, "triggered")


# --- Scheduling Tools ---


@tool
async def schedule_task(
    title: str,
    trigger_time_iso: str,
    task_type: str,
    payload: dict,
    user_id: Annotated[str, InjectedState("user_id")],
    thread_id: Annotated[str, InjectedState("thread_id")],
    reminder_lead_hours: int = 24,
) -> str:
    """Programa una tarea o recordatorio condicional para el futuro (formato ISO 8601, ej: '2026-09-13T10:00:00-03:00').
    Tipos soportados: 'weather_check', 'reminder', 'worker_execute'."""
    try:
        trigger_dt = datetime.fromisoformat(trigger_time_iso)
    except Exception as e:
        return (
            f"Error en formato de fecha/hora: {e}. Debe ser ISO 8601 con zona horaria (ej: 2026-09-13T10:00:00-03:00)."
        )

    job_id = f"job_{uuid.uuid4().hex[:10]}"
    task_id = f"task_{uuid.uuid4().hex[:10]}"

    intent_id = None
    # If it's a weather check or preventive alert, register intent in Exocortex Brain
    if task_type in ("weather_check", "reminder"):
        try:
            intent_res = await register_intent_in_brain.ainvoke(
                {
                    "title": title,
                    "goal_description": json.dumps(payload),
                    "target_event_timestamp": trigger_time_iso,
                    "decision_horizon_hours": reminder_lead_hours,
                    "eval_tool_target": task_type,
                    "eval_params": payload,
                    "space_id": "personal",
                }
            )
            # Parse intent ID if available
            with contextlib.suppress(Exception):
                intent_data = json.loads(intent_res)
                intent_id = intent_data.get("id") or intent_data.get("intent_id")
        except Exception as e:
            logger.warning(f"Could not register intent in Brain: {e}")

    # Register in SQLite
    register_scheduled_task(
        task_id, job_id, intent_id, user_id, str(thread_id), title, task_type, payload, trigger_time_iso
    )

    # Schedule in APScheduler
    scheduler.add_job(
        execute_scheduled_job,
        "date",
        run_date=trigger_dt,
        id=job_id,
        args=[job_id, task_type, user_id, str(thread_id), title, payload, intent_id],
        replace_existing=True,
        misfire_grace_time=3600,
    )

    logger.info(f"✅ Tarea [{title}] programada con éxito para {trigger_time_iso} (Job ID: {job_id})")
    return f"✅ Tarea '{title}' agendada exitosamente para el {trigger_time_iso}.\n• Job ID: `{job_id}`\n• Tipo: {task_type}\n• Espera activa: 0 tokens (reactivación automática)."


@tool
async def list_scheduled_tasks() -> str:
    """Lista las tareas y recordatorios actualmente agendados y pendientes de ejecución."""
    tasks = list_active_scheduled_tasks()
    if not tasks:
        return "📅 No hay tareas programadas pendientes."
    lines = ["📅 **Tareas Programadas Activas**:"]
    for t in tasks:
        lines.append(
            f"• **{t['title']}** (ID: `{t['job_id']}`)\n  ⏰ Fecha: {t['trigger_time']}\n  📌 Tipo: {t['task_type']}"
        )
    return "\n\n".join(lines)


@tool
async def cancel_scheduled_task(job_id: str) -> str:
    """Cancela una tarea programada mediante su job_id."""
    job = scheduler.get_job(job_id)
    task = get_scheduled_task_by_job_id(job_id)

    if not job and not task:
        return f"⚠️ Tarea programada `{job_id}` no encontrada (not_found)."

    if job:
        with contextlib.suppress(Exception):
            scheduler.remove_job(job_id)

    if task and task.get("status") in ("cancelled", "triggered", "expired"):
        return f"⚠️ La tarea `{job_id}` ya se encontraba en estado '{task['status']}'."

    update_scheduled_task_status(job_id, "cancelled")
    return f"❌ Tarea `{job_id}` cancelada correctamente."


# --- Multi-Worker Execution Logic & Model Configuration ---

DEFAULT_WORKER_MODEL = os.getenv("DEFAULT_WORKER_MODEL", "gemini-4-hydrogen-medium")
DEFAULT_WORKER_EFFORT = os.getenv("DEFAULT_WORKER_EFFORT", "medium")
VALID_WORKER_EFFORTS = ("low", "medium", "high", "xhigh", "max")

WORKER_MODEL_CATALOG: dict[str, dict[str, str]] = {
    "gemini-4-hydrogen-low": {"label": "Gemini 4 Hydrogen (Low)", "default_effort": "low"},
    "gemini-4-hydrogen-medium": {"label": "Gemini 4 Hydrogen (Medium)", "default_effort": "medium"},
    "gemini-4-hydrogen-high": {"label": "Gemini 4 Hydrogen (High)", "default_effort": "high"},
    "gemini-4-hydrogen-xhigh": {"label": "Gemini 4 Hydrogen (XHigh)", "default_effort": "xhigh"},
    "gemini-4-argon-low": {"label": "Gemini 4 Argon (Low)", "default_effort": "low"},
    "gemini-4-argon-medium": {"label": "Gemini 4 Argon (Medium)", "default_effort": "medium"},
    "gemini-4-argon-high": {"label": "Gemini 4 Argon (High)", "default_effort": "high"},
    "gemini-3.8-flash-low": {"label": "Gemini 3.8 Flash (Low)", "default_effort": "low"},
    "gemini-3.8-flash-medium": {"label": "Gemini 3.8 Flash (Medium)", "default_effort": "medium"},
    "gemini-3.8-flash-high": {"label": "Gemini 3.8 Flash (High)", "default_effort": "high"},
    "claude-opus-5-5-low": {"label": "Claude Opus 5.5 (Low)", "default_effort": "low"},
    "claude-opus-5-5-medium": {"label": "Claude Opus 5.5 (Medium)", "default_effort": "medium"},
    "claude-opus-5-5-high": {"label": "Claude Opus 5.5 (High)", "default_effort": "high"},
    "claude-sonnet-5-5-low": {"label": "Claude Sonnet 5.5 (Low)", "default_effort": "low"},
    "claude-sonnet-5-5-medium": {"label": "Claude Sonnet 5.5 (Medium)", "default_effort": "medium"},
    "claude-sonnet-5-5-high": {"label": "Claude Sonnet 5.5 (High)", "default_effort": "high"},
    "gpt-oss-120b-medium": {"label": "GPT-OSS 120B (Medium)", "default_effort": "medium"},
}


def resolve_worker_model_and_effort(
    model_query: str | None = None,
    effort_query: str | None = None,
) -> tuple[str, str] | None:
    """Resuelve un nombre, alias o ID de modelo del Worker (ej: 'sonnet high', 'opus', 'argon medium')
    al par canónico (model_id, effort) soportado por `agy` CLI."""
    if not model_query or not model_query.strip():
        return None

    q = model_query.strip().lower()
    explicit_effort = effort_query.strip().lower() if effort_query and effort_query.strip() else None
    if explicit_effort and explicit_effort not in VALID_WORKER_EFFORTS:
        explicit_effort = None

    # 1. Coincidencia exacta en el catálogo
    if q in WORKER_MODEL_CATALOG:
        eff = explicit_effort or WORKER_MODEL_CATALOG[q]["default_effort"]
        return q, eff

    # 2. Detectar nivel de esfuerzo implícito en la consulta si no se pasó explícito
    inferred_effort = explicit_effort
    if not inferred_effort:
        if re.search(r"\b(low|bajo|lite)\b", q):
            inferred_effort = "low"
        elif re.search(r"\b(high|alto|max|xhigh)\b", q):
            inferred_effort = "high"
        elif re.search(r"\b(medium|medio|med|normal)\b", q):
            inferred_effort = "medium"

    eff_suffix = inferred_effort if inferred_effort in ("low", "medium", "high") else "medium"

    # 3. Mapeo por familia de modelo
    if "hydrogen" in q:
        h_suffix = "xhigh" if "xhigh" in q else eff_suffix
        model_id = f"gemini-4-hydrogen-{h_suffix}"
        return model_id, (explicit_effort or h_suffix)

    if any(k in q for k in ("argon", "gemini 4", "gemini-4")):
        model_id = f"gemini-4-argon-{eff_suffix}"
        return model_id, (explicit_effort or eff_suffix)

    if any(k in q for k in ("flash", "gemini 3.8", "gemini-3.8", "3.8", "gemini")):
        model_id = f"gemini-3.8-flash-{eff_suffix}"
        return model_id, (explicit_effort or eff_suffix)

    if "opus" in q:
        model_id = f"claude-opus-5-5-{eff_suffix}"
        return model_id, (explicit_effort or eff_suffix)

    if any(k in q for k in ("sonnet", "claude")):
        model_id = f"claude-sonnet-5-5-{eff_suffix}"
        return model_id, (explicit_effort or eff_suffix)

    if any(k in q for k in ("gpt", "oss", "120b")):
        return "gpt-oss-120b-medium", (explicit_effort or "medium")

    return None


def get_active_worker_config(
    model_override: str | None = None,
    effort_override: str | None = None,
) -> tuple[str, str]:
    """Obtiene el (model_id, effort) activo para el Worker (considerando override puntual o SQLite)."""
    if model_override and model_override.strip():
        resolved = resolve_worker_model_and_effort(model_override, effort_override)
        if resolved:
            return resolved

    saved_model = get_system_setting("worker_model", DEFAULT_WORKER_MODEL) or DEFAULT_WORKER_MODEL
    default_eff_for_model = WORKER_MODEL_CATALOG.get(saved_model, {}).get("default_effort", DEFAULT_WORKER_EFFORT)
    saved_effort = get_system_setting("worker_effort", default_eff_for_model) or default_eff_for_model

    if effort_override and effort_override.strip().lower() in VALID_WORKER_EFFORTS:
        saved_effort = effort_override.strip().lower()

    return saved_model, saved_effort


async def run_ssh_worker_command(
    task: str,
    target_project: str,
    q: asyncio.Queue | None = None,
    mode: str = "sync",
    on_input_required: Any | None = None,
    on_critical_error: Any | None = None,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> tuple[int, str, str]:
    """Helper base para ejecutar el Antigravity Worker mediante SSH en el host."""
    clean_project = target_project.strip().lstrip("~").lstrip("/")
    if clean_project and clean_project not in (".", "home", "root"):
        workspace_dir = f"/home/{HOST_SSH_USER}/{clean_project}"
    else:
        workspace_dir = f"/home/{HOST_SSH_USER}"

    key_path = SSH_KEY_PATH
    with contextlib.suppress(PermissionError, OSError):
        if not Path(key_path).exists() and Path("/root/.ssh/id_rsa").exists():
            key_path = "/root/.ssh/id_rsa"

    timeout_seconds = get_worker_async_timeout() if mode == "async" else get_worker_sync_timeout()
    timeout_flag = format_duration_for_agy(timeout_seconds)

    active_model, active_effort = get_active_worker_config(model_override, effort_override)

    cmd_flags = (
        "--dangerously-skip-permissions "
        f"--model {shlex.quote(active_model)} "
        f"--effort {shlex.quote(active_effort)} "
        f"--print-timeout {timeout_flag} "
        "--output-format stream-json"
    )
    remote_cmd = (
        f'export PATH="/home/{HOST_SSH_USER}/.local/bin:/usr/local/bin:$PATH" && '
        f"if [ -d {shlex.quote(workspace_dir)} ]; then cd {shlex.quote(workspace_dir)}; "
        f"else cd /home/{HOST_SSH_USER}; fi && agy {cmd_flags} -p {shlex.quote(task)}"
    )
    ssh_cmd = [
        "ssh",
        "-i",
        key_path,
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "ConnectTimeout=10",
        f"{HOST_SSH_USER}@{HOST_SSH_IP}",
        remote_cmd,
    ]

    proc = await asyncio.create_subprocess_exec(
        *ssh_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    stdout_lines = []
    final_result = None

    async def read_stdout_stream():
        nonlocal final_result
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            line_str = line.decode("utf-8", errors="replace").strip()
            if not line_str:
                continue
            stdout_lines.append(line_str)
            try:
                data = json.loads(line_str)
                ev = data.get("event")
                if ev == "step_update":
                    su = data.get("step_update", {})
                    idx = su.get("step_index", 0)
                    stype = su.get("step_type", "")
                    state = su.get("state", "")
                    tool_name = su.get("tool_name") or ""
                    delta = su.get("text_delta", "")

                    # Check for input required
                    is_input_req = False
                    input_desc = ""
                    if tool_name == "ask_question" or state == "waiting_for_input":
                        is_input_req = True
                        input_desc = delta.strip() if delta else (tool_name or state)
                    elif (
                        check_needs_input(state)
                        or check_needs_input(stype)
                        or (tool_name and check_needs_input(tool_name))
                        or (
                            delta
                            and tool_name not in ("write_to_file", "replace_file_content", "view_file")
                            and check_needs_input(delta)
                        )
                    ):
                        is_input_req = True
                        input_desc = delta.strip() if delta else f"{stype or state}: {tool_name}"

                    # Check for critical error
                    is_crit_err = False
                    err_desc = ""
                    if state in ("error", "failed", "crashed") or "error" in su:
                        is_crit_err = True
                        err_desc = str(su.get("error") or delta or state)
                    elif check_critical_error(delta):
                        is_crit_err = True
                        err_desc = delta.strip()

                    if tool_name:
                        msg = f"⚙️ Worker (Paso {idx}): ejecutando {tool_name}..."
                    elif delta:
                        snippet = delta.strip()[:60]
                        msg = f"🧠 Worker (Paso {idx}): {snippet}..."
                    elif stype == "agent_response":
                        msg = f"🧠 Worker (Paso {idx}): analizando código..."
                    else:
                        msg = f"🔍 Worker (Paso {idx}): {stype or state}..."

                    if is_input_req:
                        req_msg = f"🔔 Worker requiere input/aprobación (Paso {idx}): {input_desc}"
                        if on_input_required:
                            await on_input_required(req_msg)
                        if q:
                            await q.put(req_msg)
                    elif is_crit_err:
                        crit_msg = f"🚨 Worker reportó error crítico (Paso {idx}): {err_desc}"
                        if on_critical_error:
                            await on_critical_error(crit_msg)
                        if q:
                            await q.put(crit_msg)
                    elif q:
                        await q.put(msg)

                elif ev == "result":
                    res = data.get("result", {})
                    if "response" in res:
                        final_result = res["response"]
                elif ev == "error":
                    err_detail = data.get("error") or data.get("message") or line_str
                    if on_critical_error:
                        await on_critical_error(f"🚨 Error en Worker: {err_detail}")
                    if q:
                        await q.put(f"🚨 Error: {err_detail}")
            except json.JSONDecodeError:
                if check_needs_input(line_str):
                    req_msg = f"🔔 Worker requiere input/aprobación: {line_str}"
                    if on_input_required:
                        await on_input_required(req_msg)
                    if q:
                        await q.put(req_msg)
                elif check_critical_error(line_str):
                    crit_msg = f"🚨 Worker error crítico: {line_str}"
                    if on_critical_error:
                        await on_critical_error(crit_msg)
                    if q:
                        await q.put(crit_msg)

    try:
        await asyncio.wait_for(
            asyncio.gather(read_stdout_stream(), proc.wait()),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        with contextlib.suppress(Exception):
            proc.kill()
        return -1, "", f"Timeout: El Worker superó {format_timeout_human(timeout_seconds)} de ejecución."

    stderr = await proc.stderr.read()
    stderr_str = stderr.decode("utf-8", errors="replace").strip()
    stdout_str = final_result if final_result else "\n".join(stdout_lines)

    return proc.returncode, stdout_str, stderr_str


async def run_background_worker_task(
    user_id: str,
    chat_id: str,
    task: str,
    target_project: str,
    model_override: str | None = None,
    effort_override: str | None = None,
):
    """Tarea en segundo plano para Workers asíncronos con reportes de estado a Telegram."""
    worker_id = f"worker_{uuid.uuid4().hex[:8]}"
    register_background_worker(worker_id, user_id, chat_id, task, target_project)

    status_q = asyncio.Queue()
    progress_mode = get_worker_progress_mode()
    heartbeat_interval = get_worker_heartbeat_interval()
    start_time = asyncio.get_event_loop().time()
    last_reported_time = start_time
    last_activity_time = start_time
    last_status = "Iniciando worker..."

    async def periodic_reporter():
        nonlocal last_reported_time, last_status, last_activity_time
        while True:
            if heartbeat_interval < 1.0:
                check_interval = max(0.01, heartbeat_interval / 2)
            else:
                check_interval = 1.0 if progress_mode == "periodic" else min(5.0, heartbeat_interval / 4)
            await asyncio.sleep(check_interval)
            now = asyncio.get_event_loop().time()

            if progress_mode == "periodic":
                periodic_interval = heartbeat_interval if heartbeat_interval < 45.0 else 45.0
                report_threshold = (
                    max(0.05, periodic_interval - 5.0) if periodic_interval >= 5.0 else periodic_interval * 0.8
                )
                if last_status and (now - last_reported_time >= report_threshold):
                    msg = f"⏳ <b>Avance Worker (`{worker_id}`)</b>:\n<i>{html.escape(last_status)}</i>"
                    await send_telegram_notification(user_id, msg)
                    update_background_worker_progress(worker_id, last_status)
                    last_reported_time = now
            else:
                # Mode "final_only": Heartbeat silencioso salvo que supere heartbeat_interval sin actividad
                if (now - last_activity_time >= heartbeat_interval) and (
                    now - last_reported_time >= heartbeat_interval
                ):
                    elapsed_min = max(1, int((now - start_time) // 60))
                    msg = (
                        f"⏳ <b>Tarea en curso (`{worker_id}`)</b>:\n"
                        f"{elapsed_min} min transcurridos sin novedades.\n"
                        f"Último estado: <i>{html.escape(last_status)}</i>"
                    )
                    await send_telegram_notification(user_id, msg)
                    update_background_worker_progress(worker_id, f"Heartbeat: {elapsed_min} min transcurridos")
                    last_reported_time = now

    reporter_task = asyncio.create_task(periodic_reporter())

    async def drain_queue():
        nonlocal last_status, last_activity_time
        while True:
            item = await status_q.get()
            if item is None:
                break
            last_status = item
            last_activity_time = asyncio.get_event_loop().time()

    drain_task = asyncio.create_task(drain_queue())

    last_notified_input = ""
    last_notified_input_time = 0.0

    async def handle_input_required(detail: str):
        nonlocal last_notified_input, last_notified_input_time
        now = asyncio.get_event_loop().time()
        if detail == last_notified_input and (now - last_notified_input_time < 30):
            return
        last_notified_input = detail
        last_notified_input_time = now

        msg = (
            f"🔔 <b>Worker Requiere Atención (`{worker_id}`)</b>:\n\n"
            f"<b>Tarea:</b> {html.escape(task)}\n\n"
            f"<i>{html.escape(detail)}</i>"
        )
        await send_telegram_notification(user_id, msg)
        await record_proactive_notification("antigravity_worker", user_id, msg, chat_id=str(chat_id))
        update_background_worker_progress(worker_id, f"Requiere input: {detail[:200]}")

    last_notified_error = ""
    last_notified_error_time = 0.0

    async def handle_critical_error(detail: str):
        nonlocal last_notified_error, last_notified_error_time
        now = asyncio.get_event_loop().time()
        if detail == last_notified_error and (now - last_notified_error_time < 30):
            return
        last_notified_error = detail
        last_notified_error_time = now

        msg = (
            f"🚨 <b>Error Crítico en Worker (`{worker_id}`)</b>:\n\n"
            f"<b>Tarea:</b> {html.escape(task)}\n\n"
            f"<i>{html.escape(detail)}</i>"
        )
        await send_telegram_notification(user_id, msg)
        await record_proactive_notification("antigravity_worker", user_id, msg, chat_id=str(chat_id))
        update_background_worker_progress(worker_id, f"Error crítico: {detail[:200]}")

    returncode, stdout_str, stderr_str = await run_ssh_worker_command(
        task,
        target_project,
        q=status_q,
        mode="async",
        on_input_required=handle_input_required,
        on_critical_error=handle_critical_error,
        model_override=model_override,
        effort_override=effort_override,
    )
    await status_q.put(None)
    reporter_task.cancel()
    with contextlib.suppress(Exception):
        await drain_task

    if returncode == 0:
        complete_background_worker(worker_id, "completed", stdout_str)
        snippet = stdout_str[:2500] + ("\n\n...[Respuesta recortada por tamaño]" if len(stdout_str) > 2500 else "")
        final_msg = f"✅ <b>Worker Completado con Éxito (`{worker_id}`)</b>:\n\n<b>Tarea:</b> {html.escape(task)}\n\n<b>Resultado:</b>\n{snippet}"
    else:
        complete_background_worker(worker_id, "failed", stderr_str or stdout_str)
        final_msg = (
            f"❌ <b>Worker Falló (`{worker_id}`)</b>:\n\n<b>Error:</b>\n{html.escape(stderr_str or stdout_str[:500])}"
        )

    res = await send_telegram_notification(user_id, final_msg)
    r_chat_id = getattr(res, "chat_id", None) or str(chat_id)
    log_notification(
        agent_id="antigravity_worker",
        user_id=user_id,
        chat_id=r_chat_id,
        message=final_msg,
        parse_mode="HTML",
        status=getattr(res, "status", "sent"),
        telegram_message_id=getattr(res, "telegram_message_id", None),
        error=getattr(res, "error", None),
        chunks_total=getattr(res, "chunks_total", 1),
        chunks_sent=getattr(res, "chunks_sent", 1),
    )
    await record_proactive_notification("antigravity_worker", user_id, final_msg, chat_id=r_chat_id)


@tool
async def get_conversation_state_info(
    limit: int = 15,
    user_id: Annotated[str, InjectedState("user_id")] = "",
    thread_id: Annotated[str, InjectedState("thread_id")] = "",
) -> str:
    """Consulta de forma instantánea y sin usar SSH el resumen del historial persistido (`chat_messages`) y notificaciones recientes de este hilo conversacional."""
    t_id = str(thread_id or get_telegram_id(user_id) or "")
    if not t_id:
        return "No se pudo determinar el thread_id actual."
    recent_rows = get_chat_messages(thread_id=t_id, limit=500)
    total_db = len(recent_rows)
    tail_rows = recent_rows[-max(1, min(limit, 50)) :]
    lines = [
        f"🧠 **Estado de Memoria del Hilo (`{t_id}`)**:",
        f"• **Mensajes registrados en `chat_messages` (SQLite):** {total_db}",
        f"• **Últimos {len(tail_rows)} mensajes registrados:**",
    ]
    for r in tail_rows:
        src_tag = "🔔 notif" if r.get("source") == "notification" else f"💬 {r.get('role')}"
        ing_tag = (
            "✅ vault"
            if r.get("ingested_to_brain") == 1
            else ("⏭️ skip" if r.get("ingested_to_brain") == 2 else "⏳ pend")
        )
        snippet = str(r.get("content", "")).replace("\n", " ")[:120]
        lines.append(f"  - `#{r['id']}` [{src_tag} | {ing_tag}] ({r.get('created_at', '')[:19]}): {snippet}")
    return "\n\n".join(lines)


@tool
async def manage_worker_model(
    action: str = "status",
    model_name: str | None = None,
    effort: str | None = None,
    user_id: Annotated[str, InjectedState("user_id")] = "",
) -> str:
    """Consulta, lista o cambia el modelo LLM predeterminado del Agente Worker (Antigravity `agy` CLI).
    - action='status': Muestra el modelo y effort actualmente configurados como predeterminados.
    - action='list': Lista el catálogo completo de modelos soportados por `agy` y cuál está activo.
    - action='set': Cambia de forma persistente el modelo predeterminado del Worker (acepta nombres exactos o alias como 'sonnet high', 'opus medium', 'gemini 4 argon', 'flash medium').
    - action='reset': Restaura el modelo predeterminado a `gemini-4-hydrogen-medium` (effort `medium`)."""
    act = (action or "status").strip().lower()
    current_model, current_effort = get_active_worker_config()
    current_label = WORKER_MODEL_CATALOG.get(current_model, {}).get("label", current_model)

    if act == "status":
        return (
            f"🧠 **Configuración actual del Antigravity Worker**:\n\n"
            f"• **Modelo activo:** `{current_model}` ({current_label})\n"
            f"• **Effort:** `{current_effort}`\n\n"
            f"💡 Podés pedirme listar todos los modelos disponibles o cambiarlo cuando quieras."
        )

    if act == "list":
        lines = [
            "📋 **Modelos disponibles para el Antigravity Worker (`agy`)**:\n",
            f"🎯 **Activo actualmente:** `{current_model}` (effort: `{current_effort}`)\n",
        ]
        for m_id, info in WORKER_MODEL_CATALOG.items():
            marker = "✅" if m_id == current_model else "•"
            lines.append(f"{marker} `{m_id}` — {info['label']} (effort base: `{info['default_effort']}`)")
        return "\n\n".join(lines)

    user_lower = str(user_id).strip().lower()
    if user_lower not in ALLOWED_WORKER_USERS:
        return "⛔ No tenés permisos para modificar el modelo predeterminado del Worker Antigravity."

    if act == "reset":
        set_system_setting("worker_model", DEFAULT_WORKER_MODEL)
        set_system_setting("worker_effort", DEFAULT_WORKER_EFFORT)
        return (
            f"🔄 **Modelo del Worker restaurado al valor por defecto**:\n\n"
            f"• **Modelo:** `{DEFAULT_WORKER_MODEL}`\n"
            f"• **Effort:** `{DEFAULT_WORKER_EFFORT}`"
        )

    if act == "set":
        if not model_name or not model_name.strip():
            return "⚠️ Indicá qué modelo querés configurar (ej: `claude-sonnet-5-5-high`, `gemini-4-argon-medium`, `gemini-3.8-flash-medium`)."

        resolved = resolve_worker_model_and_effort(model_name, effort)
        if not resolved:
            available = ", ".join(f"`{k}`" for k in WORKER_MODEL_CATALOG)
            return f"⚠️ No pude reconocer el modelo `{model_name}`.\n\n**Modelos disponibles:**\n{available}"

        new_model, new_effort = resolved
        set_system_setting("worker_model", new_model)
        set_system_setting("worker_effort", new_effort)
        new_label = WORKER_MODEL_CATALOG.get(new_model, {}).get("label", new_model)

        return (
            f"✅ **Modelo del Antigravity Worker actualizado con éxito**:\n\n"
            f"• **Nuevo modelo:** `{new_model}` ({new_label})\n"
            f"• **Effort:** `{new_effort}`\n"
            f"• **Persistencia:** Guardado en SQLite (se mantiene tras reinicios)."
        )

    return f"⚠️ Acción `{action}` no reconocida. Usá 'status', 'list', 'set' o 'reset'."


@tool
async def call_antigravity_worker(
    task: str,
    target_project: str,
    mode: str = "sync",
    model_override: str | None = None,
    user_id: Annotated[str, InjectedState("user_id")] = "",
    thread_id: Annotated[str, InjectedState("thread_id")] = "",
) -> str:
    """Invoca al Agente Worker (Antigravity) para ejecutar tareas autónomas en el host homelab.
    - Modo 'sync': Para tareas cortas o consultas rápidas con respuesta inmediata en el chat.
    - Modo 'async': Para tareas largas, refactors o pipelines en segundo plano con notificación de avance a Telegram.
    - model_override: Opcional. Permite usar un modelo específico solo para esta tarea (ej: 'claude-opus-5-5-high', 'sonnet high') sin alterar el predeterminado.
    - SEGURIDAD: Exclusivo para usuarios autorizados. Si un usuario no autorizado (ej: Mercedes) lo solicita, se genera un plan para aprobación humana."""
    user_lower = str(user_id).strip().lower()
    active_model, active_effort = get_active_worker_config(model_override=model_override)

    # CONTROL DE ACCESO HITL: Si es Mercedes u otro no autorizado -> Generar Plan de Aprobación
    if user_lower not in ALLOWED_WORKER_USERS:
        plan_id = f"plan_{uuid.uuid4().hex[:8]}"
        plan_title = f"Ejecución en {target_project or 'host'}: {task[:50]}"
        plan_details = f"El usuario '{user_id}' solicitó ejecutar la siguiente tarea en el host:\n\n• Proyecto: {target_project or 'workspace raíz'}\n• Tarea: {task}"

        create_approval_plan(plan_id, user_id, str(thread_id), plan_title, plan_details, task, target_project)

        # Enviar solicitud interactiva a Federico (fsirio)
        approval_kb = [
            [
                {"text": "✅ Aprobar y Ejecutar", "callback_data": f"approve_plan:{plan_id}"},
                {"text": "❌ Rechazar", "callback_data": f"reject_plan:{plan_id}"},
            ]
        ]
        fsirio_msg = (
            f"🛡️ <b>Solicitud de Ejecución Pendiente de Aprobación</b>:\n\n"
            f"👤 <b>Solicitante:</b> {user_id}\n"
            f"📁 <b>Proyecto:</b> <code>{target_project or 'default'}</code>\n"
            f"📝 <b>Tarea:</b> {html.escape(task)}\n\n"
            f"<i>¿Deseas autorizar la ejecución del Worker Antigravity?</i>"
        )
        await send_telegram_notification("fsirio", fsirio_msg, inline_keyboard=approval_kb)
        await record_proactive_notification("hitl_approval", "fsirio", fsirio_msg)

        return (
            f"📝 <b>Plan de Trabajo Generado (ID: `{plan_id}`)</b>\n\n"
            f"Como esta solicitud requiere ejecución de comandos en el servidor homelab, "
            f"he generado un plan técnico y le acabo de enviar una solicitud de aprobación interactiva a Federico.\n\n"
            f"Te avisaré en cuanto sea aprobado y ejecutado."
        )

    # Usuario Autorizado (fsirio)
    if mode == "async":
        asyncio.create_task(
            run_background_worker_task(
                user_id=user_id,
                chat_id=str(thread_id),
                task=task,
                target_project=target_project,
                model_override=model_override,
            )
        )
        progress_mode = get_worker_progress_mode()
        if progress_mode == "periodic":
            tracking_msg = (
                "Te iré enviando reportes de progreso a este chat de Telegram cada 45 segundos hasta su finalización."
            )
        else:
            tracking_msg = "Te avisaré por este chat de Telegram ante requerimientos de atención/aprobación o al finalizar la tarea."

        return (
            f"🚀 **Antigravity Worker lanzado en segundo plano (modo async)**.\n\n"
            f"• **Tarea:** {task}\n"
            f"• **Proyecto:** `{target_project or 'workspace'}`\n"
            f"• **Modelo:** `{active_model}` (effort: `{active_effort}`)\n"
            f"• **Seguimiento:** {tracking_msg}"
        )

    # Modo Síncrono (sync)
    q = ACTIVE_STATUS_QUEUES.get(str(thread_id))
    if q:
        await q.put(f"🚀 Worker Antigravity (`{active_model}`) iniciado en {target_project or 'workspace'}...")

    code, stdout_str, stderr_str = await run_ssh_worker_command(
        task,
        target_project,
        q=q,
        mode="sync",
        model_override=model_override,
    )

    if code == 0:
        if q:
            await q.put("✅ Worker completado con éxito.")
        return f"✅ **Tarea de Antigravity completada con éxito** (`{active_model}`):\n\n{stdout_str}"
    return f"⚠️ **Antigravity Worker finalizó con error** (código {code}, modelo `{active_model}`):\n{stdout_str}\n{stderr_str}"


tools = [
    call_biometric_expert,
    search_brain,
    remember_in_brain,
    create_space_in_brain,
    get_brain_health,
    get_workflow,
    register_intent_in_brain,
    get_intent_from_brain,
    update_intent_in_brain,
    get_weather_forecast,
    schedule_task,
    list_scheduled_tasks,
    cancel_scheduled_task,
    get_conversation_state_info,
    manage_worker_model,
    call_antigravity_worker,
]
tool_node = ToolNode(tools)


# --- LangGraph Setup ---


async def node_router(state: AgentState):
    """Router determinista y clasificador de intenciones."""
    logger.info("--- NODE: Router ---")
    last_message = ""
    for msg in reversed(state["messages"]):
        if isinstance(msg, HumanMessage):
            last_message = msg.content
            break

    if not last_message:
        return {"intent": "unknown"}

    msg_lower = str(last_message).strip().lower()
    sync_commands = ["/garmin_sync", "/garmin_sync_full", "/garmin_login", "sync garmin"]
    if any(msg_lower.startswith(cmd) for cmd in sync_commands):
        return {"intent": "biometric_expert", "loop_count": 0}

    llm = get_chat_model(model_name=model_name, temperature=0)
    provider = os.getenv("LLM_PROVIDER", "google").lower()
    if provider in ["ollama", "openai", "lmstudio"]:
        structured_llm = llm.with_structured_output(IntentClassifier, method="function_calling")
    else:
        structured_llm = llm.with_structured_output(IntentClassifier)

    try:
        router_system = SystemMessage(
            content=(
                "Classify the user intent into one of the allowed categories: "
                "biometric_expert, exocortex_brain, antigravity_worker, general_chat, unknown. "
                "Consider the recent conversation and any preceding '[Notificación de ...]' messages when the user asks a follow-up question. "
                "Only choose 'antigravity_worker' when the user explicitly requests executing host commands, coding, refactoring, or modifying files/containers. "
                "Questions about the current conversation, notifications already in context, or the bot's own memory/state should be 'general_chat' or 'exocortex_brain'. "
                "Do not call any external tools."
            )
        )
        recent_context = list(state["messages"][-4:])
        classification = await structured_llm.ainvoke([router_system] + recent_context)
        return {"intent": classification.intent, "loop_count": 0}
    except Exception as e:
        logger.error(f"Intent classification failed: {e}. Falling back to supervisor.")
        return {"intent": "general_chat", "loop_count": 0}


async def biometric_expert_node(state: AgentState):
    last_msg = state["messages"][-1]
    query = last_msg.content if hasattr(last_msg, "content") else str(last_msg)
    user_id = state.get("user_id") or ""
    result = await _request_biometric_expert(query, user_id)
    return {"messages": [AIMessage(content=result)]}


def route_to_agent(state: AgentState):
    intent = state.get("intent", "unknown")
    if intent == "biometric_expert":
        return "biometric_expert"
    return "supervisor"


async def supervisor_node(state: AgentState):
    current_loops = state.get("loop_count", 0)
    user_id = state["user_id"]

    try:
        from zoneinfo import ZoneInfo

        now_ba = datetime.now(ZoneInfo("America/Argentina/Buenos_Aires"))
    except Exception:
        now_ba = datetime.now()
    current_time_str = now_ba.strftime("%Y-%m-%d %H:%M:%S %Z")
    current_time_iso = now_ba.isoformat()

    allowed_spaces = await get_user_allowed_spaces(user_id)
    spaces_str = ", ".join(f"'{s}'" for s in allowed_spaces)

    system_prompt_content = (
        "You are an AI Orchestrator and Supervisor for a powerful Homelab and Biometric platform.\n\n"
        f"USER CONTEXT:\n"
        f"You are currently assisting user: '{user_id}'.\n\n"
        f"CURRENT SYSTEM TIME:\n"
        f"• Current Date/Time: {current_time_str} (ISO: {current_time_iso})\n"
        f"• Always use this current time reference when scheduling tasks or interpreting relative expressions ('mañana', 'en 2 horas', 'el viernes'). Never schedule tasks in the past.\n\n"
        f"KNOWLEDGE SPACES FOR USER '{user_id}':\n"
        f"• Available spaces for this user: [{spaces_str}].\n"
        f"• When searching or storing memory, only use or reference these permitted spaces and respect user isolation.\n\n"
        "CONVERSATION STATE & PROACTIVE NOTIFICATIONS MEMORY (CRITICAL):\n"
        "• Your conversation state (`AgentState`) is automatically persisted in SQLite (`checkpoints.db` via `AsyncSqliteSaver`) and `chat_messages` (`orchestrator.db`).\n"
        "• Active context window: keeps up to 24 messages and prunes to the most recent 10 messages (HWM=24 / LWM=10), while older messages are automatically archived into Exocortex Brain by the background `memory_janitor`.\n"
        "• Proactive notifications from external and internal services (e.g. CrowdSec, Alertmanager, Auto-Healer, Biometric Coach, Scheduler reminders, Background Worker results) are automatically injected into your `state['messages']` formatted as `[Notificación de <agent_id>]: ...`.\n"
        "• NEVER invoke `call_antigravity_worker` to inspect your own source code, database files, or check whether `AgentState` / notifications exist. Answer questions about the current conversation thread or recent notifications directly from the messages already in your context (or use `get_conversation_state_info` / `search_brain` if needed).\n\n"
        "CAPABILITIES & TOOLS:\n"
        "1. Biometric Expert (`call_biometric_expert`): Consult physiological data, Garmin activities, sleep, HRV, running.\n"
        "2. Exocortex Brain:\n"
        "   - `search_brain`: Search the second brain for past decisions, project notes, architecture docs, personal context, or general knowledge. space_id can be any of the user's available spaces or omitted to search all permitted spaces.\n"
        "   - `remember_in_brain`: Save valuable notes, decisions, or durable context into the Vault. space_id should be one of the permitted spaces for this user.\n"
        "   - `create_space_in_brain`: Create a new knowledge space (e.g. 'work-dataart', 'work-consultora-x') dynamically.\n"
        "   - `register_intent_in_brain`, `get_intent_from_brain`, `update_intent_in_brain`: Manage conditional intents and proactive reminders.\n"
        "3. Weather & Proactive Scheduler:\n"
        "   - `get_weather_forecast`: Check weather forecast for Tigre, Buenos Aires or other locations.\n"
        "   - `schedule_task`: Schedule delayed tasks, weather alerts, or reminders (zero tokens while waiting).\n"
        "   - `list_scheduled_tasks`, `cancel_scheduled_task`: Manage scheduled jobs.\n"
        "4. Antigravity Worker (`call_antigravity_worker` & `manage_worker_model`):\n"
        "   - `call_antigravity_worker`: Executes engineering tasks, refactors, script executions, or terminal commands on host. Supports mode='sync' and mode='async', plus optional `model_override` for one-off model selection.\n"
        "   - `manage_worker_model`: Check current worker model (`action='status'`), list available `agy` models (`action='list'`), change the persistent default worker model (`action='set'`, e.g. `model_name='claude-sonnet-5-5-high'` or `'gemini-4-argon-medium'`), or reset to default (`action='reset'`).\n"
        "   - SECURITY / HITL POLICY: Only 'fsirio' can directly execute workers or change the worker model. If any other user (like 'mercedes') asks for engineering or host execution, call `call_antigravity_worker` and it will automatically generate a Plan for Fsirio's approval.\n\n"
        "LANGUAGE POLICY:\n"
        "Always respond in the same language the user is speaking (Spanish if Spanish, English if English).\n\n"
        "FORMATTING RULES for Telegram:\n"
        "1. DO NOT use Markdown tables. Use bulleted lists instead.\n"
        "2. VERTICAL SPACING: Use double newlines between list items.\n"
        "3. Use bold and emojis to keep the tone friendly and structured."
    )
    system_prompt = SystemMessage(content=system_prompt_content)

    llm = get_chat_model(model_name=model_name, temperature=0.1, max_tokens=4096)
    llm_with_tools = llm.bind_tools(tools)
    messages_to_send = [system_prompt] + state["messages"]

    try:
        response = await llm_with_tools.ainvoke(messages_to_send)
        return {"messages": [response], "loop_count": current_loops + 1}
    except Exception as e:
        logger.error(f"Error invoking LLM in supervisor_node: {e}", exc_info=True)
        provider = os.getenv("LLM_PROVIDER", "ollama").lower()
        active_model = os.getenv("LLM_MODEL", model_name)
        err_msg = f"❌ **Error en el modelo LLM ({provider} / {active_model}):**\n\n`{str(e)}`"
        return {"messages": [AIMessage(content=err_msg)], "loop_count": current_loops + 1}


def should_continue(state: AgentState):
    current_loops = state.get("loop_count", 0)
    last_message = state["messages"][-1]
    if current_loops > 7:
        return END
    if last_message.tool_calls:
        return "tools"
    return END


workflow = StateGraph(AgentState)
workflow.add_node("router", node_router)
workflow.add_node("biometric_expert", biometric_expert_node)
workflow.add_node("supervisor", supervisor_node)
workflow.add_node("tools", tool_node)

workflow.add_edge(START, "router")
workflow.add_conditional_edges(
    "router", route_to_agent, {"biometric_expert": "biometric_expert", "supervisor": "supervisor"}
)
workflow.add_edge("biometric_expert", END)
workflow.add_conditional_edges("supervisor", should_continue, {"tools": "tools", END: END})
workflow.add_edge("tools", "supervisor")

graph: Any = None


def get_graph() -> Any:
    """Returns the compiled LangGraph instance.

    If accessed before lifespan initialization (e.g. in test suite),
    falls back to a temporary MemorySaver instance when testing.
    In production, raises RuntimeError to prevent silent persistence loss.
    """
    global graph
    if graph is not None:
        return graph
    is_testing = os.getenv("ORCHESTRATOR_TESTING", "").strip().lower() in ("true", "1", "yes") or os.getenv(
        "TESTING", ""
    ).strip().lower() in ("true", "1", "yes")
    if not is_testing:
        raise RuntimeError(
            "Graph accessed before lifespan initialization — refusing to fall back to MemorySaver in production"
        )
    logger.warning("Graph accessed before lifespan initialization; compiling fallback MemorySaver")
    graph = workflow.compile(checkpointer=MemorySaver())
    return graph


async def janitor_loop(interval_minutes: float = 12.0):
    """Background task running periodic memory janitor cycles."""
    logger.info(f"🧹 Memory janitor periodic loop started (interval={interval_minutes}m)")
    interval_seconds = max(interval_minutes * 60.0, 10.0)
    while True:
        try:
            await asyncio.sleep(interval_seconds)
            logger.info("🧹 Starting scheduled memory janitor cycle...")
            summary = await run_janitor_cycle(
                mcp_invoker=_invoke_mcp_tool,
                get_lock_fn=get_thread_lock,
            )
            logger.info(f"🧹 Memory janitor cycle finished: {summary}")
        except asyncio.CancelledError:
            logger.info("🧹 Memory janitor task cancelled.")
            raise
        except Exception as e:
            logger.error(f"❌ Error in periodic memory janitor cycle: {e}", exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # APScheduler Startup
    scheduler.start()
    logger.info("⏰ APScheduler started with SQLite persistent jobstore.")
    heartbeat_task = asyncio.create_task(heartbeat_loop())

    # Memory Janitor Startup
    janitor_interval_minutes = parse_env_float("JANITOR_INTERVAL_MINUTES", 12.0)
    janitor_task = asyncio.create_task(janitor_loop(janitor_interval_minutes))

    # Persistent Checkpointer setup (AsyncSqliteSaver + WAL)
    checkpoints_path = get_checkpoints_db_path()
    checkpoints_path.parent.mkdir(parents=True, exist_ok=True)
    checkpoints_conn = await aiosqlite.connect(str(checkpoints_path))
    await checkpoints_conn.execute("PRAGMA journal_mode=WAL;")
    await checkpoints_conn.execute("PRAGMA busy_timeout=5000;")
    await checkpoints_conn.commit()

    checkpointer = AsyncSqliteSaver(checkpoints_conn)
    await checkpointer.setup()

    compiled_graph = workflow.compile(checkpointer=checkpointer)
    app.state.graph = compiled_graph
    global graph
    graph = compiled_graph
    logger.info("🧠 LangGraph compiled with persistent AsyncSqliteSaver (WAL mode).")

    yield

    janitor_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await janitor_task
    logger.info("🧹 Memory janitor task shut down cleanly.")

    heartbeat_task.cancel()
    scheduler.shutdown()
    logger.info("⏰ APScheduler shutdown cleanly.")
    await checkpoints_conn.close()
    logger.info("🔒 Checkpoints SQLite connection closed.")


app = FastAPI(title="Telegram Agent Orchestrator", lifespan=lifespan)


async def record_proactive_notification(
    agent_id: str,
    user_id: str,
    message: str,
    chat_id: str | None = None,
    graph_instance: Any = None,
) -> None:
    """Records a proactive notification into chat_messages and injects it into LangGraph state."""
    try:
        resolved_chat_id = chat_id or get_telegram_id(user_id)
        if not resolved_chat_id and str(user_id).isdigit():
            resolved_chat_id = str(user_id)

        if not resolved_chat_id:
            logger.warning(
                f"Could not resolve telegram chat_id/thread_id for user '{user_id}' "
                f"to inject proactive notification from agent '{agent_id}'"
            )
            return

        notif_content = f"[Notificación de {agent_id}]: {message}"
        insert_chat_message(
            thread_id=str(resolved_chat_id),
            user_id=str(user_id),
            role="assistant",
            content=notif_content,
            intent="notification",
            source="notification",
        )

        target_graph = graph_instance
        if target_graph is None:
            if hasattr(app, "state") and hasattr(app.state, "graph") and app.state.graph:
                target_graph = app.state.graph
            else:
                target_graph = get_graph()

        if target_graph:
            async with get_thread_lock(str(resolved_chat_id)):
                config = {"configurable": {"thread_id": str(resolved_chat_id)}}
                await target_graph.aupdate_state(config, {"messages": [AIMessage(content=notif_content)]})
                logger.info(
                    f"Proactive notification from {agent_id} injected into graph state for thread_id={resolved_chat_id}"
                )
    except Exception as e:
        logger.warning(f"Failed to record proactive notification or update graph state: {e}")


# --- Message Processor for HTML ---
class MessageProcessor:
    @staticmethod
    def _escape_preserving_tags(text: str) -> str:
        """Escapes HTML special characters in text while preserving valid Telegram HTML tags."""
        if not text:
            return ""
        tag_pattern = re.compile(
            r"</?(?:b|strong|i|em|u|s|strike|del|code|pre|a|tg-spoiler)(?:\s[^<>]*)?>",
            re.IGNORECASE,
        )
        result = []
        last_idx = 0
        for match in tag_pattern.finditer(text):
            start, end = match.span()
            if start > last_idx:
                result.append(html.escape(text[last_idx:start], quote=False))
            result.append(match.group(0))
            last_idx = end
        if last_idx < len(text):
            result.append(html.escape(text[last_idx:], quote=False))
        return "".join(result)

    @staticmethod
    def decode(text: str) -> str:
        """Robustly formats text for Telegram's HTML mode."""
        if not text:
            return ""

        # a) Normalizar saltos de línea (\r\n -> \n)
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\\n", "\n")

        # b) Convertir tablas Markdown a listas con emojis (mantener lógica actual, inyectando <b>)
        lines = text.split("\n")
        processed_lines = []
        in_table = False

        emojis = {
            "heart": "❤️",
            "hr": "❤️",
            "bpm": "❤️",
            "frecuencia": "❤️",
            "distance": "📍",
            "distancia": "📍",
            "pace": "⏱️",
            "ritmo": "⏱️",
            "power": "⚡",
            "potencia": "⚡",
            "time": "🕒",
            "tiempo": "🕒",
            "duración": "🕒",
            "calories": "🔥",
            "calorías": "🔥",
            "vo2": "📈",
            "sleep": "😴",
            "sueño": "😴",
            "hrv": "⚖️",
        }

        for line in lines:
            stripped = line.strip()
            if stripped.startswith("|") and stripped.endswith("|"):
                parts = [p.strip() for p in stripped.split("|") if p.strip()]
                if not parts or all(re.match(r"[:\-]+", p) for p in parts):
                    continue
                if not in_table:
                    in_table = True
                    processed_lines.append("")
                    continue
                if len(parts) >= 2:
                    metric_name = parts[0]
                    value = " | ".join(parts[1:])
                    icon = ""
                    for e_key, emoji in emojis.items():
                        if e_key in metric_name.lower():
                            icon = emoji + " "
                            break
                    processed_lines.append(f"{icon}<b>{metric_name}:</b> {value}")
                else:
                    processed_lines.append(f"• {parts[0]}")
            else:
                if in_table:
                    in_table = False
                    processed_lines.append("")
                processed_lines.append(line)

        text = "\n".join(processed_lines)

        # c) Convertir headers de TODOS los niveles
        text = re.sub(r"^#{1,6}\s+(.*)$", r"<b>\1</b>", text, flags=re.MULTILINE)

        # d) Convertir separadores
        text = re.sub(r"^\s*-{3,}\s*$", "──────────", text, flags=re.MULTILINE)

        # e) Convertir inline: `code` -> <code>, **bold** -> <b>, *bold* -> <b>, _italic_ -> <i>
        text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
        text = re.sub(r"\*\*(?!\s)(.+?)(?<!\s)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
        text = re.sub(r"\*(?!\s)(.+?)(?<!\s)\*", r"<b>\1</b>", text, flags=re.DOTALL)
        text = re.sub(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)", r"<i>\1</i>", text, flags=re.DOTALL)

        # f) AL FINAL (una sola vez), escapar preservando tags HTML válidos
        text = MessageProcessor._escape_preserving_tags(text)

        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


# --- Endpoints ---


@app.get("/")
@app.get("/health")
async def health():
    return {"status": "ok", "scheduler": scheduler.running}


@app.get("/api/users/mapping")
async def get_mapping():
    return get_user_mapping()


class RegisterPayload(BaseModel):
    telegram_id: str
    username: str


@app.post("/api/users/register")
async def register(payload: RegisterPayload):
    from db import CANONICAL_ALIASES, CANONICAL_USERS, get_platform_id

    if payload.telegram_id in CANONICAL_USERS:
        platform_id = CANONICAL_USERS[payload.telegram_id]
        register_user(payload.telegram_id, platform_id)
        return {"status": "success", "platform_user_id": platform_id}

    cleaned_username = payload.username.lower()
    if cleaned_username in CANONICAL_ALIASES:
        platform_id = CANONICAL_ALIASES[cleaned_username]
        register_user(payload.telegram_id, platform_id)
        return {"status": "success", "platform_user_id": platform_id}

    existing_pid = get_platform_id(payload.telegram_id)
    if existing_pid:
        return {"status": "success", "platform_user_id": existing_pid}

    platform_id = re.sub(r"\W+", "_", payload.username.lower()).strip("_")
    success = register_user(payload.telegram_id, platform_id)
    if success:
        return {"status": "success", "platform_user_id": platform_id}
    return {"status": "error", "message": "Failed to register user"}


class NotificationPayload(BaseModel):
    user_id: str
    service: str | None = None
    agent_id: str | None = None
    message: str
    parse_mode: str | None = "HTML"  # permitir None para texto plano
    raw: bool = False  # si True, NO anteponer el prefijo "🔔 Notificación (service):"
    inline_keyboard: list[list[dict]] | None = None
    disable_notification: bool = False  # silencioso

    @property
    def resolved_service(self) -> str:
        return (self.service or self.agent_id or "").strip()


def _format_crowdsec_payload(items: list[Any]) -> str:
    lines = ["🚨 <b>[ALERTA DE SEGURIDAD - CROWDSEC]</b>\n"]
    for alert in items:
        if not isinstance(alert, dict):
            continue
        scenario = alert.get("scenario") or alert.get("rule") or "Desconocido"
        source = alert.get("source")
        if isinstance(source, dict):
            src_val = (
                source.get("value") or source.get("ip") or source.get("cn") or source.get("as_name") or str(source)
            )
        else:
            src_val = str(source) if source else "N/A"

        lines.append(f"🎯 <b>Detección / Escenario:</b> <code>{html.escape(str(scenario))}</code>")
        lines.append(f"🌐 <b>Origen / IP:</b> <code>{html.escape(str(src_val))}</code>")

        if alert.get("message"):
            lines.append(f"📝 <b>Mensaje:</b> {html.escape(str(alert['message']))}")

        decisions = alert.get("decisions")
        if isinstance(decisions, list) and decisions:
            dec_strs = []
            for d in decisions:
                if isinstance(d, dict):
                    dtype = d.get("type", "ban")
                    dur = d.get("duration", "")
                    dec_strs.append(f"{dtype} ({dur})" if dur else str(dtype))
                else:
                    dec_strs.append(str(d))
            lines.append(f"🛡️ <b>Decisión:</b> {html.escape(', '.join(dec_strs))}")

        events_count = alert.get("events_count")
        if events_count:
            lines.append(f"🔢 <b>Eventos:</b> {events_count}")
        lines.append("")

    return "\n".join(lines).strip()


def _format_alertmanager_payload(body: dict[str, Any]) -> str:
    status = (body.get("status") or "firing").upper()
    status_emoji = "🚨" if status == "FIRING" else "✅"
    common_labels = body.get("commonLabels") or {}
    common_annotations = body.get("commonAnnotations") or {}
    alerts = body.get("alerts") or []

    lines = [f"{status_emoji} <b>[PROMETHEUS ALERTMANAGER - {status}]</b>\n"]

    if common_labels.get("alertname"):
        lines.append(f"🔔 <b>Alerta:</b> <code>{html.escape(str(common_labels['alertname']))}</code>")
    if common_labels.get("severity"):
        lines.append(f"⚠️ <b>Severidad:</b> <code>{html.escape(str(common_labels['severity']))}</code>")

    if alerts and isinstance(alerts, list):
        lines.append(f"\n<b>Alertas activas ({len(alerts)}):</b>")
        for i, a in enumerate(alerts, start=1):
            if not isinstance(a, dict):
                continue
            labels = a.get("labels", {})
            annotations = a.get("annotations", {})
            aname = labels.get("alertname", f"Alert #{i}")
            instance = labels.get("instance")
            summary = annotations.get("summary") or annotations.get("description") or ""

            alert_desc = f"• <b>{html.escape(str(aname))}</b>"
            if instance:
                alert_desc += f" (<i>{html.escape(str(instance))}</i>)"
            if summary:
                alert_desc += f": {html.escape(str(summary))}"
            lines.append(alert_desc)
    elif common_annotations.get("description") or common_annotations.get("summary"):
        desc = common_annotations.get("description") or common_annotations.get("summary")
        lines.append(f"\n📝 <b>Detalle:</b> {html.escape(str(desc))}")

    return "\n".join(lines).strip()


@app.post("/api/notify")
async def notify(
    request: Request,
    service: str | None = None,
    user_id: str | None = None,
):
    """Endpoint único de notificaciones para todos los servicios externos.

    El servicio emisor se identifica mediante el argumento `service` (en el JSON body
    o como query parameter `?service=xxx`, manteniendo compatibilidad con `agent_id`).
    Soporta tanto payloads estándar (`NotificationPayload`) como payloads nativos de
    webhooks (`service="crowdsec"` y `service="alertmanager"`).
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "Invalid JSON payload"})

    resolved_service = (service or "").strip()
    if not resolved_service and isinstance(body, dict):
        resolved_service = str(body.get("service") or body.get("agent_id") or "").strip()

    service_lower = resolved_service.lower()

    # 1. Adaptador nativo de CrowdSec (service="crowdsec" con payload de alerta o lista de alertas)
    is_crowdsec_native = service_lower == "crowdsec" and (
        isinstance(body, list)
        or (isinstance(body, dict) and any(k in body for k in ("scenario", "decisions", "source", "rule")))
    )
    if is_crowdsec_native:
        items = body if isinstance(body, list) else [body]
        if not items:
            return {"status": "error", "message": "Empty payload"}

        target_user = str((body.get("user_id") if isinstance(body, dict) else None) or user_id or "fsirio")
        formatted_message = _format_crowdsec_payload(items)
        res = await send_telegram_notification(
            target_user=target_user,
            message=formatted_message,
            parse_mode="HTML",
        )
        log_notification(
            agent_id="crowdsec",
            user_id=target_user,
            chat_id=res.chat_id,
            message=formatted_message,
            parse_mode="HTML",
            status=res.status,
            telegram_message_id=res.telegram_message_id,
            error=res.error,
            chunks_total=res.chunks_total,
            chunks_sent=res.chunks_sent,
        )
        await record_proactive_notification(
            agent_id="crowdsec",
            user_id=target_user,
            message=formatted_message,
            chat_id=res.chat_id,
        )
        return {
            "status": "success" if res.success else "error",
            "telegram_message_id": res.telegram_message_id,
        }

    # 2. Adaptador nativo de Alertmanager (service="alertmanager" con payload de webhook Prometheus)
    is_alertmanager_native = (
        service_lower == "alertmanager"
        and isinstance(body, dict)
        and any(k in body for k in ("alerts", "commonLabels", "commonAnnotations", "groupLabels"))
    )
    if is_alertmanager_native:
        target_user = str(body.get("user_id") or user_id or "fsirio")
        formatted_message = _format_alertmanager_payload(body)
        res = await send_telegram_notification(
            target_user=target_user,
            message=formatted_message,
            parse_mode="HTML",
        )
        log_notification(
            agent_id="alertmanager",
            user_id=target_user,
            chat_id=res.chat_id,
            message=formatted_message,
            parse_mode="HTML",
            status=res.status,
            telegram_message_id=res.telegram_message_id,
            error=res.error,
            chunks_total=res.chunks_total,
            chunks_sent=res.chunks_sent,
        )
        await record_proactive_notification(
            agent_id="alertmanager",
            user_id=target_user,
            message=formatted_message,
            chat_id=res.chat_id,
        )
        return {
            "status": "success" if res.success else "error",
            "telegram_message_id": res.telegram_message_id,
        }

    # 3. Payload estándar de notificación
    if not isinstance(body, dict):
        return JSONResponse(status_code=422, content={"detail": "Expected JSON object payload"})

    payload_data = dict(body)
    if service and not payload_data.get("service"):
        payload_data["service"] = service
    if user_id and not payload_data.get("user_id"):
        payload_data["user_id"] = user_id

    try:
        payload = NotificationPayload(**payload_data)
    except Exception as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    svc_id = payload.resolved_service
    if not svc_id:
        return JSONResponse(
            status_code=422,
            content={"detail": "Field 'service' (or 'agent_id') is required to identify the caller service"},
        )

    if payload.raw:
        if payload.parse_mode == "HTML":
            formatted_message = MessageProcessor.decode(payload.message)
        else:
            formatted_message = payload.message
    else:
        if payload.parse_mode == "HTML":
            prefix = f"🔔 <b>Notificación ({html.escape(svc_id)})</b>:\n\n"
            formatted_message = f"{prefix}{MessageProcessor.decode(payload.message)}"
        else:
            prefix = f"🔔 Notificación ({svc_id}):\n\n"
            formatted_message = f"{prefix}{payload.message}"

    res = await send_telegram_notification(
        target_user=payload.user_id,
        message=formatted_message,
        inline_keyboard=payload.inline_keyboard,
        parse_mode=payload.parse_mode,
        disable_notification=payload.disable_notification,
    )

    log_notification(
        agent_id=svc_id,
        user_id=payload.user_id,
        chat_id=res.chat_id,
        message=formatted_message,
        parse_mode=payload.parse_mode,
        status=res.status,
        telegram_message_id=res.telegram_message_id,
        error=res.error,
        chunks_total=res.chunks_total,
        chunks_sent=res.chunks_sent,
    )

    await record_proactive_notification(
        agent_id=svc_id,
        user_id=payload.user_id,
        message=formatted_message,
        chat_id=res.chat_id,
    )

    return {
        "status": "success" if res.success else "error",
        "telegram_message_id": res.telegram_message_id,
    }


@app.get("/api/messages")
async def list_messages_endpoint(
    thread_id: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    source: str | None = None,
    ingested_to_brain: int | None = None,
):
    """Retrieves chat messages from the persistent database with optional filters.

    Supports filtering by thread_id, source ('chat' or 'notification'), and
    brain ingestion status (0 or 1), with pagination (limit up to 500, offset).
    """
    clean_thread_id = thread_id.strip() if thread_id and thread_id.strip() else None
    clean_source = source.strip() if source and source.strip() else None
    return get_chat_messages(
        thread_id=clean_thread_id,
        limit=limit,
        offset=offset,
        source=clean_source,
        ingested_to_brain=ingested_to_brain,
    )


@app.get("/api/state/{thread_id}")
async def get_thread_state_endpoint(thread_id: str, request: Request):
    """Returns the currently active LangGraph AgentState messages for a given thread_id."""
    target_graph = (
        request.app.state.graph
        if hasattr(request, "app") and hasattr(request.app, "state") and getattr(request.app.state, "graph", None)
        else get_graph()
    )
    config = {"configurable": {"thread_id": str(thread_id)}}
    state = await target_graph.aget_state(config)
    msgs = state.values.get("messages", []) if state and getattr(state, "values", None) else []
    serialized = []
    for i, m in enumerate(msgs):
        serialized.append(
            {
                "index": i,
                "type": type(m).__name__,
                "id": getattr(m, "id", None),
                "content": m.content,
                "tool_calls": getattr(m, "tool_calls", None) or [],
            }
        )
    return {
        "thread_id": str(thread_id),
        "active_message_count": len(serialized),
        "intent": state.values.get("intent") if state and getattr(state, "values", None) else None,
        "messages": serialized,
    }


@app.post("/api/messages/flush")
async def flush_messages_endpoint():
    """Manual flush endpoint to trigger memory janitor cycle immediately ignoring idle timer."""
    logger.info("🧹 Manual memory flush requested via POST /api/messages/flush")
    try:
        return await run_janitor_cycle(
            force=True,
            mcp_invoker=_invoke_mcp_tool,
            get_lock_fn=get_thread_lock,
        )
    except Exception as e:
        logger.error(f"Error executing manual memory flush: {e}", exc_info=True)
        return {"status": "error", "error": str(e)}


@app.get("/api/notifications")
async def list_notifications_endpoint(
    service: str | None = None,
    agent_id: str | None = None,
    since: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    resolved_svc = service or agent_id
    clean_agent_id = resolved_svc.strip() if resolved_svc and resolved_svc.strip() else None
    clean_since = since.strip() if since and since.strip() else None
    return get_notifications(
        agent_id=clean_agent_id,
        since=clean_since,
        limit=limit,
        offset=offset,
    )


@app.get("/api/notifications/stats")
async def notification_stats_endpoint(
    since: str | None = None,
):
    clean_since = since.strip() if since and since.strip() else None
    return get_notification_stats(since=clean_since)


class CreateApprovalPlanPayload(BaseModel):
    plan_id: str | None = None
    requester_id: str
    requester_telegram_id: str
    title: str
    plan_details: str
    task: str
    target_project: str


@app.post("/api/plans")
async def create_plan(payload: CreateApprovalPlanPayload):
    plan_id = payload.plan_id or f"heal_{uuid.uuid4().hex[:8]}"
    create_approval_plan(
        plan_id=plan_id,
        requester_id=payload.requester_id,
        requester_telegram_id=payload.requester_telegram_id,
        title=payload.title,
        plan_details=payload.plan_details,
        task=payload.task,
        target_project=payload.target_project,
    )
    return {"status": "success", "plan_id": plan_id}


class ApprovalActionPayload(BaseModel):
    plan_id: str
    action: str  # approve, reject
    reviewer_user_id: str


@app.post("/api/plans/action")
async def handle_plan_action(payload: ApprovalActionPayload):
    """Endpoint llamado por el gateway cuando Federico presiona Aprobar o Rechazar en Telegram."""
    plan = get_approval_plan(payload.plan_id)
    if not plan:
        return JSONResponse({"status": "error", "message": "Plan no encontrado"}, status_code=404)

    if plan["status"] != "pending":
        return JSONResponse(
            {"status": "error", "message": f"El plan ya fue procesado ({plan['status']})"}, status_code=400
        )

    if payload.action == "reject":
        update_approval_plan_status(payload.plan_id, "rejected")
        rej_msg = f"❌ Tu plan <b>'{html.escape(plan['title'])}'</b> fue rechazado por Federico."
        await send_telegram_notification(plan["requester_id"], rej_msg)
        await record_proactive_notification(
            "hitl_approval", plan["requester_id"], rej_msg, chat_id=str(plan["requester_telegram_id"])
        )
        return {"status": "success", "action": "rejected"}

    if payload.action == "approve":
        update_approval_plan_status(payload.plan_id, "approved")
        app_msg = f"✅ Tu plan <b>'{html.escape(plan['title'])}'</b> fue aprobado por Federico. Iniciando ejecución..."
        await send_telegram_notification(plan["requester_id"], app_msg)
        await record_proactive_notification(
            "hitl_approval", plan["requester_id"], app_msg, chat_id=str(plan["requester_telegram_id"])
        )

        # Disparar ejecución en background
        asyncio.create_task(
            run_background_worker_task(
                user_id=plan["requester_id"],
                chat_id=plan["requester_telegram_id"],
                task=plan["task"],
                target_project=plan["target_project"],
            )
        )
        return {"status": "success", "action": "approved_and_launched"}

    return JSONResponse({"status": "error", "message": "Acción inválida"}, status_code=400)


class CallbackActionPayload(BaseModel):
    job_id: str
    action: str  # keep_plan, change_plan
    user_id: str
    chat_id: str | None = None


@app.post("/api/callbacks/action")
async def handle_callback_action(payload: CallbackActionPayload):
    """Registra en chat_messages y en el AgentState de LangGraph las decisiones tomadas vía botones inline de alertas programadas."""
    if payload.action == "keep_plan":
        summary_msg = f"🥩 Plan confirmado por {payload.user_id} (Job `{payload.job_id}`): Asado / actividad en marcha."
    elif payload.action == "change_plan":
        summary_msg = f"❌ Plan modificado o cancelado por {payload.user_id} (Job `{payload.job_id}`)."
    else:
        return JSONResponse({"status": "error", "message": "Acción de callback inválida"}, status_code=400)

    await record_proactive_notification(
        agent_id="telegram_callback",
        user_id=payload.user_id,
        message=summary_msg,
        chat_id=payload.chat_id,
    )
    return {"status": "success", "action": payload.action}


@app.post("/stream")
async def chat_stream(
    _request: Request,
    x_user_id: str = Header(..., alias="X-User-ID"),
    text: str | None = Form(None),
    thread_id: str = Form(...),
    file: UploadFile | None = File(None),
):
    media_context = ""

    # Soporte Multimodal: Audio, Imágenes, Archivos/Documentos
    if file:
        filename = file.filename or "file"
        mime_type = file.content_type or "application/octet-stream"
        logger.info(f"Processing attached file '{filename}' ({mime_type}) for user {x_user_id}")
        content = await file.read()

        temp_file = Path(f"/tmp/{filename}")
        with temp_file.open("wb") as f:
            f.write(content)

        try:
            # 1. Audios / Notas de voz (Local Whisper ASR + Fallback)
            if "audio" in mime_type or filename.endswith((".ogg", ".mp3", ".m4a", ".wav")):
                transcribed = ""
                whisper_url = os.getenv("WHISPER_API_URL", "http://whisper:9000")
                try:
                    logger.info(f"Transcribing audio with local Whisper ASR at {whisper_url}...")
                    async with httpx.AsyncClient(timeout=60.0) as client:
                        with Path(temp_file).open("rb") as af:
                            files = {"audio_file": (filename, af, mime_type or "audio/ogg")}
                            resp = await client.post(
                                f"{whisper_url}/asr", params={"task": "transcribe", "output": "json"}, files=files
                            )
                            if resp.status_code == 200:
                                res_json = resp.json()
                                transcribed = res_json.get("text", "").strip()
                                logger.info(f"Whisper transcribed successfully: {transcribed}")
                            else:
                                logger.error(f"Whisper ASR returned {resp.status_code}: {resp.text}")
                except Exception as e:
                    logger.warning(f"Local Whisper transcription error: {e}. Attempting fallback...")

                # Fallback to Gemini if Whisper failed or was unavailable
                if not transcribed and os.getenv("GEMINI_API_KEY"):
                    try:
                        uploaded_file = genai.upload_file(path=str(temp_file), mime_type=mime_type)
                        transcription_model = genai.GenerativeModel("gemini-2.5-flash")
                        response = transcription_model.generate_content(
                            [
                                "Transcribe this voice note and explain user intent. Output ONLY the transcribed message or action.",
                                uploaded_file,
                            ]
                        )
                        transcribed = response.text.strip()
                        logger.info(f"Gemini fallback transcribed: {transcribed}")
                    except Exception as fallback_err:
                        logger.error(f"Gemini fallback failed: {fallback_err}")

                if transcribed:
                    text = f"{text or ''}\n{transcribed}".strip()

            # 2. Imágenes / Fotos
            elif "image" in mime_type or filename.endswith((".jpg", ".jpeg", ".png", ".webp")):
                uploaded_file = genai.upload_file(path=str(temp_file), mime_type=mime_type)
                vision_model = genai.GenerativeModel("gemini-2.5-flash")
                response = vision_model.generate_content(
                    [
                        "Analyze this image thoroughly. Describe what is shown, extract any visible text, errors, diagrams, or details relevant to homelab, programming, workouts, or general tasks.",
                        uploaded_file,
                    ]
                )
                media_context = f"\n\n[CONTEXTO VISUAL DE LA IMAGEN ADJUNTA '{filename}']:\n{response.text}\n"

            # 3. Documentos y Código (PDF, TXT, PY, LOG, CSV, JSON, MD)
            elif filename.endswith((".txt", ".py", ".log", ".json", ".csv", ".md", ".sh", ".yml", ".yaml")):
                text_content = content.decode("utf-8", errors="replace")
                snippet = text_content[:15000]
                media_context = f"\n\n[CONTENIDO DEL ARCHIVO ADJUNTO '{filename}']:\n```\n{snippet}\n```\n"

            elif filename.endswith(".pdf"):
                uploaded_file = genai.upload_file(path=str(temp_file), mime_type="application/pdf")
                doc_model = genai.GenerativeModel("gemini-2.5-flash")
                response = doc_model.generate_content(
                    [
                        "Extract and summarize the essential text and structure from this PDF document.",
                        uploaded_file,
                    ]
                )
                media_context = f"\n\n[RESUMEN DEL DOCUMENTO PDF '{filename}']:\n{response.text}\n"

        except Exception as e:
            logger.error(f"Error analyzing multimodal file {filename}: {e}")
            media_context = f"\n\n[Aviso: El archivo adjunto '{filename}' no pudo ser completamente analizado: {e}]\n"
        finally:
            if temp_file.exists():
                temp_file.unlink()

    full_user_prompt = f"{text or ''}{media_context}".strip()
    if not full_user_prompt:
        full_user_prompt = "¿En qué puedo ayudarte?"

    initial_messages = [HumanMessage(content=full_user_prompt)]

    async def event_generator():
        target_graph = (
            _request.app.state.graph
            if hasattr(_request, "app")
            and hasattr(_request.app, "state")
            and hasattr(_request.app.state, "graph")
            and _request.app.state.graph
            else get_graph()
        )
        config = {"configurable": {"thread_id": str(thread_id)}}

        async with get_thread_lock(str(thread_id)):
            # 1. Save user message to persistent SQLite chat_messages table
            insert_chat_message(
                thread_id=str(thread_id),
                user_id=str(x_user_id),
                role="user",
                content=full_user_prompt,
                intent=None,
                source="chat",
            )

            # 2. Prune conversation state if exceeding HWM (24 -> 10)
            await prune_state_if_needed(target_graph, config)

            status_queue = asyncio.Queue()
            ACTIVE_STATUS_QUEUES[str(thread_id)] = status_queue

            state = {
                "messages": initial_messages,
                "user_id": x_user_id,
                "thread_id": str(thread_id),
                "loop_count": 0,
            }

            graph_error = None

            async def run_graph():
                nonlocal graph_error
                try:
                    await target_graph.ainvoke(state, config=config)
                except Exception as e:
                    logger.error(f"Error executing LangGraph: {e}", exc_info=True)
                    graph_error = str(e)
                finally:
                    await status_queue.put(None)

            graph_task = asyncio.create_task(run_graph())

            while True:
                try:
                    status_item = await asyncio.wait_for(status_queue.get(), timeout=2.5)
                    if status_item is None:
                        break
                    yield f"data: {json.dumps({'status': status_item})}\n\n"
                except asyncio.TimeoutError:
                    if graph_task.done():
                        break
                    yield f"data: {json.dumps({'status': '⚙️ Analizando solicitud...'})}\n\n"

            await graph_task
            ACTIVE_STATUS_QUEUES.pop(str(thread_id), None)

            if graph_error:
                provider = os.getenv("LLM_PROVIDER", "ollama")
                active_model = os.getenv("LLM_MODEL", "deepseek-v4.1-flash")
                final_message = f"❌ **Error en el agente ({provider} / {active_model}):**\n\n`{graph_error}`"
                detected_intent = None
            else:
                final_state = await target_graph.aget_state(config)
                messages = final_state.values.get("messages", []) if hasattr(final_state, "values") else []
                ai_messages = [m for m in messages if isinstance(m, AIMessage)]
                if ai_messages:
                    final_msg_obj = ai_messages[-1]
                    if isinstance(final_msg_obj.content, list):
                        parts = []
                        for c in final_msg_obj.content:
                            if isinstance(c, dict):
                                if "text" in c:
                                    parts.append(c["text"])
                            else:
                                parts.append(str(c))
                        final_message = "".join(parts).strip()
                    else:
                        final_message = str(final_msg_obj.content)
                else:
                    provider = os.getenv("LLM_PROVIDER", "ollama")
                    active_model = os.getenv("LLM_MODEL", "deepseek-v4.1-flash")
                    final_message = f"❌ **El agente ({provider} / {active_model}) no generó una respuesta.**"

                detected_intent = final_state.values.get("intent") if hasattr(final_state, "values") else None
            insert_chat_message(
                thread_id=str(thread_id),
                user_id=str(x_user_id),
                role="assistant",
                content=final_message,
                intent=detected_intent,
                source="chat",
            )

            chunk_size = 100
            for i in range(0, len(final_message), chunk_size):
                yield f"data: {json.dumps({'text': final_message[i : i + chunk_size]})}\n\n"

            yield "data: [DONE]\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8001)
