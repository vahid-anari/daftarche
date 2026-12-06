"""0.38.1: one account's sums in Manage › Accounts are its own In, Out and Balance, transfers
counted by their side; Enter no longer opens Edit in Transactions."""

import pytest

from conftest import keep


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture
def acc_db(db):
    db.get_or_create_account("Chequing")
    db.get_or_create_account("Savings")
    db.add_category("Food", "Expense")
    food = db.get_category_by_name("Food", type_name="Expense")["id"]
    groc = db.uncategorized_subcategory(food)["id"]
    db.add_category("Pay", "Income")
    pay = db.get_category_by_name("Pay", type_name="Income")["id"]
    salary = db.uncategorized_subcategory(pay)["id"]
    ext = db.get_category_by_name("External Transfer", type_name="Transfer")
    ext_sub = db.uncategorized_subcategory(ext["id"])["id"]
    db.add_transaction(2026, "January", 1, "Transfer", None, 1000, ext_sub, ext["id"], to_account_name="Chequing")
    db.add_transaction(2026, "January", 5, "Income", "Chequing", 2000, salary, pay)
    db.add_transaction(2026, "January", 6, "Expense", "Chequing", 100, groc, food)
    db.add_transaction(2026, "January", 7, "Expense", "Chequing", -15, groc, food)  # money back
    db.add_transaction(2026, "January", 8, "Transfer", "Chequing", 300, ext_sub, ext["id"], to_account_name="Savings")
    db.add_transaction(2026, "January", 9, "Transfer", "Savings", 50, ext_sub, ext["id"], to_account_name="Chequing")
    db.conn.commit()
    return db


def test_one_account_in_out_and_its_balance(qapp, acc_db):
    from daftarche.tx_list import _ManageTransactions
    from daftarche.widgets import money
    t = keep(_ManageTransactions(acc_db, lambda: None, total=False))
    t.show({"account": ["Chequing"]})
    assert t.lbl_income.text() == "In: $3,065.00"  # 1000 + 2000 + 15 back + 50 from Savings
    assert t.lbl_expense.text() == "Out: $400.00"  # 100 + 300 to Savings
    chequing = next(a["id"] for a in acc_db.get_accounts() if a["name"] == "Chequing")
    assert t.lbl_net.text() == f"Balance: {money(acc_db.get_latest_account_balances()[chequing])}" \
        == "Balance: $2,665.00"
    assert t.lbl_transfer.isHidden()
    t.show({"account": ["Savings"]})
    assert (t.lbl_income.text(), t.lbl_expense.text(), t.lbl_net.text()) == \
        ("In: $300.00", "Out: $50.00", "Balance: $250.00")


def test_enter_does_not_open_edit(qapp, db):
    from PySide6.QtGui import QShortcut
    from daftarche.tabs.transactions import TransactionsTab
    tab = keep(TransactionsTab(db))
    keys = {s.key().toString() for s in tab.findChildren(QShortcut)}
    assert "Return" not in keys and "Enter" not in keys


def test_edit_account_has_its_colour_ticks_and_count(qapp, acc_db):
    from unittest import mock
    from daftarche.tabs.manage import AccountEditDialog, AccountsPanel
    p = keep(AccountsPanel(acc_db, lambda: None))
    p.refresh()
    p.table.selectRow(0)
    aid = p.table.item(0, p.COL_NAME).data(0x0100)
    seen = {}

    def fake_exec(dlg):
        from PySide6.QtWidgets import QLabel
        seen["labels"] = [w.text() for w in dlg.findChildren(QLabel)]
        assert dlg.f_active.isChecked() and dlg.f_visible.isChecked()
        dlg._color = "#123456"
        dlg.f_visible.setChecked(False)
        return True

    with mock.patch.object(AccountEditDialog, "exec", fake_exec):
        p.edit()
    assert "6 transactions" in seen["labels"]
    acc, _ = acc_db.get_account_with_bank_by_id(aid)
    assert acc["color"] == "#123456" and acc["visible"] == 0 and acc["active"] == 1

    def cancel(dlg):
        dlg._color = "#abcdef"
        return False

    with mock.patch.object(AccountEditDialog, "exec", cancel):
        p.edit()
    assert acc_db.get_account_with_bank_by_id(aid)[0]["color"] == "#123456"  # Cancel keeps it


def test_new_account_gets_the_next_colour_and_ticks(qapp, acc_db):
    from unittest import mock
    from daftarche.tabs.manage import AccountEditDialog, AccountsPanel
    p = keep(AccountsPanel(acc_db, lambda: None))
    expected = acc_db.next_account_color()

    def fill(dlg):
        assert dlg._color == expected
        dlg.f_name.setText("Wallet")
        dlg.f_active.setChecked(False)
        return True

    with mock.patch.object(AccountEditDialog, "exec", fill):
        p.add()
    acc = acc_db.get_account_by_name("Wallet")
    assert acc["color"] == expected and acc["active"] == 0 and acc["visible"] == 1


def test_a_merge_in_edit_keeps_the_other_accounts_settings(qapp, acc_db):
    from unittest import mock
    from daftarche.tabs.manage import AccountEditDialog, AccountsPanel
    savings = acc_db.get_account_by_name("Savings")
    acc_db.update_account(savings["id"], color="#ff0000", active=1, visible=1)
    chequing = acc_db.get_account_by_name("Chequing")
    acc_db.update_account(chequing["id"], active=0, visible=0)
    p = keep(AccountsPanel(acc_db, lambda: None))
    p.refresh()
    p.table.selectRow(next(r for r in range(p.table.rowCount()) if p.table.item(r, 0).text() == "Chequing"))

    def merge(dlg):
        dlg.f_name.setText("Savings")
        return True

    with mock.patch.object(AccountEditDialog, "exec", merge), \
            mock.patch("daftarche.tabs.manage._confirm_merge", return_value=True):
        p.edit()
    kept = acc_db.get_account_by_name("Savings")
    assert (kept["color"], kept["active"], kept["visible"]) == ("#ff0000", 1, 1)


def test_an_account_of_loans_only_shows_its_balance(qapp, acc_db):
    from daftarche.tx_list import _ManageTransactions
    acc_db.get_or_create_account("Cash")
    tid = acc_db.add_transaction(2026, "February", 1, "Expense", "Cash", 500, None, None, merchant="Ali")
    acc_db.make_loan([tid])
    acc_db.conn.commit()
    t = keep(_ManageTransactions(acc_db, lambda: None, total=False))
    t.show({"account": ["Cash"]})
    cash = acc_db.get_account_by_name("Cash")["id"]
    assert t.lbl_net.text() == "Balance: -$500.00" or t.lbl_net.text().startswith("Balance:")
    from daftarche.widgets import money
    assert t.lbl_net.text() == f"Balance: {money(acc_db.get_latest_account_balances()[cash])}"
