import json
import time

import pytest

from flipboard.board import Board
from flipboard.chat import (
    ChatSync,
    amounts,
    attention,
    check_outgoing,
    dismiss_banner,
    mark_sent,
    price_in,
    queue_message,
)
from flipboard.codex import CodexError, RateLimited
from flipboard.decide import CachedDecider, StaticDecider
from flipboard.stages import Forbidden
from skelbiu_mcp.client import NotFoundError, SkelbiuError
from skelbiu_mcp.messaging import listing_id

LISTING = {"id": 111, "url": "https://www.skelbiu.lt/skelbimai/iphone-13-111.html", "title": "iPhone 13 128GB",
           "price": 300}  # fmt: skip


class FakeMessenger:
    """The Messaging interface over an in-memory chat. `status` is what a send reports back."""

    def __init__(self):
        self.chats: dict[int, dict] = {}
        self.sent: list[str] = []
        self.status = "delivered"
        self.fail: str | None = None
        self.drop = False
        self.skew_ms = 0  # Skelbiu's clock minus ours

    @staticmethod
    def _now() -> int:
        time.sleep(0.002)
        return int(time.time() * 1000)

    def add(self, chat_id: int, listing: int, side: str) -> None:
        self.chats[chat_id] = {"listing_id": listing, "side": side, "messages": []}

    def say(self, chat_id: int, text: str) -> None:
        self.chats[chat_id]["messages"].append({"time_ms": self._now(), "mine": False, "text": text})

    async def inbox(self):
        return [{"chat_id": k, "listing_id": c["listing_id"], "side": c["side"], "title": "t",
                 "last_time": len(c["messages"])} for k, c in self.chats.items()]  # fmt: skip

    async def read_chat(self, chat_id):
        return {"chat_id": chat_id, "messages": list(self.chats[chat_id]["messages"])}

    def _send(self, chat_id: int, message: str, since: float | None) -> dict:
        if self.fail:
            raise SkelbiuError(self.fail)
        msgs = self.chats[chat_id]["messages"]
        if any(m["mine"] and m["text"] == message and m["time_ms"] >= (since or 0) for m in msgs):
            return {"status": "already_sent", "chat_id": chat_id}
        self.sent.append(message)
        if not self.drop:
            msgs.append({"time_ms": self._now() + self.skew_ms, "mine": True, "text": message})
        return {"status": self.status, "chat_id": chat_id}

    async def send_to_listing(self, listing, message, expect_chat_id=None, dedupe_since_ms=None):
        lid = listing_id(listing)
        cid = next((k for k, c in self.chats.items() if c["listing_id"] == lid), None)
        if cid is None:
            cid = 900 + len(self.chats)
            self.add(cid, lid, "buy")
        return self._send(cid, message, dedupe_since_ms)

    async def send_to_chat(self, chat_id, message, dedupe_since_ms=None):
        return self._send(chat_id, message, dedupe_since_ms)


@pytest.fixture
def env(tmp_path):
    board = Board(tmp_path / "c.db")
    m = FakeMessenger()
    static = StaticDecider({})
    sync = ChatSync(board, m, CachedDecider(static, board.db))
    return board, m, static, sync


def approved_card(board: Board, offer_cap=300, total_cap=310) -> int:
    card, _ = board.create_card("tech", LISTING)
    board.move(card["id"], "candidate", "code", {
        "facts": {"model": "iPhone 13", "storage_gb": 128}, "facts_confidence": 0.95, "flags": [], "comps_n": 8,
        "target_price": 420, "quick_sale_price": 340, "floor_price": 340, "costs_est": 7, "profit_est": 113,
        "eval_status": "done",
    })  # fmt: skip
    board.move(card["id"], "approved", "human", {"offer_cap": offer_cap, "total_cap": total_cap})
    return card["id"]


def test_amounts_and_prices():
    assert amounts("Galiu už 250 €") == [250]
    assert amounts("iPhone 13 128GB, 300eur") == [300]
    assert amounts("Atiduočiau už 280", 90, 750) == [280]
    assert amounts("baterija 85%, 2021 metų", 10, 1000) == []
    assert amounts("Kaina 1.200 €") == [1200]
    assert price_in("Gal sutiktumėt 270? Galiu 18 val.", 300) == 270
    assert price_in("Sveiki, taip, dar turiu", 300) is None


def test_outgoing_limits():
    card = {"stage": "approved", "offer_cap": 300}
    assert check_outgoing(card, "buy", "Siūlau 280 €, iPhone 13") == []
    assert "above your offer cap" in check_outgoing(card, "buy", "Siūlau 320 €")[0]
    assert "link" in check_outgoing(card, "buy", "žr. https://x.lt/a")[0]
    sell = {"stage": "listed", "floor_price": 340, "list_price": 400}
    assert "below your floor" in check_outgoing(sell, "sell", "Galiu už 300 €")[0]
    assert check_outgoing(sell, "sell", "Galiu už 360 €") == []


async def test_buy_flow_send_counter_accept(env):
    board, m, static, sync = env
    cid = approved_card(board)
    with pytest.raises(Forbidden, match="only you"):
        queue_message(board, cid, "Siūlau 280 €", None, "agent")
    with pytest.raises(Forbidden, match="above your offer cap"):
        queue_message(board, cid, "Siūlau 320 €", None, "human")
    queue_message(board, cid, "Sveiki, galėčiau pasiūlyti 280 €.", None, "human")
    assert board.get(cid)["stage"] == "approved"  # approval alone sends nothing
    assert await sync.deliver() == 1 and m.sent == ["Sveiki, galėčiau pasiūlyti 280 €."]
    card = board.get(cid)
    assert card["stage"] == "contacted" and card["last_offer"] == 280 and card["chat_id"] is not None
    chat_id = card["chat_id"]
    assert await sync.deliver() == 0 and len(m.sent) == 1  # never twice

    m.say(chat_id, "Už 280 neparduosiu, gal 295?")
    static.answers["seller_intent"] = ("counter", 0.95)
    assert await sync.poll(force=True) == 1
    card = board.get(cid)
    assert card["stage"] == "negotiating" and card["seller_price"] == 295
    draft = board.db.execute("SELECT draft FROM chats WHERE chat_id=?", (chat_id,)).fetchone()[0]
    assert draft == "Gerai, 295 € tinka. Kada ir kur galėčiau atsiimti?"
    banner = next(x for x in attention(board) if x["text"].startswith("Reply waiting"))
    dismiss_banner(board, banner["key"])
    assert not any(x["text"].startswith("Reply waiting") for x in attention(board))
    m.say(chat_id, "Ar dar aktualu?")  # news on the chat brings it back
    await sync.poll(force=True)
    assert any(x["text"].startswith("Reply waiting") for x in attention(board))
    board.db.execute("UPDATE chat_messages SET time_ms = time_ms - 2 * 3600 * 1000 WHERE chat_id=?", (chat_id,))
    assert not any(x["card_id"] == cid for x in attention(board))  # expired after an hour
    board.db.execute("UPDATE chat_messages SET time_ms = time_ms + 2 * 3600 * 1000 WHERE chat_id=?", (chat_id,))

    queue_message(board, cid, draft, chat_id, "human")
    await sync.deliver()
    assert board.get(cid)["last_offer"] == 295
    m.say(chat_id, "Gerai, sutarta.")
    static.answers["seller_intent"] = ("accepted", 0.97)
    await sync.poll(force=True)
    card = board.get(cid)
    assert card["stage"] == "agreed" and card["agreed_price"] == 295
    assert board.db.execute("SELECT 1 FROM outbox WHERE kind='stage_agreed'").fetchone()
    assert await sync.poll(force=True) == 0  # nothing new


async def test_acceptance_above_cap_needs_review(env):
    board, m, static, sync = env
    cid = approved_card(board, offer_cap=250, total_cap=260)
    queue_message(board, cid, "Ar parduotumėte už 230 €?", None, "human")
    await sync.deliver()
    m.say(board.get(cid)["chat_id"], "Taip, už 300 € parduosiu.")
    static.answers["seller_intent"] = ("accepted", 0.95)
    await sync.poll(force=True)
    card = board.get(cid)
    assert card["stage"] == "contacted" and card["needs_review"] and "above offer cap" in card["review_reason"]


async def test_refusal_and_gone_listing(env):
    board, m, static, sync = env
    cid = approved_card(board)
    queue_message(board, cid, "Ar parduotumėte už 250 €?", None, "human")
    await sync.deliver()
    m.say(board.get(cid)["chat_id"], "Jau parduota.")
    static.answers["seller_intent"] = ("unavailable", 0.96)
    await sync.poll(force=True)
    assert board.get(cid)["stage"] == "lost"

    class Gone:
        async def get(self, url):
            raise NotFoundError("removed")

    cid2, _ = board.create_card("tech", {**LISTING, "id": 222, "url": "https://www.skelbiu.lt/skelbimai/x-222.html"})
    board.db.execute("UPDATE cards SET stage='contacted' WHERE id=?", (cid2["id"],))
    sync.client = Gone()
    assert await sync.check_listings() == 1
    assert board.get(cid2["id"])["stage"] == "lost" and board.get(cid2["id"])["listing_gone"]


async def test_uncertain_send_is_verified_not_retried(env):
    board, m, static, sync = env
    cid = approved_card(board)
    m.status = "submitted_unverified"
    queue_message(board, cid, "Siūlau 260 €", None, "human")
    await sync.deliver()
    row = board.db.execute("SELECT * FROM outbox WHERE kind='seller_first_message'").fetchone()
    # The first pass already re-reads the chat and finds the message.
    assert row["status"] == "sent" and board.get(cid)["stage"] == "contacted" and m.sent == ["Siūlau 260 €"]


async def test_lost_send_waits_for_you(env):
    board, m, static, sync = env
    cid = approved_card(board)
    m.status, m.drop = "delivery_unknown", True
    queue_message(board, cid, "Siūlau 260 €", None, "human")
    for _ in range(5):
        await sync.deliver()
    row = board.db.execute("SELECT * FROM outbox WHERE kind='seller_first_message'").fetchone()
    assert row["status"] == "uncertain" and len(m.sent) == 1  # one attempt, then only read-only checks
    assert any("delivery unknown" in x["text"] for x in attention(board))
    mark_sent(board, row["id"], "human")
    assert board.get(cid)["stage"] == "contacted"


async def test_failed_send_and_send_again(env):
    board, m, static, sync = env
    cid = approved_card(board)
    m.fail = "Log in to Skelbiu in the connected browser first. No message was sent."
    queue_message(board, cid, "Siūlau 260 €", None, "human")
    await sync.deliver()
    assert board.db.execute("SELECT status FROM outbox WHERE kind='seller_first_message'").fetchone()[0] == "failed"
    assert board.last_health("chat", "alert")
    m.fail = None
    queue_message(board, cid, "Siūlau 260 €", None, "human")  # "Send again"
    await sync.deliver()
    assert board.get(cid)["stage"] == "contacted" and m.sent == ["Siūlau 260 €"]
    with pytest.raises(Forbidden, match="already sent"):
        queue_message(board, cid, "Siūlau 260 €", None, "human")


def listed_card(board: Board) -> int:
    card, _ = board.create_card("tech", {**LISTING, "id": 333})
    board.db.execute(
        "UPDATE cards SET stage='listed', list_price=400, floor_price=340, real_cost=250, channels=? WHERE id=?",
        (json.dumps([{"name": "skelbiu", "url": "https://www.skelbiu.lt/skelbimai/mano-iphone-555.html",
                      "status": "live"}]), card["id"]),
    )  # fmt: skip
    return card["id"]


async def test_sell_side_inquiries(env):
    board, m, static, sync = env
    cid = listed_card(board)
    m.add(501, 555, "sell")
    m.say(501, "Ar parduotumėte už 200?")
    static.answers.update(buyer_intent=("offer", 0.9), scam_signals=("none", 0.9))
    await sync.poll(force=True)
    chat = board.db.execute("SELECT * FROM chats WHERE chat_id=501").fetchone()
    assert chat["intent"] == "lowball" and chat["price"] == 200 and "380 €" in chat["draft"]
    assert board.get(cid)["last_inquiry_at"] is None

    m.add(502, 555, "sell")
    m.say(502, "Imčiau už 360 €, galiu šiandien.")
    await sync.poll(force=True)
    chat = board.db.execute("SELECT * FROM chats WHERE chat_id=502").fetchone()
    assert chat["intent"] == "offer" and chat["draft"].startswith("Gerai, 360 €")
    assert board.db.execute("SELECT 1 FROM outbox WHERE kind='buyer_offer'").fetchone()
    assert board.get(cid)["last_inquiry_at"] is not None
    with pytest.raises(Forbidden, match="below your floor"):
        queue_message(board, cid, "Gerai, 300 €", 502, "human")
    queue_message(board, cid, chat["draft"], 502, "human")
    await sync.deliver()
    assert m.sent[-1] == chat["draft"]

    m.add(503, 555, "sell")
    m.say(503, "Jau sumokėjau, patvirtinkite gavimą čia: https://dpd-lt.link/pay")
    static.answers.update(buyer_intent=("question", 0.6), scam_signals=("none", 0.6))
    await sync.poll(force=True)
    chat = board.db.execute("SELECT * FROM chats WHERE chat_id=503").fetchone()
    assert chat["flag"] == "scam" and chat["draft"] is None
    assert board.db.execute("SELECT 1 FROM outbox WHERE kind='scam_alert'").fetchone()


async def test_login_loss_marks_cards_unchecked(env):
    board, m, static, sync = env
    cid = approved_card(board)
    queue_message(board, cid, "Siūlau 260 €", None, "human")
    await sync.deliver()

    async def broken():
        raise SkelbiuError("Log in to Skelbiu in the connected browser first.")

    m.inbox = broken
    await sync.poll(force=True)
    assert board.get(cid)["chat_check_status"] == "unchecked"
    assert board.last_health("chat", "alert")


async def test_model_number_is_not_an_offer(env):
    board, m, static, sync = env
    cid = approved_card(board)
    queue_message(board, cid, "Sveiki, ar iPhone 13 dar parduodamas?", None, "human")
    await sync.deliver()
    assert board.get(cid)["last_offer"] is None
    m.say(board.get(cid)["chat_id"], "Taip, sutinku.")
    static.answers["seller_intent"] = ("accepted", 0.97)
    await sync.poll(force=True)
    card = board.get(cid)
    assert card["stage"] == "contacted" and card["needs_review"]  # no price agreed: you decide


async def test_not_sent_when_card_moved_on(env):
    board, m, static, sync = env
    cid = approved_card(board)
    queue_message(board, cid, "Siūlau 260 €", None, "human")
    board.move(cid, "archived", "human")
    await sync.deliver()
    row = board.db.execute("SELECT * FROM outbox WHERE kind='seller_first_message'").fetchone()
    assert row["status"] == "failed" and "card is now archived" in row["last_error"] and m.sent == []


async def test_clock_skew_never_double_sends(env):
    board, m, static, sync = env
    cid = approved_card(board)
    m.skew_ms = -60_000  # skelbiu timestamps a minute behind ours
    m.status = "delivery_unknown"
    queue_message(board, cid, "Siūlau 260 €", None, "human")
    await sync.deliver()
    assert board.get(cid)["stage"] == "contacted" and m.sent == ["Siūlau 260 €"]


def test_expired_session_signs_in_once_with_saved_login(env, tmp_path, monkeypatch):
    import asyncio

    from flipboard import settings

    monkeypatch.setenv("FLIPBOARD_SECRET_KEY_FILE", str(tmp_path / "k"))
    board, m, _, sync = env
    approved_card(board)
    settings.save_login(board.db, "skelbiu", "+37060000000", "pw")
    logged_in = {"v": False}
    logins = []

    async def inbox():
        if not logged_in["v"]:
            raise SkelbiuError("Log in to Skelbiu in the connected browser first.")
        return []

    async def login(user, pw):
        logins.append((user, pw))
        logged_in["v"] = True
        return {"action": "signed_in"}

    m.inbox, m.login = inbox, login
    asyncio.run(sync.poll(force=True))
    assert logins == [("+37060000000", "pw")]
    # Logged out again soon after: no second attempt within 6 hours.
    logged_in["v"] = False
    asyncio.run(sync.poll(force=True))
    assert len(logins) == 1


def test_failed_message_banner_disappears_once_the_card_is_archived(env):
    board, m, _, sync = env
    card_id = approved_card(board)
    m.fail = "boom"
    queue_message(board, card_id, "Labas, gal 250 €?", None, "human")
    import asyncio

    asyncio.run(sync.deliver())
    assert any("not sent" in a["text"] for a in attention(board))
    board.move(card_id, "archived", "human")
    assert not any(a["card_id"] == card_id for a in attention(board))


@pytest.mark.parametrize("sep", [" ", "\u00a0", "\u202f"])
def test_amounts_space_grouped_thousands_and_cap(sep):
    text = f"Galėčiau pasiūlyti 1{sep}200 €"
    assert amounts(text) == [1200]
    assert price_in(text, 1300) == 1200
    assert price_in(text, 300) is None  # never reinterpret a grouped price as its last three digits
    assert amounts(f"1{sep}200,50 €") == [1200.5]
    assert amounts(f"1{sep}200{sep}300 €") == [1200300]
    assert check_outgoing({"offer_cap": 300}, "buy", text)


def test_outgoing_checks_bare_amounts_next_to_euros():
    assert check_outgoing({"offer_cap": 300}, "buy", "dėl 50 €, bet 400")
    assert check_outgoing({"offer_cap": 300}, "buy", "400, nors sakiau 50 €")
    sell = {"stage": "listed", "floor_price": 340, "list_price": 400}
    assert check_outgoing(sell, "sell", "360 €, arba 300 atsiimant")


def test_grouped_numbers_preserve_unit_and_year_exclusions():
    assert amounts("iPhone 15 256 GB, 2 vnt, baterija 85%, 2021 metų") == []
    assert not check_outgoing({"offer_cap": 300}, "buy", "iPhone 15 256 GB, 2 vnt, 250 €")
    assert amounts("2 vnt") == []
    assert amounts("2021 €") == [2021]  # explicitly priced years still count


@pytest.mark.parametrize("text", ["200 zł", "200 PLN", "$200", "200 USD", "£200", "GBP 200", "200 rub",
                                  "200 ₽", "₽ 200", "zł 200", "PLN200", "200 złotych", "200 zlotych", "złotych 200"])
def test_foreign_currency_is_not_a_euro_price(text):
    assert price_in(text, 300) is None
    assert amounts(text) == []
    assert price_in(text + ", tai apie 45 €", 100) == 45


@pytest.mark.parametrize("intent", ["counter", "accepted", "question"])
async def test_foreign_currency_reply_needs_review_without_auto_send(env, intent):
    board, m, static, sync = env
    cid = approved_card(board)
    queue_message(board, cid, "Ar parduotumėte už 250 €?", None, "human")
    await sync.deliver()
    board.update(cid, {"auto_negotiate": True}, "human")
    board.update(cid, {"seller_price": 280}, "code")
    m.say(board.get(cid)["chat_id"], "Mogę za 200 zł")
    static.answers["seller_intent"] = (intent, 0.99)
    await sync.poll(force=True)
    card = board.get(cid)
    assert card["stage"] == "contacted" and card["needs_review"]
    assert "currency" in card["review_reason"]
    assert card["seller_price"] == 280 and card["agreed_price"] is None
    assert not card["auto_messages"]
    chat = board.db.execute("SELECT price, draft FROM chats WHERE card_id=?", (cid,)).fetchone()
    assert chat["price"] is None and chat["draft"] is None


@pytest.mark.parametrize("intent", ["offer", "ready_to_buy"])
async def test_foreign_currency_buyer_reply_needs_review(env, intent):
    board, m, static, sync = env
    cid = listed_card(board)
    m.add(501, 555, "sell")
    m.say(501, "400 zł")
    static.answers.update(buyer_intent=(intent, 0.99), scam_signals=("none", 0.99))
    await sync.poll(force=True)
    card = board.get(cid)
    assert card["stage"] == "listed" and card["needs_review"]
    assert "currency" in card["review_reason"] and card["last_inquiry_at"] is None
    chat = board.db.execute("SELECT price, draft FROM chats WHERE chat_id=501").fetchone()
    assert chat["price"] is None and chat["draft"] is None


@pytest.mark.parametrize("text", ["Gerai, 300 € + 20 € siuntimas",
                                  "Gerai, parduodu už 300 €, siuntimas papildomai 20 €.",
                                  "Gerai, 300 €, pristatymas 20 €", "Agreed, 300 € + delivery 20 €",
                                  "Gerai, 300 + 20 siuntimas", "Gerai, 300 €, 20 € siuntimas",
                                  "Gerai, siuntimas 20 €, prekė 300 €"])
@pytest.mark.parametrize("cap", [310, 330])
async def test_acceptance_with_shipping_respects_total_cap(env, text, cap):
    board, m, static, sync = env
    cid = approved_card(board, offer_cap=300, total_cap=cap)
    queue_message(board, cid, "Ar parduotumėte už 290 €?", None, "human")
    await sync.deliver()
    m.say(board.get(cid)["chat_id"], text)
    static.answers["seller_intent"] = ("accepted", 0.99)
    await sync.poll(force=True)
    card = board.get(cid)
    if cap < 320:
        assert card["stage"] == "contacted" and card["needs_review"]
        assert "total" in card["review_reason"]
    else:
        assert card["stage"] == "agreed" and not card["needs_review"]
        assert card["agreed_price"] == 300 and card["agreed_total"] == 320


@pytest.mark.parametrize("text", ["Gerai, 250 € arba 280 € su dėžute", "Gerai, 250 arba 280",
                                  "Gerai, 250 €, gal 280", "Gerai, 1 200 €", "Gerai, 300 € + siuntimas",
                                  "300 € + 20 € arba 30 € siuntimas", "300 € + 20 € siuntimas + pakavimas"])
async def test_unresolved_acceptance_amounts_stay_for_review(env, text):
    board, m, static, sync = env
    cid = approved_card(board)
    queue_message(board, cid, "Gal 250 €?", None, "human")
    await sync.deliver()
    m.say(board.get(cid)["chat_id"], text)
    static.answers["seller_intent"] = ("accepted", 0.99)
    await sync.poll(force=True)
    card = board.get(cid)
    assert card["stage"] == "contacted" and card["needs_review"]


@pytest.mark.parametrize("text", ["20 € siuntimas 300 € prekė", "20 € siuntimas + 300 €"])
async def test_ambiguous_shipping_label_cannot_hide_item_price(env, text):
    board, m, static, sync = env
    cid = approved_card(board, offer_cap=100, total_cap=400)
    queue_message(board, cid, "Gal 90 €?", None, "human")
    await sync.deliver()
    m.say(board.get(cid)["chat_id"], text)
    static.answers["seller_intent"] = ("accepted", 0.99)
    await sync.poll(force=True)
    card = board.get(cid)
    assert card["stage"] == "contacted" and card["needs_review"]


async def test_shipping_only_acceptance_adds_to_last_offer(env):
    board, m, static, sync = env
    cid = approved_card(board, total_cap=330)
    queue_message(board, cid, "Gal 290 €?", None, "human")
    await sync.deliver()
    m.say(board.get(cid)["chat_id"], "Gerai, siuntimas 20 €")
    static.answers["seller_intent"] = ("accepted", 0.99)
    await sync.poll(force=True)
    card = board.get(cid)
    assert card["agreed_price"] == 290 and card["agreed_total"] == 310


async def test_plain_acceptance_replaces_stale_agreement_total(env):
    board, m, static, sync = env
    cid = approved_card(board)
    queue_message(board, cid, "Gal 290 €?", None, "human")
    await sync.deliver()
    board.update(cid, {"agreed_total": 999}, "code")
    m.say(board.get(cid)["chat_id"], "Gerai, 290 €")
    static.answers["seller_intent"] = ("accepted", 0.99)
    await sync.poll(force=True)
    card = board.get(cid)
    assert card["stage"] == "agreed" and card["agreed_total"] == 290


@pytest.mark.parametrize("reply", ["Gerai. " * 44, "x" * 20, "jonas@example.com", "+370 612 34567",
                                   "/etc/flipboard/secret.key", "```private```", "Telegram", "IBAN",
                                   "Koks jūsų adresas?"])
@pytest.mark.parametrize("intent", ["counter", "question"])
async def test_rejected_auto_reply_flags_card_without_queueing(env, reply, intent):
    board, m, static, sync = env
    cid = approved_card(board)
    queue_message(board, cid, "Gal 250 €?", None, "human")
    await sync.deliver()
    board.update(cid, {"auto_negotiate": True}, "human")

    class Runner:
        async def run(self, prompt, schema):
            return {"message": reply, "needs_human": False}

    sync.runner = Runner()
    m.say(board.get(cid)["chat_id"], "Gal 300 €?" if intent == "counter" else "Ar rytoj?")
    static.answers["seller_intent"] = (intent, 0.99)
    await sync.poll(force=True)
    card = board.get(cid)
    assert card["stage"] == "negotiating" and card["needs_review"]
    assert "auto-negotiation paused" in card["review_reason"]
    assert not card["auto_messages"]
    assert board.db.execute("SELECT count(*) FROM outbox WHERE kind='chat_reply'").fetchone()[0] == 0
    assert await sync.deliver() == 0 and m.sent == ["Gal 250 €?"]


def test_human_messages_do_not_use_auto_content_restrictions(env):
    board, _, _, _ = env
    cid = approved_card(board)
    text = "Gal 250 €? Rašykite jonas@example.com, Telegram, koks jūsų adresas? " + "Gerai. " * 44
    assert queue_message(board, cid, text, None, "human")


@pytest.mark.parametrize("error, review", [(CodexError("invalid answer"), True), (RateLimited("slow down"), False)])
async def test_unclassified_reply_is_unchecked_and_retried(env, error, review):
    board, m, static, sync = env
    cid = approved_card(board)
    queue_message(board, cid, "Siūlau 260 €", None, "human")
    await sync.deliver()
    m.say(next(iter(m.chats)), "O gal 290?")
    real_apply = sync._apply_buy

    async def failing(*args):
        raise error

    sync._apply_buy = failing
    await sync.poll(force=True)
    card = board.get(cid)
    assert card["chat_check_status"] == "unchecked" and bool(card["needs_review"]) == review
    sync._apply_buy = real_apply
    await sync.poll(force=True)  # the reply was left unread, so it is classified on the next poll
    assert board.get(cid)["chat_check_status"] == "ok"
