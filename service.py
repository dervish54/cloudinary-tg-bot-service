import asyncio
import html
import logging
import os
import signal
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional
from uuid import uuid4

import cloudinary
import gspread
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import Message
from cloudinary.exceptions import Error as CloudinaryError
from cloudinary import uploader
from dotenv import load_dotenv


router = Router()
logger = logging.getLogger("cloudinary_tg_bot_service")
service_context = None


@dataclass
class Settings:
    telegram_bot_token: str
    cloudinary_cloud_name: str
    cloudinary_api_key: str
    cloudinary_api_secret: str
    gspread_credentials_json_path: Path
    authorized_users_spreadsheet_id: str
    authorized_users_worksheet: str
    log_level: str
    log_dir: Path
    runtime_dir: Path
    temp_dir: Path
    upload_link_text: str
    default_file_prefix: str


class AuthorizationBackendUnavailable(RuntimeError):
    pass


class UploadRejectedByCloudinary(RuntimeError):
    pass


class ServiceContext:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._gspread_client = None

    def gspread_client(self):
        if self._gspread_client is None:
            self._gspread_client = gspread.service_account(
                filename=str(self.settings.gspread_credentials_json_path)
            )
        return self._gspread_client

    def is_authorized(self, user_id: int) -> bool:
        try:
            worksheet = self.gspread_client().open_by_key(
                self.settings.authorized_users_spreadsheet_id
            ).worksheet(self.settings.authorized_users_worksheet)
            rows = worksheet.get_all_records()
        except Exception as exc:
            raise AuthorizationBackendUnavailable(
                "Failed to read authorized users from Google Sheets"
            ) from exc

        normalized_user_id = str(user_id).strip()

        for row in rows:
            row_user_id = str(row.get("userid", "")).strip()
            if row_user_id == normalized_user_id:
                return True
        return False


def read_settings() -> Settings:
    load_dotenv()

    def required(name: str) -> str:
        value = os.getenv(name, "").strip()
        if not value:
            raise RuntimeError(f"Environment variable {name} is required")
        return value

    base_dir = Path(__file__).resolve().parent

    log_dir = Path(os.getenv("LOG_DIR", str(base_dir / "var" / "log"))).resolve()
    runtime_dir = Path(os.getenv("RUNTIME_DIR", str(base_dir / "var" / "run"))).resolve()
    temp_dir = Path(os.getenv("TEMP_DIR", str(base_dir / "var" / "tmp"))).resolve()

    return Settings(
        telegram_bot_token=required("TELEGRAM_BOT_TOKEN"),
        cloudinary_cloud_name=required("CLOUDINARY_CLOUD_NAME"),
        cloudinary_api_key=required("CLOUDINARY_API_KEY"),
        cloudinary_api_secret=required("CLOUDINARY_API_SECRET"),
        gspread_credentials_json_path=Path(required("GSPREAD_CREDENTIALS_JSON_PATH")).resolve(),
        authorized_users_spreadsheet_id=required("AUTHORIZED_USERS_SPREADSHEET_ID"),
        authorized_users_worksheet=os.getenv("AUTHORIZED_USERS_WORKSHEET", "data").strip() or "data",
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        log_dir=log_dir,
        runtime_dir=runtime_dir,
        temp_dir=temp_dir,
        upload_link_text=os.getenv("UPLOAD_LINK_TEXT", "Link for Autofiller").strip() or "Link for Autofiller",
        default_file_prefix=os.getenv("DEFAULT_FILE_PREFIX", "teaser").strip() or "teaser",
    )


def setup_logging(settings: Settings) -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    settings.runtime_dir.mkdir(parents=True, exist_ok=True)
    settings.temp_dir.mkdir(parents=True, exist_ok=True)

    log_file = settings.log_dir / "service.log"
    log_level = getattr(logging, settings.log_level, logging.INFO)

    formatter = logging.Formatter(
        fmt="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(log_level)

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)

    root_logger.addHandler(file_handler)
    root_logger.addHandler(stream_handler)


def configure_cloudinary(settings: Settings) -> None:
    cloudinary.config(
        cloud_name=settings.cloudinary_cloud_name,
        api_key=settings.cloudinary_api_key,
        api_secret=settings.cloudinary_api_secret,
    )


def write_pid_file(settings: Settings) -> Path:
    pid_file = settings.runtime_dir / "service.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    return pid_file


def remove_pid_file(pid_file: Path) -> None:
    try:
        pid_file.unlink(missing_ok=True)
    except OSError:
        logger.exception("Failed to remove pid file: %s", pid_file)


def sanitize_filename(value: str) -> str:
    allowed = []
    for char in value.strip():
        if char.isalnum() or char in ("-", "_", ".", " "):
            allowed.append(char)
        else:
            allowed.append("_")
    sanitized = "".join(allowed).strip(" .")
    return sanitized or "file"


def sanitize_public_id_component(value: str) -> str:
    allowed = []
    for char in value.strip():
        if char.isascii() and (char.isalnum() or char in ("-", "_")):
            allowed.append(char)
        else:
            allowed.append("_")
    sanitized = "".join(allowed).strip("_-")
    return sanitized or "file"


def build_filename(message: Message, default_prefix: str) -> Optional[str]:
    username = message.from_user.username or "unknown_user"
    caption = (message.caption or "").strip()

    if message.photo:
        if len(caption) >= 3:
            return f"{sanitize_filename(caption)}.jpg"
        timestamp = datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
        return f"{timestamp}_{sanitize_filename(default_prefix)}_by_{sanitize_filename(username)}.jpg"

    if message.document:
        original_name = sanitize_filename(message.document.file_name or "file")
        if len(caption) >= 3 and "." in original_name:
            ext = original_name.rsplit(".", 1)[-1]
            return f"{sanitize_filename(caption)}.{sanitize_filename(ext)}"
        return original_name

    return None


def build_public_id(filename: str) -> str:
    base_name = sanitize_public_id_component(Path(filename).stem)
    short_hash = uuid4().hex[:8]
    return f"{base_name}-{short_hash}"


async def upload_message_to_cloudinary(bot: Bot, message: Message, filename: str, temp_dir: Path) -> str:
    suffix = Path(filename).suffix or ".bin"
    with tempfile.NamedTemporaryFile(
        prefix="upload_",
        suffix=suffix,
        dir=temp_dir,
        delete=False,
    ) as tmp_file:
        temp_path = Path(tmp_file.name)

    try:
        file_id = None
        if message.photo:
            file_id = message.photo[-1].file_id
        elif message.document:
            file_id = message.document.file_id

        if file_id is None:
            raise RuntimeError("Unable to determine Telegram file id")

        await bot.download(file_id, destination=temp_path)
        logger.info("Downloaded Telegram file to temporary path: %s", temp_path)

        secure_url = await asyncio.to_thread(upload_to_cloudinary, temp_path, filename)
        return secure_url
    finally:
        try:
            temp_path.unlink(missing_ok=True)
            logger.info("Deleted temporary file: %s", temp_path)
        except OSError:
            logger.exception("Failed to delete temporary file: %s", temp_path)


def upload_to_cloudinary(local_file_path: Path, filename: str) -> str:
    public_id = build_public_id(filename)
    response = uploader.upload(
        file=str(local_file_path),
        public_id=public_id,
        overwrite=False,
        resource_type="auto",
    )
    if response.get("existing"):
        raise UploadRejectedByCloudinary(
            f"Cloudinary returned existing=true for public_id={public_id}"
        )
    secure_url = response.get("secure_url", "").strip()
    if not secure_url:
        raise RuntimeError("Cloudinary upload completed without secure_url")
    return secure_url


async def reply_access_denied(message: Message, bot: Bot) -> None:
    try:
        await bot.send_message(
            chat_id=message.from_user.id,
            text="You have no access",
            reply_to_message_id=message.message_id,
        )
    except Exception:
        logger.exception("Failed to send access denied message to user %s", message.from_user.id)


async def reply_auth_backend_unavailable(message: Message, bot: Bot) -> None:
    try:
        await bot.send_message(
            chat_id=message.from_user.id,
            text="Authorization service unavailable, try again later",
            reply_to_message_id=message.message_id,
        )
    except Exception:
        logger.exception("Failed to send auth backend unavailable message to user %s", message.from_user.id)


@router.message(CommandStart())
async def start(message: Message) -> None:
    user_id = message.from_user.id
    try:
        if not service_context.is_authorized(user_id):
            logger.warning("Unauthorized /start from user_id=%s", user_id)
            return
    except AuthorizationBackendUnavailable:
        logger.exception("Authorization check failed for user_id=%s", user_id)
        await reply_auth_backend_unavailable(message, bot=message.bot)
        return

    logger.info("Authorized /start from user_id=%s", user_id)


@router.message(F.photo | F.document)
async def scan_message(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id
    username = message.from_user.username or ""
    logger.info("Incoming upload request from user_id=%s username=%s", user_id, username)

    try:
        if not service_context.is_authorized(user_id):
            logger.warning("Unauthorized upload attempt from user_id=%s username=%s", user_id, username)
            await reply_access_denied(message, bot)
            return
    except AuthorizationBackendUnavailable:
        logger.exception("Authorization check failed for user_id=%s username=%s", user_id, username)
        await reply_auth_backend_unavailable(message, bot)
        return

    filename = build_filename(message, service_context.settings.default_file_prefix)
    if not filename:
        logger.warning("Message from user_id=%s did not produce a filename", user_id)
        return

    secure_url = ""
    cloudinary_rejected = False

    try:
        secure_url = await upload_message_to_cloudinary(
            bot=bot,
            message=message,
            filename=filename,
            temp_dir=service_context.settings.temp_dir,
        )
        logger.info(
            "Uploaded file to Cloudinary for user_id=%s filename=%s secure_url=%s",
            user_id,
            filename,
            secure_url,
        )
    except (CloudinaryError, UploadRejectedByCloudinary):
        cloudinary_rejected = True
        logger.exception("Cloudinary rejected upload for user_id=%s filename=%s", user_id, filename)
    except Exception:
        logger.exception("Upload flow failed for user_id=%s filename=%s", user_id, filename)

    escaped_filename = html.escape(filename)
    if secure_url:
        text = (
            f"<code>{escaped_filename}</code>\n\n"
            f"<a href=\"{html.escape(secure_url)}\">{html.escape(service_context.settings.upload_link_text)}</a>"
        )
    elif cloudinary_rejected:
        text = f"<code>{escaped_filename}</code>\n\nUpload rejected by Cloudinary"
    else:
        text = f"<code>{escaped_filename}</code>\n\nUpload failed"

    try:
        await bot.send_message(
            chat_id=user_id,
            text=text,
            reply_to_message_id=message.message_id,
        )
    except Exception:
        logger.exception("Failed to send reply to user_id=%s filename=%s", user_id, filename)


async def run() -> None:
    global service_context

    settings = read_settings()
    setup_logging(settings)
    configure_cloudinary(settings)
    service_context = ServiceContext(settings)

    if not settings.gspread_credentials_json_path.exists():
        raise FileNotFoundError(
            f"GSpread credentials file not found: {settings.gspread_credentials_json_path}"
        )

    pid_file = write_pid_file(settings)
    logger.info("Service started with pid=%s", os.getpid())

    bot = Bot(
        token=settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    stop_event = asyncio.Event()

    def _request_shutdown(signum, _frame):
        logger.info("Received signal %s, shutting down", signum)
        stop_event.set()

    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(signum, _request_shutdown)
        except ValueError:
            logger.warning("Signal handlers are unavailable in this runtime")

    polling_task = asyncio.create_task(
        dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
            handle_signals=False,
        )
    )
    stop_task = asyncio.create_task(stop_event.wait())

    try:
        done, pending = await asyncio.wait(
            {polling_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )

        if stop_task in done and not polling_task.done():
            await dispatcher.stop_polling()
            await polling_task

        for task in pending:
            task.cancel()
    finally:
        await bot.session.close()
        remove_pid_file(pid_file)
        logger.info("Service stopped")


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
