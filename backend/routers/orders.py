import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import database
from config import settings
from routers.auth import verify_token

router = APIRouter()
logger = logging.getLogger(__name__)

STATUS_MAP = {
    "draft": "Черновик",
    "new": "Новая заявка",
    "submitted": "Новая заявка",
    "in_work": "В работе",
    "done": "Готово",
    "canceled": "Отменено",
}


TELEGRAM_DELIVERY_FIELDS = [
    "telegram_delivery_status",
    "telegram_text_sent",
    "telegram_files_total",
    "telegram_files_sent",
    "telegram_delivery_attempts",
    "telegram_last_attempt_at",
    "telegram_next_attempt_at",
    "telegram_last_error",
    "telegram_delivered_at",
    "telegram_chat_id_used",
    "telegram_summary_message_id",
]


def with_telegram_delivery(order: dict) -> dict:
    normalized = dict(order)
    for field in TELEGRAM_DELIVERY_FIELDS:
        normalized.setdefault(field, None)
    return normalized


class OrderUpdate(BaseModel):
    status: str | None = None


class MessageCreate(BaseModel):
    text: str


@router.get("/")
async def get_orders(
    page: int = 1,
    limit: int = 200,
    status_filter: str | None = None,
    payload: dict = Depends(verify_token),
):
    try:
        if page < 1:
            page = 1
        if limit < 1:
            limit = 20
        offset = (page - 1) * limit
        orders = database.get_orders_paginated(limit, offset, status_filter)
        result = []
        for order in orders:
            order = with_telegram_delivery(order)
            order["status_label"] = STATUS_MAP.get(order.get("status"), order.get("status"))
            result.append(order)
        return result
    except Exception as exc:
        logger.exception("Ошибка получения списка заявок")
        raise HTTPException(status_code=500, detail="Ошибка получения списка заявок") from exc


@router.get("/stats")
async def get_order_stats(payload: dict = Depends(verify_token)):
    try:
        return database.get_order_statistics()
    except Exception:
        logger.exception("Ошибка получения статистики")
        return {"total_orders": 0, "new_orders": 0, "active_orders": 0}


@router.get("/{order_id}")
async def get_order(order_id: int, payload: dict = Depends(verify_token)):
    order = database.get_order(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    order = with_telegram_delivery(order)
    order["status_label"] = STATUS_MAP.get(order.get("status"), order.get("status"))
    return order


@router.put("/{order_id}")
async def update_order(order_id: int, order_update: OrderUpdate, payload: dict = Depends(verify_token)):
    current_order = database.get_order(order_id)
    if not current_order:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    if order_update.status:
        try:
            database.update_order_status(order_id, order_update.status)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Недопустимый статус") from exc
    return {"message": "Заявка обновлена"}


@router.get("/{order_id}/files")
async def get_order_files(order_id: int, payload: dict = Depends(verify_token)):
    files = database.get_order_delivery_files(order_id)
    result = []
    async with httpx.AsyncClient(timeout=20) as client:
        for item in files:
            file_url = None
            try:
                resp = await client.get(
                    f"https://api.telegram.org/bot{settings.bot_token}/getFile",
                    params={"file_id": item.get("telegram_file_id")},
                )
                if resp.status_code == 200:
                    data = (resp.json() or {}).get("result", {}) or {}
                    if data.get("file_path"):
                        file_url = f"https://api.telegram.org/file/bot{settings.bot_token}/{data['file_path']}"
            except Exception:
                logger.exception("Ошибка резолва telegram file_id")
            result.append({**item, "file_url": file_url})
    return {"files": result}


@router.get("/{order_id}/messages")
async def get_messages(order_id: int, payload: dict = Depends(verify_token)):
    return {"messages": database.list_order_messages(order_id, 30)}


@router.post("/{order_id}/messages")
async def send_message(order_id: int, body: MessageCreate, payload: dict = Depends(verify_token)):
    order = database.get_order(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    if order.get("status") == "canceled":
        raise HTTPException(status_code=400, detail="Нельзя отправить сообщение для отменённой заявки")

    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Текст сообщения пустой")

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                "http://bot:8081/internal/sendMessage",
                headers={"X-Internal-Key": settings.internal_api_key},
                json={"user_id": int(order["user_id"]), "text": text, "order_id": int(order_id)},
            )
    except Exception as exc:
        logger.exception("Ошибка вызова bot internal API")
        raise HTTPException(status_code=400, detail="Не удалось отправить сообщение в Telegram") from exc

    if response.status_code >= 400:
        detail = "Не удалось отправить сообщение в Telegram"
        try:
            detail = (response.json() or {}).get("detail", detail)
        except Exception:
            pass
        raise HTTPException(status_code=400, detail=detail)

    return {"message": "Сообщение отправлено"}
