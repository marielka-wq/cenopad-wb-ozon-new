
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Product, Booking
from app.config import settings


def booking_deadline():
    """
    Бронь доступна круглосуточно.
    Срок действия — до 20:00 следующего календарного дня по Москве.
    """
    tz = ZoneInfo(settings.timezone)
    now = datetime.now(tz)

    next_day = now.date() + timedelta(days=1)

    deadline = datetime.combine(
        next_day,
        time(20, 0),
        tzinfo=tz,
    )

    return deadline.astimezone(timezone.utc)


def reserve(db: Session, product_id: int, user_id: int, qty: int):
    product = db.scalar(
        select(Product)
        .where(Product.id == product_id)
        .with_for_update()
    )

    if not product or not product.published:
        raise ValueError("Товар не найден.")

    if qty < 1 or product.available_qty < qty:
        raise ValueError("Недостаточно свободного количества.")

    deadline = booking_deadline()

    product.available_qty -= qty

    booking = Booking(
        product_id=product.id,
        max_user_id=user_id,
        quantity=qty,
        expires_at=deadline,
    )

    db.add(booking)
    db.commit()
    db.refresh(booking)

    return booking, product


def cancel(db: Session, booking_id: int, user_id: int):
    booking = db.scalar(
        select(Booking)
        .where(Booking.id == booking_id)
        .with_for_update()
    )

    if (
        not booking
        or booking.max_user_id != user_id
        or booking.status != "active"
    ):
        raise ValueError("Активная бронь не найдена.")

    product = db.scalar(
        select(Product)
        .where(Product.id == booking.product_id)
        .with_for_update()
    )

    booking.status = "cancelled"
    product.available_qty += booking.quantity

    db.commit()

    return booking, product


def extend(db: Session, booking_id: int, user_id: int):
    booking = db.scalar(
        select(Booking)
        .where(Booking.id == booking_id)
        .with_for_update()
    )

    if (
        not booking
        or booking.max_user_id != user_id
        or booking.status != "active"
    ):
        raise ValueError("Активная бронь не найдена.")

    if booking.extended_once:
        raise ValueError("Эту бронь уже продлевали.")

    tz = ZoneInfo(settings.timezone)

    expiry = booking.expires_at

    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)

    local_expiry = expiry.astimezone(tz)

    next_day = local_expiry.date() + timedelta(days=1)

    booking.expires_at = datetime.combine(
        next_day,
        time(20, 0),
        tzinfo=tz,
    ).astimezone(timezone.utc)

    booking.extended_once = True

    db.commit()

    return booking


def expire_bookings(db: Session):
    now = datetime.now(timezone.utc)

    rows = db.scalars(
        select(Booking).where(Booking.status == "active")
    ).all()

    changed = 0

    for booking in rows:
        expiry = booking.expires_at

        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)

        if expiry <= now:
            product = db.scalar(
                select(Product)
                .where(Product.id == booking.product_id)
                .with_for_update()
            )

            booking.status = "expired"

            if product:
                product.available_qty += booking.quantity

            changed += 1

    db.commit()

    return changed
