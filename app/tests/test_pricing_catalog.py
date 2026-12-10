from uuid import uuid4

import pytest

from app.core.billing import BillingService
from app.core.config import Settings
from app.core.database import DatabaseManager
from app.core.entitlements import EntitlementService


def test_public_pricing_keeps_prices_and_hides_unconfigured_checkout():
    settings = Settings(paddle_topup_v2_500_price_id="pri_new_400")
    pricing = EntitlementService(None, settings).public_pricing()

    assert pricing["pro_monthly_slide_credits"] == 2000
    assert [
        (pack["credits"], pack["price_minor"], pack["checkout_available"])
        for pack in pricing["topup_packs"]
    ] == [(500, 400, True), (1000, 700, False), (1500, 1000, False)]


@pytest.mark.parametrize(
    ("product", "price_id", "amount", "credits", "include_product"),
    [
        ("topup_500", "pri_old_700", 700, 500, True),
        ("topup_v2_500", "pri_new_400", 400, 500, True),
        ("topup_v2_1000", "pri_new_700", 700, 1000, False),
        ("topup_v2_1500", "pri_new_1000", 1000, 1500, True),
    ],
)
def test_completed_topup_grants_the_offer_at_checkout(
    tmp_path, product, price_id, amount, credits, include_product
):
    db = DatabaseManager(f"sqlite:///{(tmp_path / 'note.db').as_posix()}")
    db.init_schema()
    owner = str(uuid4())
    db.upsert_user(subject=owner, username="test", email=None, display_name=None)
    reference = db.new_payment_reference(prefix=f"np-{product.replace('_', '-')}")
    db.create_payment_checkout(
        reference_id=reference, owner=owner, provider="paddle",
        amount=amount, currency="USD", status="OPEN",
    )
    settings = Settings(
        paddle_topup_500_price_id="pri_old_700",
        paddle_topup_v2_500_price_id="pri_new_400",
        paddle_topup_v2_1000_price_id="pri_new_700",
        paddle_topup_v2_1500_price_id="pri_new_1000",
    )
    custom_data = {"notepreso_reference": reference}
    if include_product:
        custom_data["notepreso_product"] = product
    event = {
        "event_id": f"evt_{uuid4().hex}",
        "event_type": "transaction.completed",
        "data": {
            "id": f"txn_{uuid4().hex}",
            "status": "completed",
            "currency_code": "USD",
            "custom_data": custom_data,
            "items": [{
                "quantity": 1,
                "price": {
                    "id": price_id,
                    "unit_price": {"amount": str(amount), "currency_code": "USD"},
                },
            }],
        },
    }

    service = BillingService(db, settings)
    assert service.handle_paddle_webhook(event)["processed"]
    assert service.handle_paddle_webhook(event)["duplicate"]
    assert db.get_credit_wallet(owner)["topup_credits"] == credits
