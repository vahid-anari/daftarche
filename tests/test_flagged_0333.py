"""0.33.3: 🚩 merchants to look at again while tidying up (kept in the settings, not the data)."""

from unittest import mock

import pytest
from PySide6.QtCore import Qt

from conftest import keep


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _fresh_settings():
    from daftarche.style import get_settings
    from daftarche.tabs.manage import MerchantsPanel
    s = get_settings()
    before = s._data.pop(MerchantsPanel.FLAG_KEY, None)
    with mock.patch.object(s, "save"):
        yield
    s._data.pop(MerchantsPanel.FLAG_KEY, None)
    if before is not None:
        s._data[MerchantsPanel.FLAG_KEY] = before


@pytest.fixture
def shops(db):
    db.get_or_create_account("Card")
    uc, us = db.get_uncategorized_ids()
    for name in ("Amazon", "Bakery", "Cafe"):
        db.add_transaction(2026, "May", 1, "Expense", "Card", 10, us, uc, name=name.upper(), merchant=name)
    db.add_transaction(2026, "May", 2, "Expense", "Card", 5, us, uc, name="NONE")
    db.conn.commit()
    return db


def panel(db):
    from daftarche.tabs.manage import ManageDialog
    return keep(ManageDialog(db, lambda: None)).merchants_panel


def row_of(m, name):
    return next(r for r in range(m.table.rowCount()) if m.table.item(r, m.COL_NAME).text() == name)


def shown(m):
    return [m.table.item(r, m.COL_NAME).text() for r in range(m.table.rowCount()) if not m.table.isRowHidden(r)]


def test_tick_untick_and_only_those(qapp, shops):
    from daftarche.style import get_settings
    m = panel(shops)
    assert not m.table.item(row_of(m, "(no merchant)"), m.COL_FLAG).flags() & Qt.ItemIsUserCheckable
    m.table.item(row_of(m, "Cafe"), m.COL_FLAG).setCheckState(Qt.Checked)
    m.table.item(row_of(m, "Amazon"), m.COL_FLAG).setCheckState(Qt.Checked)
    assert get_settings().get(m.FLAG_KEY) == ["Amazon", "Cafe"] and m.totals.item(0, m.COL_FLAG).text() == "2"
    m.show_flagged.setChecked(True)
    assert shown(m) == ["Amazon", "Cafe"]
    m.find.setText("caf")
    assert shown(m) == ["Cafe"]
    m.find.clear()
    m.table.item(row_of(m, "Amazon"), m.COL_FLAG).setCheckState(Qt.Unchecked)  # done with it
    assert shown(m) == ["Cafe"] and get_settings().get(m.FLAG_KEY) == ["Cafe"]
    m.show_flagged.setChecked(False)
    assert len(shown(m)) == 4


def test_kept_after_a_refresh_and_sorted_first(qapp, shops):
    m = panel(shops)
    m.table.item(row_of(m, "Cafe"), m.COL_FLAG).setCheckState(Qt.Checked)
    m.refresh()
    assert m.table.item(row_of(m, "Cafe"), m.COL_FLAG).checkState() == Qt.Checked
    m.table.sortByColumn(m.COL_FLAG, Qt.AscendingOrder)
    assert m.table.item(0, m.COL_NAME).text() == "Cafe"
    assert m.table.item(m.table.rowCount() - 1, m.COL_NAME).text() == "(no merchant)"  # always last


def test_rename_keeps_the_tick_and_delete_drops_it(qapp, shops):
    from daftarche.style import get_settings
    m = panel(shops)
    m.table.item(row_of(m, "Cafe"), m.COL_FLAG).setCheckState(Qt.Checked)
    m.table.item(row_of(m, "Bakery"), m.COL_FLAG).setCheckState(Qt.Checked)
    m.select("Cafe")
    with mock.patch("daftarche.tabs.manage.QInputDialog.getText", return_value=("Coffee House", True)):
        m.rename()
    m.refresh()
    assert get_settings().get(m.FLAG_KEY) == ["Bakery", "Coffee House"]
    assert m.table.item(row_of(m, "Coffee House"), m.COL_FLAG).checkState() == Qt.Checked
    m.select("Bakery")
    with mock.patch("daftarche.tabs.manage.QMessageBox.question", return_value=mock.ANY) as ask:
        from PySide6.QtWidgets import QMessageBox
        ask.return_value = QMessageBox.Yes
        m.delete()
    assert get_settings().get(m.FLAG_KEY) == ["Coffee House"]


def test_right_click_ticks_it(qapp, shops):
    m = panel(shops)
    m.select("Amazon")
    m._toggle_flag()
    assert m.table.item(row_of(m, "Amazon"), m.COL_FLAG).checkState() == Qt.Checked and m._is_flagged()
    m._toggle_flag()
    assert not m._is_flagged()


# ── a rule's transactions ────────────────────────────────────────────────────
@pytest.fixture
def ruled(db):
    db.get_or_create_account("Card")
    db.get_or_create_account("Bank")
    uc, us = db.get_uncategorized_ids()
    add = lambda name, merchant, account="Card": db.add_transaction(  # noqa: E731
        2026, "May", 1, "Expense", account, 10, us, uc, name=name, merchant=merchant)
    ids = {"mkt": add("AMAZON MKTP 1", "Amazon"), "prime": add("AMAZON PRIME", "Amazon"),
           "audible": add("AMAZON AUDIBLE", "Audible"), "bank": add("AMAZON MKTP 2", "Amazon", "Bank"),
           "other": add("BAKERY", "Bakery")}
    db.add_category("Shopping", "Expense")
    shopping = db.get_category_by_name("Shopping", type_name="Expense")["id"]
    db.update_transaction(ids["prime"], category_id=shopping,
                          subcategory_id=db.uncategorized_subcategory(shopping)["id"])  # for Used in
    for name, accounts in (("AMAZON", None), ("AMAZON PRIME", None), ("AMAZON", ["Bank"])):
        db.save_mapping("Expense", accounts, name=name, subcategory_id=us, category_id=uc, merchant="Amazon")
    db.conn.commit()
    rules = {(r["name"], tuple(r["accounts"])): r["id"] for r in db.get_rules("Amazon")}
    return db, ids, rules


def test_a_rules_transactions_are_those_it_wins_now(ruled):
    db, ids, rules = ruled
    general = rules[("AMAZON", ())]
    assert sorted(db.rule_transaction_ids([general])) == sorted([ids["mkt"], ids["audible"]])  # Audible too
    assert db.rule_transaction_ids([rules[("AMAZON PRIME", ())]]) == [ids["prime"]]  # more text: it wins
    assert db.rule_transaction_ids([rules[("AMAZON", ("Bank",))]]) == [ids["bank"]]  # fewer accounts: it wins
    assert db.rule_transaction_ids([]) == []


def test_selecting_a_rule_shows_its_transactions_and_the_merchant_again_all(qapp, ruled):
    from daftarche.style import get_settings
    from daftarche.tx_list import SHOW_KEY
    db, ids, rules = ruled
    get_settings()._data[SHOW_KEY] = True
    m = panel(db)
    m.select("Amazon")
    names = lambda: sorted(r["name"] for r in m.lines.tx.model._rows)  # noqa: E731
    assert len(names()) == 3
    row = next(r for r in range(m.rules.rowCount())
               if m.rules.item(r, 0).data(Qt.UserRole)["id"] == rules[("AMAZON", ())])
    m.rules.selectRow(row)
    assert names() == ["AMAZON AUDIBLE", "AMAZON MKTP 1"] and m.lines.title.text().startswith("Amazon · rule")
    assert not m.lines.btn_all.isHidden()
    m.refresh()  # after an edit: still that rule
    assert names() == ["AMAZON AUDIBLE", "AMAZON MKTP 1"]
    assert m.used.rowCount()
    m.used.selectRow(0)  # one filter at a time
    assert not m.rules.selectionModel().hasSelection()
    m.rules.selectRow(row)
    assert not m.used.selectionModel().hasSelection()
    m.table.cellClicked.emit(row_of(m, "Amazon"), m.COL_NAME)  # the merchant again: all of its
    assert len(names()) == 3 and not m.rules.selectionModel().hasSelection() and m.lines.btn_all.isHidden()
    m.rules.selectRow(row)
    m.lines.btn_all.click()
    assert len(names()) == 3


def test_each_rule_counts_its_transactions_and_the_line_compares(qapp, ruled):
    db, ids, rules = ruled
    uc, us = db.get_uncategorized_ids()
    db.add_transaction(2026, "May", 3, "Expense", "Card", 5, us, uc, name="GIFT CARD", merchant="Amazon")  # by hand
    db.conn.commit()
    counts, line = db.merchant_rule_counts("Amazon")
    assert counts == {rules[("AMAZON", ())]: 2, rules[("AMAZON PRIME", ())]: 1, rules[("AMAZON", ("Bank",))]: 1}
    assert line == {"total": 4, "from_rules": 3, "none": 1, "other_rule": 0, "elsewhere": 1}  # Audible
    m = panel(db)
    m.select("Amazon")
    assert sorted(m.rules.item(r, m.R_TX).text() for r in range(m.rules.rowCount())) == ["1", "1", "2"]
    assert m.rules_count.text() == ("3 of its 4 transactions come from these rules · 1 from no rule (set by hand)"
                                    " · 1 more have another merchant now")


# ── 0.38.1: Show ▾ instead of the two buttons; ＋ New Merchant ─────────────────
def test_show_menu_ticks_narrow_the_list_together(qapp, shops):
    uc, us = shops.get_uncategorized_ids()
    shops.save_mapping("Expense", None, name="DELI", subcategory_id=us, category_id=uc, merchant="Deli")
    shops.set_logo("Amazon", b"\x89PNG fake", "test")
    shops.set_person("Bakery")
    shops.conn.commit()
    m = panel(shops)
    assert m.btn_show.text() == "Show  ▾"
    m.show_no_logo.setChecked(True)  # shops only: Bakery is a person, Amazon has one
    assert shown(m) == ["Cafe", "Deli"] and m.btn_show.text() == "Show · 1  ▾"
    assert not m.show_people.isEnabled()  # people have 👤: the two together show nothing
    m.show_no_tx.setChecked(True)
    assert shown(m) == ["Deli"]
    m._untick_shows()
    assert len(shown(m)) == 5 and m.btn_show.text() == "Show  ▾" and m.show_people.isEnabled()
    m.show_no_rules.setChecked(True)
    assert "Deli" not in shown(m) and "Amazon" in shown(m)
    m._untick_shows()
    m.show_people.setChecked(True)
    assert shown(m) == ["Bakery"]


def test_toolbar_has_new_edit_delete_and_show(qapp, shops):
    m = panel(shops)
    assert [b.toolTip() for b in m._merchant_btns] == \
        ["New Merchant (with its first rule)", "Edit Merchant (name and logo)", "Delete Merchant"]


def test_the_line_beside_the_merchants_can_be_dragged(qapp, shops):
    from PySide6.QtWidgets import QSplitter
    from daftarche.tabs.manage import ManageDialog
    dlg = keep(ManageDialog(shops, lambda: None))
    m = dlg.merchants_panel
    dlg.tabs.setCurrentWidget(m)
    dlg.resize(1400, 800)
    dlg.show()
    qapp.processEvents()
    assert isinstance(m.side, QSplitter) and m.side.widget(0) is m._left
    fitted = m.side.sizes()[0]
    m.side.setSizes([fitted + 150, sum(m.side.sizes()) - fitted - 150])
    m.side.splitterMoved.emit(fitted + 150, 1)  # as a drag says it
    m.refresh()
    qapp.processEvents()
    assert m.side.sizes()[0] == fitted + 150  # a refresh keeps where it was dragged
    dlg.resize(1700, 800)
    qapp.processEvents()
    assert m.side.sizes()[0] == fitted + 150  # a bigger window widens the rules, not the list


def test_selecting_a_merchant_hidden_by_show_shows_it(qapp, shops):
    m = panel(shops)
    m.show_flagged.setChecked(True)  # none flagged: nothing shown
    m.select("Cafe")
    assert "Cafe" in shown(m) and not m.show_flagged.isChecked() and m._selected()["merchant"] == "Cafe"


def test_the_totals_line_scrolls_sideways_with_the_list(qapp, shops):
    from daftarche.tabs.manage import ManageDialog
    dlg = keep(ManageDialog(shops, lambda: None))
    m = dlg.merchants_panel
    dlg.tabs.setCurrentWidget(m)
    dlg.resize(1400, 700)
    dlg.show()
    qapp.processEvents()
    m.side.setSizes([200, 1200])  # the list dragged narrower than its columns
    qapp.processEvents()
    assert not m.side_bar.isHidden() and m.side_bar.maximum() > 0  # one bar, under the totals line
    m.side_bar.setValue(m.side_bar.maximum())
    qapp.processEvents()
    assert m.table.horizontalScrollBar().value() == m.totals.horizontalScrollBar().value() == m.side_bar.maximum()
    m.side.setSizes([900, 500])  # wide enough again: no bar
    qapp.processEvents()
    assert m.side_bar.isHidden()


def test_show_rules_without_a_category(qapp, shops):
    uc, us = shops.get_uncategorized_ids()
    shops.add_category("Food", "Expense")
    food = shops.get_category_by_name("Food", type_name="Expense")["id"]
    sub = shops.uncategorized_subcategory(food)["id"]
    shops.save_mapping("Expense", None, name="AMAZON", subcategory_id=us, category_id=uc, merchant="Amazon")
    shops.save_mapping("Expense", None, name="CAFE", subcategory_id=sub, category_id=food, merchant="Cafe")
    shops.save_mapping("Expense", None, name="BAKERY X", subcategory_id=sub, category_id=food, merchant="Bakery")
    shops.save_mapping("Expense", None, name="BAKERY", merchant="Bakery")  # sets the merchant only
    shops.conn.commit()
    m = panel(shops)
    m.show_rule_no_cat.setChecked(True)
    assert shown(m) == ["Amazon", "Bakery"]


def test_the_show_panel_has_room_for_every_line(qapp, shops):
    from PySide6.QtWidgets import QPushButton
    m = panel(shops)
    m.show()
    m.btn_show.click()
    qapp.processEvents()
    p = m._show_panel
    assert p.isVisible()
    every = next(b for b in p.findChildren(QPushButton) if b.text() == "Show all")
    for w in m._shows + [every]:  # nothing cut off
        assert w.geometry().bottom() < p.height() and w.sizeHint().width() <= p.width()
    m.show_flagged.click()
    assert p.isVisible()  # stays open while ticking
    every.click()
    assert not m.show_flagged.isChecked()
    p.close()
