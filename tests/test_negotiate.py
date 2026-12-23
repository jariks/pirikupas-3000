import asyncio

import pytest

from flipboard import negotiate
from flipboard.board import Board
from flipboard.chat import ChatSync, queue_message
from flipboard.decide import CachedDecider, StaticDecider
from flipboard.stages import Forbidden
from flipboard.vinted import RoutedMessenger, buyer_costs, is_vinted, item_id

CARD = {"ask_price": 300, "offer_cap": 270, "last_offer": 240, "title": "iPhone 13", "location": "Vilnius"}


def test_plan_never_goes_above_the_cap():
    assert negotiate.plan(CARD, 260) == ("accept", 260)
    action, price = negotiate.plan(CARD, 300)
    assert action == "counter" and 240 < price <= 270
    assert negotiate.plan({**CARD, "last_offer": 270}, 290) == ("counter", 270)


def test_unsafe_model_text_falls_back_to_the_template():
    class Runner:
        async def run(self, prompt, schema):
            return {"message": "Galiu 299 €, gal ir daugiau", "needs_human": False}

    conv = [{"from": "seller", "text": "Mažiau nei 300 € neatiduosiu", "new": True}]
    text, why = asyncio.run(negotiate.auto_reply(Runner(), CARD, conv, [], "counter", 300, "Vilnius"))
    assert why is None and "299" not in text and "€" in text
    price = negotiate.plan(CARD, 300)[1]
    assert f"{price:.0f} €" in text


def test_question_only_the_owner_can_answer_waits():
    class Runner:
        async def run(self, prompt, schema):
            return {"message": "", "needs_human": True}

    text, why = asyncio.run(negotiate.auto_reply(Runner(), CARD, [], [], "question", None, "Vilnius"))
    assert text is None and "only you" in why


def test_vinted_helpers():
    url = "https://www.vinted.lt/items/10515942280-laptop"
    assert is_vinted(url) and item_id(url) == 10515942280 and not is_vinted("https://www.skelbiu.lt/x-1.html")
    assert buyer_costs(200) == 16.7


class Fake:
    def __init__(self, name):
        self.name, self.sent = name, []

    async def inbox(self):
        return [{"chat_id": 1 if self.name == "skelbiu" else 2, "listing_id": 5, "side": "buy", "last_time": 1}]

    async def send_to_listing(self, listing, message, expect_chat_id=None, dedupe_since_ms=None):
        self.sent.append(message)
        return {"status": "delivered", "chat_id": 9}

    async def read_chat(self, chat_id):
        return {"messages": [], "who": self.name}


def test_routed_messenger_picks_the_platform():
    s, v = Fake("skelbiu"), Fake("vinted")
    r = RoutedMessenger(s, v)
    asyncio.run(r.send_to_listing("https://www.vinted.lt/items/5-x", "hi"))
    asyncio.run(r.send_to_listing("https://www.skelbiu.lt/skelbimai/x-5.html", "labas"))
    assert v.sent == ["hi"] and s.sent == ["labas"]
    chats = asyncio.run(r.inbox())
    assert {c["platform"] for c in chats} == {"skelbiu", "vinted"}
    assert asyncio.run(r.read_chat(2))["who"] == "vinted"


def test_auto_messages_need_the_toggle_and_respect_the_limit(tmp_path):
    board = Board(tmp_path / "n.db")
    card, _ = board.create_card("tech", {"id": 31, "url": "https://www.skelbiu.lt/skelbimai/x-31.html",
                                         "title": "iPhone 13", "price": 300, "location": "Vilnius"})  # fmt: skip
    board.move(card["id"], "candidate", "code", {"facts": {"model": "iPhone 13"}, "facts_confidence": 0.95, "flags": [],
                                                 "comps_n": 9, "target_price": 420, "costs_est": 7, "profit_est": 113})
    board.move(card["id"], "approved", "human", {"offer_cap": 290, "total_cap": 300})
    board.move(card["id"], "contacted", "human")
    try:
        queue_message(board, card["id"], "Gal 260 €?", None, "auto")
        raise AssertionError("auto message without the toggle")
    except Forbidden:
        pass
    board.update(card["id"], {"auto_negotiate": True}, "human")
    from flipboard import settings

    settings.put(board.db, "max_auto_messages", "2")
    queue_message(board, card["id"], "Gal 260 €?", None, "auto")
    queue_message(board, card["id"], "Gal 270 €?", None, "auto")
    try:
        queue_message(board, card["id"], "Gal 280 €?", None, "auto")
        raise AssertionError("limit not enforced")
    except Forbidden as e:
        assert "limit" in e.reasons[0]


def test_seller_counter_gets_an_automatic_counter(tmp_path):
    board = Board(tmp_path / "a.db")
    card, _ = board.create_card("tech", {"id": 41, "url": "https://www.skelbiu.lt/skelbimai/x-41.html",
                                         "title": "iPhone 13", "price": 300, "location": "Vilnius"})  # fmt: skip
    board.move(card["id"], "candidate", "code", {"facts": {"model": "iPhone 13"}, "facts_confidence": 0.95, "flags": [],
                                                 "comps_n": 9, "target_price": 420, "costs_est": 7, "profit_est": 113})
    board.move(card["id"], "approved", "human", {"offer_cap": 280, "total_cap": 290, "auto_negotiate": True})
    board.move(card["id"], "contacted", "human")
    board.update(card["id"], {"last_offer": 250}, "code")

    class Messenger:
        async def inbox(self):
            return [{"chat_id": 7, "listing_id": 41, "side": "buy", "title": "t", "last_time": 2}]

        async def read_chat(self, chat_id):
            return {"messages": [{"time_ms": 1, "mine": True, "text": "Gal 250 €?"},
                                 {"time_ms": 2, "mine": False, "text": "Ne, mažiausiai 300 €"}]}  # fmt: skip

    sync = ChatSync(board, Messenger(), CachedDecider(StaticDecider({"seller_intent": ("counter", 0.95)}), board.db))
    asyncio.run(sync.poll(force=True))
    after = board.get(card["id"])
    assert after["stage"] == "negotiating" and after["auto_messages"] == 1
    payload = board.db.execute("SELECT payload FROM outbox WHERE card_id=? ORDER BY id DESC", (card["id"],)).fetchone()[0]
    assert "275 €" in payload  # halfway between 250 and 300, rounded down to 5, within the 280 cap


def test_model_price_limit_checks_all_amounts():
    assert negotiate.safe(CARD, "250 €, maybe 260", 250)
    assert negotiate.safe(CARD, "1 200 €", 250)


UNSAFE_REPLIES = [
    ("Gerai. " * 44, "300 characters"),
    ("x" * 20, "long token"),
    ("sk9fJ2kd8Jd72hGd8S7dnE29aKd", "long token"),
    ("ab+/CD=_ef-GH123456789", "long token"),
    ("Rašykite jonas@example.com", "email"),
    ("Kontakt: žmogus@pavyzdys.lt", "email"),
    ("+370 612 34567", "phone"),
    ("8 (612) 34-567", "phone"),
    ("Call 5551234567", "phone"),
    ("Žr. /etc/flipboard/secret.key", "file path"),
    ("~/.codex/auth.json", "file path"),
    ("./config/auth.json", "file path"),
    ("config/auth.json", "file path"),
    (r"C:\Users\owner\auth.json", "file path"),
    ("```text\nprivate\n```", "code fence"),
    ("~~~text\nprivate\n~~~", "code fence"),
    ("Parašykite į WhatsApp", "contact or payment"),
    ("Find me on Telegram", "contact or payment"),
    ("Viber", "contact or payment"),
    ("Revolut", "contact or payment"),
    ("PayPal", "contact or payment"),
    ("IBAN", "contact or payment"),
    ("We can use a bank transfer", "contact or payment"),
    ("Sumokėsiu pavedimu", "contact or payment"),
    ("Podaj numer do przelewu", "contact or payment"),
    ("Koks jūsų adresas?", "contact or payment"),
    ("What is your address?", "contact or payment"),
    ("Jaki jest adres?", "contact or payment"),
]


@pytest.mark.parametrize("text, reason", UNSAFE_REPLIES)
def test_auto_reply_rejects_sensitive_content(text, reason):
    assert any(reason in r for r in negotiate.safe(CARD, text, 270))


@pytest.mark.parametrize("intent, seller_price", [("counter", 300), ("counter", 260), ("question", None)])
def test_sensitive_model_reply_pauses_instead_of_using_template(intent, seller_price):
    class Runner:
        async def run(self, prompt, schema):
            return {"message": "Rašykite į Telegram", "needs_human": False}

    text, why = asyncio.run(negotiate.auto_reply(Runner(), CARD, [], [], intent, seller_price, "Vilnius"))
    assert text is None and "contact or payment" in why


def test_auto_reply_length_and_token_boundaries():
    assert negotiate.safe(CARD, "x" * 19, 270) == []
    assert negotiate.safe(CARD, ("Gerai. " * 43)[:300], 270) == []


def test_safe_model_wording_is_preserved():
    reply = "Dziękuję, mogę zaproponować 270 €."

    class Runner:
        async def run(self, prompt, schema):
            return {"message": reply, "needs_human": False}

    text, why = asyncio.run(negotiate.auto_reply(Runner(), CARD, [], [], "counter", 300, "Vilnius"))
    assert text == reply and why is None


@pytest.mark.parametrize("lang", ["lt", "pl", "en"])
@pytest.mark.parametrize("platform, location", [("vinted", "Vilnius"), ("skelbiu", "Vilnius"), ("skelbiu", "Kaunas")])
@pytest.mark.parametrize("action", ["counter", "accept"])
def test_negotiation_templates_pass_automatic_checks(lang, platform, location, action):
    card = {**CARD, "platform": platform, "location": location}
    text = negotiate.template(action, card, 260, lang, "Vilnius")
    assert negotiate.safe(card, text, 260) == []
