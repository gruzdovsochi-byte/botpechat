import os
import re
import uuid
import json
import math
import asyncio
import logging
import tempfile
from dataclasses import dataclass
from typing import Optional, Dict, Any, Tuple

import fitz  # PyMuPDF
from dotenv import load_dotenv
from openai import OpenAI

from telegram import Update, Document, PhotoSize
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger("stamp-bot")


WAIT_PDF, WAIT_STAMP, WAIT_PLACEMENT = range(3)


# ----------------------------
# Helpers: units + parsing
# ----------------------------

def mm_to_pt(mm: float) -> float:
    return mm * 72.0 / 25.4

def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))

def ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)

def is_pdf(path: str) -> bool:
    return path.lower().endswith(".pdf")

def guess_image_ext(file_name: Optional[str]) -> str:
    if not file_name:
        return ".png"
    ext = os.path.splitext(file_name)[1].lower()
    return ext if ext in (".png", ".jpg", ".jpeg", ".webp") else ".png"


# ----------------------------
# OpenAI: convert instruction -> JSON placement
# ----------------------------

@dataclass
class Placement:
    page: int                 # 1-based
    anchor: str               # bottom_right, bottom_left, top_right, top_left, center
    margin_mm: float          # margin from edges for corner anchors
    width_mm: Optional[float] # if provided
    height_mm: Optional[float]# if provided
    x_mm: Optional[float]     # absolute (from left) if provided
    y_mm: Optional[float]     # absolute (from top) if provided

def _default_placement() -> Placement:
    return Placement(
        page=1,
        anchor="bottom_right",
        margin_mm=10.0,
        width_mm=40.0,
        height_mm=None,
        x_mm=None,
        y_mm=None
    )

def placement_to_rect_pt(
    pdf_page_rect: fitz.Rect,
    img_px: Tuple[int, int],
    placement: Placement
) -> fitz.Rect:
    """
    Возвращает прямоугольник (pt) в координатах PyMuPDF:
    - origin (0,0) = top-left
    - x -> вправо, y -> вниз
    """
    page_w_pt = pdf_page_rect.width
    page_h_pt = pdf_page_rect.height

    img_w_px, img_h_px = img_px
    if img_w_px <= 0 or img_h_px <= 0:
        raise ValueError("Invalid image size")

    aspect = img_w_px / img_h_px

    # Размеры штампа
    if placement.width_mm is not None:
        w_pt = mm_to_pt(placement.width_mm)
        h_pt = w_pt / aspect
    elif placement.height_mm is not None:
        h_pt = mm_to_pt(placement.height_mm)
        w_pt = h_pt * aspect
    else:
        # fallback
        w_pt = mm_to_pt(40.0)
        h_pt = w_pt / aspect

    # Не даём выйти за страницу
    w_pt = clamp(w_pt, mm_to_pt(5), page_w_pt)
    h_pt = clamp(h_pt, mm_to_pt(5), page_h_pt)

    # Абсолютные координаты (если заданы)
    if placement.x_mm is not None and placement.y_mm is not None:
        x0 = mm_to_pt(placement.x_mm)
        y0 = mm_to_pt(placement.y_mm)
        x0 = clamp(x0, 0, max(0, page_w_pt - w_pt))
        y0 = clamp(y0, 0, max(0, page_h_pt - h_pt))
        return fitz.Rect(x0, y0, x0 + w_pt, y0 + h_pt)

    margin_pt = mm_to_pt(placement.margin_mm if placement.margin_mm is not None else 10.0)

    anchor = (placement.anchor or "bottom_right").lower().strip()

    if anchor == "bottom_right":
        x0 = page_w_pt - margin_pt - w_pt
        y0 = page_h_pt - margin_pt - h_pt
    elif anchor == "bottom_left":
        x0 = margin_pt
        y0 = page_h_pt - margin_pt - h_pt
    elif anchor == "top_right":
        x0 = page_w_pt - margin_pt - w_pt
        y0 = margin_pt
    elif anchor == "top_left":
        x0 = margin_pt
        y0 = margin_pt
    elif anchor == "center":
        x0 = (page_w_pt - w_pt) / 2.0
        y0 = (page_h_pt - h_pt) / 2.0
    else:
        # fallback
        x0 = page_w_pt - margin_pt - w_pt
        y0 = page_h_pt - margin_pt - h_pt

    x0 = clamp(x0, 0, max(0, page_w_pt - w_pt))
    y0 = clamp(y0, 0, max(0, page_h_pt - h_pt))
    return fitz.Rect(x0, y0, x0 + w_pt, y0 + h_pt)

def parse_openai_json(text: str) -> Optional[Dict[str, Any]]:
    """
    Вынимает JSON из ответа, даже если модель добавила лишний текст.
    """
    text = text.strip()
    # 1) если уже чистый JSON
    if text.startswith("{") and text.endswith("}"):
        try:
            return json.loads(text)
        except Exception:
            pass
    # 2) ищем первый {...}
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None

def placement_from_dict(d: Dict[str, Any]) -> Placement:
    def fnum(x) -> Optional[float]:
        if x is None:
            return None
        try:
            return float(x)
        except Exception:
            return None

    return Placement(
        page=int(d.get("page", 1)),
        anchor=str(d.get("anchor", "bottom_right")),
        margin_mm=float(d.get("margin_mm", 10.0)),
        width_mm=fnum(d.get("width_mm")),
        height_mm=fnum(d.get("height_mm")),
        x_mm=fnum(d.get("x_mm")),
        y_mm=fnum(d.get("y_mm")),
    )

def get_openai_client() -> OpenAI:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not set")
    return OpenAI(api_key=api_key)

async def instruction_to_placement(
    instruction: str,
    page_count: int,
    page_size_pt: Tuple[float, float],
) -> Placement:
    """
    GPT превращает инструкцию в строгий JSON:
    {
      "page": 1,
      "anchor": "bottom_right|bottom_left|top_right|top_left|center",
      "margin_mm": 10,
      "width_mm": 40,         (optional)
      "height_mm": 30,        (optional)
      "x_mm": 120, "y_mm": 50 (optional absolute from top-left)
    }

    Правила:
    - Если x_mm/y_mm заданы -> используем их (absolute).
    - Иначе anchor+margin.
    """
    model = os.getenv("OPENAI_MODEL", "gpt-5")

    # OpenAI Python SDK синхронный; чтобы не блокировать event-loop — выносим в thread.
    def _call() -> Placement:
        client = get_openai_client()
        w_pt, h_pt = page_size_pt
        w_mm = w_pt * 25.4 / 72.0
        h_mm = h_pt * 25.4 / 72.0

        sys = (
            "You convert a user's stamp placement instruction into STRICT JSON only. "
            "No markdown, no prose, JSON only.\n\n"
            "Allowed anchors: bottom_right, bottom_left, top_right, top_left, center.\n"
            "If user gives absolute coordinates, output x_mm and y_mm (from TOP-LEFT).\n"
            "If user gives size, prefer width_mm; keep aspect ratio if only one dimension.\n"
            "If unclear, choose a safe default: page=1, anchor=bottom_right, margin_mm=10, width_mm=40.\n"
        )

        user = (
            f"PDF page_count={page_count}. Page size (mm) approx: width={w_mm:.2f}, height={h_mm:.2f}.\n"
            f"User instruction: {instruction}\n\n"
            "Return JSON with keys: page, anchor, margin_mm, width_mm, height_mm, x_mm, y_mm."
        )

        resp = client.responses.create(
            model=model,
            input=[
                {"role": "system", "content": sys},
                {"role": "user", "content": user},
            ],
        )

        # В Responses API текст обычно лежит в output_text
        out_text = getattr(resp, "output_text", None)
        if not out_text:
            # fallback: пытаемся собрать из output
            try:
                out_text = resp.output[0].content[0].text  # type: ignore
            except Exception:
                out_text = ""

        d = parse_openai_json(out_text or "")
        if not d:
            return _default_placement()

        try:
            p = placement_from_dict(d)
        except Exception:
            p = _default_placement()

        # sanity
        p.page = int(clamp(p.page, 1, max(1, page_count)))
        if not p.anchor:
            p.anchor = "bottom_right"
        if p.margin_mm is None:
            p.margin_mm = 10.0
        return p

    return await asyncio.to_thread(_call)


# ----------------------------
# PDF stamping (local)
# ----------------------------

def stamp_pdf(
    pdf_path: str,
    image_path: str,
    placement: Placement,
    out_path: str
) -> None:
    doc = fitz.open(pdf_path)
    if doc.page_count <= 0:
        raise ValueError("PDF has no pages")

    page_index = int(clamp(placement.page, 1, doc.page_count)) - 1
    page = doc.load_page(page_index)

    pix = fitz.Pixmap(image_path)
    img_px = (pix.width, pix.height)

    rect = placement_to_rect_pt(page.rect, img_px, placement)

    # Вставка картинки
    page.insert_image(rect, filename=image_path, keep_proportion=True, overlay=True)

    doc.save(out_path)
    doc.close()


# ----------------------------
# Telegram Bot handlers
# ----------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text(
        "Отправьте PDF (документ)."
    )
    return WAIT_PDF

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("Отменено. /start чтобы начать заново.")
    return ConversationHandler.END

async def handle_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.document:
        await msg.reply_text("Нужен PDF как документ.")
        return WAIT_PDF

    doc: Document = msg.document
    file_name = doc.file_name or "input.pdf"
    if not file_name.lower().endswith(".pdf"):
        await msg.reply_text("Файл должен быть .pdf")
        return WAIT_PDF

    # Telegram get_file/download_to_drive
    tg_file = await doc.get_file()
    tmp_dir = tempfile.gettempdir()
    session_id = context.user_data.get("session_id") or str(uuid.uuid4())
    context.user_data["session_id"] = session_id

    pdf_path = os.path.join(tmp_dir, f"{session_id}_input.pdf")
    await tg_file.download_to_drive(custom_path=pdf_path)

    # validate
    try:
        pdf_doc = fitz.open(pdf_path)
        page_count = pdf_doc.page_count
        if page_count <= 0:
            raise ValueError("empty pdf")
        first_page = pdf_doc.load_page(0)
        page_size_pt = (first_page.rect.width, first_page.rect.height)
        pdf_doc.close()
    except Exception as e:
        logger.exception("PDF read failed: %s", e)
        await msg.reply_text("Не удалось прочитать PDF. Попробуйте другой файл.")
        return WAIT_PDF

    context.user_data["pdf_path"] = pdf_path
    context.user_data["page_count"] = page_count
    context.user_data["page_size_pt"] = page_size_pt

    await msg.reply_text(
        "Теперь отправьте изображение печати (лучше PNG с прозрачностью)."
    )
    return WAIT_STAMP

async def handle_stamp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg:
        return WAIT_STAMP

    session_id = context.user_data.get("session_id") or str(uuid.uuid4())
    context.user_data["session_id"] = session_id

    tmp_dir = tempfile.gettempdir()

    image_path = None

    # Вариант 1: фото
    if msg.photo:
        # берем самое большое
        photo: PhotoSize = msg.photo[-1]
        tg_file = await photo.get_file()
        image_path = os.path.join(tmp_dir, f"{session_id}_stamp.jpg")
        await tg_file.download_to_drive(custom_path=image_path)

    # Вариант 2: документ-картинка
    elif msg.document and (msg.document.mime_type or "").startswith("image/"):
        doc: Document = msg.document
        tg_file = await doc.get_file()
        ext = guess_image_ext(doc.file_name)
        image_path = os.path.join(tmp_dir, f"{session_id}_stamp{ext}")
        await tg_file.download_to_drive(custom_path=image_path)

    if not image_path:
        await msg.reply_text("Нужно фото или картинка (image/*).")
        return WAIT_STAMP

    # validate image by loading pixmap
    try:
        pix = fitz.Pixmap(image_path)
        if pix.width <= 0 or pix.height <= 0:
            raise ValueError("bad image")
    except Exception as e:
        logger.exception("Image read failed: %s", e)
        await msg.reply_text("Не удалось прочитать изображение. Попробуйте другое.")
        return WAIT_STAMP

    context.user_data["image_path"] = image_path

    await msg.reply_text(
        "Теперь напишите, куда ставить печать.\n\n"
        "Примеры:\n"
        "- 'стр 1, справа снизу, отступ 10мм, ширина 40мм'\n"
        "- 'page 2 top left margin 15mm width 35mm'\n"
        "- 'стр 1 x=120мм y=220мм width=45мм' (x/y от верхнего левого угла)"
    )
    return WAIT_PLACEMENT

async def handle_placement(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        await msg.reply_text("Нужен текст с инструкцией размещения.")
        return WAIT_PLACEMENT

    pdf_path = context.user_data.get("pdf_path")
    image_path = context.user_data.get("image_path")
    page_count = context.user_data.get("page_count")
    page_size_pt = context.user_data.get("page_size_pt")

    if not pdf_path or not image_path or not page_count or not page_size_pt:
        await msg.reply_text("Сессия повреждена. /start и повторите.")
        return ConversationHandler.END

    instruction = msg.text.strip()
    await msg.reply_text("Обрабатываю…")

    # GPT -> placement
    try:
        placement = await instruction_to_placement(
            instruction=instruction,
            page_count=int(page_count),
            page_size_pt=tuple(page_size_pt),
        )
    except Exception as e:
        logger.exception("OpenAI placement failed: %s", e)
        placement = _default_placement()

    # Stamp locally
    session_id = context.user_data.get("session_id") or str(uuid.uuid4())
    out_path = os.path.join(tempfile.gettempdir(), f"{session_id}_stamped.pdf")

    try:
        await asyncio.to_thread(stamp_pdf, pdf_path, image_path, placement, out_path)
    except Exception as e:
        logger.exception("Stamp failed: %s", e)
        await msg.reply_text("Не удалось наложить печать. Проверьте PDF/картинку и попробуйте снова.")
        return ConversationHandler.END

    # Send result
    try:
        with open(out_path, "rb") as f:
            await msg.reply_document(
                document=f,
                filename="stamped.pdf",
                caption=(
                    f"Готово.\n"
                    f"page={placement.page}, anchor={placement.anchor}, margin={placement.margin_mm}mm, "
                    f"width={placement.width_mm}mm, height={placement.height_mm}mm, "
                    f"x={placement.x_mm}mm, y={placement.y_mm}mm"
                ),
            )
    except Exception as e:
        logger.exception("Send failed: %s", e)
        await msg.reply_text("Файл готов, но не удалось отправить его в Telegram.")
        return ConversationHandler.END

    # Cleanup (best-effort)
    for p in (pdf_path, image_path, out_path):
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except Exception:
            pass

    context.user_data.clear()
    return ConversationHandler.END


def main() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")

    app = Application.builder().token(token).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            WAIT_PDF: [MessageHandler(filters.Document.PDF, handle_pdf)],
            WAIT_STAMP: [
                MessageHandler(filters.PHOTO, handle_stamp),
                MessageHandler(filters.Document.IMAGE, handle_stamp),
            ],
            WAIT_PLACEMENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_placement)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )

    app.add_handler(conv)
    app.add_handler(CommandHandler("cancel", cancel))

    logger.info("Bot started")
    app.run_polling(close_loop=False)


if __name__ == "__main__":
    main()