import asyncio
import logging
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Depends, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, attributes
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.config import settings
from app.db import Base, engine, session, SessionLocal
from app.models import (
    Product,
    ProductImage,
    Booking,
    Post,
    PostImage,
    AdminSession,
)
from app.max_api import MaxAPI
from app.logic import reserve, cancel, extend, expire_bookings


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("cenopad")

scheduler = AsyncIOScheduler(timezone=settings.timezone)
polling_task = None
polling_stop = asyncio.Event()

MAX_PHOTOS = 11
MAX_BOT_LINK = "https://max.ru/se14709074_1_bot"


# ---------------------------------------------------------
# ОБЩИЕ ФУНКЦИИ
# ---------------------------------------------------------

def is_admin(user_id):
    return (
        settings.max_admin_user_id is not None
        and user_id is not None
        and int(user_id) == int(settings.max_admin_user_id)
    )


def require_admin(x_admin_secret: str | None):
    if (
        not settings.admin_secret
        or settings.admin_secret.startswith("CHANGE_ME")
        or x_admin_secret != settings.admin_secret
    ):
        raise HTTPException(401, "Нет доступа администратора")


class ProductIn(BaseModel):
    title: str = Field(min_length=1, max_length=250)
    description: str = ""
    price_rub: float = Field(gt=0)
    quantity: int = Field(ge=1)
    image_url: str | None = None
    compare_url: str | None = None


class PostIn(BaseModel):
    text: str = Field(min_length=1)
    image_url: str | None = None


def product_json(p: Product):
    return {
        "id": p.id,
        "title": p.title,
        "description": p.description,
        "price_rub": float(p.price_rub),
        "quantity": p.available_qty,
        "image_url": p.image_url,
        "compare_url": p.compare_url,
    }


def booking_expiry_text(booking):
    expiry = booking.expires_at
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    local_expiry = expiry.astimezone(ZoneInfo(settings.timezone))
    return local_expiry.strftime("%d.%m.%Y в %H:%M")


async def notify_user(api: MaxAPI, user_id: int, message: str):
    try:
        await api.send_user_text(int(user_id), message)
    except Exception:
        logger.info("Не удалось отправить сообщение пользователю %s", user_id, exc_info=True)


def create_booking_start_link(booking):
    token = secrets.token_urlsafe(32)
    booking.start_token = token
    return f"{MAX_BOT_LINK}?start={token}"


def booking_control_keyboard(api: MaxAPI, booking):
    buttons = [[{
        "type": "callback",
        "text": f"❌ Отменить бронь №{booking.id}",
        "payload": f"cancel:{booking.id}",
    }]]
    if not booking.extended_once:
        buttons.append([{
            "type": "callback",
            "text": f"⏳ Продлить бронь №{booking.id}",
            "payload": f"extend:{booking.id}",
        }])
    return [api.keyboard(buttons)]


async def send_booking_confirmation(api: MaxAPI, booking, product):
    expiry_text = booking_expiry_text(booking)
    total = product.price_rub * booking.quantity
    await api.send_user_text(
        int(booking.max_user_id),
        f"✅ Бронь №{booking.id} подтверждена!\n\n"
        f"Товар: {product.title}\n"
        f"Количество: {booking.quantity} шт.\n"
        f"Сумма: {total} ₽\n"
        f"Срок действия: до {expiry_text} по Москве.\n\n"
        "Здесь можно отменить или продлить бронь.",
        booking_control_keyboard(api, booking),
    )


async def process_booking_start(api: MaxAPI, user_id: int, payload: str | None):
    if not payload:
        await notify_user(api, user_id, "Привет! Теперь я смогу присылать сюда подтверждения и уведомления о бронях.\n\nОформить бронь можно кнопкой под товаром в групповом чате.")
        return

    db = SessionLocal()
    try:
        booking = db.scalar(select(Booking).where(Booking.start_token == payload, Booking.max_user_id == int(user_id), Booking.status == "active"))
        if not booking:
            await notify_user(api, user_id, "Ссылка не найдена, уже использована или бронь больше не активна.\n\nОтправьте «Мои брони», чтобы посмотреть актуальные бронирования.")
            return

        product = db.get(Product, booking.product_id)
        if not product:
            await notify_user(api, user_id, "Не удалось найти товар этой брони. Напишите администратору.")
            return

        booking.start_token = None
        db.commit()
        await send_booking_confirmation(api, booking, product)
    except Exception:
        db.rollback()
        logger.exception("Ошибка обработки ссылки брони user_id=%s", user_id)
        await notify_user(api, user_id, "Не удалось открыть информацию о брони. Напишите «Мои брони» в чате с ботом.")
    finally:
        db.close()


def admin_menu_keyboard(api: MaxAPI):
    return api.keyboard([
        [{"type": "callback", "text": "➕ Добавить товар", "payload": "admin:add"}],
        [{"type": "callback", "text": "📝 Создать пост", "payload": "admin:post"}],
        [{"type": "callback", "text": "📦 Мои товары", "payload": "admin:products"}, {"type": "callback", "text": "📋 Брони", "payload": "admin:bookings"}],
        [{"type": "callback", "text": "📊 Статистика", "payload": "admin:stats"}],
    ])


def book_more_keyboard(api: MaxAPI, product_id: int):
    return api.keyboard([[{"type": "callback", "text": "➕ Забронировать ещё", "payload": f"bookmore:{product_id}"}]])


async def show_admin_menu(api: MaxAPI, user_id: int):
    db = SessionLocal()
    try:
        state = db.get(AdminSession, int(user_id))
        if state:
            state.state = "menu"
            state.data = {}
            state.updated_at = datetime.now(timezone.utc)
            db.commit()
    finally:
        db.close()
    await api.send_user_text(int(user_id), "👋 Панель администратора\n\nЧто будем делать?", [admin_menu_keyboard(api)])


def get_admin_session(db: Session, user_id: int):
    state = db.get(AdminSession, int(user_id))
    if not state:
        state = AdminSession(admin_id=int(user_id), state="menu", data={})
        db.add(state)
        db.commit()
        db.refresh(state)
    if state.data is None:
        state.data = {}
    return state


def set_admin_state(db: Session, user_id: int, state_name: str, data=None):
    state = get_admin_session(db, user_id)
    state.state = state_name
    state.data = dict(data or {})
    state.updated_at = datetime.now(timezone.utc)
    
    # Ключевое исправление для SQLAlchemy JSON-полей
    attributes.flag_modified(state, "data")
    
    db.commit()
    db.refresh(state)


def format_product_preview(data):
    return (
        "👀 Предварительный просмотр товара\n\n"
        f"🔥 {data.get('title', '')}\n\n"
        f"{data.get('description', '')}\n\n"
        f"💰 Цена: {data.get('price', '')} ₽\n"
        f"📦 Количество: {data.get('quantity', '')} шт.\n"
        f"🔗 Ссылка для сравнения: {data.get('compare_url') or 'не указана'}\n\n"
        f"📸 Фотографий: {len(data.get('photos', []))}\n\n"
        "Проверь данные и нажми «Опубликовать»."
    )


async def show_product_preview(api: MaxAPI, user_id: int):
    db = SessionLocal()
    try:
        state = get_admin_session(db, user_id)
        if state.state != "product_preview":
            await api.send_user_text(user_id, "Сначала закончи заполнение товара.")
            return
        data = dict(state.data or {})
        await api.send_user_text(user_id, format_product_preview(data), [api.keyboard([
            [{"type": "callback", "text": "🚀 Опубликовать", "payload": "admin:product_publish"}],
            [{"type": "callback", "text": "↩️ В меню", "payload": "admin:menu"}],
        ])])
    finally:
        db.close()


# ---------------------------------------------------------
# МАСТЕР ДОБАВЛЕНИЯ ТОВАРА
# ---------------------------------------------------------

async def start_add_product(api: MaxAPI, user_id: int):
    db = SessionLocal()
    try:
        set_admin_state(db, user_id, "product_title", {"photos": []})
    finally:
        db.close()
    await api.send_user_text(user_id, "➕ Добавление товара\n\nШаг 1 из 7.\nНапиши название товара.", [api.keyboard([[{"type": "callback", "text": "↩️ В меню", "payload": "admin:menu"}]])])


async def handle_product_wizard(api: MaxAPI, user_id: int, text: str, attachments: list):
    db = SessionLocal()
    try:
        state = get_admin_session(db, user_id)
        data = dict(state.data or {})
        current = state.state

        if current == "product_title":
            if not text: return await api.send_user_text(user_id, "Напиши название товара текстом.")
            if len(text) > 250: return await api.send_user_text(user_id, "Название слишком длинное. Максимум 250 символов.")
            data["title"] = text
            set_admin_state(db, user_id, "product_description", data)
            return await api.send_user_text(user_id, "Шаг 2 из 7.\nНапиши описание товара.\n\nЕсли описание не нужно, отправь «-».")

        if current == "product_description":
            data["description"] = "" if text == "-" else text
            set_admin_state(db, user_id, "product_price", data)
            return await api.send_user_text(user_id, "Шаг 3 из 7.\nУкажи цену в рублях.\nНапример: 1290 или 1290.50")

        if current == "product_price":
            try:
                price = float(text.replace(",", "."))
                if price <= 0 or price > 100000000: raise ValueError
            except (ValueError, AttributeError):
                return await api.send_user_text(user_id, "Не удалось распознать цену. Напиши положительное число, например 1290.")
            data["price"] = round(price, 2)
            set_admin_state(db, user_id, "product_quantity", data)
            return await api.send_user_text(user_id, "Шаг 4 из 7.\nСколько штук товара есть в наличии?")

        if current == "product_quantity":
            try:
                quantity = int(text)
                if quantity < 1 or quantity > 1000000: raise ValueError
            except (ValueError, TypeError):
                return await api.send_user_text(user_id, "Укажи целое положительное количество.")
            data["quantity"] = quantity
            set_admin_state(db, user_id, "product_compare", data)
            return await api.send_user_text(user_id, "Шаг 5 из 7.\nОтправь ссылку для сравнения цены.\n\nЕсли ссылки нет, отправь «-».")

        if current == "product_compare":
            data["compare_url"] = None if text == "-" else text
            data["photos"] = []
            set_admin_state(db, user_id, "product_photos", data)
            return await api.send_user_text(user_id, "Шаг 6 из 7.\nТеперь отправляй фотографии товара.\n\nМожно отправить несколько фотографий отдельными сообщениями.\n\nКогда закончишь, нажми кнопку «✅ Готово».\nФотографии можно пропустить.", [api.keyboard([[{"type": "callback", "text": "✅ Готово", "payload": "admin:product_done"}]])])

        if current == "product_photos":
            if text in {"/done", "/готово"}:
                set_admin_state(db, user_id, "product_preview", data)
                return await show_product_preview(api, user_id)

            remaining = MAX_PHOTOS - len(data.get("photos", []))
            if remaining <= 0:
                return await api.send_user_text(user_id, "Достигнут лимит в 11 фотографий. Нажми «Готово».")

            new_photos = await save_incoming_photos(api, attachments)
            if not new_photos:
                return await api.send_user_text(user_id, "Я не нашёл фотографию в сообщении. Отправь изображение или нажми «Готово».", [api.keyboard([[{"type": "callback", "text": "✅ Готово", "payload": "admin:product_done"}]])])

            data.setdefault("photos", [])
            data["photos"].extend(new_photos[:remaining])
            set_admin_state(db, user_id, "product_photos", data)
            return await api.send_user_text(user_id, f"✅ Сохранено фотографий: {len(data['photos'])} из {MAX_PHOTOS}.\n\nОтправляй следующие фотографии или нажми «Готово».", [api.keyboard([[{"type": "callback", "text": "✅ Готово", "payload": "admin:product_done"}]])])

        if current == "product_preview":
            return await api.send_user_text(user_id, "Товар уже подготовлен. Нажми кнопку «Опубликовать» или «В меню».")
    finally:
        db.close()


# ==============================================================================
# ЗАГРУЗКА ФОТО В БЕСПЛАТНОЕ ОБЛАКО (ImgBB)
# ==============================================================================
async def save_incoming_photos(api: MaxAPI, attachments: list):
    saved_urls = []
    
    async with httpx.AsyncClient() as client:
        for item in attachments:
            item_type = item.get("type", "").lower()
            if item_type not in ("image", "photo"):
                continue
            
            payload = item.get("payload") or {}
            image_url = payload.get("url") or payload.get("file_url") or payload.get("src")
            if not image_url:
                continue

            try:
                logger.info("MAX: Загрузка изображения в ImgBB...")
                
                # ImgBB умеет принимать прямые URL, скачивать их к себе и отдавать нам постоянную ссылку
                response = await client.post(
                    "https://api.imgbb.com/1/upload",
                    data={
                        "key": settings.imgbb_api_key,
                        "image": image_url
                    },
                    timeout=15.0
                )
                response.raise_for_status()
                result = response.json()
                
                if result.get("success"):
                    direct_url = result["data"]["url"]
                    saved_urls.append(direct_url)
                    logger.info("MAX: Изображение успешно загружено: %s", direct_url)
                else:
                    logger.warning("MAX: Ошибка загрузки в ImgBB: %s", result)
                    
            except Exception as e:
                logger.exception("MAX: Исключение при загрузке фотографии: %s", e)
                
    return saved_urls
# ==============================================================================


async def publish_product_from_wizard(api: MaxAPI, user_id: int):
    db = SessionLocal()
    try:
        state = get_admin_session(db, user_id)
        if state.state != "product_preview":
            return await api.send_user_text(user_id, "Нет товара, подготовленного к публикации. Начни добавление заново через меню.")
        if not settings.max_test_chat_id:
            return await api.send_user_text(user_id, "Не настроен MAX_TEST_CHAT_ID.")

        data = dict(state.data or {})
        raw_photos = data.get("photos", [])
        
        if not data.get("title") or not data.get("price"):
            return await api.send_user_text(user_id, "Не хватает данных товара. Начни добавление заново.")

        # Фото теперь хранятся как публичные URL из ImgBB, проверка Path.exists() не нужна
        photos = raw_photos[:MAX_PHOTOS]

        product = Product(
            title=data["title"],
            description=data.get("description", ""),
            price_rub=data["price"],
            total_qty=data["quantity"],
            available_qty=data["quantity"],
            compare_url=data.get("compare_url"),
            image_url=photos[0] if photos else None,
            published=False,
        )
        db.add(product)
        db.flush()

        for index, image_path in enumerate(photos):
            db.add(ProductImage(product_id=product.id, image_url=image_path, sort_order=index))

        result = await api.send_product(settings.max_test_chat_id, product, image_paths=photos or None)
        product.published = True
        product.first_published_at = datetime.now(timezone.utc)
        message = result.get("message") or {}
        body = message.get("body") or {}
        product.max_message_id = str(body.get("mid") or result.get("message_id") or "")

        state.state = "menu"
        state.data = {}
        state.updated_at = datetime.now(timezone.utc)
        product_id = product.id
        product_title = product.title
        db.commit()

        await api.send_user_text(user_id, f"✅ Товар «{product_title}» опубликован в тестовой группе!\n\nНомер товара: {product_id}", [admin_menu_keyboard(api)])
    except Exception:
        db.rollback()
        logger.exception("Ошибка публикации товара из мастера")
        await api.send_user_text(user_id, "❌ Не удалось опубликовать товар.\n\nДанные мастера сохранены. Можно попробовать нажать «Опубликовать» ещё раз.")
    finally:
        db.close()


# ---------------------------------------------------------
# МАСТЕР СОЗДАНИЯ ПОСТА
# ---------------------------------------------------------

async def start_post_wizard(api: MaxAPI, user_id: int):
    db = SessionLocal()
    try:
        set_admin_state(db, user_id, "post_text", {"photos": []})
    finally:
        db.close()
    await api.send_user_text(user_id, "📝 Создание поста\n\nНапиши текст публикации.", [api.keyboard([[{"type": "callback", "text": "↩️ В меню", "payload": "admin:menu"}]])])


async def handle_post_wizard(api: MaxAPI, user_id: int, text: str, attachments: list):
    db = SessionLocal()
    try:
        state = get_admin_session(db, user_id)
        data = dict(state.data or {})

        if state.state == "post_text":
            if not text: return await api.send_user_text(user_id, "Отправь текст поста.")
            data["text"] = text
            data["photos"] = []
            set_admin_state(db, user_id, "post_photos", data)
            return await api.send_user_text(user_id, "Теперь отправляй фотографии к посту.\n\nМожно несколько фотографий.\nКогда закончишь, напиши /done.\nЕсли фотографии не нужны, напиши /done.")

        if state.state == "post_photos":
            if text == "/done":
                set_admin_state(db, user_id, "post_preview", data)
                return await api.send_user_text(user_id, f"👀 Предварительный просмотр поста\n\n{data.get('text', '')}\n\n📸 Фотографий: {len(data.get('photos', []))}\n\nОпубликовать в тестовую группу?", [api.keyboard([
                    [{"type": "callback", "text": "✅ Опубликовать", "payload": "admin:post_publish"}],
                    [{"type": "callback", "text": "↩️ В меню", "payload": "admin:menu"}],
                ])])

            remaining = MAX_PHOTOS - len(data.get("photos", []))
            if remaining <= 0:
                return await api.send_user_text(user_id, "Достигнут лимит фотографий. Напиши /done.")

            new_photos = await save_incoming_photos(api, attachments)
            if not new_photos:
                return await api.send_user_text(user_id, "Не удалось найти фотографию. Отправь изображение или напиши /done.")

            data.setdefault("photos", [])
            data["photos"].extend(new_photos[:remaining])
            set_admin_state(db, user_id, "post_photos", data)
            return await api.send_user_text(user_id, f"✅ Фотографий сохранено: {len(data['photos'])} из {MAX_PHOTOS}.\nОтправляй ещё или напиши /done.")

        if state.state == "post_preview":
            return await api.send_user_text(user_id, "Пост готов. Используй кнопку публикации.")
    finally:
        db.close()


async def publish_admin_post(api: MaxAPI, user_id: int):
    db = SessionLocal()
    try:
        state = get_admin_session(db, user_id)
        if state.state != "post_preview":
            return await api.send_user_text(user_id, "Нет подготовленного поста.")

        data = dict(state.data or {})
        text = data.get("text", "")
        if not settings.max_test_chat_id:
            return await api.send_user_text(user_id, "Не настроен MAX_TEST_CHAT_ID.")

        # Для поста мы используем уже загруженные в облако ссылки
        attachments = [{"type": "image", "payload": {"url": img_url}} for img_url in data.get("photos", [])]

        result = await api.send_text(settings.max_test_chat_id, text, attachments or None)
        message = result.get("message") or {}
        body = message.get("body") or {}
        message_id = str(body.get("mid") or result.get("message_id") or "")

        post = Post(text=text, image_url=data.get("photos", [None])[0] if data.get("photos") else None, max_message_id=message_id or None)
        db.add(post)
        db.flush()

        for index, image_path in enumerate(data.get("photos", [])):
            db.add(PostImage(post_id=post.id, image_url=image_path, sort_order=index))

        state.state = "menu"
        state.data = {}
        state.updated_at = datetime.now(timezone.utc)
        db.commit()

        await api.send_user_text(user_id, "✅ Пост опубликован в тестовой группе!", [admin_menu_keyboard(api)])
    except Exception:
        db.rollback()
        logger.exception("Ошибка публикации поста")
        await api.send_user_text(user_id, "Не удалось опубликовать пост. Проверь настройки и попробуй ещё раз.")
    finally:
        db.close()


# ---------------------------------------------------------
# ПУБЛИКАЦИЯ СУЩЕСТВУЮЩЕГО ТОВАРА
# ---------------------------------------------------------

async def publish_admin_product(api: MaxAPI, user_id: int, product_id: int):
    db = SessionLocal()
    try:
        product = db.get(Product, product_id)
        if not product: return await api.send_user_text(user_id, "Товар не найден.")
        if product.published: return await api.send_user_text(user_id, "Этот товар уже опубликован.")
        if not settings.max_test_chat_id: return await api.send_user_text(user_id, "Не настроен MAX_TEST_CHAT_ID.")

        images = db.scalars(select(ProductImage).where(ProductImage.product_id == product.id).order_by(ProductImage.sort_order)).all()
        image_paths = [image.image_url for image in images]  # URL из ImgBB, проверка Path.exists() не нужна

        result = await api.send_product(settings.max_test_chat_id, product, image_paths=image_paths or None)
        product.published = True
        if not product.first_published_at:
            product.first_published_at = datetime.now(timezone.utc)

        message = result.get("message") or {}
        body = message.get("body") or {}
        product.max_message_id = str(body.get("mid") or result.get("message_id") or "")
        db.commit()

        await api.send_user_text(user_id, f"✅ Товар «{product.title}» опубликован в тестовой группе!", [admin_menu_keyboard(api)])
    except Exception:
        db.rollback()
        logger.exception("Ошибка публикации товара id=%s", product_id)
        await api.send_user_text(user_id, "Не удалось опубликовать товар. Подробности есть в терминале.")
    finally:
        db.close()


# ---------------------------------------------------------
# АДМИНИСТРАТИВНЫЕ РАЗДЕЛЫ
# ---------------------------------------------------------

async def show_admin_products(api: MaxAPI, user_id: int):
    db = SessionLocal()
    try:
        products = db.scalars(select(Product).order_by(Product.created_at.desc())).all()
        if not products:
            text = "Товаров пока нет."
        else:
            lines = ["📦 Товары магазина:"]
            for product in products[:30]:
                status = "опубликован" if product.published else "не опубликован"
                lines.append(f"\n№{product.id} — {product.title}\n{product.price_rub} ₽ | {product.available_qty} шт. | {status}")
            text = "\n".join(lines)
        await api.send_user_text(user_id, text, [admin_menu_keyboard(api)])
    finally:
        db.close()


async def show_admin_bookings(api: MaxAPI, user_id: int):
    db = SessionLocal()
    try:
        rows = db.scalars(select(Booking).where(Booking.status == "active").order_by(Booking.created_at.desc()).limit(30)).all()
        if not rows:
            text = "Активных броней нет."
        else:
            lines = ["📋 Активные брони:"]
            for booking in rows:
                product = db.get(Product, booking.product_id)
                title = product.title if product else f"Товар №{booking.product_id}"
                expiry = booking.expires_at
                if expiry.tzinfo is None: expiry = expiry.replace(tzinfo=timezone.utc)
                local_expiry = expiry.astimezone(ZoneInfo(settings.timezone))
                lines.append(f"\nБронь №{booking.id}: {title}\n{booking.quantity} шт. до {local_expiry:%d.%m %H:%M}\nПокупатель: {booking.max_user_id}")
            text = "\n".join(lines)
        await api.send_user_text(user_id, text, [admin_menu_keyboard(api)])
    finally:
        db.close()


async def show_admin_stats(api: MaxAPI, user_id: int):
    db = SessionLocal()
    try:
        products = db.query(Product).count()
        published = db.query(Product).filter(Product.published.is_(True)).count()
        active = db.query(Booking).filter(Booking.status == "active").count()
        all_bookings = db.query(Booking).count()
        posts = db.query(Post).count()
        await api.send_user_text(user_id, f"📊 Статистика магазина\n\nВсего товаров: {products}\nОпубликовано: {published}\nАктивных броней: {active}\nВсего броней: {all_bookings}\nОпубликовано постов: {posts}", [admin_menu_keyboard(api)])
    finally:
        db.close()


async def show_user_bookings(api: MaxAPI, user_id: int):
    db = SessionLocal()
    try:
        rows = db.scalars(select(Booking).where(Booking.max_user_id == int(user_id), Booking.status == "active").order_by(Booking.created_at.desc())).all()
        if not rows:
            return await api.send_user_text(int(user_id), "У вас пока нет активных броней.")

        lines = ["📦 Ваши активные брони:"]
        buttons = []
        for booking in rows:
            product = db.get(Product, booking.product_id)
            title = product.title if product else f"Товар №{booking.product_id}"
            expiry = booking.expires_at
            if expiry.tzinfo is None: expiry = expiry.replace(tzinfo=timezone.utc)
            local_expiry = expiry.astimezone(ZoneInfo(settings.timezone))
            lines.append(f"\nБронь №{booking.id}: {title} — {booking.quantity} шт.\nДо {local_expiry:%H:%M %d.%m}")
            buttons.append([{"type": "callback", "text": f"Отменить №{booking.id}", "payload": f"cancel:{booking.id}"}])
            if not booking.extended_once:
                buttons.append([{"type": "callback", "text": f"Продлить №{booking.id}", "payload": f"extend:{booking.id}"}])
        await api.send_user_text(int(user_id), "\n".join(lines), [api.keyboard(buttons)])
    finally:
        db.close()


# ---------------------------------------------------------
# ОБРАБОТКА СООБЩЕНИЙ И CALLBACK
# ---------------------------------------------------------

async def process_message_created(update: dict):
    message = update.get("message") or {}
    body = message.get("body") or {}
    attachments = body.get("attachments") or []
    user_id = (message.get("sender") or {}).get("user_id")
    text_original = (body.get("text") or "").strip()
    text = text_original.lower()

    logger.info("MAX MESSAGE: user_id=%s; text=%r; attachments_count=%d", user_id, text_original, len(attachments))
    if not user_id: return

    api = MaxAPI()
    if is_admin(user_id):
        if text in {"/menu", "меню", "в меню", "/cancel", "отмена"}:
            return await show_admin_menu(api, int(user_id))

        if text in {"/done", "/готово"}:
            db = SessionLocal()
            try:
                current = get_admin_session(db, int(user_id)).state
            finally:
                db.close()
            if current == "product_photos": return await handle_product_wizard(api, int(user_id), "/done", [])
            if current == "post_photos": return await handle_post_wizard(api, int(user_id), "/done", [])

        db = SessionLocal()
        try:
            current = get_admin_session(db, int(user_id)).state
        finally:
            db.close()

        if current.startswith("product_"): return await handle_product_wizard(api, int(user_id), text_original, attachments)
        if current.startswith("post_"): return await handle_post_wizard(api, int(user_id), text_original, attachments)
        return await show_admin_menu(api, int(user_id))

    if text in {"мои брони", "/my", "мои брони 📦"}:
        await show_user_bookings(api, int(user_id))


async def process_callback(update: dict):
    callback = update.get("callback") or {}
    callback_id = callback.get("callback_id")
    user_id = (callback.get("user") or {}).get("user_id")
    payload = callback.get("payload") or ""

    if not callback_id or not user_id: return

    api = MaxAPI()
    parts = payload.split(":")
    action = parts[0]

    if action == "admin":
        if not is_admin(user_id): return await api.answer_callback(str(callback_id), notification="Нет доступа.")

        if len(parts) == 2 and parts[1] == "product_done":
            await api.answer_callback(str(callback_id), notification="Готовлю предварительный просмотр")
            db = SessionLocal()
            try:
                state = get_admin_session(db, int(user_id))
                if state.state != "product_photos": return await api.send_user_text(int(user_id), "Сейчас нет активного шага загрузки фотографий.")
                set_admin_state(db, int(user_id), "product_preview", dict(state.data or {}))
            finally:
                db.close()
            return await show_product_preview(api, int(user_id))

        if len(parts) == 2 and parts[1] == "product_publish":
            await api.answer_callback(str(callback_id), notification="Публикую товар...")
            return await publish_product_from_wizard(api, int(user_id))

        await api.answer_callback(str(callback_id), notification="Открываю меню")
        if len(parts) == 2 and parts[1] == "menu": return await show_admin_menu(api, int(user_id))
        if len(parts) == 2 and parts[1] == "add": return await start_add_product(api, int(user_id))
        if len(parts) == 2 and parts[1] == "post": return await start_post_wizard(api, int(user_id))
        if len(parts) == 2 and parts[1] == "post_publish": return await publish_admin_post(api, int(user_id))
        if len(parts) == 3 and parts[1] == "publish": return await publish_admin_product(api, int(user_id), int(parts[2]))
        if len(parts) == 2 and parts[1] == "products": return await show_admin_products(api, int(user_id))
        if len(parts) == 2 and parts[1] == "bookings": return await show_admin_bookings(api, int(user_id))
        if len(parts) == 2 and parts[1] == "stats": return await show_admin_stats(api, int(user_id))
        return

    if action == "my_bookings":
        await api.answer_callback(str(callback_id), notification="Открываю ваши брони.")
        return await show_user_bookings(api, int(user_id))

    db = SessionLocal()
    try:
        if action in {"book", "bookmore"} and len(parts) == 2:
            product_id = int(parts[1])
            product = db.get(Product, product_id)
            if not product or not product.published or product.available_qty < 1:
                return await api.answer_callback(str(callback_id), notification="К сожалению, товар уже закончился.")

            available = product.available_qty
            quantity_action = "qtymore" if action == "bookmore" else "qty"
            nums = list(range(1, min(available, 10) + 1))
            rows = [[{"type": "callback", "text": f"{n} шт.", "payload": f"{quantity_action}:{product_id}:{n}"} for n in nums[i:i + 5]] for i in range(0, len(nums), 5)]
            if available > 10: rows.append([{"type": "callback", "text": f"Все {available} шт.", "payload": f"{quantity_action}:{product_id}:{available}"}])
            rows.append([{"type": "callback", "text": "Отмена", "payload": "close"}])
            return await api.answer_callback(str(callback_id), message={"text": f"{product.title}\nСвободно: {available} шт.\n\nВыберите количество:", "attachments": [api.keyboard(rows)]})

        if action in {"qty", "qtymore"} and len(parts) == 3:
            product_id, qty = int(parts[1]), int(parts[2])
            product = db.get(Product, product_id)
            if not product or not product.published or qty < 1 or product.available_qty < qty:
                return await api.answer_callback(str(callback_id), notification="Такого количества уже нет.")

            confirm_action = "confirm_more" if action == "qtymore" else "confirm"
            buttons = [[{"type": "callback", "text": "Подтвердить бронь", "payload": f"{confirm_action}:{product_id}:{qty}"}], [{"type": "callback", "text": "Назад к товару", "payload": f"{'bookmore' if action == 'qtymore' else 'book'}:{product_id}"}]]
            return await api.answer_callback(str(callback_id), message={"text": f"Подтвердите бронь\n{product.title}\nКоличество: {qty} шт.\nСумма: {product.price_rub * qty} ₽\n\nБронь действует до 20:00 следующего календарного дня по Москве.", "attachments": [api.keyboard(buttons)]})

        if action == "confirm" and len(parts) == 3:
            product_id, qty = int(parts[1]), int(parts[2])
            existing = db.scalar(select(Booking).where(Booking.product_id == product_id, Booking.max_user_id == int(user_id), Booking.status == "active").order_by(Booking.created_at.desc()))
            if existing:
                existing_product = db.get(Product, existing.product_id)
                title = existing_product.title if existing_product else f"Товар №{product_id}"
                await api.answer_callback(str(callback_id), message={"text": f"У вас уже есть активная бронь №{existing.id} на товар «{title}».\n\nЧтобы оформить ещё одну бронь, используйте отдельную кнопку.", "attachments": [book_more_keyboard(api, product_id)]})
                return await notify_user(api, int(user_id), f"ℹ️ У вас уже есть активная бронь №{existing.id} на товар «{title}».\nЕсли нужно дополнительное количество, нажмите «Забронировать ещё» в сообщении с товаром.")

            booking, product = reserve(db, product_id, int(user_id), qty)
            db.commit()
            expiry_text = booking_expiry_text(booking)
            total = product.price_rub * qty
            await api.answer_callback(str(callback_id), message={"text": f"✅ Бронь №{booking.id} оформлена!\n{product.title}\nКоличество: {qty} шт.\nСумма: {total} ₽\nСрок: до {expiry_text} по Москве.\n\nОткройте бота по ссылке для управления:\n{create_booking_start_link(booking)}", "attachments": [book_more_keyboard(api, product_id)]})
            if settings.max_admin_user_id: await notify_user(api, int(settings.max_admin_user_id), f"🔔 Новая бронь №{booking.id}\nТовар: {product.title}\nКол-во: {qty} шт.\nСумма: {total} ₽")
            return

        if action == "confirm_more" and len(parts) == 3:
            product_id, qty = int(parts[1]), int(parts[2])
            booking, product = reserve(db, product_id, int(user_id), qty)
            db.commit()
            expiry_text = booking_expiry_text(booking)
            total = product.price_rub * qty
            await api.answer_callback(str(callback_id), message={"text": f"✅ Доп. бронь №{booking.id} оформлена!\n{product.title}\nКол-во: {qty} шт.\nСумма: {total} ₽\nСрок: до {expiry_text}\n\nСсылка для управления:\n{create_booking_start_link(booking)}", "attachments": [book_more_keyboard(api, product_id)]})
            if settings.max_admin_user_id: await notify_user(api, int(settings.max_admin_user_id), f"🔔 Доп. бронь №{booking.id}\nТовар: {product.title}\nКол-во: {qty} шт.")
            return

        if action == "cancel" and len(parts) == 2:
            booking, product = cancel(db, int(parts[1]), int(user_id))
            await api.answer_callback(str(callback_id), notification=f"Бронь №{booking.id} отменена.")
            await notify_user(api, int(user_id), f"Бронь №{booking.id} отменена. {product.title} снова доступен: {product.available_qty} шт.")
            if settings.max_admin_user_id: await notify_user(api, int(settings.max_admin_user_id), f"↩️ Отмена брони №{booking.id}\n{product.title} — {booking.quantity} шт.")
            return

        if action == "extend" and len(parts) == 2:
            booking = extend(db, int(parts[1]), int(user_id))
            await api.answer_callback(str(callback_id), notification="Бронь продлена.")
            await notify_user(api, int(user_id), f"Бронь №{booking.id} продлена.\nНовый срок: {booking_expiry_text(booking)} по Москве.")
            return

        if action == "close": return await api.answer_callback(str(callback_id), notification="Выбор количества закрыт.")
        await api.answer_callback(str(callback_id), notification="Кнопка устарела.")
    except ValueError as exc:
        await api.answer_callback(str(callback_id), notification=str(exc))
    except Exception:
        logger.exception("Ошибка обработки callback payload=%r", payload)
        try: await api.answer_callback(str(callback_id), notification="Не удалось обработать нажатие.")
        except Exception: logger.exception("Не удалось отправить callback-уведомление")
    finally:
        db.close()


# ---------------------------------------------------------
# ОСНОВНОЙ ЦИКЛ И ЗАПУСК
# ---------------------------------------------------------

async def process_max_update(update: dict):
    update_type = update.get("update_type")
    api = MaxAPI()
    if update_type == "bot_started":
        user_id = (update.get("user") or {}).get("user_id")
        payload = update.get("payload")
        logger.info("MAX BOT_STARTED: user_id=%s; payload=%r", user_id, payload)
        if user_id:
            if is_admin(user_id): await show_admin_menu(api, int(user_id))
            else: await process_booking_start(api, int(user_id), payload)
        return
    if update_type == "message_created": return await process_message_created(update)
    if update_type == "message_callback": return await process_callback(update)


async def max_polling_loop():
    api = MaxAPI()
    marker = None
    logger.info("MAX Long Polling запущен")
    while not polling_stop.is_set():
        try:
            result = await api.get_updates(limit=100, timeout=30, marker=marker)
            updates = result.get("updates") or []
            logger.info("MAX: получено обновлений: %s", len(updates))
            for update in updates:
                try: await process_max_update(update)
                except Exception: logger.exception("Не удалось обработать update типа %s", update.get("update_type"))
            if result.get("marker") is not None: marker = result["marker"]
            if not updates and result.get("marker") is None: await asyncio.sleep(1)
        except asyncio.CancelledError: raise
        except Exception:
            logger.exception("Ошибка MAX Long Polling; повтор через 5 секунд")
            try: await asyncio.wait_for(polling_stop.wait(), timeout=5)
            except asyncio.TimeoutError: pass
    logger.info("MAX Long Polling остановлен")


async def expire_job():
    db = SessionLocal()
    try: expire_bookings(db)
    except Exception: logger.exception("Ошибка автоматического завершения броней")
    finally: db.close()


async def republish_job():
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        products = db.scalars(select(Product).where(Product.published.is_(True), Product.available_qty > 0, Product.republished_at.is_(None), Product.first_published_at.is_not(None))).all()
        for product in products:
            first = product.first_published_at
            if first and first.tzinfo is None: first = first.replace(tzinfo=timezone.utc)
            if not first or now < first + timedelta(hours=3): continue
            if db.query(Booking).filter(Booking.product_id == product.id).count():
                product.republished_at = now
                continue
            if settings.max_test_chat_id:
                try:
                    images = db.scalars(select(ProductImage).where(ProductImage.product_id == product.id).order_by(ProductImage.sort_order)).all()
                    # URL из ImgBB, проверка Path.exists() не нужна
                    await MaxAPI().send_product(settings.max_test_chat_id, product, image_paths=[img.image_url for img in images] or None)
                    product.republished_at = now
                except Exception: logger.exception("Не удалось повторно опубликовать товар id=%s", product.id)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Ошибка задачи повторной публикации")
    finally: db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global polling_task
    Base.metadata.create_all(bind=engine)
    polling_stop.clear()
    scheduler.add_job(expire_job, "interval", minutes=1, id="expire", replace_existing=True, max_instances=1)
    scheduler.add_job(republish_job, "interval", minutes=1, id="republish", replace_existing=True, max_instances=1)
    scheduler.start()
    polling_task = asyncio.create_task(max_polling_loop(), name="max-long-polling")
    logger.info("Приложение запущено: %s", settings.app_name)
    try: yield
    finally:
        polling_stop.set()
        if polling_task:
            polling_task.cancel()
            try: await polling_task
            except asyncio.CancelledError: pass
        if scheduler.running: scheduler.shutdown(wait=False)
        logger.info("Приложение остановлено")


app = FastAPI(title=settings.app_name, version="0.7.0", lifespan=lifespan)
app.mount("/web", StaticFiles(directory="web"), name="web")

@app.get("/")
def home(): return FileResponse("web/index.html")

@app.get("/health")
def health(): return {"ok": True, "app": settings.app_name, "max_polling": polling_task is not None and not polling_task.done()}

@app.get("/api/catalog")
def catalog(db: Session = Depends(session)):
    products = db.scalars(select(Product).where(Product.published.is_(True), Product.available_qty > 0).order_by(Product.created_at.desc())).all()
    return [product_json(p) for p in products]

@app.post("/api/admin/products")
async def add_product(data: ProductIn, db: Session = Depends(session), x_admin_secret: str | None = Header(default=None)):
    require_admin(x_admin_secret)
    product = Product(title=data.title, description=data.description, price_rub=data.price_rub, total_qty=data.quantity, available_qty=data.quantity, image_url=data.image_url, compare_url=data.compare_url, published=False)
    db.add(product); db.commit(); db.refresh(product)
    return {"ok": True, "product": product_json(product), "message": "Товар создан."}

@app.post("/api/admin/products/{product_id}/publish")
async def publish_product(product_id: int, db: Session = Depends(session), x_admin_secret: str | None = Header(default=None)):
    require_admin(x_admin_secret)
    product = db.get(Product, product_id)
    if not product: raise HTTPException(404, "Товар не найден")
    if not settings.max_test_chat_id: raise HTTPException(400, "Укажи MAX_TEST_CHAT_ID в .env")
    images = db.scalars(select(ProductImage).where(ProductImage.product_id == product.id).order_by(ProductImage.sort_order)).all()
    try:
        # URL из ImgBB, проверка Path.exists() не нужна
        result = await MaxAPI().send_product(settings.max_test_chat_id, product, image_paths=[img.image_url for img in images] or None)
    except Exception as exc:
        logger.exception("Ошибка публикации товара id=%s", product_id)
        raise HTTPException(502, f"Не удалось опубликовать товар в MAX: {exc}")
    product.published = True
    if not product.first_published_at: product.first_published_at = datetime.now(timezone.utc)
    message = result.get("message") or {}
    product.max_message_id = str((message.get("body") or {}).get("mid") or result.get("message_id") or "")
    db.commit()
    return {"ok": True, "product": product_json(product), "max_result": result}

@app.post("/api/admin/posts")
async def create_post(data: PostIn, db: Session = Depends(session), x_admin_secret: str | None = Header(default=None)):
    require_admin(x_admin_secret)
    if not settings.max_test_chat_id: raise HTTPException(400, "Укажи MAX_TEST_CHAT_ID в .env")
    attachments = [{"type": "image", "payload": {"url": data.image_url}}] if data.image_url else None
    result = await MaxAPI().send_text(settings.max_test_chat_id, data.text, attachments=attachments)
    post = Post(text=data.text, image_url=data.image_url)
    db.add(post); db.commit(); db.refresh(post)
    return {"ok": True, "post_id": post.id, "max_result": result}