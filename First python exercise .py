# banking_app.py
from flask import Flask, g, render_template_string, request, redirect, url_for, flash
import sqlite3
from decimal import Decimal, ROUND_HALF_UP, getcontext
from datetime import datetime
import os

# --- Configuration ---
DATABASE = "banking.db"
WITHDRAWAL_FEE_PERCENT = Decimal("3.33")  # percent

# Set Decimal precision
getcontext().prec = 28

# --- Flask app ---
app = Flask(__name__)
app.secret_key = "dev_secret_key_change_me"

# --- Database helpers ---
def get_db():
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE, detect_types=sqlite3.PARSE_DECLTYPES)
        db.row_factory = sqlite3.Row
    return db

def init_db():
    db = get_db()
    cur = db.cursor()
    cur.executescript("""
    CREATE TABLE IF NOT EXISTS customers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fullname TEXT NOT NULL,
        email TEXT,
        phone TEXT,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        customer_id INTEGER NOT NULL,
        account_number TEXT UNIQUE NOT NULL,
        balance TEXT NOT NULL DEFAULT '0.00',
        created_at TEXT NOT NULL,
        FOREIGN KEY(customer_id) REFERENCES customers(id)
    );

    CREATE TABLE IF NOT EXISTS transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id INTEGER NOT NULL,
        type TEXT NOT NULL, -- deposit, withdrawal, fee, expense
        amount TEXT NOT NULL,
        balance_after TEXT NOT NULL,
        description TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY(account_id) REFERENCES accounts(id)
    );

    CREATE TABLE IF NOT EXISTS expenses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        amount TEXT NOT NULL,
        note TEXT,
        created_at TEXT NOT NULL
    );
    """)
    db.commit()

@app.before_first_request
def setup():
    if not os.path.exists(DATABASE):
        init_db()
    else:
        # ensure db structure exists (useful when file exists but tables don't)
        init_db()

@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()

# --- Utility functions for Decimal money handling ---
def to_decimal(value):
    """Convert numeric/string to Decimal with 2 decimal places (quantized)."""
    d = Decimal(str(value))
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

def fmt(d):
    """Format Decimal to string with 2 decimals."""
    return f"{to_decimal(d):,.2f}"

def gen_account_number(customer_id):
    ts = datetime.utcnow().strftime("%y%m%d%H%M%S")
    return f"AC{customer_id}{ts}"

# --- Core operations ---
def create_customer(fullname, email=None, phone=None):
    db = get_db()
    cur = db.cursor()
    now = datetime.utcnow().isoformat()
    cur.execute("INSERT INTO customers (fullname, email, phone, created_at) VALUES (?, ?, ?, ?)",
                (fullname, email, phone, now))
    db.commit()
    customer_id = cur.lastrowid
    # create an account for the customer
    account_number = gen_account_number(customer_id)
    cur.execute("INSERT INTO accounts (customer_id, account_number, balance, created_at) VALUES (?, ?, ?, ?)",
                (customer_id, account_number, "0.00", now))
    db.commit()
    return customer_id

def get_customer(customer_id):
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT * FROM customers WHERE id = ?", (customer_id,))
    cust = cur.fetchone()
    if not cust:
        return None
    cur.execute("SELECT * FROM accounts WHERE customer_id = ?", (customer_id,))
    accounts = cur.fetchall()
    return (cust, accounts)

def get_account(account_id):
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT * FROM accounts WHERE id = ?", (account_id,))
    return cur.fetchone()

def deposit(account_id, amount, description=None):
    db = get_db()
    cur = db.cursor()
    amt = to_decimal(amount)
    acc = get_account(account_id)
    if not acc:
        raise ValueError("Account not found")
    current = to_decimal(acc["balance"])
    new_balance = to_decimal(current + amt)
    now = datetime.utcnow().isoformat()
    # update account
    cur.execute("UPDATE accounts SET balance = ? WHERE id = ?", (str(new_balance), account_id))
    # transaction
    cur.execute("""INSERT INTO transactions (account_id, type, amount, balance_after, description, created_at)
                   VALUES (?, 'deposit', ?, ?, ?, ?)""",
                (account_id, str(amt), str(new_balance), description or "Deposit", now))
    db.commit()
    return new_balance

def withdraw(account_id, amount, description=None):
    """
    Withdraw amount from account. Apply fee = amount * WITHDRAWAL_FEE_PERCENT / 100,
    fee rounded to 2 decimals. Two transactions: withdrawal and fee.
    """
    db = get_db()
    cur = db.cursor()
    amt = to_decimal(amount)
    acc = get_account(account_id)
    if not acc:
        raise ValueError("Account not found")
    current = to_decimal(acc["balance"])
    fee = (amt * WITHDRAWAL_FEE_PERCENT / Decimal("100"))
    fee = fee.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total_debit = to_decimal(amt + fee)

    if total_debit > current:
        raise ValueError("Insufficient funds to cover withdrawal + fee")

    new_balance = to_decimal(current - total_debit)
    now = datetime.utcnow().isoformat()
    # update account
    cur.execute("UPDATE accounts SET balance = ? WHERE id = ?", (str(new_balance), account_id))
    # withdrawal transaction
    cur.execute("""INSERT INTO transactions (account_id, type, amount, balance_after, description, created_at)
                   VALUES (?, 'withdrawal', ?, ?, ?, ?)""",
                (account_id, str(amt), str(new_balance), description or "Withdrawal", now))
    # fee transaction (separate)
    cur.execute("""INSERT INTO transactions (account_id, type, amount, balance_after, description, created_at)
                   VALUES (?, 'fee', ?, ?, ?, ?)""",
                (account_id, str(fee), str(new_balance), f"Withdrawal fee {WITHDRAWAL_FEE_PERCENT}%", now))
    db.commit()
    return new_balance, fee

def record_expense(title, amount, note=None):
    db = get_db()
    cur = db.cursor()
    amt = to_decimal(amount)
    now = datetime.utcnow().isoformat()
    cur.execute("INSERT INTO expenses (title, amount, note, created_at) VALUES (?, ?, ?, ?)",
                (title, str(amt), note, now))
    # Optionally, create a central transactions entry (type=expense) without account_id; we'll store account_id NULL for now
    db.commit()
    return cur.lastrowid

# --- Reporting helpers ---
def get_overview():
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT COUNT(*) as cnt FROM customers")
    customers = cur.fetchone()["cnt"]
    cur.execute("SELECT COUNT(*) as cnt FROM accounts")
    accounts = cur.fetchone()["cnt"]
    # total balances
    cur.execute("SELECT SUM(CAST(balance AS REAL)) as total_balance FROM accounts")
    tb = cur.fetchone()["total_balance"] or 0
    # total deposits, withdrawals, fees
    cur.execute("SELECT type, SUM(CAST(amount AS REAL)) as total FROM transactions GROUP BY type")
    totals = {row["type"]: Decimal(str(row["total"] or 0)).quantize(Decimal("0.01")) for row in cur.fetchall()}
    # total expenses
    cur.execute("SELECT SUM(CAST(amount AS REAL)) as total_expenses FROM expenses")
    total_expenses = Decimal(str(cur.fetchone()["total_expenses"] or 0)).quantize(Decimal("0.01"))
    return {
        "customers": customers,
        "accounts": accounts,
        "total_balance": to_decimal(tb),
        "totals": totals,
        "total_expenses": total_expenses
    }

def get_recent_transactions(limit=10):
    db = get_db()
    cur = db.cursor()
    cur.execute("""SELECT t.*, a.account_number, c.fullname
                   FROM transactions t
                   LEFT JOIN accounts a ON a.id = t.account_id
                   LEFT JOIN customers c ON c.id = a.customer_id
                   ORDER BY t.created_at DESC
                   LIMIT ?""", (limit,))
    return cur.fetchall()

# --- Routes & Pages (basic UI using render_template_string for single-file ease) ---
BASE_HTML = """
<!doctype html>
<title>SimpleBank</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
<div class="container py-4">
  <nav class="mb-4">
    <a href="{{ url_for('index') }}" class="btn btn-primary">Dashboard</a>
    <a href="{{ url_for('customers') }}" class="btn btn-secondary">Customers</a>
    <a href="{{ url_for('transactions_page') }}" class="btn btn-secondary">Transactions</a>
    <a href="{{ url_for('expenses_page') }}" class="btn btn-secondary">Expenses</a>
    <a href="{{ url_for('report') }}" class="btn btn-info">General Report</a>
  </nav>
  {% with messages = get_flashed_messages() %}
    {% if messages %}
      <div class="alert alert-info">{{ messages[0] }}</div>
    {% endif %}
  {% endwith %}
  {{ body }}
</div>
"""

@app.route("/")
def index():
    overview = get_overview()
    recent = get_recent_transactions(8)
    body = render_template_string("""
    <h1>Dashboard</h1>
    <div class="row mb-3">
      <div class="col">
        <div class="card p-3">
          <h5>Customers</h5>
          <h3>{{ overview.customers }}</h3>
        </div>
      </div>
      <div class="col">
        <div class="card p-3">
          <h5>Accounts</h5>
          <h3>{{ overview.accounts }}</h3>
        </div>
      </div>
      <div class="col">
        <div class="card p-3">
          <h5>Total Balances</h5>
          <h3>{{ fmt(overview.total_balance) }}</h3>
        </div>
      </div>
      <div class="col">
        <div class="card p-3">
          <h5>Total Expenses</h5>
          <h3>{{ fmt(overview.total_expenses) }}</h3>
        </div>
      </div>
    </div>

    <h4>Recent Transactions</h4>
    <table class="table table-sm">
      <thead><tr><th>Time</th><th>Customer</th><th>Account</th><th>Type</th><th>Amount</th><th>Balance After</th></tr></thead>
      <tbody>
      {% for t in recent %}
        <tr>
          <td>{{ t['created_at'] }}</td>
          <td>{{ t['fullname'] or '—' }}</td>
          <td>{{ t['account_number'] or '—' }}</td>
          <td>{{ t['type'] }}</td>
          <td>{{ fmt(t['amount']) }}</td>
          <td>{{ fmt(t['balance_after']) }}</td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    """, overview=overview, recent=recent, fmt=fmt)
    return render_template_string(BASE_HTML, body=body)

@app.route("/customers", methods=["GET", "POST"])
def customers():
    db = get_db()
    cur = db.cursor()
    if request.method == "POST":
        fullname = request.form.get("fullname", "").strip()
        email = request.form.get("email", "").strip()
        phone = request.form.get("phone", "").strip()
        if not fullname:
            flash("Full name required")
            return redirect(url_for("customers"))
        cid = create_customer(fullname, email or None, phone or None)
        flash(f"Customer created (id={cid})")
        return redirect(url_for("customers"))
    cur.execute("SELECT c.*, a.id as account_id, a.account_number, a.balance FROM customers c LEFT JOIN accounts a ON a.customer_id=c.id")
    rows = cur.fetchall()
    body = render_template_string("""
    <h2>Customers</h2>
    <form method="post" class="row g-2 mb-3">
      <div class="col-md-4"><input class="form-control" name="fullname" placeholder="Full name"></div>
      <div class="col-md-3"><input class="form-control" name="email" placeholder="Email"></div>
      <div class="col-md-3"><input class="form-control" name="phone" placeholder="Phone"></div>
      <div class="col-md-2"><button class="btn btn-success w-100" type="submit">Create</button></div>
    </form>
    <table class="table table-sm">
      <thead><tr><th>ID</th><th>Name</th><th>Account#</th><th>Balance</th><th>Actions</th></tr></thead>
      <tbody>
      {% for r in rows %}
        <tr>
          <td>{{ r['id'] }}</td>
          <td>{{ r['fullname'] }}</td>
          <td>{{ r['account_number'] or '—' }}</td>
          <td>{{ fmt(r['balance'] or '0.00') }}</td>
          <td>
            {% if r['account_id'] %}
            <a class="btn btn-sm btn-primary" href="{{ url_for('customer_detail', account_id=r['account_id']) }}">Open</a>
            {% else %}
            —
            {% endif %}
          </td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    """, rows=rows, fmt=fmt)
    return render_template_string(BASE_HTML, body=body)

@app.route("/account/<int:account_id>", methods=["GET", "POST"])
def customer_detail(account_id):
    db = get_db()
    cur = db.cursor()
    cur.execute("""SELECT a.*, c.fullname FROM accounts a JOIN customers c ON c.id=a.customer_id WHERE a.id=?""", (account_id,))
    acc = cur.fetchone()
    if not acc:
        flash("Account not found")
        return redirect(url_for("customers"))
    if request.method == "POST":
        action = request.form.get("action")
        amount = request.form.get("amount")
        desc = request.form.get("description", "")
        try:
            if action == "deposit":
                new_bal = deposit(account_id, amount, desc or None)
                flash(f"Deposited {fmt(amount)} — new balance {fmt(new_bal)}")
            elif action == "withdraw":
                new_bal, fee = withdraw(account_id, amount, desc or None)
                flash(f"Withdrew {fmt(amount)} with fee {fmt(fee)} — new balance {fmt(new_bal)}")
            else:
                flash("Unknown action")
        except Exception as e:
            flash(str(e))
        return redirect(url_for("customer_detail", account_id=account_id))
    # transactions
    cur.execute("SELECT * FROM transactions WHERE account_id=? ORDER BY created_at DESC LIMIT 20", (account_id,))
    txs = cur.fetchall()
    body = render_template_string("""
    <h3>Account: {{ acc['account_number'] }} ({{ acc['fullname'] }})</h3>
    <p>Balance: <strong>{{ fmt(acc['balance']) }}</strong></p>

    <div class="row mb-3">
      <div class="col-md-6">
        <h5>Deposit</h5>
        <form method="post">
          <input type="hidden" name="action" value="deposit">
          <div class="input-group">
            <input name="amount" class="form-control" placeholder="Amount">
            <input name="description" class="form-control" placeholder="Description (optional)">
            <button class="btn btn-success" type="submit">Deposit</button>
          </div>
        </form>
      </div>
      <div class="col-md-6">
        <h5>Withdraw (fee {{ fee_percent }}%)</h5>
        <form method="post">
          <input type="hidden" name="action" value="withdraw">
          <div class="input-group">
            <input name="amount" class="form-control" placeholder="Amount">
            <input name="description" class="form-control" placeholder="Description (optional)">
            <button class="btn btn-warning" type="submit">Withdraw</button>
          </div>
        </form>
      </div>
    </div>

    <h5>Recent Transactions</h5>
    <table class="table table-sm">
      <thead><tr><th>Type</th><th>Amount</th><th>Balance After</th><th>Time</th><th>Description</th></tr></thead>
      <tbody>
        {% for t in txs %}
          <tr>
            <td>{{ t['type'] }}</td>
            <td>{{ fmt(t['amount']) }}</td>
            <td>{{ fmt(t['balance_after']) }}</td>
            <td>{{ t['created_at'] }}</td>
            <td>{{ t['description'] }}</td>
          </tr>
        {% endfor %}
      </tbody>
    </table>
    """, acc=acc, txs=txs, fmt=fmt, fee_percent=WITHDRAWAL_FEE_PERCENT)
    return render_template_string(BASE_HTML, body=body)

@app.route("/transactions")
def transactions_page():
    db = get_db()
    cur = db.cursor()
    cur.execute("""SELECT t.*, a.account_number, c.fullname
                   FROM transactions t
                   LEFT JOIN accounts a ON a.id = t.account_id
                   LEFT JOIN customers c ON c.id = a.customer_id
                   ORDER BY t.created_at DESC LIMIT 200""")
    rows = cur.fetchall()
    body = render_template_string("""
    <h3>Transactions</h3>
    <table class="table table-sm">
      <thead><tr><th>Time</th><th>Customer</th><th>Account</th><th>Type</th><th>Amount</th><th>Balance After</th></tr></thead>
      <tbody>
      {% for r in rows %}
        <tr>
          <td>{{ r['created_at'] }}</td>
          <td>{{ r['fullname'] or '—' }}</td>
          <td>{{ r['account_number'] or '—' }}</td>
          <td>{{ r['type'] }}</td>
          <td>{{ fmt(r['amount']) }}</td>
          <td>{{ fmt(r['balance_after']) }}</td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    """, rows=rows, fmt=fmt)
    return render_template_string(BASE_HTML, body=body)

@app.route("/expenses", methods=["GET", "POST"])
def expenses_page():
    db = get_db()
    cur = db.cursor()
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        amount = request.form.get("amount", "").strip()
        note = request.form.get("note", "").strip()
        if not title or not amount:
            flash("Title and amount required")
            return redirect(url_for("expenses_page"))
        try:
            record_expense(title, amount, note or None)
            flash("Expense recorded")
        except Exception as e:
            flash(str(e))
        return redirect(url_for("expenses_page"))
    cur.execute("SELECT * FROM expenses ORDER BY created_at DESC LIMIT 200")
    rows = cur.fetchall()
    total = sum([Decimal(str(r["amount"])) for r in rows]) if rows else Decimal("0.00")
    body = render_template_string("""
    <h3>Expenses</h3>
    <form method="post" class="row g-2 mb-3">
      <div class="col-md-4"><input class="form-control" name="title" placeholder="Expense title"></div>
      <div class="col-md-3"><input class="form-control" name="amount" placeholder="Amount"></div>
      <div class="col-md-4"><input class="form-control" name="note" placeholder="Note"></div>
      <div class="col-md-1"><button class="btn btn-danger w-100" type="submit">Add</button></div>
    </form>
    <table class="table table-sm">
      <thead><tr><th>Time</th><th>Title</th><th>Amount</th><th>Note</th></tr></thead>
      <tbody>
      {% for r in rows %}
        <tr>
          <td>{{ r['created_at'] }}</td>
          <td>{{ r['title'] }}</td>
          <td>{{ fmt(r['amount']) }}</td>
          <td>{{ r['note'] }}</td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    <p><strong>Total Expenses: {{ fmt(total) }}</strong></p>
    """, rows=rows, fmt=fmt, total=total)
    return render_template_string(BASE_HTML, body=body)

@app.route("/report")
def report():
    db = get_db()
    cur = db.cursor()
    # summary by type
    cur.execute("SELECT type, SUM(CAST(amount AS REAL)) as total FROM transactions GROUP BY type")
    rows = cur.fetchall()
    totals = {r["type"]: Decimal(str(r["total"] or 0)).quantize(Decimal("0.01")) for r in rows}
    overview = get_overview()
    body = render_template_string("""
    <h3>General Report</h3>
    <ul>
      <li>Customers: {{ overview.customers }}</li>
      <li>Accounts: {{ overview.accounts }}</li>
      <li>Total Balances: {{ fmt(overview.total_balance) }}</li>
      <li>Total Expenses: {{ fmt(overview.total_expenses) }}</li>
    </ul>
    <h5>Transaction Totals</h5>
    <table class="table table-sm">
      <thead><tr><th>Type</th><th>Total</th></tr></thead>
      <tbody>
      {% for k,v in totals.items() %}
        <tr><td>{{ k }}</td><td>{{ fmt(v) }}</td></tr>
      {% endfor %}
      </tbody>
    </table>
    """, totals=totals, overview=overview, fmt=fmt)
    return render_template_string(BASE_HTML, body=body)

# --- Run app ---
if __name__ == "__main__":
    # ensure DB exists & tables created
    with app.app_context():
        init_db()
    app.run(debug=True)