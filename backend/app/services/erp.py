"""ERP: inventory and order status.
HubSpot models contacts and deals but has no notion of stock levels or
fulfilment state, so the ERP half runs here against Postgres. The point of the
seam is that the agent's tools call these functions and never touch SQL — when
a real ERP (Odoo, NetSuite) replaces this, the tool layer is untouched.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit

from sqlalchemy import text

from app.db import execute_returning, fetch_all, fetch_one, transaction
from app.errors import NotFoundError, UserFacingError, ValidationError
from app.observability.logging import get_logger

log = get_logger(__name__)
@dataclass(frozen=True)
class StockItem:
    sku: str
    name: str
    price_cents: int
    stock_qty: int
    @property
    def in_stock(self) -> bool:
        return self.stock_qty > 0
    @property
    def price_display(self) -> str:
        return f"${self.price_cents / 100:,.2f}"
@dataclass(frozen=True)
class Order:
    order_ref: str
    status: str
    total_cents: int
    tracking_ref: str | None
    eta: date | None
    payment_status: str = "unpaid"
    invoice_url: str | None = None
async def find_product(query: str, *, company_id: str = "default") -> StockItem:
    """Look a product up by SKU or by name.
    Callers say "the desk lamp", not "SKU-1001", so name matching is a
    case-insensitive substring. Raises ``NotFoundError`` when nothing matches,
    which the tool layer turns into the agent saying so out loud.
    """
    row = await fetch_one(
        """
        SELECT sku, name, price_cents, stock_qty
        FROM products
        WHERE company_id=:company_id
          AND (upper(sku) = upper(:query) OR name ILIKE :pattern)
        ORDER BY (upper(sku) = upper(:query)) DESC, name
        LIMIT 1
        """,
        query=query,
        pattern=f"%{query}%",
        company_id=company_id,
    )
    if row is None:
        log.info("product_not_found", query=query)
        raise NotFoundError(
            f"no product matching {query!r}",
            caller_message="I couldn't find that product in our catalogue.",
            query=query,
        )
    item = StockItem(**row)
    log.info("product_found", sku=item.sku, stock_qty=item.stock_qty)
    return item
async def list_catalogue(*, company_id: str = "default") -> list[StockItem]:
    """Everything we sell, in stock first.
    Callers open with "what do you sell?" far more often than with a product
    name, and there was no tool for that — check_stock needs something to look
    up. Without this the question had no answer anywhere, which is how two
    agents ended up passing it back and forth.
    """
    rows = await fetch_all(
        """
        SELECT sku, name, price_cents, stock_qty
        FROM products
        WHERE company_id=:company_id
        ORDER BY (stock_qty > 0) DESC, name
        """,
        company_id=company_id,
    )
    log.info("catalogue_listed", count=len(rows))
    return [StockItem(**row) for row in rows]
async def save_product(
    *, company_id: str, sku: str, name: str, price_cents: int, stock_qty: int
) -> StockItem:
    sku = sku.strip().upper()
    name = name.strip()
    if not sku or not name:
        raise ValidationError("SKU and product name are required")
    if price_cents < 0 or stock_qty < 0:
        raise ValidationError("Price and stock cannot be negative")
    rows = await execute_returning(
        """INSERT INTO products (company_id, sku, name, price_cents, stock_qty)
           VALUES (:company_id, :sku, :name, :price_cents, :stock_qty)
           ON CONFLICT (company_id, sku) DO UPDATE SET
             name=EXCLUDED.name,
             price_cents=EXCLUDED.price_cents,
             stock_qty=EXCLUDED.stock_qty
           RETURNING sku, name, price_cents, stock_qty""",
        company_id=company_id,
        sku=sku,
        name=name,
        price_cents=price_cents,
        stock_qty=stock_qty,
    )
    return StockItem(**rows[0])
async def delete_product(*, company_id: str, sku: str) -> bool:
    rows = await execute_returning(
        """DELETE FROM products AS product
           WHERE company_id=:company_id AND sku=:sku
             AND NOT EXISTS (
                 SELECT 1 FROM order_items AS item
                 WHERE item.company_id=product.company_id AND item.sku=product.sku
             )
           RETURNING sku""",
        company_id=company_id,
        sku=sku.strip().upper(),
    )
    return bool(rows)
async def relink_orders(
    *, old_phone: str, new_phone: str, company_id: str = "default"
) -> int:
    """Move a customer's orders to their new number. Returns how many moved.
    The phone number is the join key between the CRM and this ERP: the caller
    is identified in HubSpot by number, and their orders are found here by the
    same number. Changing it in one place only leaves the caller greeted by
    name and told they have no orders, which looks like the lookup is broken.
    """
    rows = await execute_returning(
        """
        UPDATE orders SET contact_phone = :new_phone
        WHERE company_id=:company_id AND contact_phone = :old_phone
        RETURNING order_ref
        """,
        old_phone=old_phone,
        new_phone=new_phone,
        company_id=company_id,
    )
    log.info("orders_relinked", moved=len(rows), old=old_phone, new=new_phone)
    return len(rows)
async def place_order(
    *,
    sku: str,
    quantity: int,
    contact_phone: str | None,
    contact_email: str | None = None,
    hubspot_deal_id: str | None = None,
    eta_days: int = 5,
    company_id: str = "default",
) -> Order:
    """Take stock out of inventory and create the order that consumed it.
    This is the step that was missing between the two systems. A deal is an
    opportunity in the CRM — someone *might* buy. An order is a commitment in
    the ERP, and until something wrote one, a deal could never become an order
    and every order in the database was seeded history with no origin.
    Stock and order are written in one transaction: reserving stock against an
    order that does not exist, or an order for goods never taken out of
    inventory, are both worse than the call failing. Concurrency is settled by
    the database the same way double-booking is — the decrement carries its own
    ``stock_qty >= quantity`` guard, so two callers racing for the last item
    means one UPDATE matches no row rather than both reading "in stock" first.
    """
    if quantity < 1:
        raise ValidationError(
            f"quantity {quantity} is not orderable",
            caller_message="I can only order one or more of something.",
            quantity=quantity,
        )
    async with transaction() as session:
        product = (
            await session.execute(
                text(
                    "SELECT sku, name, price_cents, stock_qty FROM products "
                    "WHERE company_id=:company_id AND upper(sku) = upper(:sku)"
                ),
                {"sku": sku, "company_id": company_id},
            )
        ).mappings().first()
        if product is None:
            raise NotFoundError(
                f"no product {sku!r}",
                caller_message="I couldn't find that product to order.",
                sku=sku,
            )
        taken = (
            await session.execute(
                text(
                    "UPDATE products SET stock_qty = stock_qty - :quantity "
                    "WHERE company_id=:company_id AND sku = :sku AND stock_qty >= :quantity "
                    "RETURNING stock_qty"
                ),
                {"sku": product["sku"], "quantity": quantity, "company_id": company_id},
            )
        ).mappings().first()
        if taken is None:
            raise UserFacingError(
                f"only {product['stock_qty']} of {product['sku']} in stock",
                caller_message=(
                    f"I can only order {product['stock_qty']} of those right now."
                    if product["stock_qty"]
                    else "That one's out of stock at the moment."
                ),
                sku=product["sku"],
                requested=quantity,
                available=product["stock_qty"],
            )
        order_ref = "ORD-{}".format(
            (await session.execute(text("SELECT nextval('order_ref_seq')"))).scalar_one()
        )
        total_cents = product["price_cents"] * quantity
        row = (
            await session.execute(
                text(
                    """
                    INSERT INTO orders (
                        order_ref, company_id, contact_email, contact_phone, status,
                        total_cents, eta, hubspot_deal_id
                    )
                    VALUES (
                        :order_ref, :company_id, :contact_email, :contact_phone, 'processing',
                        :total_cents, CURRENT_DATE + CAST(:eta_days AS integer),
                        :hubspot_deal_id
                    )
                    RETURNING order_ref, status, total_cents, tracking_ref, eta,
                              payment_status, invoice_url
                    """
                ),
                {
                    "order_ref": order_ref,
                    "company_id": company_id,
                    "contact_email": contact_email,
                    "contact_phone": contact_phone,
                    "total_cents": total_cents,
                    "eta_days": eta_days,
                    "hubspot_deal_id": hubspot_deal_id,
                },
            )
        ).mappings().one()
        await session.execute(
            text(
                "INSERT INTO order_items (company_id, order_ref, sku, qty) "
                "VALUES (:company_id, :order_ref, :sku, :qty)"
            ),
            {
                "company_id": company_id,
                "order_ref": order_ref,
                "sku": product["sku"],
                "qty": quantity,
            },
        )
    order = Order(**row)
    log.info(
        "order_placed",
        order_ref=order.order_ref,
        sku=product["sku"],
        quantity=quantity,
        total_cents=order.total_cents,
        deal_id=hubspot_deal_id,
        stock_left=taken["stock_qty"],
        company_id=company_id,
    )
    return order
async def find_order_by_deal(
    hubspot_deal_id: str, *, company_id: str = "default"
) -> Order | None:
    """The order a deal turned into, if it turned into one.
    The reverse of the link ``place_order`` writes, so a deal in the CRM can be
    traced to its fulfilment without going through the contact.
    """
    row = await fetch_one(
        """
        SELECT order_ref, status, total_cents, tracking_ref, eta,
               payment_status, invoice_url
        FROM orders WHERE company_id=:company_id AND hubspot_deal_id = :deal_id
        """,
        deal_id=hubspot_deal_id,
        company_id=company_id,
    )
    return Order(**row) if row else None
async def get_order(order_ref: str, *, company_id: str = "default") -> Order:
    row = await fetch_one(
        """
        SELECT order_ref, status, total_cents, tracking_ref, eta,
               payment_status, invoice_url
        FROM orders
        WHERE company_id=:company_id AND upper(order_ref) = upper(:order_ref)
        """,
        order_ref=order_ref,
        company_id=company_id,
    )
    if row is None:
        log.info("order_not_found", order_ref=order_ref)
        raise NotFoundError(
            f"no order {order_ref!r}",
            caller_message="I couldn't find an order with that reference.",
            order_ref=order_ref,
        )
    order = Order(**row)
    log.info("order_found", order_ref=order.order_ref, status=order.status)
    return order
async def update_order_status(
    *, company_id: str, order_ref: str, status: str
) -> Order:
    """Update the order's fulfilment status after an operator confirms it."""
    allowed_statuses = {"processing", "shipped", "delivered", "cancelled"}
    normalized_status = status.strip().lower()
    if normalized_status not in allowed_statuses:
        raise ValidationError("Unsupported order status")
    rows = await execute_returning(
        """UPDATE orders SET status=:status
           WHERE company_id=:company_id AND upper(order_ref)=upper(:order_ref)
           RETURNING order_ref, status, total_cents, tracking_ref, eta,
                     payment_status, invoice_url""",
        company_id=company_id,
        order_ref=order_ref.strip(),
        status=normalized_status,
    )
    if not rows:
        raise NotFoundError(
            f"no order {order_ref!r}",
            caller_message="I couldn't find an order with that reference.",
            order_ref=order_ref,
        )
    order = Order(**rows[0])
    log.info(
        "order_status_updated",
        order_ref=order.order_ref,
        status=order.status,
        company_id=company_id,
    )
    return order
async def find_orders_for_phone(phone: str, *, company_id: str = "default") -> list[Order]:
    """Recent orders for a caller, newest first.
    Lets the agent answer "where's my order?" without the caller reciting a
    reference number — the common case on an inbound support line.
    """
    rows = await fetch_all(
        """
        SELECT order_ref, status, total_cents, tracking_ref, eta,
               payment_status, invoice_url
        FROM orders
        WHERE company_id=:company_id AND contact_phone = :phone
        ORDER BY placed_at DESC
        LIMIT 5
        """,
        phone=phone,
        company_id=company_id,
    )
    log.info("orders_for_phone", phone=phone, count=len(rows))
    return [Order(**row) for row in rows]
async def list_orders(*, company_id: str, limit: int = 100) -> list[Order]:
    rows = await fetch_all(
        """SELECT order_ref, status, total_cents, tracking_ref, eta,
                  payment_status, invoice_url
           FROM orders WHERE company_id=:company_id
           ORDER BY placed_at DESC LIMIT :limit""",
        company_id=company_id,
        limit=limit,
    )
    return [Order(**row) for row in rows]
async def update_order_payment(
    *,
    company_id: str,
    order_ref: str,
    payment_status: str,
    invoice_url: str | None,
) -> Order:
    """Record a payment state and optional externally hosted invoice URL.
    This tracks an operator-confirmed state; it does not charge a customer or
    verify payment with a payment provider.
    """
    allowed_statuses = {"unpaid", "pending", "paid", "refunded"}
    normalized_status = payment_status.strip().lower()
    if normalized_status not in allowed_statuses:
        raise ValidationError("Unsupported payment status")
    normalized_url = (invoice_url or "").strip() or None
    if normalized_url:
        try:
            parsed = urlsplit(normalized_url)
            hostname = parsed.hostname
        except ValueError as exc:
            raise ValidationError(
                "Invoice URL must be a valid HTTP or HTTPS URL"
            ) from exc
        if (
            len(normalized_url) > 2048
            or parsed.scheme.lower() not in {"http", "https"}
            or not hostname
            or any(character.isspace() for character in normalized_url)
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValidationError("Invoice URL must be a valid HTTP or HTTPS URL")
    rows = await execute_returning(
        """UPDATE orders
           SET payment_status=:payment_status, invoice_url=:invoice_url
           WHERE company_id=:company_id AND upper(order_ref)=upper(:order_ref)
           RETURNING order_ref, status, total_cents, tracking_ref, eta,
                     payment_status, invoice_url""",
        company_id=company_id,
        order_ref=order_ref.strip(),
        payment_status=normalized_status,
        invoice_url=normalized_url,
    )
    if not rows:
        raise NotFoundError(
            f"no order {order_ref!r}",
            caller_message="I couldn't find an order with that reference.",
            order_ref=order_ref,
        )
    return Order(**rows[0])
