
import asyncio
import logging
import mimetypes
import ssl
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

from app.config import settings


logger = logging.getLogger("cenopad.max_api")

BASE = "https://platform-api2.max.ru"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CERTIFICATES_DIR = PROJECT_ROOT / "certificates"


def create_ssl_context():
    context = ssl.create_default_context()

    for certificate in (
        CERTIFICATES_DIR / "root.cer",
        CERTIFICATES_DIR / "subca.crt",
    ):
        if certificate.exists():
            try:
                context.load_verify_locations(cafile=str(certificate))
                logger.info("Загружен сертификат: %s", certificate.name)
            except ssl.SSLError:
                logger.exception(
                    "Не удалось загрузить сертификат %s",
                    certificate,
                )

    return context


SSL_CONTEXT = create_ssl_context()


class MaxAPI:

    def __init__(self):
        if not settings.max_bot_token:
            raise RuntimeError("Не задан MAX_BOT_TOKEN в файле .env")

        self.token = settings.max_bot_token

    async def request(
        self,
        method: str,
        endpoint: str,
        *,
        params=None,
        json=None,
        data=None,
        files=None,
        headers=None,
        timeout=100,
        absolute_url=False,
    ):
        url = endpoint if absolute_url else f"{BASE}{endpoint}"

        request_headers = {
            "Authorization": self.token,
        }

        if headers:
            request_headers.update(headers)

        async with httpx.AsyncClient(
            timeout=timeout,
            verify=SSL_CONTEXT,
            follow_redirects=True,
        ) as client:
            response = await client.request(
                method=method,
                url=url,
                params=params,
                json=json,
                data=data,
                files=files,
                headers=request_headers,
            )

        if response.status_code >= 400:
            logger.error(
                "MAX API error: %s %s; status=%s; body=%s",
                method,
                url,
                response.status_code,
                response.text[:2000],
            )
            response.raise_for_status()

        if not response.content:
            return {}

        try:
            return response.json()
        except ValueError:
            return {"text": response.text}

    async def download_image(
        self,
        image_url: str,
        destination: Path,
    ):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)

        async with httpx.AsyncClient(
            timeout=60,
            verify=SSL_CONTEXT,
            follow_redirects=True,
        ) as client:
            response = await client.get(image_url)
            response.raise_for_status()

        if not response.content:
            raise RuntimeError("Получен пустой файл изображения")

        destination.write_bytes(response.content)

        logger.info(
            "Фотография сохранена: %s (%s байт)",
            destination,
            len(response.content),
        )

        return destination

    @staticmethod
    def extract_image_token(upload_result):
        """
        Извлекает токен изображения из разных вариантов ответа MAX.
        """

        if not isinstance(upload_result, dict):
            return None

        # Обычный ответ: {"token": "..."}
        token = upload_result.get("token")
        if token:
            return str(token)

        # Иногда MAX возвращает:
        # {"photos": {"photoId": {"token": "..."}}}
        photos = upload_result.get("photos")

        if isinstance(photos, dict):
            for photo in photos.values():
                if isinstance(photo, dict):
                    token = photo.get("token")
                    if token:
                        return str(token)

        # Дополнительная проверка вложенных структур.
        for value in upload_result.values():
            if isinstance(value, dict):
                token = MaxAPI.extract_image_token(value)
                if token:
                    return token

        return None

    async def upload_image(self, image_path: Path) -> str:
        image_path = Path(image_path)

        if not image_path.exists():
            raise FileNotFoundError(
                f"Фотография не найдена: {image_path}"
            )

        if not image_path.is_file():
            raise RuntimeError(
                f"Указанный путь не является файлом: {image_path}"
            )

        file_size = image_path.stat().st_size

        if file_size == 0:
            raise RuntimeError(
                f"Фотография пустая: {image_path}"
            )

        if file_size > 50 * 1024 * 1024:
            raise RuntimeError(
                f"Фотография больше 50 МБ: {image_path.name}"
            )

        logger.info(
            "Начинаю загрузку фотографии: %s; размер=%s байт",
            image_path.name,
            file_size,
        )

        # Шаг 1. Получаем адрес загрузки MAX.
        upload_info = await self.request(
            "POST",
            "/uploads",
            params={"type": "image"},
        )

        upload_url = upload_info.get("url")

        if not upload_url:
            raise RuntimeError(
                f"MAX не вернул адрес загрузки: {upload_info}"
            )

        # Шаг 2. Загружаем файл на полученный адрес.
        mime_type, _ = mimetypes.guess_type(str(image_path))

        if not mime_type:
            mime_type = "image/jpeg"

        try:
            with image_path.open("rb") as file:
                async with httpx.AsyncClient(
                    timeout=120,
                    verify=SSL_CONTEXT,
                    follow_redirects=True,
                ) as client:
                    response = await client.post(
                        upload_url,
                        files={
                            "data": (
                                image_path.name,
                                file,
                                mime_type,
                            )
                        },
                    )

            if response.status_code >= 400:
                logger.error(
                    "Ошибка загрузки фотографии в MAX: "
                    "status=%s; body=%s",
                    response.status_code,
                    response.text[:2000],
                )

                response.raise_for_status()

            upload_result = response.json()

        except Exception:
            logger.exception(
                "Ошибка загрузки фотографии: %s",
                image_path.name,
            )
            raise

        # Шаг 3. Извлекаем токен.
        token = self.extract_image_token(upload_result)

        if not token:
            # В некоторых ответах токен может присутствовать
            # в параметрах URL загрузки.
            query = parse_qs(urlparse(upload_url).query)
            url_tokens = query.get("token")

            if url_tokens:
                token = url_tokens[0]

        if not token:
            logger.error(
                "MAX не вернул токен фотографии. "
                "Ответ загрузки: %r",
                upload_result,
            )

            raise RuntimeError(
                "Не удалось получить токен фотографии MAX. "
                f"Ответ: {upload_result}"
            )

        logger.info(
            "Фотография успешно загружена: %s",
            image_path.name,
        )

        return token

    @staticmethod
    def keyboard(buttons: list):
        return {
            "type": "inline_keyboard",
            "payload": {
                "buttons": buttons,
            },
        }

    @staticmethod
    def booking_keyboard(product_id: int):
        return MaxAPI.keyboard([[
            {
                "type": "callback",
                "text": "Забронировать",
                "payload": f"book:{product_id}",
            }
        ]])

    @staticmethod
    def book_more_keyboard(product_id: int):
        return MaxAPI.keyboard([[
            {
                "type": "callback",
                "text": "➕ Забронировать ещё",
                "payload": f"bookmore:{product_id}",
            }
        ]])

    async def send_text(
        self,
        chat_id,
        text: str,
        attachments=None,
    ):
        payload = {
            "text": str(text),
        }

        if attachments:
            payload["attachments"] = attachments

        return await self.request(
            "POST",
            "/messages",
            params={"chat_id": str(chat_id)},
            json=payload,
        )

    async def send_user_text(
        self,
        user_id: int,
        text: str,
        attachments=None,
    ):
        payload = {
            "text": str(text),
        }

        if attachments:
            payload["attachments"] = attachments

        return await self.request(
            "POST",
            "/messages",
            params={"user_id": str(user_id)},
            json=payload,
        )

    async def send_product(
        self,
        chat_id,
        product,
        image_paths=None,
    ):
        price = Decimal(str(product.price_rub))

        text = (
            f"🔥 {product.title}\n\n"
            f"{product.description or ''}\n\n"
            f"💰 Цена: {price:.2f} ₽\n"
            f"📦 В наличии: {product.available_qty} шт."
        )

        if product.compare_url:
            text += (
                f"\n\n🔗 Сравнить цену: "
                f"{product.compare_url}"
            )

        attachments = []

        # Загружаем фотографии товара.
        paths = list(image_paths or [])[:11]

        logger.info(
            "Публикация товара: id=%s; фотографий для загрузки=%s",
            product.id,
            len(paths),
        )

        for image_path in paths:
            token = await self.upload_image(Path(image_path))

            attachments.append({
                "type": "image",
                "payload": {
                    "token": token,
                },
            })

        # Добавляем кнопку бронирования.
        attachments.append(
            self.booking_keyboard(product.id)
        )

        # MAX может не успеть обработать изображение.
        # При attachment.not.ready повторяем отправку.
        for attempt in range(3):
            try:
                result = await self.send_text(
                    chat_id,
                    text,
                    attachments,
                )

                logger.info(
                    "Товар опубликован: product_id=%s; "
                    "фотографий=%s",
                    product.id,
                    len(paths),
                )

                return result

            except httpx.HTTPStatusError as exc:
                response_text = ""

                if exc.response is not None:
                    response_text = exc.response.text.lower()

                is_not_ready = (
                    "attachment.not.ready" in response_text
                    or "file.not.processed" in response_text
                )

                if not is_not_ready or attempt == 2:
                    logger.exception(
                        "Не удалось отправить товар id=%s",
                        product.id,
                    )
                    raise

                delay = 30 * (2 ** attempt)

                logger.warning(
                    "MAX ещё обрабатывает фотографии товара %s. "
                    "Повтор через %s секунд.",
                    product.id,
                    delay,
                )

                await asyncio.sleep(delay)

        raise RuntimeError(
            f"Не удалось опубликовать товар №{product.id}"
        )

    async def answer_callback(
        self,
        callback_id: str,
        notification: str | None = None,
        message: dict | None = None,
    ):
        if callback_id is None or not str(callback_id).strip():
            raise ValueError(
                "Не получен callback_id от MAX"
            )

        payload = {}

        if notification is not None:
            payload["notification"] = notification

        if message is not None:
            payload["message"] = message

        return await self.request(
            "POST",
            "/answers",
            params={
                "callback_id": str(callback_id),
            },
            json=payload,
        )

    async def get_updates(
        self,
        limit=100,
        timeout=30,
        marker=None,
    ):
        params = {
            "limit": limit,
            "timeout": timeout,
        }

        if marker is not None:
            params["marker"] = marker

        return await self.request(
            "GET",
            "/updates",
            params=params,
            timeout=timeout + 15,
        )

    async def subscribe_webhook(
        self,
        url: str,
        secret: str | None = None,
    ):
        payload = {
            "url": url,
            "update_types": [
                "message_created",
                "message_callback",
                "bot_started",
            ],
        }

        if secret:
            payload["secret"] = secret

        return await self.request(
            "POST",
            "/subscriptions",
            json=payload,
        )
