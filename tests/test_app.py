from __future__ import annotations

import io
import json
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

import app as accounting


class FakeStorage:
	def __init__(self, filename: str, payload: bytes = b"OFX"):
		self.filename = filename
		self.payload = payload

	def save(self, destination: Path) -> None:
		destination.write_bytes(self.payload)


@pytest.fixture()
def sqlite_app(tmp_path, monkeypatch):
	monkeypatch.setattr(accounting, "INSTANCE_DIR", tmp_path / "instance")
	monkeypatch.setattr(accounting, "UPLOAD_DIR", tmp_path / "instance" / "uploads")
	monkeypatch.setattr(accounting, "SPEEDPOINT_RUNS_DIR", tmp_path / "instance" / "uploads" / "speedpoint_runs")
	monkeypatch.setattr(accounting, "DB_PATH", tmp_path / "instance" / "accounting.db")
	monkeypatch.setattr(accounting, "ACCOUNT_NAMES_PATH", tmp_path / "missing.xlsx")
	accounting.app.config.update(TESTING=True, SECRET_KEY="test-secret")
	with accounting.app.app_context():
		accounting.initialize_storage()
		yield tmp_path
		if accounting.g.get("db") is not None:
			accounting.g.db.close()
			accounting.g.pop("db", None)


def test_parse_money_is_decimal_and_rejects_non_finite_values():
	assert accounting.parse_money("-12.345") == Decimal("-12.35")
	assert accounting.parse_money("NaN") is None
	assert accounting.parse_money("Infinity") is None
	assert accounting.parse_money("-Infinity") is None


def test_postgres_money_binding_keeps_decimal(monkeypatch):
	monkeypatch.setattr(accounting, "USE_POSTGRES", True)
	assert accounting.money_for_database(Decimal("12842.69")) == Decimal("12842.69")


def test_excel_lock_files_are_skipped():
	assert accounting.is_excel_lock_file("~$Control Sheet Daily 24 NOVEMBER 2026.xlsx")
	assert not accounting.is_excel_lock_file("Control Sheet Daily 24 NOVEMBER 2026.xlsx")


def test_postgres_schema_uses_exact_money_types():
	statements = "\n".join(accounting.postgres_schema_statements())
	assert "amount_paid NUMERIC(12,2) NOT NULL" in statements
	assert "amount NUMERIC(12,2) NOT NULL" in statements


def test_resolved_staged_rows_are_not_counted_as_new_duplicates(sqlite_app):
	with accounting.app.app_context():
		account_id = accounting.execute("INSERT INTO accounts (name) VALUES (?)", ("SUPPLIER",)).lastrowid
		batch_id = accounting.execute(
			"INSERT INTO import_batches (source_folder, source_type, status) VALUES (?, ?, ?)",
			("", "eft", "open"),
		).lastrowid
		file_id = accounting.execute(
			"""
			INSERT INTO import_files (batch_id, original_filename, stored_filename, file_hash, file_date)
			VALUES (?, ?, ?, ?, ?)
			""",
			(batch_id, "statement.ofx", "stored.ofx", "resolved-row-hash", "2026-01-15"),
		).lastrowid
		accounting.execute(
			"""
			INSERT INTO staged_payments (
				batch_id, file_id, payment_date, supplier_name, supplier_key,
				amount_paid, source_sheet, source_row, source_column, account_id
			) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
			""",
			(batch_id, file_id, "2026-01-15", "SUPPLIER", "supplier", 10.00, "OFX", 1, 1, account_id),
		)
		assert accounting.existing_payment_occurrences("2026-01-15", "SUPPLIER", Decimal("10.00")) == 0


def _authenticated_client():
	accounting.AUTH_CONFIGURED = True
	client = accounting.app.test_client()
	with client.session_transaction() as session:
		session["authenticated"] = True
		session["session_version"] = accounting.SESSION_VERSION
		session["csrf_token"] = "test-token"
	return client


def test_reassign_account_transaction_updates_payment_and_linked_staged_row(sqlite_app):
	with accounting.app.app_context():
		old_account_id = accounting.execute("INSERT INTO accounts (name) VALUES (?)", ("OLD ACCOUNT",)).lastrowid
		new_account_id = accounting.execute("INSERT INTO accounts (name) VALUES (?)", ("NEW ACCOUNT",)).lastrowid
		batch_id = accounting.execute(
			"INSERT INTO import_batches (source_folder, source_type, status) VALUES (?, ?, ?)",
			("", "eft", "open"),
		).lastrowid
		file_id = accounting.execute(
			"INSERT INTO import_files (batch_id, original_filename, stored_filename, file_hash, file_date) VALUES (?, ?, ?, ?, ?)",
			(batch_id, "statement.ofx", "stored.ofx", "reassign-hash", "2026-01-15"),
		).lastrowid
		staged_id = accounting.execute(
			"""INSERT INTO staged_payments (batch_id, file_id, payment_date, supplier_name, supplier_key,
			amount_paid, source_sheet, source_row, source_column, account_id)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
			(batch_id, file_id, "2026-01-15", "SUPPLIER", "supplier", 10.00, "OFX", 1, 1, old_account_id),
		).lastrowid
		payment_id = accounting.execute(
			"""INSERT INTO payments (payment_date, supplier_name, amount_paid, account_id,
			source_file_name, source_file_hash, source_sheet, source_row, source_column)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
			("2026-01-15", "SUPPLIER", 10.00, old_account_id, "statement.ofx", "reassign-hash", "OFX", 1, 1),
		).lastrowid

	client = _authenticated_client()
	response = client.post(
		f"/accounts/{old_account_id}/transactions/{payment_id}/reassign",
		data={"csrf_token": "test-token", "target_account_id": new_account_id, "month": "2026-01", "source": "all"},
	)
	assert response.status_code == 302

	with accounting.app.app_context():
		assert accounting.query_one("SELECT account_id FROM payments WHERE id = ?", (payment_id,))["account_id"] == new_account_id
		assert accounting.query_one("SELECT account_id FROM staged_payments WHERE id = ?", (staged_id,))["account_id"] == new_account_id


def test_reassign_manual_payment_does_not_match_staged_row(sqlite_app):
	with accounting.app.app_context():
		old_account_id = accounting.execute("INSERT INTO accounts (name) VALUES (?)", ("MANUAL OLD",)).lastrowid
		new_account_id = accounting.execute("INSERT INTO accounts (name) VALUES (?)", ("MANUAL NEW",)).lastrowid
		batch_id = accounting.execute(
			"INSERT INTO import_batches (source_folder, source_type, status) VALUES (?, ?, ?)",
			("", "eft", "open"),
		).lastrowid
		file_id = accounting.execute(
			"INSERT INTO import_files (batch_id, original_filename, stored_filename, file_hash, file_date) VALUES (?, ?, ?, ?, ?)",
			(batch_id, "other.ofx", "other.ofx", "other-hash", "2026-01-15"),
		).lastrowid
		staged_id = accounting.execute(
			"""INSERT INTO staged_payments (batch_id, file_id, payment_date, supplier_name, supplier_key,
			amount_paid, source_sheet, source_row, source_column, account_id)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
			(batch_id, file_id, "2026-01-15", "OTHER", "other", 5.00, "OFX", 1, 1, old_account_id),
		).lastrowid
		payment_id = accounting.execute(
			"""INSERT INTO payments (payment_date, supplier_name, amount_paid, account_id,
			source_file_name, source_file_hash, source_sheet, source_row, source_column)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
			("2026-01-15", "MANUAL", 8.00, old_account_id, "Manual", "", "", 0, 0),
		).lastrowid

	client = _authenticated_client()
	response = client.post(
		f"/accounts/{old_account_id}/transactions/{payment_id}/reassign",
		data={"csrf_token": "test-token", "target_account_id": new_account_id, "month": "2026-01", "source": "all"},
	)
	assert response.status_code == 302

	with accounting.app.app_context():
		assert accounting.query_one("SELECT account_id FROM payments WHERE id = ?", (payment_id,))["account_id"] == new_account_id
		assert accounting.query_one("SELECT account_id FROM staged_payments WHERE id = ?", (staged_id,))["account_id"] == old_account_id


def test_supplier_rule_can_be_deleted_by_unique_id(sqlite_app):
	with accounting.app.app_context():
		account_id = accounting.execute("INSERT INTO accounts (name) VALUES (?)", ("RULE ACCOUNT",)).lastrowid
		rule_id = accounting.execute(
		"INSERT INTO supplier_rules (supplier_key, supplier_name, account_id) VALUES (?, ?, ?)",
		("supplier", "Supplier", account_id),
		).lastrowid

	client = _authenticated_client()
	response = client.post(
		"/settings",
		data={"csrf_token": "test-token", "action": "delete_supplier_rule", "rule_id": rule_id},
	)
	assert response.status_code == 302

	with accounting.app.app_context():
		assert accounting.query_one("SELECT id FROM supplier_rules WHERE id = ?", (rule_id,)) is None
		assert accounting.query_one("SELECT id FROM accounts WHERE id = ?", (account_id,)) is not None


def test_fixed_entry_date_validation():
	assert accounting.valid_entry_date("2026-02-28") == "2026-02-28"
	assert accounting.valid_entry_date("2026-02-29") is None
	assert accounting.valid_entry_date("not-a-date") is None


def test_identical_occurrences_in_one_ofx_file_are_retained(sqlite_app, monkeypatch):
	transactions = [
		{"index": 1, "fitid": "A", "description": "SUPPLIER", "amount": Decimal("10.00"), "payment_date": "2026-01-15"},
		{"index": 2, "fitid": "B", "description": "SUPPLIER", "amount": Decimal("10.00"), "payment_date": "2026-01-15"},
	]
	monkeypatch.setattr(accounting, "parse_ofx_transactions", lambda path: transactions)
	with accounting.app.app_context():
		batch_id = accounting.execute(
			"INSERT INTO import_batches (source_folder, source_type, status) VALUES (?, ?, ?)",
			("", "eft", "open"),
		).lastrowid
		file_id, staged_rows, duplicate = accounting.stage_ofx_file(
			batch_id, FakeStorage("statement.ofx"), "statement.ofx"
		)
		assert file_id is not None
		assert staged_rows == 2
		assert duplicate is False
		assert accounting.query_one("SELECT COUNT(*) AS count FROM staged_payments")["count"] == 2


def test_cross_file_occurrence_counts_still_deduplicate_overlapping_exports(sqlite_app, monkeypatch):
	one = [{"index": 1, "description": "SUPPLIER", "amount": Decimal("10.00"), "payment_date": "2026-01-15"}]
	two = [
		{"index": 1, "description": "SUPPLIER", "amount": Decimal("10.00"), "payment_date": "2026-01-15"},
		{"index": 2, "description": "SUPPLIER", "amount": Decimal("10.00"), "payment_date": "2026-01-15"},
	]
	transaction_sets = iter([one, two])
	monkeypatch.setattr(accounting, "parse_ofx_transactions", lambda path: next(transaction_sets))
	with accounting.app.app_context():
		batch_id = accounting.execute(
			"INSERT INTO import_batches (source_folder, source_type, status) VALUES (?, ?, ?)",
			("", "eft", "open"),
		).lastrowid
		accounting.stage_ofx_file(batch_id, FakeStorage("first.ofx", b"one"), "first.ofx")
		_, staged_rows, _ = accounting.stage_ofx_file(batch_id, FakeStorage("second.ofx", b"two"), "second.ofx")
		assert staged_rows == 1
		assert accounting.query_one("SELECT COUNT(*) AS count FROM staged_payments")["count"] == 2


def test_failed_workbook_parse_rolls_back_database_and_file(sqlite_app, monkeypatch):
	payload = io.BytesIO()
	with zipfile.ZipFile(payload, "w") as archive:
		archive.writestr("[Content_Types].xml", "not-a-workbook")
	monkeypatch.setattr(
		accounting,
		"load_workbook",
		lambda *args, **kwargs: (_ for _ in ()).throw(accounting.InvalidFileException("bad workbook")),
	)
	with accounting.app.app_context():
		batch_id = accounting.execute(
			"INSERT INTO import_batches (source_folder, source_type, status) VALUES (?, ?, ?)",
			("", "cash", "open"),
		).lastrowid
		with pytest.raises(accounting.UploadProcessingError):
			accounting.stage_workbook(
				batch_id,
				FakeStorage("01 January 2026.xlsx", payload.getvalue()),
				"01 January 2026.xlsx",
				"2026-01-01",
			)
		assert accounting.query_one("SELECT COUNT(*) AS count FROM import_files")["count"] == 0
		assert not list(accounting.UPLOAD_DIR.glob("*.xlsx"))


def test_manifest_rejects_path_traversal(sqlite_app):
	accounting.SPEEDPOINT_RUNS_DIR.mkdir(parents=True, exist_ok=True)
	assert accounting.load_speedpoint_manifest("../secret") is None


def test_negative_fixed_amount_is_preserved():
	assert accounting.parse_money("-25.50") == Decimal("-25.50")


def test_negative_fixed_amount_contributes_to_report_adjustments(monkeypatch):
	monkeypatch.setattr(accounting, "report_linked_amounts_for_month", lambda month: {"cost_of_sale_fuel": Decimal("100.00")})
	monkeypatch.setattr(
		accounting,
		"report_fixed_amounts_for_month",
		lambda month: {"rent": Decimal("-25.00"), "water": Decimal("0.00"), "training": Decimal("0.00")},
	)
	totals = accounting.report_totals_for_month("2026-01")
	assert totals["rent"] == Decimal("-25.00")
	assert totals["cost_of_sale_fuel"] == Decimal("125.00")

	def test_client_ip_respects_trusted_proxy_ips(monkeypatch):
		monkeypatch.delenv("TRUSTED_PROXY_IPS", raising=False)
		with accounting.app.test_request_context(
			"/login",
			environ_base={"REMOTE_ADDR": "172.18.0.2"},
			headers={"X-Forwarded-For": "203.0.113.50"},
		):
			assert accounting._client_ip() == "172.18.0.2"

		monkeypatch.setenv("TRUSTED_PROXY_IPS", "172.18.0.0/16")
		with accounting.app.test_request_context(
			"/login",
			environ_base={"REMOTE_ADDR": "172.18.0.2"},
			headers={"X-Forwarded-For": "198.51.100.9, 203.0.113.50, 172.18.0.3"},
		):
			assert accounting._client_ip() == "203.0.113.50"

		with accounting.app.test_request_context(
			"/login",
			environ_base={"REMOTE_ADDR": "192.0.2.10"},
			headers={"X-Forwarded-For": "203.0.113.50"},
		):
			assert accounting._client_ip() == "192.0.2.10"

def test_postgres_insert_helper_skips_tables_without_id(monkeypatch):
    monkeypatch.setattr(accounting, "USE_POSTGRES", True)
    assert (
        accounting._postgre_insert_with_returning(
            """
            INSERT INTO login_attempts (attempt_key, window_started, failures, block_until)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (attempt_key) DO UPDATE SET failures = excluded.failures
            """
        )
        is False
    )
    assert (
        accounting._postgre_insert_with_returning(
            "INSERT INTO import_batches (source_folder, source_type, status) VALUES (?, ?, ?)"
        )
        is True
    )
