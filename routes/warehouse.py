import json
import math
import re
import secrets
import unicodedata
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from io import BytesIO
from zipfile import BadZipFile

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.security import check_password_hash, generate_password_hash

from models import Invoice, InvoiceItem, Purchase, PurchaseItem, User, db


warehouse_bp = Blueprint('warehouse', __name__, url_prefix='/warehouse')

IMPORT_HEADERS = {
	'رقم الكرتونة': 'carton_number',
	'اسم الصنف': 'item_name',
	'كمية الكرتونة': 'carton_quantity',
	'رصيد اول المده': 'opening_quantity',
	'السعر': 'unit_price',
}


def _normalize_excel_header(value):
	text = unicodedata.normalize('NFKC', str(value or '')).strip()
	text = re.sub(r'\s+', ' ', text)
	return text.translate(str.maketrans({'أ': 'ا', 'إ': 'ا', 'آ': 'ا', 'ة': 'ه', 'ى': 'ي'}))


def _excel_carton_number(cell):
	value = cell.value
	if value is None or isinstance(value, bool):
		return None
	if isinstance(value, str):
		return value.strip() or None
	try:
		number = Decimal(str(value))
		if not number.is_finite() or number != number.to_integral_value():
			return None
		text = str(int(number))
		if re.fullmatch(r'0+', cell.number_format or ''):
			text = text.zfill(len(cell.number_format))
		return text
	except (InvalidOperation, ValueError, TypeError):
		return None


def _excel_number(value, integer=False):
	if value is None or isinstance(value, bool):
		return None
	try:
		number = Decimal(str(value).strip().replace(',', '').replace('٬', ''))
		if not number.is_finite() or number < 0:
			return None
		if integer and number != number.to_integral_value():
			return None
		return int(number) if integer else float(number)
	except (InvalidOperation, ValueError, TypeError):
		return None


def _parse_warehouse_workbook(file_storage):
	workbook = load_workbook(file_storage, read_only=True, data_only=True)
	try:
		worksheet = workbook.active
		first_row = next(worksheet.iter_rows(min_row=1, max_row=1), ())
		header_positions = {}
		for index, cell in enumerate(first_row):
			header = _normalize_excel_header(cell.value)
			for expected, field in IMPORT_HEADERS.items():
				if header == _normalize_excel_header(expected):
					header_positions[field] = index
					break

		missing_headers = [header for header, field in IMPORT_HEADERS.items() if field not in header_positions]
		if missing_headers:
			return [], [], missing_headers

		seen_codes = set()
		products = []
		skipped_rows = []
		for row_number, cells in enumerate(worksheet.iter_rows(min_row=2), start=2):
			if not any(cell.value is not None and str(cell.value).strip() for cell in cells):
				continue

			values = {
				field: cells[index] if index < len(cells) else None
				for field, index in header_positions.items()
			}
			carton_number = _excel_carton_number(values['carton_number'])
			item_name = str(values['item_name'].value or '').strip() if values['item_name'] else ''
			carton_quantity = _excel_number(values['carton_quantity'].value if values['carton_quantity'] else None, integer=True)
			opening_quantity = _excel_number(values['opening_quantity'].value if values['opening_quantity'] else None)
			unit_price = _excel_number(values['unit_price'].value if values['unit_price'] else None)

			reasons = []
			if not carton_number:
				reasons.append('رقم الكرتونة مفقود أو غير صالح')
			elif len(carton_number) > 120:
				reasons.append('رقم الكرتونة أطول من المسموح')
			if not item_name:
				reasons.append('اسم الصنف مفقود')
			elif len(item_name) > 300:
				reasons.append('اسم الصنف أطول من المسموح')
			if carton_quantity is None or carton_quantity <= 0:
				reasons.append('كمية الكرتونة يجب أن تكون عددًا صحيحًا أكبر من صفر')
			if opening_quantity is None:
				reasons.append('رصيد أول المدة مفقود أو غير صالح')
			if unit_price is None:
				reasons.append('السعر مفقود أو غير صالح')
			if carton_number and carton_number in seen_codes:
				reasons.append('رقم الكرتونة مكرر في هذا الملف')

			if reasons:
				skipped_rows.append({'row': row_number, 'reason': '؛ '.join(reasons)})
				continue

			seen_codes.add(carton_number)
			products.append({
				'row': row_number,
				'carton_number': carton_number,
				'item_name': item_name,
				'carton_quantity': carton_quantity,
				'opening_quantity': opening_quantity,
				'unit_price': unit_price,
			})
		return products, skipped_rows, []
	finally:
		workbook.close()

class WarehouseUser(db.Model):
	__tablename__ = 'warehouse_users'

	id = db.Column(db.Integer, primary_key=True)
	username = db.Column(db.String(80), unique=True, nullable=False)
	password_hash = db.Column(db.String(256), nullable=False)
	full_name = db.Column(db.String(200))
	is_admin = db.Column(db.Boolean, default=False, nullable=False)
	is_active = db.Column(db.Boolean, default=True, nullable=False)
	created_at = db.Column(db.DateTime, default=datetime.utcnow)
	last_login = db.Column(db.DateTime)
	account_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), unique=True)

	def set_password(self, password):
		self.password_hash = generate_password_hash(password)

	def check_password(self, password):
		return check_password_hash(self.password_hash, password)


class Warehouse(db.Model):
	__tablename__ = 'warehouses'

	id = db.Column(db.Integer, primary_key=True)
	name = db.Column(db.String(160), unique=True, nullable=False)
	location = db.Column(db.String(240))
	notes = db.Column(db.Text)
	is_active = db.Column(db.Boolean, default=True, nullable=False)
	created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
	stocks = db.relationship('WarehouseStock', backref='warehouse', lazy=True)


class WarehouseAccess(db.Model):
	__tablename__ = 'warehouse_access'
	__table_args__ = (db.UniqueConstraint('user_id', 'warehouse_id', name='uq_warehouse_access_user_warehouse'),)

	id = db.Column(db.Integer, primary_key=True)
	user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
	warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouses.id'), nullable=False)


class WarehouseProduct(db.Model):
	__tablename__ = 'warehouse_products'
	__table_args__ = (
		db.UniqueConstraint('warehouse_id', 'carton_number', name='uq_warehouse_product_warehouse_carton'),
	)

	id = db.Column(db.Integer, primary_key=True)
	warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouses.id'), nullable=True)
	carton_number = db.Column(db.String(120), nullable=False)
	item_name = db.Column(db.String(300), nullable=False)
	carton_quantity = db.Column(db.Integer, nullable=False)
	unit_price = db.Column(db.Float, nullable=False, default=0)
	created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
	updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
	stocks = db.relationship('WarehouseStock', backref='product', lazy=True)


class WarehouseStock(db.Model):
	__tablename__ = 'warehouse_stocks'
	__table_args__ = (db.UniqueConstraint('warehouse_id', 'product_id', name='uq_warehouse_stock_product'),)

	id = db.Column(db.Integer, primary_key=True)
	warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouses.id'), nullable=False)
	product_id = db.Column(db.Integer, db.ForeignKey('warehouse_products.id'), nullable=False)
	quantity = db.Column(db.Float, nullable=False, default=0)
	updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class WarehouseStockMovement(db.Model):
	__tablename__ = 'warehouse_stock_movements'

	id = db.Column(db.Integer, primary_key=True)
	warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouses.id'), nullable=False)
	product_id = db.Column(db.Integer, db.ForeignKey('warehouse_products.id'), nullable=False)
	warehouse_user_id = db.Column(db.Integer, db.ForeignKey('warehouse_users.id'), nullable=True)
	quantity_delta = db.Column(db.Float, nullable=False)
	movement_type = db.Column(db.String(40), nullable=False)
	note = db.Column(db.Text)
	reference_type = db.Column(db.String(40))
	reference_id = db.Column(db.Integer)
	account_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
	created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
	warehouse = db.relationship('Warehouse')
	product = db.relationship('WarehouseProduct')
	warehouse_user = db.relationship('WarehouseUser')
	account_user = db.relationship('User')


class WarehousePurchaseReceipt(db.Model):
	__tablename__ = 'warehouse_purchase_receipts'

	id = db.Column(db.Integer, primary_key=True)
	purchase_id = db.Column(db.Integer, db.ForeignKey('purchases.id'), unique=True, nullable=False)
	warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouses.id'), nullable=False)
	warehouse_user_id = db.Column(db.Integer, db.ForeignKey('warehouse_users.id'), nullable=True)
	created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
	purchase = db.relationship('Purchase')
	warehouse = db.relationship('Warehouse')
	warehouse_user = db.relationship('WarehouseUser')


class WarehousePurchaseLine(db.Model):
	__tablename__ = 'warehouse_purchase_lines'

	id = db.Column(db.Integer, primary_key=True)
	purchase_id = db.Column(db.Integer, db.ForeignKey('purchases.id'), nullable=False)
	purchase_item_id = db.Column(db.Integer, db.ForeignKey('purchase_items.id'), unique=True, nullable=False)
	warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouses.id'), nullable=False)
	product_id = db.Column(db.Integer, db.ForeignKey('warehouse_products.id'), nullable=False)
	quantity = db.Column(db.Float, nullable=False)
	purchase_item = db.relationship('PurchaseItem')
	warehouse = db.relationship('Warehouse')
	product = db.relationship('WarehouseProduct')


class WarehouseImportReport(db.Model):
	__tablename__ = 'warehouse_import_reports'

	id = db.Column(db.Integer, primary_key=True)
	warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouses.id'), nullable=False)
	warehouse_user_id = db.Column(db.Integer, db.ForeignKey('warehouse_users.id'), nullable=False)
	filename = db.Column(db.String(255), nullable=False)
	imported_count = db.Column(db.Integer, nullable=False, default=0)
	skipped_rows = db.Column(db.Text, nullable=False, default='[]')
	created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
	warehouse = db.relationship('Warehouse')
	warehouse_user = db.relationship('WarehouseUser')


class WarehouseTransfer(db.Model):
	__tablename__ = 'warehouse_transfers'

	id = db.Column(db.Integer, primary_key=True)
	transfer_number = db.Column(db.String(50), unique=True, nullable=False)
	from_warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouses.id'), nullable=False)
	to_warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouses.id'), nullable=False)
	warehouse_user_id = db.Column(db.Integer, db.ForeignKey('warehouse_users.id'), nullable=True)
	created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
	note = db.Column(db.Text)
	from_warehouse = db.relationship('Warehouse', foreign_keys=[from_warehouse_id])
	to_warehouse = db.relationship('Warehouse', foreign_keys=[to_warehouse_id])
	warehouse_user = db.relationship('WarehouseUser')
	lines = db.relationship('WarehouseTransferLine', backref='transfer', lazy=True, cascade='all, delete-orphan')


class WarehouseTransferLine(db.Model):
	__tablename__ = 'warehouse_transfer_lines'

	id = db.Column(db.Integer, primary_key=True)
	transfer_id = db.Column(db.Integer, db.ForeignKey('warehouse_transfers.id'), nullable=False)
	product_id = db.Column(db.Integer, db.ForeignKey('warehouse_products.id'), nullable=False)
	quantity = db.Column(db.Float, nullable=False)
	product = db.relationship('WarehouseProduct')


class WarehouseSalesInvoice(db.Model):
	__tablename__ = 'warehouse_sales_invoices'

	id = db.Column(db.Integer, primary_key=True)
	invoice_id = db.Column(db.Integer, db.ForeignKey('invoices.id'), unique=True, nullable=False)
	show_warehouse_name = db.Column(db.Boolean, nullable=False, default=False)
	created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
	invoice = db.relationship('Invoice')


class WarehouseSalesLine(db.Model):
	__tablename__ = 'warehouse_sales_lines'

	id = db.Column(db.Integer, primary_key=True)
	invoice_id = db.Column(db.Integer, db.ForeignKey('invoices.id'), nullable=False)
	invoice_item_id = db.Column(db.Integer, db.ForeignKey('invoice_items.id'), unique=True, nullable=False)
	warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouses.id'), nullable=False)
	product_id = db.Column(db.Integer, db.ForeignKey('warehouse_products.id'), nullable=False)
	quantity = db.Column(db.Float, nullable=False)
	deducted = db.Column(db.Boolean, nullable=False, default=False)
	deducted_at = db.Column(db.DateTime, nullable=True)
	deducted_by = db.Column(db.Integer, db.ForeignKey('warehouse_users.id'), nullable=True)
	invoice = db.relationship('Invoice')
	invoice_item = db.relationship('InvoiceItem')
	warehouse = db.relationship('Warehouse')
	product = db.relationship('WarehouseProduct')
	deducting_user = db.relationship('WarehouseUser')


def migrate_warehouse_product_warehouse_scope():
	if db.engine.dialect.name != 'sqlite':
		return

	inspector = db.inspect(db.engine)
	product_columns = {column['name'] for column in inspector.get_columns('warehouse_products')}
	if 'warehouse_id' in product_columns:
		scoped_uniques = [
			unique['column_names']
			for unique in inspector.get_unique_constraints('warehouse_products')
		]
		scoped_uniques.extend(
			index['column_names']
			for index in inspector.get_indexes('warehouse_products')
			if index.get('unique')
		)
		if not any(set(columns) == {'warehouse_id', 'carton_number'} for columns in scoped_uniques):
			with db.engine.begin() as connection:
				connection.exec_driver_sql(
					'CREATE UNIQUE INDEX uq_warehouse_product_warehouse_carton '
					'ON warehouse_products (warehouse_id, carton_number)'
				)
		return

	reference_tables = (
		'warehouse_stocks',
		'warehouse_stock_movements',
		'warehouse_purchase_lines',
		'warehouse_sales_lines',
	)

	with db.engine.connect() as connection:
		connection.exec_driver_sql('PRAGMA foreign_keys=OFF')
		connection.commit()
		transaction = connection.begin()
		try:
			products = connection.execute(db.text(
				'SELECT id, carton_number, item_name, carton_quantity, unit_price, created_at, updated_at '
				'FROM warehouse_products ORDER BY id'
			)).mappings().all()
			product_warehouses = {product['id']: set() for product in products}
			for table in reference_tables:
				for row in connection.execute(db.text(
					f'SELECT product_id, warehouse_id FROM {table}'
				)).mappings():
					if row['product_id'] in product_warehouses:
						product_warehouses[row['product_id']].add(row['warehouse_id'])

			transfer_rows = connection.execute(db.text(
				'SELECT lines.id, lines.product_id, transfers.from_warehouse_id '
				'FROM warehouse_transfer_lines AS lines '
				'JOIN warehouse_transfers AS transfers ON transfers.id = lines.transfer_id'
			)).mappings().all()
			for row in transfer_rows:
				if row['product_id'] in product_warehouses:
					product_warehouses[row['product_id']].add(row['from_warehouse_id'])

			next_id = max((product['id'] for product in products), default=0) + 1
			scoped_product_ids = {}
			migrated_products = []
			for product in products:
				warehouse_ids = sorted(product_warehouses[product['id']])
				if not warehouse_ids:
					migrated_products.append({**product, 'warehouse_id': None})
					scoped_product_ids[(product['id'], None)] = product['id']
					continue

				for index, warehouse_id in enumerate(warehouse_ids):
					product_id = product['id'] if index == 0 else next_id
					if index:
						next_id += 1
					scoped_product_ids[(product['id'], warehouse_id)] = product_id
					migrated_products.append({
						**product,
						'id': product_id,
						'warehouse_id': warehouse_id,
					})

			connection.exec_driver_sql(
				'CREATE TABLE warehouse_products_new ('
				'id INTEGER NOT NULL PRIMARY KEY, '
				'warehouse_id INTEGER REFERENCES warehouses(id), '
				'carton_number VARCHAR(120) NOT NULL, '
				'item_name VARCHAR(300) NOT NULL, '
				'carton_quantity INTEGER NOT NULL, '
				'unit_price FLOAT NOT NULL, '
				'created_at DATETIME NOT NULL, '
				'updated_at DATETIME NOT NULL'
				')'
			)
			connection.execute(db.text(
				'INSERT INTO warehouse_products_new '
				'(id, warehouse_id, carton_number, item_name, carton_quantity, unit_price, created_at, updated_at) '
				'VALUES (:id, :warehouse_id, :carton_number, :item_name, :carton_quantity, :unit_price, :created_at, :updated_at)'
			), migrated_products)

			for table in reference_tables:
				for (old_product_id, warehouse_id), new_product_id in scoped_product_ids.items():
					if warehouse_id is not None:
						connection.execute(db.text(
							f'UPDATE {table} SET product_id = :new_id '
							'WHERE product_id = :old_id AND warehouse_id = :warehouse_id'
						), {
							'new_id': new_product_id,
							'old_id': old_product_id,
							'warehouse_id': warehouse_id,
						})

			for row in transfer_rows:
				new_product_id = scoped_product_ids.get((row['product_id'], row['from_warehouse_id']))
				if new_product_id is not None:
					connection.execute(db.text(
						'UPDATE warehouse_transfer_lines SET product_id = :product_id WHERE id = :line_id'
					), {'product_id': new_product_id, 'line_id': row['id']})

			connection.exec_driver_sql('DROP TABLE warehouse_products')
			connection.exec_driver_sql(
				'ALTER TABLE warehouse_products_new RENAME TO warehouse_products'
			)
			connection.exec_driver_sql(
				'CREATE UNIQUE INDEX uq_warehouse_product_warehouse_carton '
				'ON warehouse_products (warehouse_id, carton_number)'
			)
			foreign_key_errors = connection.exec_driver_sql('PRAGMA foreign_key_check').fetchall()
			if foreign_key_errors:
				raise RuntimeError(
					'Warehouse product migration produced foreign-key errors: '
					+ repr(foreign_key_errors[:10])
				)
			transaction.commit()
		except Exception:
			transaction.rollback()
			raise
		finally:
			connection.exec_driver_sql('PRAGMA foreign_keys=ON')
			connection.commit()


def confirm_sales_deduction(sales_line, warehouse_user, warehouse_id, product_id):
	if sales_line.deducted:
		return 'تم خصم هذا الصنف مسبقًا.'

	product = db.session.get(WarehouseProduct, product_id)
	if not product or product.warehouse_id != warehouse_id or product.item_name != sales_line.invoice_item.item_name:
		return 'الصنف المحدد لا يطابق المنتج المباع.'
	stock = WarehouseStock.query.filter_by(warehouse_id=warehouse_id, product_id=product.id).first()
	if stock is None:
		return 'لا يوجد رصيد لهذا الصنف في المخزن المحدد.'

	quantity = sales_line.invoice_item.quantity
	if sales_line.invoice_item.unit_type == 'ك':
		quantity *= product.carton_quantity
	elif sales_line.invoice_item.unit_type == 'د':
		quantity *= 12
	if stock.quantity < quantity:
		return 'رصيد المخزن غير كافٍ لتأكيد خصم هذا الصنف.'

	stock.quantity -= quantity
	sales_line.warehouse_id = warehouse_id
	sales_line.product_id = product.id
	sales_line.quantity = quantity
	sales_line.deducted = True
	sales_line.deducted_at = datetime.utcnow()
	sales_line.deducted_by = warehouse_user.id
	db.session.add(WarehouseStockMovement(
		warehouse_id=warehouse_id,
		product_id=product.id,
		warehouse_user_id=warehouse_user.id,
		quantity_delta=-quantity,
		movement_type='sales_deduction',
		note=f'خصم يدوي لفاتورة {sales_line.invoice.invoice_number}',
		reference_type='invoice',
		reference_id=sales_line.invoice_id,
	))
	return None


def reverse_sales_deduction(sales_line, warehouse_user, reason):
	if not sales_line.deducted:
		return None

	stock = WarehouseStock.query.filter_by(
		warehouse_id=sales_line.warehouse_id,
		product_id=sales_line.product_id,
	).first()
	if stock is None:
		return 'لا يوجد رصيد لهذا الصنف عند محاولة عكس الخصم.'

	stock.quantity += sales_line.quantity
	sales_line.deducted = False
	sales_line.deducted_at = None
	sales_line.deducted_by = None
	db.session.add(WarehouseStockMovement(
		warehouse_id=sales_line.warehouse_id,
		product_id=sales_line.product_id,
		warehouse_user_id=warehouse_user.id if warehouse_user else None,
		quantity_delta=sales_line.quantity,
		movement_type='sales_deduction_reversal',
		note=reason,
		reference_type='invoice',
		reference_id=sales_line.invoice_id,
	))
	return None


def record_purchase_receipt(purchase, warehouse_user_id, item_product_pairs, account_user_id=None):
	if not item_product_pairs:
		return

	first_warehouse = item_product_pairs[0][1]
	receipt = WarehousePurchaseReceipt.query.filter_by(purchase_id=purchase.id).first()
	if receipt is None:
		receipt = WarehousePurchaseReceipt(
			purchase_id=purchase.id,
			warehouse_id=first_warehouse.id,
			warehouse_user_id=warehouse_user_id,
		)
		db.session.add(receipt)
	else:
		receipt.warehouse_id = first_warehouse.id
		receipt.warehouse_user_id = warehouse_user_id

	for purchase_item, warehouse, product in item_product_pairs:
		stock_quantity = purchase_item.quantity
		if purchase_item.unit_type == 'ك':
			stock_quantity *= product.carton_quantity
		elif purchase_item.unit_type == 'د':
			stock_quantity *= 12
		stock = WarehouseStock.query.filter_by(
			warehouse_id=warehouse.id,
			product_id=product.id,
		).first()
		if stock is None:
			stock = WarehouseStock(warehouse_id=warehouse.id, product_id=product.id, quantity=0)
			db.session.add(stock)
		db.session.flush()
		stock.quantity += stock_quantity
		db.session.add(WarehousePurchaseLine(
			purchase_id=purchase.id,
			purchase_item_id=purchase_item.id,
			warehouse_id=warehouse.id,
			product_id=product.id,
			quantity=stock_quantity,
		))
		db.session.add(WarehouseStockMovement(
			warehouse_id=warehouse.id,
			product_id=product.id,
			warehouse_user_id=warehouse_user_id,
			quantity_delta=stock_quantity,
			movement_type='purchase_receipt',
			note=f'استلام من أمر شراء {purchase.purchase_number}',
			reference_type='purchase',
			reference_id=purchase.id,
			account_user_id=account_user_id,
		))


def reverse_purchase_receipt(purchase, warehouse_user_id, account_user_id=None):
	receipt = WarehousePurchaseReceipt.query.filter_by(purchase_id=purchase.id).first()
	if receipt is None:
		return None

	lines = WarehousePurchaseLine.query.filter_by(purchase_id=purchase.id).all()
	quantities = {}
	for line in lines:
		key = (line.warehouse_id, line.product_id)
		quantities[key] = quantities.get(key, 0) + line.quantity

	stocks = {}
	for (warehouse_id, product_id), quantity in quantities.items():
		stock = WarehouseStock.query.filter_by(
			warehouse_id=warehouse_id,
			product_id=product_id,
		).first()
		if stock is None or stock.quantity < quantity:
			return 'لا يمكن تعديل أو حذف أمر الشراء لأن جزءًا من كميته لم يعد متاحًا في المخزن.'
		stocks[(warehouse_id, product_id)] = stock

	for (warehouse_id, product_id), quantity in quantities.items():
		stocks[(warehouse_id, product_id)].quantity -= quantity
		db.session.add(WarehouseStockMovement(
			warehouse_id=warehouse_id,
			product_id=product_id,
			warehouse_user_id=warehouse_user_id,
			quantity_delta=-quantity,
			movement_type='purchase_reversal',
			note=f'عكس استلام أمر شراء {purchase.purchase_number}',
		reference_type='purchase',
		reference_id=purchase.id,
			account_user_id=account_user_id,
		))

	WarehousePurchaseLine.query.filter_by(purchase_id=purchase.id).delete()
	db.session.delete(receipt)
	return None


def warehouse_login_required(view):
	@wraps(view)
	def decorated_view(*args, **kwargs):
		user = db.session.get(User, session.get('user_id')) if session.get('user_id') else None
		if not user or not user.is_active:
			return redirect(url_for('login'))
		if not user.is_admin and not user.has_permission('warehouse'):
			flash('ليس لديك صلاحية للدخول إلى نظام المخازن', 'danger')
			return redirect(url_for('dashboard'))

		g.current_user = user
		g.can_access_accounts = user.is_admin or any(
			permission.page not in ('warehouse', 'employees') for permission in user.permissions
		)
		g.can_manage_products = user.is_admin or user.has_permission('product_add')
		g.warehouse_user = _warehouse_actor(user)
		return view(*args, **kwargs)

	return decorated_view


def warehouse_admin_required(view):
	@wraps(view)
	def decorated_view(*args, **kwargs):
		user = getattr(g, 'current_user', None)
		if not user or (not user.is_admin and not user.has_permission('warehouse')):
			flash('ليس لديك صلاحية إدارة المخازن', 'danger')
			return redirect(url_for('warehouse.dashboard'))
		return view(*args, **kwargs)

	return decorated_view


def warehouse_product_admin_required(view):
	@wraps(view)
	def decorated_view(*args, **kwargs):
		user = getattr(g, 'current_user', None)
		if not user or (not user.is_admin and not user.has_permission('product_add')):
			flash('ليس لديك صلاحية إضافة أو تعديل الأصناف', 'danger')
			return redirect(url_for('warehouse.dashboard'))
		return view(*args, **kwargs)

	return decorated_view


def warehouse_import_required(view):
	@wraps(view)
	def decorated_view(*args, **kwargs):
		user = getattr(g, 'current_user', None)
		if not user or (not user.is_admin and not user.has_permission('warehouse')):
			flash('ليس لديك صلاحية رفع بيانات المخازن', 'danger')
			return redirect(url_for('warehouse.dashboard'))
		return view(*args, **kwargs)

	return decorated_view


def _warehouse_for_current_user(warehouse_id):
	warehouse = Warehouse.query.get_or_404(warehouse_id)
	user = g.current_user
	if not user.is_admin and not WarehouseAccess.query.filter_by(
		user_id=user.id,
		warehouse_id=warehouse.id,
	).first():
		abort(404)
	return warehouse


def _warehouse_actor(user):
	actor = WarehouseUser.query.filter_by(account_user_id=user.id).first()
	if actor is None:
		actor = WarehouseUser.query.filter_by(username=user.username).first()
		if actor and actor.account_user_id is None:
			actor.account_user_id = user.id
	if actor is None:
		actor = WarehouseUser(
			username=f'account_{user.id}_{user.username}',
			full_name=user.full_name or user.username,
			is_admin=user.is_admin or user.has_permission('warehouse'),
			account_user_id=user.id,
			password_hash=generate_password_hash(secrets.token_urlsafe(32)),
		)
		db.session.add(actor)
		db.session.flush()
	actor.full_name = user.full_name or user.username
	actor.is_admin = user.is_admin or user.has_permission('warehouse')
	actor.is_active = user.is_active
	return actor


@warehouse_bp.route('/login', methods=['GET', 'POST'])
def login():
	return redirect(url_for('login'))


@warehouse_bp.route('/setup', methods=['GET', 'POST'])
def setup():
	return redirect(url_for('login'))


@warehouse_bp.route('/')
@warehouse_login_required
def dashboard():
	query = Warehouse.query.filter_by(is_active=True)
	if not g.current_user.is_admin:
		query = query.join(WarehouseAccess).filter(WarehouseAccess.user_id == g.current_user.id)
	warehouses = query.order_by(Warehouse.name).all()
	warehouse_ids = [warehouse.id for warehouse in warehouses]
	stock_rows = WarehouseStock.query.filter(WarehouseStock.warehouse_id.in_(warehouse_ids)).all() if warehouse_ids else []
	low_stock = [
		stock for stock in stock_rows
		if stock.quantity <= max(stock.product.carton_quantity or 1, 1) * 5
	]
	low_stock.sort(key=lambda stock: stock.quantity / max(stock.product.carton_quantity or 1, 1))
	return render_template(
		'warehouse/dashboard.html',
		user=g.warehouse_user,
		warehouses=warehouses,
		stock_product_count=len({stock.product_id for stock in stock_rows}),
		total_units=sum(stock.quantity for stock in stock_rows),
		low_stock=low_stock,
		low_stock_count=len(low_stock),
	)


@warehouse_bp.route('/warehouses')
@warehouse_login_required
def warehouse_list():
	query = Warehouse.query
	if not g.current_user.is_admin:
		query = query.join(WarehouseAccess).filter(WarehouseAccess.user_id == g.current_user.id)
	warehouses = query.order_by(Warehouse.is_active.desc(), Warehouse.name).all()
	return render_template('warehouse/warehouses.html', warehouses=warehouses)


@warehouse_bp.route('/products/search')
@warehouse_login_required
def warehouse_product_search_page():
	search_query = request.args.get('q', '').strip()
	results = []
	if search_query:
		if g.current_user.is_admin:
			accessible_warehouse_ids = None
		else:
			accessible_warehouse_ids = [
				warehouse_id
				for (warehouse_id,) in db.session.query(WarehouseAccess.warehouse_id).filter_by(
					user_id=g.current_user.id,
				).all()
			]

		if accessible_warehouse_ids is None or accessible_warehouse_ids:
			products_query = WarehouseProduct.query.filter(
				WarehouseProduct.warehouse_id.isnot(None),
				db.or_(
					WarehouseProduct.item_name.ilike(f'%{search_query}%'),
					WarehouseProduct.carton_number.ilike(f'%{search_query}%'),
				)
			)
			if accessible_warehouse_ids is not None:
				products_query = products_query.filter(
					WarehouseProduct.warehouse_id.in_(accessible_warehouse_ids)
					| WarehouseProduct.id.in_(
						db.session.query(WarehouseStockMovement.product_id).filter(
							WarehouseStockMovement.warehouse_id.in_(accessible_warehouse_ids),
						)
					)
				)
			products = products_query.order_by(
				WarehouseProduct.item_name,
				WarehouseProduct.carton_number,
				WarehouseProduct.id,
			).limit(100).all()
			product_ids = [product.id for product in products]
			stocks_by_product = {product_id: [] for product_id in product_ids}
			movements_by_product = {product_id: [] for product_id in product_ids}
			if product_ids:
				stock_query = WarehouseStock.query.join(Warehouse).filter(
					WarehouseStock.product_id.in_(product_ids),
				)
				movement_query = WarehouseStockMovement.query.filter(
					WarehouseStockMovement.product_id.in_(product_ids),
				)
				if accessible_warehouse_ids is not None:
					stock_query = stock_query.filter(
						WarehouseStock.warehouse_id.in_(accessible_warehouse_ids),
					)
					movement_query = movement_query.filter(
						WarehouseStockMovement.warehouse_id.in_(accessible_warehouse_ids),
					)
				for stock in stock_query.order_by(Warehouse.name).all():
					stocks_by_product[stock.product_id].append(stock)
				for movement in movement_query.order_by(
					WarehouseStockMovement.created_at.desc(),
					WarehouseStockMovement.id.desc(),
				).all():
					movements_by_product[movement.product_id].append(movement)

			results = [{
				'product': product,
				'stocks': stocks_by_product[product.id],
				'movements': movements_by_product[product.id],
			} for product in products]

	return render_template(
		'warehouse/product_search.html',
		search_query=search_query,
		results=results,
	)


@warehouse_bp.route('/api/product-name-suggestions')
@warehouse_login_required
def warehouse_product_name_suggestions():
	search_query = request.args.get('q', '').strip()
	if not search_query:
		return jsonify([])

	products_query = db.session.query(WarehouseProduct.item_name).filter(
		WarehouseProduct.warehouse_id.isnot(None),
		WarehouseProduct.item_name.ilike(f'%{search_query}%'),
	)
	if not g.current_user.is_admin:
		accessible_warehouse_ids = db.session.query(
			WarehouseAccess.warehouse_id,
		).filter_by(user_id=g.current_user.id)
		products_query = products_query.filter(
			WarehouseProduct.warehouse_id.in_(accessible_warehouse_ids)
			| WarehouseProduct.id.in_(
				db.session.query(WarehouseStockMovement.product_id).filter(
					WarehouseStockMovement.warehouse_id.in_(accessible_warehouse_ids),
				)
			)
		)

	suggestions = products_query.distinct().order_by(
		WarehouseProduct.item_name,
	).limit(10).all()
	return jsonify([item_name for (item_name,) in suggestions])


@warehouse_bp.route('/warehouses/new', methods=['GET', 'POST'])
@warehouse_login_required
@warehouse_admin_required
def warehouse_create():
	if request.method == 'POST':
		name = request.form.get('name', '').strip()
		location = request.form.get('location', '').strip()
		notes = request.form.get('notes', '').strip()
		if not name:
			flash('اسم المخزن مطلوب', 'danger')
		elif Warehouse.query.filter_by(name=name).first():
			flash('يوجد مخزن بهذا الاسم بالفعل', 'danger')
		else:
			warehouse = Warehouse(name=name, location=location or None, notes=notes or None)
			db.session.add(warehouse)
			db.session.commit()
			flash('تم إنشاء المخزن', 'success')
			return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	return render_template('warehouse/warehouse_form.html', warehouse=None)


@warehouse_bp.route('/warehouses/<int:warehouse_id>/edit', methods=['GET', 'POST'])
@warehouse_login_required
@warehouse_admin_required
def warehouse_edit(warehouse_id):
	warehouse = _warehouse_for_current_user(warehouse_id)
	if request.method == 'POST':
		name = request.form.get('name', '').strip()
		location = request.form.get('location', '').strip()
		notes = request.form.get('notes', '').strip()
		duplicate = Warehouse.query.filter(
			Warehouse.name == name,
			Warehouse.id != warehouse.id
		).first()
		if not name:
			flash('اسم المخزن مطلوب', 'danger')
		elif duplicate:
			flash('يوجد مخزن آخر بهذا الاسم', 'danger')
		else:
			warehouse.name = name
			warehouse.location = location or None
			warehouse.notes = notes or None
			db.session.commit()
			flash('تم تحديث بيانات المخزن', 'success')
			return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	return render_template('warehouse/warehouse_form.html', warehouse=warehouse)


@warehouse_bp.route('/warehouses/<int:warehouse_id>')
@warehouse_login_required
def warehouse_detail(warehouse_id):
	warehouse = _warehouse_for_current_user(warehouse_id)
	import_result = None
	report_id = request.args.get('import_id', '').strip()
	if report_id.isdigit():
		report = WarehouseImportReport.query.filter_by(
			id=int(report_id),
			warehouse_id=warehouse.id,
			warehouse_user_id=g.warehouse_user.id,
		).first()
		if report:
			import_result = {
				'imported': report.imported_count,
				'skipped_rows': json.loads(report.skipped_rows),
				'filename': report.filename,
			}
	return _render_warehouse_detail(warehouse, import_result)


def _render_warehouse_detail(warehouse, import_result=None):
	stocks = WarehouseStock.query.filter_by(warehouse_id=warehouse.id).join(
		WarehouseProduct
	).order_by(WarehouseProduct.item_name).all()
	recent_movements = WarehouseStockMovement.query.filter_by(
		warehouse_id=warehouse.id
	).order_by(WarehouseStockMovement.created_at.desc(), WarehouseStockMovement.id.desc()).limit(30).all()
	products = WarehouseProduct.query.filter_by(
		warehouse_id=warehouse.id,
	).order_by(WarehouseProduct.item_name).all()
	destination_query = Warehouse.query.filter(
		Warehouse.id != warehouse.id,
		Warehouse.is_active.is_(True),
	)
	if not g.current_user.is_admin:
		destination_query = destination_query.join(WarehouseAccess).filter(
			WarehouseAccess.user_id == g.current_user.id
		)
	destination_warehouses = destination_query.order_by(Warehouse.name).all()
	transfers = WarehouseTransfer.query.filter(
		db.or_(
			WarehouseTransfer.from_warehouse_id == warehouse.id,
			WarehouseTransfer.to_warehouse_id == warehouse.id,
		)
	).order_by(WarehouseTransfer.created_at.desc(), WarehouseTransfer.id.desc()).limit(30).all()
	return render_template(
		'warehouse/warehouse_detail.html',
		warehouse=warehouse,
		stocks=stocks,
		products=products,
		destination_warehouses=destination_warehouses,
		transfer_history=transfers,
		recent_movements=recent_movements,
		import_result=import_result,
	)


@warehouse_bp.route('/warehouses/<int:warehouse_id>/products/import-template')
@warehouse_login_required
@warehouse_import_required
def warehouse_product_import_template(warehouse_id):
	_warehouse_for_current_user(warehouse_id)
	workbook = Workbook()
	worksheet = workbook.active
	worksheet.title = 'المنتجات'
	worksheet.append(['رقم الكرتونة', 'اسم الصنف', 'كمية الكرتونة', 'رصيد اول المده', 'السعر'])
	worksheet.freeze_panes = 'A2'
	for column, width in {'A': 20, 'B': 32, 'C': 18, 'D': 18, 'E': 16}.items():
		worksheet.column_dimensions[column].width = width
	worksheet.column_dimensions['A'].number_format = '@'
	output = BytesIO()
	workbook.save(output)
	output.seek(0)
	return send_file(
		output,
		as_attachment=True,
		download_name='warehouse_products_template.xlsx',
		mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
	)


@warehouse_bp.route('/warehouses/<int:warehouse_id>/products/import/preview', methods=['POST'])
@warehouse_login_required
@warehouse_import_required
def warehouse_product_import_preview(warehouse_id):
	warehouse = _warehouse_for_current_user(warehouse_id)
	if not warehouse.is_active:
		flash('لا يمكن استيراد منتجات إلى مخزن متوقف', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	file = request.files.get('workbook')
	if not file or not file.filename:
		flash('اختر ملف Excel أولًا', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))
	if not file.filename.lower().endswith('.xlsx'):
		flash('ارفع ملف Excel بصيغة .xlsx', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	try:
		products, skipped_rows, missing_headers = _parse_warehouse_workbook(file)
	except (InvalidFileException, BadZipFile, OSError, ValueError, TypeError):
		flash('تعذر قراءة الملف. تأكد أنه ملف .xlsx سليم وغير محمي بكلمة مرور.', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	if missing_headers:
		flash('الأعمدة المطلوبة غير موجودة: ' + '، '.join(missing_headers), 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	payload = {
		'warehouse_id': warehouse.id,
		'user_id': g.warehouse_user.id,
		'products': products,
		'skipped_rows': skipped_rows,
		'filename': file.filename,
	}
	serializer = URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='warehouse-excel-import-v1')
	preview_token = serializer.dumps(payload)
	return render_template(
		'warehouse/import_preview.html',
		warehouse=warehouse,
		products=products,
		skipped_rows=skipped_rows,
		filename=file.filename,
		preview_token=preview_token,
	)


@warehouse_bp.route('/warehouses/<int:warehouse_id>/products/import/confirm', methods=['POST'])
@warehouse_login_required
@warehouse_import_required
def warehouse_product_import_confirm(warehouse_id):
	warehouse = _warehouse_for_current_user(warehouse_id)
	token = request.form.get('preview_token', '')
	serializer = URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='warehouse-excel-import-v1')
	try:
		payload = serializer.loads(token, max_age=900)
	except (BadSignature, SignatureExpired):
		flash('انتهت صلاحية المعاينة. ارفع الملف مرة أخرى.', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	if payload.get('warehouse_id') != warehouse.id or payload.get('user_id') != g.warehouse_user.id:
		flash('المعاينة لا تخص هذا المخزن أو المستخدم', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))
	if not warehouse.is_active:
		flash('لا يمكن استيراد منتجات إلى مخزن متوقف', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	imported = 0
	skipped_rows = list(payload.get('skipped_rows', []))
	existing_codes = set()
	for row in payload.get('products', []):
		carton_number = row['carton_number']
		if carton_number in existing_codes:
			skipped_rows.append({'row': row['row'], 'reason': 'رقم الكرتونة مكرر في هذا الملف'})
			continue
		existing_codes.add(carton_number)
		product = WarehouseProduct.query.filter_by(
			warehouse_id=warehouse.id,
			carton_number=carton_number,
		).first()
		if product:
			skipped_rows.append({'row': row['row'], 'reason': 'الصنف موجود بالفعل في هذا المخزن'})
			continue

		try:
			with db.session.begin_nested():
				product = WarehouseProduct(
					warehouse_id=warehouse.id,
					carton_number=carton_number,
					item_name=row['item_name'],
					carton_quantity=row['carton_quantity'],
					unit_price=row['unit_price'],
				)
				db.session.add(product)
				db.session.flush()
				db.session.add(WarehouseStock(
					warehouse_id=warehouse.id,
					product_id=product.id,
					quantity=row['opening_quantity'],
				))
				db.session.add(WarehouseStockMovement(
					warehouse_id=warehouse.id,
					product_id=product.id,
					warehouse_user_id=g.warehouse_user.id,
					quantity_delta=row['opening_quantity'],
					movement_type='excel_import',
					note=f"استيراد Excel - صف {row['row']}",
					reference_type='excel_import',
				))
				db.session.flush()
		except IntegrityError:
			skipped_rows.append({'row': row['row'], 'reason': 'الصنف مسجل بالفعل في هذا المخزن'})
		else:
			imported += 1

	report = WarehouseImportReport(
		warehouse_id=warehouse.id,
		warehouse_user_id=g.warehouse_user.id,
		filename=payload.get('filename', '')[:255],
		imported_count=imported,
		skipped_rows=json.dumps(sorted(skipped_rows, key=lambda row: row['row']), ensure_ascii=False),
	)
	db.session.add(report)
	try:
		db.session.commit()
	except SQLAlchemyError:
		db.session.rollback()
		flash('تعذر حفظ نتائج الاستيراد. لم يتم اعتماد العملية.', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))
	return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id, import_id=report.id))


@warehouse_bp.route('/warehouses/<int:warehouse_id>/products/add', methods=['GET', 'POST'])
@warehouse_login_required
@warehouse_product_admin_required
def warehouse_product_add(warehouse_id):
	warehouse = _warehouse_for_current_user(warehouse_id)
	products = WarehouseProduct.query.filter_by(
		warehouse_id=warehouse.id,
	).order_by(WarehouseProduct.item_name).all()
	if not warehouse.is_active:
		flash('لا يمكن إضافة منتجات إلى مخزن متوقف', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	if request.method == 'POST':
		product_id = request.form.get('product_id', '').strip()
		try:
			opening_quantity = float(request.form.get('opening_quantity', '0') or 0)
		except (TypeError, ValueError):
			opening_quantity = -1

		if opening_quantity < 0:
			flash('رصيد البداية يجب أن يكون صفرًا أو أكثر', 'danger')
		elif product_id:
			product = db.session.get(WarehouseProduct, int(product_id)) if product_id.isdigit() else None
			if not product or product.warehouse_id != warehouse.id:
				flash('الصنف المحدد غير موجود', 'danger')
			elif WarehouseStock.query.filter_by(warehouse_id=warehouse.id, product_id=product.id).first():
				flash('هذا الصنف موجود بالفعل في المخزن', 'danger')
			else:
				_create_warehouse_stock(warehouse, product, opening_quantity, g.warehouse_user, 'رصيد بداية')
				flash('تم إضافة الصنف إلى المخزن', 'success')
				return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))
		else:
			carton_number = request.form.get('carton_number', '').strip()
			item_name = request.form.get('item_name', '').strip()
			try:
				carton_quantity = int(request.form.get('carton_quantity', '0') or 0)
				unit_price = float(request.form.get('unit_price', '0') or 0)
			except (TypeError, ValueError):
				carton_quantity = 0
				unit_price = -1

			if not carton_number or not item_name:
				flash('رقم الكرتونة واسم الصنف مطلوبان', 'danger')
			elif carton_quantity <= 0:
				flash('كمية الكرتونة يجب أن تكون أكبر من صفر', 'danger')
			elif unit_price < 0:
				flash('السعر يجب أن يكون صفرًا أو أكثر', 'danger')
			elif WarehouseProduct.query.filter_by(
				warehouse_id=warehouse.id,
				carton_number=carton_number,
			).first():
				flash('رقم الكرتونة مسجل بالفعل في هذا المخزن. استخدم اختيار الصنف الموجود', 'danger')
			else:
				product = WarehouseProduct(
					warehouse_id=warehouse.id,
					carton_number=carton_number,
					item_name=item_name,
					carton_quantity=carton_quantity,
					unit_price=unit_price,
				)
				try:
					db.session.add(product)
					db.session.flush()
					_create_warehouse_stock(warehouse, product, opening_quantity, g.warehouse_user, 'رصيد بداية')
					db.session.commit()
				except IntegrityError:
					db.session.rollback()
					flash('رقم الكرتونة مسجل بالفعل في هذا المخزن', 'danger')
				else:
					flash('تم إنشاء الصنف وإضافته إلى المخزن', 'success')
					return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	return render_template('warehouse/product_form.html', warehouse=warehouse, products=products)


@warehouse_bp.route('/api/products')
@warehouse_login_required
def warehouse_product_search():
	query = request.args.get('q', '').strip()
	raw_warehouse_id = request.args.get('warehouse_id', '').strip()
	if not query or not raw_warehouse_id.isdigit():
		return jsonify([])
	warehouse = _warehouse_for_current_user(int(raw_warehouse_id))
	products = WarehouseProduct.query.filter(
		WarehouseProduct.warehouse_id == warehouse.id,
		WarehouseProduct.item_name.like(f'%{query}%')
		| WarehouseProduct.carton_number.like(f'%{query}%')
	).order_by(WarehouseProduct.item_name).limit(15).all()
	return jsonify([{
		'id': product.id,
		'carton_number': product.carton_number,
		'item_name': product.item_name,
		'carton_quantity': product.carton_quantity,
		'unit_price': product.unit_price,
	} for product in products])


def _next_transfer_number():
	last = WarehouseTransfer.query.order_by(WarehouseTransfer.id.desc()).first()
	number = (last.id + 1) if last else 1
	return f'TRF-{number:06d}'


@warehouse_bp.route('/warehouses/<int:source_warehouse_id>/transfer', methods=['POST'])
@warehouse_login_required
def warehouse_transfer_create(source_warehouse_id):
	source = _warehouse_for_current_user(source_warehouse_id)
	if not source.is_active:
		flash('لا يمكن الترحيل من مخزن متوقف', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=source.id))

	raw_destination_id = request.form.get('destination_warehouse_id', '').strip()
	if not raw_destination_id.isdigit():
		flash('اختر مخزن الوجهة', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=source.id))
	destination = Warehouse.query.filter_by(id=int(raw_destination_id)).first()
	if not destination or not destination.is_active:
		flash('مخزن الوجهة غير متاح', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=source.id))
	if not g.current_user.is_admin and not WarehouseAccess.query.filter_by(
		user_id=g.current_user.id,
		warehouse_id=destination.id,
	).first():
		flash('ليس لديك صلاحية الترحيل إلى هذا المخزن', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=source.id))
	if destination.id == source.id:
		flash('لا يمكن الترحيل إلى نفس المخزن', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=source.id))

	transfer_items = []
	for key in request.form:
		if not key.startswith('product_id_'):
			continue
		index = key.rsplit('_', 1)[1]
		raw_product_id = request.form.get(key, '').strip()
		raw_quantity = request.form.get(f'quantity_{index}', '').strip()
		try:
			quantity = float(raw_quantity or 0)
			product_id = int(raw_product_id)
		except (TypeError, ValueError):
			continue
		if quantity <= 0:
			continue
		source_stock = WarehouseStock.query.filter_by(
			warehouse_id=source.id,
			product_id=product_id,
		).first()
		if not source_stock:
			flash('أحد الأصناف غير موجود في مخزن المصدر', 'danger')
			return redirect(url_for('warehouse.warehouse_detail', warehouse_id=source.id))
		if source_stock.quantity < quantity:
			flash(f'كمية الرصيد غير كافية للصنف: {source_stock.product.item_name}', 'danger')
			return redirect(url_for('warehouse.warehouse_detail', warehouse_id=source.id))
		transfer_items.append((source_stock, quantity))

	if not transfer_items:
		flash('أدخل كمية لصنف واحد على الأقل', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=source.id))

	try:
		transfer = WarehouseTransfer(
			transfer_number=_next_transfer_number(),
			from_warehouse_id=source.id,
			to_warehouse_id=destination.id,
			warehouse_user_id=g.warehouse_user.id,
			note=request.form.get('note', '').strip() or None,
		)
		db.session.add(transfer)
		db.session.flush()

		for source_stock, quantity in transfer_items:
			destination_product = WarehouseProduct.query.filter_by(
				warehouse_id=destination.id,
				carton_number=source_stock.product.carton_number,
			).first()
			if destination_product and (
				destination_product.item_name != source_stock.product.item_name
				or destination_product.carton_quantity != source_stock.product.carton_quantity
			):
				db.session.rollback()
				flash(
					f'رقم الكرتونة {source_stock.product.carton_number} مرتبط بصنف مختلف في مخزن الوجهة',
					'danger',
				)
				return redirect(url_for('warehouse.warehouse_detail', warehouse_id=source.id))
			if destination_product is None:
				destination_product = WarehouseProduct(
					warehouse_id=destination.id,
					carton_number=source_stock.product.carton_number,
					item_name=source_stock.product.item_name,
					carton_quantity=source_stock.product.carton_quantity,
					unit_price=source_stock.product.unit_price,
				)
				db.session.add(destination_product)
				db.session.flush()

			destination_stock = WarehouseStock.query.filter_by(
				warehouse_id=destination.id,
				product_id=destination_product.id,
			).first()
			if destination_stock is None:
				destination_stock = WarehouseStock(
					warehouse_id=destination.id,
					product_id=destination_product.id,
					quantity=0,
				)
				db.session.add(destination_stock)
				db.session.flush()

			source_stock.quantity -= quantity
			destination_stock.quantity += quantity
			db.session.add(WarehouseTransferLine(
				transfer_id=transfer.id,
				product_id=source_stock.product_id,
				quantity=quantity,
			))
			note = f'ترحيل {transfer.transfer_number} من {source.name} إلى {destination.name}'
			db.session.add(WarehouseStockMovement(
				warehouse_id=source.id,
				product_id=source_stock.product_id,
				warehouse_user_id=g.warehouse_user.id,
				quantity_delta=-quantity,
				movement_type='warehouse_transfer_out',
				note=note,
				reference_type='warehouse_transfer',
				reference_id=transfer.id,
			))
			db.session.add(WarehouseStockMovement(
				warehouse_id=destination.id,
				product_id=destination_product.id,
				warehouse_user_id=g.warehouse_user.id,
				quantity_delta=quantity,
				movement_type='warehouse_transfer_in',
				note=note,
				reference_type='warehouse_transfer',
				reference_id=transfer.id,
			))

		db.session.commit()
	except SQLAlchemyError:
		db.session.rollback()
		flash('تعذر تنفيذ الترحيل. لم يتم تغيير أرصدة المخازن.', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=source.id))

	flash(f'تم الترحيل بنجاح برقم {transfer.transfer_number}', 'success')
	return redirect(url_for('warehouse.warehouse_detail', warehouse_id=source.id))


@warehouse_bp.route('/warehouses/<int:warehouse_id>/products/<int:stock_id>/adjust', methods=['POST'])
@warehouse_login_required
def warehouse_stock_adjust(warehouse_id, stock_id):
	warehouse = _warehouse_for_current_user(warehouse_id)
	stock = WarehouseStock.query.filter_by(id=stock_id, warehouse_id=warehouse.id).first_or_404()
	if not warehouse.is_active:
		flash('لا يمكن تعديل رصيد مخزن متوقف', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))
	try:
		quantity = float(request.form.get('quantity', '0') or 0)
	except (TypeError, ValueError, OverflowError):
		quantity = 0
	direction = request.form.get('direction', '')
	note = request.form.get('note', '').strip()
	if not math.isfinite(quantity) or quantity <= 0 or direction not in ('add', 'remove') or not note:
		flash('أدخل كمية صحيحة وسبب التسوية', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	delta = quantity if direction == 'add' else -quantity
	if stock.quantity + delta < 0:
		flash('لا يمكن أن يصبح رصيد الصنف بالسالب', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	stock.quantity += delta
	db.session.add(WarehouseStockMovement(
		warehouse_id=warehouse.id,
		product_id=stock.product_id,
		warehouse_user_id=g.warehouse_user.id,
		quantity_delta=delta,
		movement_type='adjustment',
		note=note,
	))
	db.session.commit()
	flash('تم تحديث الرصيد وتسجيل الحركة', 'success')
	return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))


@warehouse_bp.route('/warehouses/<int:warehouse_id>/stock-adjustments/bulk', methods=['POST'])
@warehouse_login_required
def warehouse_stock_adjust_bulk(warehouse_id):
	warehouse = _warehouse_for_current_user(warehouse_id)
	if not warehouse.is_active:
		return jsonify(error='لا يمكن تعديل رصيد مخزن متوقف'), 400

	payload = request.get_json(silent=True) or {}
	adjustments = payload.get('adjustments')
	if not isinstance(adjustments, list) or not adjustments:
		return jsonify(error='لم تضف أي كمية أو خصم للحفظ'), 400

	validated = []
	seen_stock_ids = set()
	for adjustment in adjustments:
		if not isinstance(adjustment, dict):
			return jsonify(error='بيانات التسوية غير صالحة'), 400
		try:
			stock_id = int(adjustment.get('stock_id'))
			quantity = float(adjustment.get('quantity'))
		except (TypeError, ValueError, OverflowError):
			return jsonify(error='أدخل كمية صحيحة وسبب التسوية'), 400
		direction = adjustment.get('direction')
		note = str(adjustment.get('note', '')).strip()
		if stock_id in seen_stock_ids:
			return jsonify(error='يوجد تكرار لنفس الصنف في التعديلات'), 400
		seen_stock_ids.add(stock_id)
		if not math.isfinite(quantity) or quantity <= 0 or direction not in ('add', 'remove') or not note:
			return jsonify(error='أدخل كمية صحيحة وسبب التسوية'), 400
		validated.append((stock_id, quantity if direction == 'add' else -quantity, note))

	stocks = {
		stock.id: stock
		for stock in WarehouseStock.query.filter(
			WarehouseStock.warehouse_id == warehouse.id,
			WarehouseStock.id.in_(seen_stock_ids),
		).all()
	}
	if len(stocks) != len(validated):
		return jsonify(error='هناك صنف غير موجود في المخزن المحدد'), 400

	for stock_id, delta, note in validated:
		stock = stocks[stock_id]
		if stock.quantity + delta < 0:
			return jsonify(error=f'لا يمكن خصم الرصيد إلى السالب للصنف {stock.product.item_name}'), 400

	for stock_id, delta, note in validated:
		stock = stocks[stock_id]
		stock.quantity += delta
		db.session.add(WarehouseStockMovement(
			warehouse_id=warehouse.id,
			product_id=stock.product_id,
			warehouse_user_id=g.warehouse_user.id,
			quantity_delta=delta,
			movement_type='adjustment',
			note=note,
		))

	db.session.commit()
	return jsonify(success=True, count=len(validated))


@warehouse_bp.route('/warehouses/<int:warehouse_id>/products/<int:stock_id>/edit', methods=['GET', 'POST'])
@warehouse_login_required
@warehouse_product_admin_required
def warehouse_product_edit(warehouse_id, stock_id):
	warehouse = _warehouse_for_current_user(warehouse_id)
	stock = WarehouseStock.query.filter_by(id=stock_id, warehouse_id=warehouse.id).first_or_404()
	product = stock.product
	if request.method == 'POST':
		carton_number = request.form.get('carton_number', '').strip()
		item_name = request.form.get('item_name', '').strip()
		try:
			carton_quantity = int(request.form.get('carton_quantity', '0') or 0)
			unit_price = float(request.form.get('unit_price', '0') or 0)
		except (TypeError, ValueError):
			carton_quantity = 0
			unit_price = -1
		duplicate = WarehouseProduct.query.filter(
			WarehouseProduct.warehouse_id == warehouse.id,
			WarehouseProduct.carton_number == carton_number,
			WarehouseProduct.id != product.id,
		).first()
		if not carton_number or not item_name:
			flash('رقم الكرتونة واسم الصنف مطلوبان', 'danger')
		elif duplicate:
			flash('رقم الكرتونة مستخدم لصنف آخر في هذا المخزن', 'danger')
		elif carton_quantity <= 0:
			flash('كمية الكرتونة يجب أن تكون أكبر من صفر', 'danger')
		elif unit_price < 0:
			flash('السعر يجب أن يكون صفرًا أو أكثر', 'danger')
		else:
			product.carton_number = carton_number
			product.item_name = item_name
			product.carton_quantity = carton_quantity
			product.unit_price = unit_price
			db.session.commit()
			flash('تم تحديث بيانات الصنف دون تغيير أرصدته', 'success')
			return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	return render_template('warehouse/product_edit.html', warehouse=warehouse, product=product)


@warehouse_bp.route('/warehouses/<int:warehouse_id>/products/<int:stock_id>/delete', methods=['POST'])
@warehouse_login_required
@warehouse_product_admin_required
def warehouse_product_delete(warehouse_id, stock_id):
	warehouse = _warehouse_for_current_user(warehouse_id)
	stock = WarehouseStock.query.filter_by(
		id=stock_id,
		warehouse_id=warehouse.id,
	).first_or_404()
	if abs(stock.quantity) > 1e-9:
		flash('لا يمكن حذف الصنف قبل تصفير رصيده في المخزن', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	product = stock.product
	db.session.delete(stock)
	product.warehouse_id = None
	try:
		db.session.commit()
	except SQLAlchemyError:
		db.session.rollback()
		flash('تعذر حذف الصنف من المخزن. لم يتم تغيير بياناته.', 'danger')
		return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))

	flash('تم حذف الصنف من المخزن مع الاحتفاظ بسجلاته التاريخية', 'success')
	return redirect(url_for('warehouse.warehouse_detail', warehouse_id=warehouse.id))


@warehouse_bp.route('/warehouses/<int:warehouse_id>/products/delete-bulk', methods=['POST'])
@warehouse_login_required
@warehouse_product_admin_required
def warehouse_stock_delete_bulk(warehouse_id):
	warehouse = _warehouse_for_current_user(warehouse_id)
	payload = request.get_json(silent=True) or {}
	stock_ids = payload.get('stock_ids')
	if not isinstance(stock_ids, list) or not stock_ids:
		return jsonify(error='حدد صنفاً واحداً على الأقل للحذف'), 400

	try:
		ids = [int(stock_id) for stock_id in stock_ids]
	except (TypeError, ValueError):
		return jsonify(error='قائمة الأصناف المحددة غير صالحة'), 400
	if len(ids) != len(set(ids)):
		return jsonify(error='يوجد تكرار في الأصناف المحددة'), 400

	stocks = WarehouseStock.query.filter(
		WarehouseStock.warehouse_id == warehouse.id,
		WarehouseStock.id.in_(ids),
	).all()
	if len(stocks) != len(ids):
		return jsonify(error='يوجد صنف محدد غير موجود في هذا المخزن'), 400

	non_zero = [stock.product.item_name for stock in stocks if abs(stock.quantity) > 1e-9]
	if non_zero:
		return jsonify(error='لا يمكن حذف الأصناف قبل تصفير رصيدها: ' + '، '.join(non_zero)), 400

	for stock in stocks:
		product = stock.product
		db.session.delete(stock)
		product.warehouse_id = None
	try:
		db.session.commit()
	except SQLAlchemyError:
		db.session.rollback()
		return jsonify(error='تعذر حذف الأصناف المحددة'), 500

	return jsonify(success=True, count=len(stocks))


@warehouse_bp.route('/sales')
@warehouse_login_required
def warehouse_sales():
	selected_date_text = request.args.get('date', '').strip()
	try:
		if selected_date_text:
			selected_date = datetime.strptime(selected_date_text, '%Y-%m-%d').date()
		else:
			selected_date = (datetime.utcnow() + timedelta(hours=2)).date()
	except ValueError:
		selected_date = (datetime.utcnow() + timedelta(hours=2)).date()

	start_time = datetime.combine(selected_date, datetime.min.time()) - timedelta(hours=2)
	end_time = start_time + timedelta(days=1)
	lines = WarehouseSalesLine.query.join(Invoice).filter(
		Invoice.date >= start_time,
		Invoice.date < end_time,
	).all()
	lines.sort(key=lambda line: (line.invoice.date, line.id), reverse=True)
	warehouse_query = Warehouse.query.filter_by(is_active=True)
	if not g.current_user.is_admin:
		warehouse_query = warehouse_query.join(WarehouseAccess).filter(
			WarehouseAccess.user_id == g.current_user.id
		)
	accessible_warehouse_ids = {warehouse.id for warehouse in warehouse_query.all()}
	stock_options = {}
	for line in lines:
		query = WarehouseStock.query.join(WarehouseProduct).join(Warehouse).filter(
			Warehouse.is_active.is_(True),
			WarehouseProduct.item_name == line.invoice_item.item_name,
		)
		if not g.current_user.is_admin:
			query = query.filter(Warehouse.id.in_(accessible_warehouse_ids))
		stock_options[line.id] = query.order_by(Warehouse.name, WarehouseProduct.carton_number).all()
	return render_template(
		'warehouse/daily_sales.html',
		selected_date=selected_date,
		lines=lines,
		stock_options=stock_options,
	)


@warehouse_bp.route('/warehouses/<int:warehouse_id>/sales')
@warehouse_login_required
def warehouse_daily_sales(warehouse_id):
	_warehouse_for_current_user(warehouse_id)
	return redirect(url_for('warehouse.warehouse_sales', date=request.args.get('date', '')))


@warehouse_bp.route('/sales-lines/<int:sales_line_id>/confirm-deduct', methods=['POST'])
@warehouse_login_required
def warehouse_confirm_sales_deduction(sales_line_id):
	sales_line = WarehouseSalesLine.query.get_or_404(sales_line_id)
	selection = request.form.get('stock_selection', '').split(':', 1)
	if len(selection) != 2 or not all(value.isdigit() for value in selection):
		flash('اختر المخزن والصنف المراد الخصم منهما', 'danger')
		return redirect(url_for('warehouse.warehouse_sales', date=request.form.get('date', '')))
	warehouse = _warehouse_for_current_user(int(selection[0]))
	if not warehouse.is_active:
		flash('لا يمكن الخصم من مخزن متوقف', 'danger')
		return redirect(url_for('warehouse.warehouse_sales', date=request.form.get('date', '')))

	error = confirm_sales_deduction(
		sales_line,
		g.warehouse_user,
		warehouse.id,
		int(selection[1]),
	)
	if error:
		flash(error, 'danger')
	else:
		try:
			db.session.commit()
		except SQLAlchemyError:
			db.session.rollback()
			flash('تعذر تأكيد خصم الصنف', 'danger')
			return redirect(url_for('warehouse.warehouse_sales', date=request.form.get('date', '')))
		flash('تم الخصم بنجاح', 'success')
	return redirect(url_for('warehouse.warehouse_sales', date=request.form.get('date', '')))


@warehouse_bp.route('/warehouses/<int:warehouse_id>/archive', methods=['POST'])
@warehouse_login_required
@warehouse_admin_required
def warehouse_archive(warehouse_id):
	warehouse = _warehouse_for_current_user(warehouse_id)
	if warehouse.is_active and any(stock.quantity > 0 for stock in warehouse.stocks):
		flash('لا يمكن إيقاف مخزن يحتوي على أرصدة. انقل أو سوِّ الأرصدة أولًا.', 'danger')
	else:
		warehouse.is_active = not warehouse.is_active
		db.session.commit()
		flash('تم تحديث حالة المخزن', 'success')
	return redirect(url_for('warehouse.warehouse_list'))


def _create_warehouse_stock(warehouse, product, opening_quantity, user, note):
	stock = WarehouseStock(
		warehouse_id=warehouse.id,
		product_id=product.id,
		quantity=opening_quantity,
	)
	db.session.add(stock)
	if opening_quantity > 0:
		db.session.add(WarehouseStockMovement(
			warehouse_id=warehouse.id,
			product_id=product.id,
			warehouse_user_id=user.id,
			quantity_delta=opening_quantity,
			movement_type='opening',
			note=note,
		))
	db.session.commit()


@warehouse_bp.route('/users', methods=['GET', 'POST'])
@warehouse_login_required
def users():
	return redirect(url_for('employees_list'))


@warehouse_bp.route('/logout')
def logout():
	session.clear()
	flash('تم تسجيل الخروج بنجاح', 'info')
	return redirect(url_for('login'))