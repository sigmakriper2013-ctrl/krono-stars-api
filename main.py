import os
import logging
from fastapi import FastAPI, Request
import httpx

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://sigmakriper2013-ctrl.github.io/krono-stars/")
CHANNEL_URL = "https://t.me/krono_stars_channel"
SUPPORT_URL = "https://t.me/Krono_Stars_support"
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

RULES_TEXT = (
    "<b>Правила Krono Stars</b>\n\n"
    "1. Переход в канал <code>@krono_stars_channel</code> — информационный, звёзды за него не начисляются.\n"
    "2. Награды за задания и рефералов проходят проверку и холд (антифрод).\n"
    "3. За накрутку, мультиаккаунты и обход проверок начисляются страйки (лимит — 3/3).\n"
    "4. Вывод доступен от 100 ★ при отсутствии нарушений.\n"
    "5. По спорным ситуациям: @Krono_Stars_support"
)

app = FastAPI()
logger = logging.getLogger("krono_bot")


async def send_telegram(method: str, payload: dict):
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN is empty")
        return
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(f"{TELEGRAM_API}/{method}", json=payload)
        if resp.status_code >= 400:
            logger.error("Telegram API error %s: %s", resp.status_code, resp.text)


async def handle_start(chat_id: int, user_id: int, start_param: str | None):
    # Регистрация реферала не должна ломать /start
    if start_param and start_param.startswith("ref_"):
        try:
            ref_owner_id = start_param.removeprefix("ref_")
            if ref_owner_id != str(user_id):
                # TODO: сохрани связь referral -> ref_owner_id в своей БД
                pass
        except Exception as exc:
            logger.warning("Referral hook failed: %s", exc)

    text = (
        "<b>Krono Stars</b>\n\n"
        "Зарабатывай ★ за задания и приглашения.\n"
        "Канал: @krono_stars_channel\n"
        "Поддержка: @Krono_Stars_support\n\n"
        f"{RULES_TEXT}"
    )

    keyboard = {
        "inline_keyboard": [
            [{"text": "Открыть Krono Stars", "web_app": {"url": WEBAPP_URL}}],
            [
                {"text": "Канал", "url": CHANNEL_URL},
                {"text": "Поддержка", "url": SUPPORT_URL},
            ],
            [{"text": "Правила", "callback_data": "show_rules"}],
        ]
    }

    await send_telegram(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": keyboard,
        },
    )


@app.post("/webhook")
async def telegram_webhook(request: Request):
    update = await request.json()

    message = update.get("message")
    if message and isinstance(message.get("text"), str):
        text = message["text"].strip()
        chat_id = message["chat"]["id"]
        user_id = message["from"]["id"]
        if text.startswith("/start"):
            parts = text.split(maxsplit=1)
            payload = parts[1].strip() if len(parts) > 1 else None
            await handle_start(chat_id, user_id, payload)
        elif text.startswith("/rules"):
            await send_telegram(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": RULES_TEXT,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )

    callback = update.get("callback_query")
    if callback and callback.get("data") == "show_rules":
        chat_id = callback["message"]["chat"]["id"]
        await send_telegram(
            "answerCallbackQuery",
            {"callback_query_id": callback["id"]},
        )
        await send_telegram(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": RULES_TEXT,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )

    return {"ok": True}
