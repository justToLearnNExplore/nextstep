from app.guardian import classify
from app.protocol import Gate, Screen

from .conftest import node


def test_search_tap_is_auto(blinkit_checkout):
    a = classify("click", {"x": 500, "y": 50, "intent": "Tap search"}, blinkit_checkout, "en-IN", True)
    assert a.gate == Gate.AUTO


def test_place_order_needs_confirmation_with_spoken_question(blinkit_checkout):
    a = classify("click", {"x": 500, "y": 935, "intent": "Place order: 1 L milk, ₹68, cash on delivery"},
                 blinkit_checkout, "en-IN", True)
    assert a.gate == Gate.CONFIRM
    assert "₹68" in a.ask and a.ask.endswith("Shall I go ahead?")


def test_hindi_confirmation_phrase(blinkit_checkout):
    a = classify("click", {"x": 500, "y": 935, "intent": "ऑर्डर"}, blinkit_checkout, "hi-IN", True)
    assert a.gate == Gate.CONFIRM and "आगे" in a.ask


def test_password_field_is_private():
    s = Screen(package="com.grofers.customerapp", width=1000, height=1000,
               nodes=[node(0, b=(0, 0, 1000, 200), edit=True, secure=True, focus=True)])
    assert classify("click", {"x": 500, "y": 100}, s, "en-IN", True).gate == Gate.PRIVATE
    assert classify("type", {"text": "hunter2"}, s, "en-IN", True).gate == Gate.PRIVATE


def test_otp_field_is_private_even_if_not_marked_secure():
    s = Screen(package="x", width=1000, height=1000,
               nodes=[node(0, "Enter OTP", b=(0, 0, 1000, 200), edit=True, focus=True)])
    assert classify("type", {"text": "123456"}, s, "en-IN", True).gate == Gate.PRIVATE


def test_payment_app_is_private():
    s = Screen(package="com.phonepe.app", width=1000, height=1000)
    assert classify("click", {"x": 1, "y": 1}, s, "en-IN", True).gate == Gate.PRIVATE
    assert classify("open_app", {"app_name": "PhonePe"}, Screen(width=1, height=1), "en-IN", True).gate == Gate.PRIVATE


def test_install_requires_confirmation():
    a = classify("open_play_store", {"package": "com.grofers.customerapp", "app_name": "Blinkit"},
                 Screen(width=1, height=1), "kn-IN", True)
    assert a.gate == Gate.CONFIRM and "Blinkit" in a.ask


def test_suspicious_link_in_whatsapp_is_blocked():
    s = Screen(package="com.whatsapp", width=1000, height=1000,
               nodes=[node(0, "Update KYC now sbi-kyc-update.in/verify", b=(0, 0, 1000, 200), click=True)])
    assert classify("click", {"x": 500, "y": 100}, s, "en-IN", True).gate == Gate.BLOCKED


def test_official_link_in_whatsapp_is_not_blocked():
    s = Screen(package="com.whatsapp", width=1000, height=1000,
               nodes=[node(0, "https://www.onlinesbi.sbi", b=(0, 0, 1000, 200), click=True)])
    assert classify("click", {"x": 500, "y": 100}, s, "en-IN", True).gate == Gate.AUTO


def test_model_safety_decision_can_only_raise(blinkit_checkout):
    a = classify("click", {"x": 500, "y": 50, "safety_decision": {"decision": "require_confirmation", "explanation": "checkout"}},
                 blinkit_checkout, "en-IN", True)
    assert a.gate == Gate.CONFIRM
    assert "safety_decision" not in a.args


def test_no_consent_blocks_everything(blinkit_checkout):
    assert classify("click", {"x": 500, "y": 50}, blinkit_checkout, "en-IN", False).gate == Gate.BLOCKED


def _uber(label, extra=()):
    from app.protocol import Screen, UiNode
    nodes = [UiNode(i=0, text=label, click=True, b=[100, 900, 900, 1000]), *[UiNode(i=k + 1, text=t, b=[0, 0, 10, 10]) for k, t in enumerate(extra)]]
    return Screen(package="com.ubercab", width=1000, height=2000, nodes=nodes)


def test_uber_cancel_taps_preapproved_by_plan_yes():
    from app.guardian import classify
    from app.protocol import Gate
    a = classify("click", {"x": 500, "y": 475, "intent": "Tapping Cancel ride"}, _uber("Cancel ride"), "en-IN", True, "uber_cancel_ride")
    assert a.gate == Gate.AUTO
    # Same tap in any other task still asks.
    b = classify("click", {"x": 500, "y": 475, "intent": "Tapping Cancel ride"}, _uber("Cancel ride"), "en-IN", True, "uber_book_ride")
    assert b.gate == Gate.CONFIRM
    # A cancellation fee always gets a question.
    c = classify("click", {"x": 500, "y": 475, "intent": "Tapping Cancel ride"}, _uber("Cancel ride", ["Cancellation fee ₹25"]), "en-IN", True, "uber_cancel_ride")
    assert c.gate == Gate.CONFIRM


def test_grab_book_button_asks_first():
    """Grab's final ride button is just "Book" (or "Book GrabCar"): it must ask, like Uber's Request."""
    from app.guardian import IRREVERSIBLE

    for label in ("Book", "Book GrabCar", "Book JustGrab", "Place Order"):
        assert IRREVERSIBLE.search(label), label
    for label in ("Booking history", "Facebook", "Transport", "Mart", "Where to?"):
        assert not IRREVERSIBLE.search(label), label
