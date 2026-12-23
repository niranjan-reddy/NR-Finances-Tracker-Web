"""Personal finance tracker: SQLite persistence and JSON API."""
import base64
import calendar
import hashlib
import os
import re
import secrets
import smtplib
import sqlite3
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from functools import wraps
from urllib.parse import urlsplit

from flask import Flask, Response, g, jsonify, render_template_string, request, send_from_directory, session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

from exchange_rates import ExchangeRateError, historical_rate
from admin import install_admin
from recurring_detection import detect_recurring
from transfer import export_data, import_data, transaction_key

CURRENCIES = {'EUR', 'USD', 'INR', 'JPY', 'CNY', 'MYR', 'GBP', 'SGD', 'AED'}
CATEGORIES = {'Food', 'Groceries', 'Apparel', 'Household', 'Pets', 'Social Life', 'Transport', 'Culture', 'Beauty', 'Health', 'Education', 'Gift', 'Miscelaneous', 'Bad Debt', 'Taxes', 'Salary', 'Business', 'Investments', 'Other'}
ACCOUNTS = {'Cash', 'Credit Card', 'Bank Account', 'Gift Coupon'}
MAX_OFFSET = 2 ** 63 - 1  # SQLite can't take a bigger number than this
REPORT_MONTHS = {'month': 1, 'quarter': 3, 'half-year': 6, 'year': 12}
FIELDS = ('type', 'date', 'category', 'amount', 'currency', 'account', 'note', 'description')


def create_app(config=None):
    app = Flask(__name__, static_folder='static')
    os.makedirs(app.instance_path, exist_ok=True)
    app.config.update(DATABASE=os.path.join(app.instance_path, 'finance.sqlite3'),
                      SECRET_KEY=os.environ.get('SECRET_KEY'),
                      PERMANENT_SESSION_LIFETIME=timedelta(days=9),
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                      SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE') == '1',
                      MAX_CONTENT_LENGTH=10 * 1024 * 1024)
    if config:
        app.config.update(config)
    if not app.config['SECRET_KEY']:
        key_path = os.path.join(app.instance_path, 'secret.key')
        try:
            with open(key_path, 'x', encoding='utf-8') as key_file:
                key_file.write(secrets.token_hex(32))
        except FileExistsError:
            pass
        with open(key_path, encoding='utf-8') as key_file:
            app.config['SECRET_KEY'] = key_file.read()

    def db():
        if 'db' not in g:
            g.db = sqlite3.connect(app.config['DATABASE'], timeout=30)
            g.db.row_factory = sqlite3.Row
            g.db.execute('PRAGMA foreign_keys=ON')
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        connection = g.pop('db', None)
        if connection is not None:
            connection.close()

    with app.app_context():
        db().executescript('''
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY, name TEXT NOT NULL, userid TEXT NOT NULL UNIQUE COLLATE NOCASE,
          password_hash TEXT NOT NULL, email TEXT NOT NULL, address TEXT NOT NULL,
          country TEXT NOT NULL, currency TEXT NOT NULL, theme TEXT NOT NULL DEFAULT 'Light',
          session_version INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS recurring (
          id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
          type TEXT NOT NULL, date TEXT NOT NULL, end_date TEXT, repeat TEXT NOT NULL,
          category TEXT NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL, account TEXT NOT NULL,
          note TEXT NOT NULL, description TEXT NOT NULL, completed_on TEXT);
        CREATE TABLE IF NOT EXISTS transactions (
          id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
          type TEXT NOT NULL, date TEXT NOT NULL, category TEXT NOT NULL, amount TEXT NOT NULL,
          currency TEXT NOT NULL, account TEXT NOT NULL, note TEXT NOT NULL, description TEXT NOT NULL,
          recurring_id INTEGER REFERENCES recurring(id), UNIQUE(recurring_id, date));
        CREATE INDEX IF NOT EXISTS transaction_user_date ON transactions(user_id, date DESC, id DESC);
        CREATE TABLE IF NOT EXISTS recovery_attempts (ip TEXT NOT NULL, userid TEXT NOT NULL, attempted_at INTEGER NOT NULL);
        ''')
        db().commit()
        connection = db()
        connection.execute('PRAGMA foreign_keys=OFF')
        try:
            connection.execute('BEGIN IMMEDIATE')
            columns = {row['name']: row for row in connection.execute('PRAGMA table_info(recurring)')}
            if columns['end_date']['notnull']:
                connection.execute('''CREATE TABLE recurring_new (
                  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
                  type TEXT NOT NULL, date TEXT NOT NULL, end_date TEXT, repeat TEXT NOT NULL,
                  category TEXT NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL, account TEXT NOT NULL,
                  note TEXT NOT NULL, description TEXT NOT NULL, completed_on TEXT)''')
                completed = 'completed_on' if 'completed_on' in columns else 'NULL'
                connection.execute('''INSERT INTO recurring_new
                  (id,user_id,type,date,end_date,repeat,category,amount,currency,account,note,description,completed_on)
                  SELECT id,user_id,type,date,end_date,repeat,category,amount,currency,account,note,description,''' + completed + ' FROM recurring')
                connection.execute('DROP TABLE recurring')
                connection.execute('ALTER TABLE recurring_new RENAME TO recurring')
            elif 'completed_on' not in columns:
                connection.execute('ALTER TABLE recurring ADD COLUMN completed_on TEXT')
            user_columns = {row['name'] for row in connection.execute('PRAGMA table_info(users)')}
            if 'phone' not in user_columns:
                connection.execute("ALTER TABLE users ADD COLUMN phone TEXT NOT NULL DEFAULT ''")
            if 'status' not in user_columns:
                connection.execute("ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
            connection.execute('CREATE TABLE IF NOT EXISTS blacklist (user_id INTEGER, userid TEXT, email TEXT, phone TEXT)')
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.execute('PRAGMA foreign_keys=ON')

    def auth(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            user = db().execute('SELECT * FROM users WHERE id=?', (session.get('user_id'),)).fetchone()
            if not user or user['session_version'] != session.get('session_version'):
                session.clear()
                return jsonify(error='Please log in.'), 401
            if user['status'] == 'blacklisted':
                session.clear()
                return jsonify(error='Account unavailable. Contact the administrator.'), 403
            if user['status'] == 'blocked' and not ((request.method == 'GET' and request.path in ('/api/me', '/api/stats', '/api/transactions')) or (request.method == 'POST' and request.path == '/api/auth/logout')):
                return jsonify(error='Account blocked. Contact the administrator.'), 403
            g.user = user
            return fn(*args, **kwargs)
        return wrapped

    def public_user(user):
        return {**{key: user[key] for key in ('name', 'userid', 'email', 'phone', 'address', 'country', 'currency', 'theme', 'status')}, 'is_admin': user['id'] == db().execute('SELECT MIN(id) FROM users').fetchone()[0]}

    def login(user):
        session.clear()
        session.permanent = True
        session['user_id'] = user['id']
        session['session_version'] = user['session_version']

    def validate(data):
        kind = str(data.get('type', '')).strip().lower()
        kind = {'income': 'Income', 'expense': 'Expense', 'expenditure': 'Expense'}.get(kind)
        if not kind:
            raise ValueError('Type must be Income or Expense.')
        try:
            day = date.fromisoformat(str(data.get('date', ''))).isoformat()
            amount = Decimal(str(data.get('amount', '')))
            if not amount.is_finite() or amount <= 0 or amount > Decimal('999999999999') or amount.as_tuple().exponent < -2:
                raise ValueError()
        except (ValueError, InvalidOperation):
            raise ValueError('Enter a valid date and positive amount with at most two decimal places.')
        currency = str(data.get('currency', '')).upper()
        category, account = str(data.get('category', '')).strip(), str(data.get('account', '')).strip()
        if currency not in CURRENCIES or not category or len(category) > 200 or account not in ACCOUNTS:
            raise ValueError('Invalid currency, category or account.')
        note, description = str(data.get('note', '')).strip(), str(data.get('description', '')).strip()
        if len(note) > 500 or len(description) > 5000:
            raise ValueError('Note or description is too long.')
        return (kind, day, category, format(amount.quantize(Decimal('.01')), 'f'), currency, account, note, description)

    def insert_transaction(values, recurring_id=None):
        return db().execute('INSERT OR IGNORE INTO transactions (user_id,type,date,category,amount,currency,account,note,description,recurring_id) VALUES (?,?,?,?,?,?,?,?,?,?)', (g.user['id'], *values, recurring_id))

    def occurrence(start, frequency, n):
        if frequency in ('Day', 'Week'):
            return start + timedelta(days=n * (1 if frequency == 'Day' else 7))
        months = {'Month': 1, 'Quarter': 3, '6 months': 6, 'Year': 12}[frequency] * n
        index = start.year * 12 + start.month - 1 + months
        year, month = divmod(index, 12)
        return date(year, month + 1, min(start.day, calendar.monthrange(year, month + 1)[1]))

    def materialize(commit=True):
        if g.user['status'] == 'blocked':
            return
        today = date.today()
        for rule in db().execute('SELECT * FROM recurring WHERE user_id=? AND date<=?', (g.user['id'], today.isoformat())).fetchall():
            start = date.fromisoformat(rule['date'])
            end = min([today] + [date.fromisoformat(rule[field]) for field in ('end_date', 'completed_on') if rule[field]])
            n = 0
            while True:
                try:
                    day = occurrence(start, rule['repeat'], n)
                except (OverflowError, ValueError):
                    break
                if day > end:
                    break
                values = tuple(day.isoformat() if field == 'date' else rule[field] for field in FIELDS)
                insert_transaction(values, rule['id'])
                n += 1
        if commit:
            db().commit()

    def validate_schedule(data):
        values = validate(data)
        raw_end = data.get('end_date')
        try:
            end = date.fromisoformat(str(raw_end)) if raw_end not in (None, '') else None
        except ValueError:
            raise ValueError('Enter a valid end date.')
        frequency = str(data.get('repeat', ''))
        if (end and end < date.fromisoformat(values[1])) or frequency not in {'Day', 'Week', 'Month', 'Quarter', '6 months', 'Year'}:
            raise ValueError('Invalid repeat interval or end date.')
        return values, end.isoformat() if end else None, frequency

    @app.errorhandler(ValueError)
    def bad_value(error):
        return jsonify(error=str(error)), 400

    @app.errorhandler(ExchangeRateError)
    def rate_unavailable(error):
        return jsonify(error=str(error)), 503

    @app.get('/')
    def index():
        return send_from_directory(app.static_folder, 'index.html')

    @app.post('/api/password-recovery')
    def password_recovery():
        base = os.environ.get('PUBLIC_BASE_URL', '').rstrip('/')
        parsed = urlsplit(base)
        if (not os.environ.get('SMTP_HOST') or not os.environ.get('SMTP_FROM') or
                not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment or
                not (parsed.scheme == 'https' or (parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1', '::1')))):
            return jsonify(error='Password recovery is not configured. Contact the administrator.'), 503
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ValueError('Enter your user ID, contact and name.')
        userid, contact, name = (str(data.get(field, '')).strip() for field in ('userid', 'contact', 'name'))
        if not all((userid, contact, name)) or max(map(len, (userid, contact, name))) > 255:
            raise ValueError('Enter your user ID, contact and name.')
        now = int(time.time())
        ip = request.remote_addr or 'unknown'
        connection = db()
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('DELETE FROM recovery_attempts WHERE attempted_at<?', (now - 900,))
            count = connection.execute('SELECT COUNT(*) FROM recovery_attempts WHERE ip=? OR userid=? COLLATE NOCASE', (ip, userid)).fetchone()[0]
            if count < 5:
                connection.execute('INSERT INTO recovery_attempts VALUES (?,?,?)', (ip, userid, now))
        message = 'If the details match an account, a password reset link will be sent to its registered email address.'
        if count >= 5:
            return jsonify(message=message)
        user = connection.execute('SELECT * FROM users WHERE userid=?', (userid,)).fetchone()
        phone = re.sub(r'\D', '', contact)
        if (user and name.casefold() in user['name'].casefold() and
                (contact.casefold() == user['email'].casefold() or ('@' not in contact and phone and phone == user['phone']))):
            serializer = URLSafeTimedSerializer(app.secret_key, salt='password-recovery')
            fingerprint = hashlib.sha256(user['password_hash'].encode()).hexdigest()
            token = serializer.dumps([user['id'], user['session_version'], fingerprint])
            try:
                email = EmailMessage()
                email['Subject'], email['From'], email['To'] = 'Password reset', os.environ['SMTP_FROM'], user['email']
                email.set_content(f'Use this link within 30 minutes to reset your password:\n\n{base}/reset-password/{token}\n\nIf you did not request this, ignore this email.')
                with smtplib.SMTP(os.environ['SMTP_HOST'], int(os.environ.get('SMTP_PORT', '587')), timeout=15) as smtp:
                    if os.environ.get('SMTP_STARTTLS', '1') == '1':
                        smtp.starttls()
                    if os.environ.get('SMTP_USER'):
                        smtp.login(os.environ['SMTP_USER'], os.environ.get('SMTP_PASSWORD', ''))
                    smtp.send_message(email)
            except (OSError, ValueError, smtplib.SMTPException):
                app.logger.exception('Password recovery email delivery failed')
        return jsonify(message=message)

    @app.route('/reset-password/<token>', methods=['GET', 'POST'])
    def reset_password(token):
        serializer = URLSafeTimedSerializer(app.secret_key, salt='password-recovery')
        try:
            user_id, version, fingerprint = serializer.loads(token, max_age=1800)
            user = db().execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
            valid = user and user['session_version'] == version and secrets.compare_digest(hashlib.sha256(user['password_hash'].encode()).hexdigest(), fingerprint)
        except (BadSignature, SignatureExpired, ValueError, TypeError):
            valid = False
        message = ''
        if valid and request.method == 'POST':
            password = request.form.get('password', '')
            if not 8 <= len(password) <= 1024 or password != request.form.get('confirm', ''):
                message = 'Passwords must match and contain 8 to 1024 characters.'
            else:
                with db():
                    result = db().execute('UPDATE users SET password_hash=?, session_version=session_version+1 WHERE id=? AND session_version=? AND password_hash=?',
                                          (generate_password_hash(password), user['id'], version, user['password_hash']))
                valid = False
                message = 'Password changed. You can now sign in.' if result.rowcount else 'This reset link is invalid or expired.'
                session.clear()
        elif not valid:
            message = 'This reset link is invalid or expired.'
        response = app.make_response(render_template_string('''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Reset password</title></head><body><main><h1>Reset password</h1>{% if message %}<p role="status">{{ message }}</p>{% endif %}{% if valid %}<form method="post"><label>New password <input type="password" name="password" minlength="8" maxlength="1024" required autocomplete="new-password"></label><br><label>Confirm password <input type="password" name="confirm" minlength="8" maxlength="1024" required autocomplete="new-password"></label><br><button type="submit">Reset password</button></form>{% endif %}<p><a href="/">Return to login</a></p></main></body></html>''', valid=valid, message=message))
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        return response

    @app.post('/api/auth/register')
    def register():
        data = request.get_json(silent=True) or {}
        values = [str(data.get(k, '')).strip() for k in ('name', 'userid', 'email', 'address', 'country', 'currency')]
        phone = re.sub(r'\D', '', str(data.get('phone', '')))
        password = str(data.get('password', ''))
        if any(not x or len(x) > 255 for x in values) or not phone or len(phone) > 50 or len(password) < 8 or len(password) > 1024 or values[-1].upper() not in CURRENCIES or '@' not in values[2]:
            raise ValueError('Complete all fields, provide a valid email and use a password of at least 8 characters.')
        values[-1] = values[-1].upper()
        try:
            db().execute('BEGIN IMMEDIATE')
            if db().execute('SELECT 1 FROM blacklist WHERE userid=? COLLATE NOCASE OR email=? COLLATE NOCASE OR phone=?', (values[1], values[2], phone)).fetchone():
                db().rollback()
                return jsonify(error='Registration unavailable. Contact the administrator.'), 403
            cursor = db().execute('INSERT INTO users (name,userid,email,address,country,currency,password_hash,phone,session_version) VALUES (?,?,?,?,?,?,?,?,?)', (*values, generate_password_hash(password), phone, secrets.randbits(62)))
            db().commit()
        except sqlite3.IntegrityError:
            return jsonify(error='User ID already exists.'), 409
        user = db().execute('SELECT * FROM users WHERE id=?', (cursor.lastrowid,)).fetchone()
        login(user)
        return jsonify(public_user(user)), 201

    @app.post('/api/auth/login')
    def authenticate():
        data = request.get_json(silent=True) or {}
        user = db().execute('SELECT * FROM users WHERE userid=?', (str(data.get('userid', '')).strip(),)).fetchone()
        if not user or not check_password_hash(user['password_hash'], str(data.get('password', ''))):
            return jsonify(error='Invalid user ID or password.'), 401
        if user['status'] == 'blacklisted':
            return jsonify(error='Account unavailable. Contact the administrator.'), 403
        login(user)
        return jsonify(public_user(user))

    @app.post('/api/auth/logout')
    @auth
    def logout():
        db().execute('UPDATE users SET session_version=session_version+1 WHERE id=?', (g.user['id'],))
        db().commit()
        session.clear()
        return jsonify(ok=True)

    @app.route('/api/me', methods=['GET', 'PUT'])
    @auth
    def me():
        if request.method == 'PUT':
            data = request.get_json(silent=True) or {}
            currency = str(data.get('currency', g.user['currency'])).upper()
            theme = str(data.get('theme', g.user['theme'])).capitalize()
            if currency not in CURRENCIES or theme not in {'Light', 'Dark', 'Vivid', 'Pride'}:
                raise ValueError('Invalid currency or theme.')
            db().execute('UPDATE users SET currency=?,theme=? WHERE id=?', (currency, theme, g.user['id']))
            db().commit()
            g.user = db().execute('SELECT * FROM users WHERE id=?', (g.user['id'],)).fetchone()
        return jsonify(public_user(g.user))

    def transaction_filters(args):
        """Build the extra WHERE conditions for the transaction filters. Blank filters are skipped."""
        where, params = '', []
        kind = args.get('type', '').strip().capitalize()
        if kind:
            if kind not in ('Income', 'Expense'):
                raise ValueError('Type must be Income or Expense.')
            where += ' AND type=?'
            params.append(kind)
        for field in ('category', 'account'):
            value = args.get(field, '').strip()
            if value:
                where += f' AND {field}=?'
                params.append(value)
        bounds = {}
        for name, operator in (('from', '>='), ('to', '<=')):
            value = args.get(name, '').strip()
            if value:
                try:
                    bounds[name] = date.fromisoformat(value).isoformat()
                except ValueError as exc:
                    raise ValueError('Enter valid filter dates.') from exc
                where += f' AND date{operator}?'
                params.append(bounds[name])
        if len(bounds) == 2 and bounds['from'] > bounds['to']:
            raise ValueError('The start date must be on or before the end date.')
        search = args.get('q', '').strip()
        if search:
            pattern = '%' + re.sub(r'([\\%_])', r'\\\1', search) + '%'
            where += " AND (description LIKE ? ESCAPE '\\' OR note LIKE ? ESCAPE '\\' OR category LIKE ? ESCAPE '\\')"
            params += [pattern] * 3
        return where, params

    @app.route('/api/transactions', methods=['GET', 'POST'])
    @auth
    def transactions():
        if request.method == 'POST':
            insert_transaction(validate(request.get_json(silent=True) or {}))
            db().commit()
            return jsonify(ok=True), 201
        materialize()
        try:
            limit = max(1, min(100, int(request.args.get('limit', 25))))
            offset = max(0, int(request.args.get('offset', 0)))
        except ValueError:
            raise ValueError('Invalid pagination.')
        if offset > MAX_OFFSET:
            raise ValueError('Invalid pagination.')
        where, params = transaction_filters(request.args)
        rows = db().execute('SELECT id,type,date,category,amount,currency,account,note,description,recurring_id FROM transactions WHERE user_id=?' + where + ' ORDER BY date DESC,id DESC LIMIT ? OFFSET ?', (g.user['id'], *params, limit, offset)).fetchall()
        return jsonify([dict(row) for row in rows])

    @app.put('/api/transactions/<int:transaction_id>')
    @auth
    def update_transaction(transaction_id):
        with db():
            db().execute('BEGIN IMMEDIATE')
            row = db().execute('SELECT recurring_id FROM transactions WHERE id=? AND user_id=?', (transaction_id, g.user['id'])).fetchone()
            if not row:
                return jsonify(error='Transaction not found.'), 404
            if row['recurring_id'] is not None:
                return jsonify(error='Recurring transactions cannot be edited individually.'), 403
            values = validate(request.get_json(silent=True) or {})
            db().execute('UPDATE transactions SET type=?,date=?,category=?,amount=?,currency=?,account=?,note=?,description=? WHERE id=? AND user_id=? AND recurring_id IS NULL', (*values, transaction_id, g.user['id']))
        return jsonify(ok=True)

    @app.route('/api/recurring', methods=['GET', 'POST'])
    @auth
    def recurring():
        if request.method == 'GET':
            materialize()
            return jsonify([dict(r) for r in db().execute('SELECT id,type,date,end_date,repeat,category,amount,currency,account,note,description,completed_on FROM recurring WHERE user_id=? ORDER BY date DESC,id DESC', (g.user['id'],))])
        data = request.get_json(silent=True) or {}
        values, end, frequency = validate_schedule(data)
        with db():
            db().execute('INSERT INTO recurring (user_id,type,date,category,amount,currency,account,note,description,end_date,repeat) VALUES (?,?,?,?,?,?,?,?,?,?,?)', (g.user['id'], *values, end, frequency))
            materialize(commit=False)
        return jsonify(ok=True), 201

    @app.put('/api/recurring/<int:rule_id>')
    @auth
    def update_recurring(rule_id):
        data = request.get_json(silent=True) or {}
        with db():
            db().execute('BEGIN IMMEDIATE')
            rule = db().execute('SELECT * FROM recurring WHERE id=? AND user_id=?', (rule_id, g.user['id'])).fetchone()
            if not rule:
                return jsonify(error='Schedule not found.'), 404
            merged = dict(rule)
            merged.update(data)
            values, end, frequency = validate_schedule(merged)
            db().execute('UPDATE recurring SET type=?,date=?,category=?,amount=?,currency=?,account=?,note=?,description=?,end_date=?,repeat=? WHERE id=? AND user_id=?', (*values, end, frequency, rule_id, g.user['id']))
            db().execute('DELETE FROM transactions WHERE recurring_id=? AND user_id=?', (rule_id, g.user['id']))
            materialize(commit=False)
        return jsonify(ok=True)

    @app.post('/api/recurring/<int:rule_id>/complete')
    @auth
    def complete_recurring(rule_id):
        with db():
            db().execute('BEGIN IMMEDIATE')
            rule = db().execute('SELECT * FROM recurring WHERE id=? AND user_id=?', (rule_id, g.user['id'])).fetchone()
            if not rule:
                return jsonify(error='Schedule not found.'), 404
            materialize(commit=False)
            db().execute('UPDATE recurring SET completed_on=COALESCE(completed_on, ?) WHERE id=? AND user_id=?', (date.today().isoformat(), rule_id, g.user['id']))
        return jsonify(ok=True)

    @app.get('/api/stats')
    @auth
    def stats():
        materialize()
        today = date.today()
        first, last, start, size = '', today.isoformat(), None, 0
        if 'period' in request.args:
            size = REPORT_MONTHS.get(request.args.get('period'))
            if size is None:
                raise ValueError('Invalid report period.')
            try:
                anchor = date.fromisoformat(request.args.get('date', today.isoformat()))
            except ValueError as exc:
                raise ValueError('Invalid report date.') from exc
            start = date(anchor.year, ((anchor.month - 1) // size) * size + 1, 1)
            end_month = start.month + size - 1
            end = date(start.year, end_month, calendar.monthrange(start.year, end_month)[1])
            first, last = start.isoformat(), min(last, end.isoformat())
        # Load only the selected dates, so a missing rate from another year doesn't break this report.
        original_rows = db().execute('SELECT id,type,date,category,amount,currency,account FROM transactions WHERE user_id=? AND date>=? AND date<=?', (g.user['id'], first, last)).fetchall()
        rates = {}
        rows = []
        for original in original_rows:
            row = dict(original)
            rate_key = (row['date'], row['currency'])
            if rate_key not in rates:
                rates[rate_key] = historical_rate(db(), *rate_key, g.user['currency'])
                # Save each rate as we get it. If a later one fails we don't have to fetch this one
                # again, and the database isn't locked while we wait on the network.
                if db().in_transaction:
                    db().commit()
            row['amount'] = Decimal(row['amount']) * rates[rate_key]
            rows.append(row)
        def totals(items):
            inc = sum((Decimal(r['amount']) for r in items if r['type'] == 'Income'), Decimal(0))
            out = sum((Decimal(r['amount']) for r in items if r['type'] == 'Expense'), Decimal(0))
            return {'income': float(inc), 'expenses': float(out), 'balance': float(inc - out)}
        def foreign_totals(items):
            originals = {r['id']: r for r in original_rows}
            return [{'type': kind, 'currency': code,
                     'total': float(sum((Decimal(originals[r['id']]['amount']) for r in items if r['type'] == kind and r['currency'] == code), Decimal(0))),
                     'converted_total': float(sum((r['amount'] for r in items if r['type'] == kind and r['currency'] == code), Decimal(0)))}
                    for kind in ('Income', 'Expense')
                    for code in sorted({r['currency'] for r in items if r['type'] == kind and r['currency'] != g.user['currency']})]
        if start is not None:
            categories = [{'type': kind, 'category': category,
                           'total': float(sum((r['amount'] for r in rows if r['type'] == kind and r['category'] == category), Decimal(0)))}
                          for kind in ('Income', 'Expense') for category in sorted({r['category'] for r in rows if r['type'] == kind})]
            monthly = [{'month': f'{start.year}-{m:02}', **totals([r for r in rows if r['date'].startswith(f'{start.year}-{m:02}')])}
                       for m in range(start.month, start.month + size)]
            return jsonify(**totals(rows), categories=categories, monthly=monthly, currency=g.user['currency'], foreign_totals=foreign_totals(rows))
        ytd = [r for r in rows if r['date'].startswith(str(today.year))]
        month = [r for r in ytd if r['date'].startswith(today.strftime('%Y-%m'))]
        year_totals = totals(ytd)
        overall = totals(rows)
        years = max(1, today.year - min((int(r['date'][:4]) for r in rows), default=today.year) + 1)
        periods = {'month': totals(month), 'ytd': year_totals,
                   'monthly_average': {k: v / today.month for k, v in year_totals.items()},
                   'yearly_average': {k: v / years for k, v in overall.items()}}
        accounts = [{'account': a, **totals([r for r in ytd if r['account'] == a])} for a in sorted(ACCOUNTS)]
        categories = []
        for kind in ('Income', 'Expense'):
            for category in sorted({r['category'] for r in ytd if r['type'] == kind}):
                categories.append({'type': kind, 'category': category, 'total': float(sum((Decimal(r['amount']) for r in ytd if r['type'] == kind and r['category'] == category), Decimal(0)))})
        monthly = [{'month': f'{today.year}-{m:02}', **totals([r for r in ytd if r['date'].startswith(f'{today.year}-{m:02}')])} for m in range(1, 13)]
        foreign_expenses = []
        for code in sorted({r['currency'] for r in ytd if r['type'] == 'Expense' and r['currency'] != g.user['currency']}):
            matching = [r for r in ytd if r['type'] == 'Expense' and r['currency'] == code]
            original_total = sum((Decimal(r['amount']) for r in original_rows if r['currency'] == code and r['type'] == 'Expense' and r['date'].startswith(str(today.year))), Decimal(0))
            foreign_expenses.append({'currency': code, 'total': float(original_total), 'converted_total': float(sum((r['amount'] for r in matching), Decimal(0)))})
        available_months = sorted({r['date'][:7] for r in rows})
        return jsonify(**year_totals, accounts=accounts, categories=categories, monthly=monthly, periods=periods, currency=g.user['currency'], foreign_expenses=foreign_expenses, foreign_totals=foreign_totals(ytd), available_months=available_months)

    @app.get('/api/export')
    @auth
    def export():
        materialize()
        format_name = request.args.get('format', 'csv').lower()
        rows = db().execute('SELECT ' + ','.join(FIELDS) + ' FROM transactions WHERE user_id=? ORDER BY date DESC,id DESC', (g.user['id'],))
        content, mimetype = export_data(FIELDS, (tuple(row) for row in rows), format_name)
        return Response(content, mimetype=mimetype, headers={'Content-Disposition': f'attachment; filename=finance-backup.{format_name}'})

    @app.post('/api/import')
    @auth
    def import_csv():
        upload = request.files.get('file')
        if not upload:
            raise ValueError('Choose a CSV or XLSX file.')
        rows = [validate(row) for row in import_data(upload, FIELDS)]
        connection = db()
        try:
            connection.execute('BEGIN IMMEDIATE')
            materialize(commit=False)
            existing = {transaction_key(FIELDS, row) for row in connection.execute(
                'SELECT ' + ','.join(FIELDS) + ' FROM transactions WHERE user_id=?', (g.user['id'],))}
            inserted = []
            duplicates = 0
            for values in rows:
                key = transaction_key(FIELDS, values)
                if key in existing:
                    duplicates += 1
                    continue
                inserted.append(insert_transaction(values).lastrowid)
                existing.add(key)
            detected = detect_recurring(connection, g.user['id'], inserted)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        return jsonify(imported=len(inserted), duplicates=duplicates, recurring_detected=detected)

    def send_mail(recipient, subject, filename, content, maintype, subtype):
        host = os.environ.get('SMTP_HOST')
        sender = os.environ.get('SMTP_FROM')
        if not host or not sender:
            return jsonify(error='Email is not configured on this server.'), 503
        if not recipient or '\n' in recipient or '\r' in recipient or '@' not in recipient:
            raise ValueError('Enter a valid email address.')
        message = EmailMessage()
        message['Subject'], message['From'], message['To'] = subject, sender, recipient
        message.set_content('Your requested finance report is attached.')
        message.add_attachment(content, maintype=maintype, subtype=subtype, filename=filename)
        try:
            with smtplib.SMTP(host, int(os.environ.get('SMTP_PORT', '587')), timeout=15) as smtp:
                if os.environ.get('SMTP_STARTTLS', '1') == '1':
                    smtp.starttls()
                if os.environ.get('SMTP_USER'):
                    smtp.login(os.environ['SMTP_USER'], os.environ.get('SMTP_PASSWORD', ''))
                smtp.send_message(message)
        except (OSError, smtplib.SMTPException):
            return jsonify(error='Unable to send email; check server configuration.'), 502
        return jsonify(ok=True)

    @app.post('/api/email-export')
    @auth
    def email_export():
        data = request.get_json(silent=True) or {}
        return send_mail(str(data.get('email', '')), 'Finance backup', 'finance-backup.csv', export().get_data(), 'text', 'csv')

    @app.post('/api/email-summary')
    @auth
    def email_summary():
        data = request.get_json(silent=True) or {}
        image = str(data.get('image', ''))
        try:
            if not image.startswith('data:image/png;base64,'):
                raise ValueError()
            content = base64.b64decode(image.split(',', 1)[1], validate=True)
            if not content.startswith(b'\x89PNG\r\n\x1a\n'):
                raise ValueError()
        except (ValueError, TypeError):
            raise ValueError('Invalid PNG image.')
        return send_mail(str(data.get('email', '')), 'Finance summary', 'finance-summary.png', content, 'image', 'png')

    install_admin(app, db, auth, materialize, validate, FIELDS)
    return app


if __name__ == '__main__':
    app = create_app()
    app.run(host=os.environ.get('HOST', '127.0.0.1'), port=int(os.environ.get('PORT', '5000')))