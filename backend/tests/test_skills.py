"""Learned skills: first run uses the AI, repeat runs replay the recipe with zero AI calls."""

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.protocol import Gate, GatedAction, StepResponse, TaskPlan
from app.rules import interruption_action
from app.skills import context_of, find_by_label
from app.store import MemoryStore
from app.protocol import Screen, UiNode

SENIOR = {"X-Device-Id": "kamala-phone-01"}
PKG = "com.grofers.customerapp"


def node(i, label, box, **kw):
    return {"i": i, "text": label, "b": list(box), **kw}


def screens(item: str, other: str):
    """Blinkit-like screens: home → search box focused → results with two ADD buttons → cart."""
    home = {"package": PKG, "width": 1000, "height": 2000, "screenshot_tried": True, "nodes": [
        node(0, "Search for atta, dal and more", (50, 100, 950, 200), click=True),
        node(1, "Delivery in 10 minutes", (50, 220, 950, 300)),
    ]}
    search = {"package": PKG, "width": 1000, "height": 2000, "screenshot_tried": True, "nodes": [
        node(0, "", (50, 100, 950, 200), edit=True, focus=True),
        node(1, "Recent searches", (50, 220, 950, 300)),
    ]}
    results = {"package": PKG, "width": 1000, "height": 2000, "screenshot_tried": True, "nodes": [
        node(0, f"Amul {other}", (50, 300, 600, 380)), node(1, "ADD", (700, 300, 950, 380), click=True),
        node(2, f"Amul Taaza {item} 1 L", (50, 600, 600, 680)), node(3, "ADD", (700, 600, 950, 680), click=True),
    ]}
    cart = {"package": PKG, "width": 1000, "height": 2000, "screenshot_tried": True, "nodes": [
        node(0, "Cash on Delivery", (50, 1500, 950, 1580), click=True),
        node(1, "Place Order ₹68", (50, 1800, 950, 1950), click=True),
    ]}
    return [home, search, results, cart]


class FakeGemini:
    """Plays the AI's part for the first run: picks the right element on each screen."""

    def __init__(self):
        self.calls = 0

    async def __call__(self, task, screen, hint=None):
        self.calls += 1
        task.ai_calls += 1
        if task.history and "Place order" in task.history[-1]:
            task.status = "done"
            return StepResponse(done=True, message="Order placed", source="ai")
        labels = {n.label(): n for n in screen.nodes}
        if any(n.edit and n.focus for n in screen.nodes):
            act = GatedAction(call_id=f"ai{self.calls}", name="type", args={"text": task.plan.param_map["item"], "press_enter": True},
                              intent="Type item", gate=Gate.AUTO)
        elif "Search for atta, dal and more" in labels:
            x, y = screen.norm_box(labels["Search for atta, dal and more"])
            act = GatedAction(call_id=f"ai{self.calls}", name="click", args={"x": x, "y": y}, intent="Tap search", gate=Gate.AUTO)
        elif "Place Order ₹68" in labels:
            x, y = screen.norm_box(labels["Place Order ₹68"])
            act = GatedAction(call_id=f"ai{self.calls}", name="click", args={"x": x, "y": y}, intent="Place order ₹68", gate=Gate.CONFIRM)
        else:  # results: the ADD next to the wanted item
            want = next(n for n in screen.nodes if task.plan.param_map["item"].lower() in n.label().lower())
            add = min((n for n in screen.nodes if n.label() == "ADD"), key=lambda n: abs(n.b[1] - want.b[1]))
            x, y = screen.norm_box(add)
            act = GatedAction(call_id=f"ai{self.calls}", name="click", args={"x": x, "y": y}, intent="Add to cart", gate=Gate.AUTO)
        return StepResponse(actions=[act], source="ai")


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(main, "store", MemoryStore())


def run_task(client, monkeypatch, item, other, ai):
    async def plan(goal, lang, screen, installed=None, country=""):
        return TaskPlan(summary=f"Order {item}?", steps=[], operator_goal=goal, skill_key="blinkit_order_item", params={"item": item})

    monkeypatch.setattr(main, "plan_task", plan)
    monkeypatch.setattr(main.agent_loop, "next_actions", ai)
    start = client.post("/v1/tasks", json={"goal": f"order {item}", "screen": screens(item, other)[0]}, headers=SENIOR).json()
    tid = start["task_id"]
    client.post(f"/v1/tasks/{tid}/consent", json={"approved": True}, headers=SENIOR)
    gates, results = [], []
    for scr in screens(item, other) + [screens(item, other)[3]]:
        res = client.post(f"/v1/tasks/{tid}/step", json={"screen": scr, "results": results}, headers=SENIOR).json()
        if res["done"]:
            break
        a = res["actions"][0]
        gates.append((res["source"], a["name"], a["gate"], a["args"]))
        ok = {"ok": True, "safety_acknowledgement": True} if a["gate"] == "confirm" else {"ok": True}
        results = [{"call_id": a["call_id"], "name": a["name"], "result": ok}]
    # The final step reports the confirmed order; the AI (or recipe end) completes the task.
    task = main.store.get(tid)
    return start, gates, task


def test_first_run_learns_then_repeat_runs_with_one_check_call(monkeypatch):
    client = TestClient(main.app)
    ai = FakeGemini()

    # First time: the AI works it out; on success the trace becomes a skill.
    start, gates, task = run_task(client, monkeypatch, "milk", "Butter", ai)
    assert not start["uses_saved_routine"]
    assert ai.calls == 5  # 4 actions + "task complete"
    assert task.status == "done"
    skill = main.store.get_skill("dev-kamala-phone-01__blinkit_order_item")
    assert [s.name for s in skill.steps] == ["click", "type", "click", "click"]
    assert skill.steps[1].text == "{item}"  # parameterised: works for any item
    assert skill.steps[2].label == "ADD" and "{item}" in skill.steps[2].context

    # Recipes never keep prices: the saved Place Order step has no "₹68" in it.
    assert all("₹" not in s.intent for s in skill.steps)

    # Repeat with a different item: replayed from the recipe. The AI is asked only for the Place
    # Order step (so the question quotes today's total) and once at the end, to confirm on the
    # live screen that the order really is done.
    ai2 = FakeGemini()
    start, gates, task = run_task(client, monkeypatch, "bread", "Milk", ai2)
    assert start["uses_saved_routine"]
    assert ai2.calls == 2 and task.ai_calls == 2 and task.skill_steps == 3
    sources = [g[0] for g in gates]
    assert sources == ["skill", "skill", "skill", "ai"]
    assert gates[1][3]["text"] == "bread"
    # Picked the ADD next to "Amul Taaza bread 1 L", not the first ADD on the list.
    assert gates[2][3]["y"] == 320
    # Safety unchanged: the final Place Order still needs a yes.
    assert gates[3][2] == "confirm"


def test_context_disambiguates_repeated_buttons():
    s = Screen.model_validate(screens("milk", "Butter")[2])
    adds = [n for n in s.nodes if n.label() == "ADD"]
    assert context_of(s, adds[1]) == "Amul Taaza milk 1 L"
    assert find_by_label(s, "ADD", "Amul Taaza milk 1 L") is adds[1]
    assert find_by_label(s, "ADD", "Something not on screen") is None


def test_interruptions_are_dismissed_for_free():
    s = Screen(package=PKG, width=1000, height=2000, nodes=[
        UiNode(i=0, text="Enjoying Blinkit? Rate us", b=[50, 800, 950, 900]),
        UiNode(i=1, text="Rate now", b=[50, 1000, 450, 1080], click=True),
        UiNode(i=2, text="Not now", b=[550, 1000, 950, 1080], click=True),
    ])
    act = interruption_action(s)
    assert act and "Not now" in act["intent"]
    assert interruption_action(Screen.model_validate(screens("milk", "x")[3])) is None


def test_repeated_action_is_stopped():
    from app.agent_loop import guard_repeats
    from app.store import TaskRecord

    t = TaskRecord(goal="g", language="en-IN", plan=TaskPlan(summary="s", steps=[], operator_goal="g"), consented=True, status="running")
    same = lambda: StepResponse(actions=[GatedAction(call_id="c", name="open_link", args={"url": "https://www.youtube.com/results?search_query=x"}, gate=Gate.AUTO)])
    assert not guard_repeats(t, same()).done
    assert not guard_repeats(t, same()).done and t.last_failed  # second time: try another way
    r = guard_repeats(t, same())
    assert r.done and t.status == "failed"  # third time: stop politely


def test_lone_button_next_to_wrong_product_is_not_tapped():
    s = Screen.model_validate({"package": PKG, "width": 1080, "height": 2400, "nodes": [
        {"i": 0, "text": "Amul Milk 500 g", "b": [40, 400, 640, 480]},
        {"i": 1, "text": "ADD", "b": [760, 420, 1040, 500], "click": True},
        {"i": 2, "text": "Amul Taaza curd 1 L", "b": [40, 700, 640, 780]},
        {"i": 3, "text": "1", "b": [760, 720, 1040, 800]},
    ]})
    assert find_by_label(s, "ADD", "Amul Taaza curd 1 L") is None


def test_templatize_uses_item_words_when_title_differs():
    from app.skills import templatize
    assert templatize("Amul Taaza milk 1 L", {"item": "milk 1 litre"}) == "Amul Taaza {item} 1 L"


def test_choosing_cash_on_delivery_is_routine_but_placing_order_asks():
    from app.guardian import classify
    s = Screen.model_validate(screens("milk", "x")[3])
    cod = classify("click", {"x": 500, "y": 770}, s, "en-IN", True)
    place = classify("click", {"x": 500, "y": 937}, s, "en-IN", True)
    assert cod.gate == Gate.AUTO and place.gate == Gate.CONFIRM


def test_after_play_store_the_phone_waits_for_install_without_ai():
    from app.agent_loop import absorb_results, decide
    from app.store import TaskRecord
    import asyncio

    store = MemoryStore()
    t = TaskRecord(goal="g", language="hi-IN", plan=TaskPlan(summary="s", steps=[], operator_goal="g", target_package=PKG), consented=True, status="running")
    t.pending["c1"] = {"name": "open_play_store", "intent": "Install Blinkit", "package": PKG}
    absorb_results(t, [{"call_id": "c1", "name": "open_play_store", "result": {"ok": True, "safety_acknowledgement": True}}])
    res = asyncio.run(decide(store, t, Screen(package="com.android.vending", width=1000, height=2000)))
    a = res.actions[0]
    assert res.source == "rule" and a.name == "wait_for_app" and a.args["package"] == PKG and "Install" in a.intent
    assert t.ai_calls == 0


def test_waits_allowed_for_slow_apps_but_not_forever():
    from app.agent_loop import guard_repeats
    from app.store import TaskRecord

    t = TaskRecord(goal="g", language="en-IN", plan=TaskPlan(summary="s", steps=[], operator_goal="g"), consented=True, status="running")
    wait = lambda: StepResponse(actions=[GatedAction(call_id="c", name="wait", args={"seconds": 2}, gate=Gate.AUTO)])
    for _ in range(5):
        assert not guard_repeats(t, wait()).done
    assert guard_repeats(t, wait()).done  # 6th identical wait: stop


def test_recipe_never_replays_another_orders_products():
    from app.skills import SkillStep, generic_steps, learn, multi_item
    params = {"item": "ice cream"}
    steps = [
        SkillStep(name="click", label="Search", intent="Tapping search"),
        SkillStep(name="type", text="{item}", intent="Typing {item}"),
        SkillStep(name="type", text="toffees", intent="Typing toffees"),  # literal: from that one order
        SkillStep(name="click", label="ADD", context="Cadbury Choclairs Gold Pack", intent="Adding Choclairs"),
        SkillStep(name="click", label="ADD", context="Amul {item} Cone", intent="Adding {item}"),
    ]
    kept = generic_steps(steps, params)
    assert [s.intent for s in kept] == ["Tapping search", "Typing {item}", "Adding {item}"]
    assert multi_item({"item": "biscuits", "item2": "ice cream"})
    assert learn("u", "blinkit_order_item", {"item": "a", "item2": "b"}, steps, None) is None


def test_old_blinkit_cart_is_emptied_first(task):
    from app.agent_loop import track_cart
    from app.protocol import Screen, UiNode
    task.plan.skill_key = "blinkit_order_item"
    def screen(*labels):
        return Screen(package="com.grofers.customerapp", width=1000, height=2000,
                      nodes=[UiNode(i=i, text=t, b=[0, i * 10, 100, i * 10 + 9]) for i, t in enumerate([*labels, *[f"x{k}" for k in range(8)]])])
    track_cart(task, screen("Amul milk", "2 items ₹120", "View cart"))
    assert task.cart == "clearing"
    track_cart(task, screen("Bill details", "Choclairs", "−"))
    assert task.cart == "clearing"
    track_cart(task, screen("Your cart is empty"))
    assert task.cart == "clear"


def test_ai_step_asks_for_screenshot_only_when_needed(task):
    import asyncio
    from app.agent_loop import decide
    from app.protocol import Screen
    from app.store import MemoryStore
    task.history = ["Opened Blinkit"]
    bare = Screen(package="com.example", width=1000, height=2000, nodes=[])  # nothing readable
    res = asyncio.run(decide(MemoryStore(), task, bare))
    assert res.need_screenshot and not res.actions


def test_emptied_cart_folds_history_and_returns_to_search(task):
    from app.agent_loop import track_cart
    from app.protocol import Screen, UiNode
    task.plan.skill_key = "blinkit_order_item"
    task.history = ["Opening Blinkit"]
    def screen(*labels):
        return Screen(package="com.grofers.customerapp", width=1000, height=2000,
                      nodes=[UiNode(i=i, text=t, b=[0, i * 10, 100, i * 10 + 9]) for i, t in enumerate([*labels, *[f"x{k}" for k in range(8)]])])
    track_cart(task, screen("Pack of 2 items", "Amul milk"))  # a product name, not the cart bar
    assert task.cart == "clear"
    task.cart, task.history = "unknown", ["Opening Blinkit"]
    track_cart(task, screen("View cart", "₹120"))
    task.history += ["Removing curd", "Removing oil", "Removing milk"]
    track_cart(task, screen("Your cart is empty"))
    assert task.cart == "clear" and task.reopen_search
    assert len(task.history) == 2 and task.history[1].startswith("Emptied the old cart")


def test_cart_is_opened_by_rule_and_not_marked_empty_without_proof(task):
    import asyncio
    from app.agent_loop import decide, track_cart
    from app.protocol import Screen, UiNode
    from app.store import MemoryStore
    task.plan.skill_key = "blinkit_order_item"
    task.history = ["Opening Blinkit"]
    def screen(*labels):
        return Screen(package="com.grofers.customerapp", width=1000, height=2000, screenshot_tried=True,
                      nodes=[UiNode(i=i, text=t, click=True, b=[0, i * 100, 1000, i * 100 + 90]) for i, t in enumerate([*labels, *[f"x{k}" for k in range(8)]])])
    # Search results with the old cart's bar: NextStep taps "View cart" itself, no AI.
    res = asyncio.run(decide(MemoryStore(), task, screen("Choco chips ice cream", "View cart")))
    assert res.source == "rule" and res.actions[0].name == "click" and task.cart == "clearing"
    # An unusual page with no cart signs (loading, a notice) is not proof the cart is empty.
    track_cart(task, screen("Something went wrong", "Retry"))
    assert task.cart == "clearing"
    # The shop closed (bad weather): nothing to clear, the AI just explains.
    track_cart(task, screen("Blinkit is temporarily closed in your area"))
    assert task.cart == "clear"


def test_amounts_are_never_kept_or_replayed():
    from app.skills import has_amount, without_amounts
    assert without_amounts("Booking Standard car for S$9.70 with cash") == "Booking Standard car with cash"
    assert without_amounts("Place order ₹68") == "Place order"
    assert without_amounts("Total Rs. 1,240 to pay") == "to pay"
    assert without_amounts("Fare 27 SGD") == ""
    assert without_amounts("Selecting Terminal 1 / Jewel") == "Selecting Terminal 1 / Jewel"
    assert has_amount("for S$27.30") and not has_amount("Opening Grab")


def test_saved_ride_never_replays_last_fare_or_place():
    """A Grab routine saved from an earlier ride (Changi, S$9.70) must not book from memory or
    pick the old address: the AI does those on the live screen, so the yes quotes today's fare."""
    from app.agent_loop import commits
    from app.skills import SkillStep, generic_steps
    steps = [
        SkillStep(name="open_app", args={"app_name": "Grab"}, intent="Opening Grab"),
        SkillStep(name="click", label="16.84km • 10 Bayfront Avenue, Singapore, 018956", intent="Selecting {destination} Hotel"),
        SkillStep(name="click", label="Choose This Pickup", intent="Choosing pickup location"),
        SkillStep(name="click", label="Book with cash transportBookButtonLabel", intent="Booking Standard car for S$9.70 with cash", announce=True),
    ]
    kept = generic_steps(steps, {"destination": "Changi Airport"})
    assert [s.intent for s in kept] == ["Opening Grab", "Choosing pickup location", "Booking Standard car for S$9.70 with cash"]
    assert [commits(s) for s in kept] == [False, False, True]
    assert commits(SkillStep(name="click", label="Place Order", intent="Placing order"))
    assert not commits(SkillStep(name="click", label="ADD", context="Amul {item}", intent="Adding {item}"))


def test_book_with_cash_needs_a_yes():
    from app.guardian import classify
    s = Screen(package="com.grabtaxi.passenger", width=1000, height=2000, nodes=[
        UiNode(i=0, text="Book with cash", b=[50, 1800, 950, 1950], click=True),
        UiNode(i=1, text="Cash", b=[50, 1600, 450, 1680], click=True),
    ])
    book = classify("click", {"x": 500, "y": 937, "intent": "Booking Standard ride for S$27.30"}, s, "en", True, "grab_book_ride")
    assert book.gate == Gate.CONFIRM and "S$27.30" in book.ask
    cash = classify("click", {"x": 250, "y": 820, "intent": "Choosing cash"}, s, "en", True, "grab_book_ride")
    assert cash.gate == Gate.AUTO


def test_scrolling_a_long_checkout_is_not_a_loop():
    """Grab Mart checkout: the total and Place order are further down. Scrolls that move the page
    are progress; a scroll on the very same screen again is the repeat; endless scrolling stops."""
    from app.agent_loop import MAX_SCROLLS, guard_repeats
    from app.store import TaskRecord

    t = TaskRecord(goal="g", language="en-IN", plan=TaskPlan(summary="s", steps=[], operator_goal="g"), consented=True, status="running")
    scroll = lambda: StepResponse(actions=[GatedAction(call_id="c", name="drag_and_drop",
                                  args={"start_x": 500, "start_y": 750, "end_x": 500, "end_y": 250}, gate=Gate.AUTO)])
    page = lambda part: Screen(package="com.grabtaxi.passenger", width=1000, height=2000, nodes=[
        UiNode(i=0, text=f"Checkout section {part}", b=[0, 0, 1000, 100])])
    for part in range(3):  # three scrolls, each on a new part of the page: fine
        assert not guard_repeats(t, scroll(), page(part)).done and not t.last_failed
    assert not guard_repeats(t, scroll(), page(2)).done and t.last_failed  # page didn't move: try another way
    assert guard_repeats(t, scroll(), page(2)).done  # still stuck: stop

    t2 = TaskRecord(goal="g", language="en-IN", plan=TaskPlan(summary="s", steps=[], operator_goal="g"), consented=True, status="running")
    for part in range(MAX_SCROLLS):
        assert not guard_repeats(t2, scroll(), page(part)).done
    assert guard_repeats(t2, scroll(), page(99)).done  # scrolling forever: stop


def test_no_to_a_booking_stops_the_task(monkeypatch):
    """Saying No to "Booking Standard ride for S$21.70" ends the task; it is not asked again."""
    client = TestClient(main.app)

    async def plan(goal, lang, screen, installed=None, country=""):
        return TaskPlan(summary="Book a ride?", steps=[], operator_goal=goal, skill_key="grab_book_ride", params={"destination": "MBS"})

    calls = []

    async def ai(task, screen, hint=None):
        calls.append(1)
        act = GatedAction(call_id=f"ai{len(calls)}", name="click", args={"x": 500, "y": 900},
                          intent="Booking Standard ride for S$21.70", gate=Gate.CONFIRM)
        return StepResponse(actions=[act], source="ai")

    monkeypatch.setattr(main, "plan_task", plan)
    monkeypatch.setattr(main.agent_loop, "next_actions", ai)
    scr = {"package": "com.grabtaxi.passenger", "width": 1000, "height": 2000, "screenshot_tried": True,
           "nodes": [{"i": 0, "text": "Book with cash", "b": [50, 1750, 950, 1850], "click": True}]}
    tid = client.post("/v1/tasks", json={"goal": "book a ride", "screen": scr}, headers=SENIOR).json()["task_id"]
    client.post(f"/v1/tasks/{tid}/consent", json={"approved": True}, headers=SENIOR)
    first = client.post(f"/v1/tasks/{tid}/step", json={"screen": scr, "results": []}, headers=SENIOR).json()
    a = first["actions"][0]
    no = [{"call_id": a["call_id"], "name": a["name"], "result": {"ok": False, "error": "user_declined"}}]
    after = client.post(f"/v1/tasks/{tid}/step", json={"screen": scr, "results": no}, headers=SENIOR).json()
    assert after["done"] and not after["actions"] and "Nothing was booked" in after["message"]
    assert len(calls) == 1 and main.store.get(tid).status == "stopped"


def test_endless_scrolling_gets_a_nudge(monkeypatch):
    from app import agent_loop
    from app.store import TaskRecord

    seen = []

    async def ai(task, screen, hint=None):
        seen.append(hint or "")
        return StepResponse(actions=[GatedAction(call_id="c", name="drag_and_drop", args={}, intent="Scrolling", gate=Gate.AUTO)], source="ai")

    monkeypatch.setattr(agent_loop, "next_actions", ai)
    monkeypatch.setattr(agent_loop, "wants_screenshot", lambda t, s: False)
    t = TaskRecord(goal="g", language="en-IN", plan=TaskPlan(summary="s", steps=[], operator_goal="g"), consented=True, status="running")
    import asyncio
    for part in range(4):
        scr = Screen(package="com.grabtaxi.passenger", width=1000, height=2000, nodes=[UiNode(i=0, text=f"part {part}", b=[0, 0, 1000, 100])])
        asyncio.run(agent_loop.decide(main.store, t, scr))
    assert "stop scrolling" not in seen[2] and "stop scrolling" in seen[3]
