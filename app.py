import csv
import io
import os
import qrcode
import requests
from flask import Flask, render_template, request, redirect, url_for, flash, Response, abort
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import sqlite3
from datetime import date

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'stockbase-secret-2024')

# Renderの永続ディスクは /var/data にマウント。ローカルはカレントディレクトリ
_DATA_DIR = os.environ.get('DATA_DIR', '')
DB = os.path.join(_DATA_DIR, 'inventory.db') if _DATA_DIR else 'inventory.db'
UPLOAD_FOLDER = 'static/uploads'
QR_FOLDER = 'static/qrcodes'
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

login_manager = LoginManager(app)
login_manager.login_view = 'login'
login_manager.login_message = 'ログインしてください'


class User(UserMixin):
    def __init__(self, id, username, role):
        self.id = id
        self.username = username
        self.role = role


@login_manager.user_loader
def load_user(user_id):
    with get_db() as conn:
        row = conn.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
    if row:
        return User(row['id'], row['username'], row['role'])
    return None


def get_db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def init_db():
    with get_db() as conn:
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                role TEXT DEFAULT 'staff',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                sku TEXT UNIQUE NOT NULL,
                category TEXT,
                unit_price REAL DEFAULT 0,
                image_path TEXT,
                line_notify_token TEXT,
                low_stock_threshold INTEGER DEFAULT 5,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS stock_movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                type TEXT NOT NULL CHECK(type IN ('IN', 'OUT', 'ADJUST')),
                quantity INTEGER NOT NULL,
                expiry_date TEXT,
                note TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (product_id) REFERENCES products(id)
            );
            CREATE TABLE IF NOT EXISTS stocktakings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                note TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS stocktaking_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stocktaking_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                system_count INTEGER NOT NULL,
                actual_count INTEGER NOT NULL,
                FOREIGN KEY (stocktaking_id) REFERENCES stocktakings(id),
                FOREIGN KEY (product_id) REFERENCES products(id)
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );
        ''')
        # マイグレーション
        for col, definition in [
            ('image_path', 'TEXT'),
            ('low_stock_threshold', 'INTEGER DEFAULT 5'),
            ('expiry_date', 'TEXT'),
        ]:
            try:
                if col == 'expiry_date':
                    conn.execute(f'ALTER TABLE stock_movements ADD COLUMN {col} {definition}')
                else:
                    conn.execute(f'ALTER TABLE products ADD COLUMN {col} {definition}')
            except Exception:
                pass
        # 初期管理者ユーザーがいなければ作成
        if not conn.execute('SELECT 1 FROM users').fetchone():
            conn.execute(
                'INSERT INTO users (username, password, role) VALUES (?, ?, ?)',
                ('admin', generate_password_hash('admin123', method='pbkdf2:sha256'), 'admin')
            )


def get_all_stocks(conn):
    return conn.execute('''
        SELECT p.id, p.name, p.sku, p.category, p.unit_price, p.image_path,
               p.low_stock_threshold,
               COALESCE(SUM(CASE WHEN m.type='IN' THEN m.quantity
                                 WHEN m.type='OUT' THEN -m.quantity
                                 WHEN m.type='ADJUST' THEN m.quantity
                                 ELSE 0 END), 0) AS stock
        FROM products p
        LEFT JOIN stock_movements m ON p.id = m.product_id
        GROUP BY p.id
        ORDER BY p.name
    ''').fetchall()


def send_line_notify(token, message):
    try:
        requests.post(
            'https://notify-api.line.me/api/notify',
            headers={'Authorization': f'Bearer {token}'},
            data={'message': message},
            timeout=5
        )
    except Exception:
        pass


def check_low_stock(conn, product_id, stock, threshold):
    if stock <= threshold:
        row = conn.execute('SELECT name, sku FROM products WHERE id=?', (product_id,)).fetchone()
        token = conn.execute("SELECT value FROM settings WHERE key='line_token'").fetchone()
        if token and token['value']:
            send_line_notify(
                token['value'],
                f'\n⚠️ 在庫不足アラート\n商品: {row["name"]}（{row["sku"]}）\n現在庫: {stock}個\n設定閾値: {threshold}個以下'
            )


def make_qr(product_id, sku):
    img = qrcode.make(sku)
    path = os.path.join(QR_FOLDER, f'qr_{product_id}.png')
    img.save(path)
    return path


# ── 認証 ─────────────────────────────────────────
@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
    if request.method == 'POST':
        username = request.form['username'].strip()
        password = request.form['password']
        with get_db() as conn:
            user = conn.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
        if user and check_password_hash(user['password'], password):
            login_user(User(user['id'], user['username'], user['role']),
                       remember=request.form.get('remember') == 'on')
            return redirect(request.args.get('next') or url_for('index'))
        flash('ユーザー名またはパスワードが違います', 'error')
    return render_template('app/login.html')


@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))


# ── 在庫一覧 ──────────────────────────────────────
@app.route('/')
@login_required
def index():
    today = date.today().isoformat()
    with get_db() as conn:
        stocks = get_all_stocks(conn)
        expiry_alerts = conn.execute('''
            SELECT DISTINCT p.name, p.sku, m.expiry_date
            FROM stock_movements m
            JOIN products p ON m.product_id = p.id
            WHERE m.expiry_date IS NOT NULL AND m.expiry_date != ''
              AND m.expiry_date <= date(?, '+30 days')
              AND m.type = 'IN'
            ORDER BY m.expiry_date
        ''', (today,)).fetchall()
    return render_template('app/index.html', stocks=stocks, expiry_alerts=expiry_alerts, today=today)


# ── ダッシュボード ────────────────────────────────
@app.route('/dashboard')
@login_required
def dashboard():
    with get_db() as conn:
        stocks = get_all_stocks(conn)
        total_value = sum(s['stock'] * s['unit_price'] for s in stocks)
        out_of_stock = sum(1 for s in stocks if s['stock'] <= 0)
        low_stock = sum(1 for s in stocks if 0 < s['stock'] <= s['low_stock_threshold'])
        total_products = len(stocks)

        # 月別入出庫（過去6ヶ月）
        monthly = conn.execute('''
            SELECT strftime('%Y-%m', created_at) AS month,
                   SUM(CASE WHEN type='IN' THEN quantity ELSE 0 END) AS total_in,
                   SUM(CASE WHEN type='OUT' THEN quantity ELSE 0 END) AS total_out
            FROM stock_movements
            WHERE created_at >= date('now', '-6 months')
            GROUP BY month ORDER BY month
        ''').fetchall()

        # 在庫金額トップ5
        top5 = sorted(stocks, key=lambda s: s['stock'] * s['unit_price'], reverse=True)[:5]

        # カテゴリ別在庫数
        categories = conn.execute('''
            SELECT p.category, COUNT(*) AS cnt
            FROM products p
            WHERE p.category IS NOT NULL AND p.category != ''
            GROUP BY p.category
        ''').fetchall()

    return render_template('app/dashboard.html',
        total_value=total_value, out_of_stock=out_of_stock,
        low_stock=low_stock, total_products=total_products,
        monthly=monthly, top5=top5, categories=categories
    )


# ── 商品管理 ──────────────────────────────────────
@app.route('/products')
@login_required
def products():
    with get_db() as conn:
        products = conn.execute('SELECT * FROM products ORDER BY name').fetchall()
    return render_template('app/products.html', products=products)


@app.route('/products/new', methods=['GET', 'POST'])
@login_required
def new_product():
    if request.method == 'POST':
        name = request.form['name'].strip()
        sku = request.form['sku'].strip()
        category = request.form['category'].strip()
        unit_price = request.form['unit_price'] or 0
        threshold = request.form.get('low_stock_threshold') or 5
        if not name or not sku:
            flash('商品名とSKUは必須です', 'error')
            return render_template('app/product_form.html', product=None)
        image_path = None
        file = request.files.get('image')
        if file and allowed_file(file.filename):
            filename = secure_filename(f"{sku}_{file.filename}")
            file.save(os.path.join(UPLOAD_FOLDER, filename))
            image_path = f'uploads/{filename}'
        try:
            with get_db() as conn:
                cur = conn.execute(
                    'INSERT INTO products (name, sku, category, unit_price, image_path, low_stock_threshold) VALUES (?, ?, ?, ?, ?, ?)',
                    (name, sku, category, float(unit_price), image_path, int(threshold))
                )
                make_qr(cur.lastrowid, sku)
            flash('商品を登録しました', 'success')
            return redirect(url_for('products'))
        except sqlite3.IntegrityError:
            flash('このSKUはすでに使用されています', 'error')
    return render_template('app/product_form.html', product=None)


@app.route('/products/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def edit_product(id):
    with get_db() as conn:
        product = conn.execute('SELECT * FROM products WHERE id=?', (id,)).fetchone()
    if not product:
        return redirect(url_for('products'))
    if request.method == 'POST':
        name = request.form['name'].strip()
        sku = request.form['sku'].strip()
        category = request.form['category'].strip()
        unit_price = request.form['unit_price'] or 0
        threshold = request.form.get('low_stock_threshold') or 5
        image_path = product['image_path']
        file = request.files.get('image')
        if file and allowed_file(file.filename):
            filename = secure_filename(f"{sku}_{file.filename}")
            file.save(os.path.join(UPLOAD_FOLDER, filename))
            image_path = f'uploads/{filename}'
        try:
            with get_db() as conn:
                conn.execute(
                    'UPDATE products SET name=?, sku=?, category=?, unit_price=?, image_path=?, low_stock_threshold=? WHERE id=?',
                    (name, sku, category, float(unit_price), image_path, int(threshold), id)
                )
            make_qr(id, sku)
            flash('商品情報を更新しました', 'success')
            return redirect(url_for('products'))
        except sqlite3.IntegrityError:
            flash('このSKUはすでに使用されています', 'error')
    return render_template('app/product_form.html', product=product)


@app.route('/products/<int:id>/delete', methods=['POST'])
@login_required
def delete_product(id):
    with get_db() as conn:
        conn.execute('DELETE FROM stock_movements WHERE product_id=?', (id,))
        conn.execute('DELETE FROM stocktaking_items WHERE product_id=?', (id,))
        conn.execute('DELETE FROM products WHERE id=?', (id,))
    flash('商品を削除しました', 'success')
    return redirect(url_for('products'))


@app.route('/products/<int:id>/qr')
@login_required
def product_qr(id):
    with get_db() as conn:
        product = conn.execute('SELECT * FROM products WHERE id=?', (id,)).fetchone()
    if not product:
        abort(404)
    qr_path = f'qrcodes/qr_{id}.png'
    if not os.path.exists(os.path.join('static', qr_path)):
        make_qr(id, product['sku'])
    return render_template('app/product_qr.html', product=product, qr_path=qr_path)


# ── 入出庫登録 ────────────────────────────────────
@app.route('/movement/new', methods=['GET', 'POST'])
@login_required
def new_movement():
    with get_db() as conn:
        prods = conn.execute('SELECT * FROM products ORDER BY name').fetchall()
    if request.method == 'POST':
        product_id = int(request.form['product_id'])
        move_type = request.form['type']
        quantity = int(request.form['quantity'])
        expiry_date = request.form.get('expiry_date', '').strip() or None
        note = request.form['note'].strip()
        if quantity <= 0:
            flash('数量は1以上を入力してください', 'error')
            return render_template('app/movement_form.html', products=prods)
        with get_db() as conn:
            stocks = get_all_stocks(conn)
            stock_map = {s['id']: s for s in stocks}
            current = stock_map.get(product_id)
            current_stock = current['stock'] if current else 0
            threshold = current['low_stock_threshold'] if current else 5
            if move_type == 'OUT' and current_stock < quantity:
                flash(f'在庫不足です（現在庫: {current_stock}）', 'error')
                return render_template('app/movement_form.html', products=prods)
            conn.execute(
                'INSERT INTO stock_movements (product_id, type, quantity, expiry_date, note) VALUES (?, ?, ?, ?, ?)',
                (product_id, move_type, quantity, expiry_date, note)
            )
            new_stock = current_stock + quantity if move_type == 'IN' else current_stock - quantity
            check_low_stock(conn, product_id, new_stock, threshold)
        label = '入庫' if move_type == 'IN' else '出庫'
        flash(f'{label}を記録しました', 'success')
        return redirect(url_for('index'))
    return render_template('app/movement_form.html', products=prods)


# ── 在庫履歴・CSV出力 ─────────────────────────────
@app.route('/history')
@login_required
def history():
    with get_db() as conn:
        movements = conn.execute('''
            SELECT m.id, p.name, p.sku, m.type, m.quantity, m.expiry_date, m.note, m.created_at
            FROM stock_movements m
            JOIN products p ON m.product_id = p.id
            ORDER BY m.created_at DESC LIMIT 200
        ''').fetchall()
    return render_template('app/history.html', movements=movements)


@app.route('/history/export')
@login_required
def export_history():
    with get_db() as conn:
        movements = conn.execute('''
            SELECT m.created_at, p.name, p.sku, p.category,
                   m.type, m.quantity, m.expiry_date, m.note
            FROM stock_movements m
            JOIN products p ON m.product_id = p.id
            ORDER BY m.created_at DESC
        ''').fetchall()

    def type_label(t):
        return {'IN': '入庫', 'OUT': '出庫', 'ADJUST': '棚卸調整'}.get(t, t)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['日時', '商品名', 'SKU', 'カテゴリ', '区分', '数量', '有効期限', '備考'])
    for m in movements:
        writer.writerow([
            m['created_at'][:16], m['name'], m['sku'], m['category'] or '',
            type_label(m['type']), m['quantity'], m['expiry_date'] or '', m['note'] or ''
        ])
    filename = f"stockbase_{date.today().isoformat()}.csv"
    return Response('\ufeff' + output.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': f'attachment; filename={filename}'})


# ── 棚卸し ────────────────────────────────────────
@app.route('/stocktaking', methods=['GET', 'POST'])
@login_required
def stocktaking():
    with get_db() as conn:
        stocks = get_all_stocks(conn)
    if request.method == 'POST':
        note = request.form.get('note', '').strip()
        with get_db() as conn:
            cur = conn.execute('INSERT INTO stocktakings (note) VALUES (?)', (note,))
            session_id = cur.lastrowid
            stocks = get_all_stocks(conn)
            for s in stocks:
                actual = request.form.get(f'actual_{s["id"]}', '').strip()
                if actual == '':
                    continue
                actual = int(actual)
                diff = actual - s['stock']
                conn.execute(
                    'INSERT INTO stocktaking_items (stocktaking_id, product_id, system_count, actual_count) VALUES (?, ?, ?, ?)',
                    (session_id, s['id'], s['stock'], actual)
                )
                if diff != 0:
                    conn.execute(
                        'INSERT INTO stock_movements (product_id, type, quantity, note) VALUES (?, ?, ?, ?)',
                        (s['id'], 'ADJUST', diff, f'棚卸調整 #{session_id}')
                    )
        flash('棚卸しを完了しました', 'success')
        return redirect(url_for('stocktaking_history'))
    return render_template('app/stocktaking.html', stocks=stocks)


@app.route('/stocktaking/history')
@login_required
def stocktaking_history():
    with get_db() as conn:
        sessions = conn.execute('SELECT * FROM stocktakings ORDER BY created_at DESC').fetchall()
        result = []
        for s in sessions:
            items = conn.execute('''
                SELECT si.*, p.name, p.sku, (si.actual_count - si.system_count) AS diff
                FROM stocktaking_items si JOIN products p ON si.product_id = p.id
                WHERE si.stocktaking_id=?
            ''', (s['id'],)).fetchall()
            result.append({'session': s, 'items': items})
    return render_template('app/stocktaking_history.html', result=result)


# ── 設定（LINE通知・ユーザー管理） ───────────────
@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    if current_user.role != 'admin':
        flash('管理者のみアクセスできます', 'error')
        return redirect(url_for('index'))
    with get_db() as conn:
        token_row = conn.execute("SELECT value FROM settings WHERE key='line_token'").fetchone()
        line_token = token_row['value'] if token_row else ''
        users = conn.execute('SELECT id, username, role, created_at FROM users ORDER BY id').fetchall()
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'line':
            token = request.form['line_token'].strip()
            with get_db() as conn:
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('line_token', ?)", (token,))
            flash('LINE通知トークンを保存しました', 'success')
        elif action == 'add_user':
            uname = request.form['username'].strip()
            pw = request.form['password']
            role = request.form['role']
            try:
                with get_db() as conn:
                    conn.execute('INSERT INTO users (username, password, role) VALUES (?, ?, ?)',
                                 (uname, generate_password_hash(pw, method='pbkdf2:sha256'), role))
                flash(f'ユーザー「{uname}」を追加しました', 'success')
            except sqlite3.IntegrityError:
                flash('このユーザー名は使用済みです', 'error')
        elif action == 'delete_user':
            uid = request.form['user_id']
            if int(uid) == current_user.id:
                flash('自分自身は削除できません', 'error')
            else:
                with get_db() as conn:
                    conn.execute('DELETE FROM users WHERE id=?', (uid,))
                flash('ユーザーを削除しました', 'success')
        return redirect(url_for('settings'))
    return render_template('app/settings.html', line_token=line_token, users=users)


@app.route('/lp', methods=['GET', 'POST'])
def lp():
    success = False
    if request.method == 'POST':
        company = request.form.get('company', '').strip()
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip()
        plan = request.form.get('plan', '').strip()
        message = request.form.get('message', '').strip()
        with get_db() as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS contacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    company TEXT, name TEXT, email TEXT,
                    plan TEXT, message TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            conn.execute(
                'INSERT INTO contacts (company, name, email, plan, message) VALUES (?, ?, ?, ?, ?)',
                (company, name, email, plan, message)
            )
        success = True
    return render_template('lp/lp.html', success=success)


@app.route('/terms')
def terms():
    return render_template('lp/terms.html', today=date.today().isoformat())


@app.route('/privacy')
def privacy():
    return render_template('lp/privacy.html', today=date.today().isoformat())


@app.route('/static/sw.js')
def sw():
    from flask import send_from_directory
    resp = send_from_directory('static', 'sw.js')
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


if __name__ == '__main__':
    init_db()
    app.run(debug=True, port=5001)
else:
    # gunicorn（Render本番）起動時
    init_db()
