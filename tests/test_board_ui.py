"""Opt-in Chromium regressions against a disposable local board (no worker or messaging).

Set FLIPBOARD_UI_URL=http://127.0.0.1:8305 and FLIPBOARD_UI_DB to the copied DB served there.
PLAYWRIGHT_BROWSERS_PATH can select an existing Chromium installation.
"""

import os
from pathlib import Path
from urllib.parse import urljoin, urlparse

import pytest
from playwright.sync_api import expect, sync_playwright

from flipboard.board import Board

pytestmark = pytest.mark.skipif(not os.environ.get("FLIPBOARD_UI_URL"), reason="requires a disposable local board")


@pytest.fixture(scope="module")
def ui_data():
    url = os.environ["FLIPBOARD_UI_URL"]
    parsed = urlparse(url)
    assert parsed.hostname == "127.0.0.1" and 8300 <= parsed.port < 8400
    db = Path(os.environ["FLIPBOARD_UI_DB"]).resolve()
    assert db.is_relative_to("/tmp/flipaudit/work")
    board = Board(db)
    tab = board.create_tab("WP5 browser checks", "tech")
    ids = []
    for i in range(166):
        card, _ = board.create_card("tech", {"id": 9_000_000 + tab * 1000 + i, "url": "https://example.invalid/item",
                                             "title": f"UI card {i}", "price": 100}, tab_id=tab)
        board.db.execute("UPDATE cards SET stage=?, eval_status='done' WHERE id=?",
                         ("candidate" if i < 65 else "discarded", card["id"]))
        ids.append(card["id"])
    board.db.executemany("INSERT INTO saved_searches (section,tab_id,params,every_minutes,created_at) VALUES (?,?,?,?,?)",
                         [("tech", tab, f'{{"keywords":"UI watch {i}"}}', 30, "2026-10-25T12:00:00") for i in range(9)])
    yield {"url": url, "tab": tab, "ids": ids, "board": board}
    board.db.execute("DELETE FROM card_events WHERE card_id IN (SELECT id FROM cards WHERE tab_id=?)", (tab,))
    board.db.execute("DELETE FROM cards WHERE tab_id=?", (tab,))
    board.db.execute("DELETE FROM saved_searches WHERE tab_id=?", (tab,))
    board.db.execute("DELETE FROM tabs WHERE id=?", (tab,))
    board.db.close()


@pytest.fixture
def page(ui_data):
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(3000)
        page.route("https://**/*", lambda route: route.abort())
        page.goto(f"{ui_data['url']}/?tab={ui_data['tab']}")
        page.wait_for_function("typeof openCard === 'function'")
        yield page
        browser.close()


def test_all_cards_can_be_reached(page):
    column = page.locator('.column[data-stage="candidate"]')
    expect(column.locator(".card:visible")).to_have_count(60)
    column.get_by_role("button", name="+5 more").click()
    expect(column.locator(".card:visible")).to_have_count(65)
    discarded = page.locator(".collapsed details").filter(has=page.get_by_text("Discarded (101)", exact=True))
    discarded.locator("summary").click()
    expect(discarded).to_contain_text("Showing 100 of 101")
    expect(discarded.locator("tr:visible")).to_have_count(100)
    discarded.get_by_role("button", name="Show all").click()
    expect(discarded.locator("tr:visible")).to_have_count(101)
    expect(discarded).to_contain_text("Showing 101 of 101")


@pytest.mark.parametrize("width", [390, 768, 1440])
def test_page_width_and_watch_buttons(page, width):
    page.set_viewport_size({"width": width, "height": 900})
    assert page.evaluate("document.documentElement.scrollWidth") == width
    assert page.locator(".columns").first.evaluate("e=>e.scrollWidth > e.clientWidth")
    page.locator(".new-search summary").click()
    buttons = page.get_by_role("button", name="Remove watch")
    expect(buttons).to_have_count(9)
    for button in buttons.all():
        button.scroll_into_view_if_needed()
        assert button.evaluate("""e => { const r=e.getBoundingClientRect();
            return document.elementFromPoint(r.x+r.width/2, r.y+r.height/2) === e; }""")
    dialogs = []
    page.once("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
    buttons.last.click()
    assert dialogs == ["Remove this watch?"]
    assert page.evaluate("document.documentElement.scrollWidth") == width


def test_long_names_and_panel_content_fit_mobile(page, ui_data):
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator(".tabs .tab a").first.evaluate("e=>e.textContent='T'.repeat(300)")
    assert page.evaluate("document.documentElement.scrollWidth") == 390
    page.evaluate("id => { openCard(id); }", ui_data["ids"][0])
    page.wait_for_selector("#panel h2")
    page.locator("#panel h2").evaluate("e=>e.textContent='Title'.repeat(100)")
    page.locator("#panel p").first.evaluate("e=>e.textContent='Location'.repeat(100)")
    assert page.locator("#panel").evaluate("e=>e.scrollWidth === e.clientWidth")


def test_touch_delay_and_favicon(page):
    assert page.locator(".col-body").first.evaluate("""e => {
        const options = Sortable.get(e).options;
        return options.delay === 150 && options.delayOnTouchOnly === true;
    }""")
    href = page.locator('link[rel="icon"]').get_attribute("href")
    assert page.request.get(urljoin(page.url, href)).status == 200


def test_keyboard_cards_rows_and_focus(page):
    card = page.locator('.column[data-stage="candidate"] .card').first
    assert card.get_attribute("role") == "button"
    assert card.get_attribute("tabindex") == "0"
    card.focus()
    page.keyboard.press("Enter")
    expect(page.locator("#panel h2")).to_be_visible()
    assert page.evaluate("document.activeElement.closest('#panel') !== null")
    assert page.locator("#panel").get_attribute("role") == "dialog"
    expect(page.get_by_role("button", name="Close card")).to_be_visible()
    with page.expect_response("**/board?*"):
        page.evaluate("refreshBoard()")
    page.wait_for_timeout(100)
    page.keyboard.press("Escape")
    expect(card).to_be_focused()
    discarded = page.locator(".collapsed details").filter(has=page.get_by_text("Discarded (101)", exact=True))
    discarded.locator("summary").click()
    row = discarded.locator("tr").first
    assert row.get_attribute("role") == "button"
    row.focus()
    page.keyboard.press("Space")
    expect(page.locator("#panel h2")).to_be_visible()
    page.keyboard.press("Escape")
    expect(row).to_be_focused()


def test_board_refresh_preserves_details_expansion_and_scroll(page):
    page.locator('.column[data-stage="candidate"]').get_by_role("button", name="+5 more").click()
    page.locator(".collapsed details summary").first.click()
    page.evaluate("""() => {
        document.querySelector('.column[data-stage=candidate] .col-body').scrollTop=200;
        document.querySelector('.columns').scrollLeft=100;
    }""")
    with page.expect_response("**/board?*"):
        page.evaluate("refreshBoard()")
    page.wait_for_timeout(100)
    assert page.locator(".collapsed details").first.evaluate("e=>e.open")
    expect(page.locator('.column[data-stage="candidate"] .card:visible')).to_have_count(65)
    assert page.locator('.column[data-stage="candidate"] .col-body').evaluate("e=>e.scrollTop") == 200
    assert page.locator(".columns").first.evaluate("e=>e.scrollLeft") == 100


def test_panel_action_preserves_other_drafts_and_scroll(page):
    page.locator('.column[data-stage="candidate"] .card').first.click()
    page.wait_for_selector("#panel h2")
    message = page.locator('textarea[name="first_message"]')
    message.fill("An unsent draft")
    page.get_by_role("button", name="Add note", exact=True).scroll_into_view_if_needed()
    page.get_by_role("button", name="Add note", exact=True).locator("..").locator("textarea").fill("Saved note")
    scroll = page.locator("#panel").evaluate("e=>e.scrollTop")
    with page.expect_response("**/card/*?*"):
        page.get_by_role("button", name="Add note", exact=True).click()
    expect(message).to_have_value("An unsent draft")
    expect(page.get_by_role("button", name="Add note", exact=True).locator("..").locator("textarea")).to_have_value("")
    assert abs(page.locator("#panel").evaluate("e=>e.scrollTop") - scroll) <= 2
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.keyboard.press("Escape")
    expect(page.locator("#panel")).to_be_visible()
    expect(message).to_have_value("An unsent draft")


def test_latest_card_response_wins(page, ui_data):
    a, b = ui_data["ids"][:2]
    held = []
    page.route(f"**/card/{a}?*", lambda route: held.append(route))
    page.evaluate("id => { openCard(id); }", a)
    page.wait_for_timeout(100)
    assert held
    page.evaluate("id => { openCard(id); }", b)
    expect(page.locator("#panel h2")).to_have_text("UI card 1")
    held[0].continue_()
    page.wait_for_timeout(200)
    expect(page.locator("#panel h2")).to_have_text("UI card 1")


def test_edits_typed_while_saving_are_preserved(page, ui_data):
    card_id = ui_data["ids"][0]
    page.evaluate("id => { openCard(id); }", card_id)
    page.wait_for_selector("#panel h2")
    button = page.get_by_role("button", name="Add note", exact=True)
    note = button.locator("..").locator("textarea")
    note.fill("The submitted note")
    held = []
    page.route(f"**/card/{card_id}/note", lambda route: held.append(route))
    button.click()
    page.wait_for_timeout(100)
    assert held
    note.fill("The next note, typed while saving")
    with page.expect_response("**/card/*?*"):
        held[0].continue_()
    expect(note).to_have_value("The next note, typed while saving")
    expect(note).to_be_focused()
    expect(page.locator(".events")).to_contain_text("The submitted note")


def test_late_actions_do_not_reopen_another_card(page, ui_data):
    a, b = ui_data["ids"][:2]
    page.evaluate("id => { openCard(id); }", a)
    page.wait_for_selector("#panel h2")
    button = page.get_by_role("button", name="Add note", exact=True)
    button.locator("..").locator("textarea").fill("A delayed note")
    held = []
    page.route(f"**/card/{a}/note", lambda route: held.append(route))
    button.click()
    page.wait_for_timeout(100)
    assert held
    page.once("dialog", lambda dialog: dialog.accept())
    page.evaluate("id => { openCard(id); }", b)
    expect(page.locator("#panel h2")).to_have_text("UI card 1")
    with page.expect_response(f"**/card/{a}/note"):
        held[0].continue_()
    page.wait_for_timeout(200)
    expect(page.locator("#panel h2")).to_have_text("UI card 1")


def test_panel_reload_failure_keeps_drafts(page, ui_data):
    card_id = ui_data["ids"][0]
    page.evaluate("id => { openCard(id); }", card_id)
    page.wait_for_selector("#panel h2")
    draft = page.locator('textarea[name="first_message"]')
    draft.fill("Keep this draft")
    page.route(f"**/card/{card_id}?*", lambda route: route.abort())
    page.evaluate("id => { openCard(id); }", card_id)
    expect(page.locator("#toast")).to_contain_text("Could not reload card")
    expect(draft).to_have_value("Keep this draft")


def test_deleted_tab_refresh_navigates_home(page, ui_data):
    board = ui_data["board"]
    tab = board.create_tab("Delete while open", "tech")
    page.goto(f"{ui_data['url']}/?tab={tab}")
    board.delete_tab(tab)
    with page.expect_navigation():
        page.evaluate("refreshBoard()")
    assert page.url == ui_data["url"] + "/"


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_status_and_feedback_contrast(page, scheme):
    page.emulate_media(color_scheme=scheme)
    ratios = page.evaluate("""() => {
        const host = document.createElement('div');
        host.className='panel';
        host.innerHTML='<div class="banner red">Error</div><div class="flags"><span>Flag</span></div>' +
            '<div class="errors">Error</div><div class="statusbar"><span class="chip down">Down</span>' +
            '<span class="worker dead">Dead</span><span class="queues"><span class="bad">Queue</span></span>' +
            '<span class="chip off">Off</span><span class="chip down stale">Stale</span></div>' +
            '<button>Save</button><div class="toast bad">Error</div><span class="ok">OK</span>' +
            '<div class="card"><span class="review-reason">Review</span></div>';
        document.body.appendChild(host);
        const rgb = c => c.match(/[\\d.]+/g).map(Number).slice(0,3);
        const lum = c => rgb(c).map(v=>v/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4)
            .reduce((s,v,i)=>s+v*[.2126,.7152,.0722][i],0);
        const selectors=['.banner.red','.flags span','.errors','.chip.down','.worker.dead','.queues .bad',
            '.chip.off','.chip.stale','button','.toast.bad','.ok','.review-reason'];
        const out={};
        for (const selector of selectors) {
            const el=host.querySelector(selector), fg=lum(getComputedStyle(el).color);
            let parent=el;
            while (getComputedStyle(parent).backgroundColor === 'rgba(0, 0, 0, 0)') parent=parent.parentElement;
            const bg=lum(getComputedStyle(parent).backgroundColor);
            out[selector]=(Math.max(fg,bg)+.05)/(Math.min(fg,bg)+.05);
        }
        host.remove(); return out;
    }""")
    print(scheme, {selector: round(ratio, 2) for selector, ratio in ratios.items()})
    assert all(ratio >= 4.5 for ratio in ratios.values()), ratios
