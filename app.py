import base64
from datetime import datetime, timedelta
import hashlib
import hmac
import json
import os
import re
import sqlite3
import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
from functools import wraps

from flask import (Flask, render_template, request, redirect,
                   url_for, session, flash, g)
from werkzeug.security import generate_password_hash, check_password_hash

from catalog import CATALOG, DEMO_REVIEWERS

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-to-a-long-random-text")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE = os.path.join(BASE_DIR, "shop.db")
UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "uploads")
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif"}
MAX_PHOTO_BYTES = 5 * 1024 * 1024                      # each photo up to 5 MB
app.config["MAX_CONTENT_LENGTH"] = 60 * 1024 * 1024    # one upload (many photos) up to 60 MB
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# Razorpay keys are read from environment variables (never write them in code)
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")
# Free key from pexels.com/api - lets the admin fetch free stock photos automatically
PEXELS_API_KEY = os.environ.get("PEXELS_API_KEY", "")

SHOP_NAME = "ShopKart"
FREE_DELIVERY_ABOVE = 499     # rupees
DELIVERY_FEE = 40
STATUS_STEPS = ["Placed", "Packed", "Shipped", "Out for delivery", "Delivered"]
LOW_STOCK_BELOW = 10   # "Only N left" is shown under this number
# Sample items for the admin "add many products" box (one product per line)
SAMPLE_ITEMS = """# Name | Brand | Category | MRP | Price | Stock | Description
ClickPro Wireless Optical Mouse | ClickPro | Electronics | 999 | 499 | 40 | Silent clicks, 2.4GHz wireless.
BraidLink USB-C Cable 2m | BraidLink | Electronics | 599 | 249 | 100 | Fast charging braided cable.
SafeCarry 15 inch Laptop Sleeve | SafeCarry | Electronics | 1299 | 649 | 30 | Padded sleeve for 15 inch laptops.
RiverBlue Denim Jacket | RiverBlue | Fashion | 2999 | 1499 | 18 | Classic fit denim jacket.
SlimFold Leather Wallet | SlimFold | Fashion | 1299 | 599 | 5 | Slim wallet with card slots.
ClockCraft Silent Wall Clock | ClockCraft | Home | 999 | 549 | 22 | Silent quartz wall clock.
GreenLeaf Ceramic Plant Pot | GreenLeaf | Home | 499 | 249 | 0 | Glazed pot for small plants.
PlayMax Size 5 Football | PlayMax | Sports | 999 | 549 | 35 | Size 5 match football.
InkWell Story Book Set of 5 | InkWell Press | Books | 799 | 449 | 40 | Five short story books for young readers."""

SORTS = {
    "newest": ("Newest first", "p.id DESC"),
    "price_low": ("Price: low to high", "p.price ASC"),
    "price_high": ("Price: high to low", "p.price DESC"),
    "rating": ("Customer rating", "avg_rating DESC, review_count DESC"),
}


# ------------------------------------------------------------------
# DATABASE
# ------------------------------------------------------------------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def load_catalog(db, with_reviews=False):
    """Add the realistic starter catalog. Safe to run many times (no duplicates)."""
    products_added, reviews_added = 0, 0
    for item in CATALOG:
        row = db.execute("SELECT id FROM products WHERE lower(name) = ?", (item["name"].lower(),)).fetchone()
        if row:
            product_id = row[0]
        else:
            cur = db.execute(
                "INSERT INTO products (name, brand, description, category, mrp, price, stock, emoji, highlights, specs) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (item["name"], item["brand"], item["description"], item["category"], item["mrp"], item["price"],
                 item["stock"], item["emoji"], "\n".join(item["highlights"]), "\n".join(item["specs"])))
            product_id = cur.lastrowid
            products_added += 1
        if with_reviews:
            for who, rating, title, text, days_ago in item["reviews"]:
                cur = db.execute(
                    "INSERT OR IGNORE INTO reviews (product_id, user_id, user_name, rating, title, comment, is_demo, created_at) "
                    "VALUES (?,?,?,?,?,?,1, datetime('now', ?))",
                    (product_id, -(who + 1), DEMO_REVIEWERS[who], rating, title, text, f"-{days_ago} days"))
                reviews_added += cur.rowcount
    return products_added, reviews_added


def init_db():
    db = sqlite3.connect(DATABASE)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password TEXT NOT NULL,
        is_admin INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS products (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        description TEXT,
        category TEXT DEFAULT 'General',
        mrp REAL,
        price REAL NOT NULL,
        stock INTEGER NOT NULL DEFAULT 0,
        emoji TEXT DEFAULT '📦',
        image TEXT
    );
    CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        total REAL NOT NULL,
        discount REAL DEFAULT 0,
        coupon TEXT,
        address TEXT NOT NULL,
        status TEXT DEFAULT 'Placed',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        payment_method TEXT DEFAULT 'Cash on delivery',
        payment_status TEXT DEFAULT 'Pay on delivery',
        razorpay_order_id TEXT,
        razorpay_payment_id TEXT,
        courier TEXT,
        tracking_no TEXT,
        eta TEXT
    );
    CREATE TABLE IF NOT EXISTS order_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        status TEXT NOT NULL,
        note TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS order_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        price REAL NOT NULL,
        quantity INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS reviews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        user_name TEXT NOT NULL,
        rating INTEGER NOT NULL,
        comment TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(product_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS wishlist (
        user_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        PRIMARY KEY (user_id, product_id)
    );
    CREATE TABLE IF NOT EXISTS coupons (
        code TEXT PRIMARY KEY,
        percent INTEGER NOT NULL,
        active INTEGER DEFAULT 1
    );
    """)
    # Upgrade databases made by older versions (safe to run many times)
    for table, column, kind in [("products", "category", "TEXT DEFAULT 'General'"),
                                ("products", "mrp", "REAL"),
                                ("products", "image", "TEXT"),
                                ("orders", "discount", "REAL DEFAULT 0"),
                                ("orders", "coupon", "TEXT"),
                                ("orders", "payment_method", "TEXT DEFAULT 'Cash on delivery'"),
                                ("orders", "payment_status", "TEXT DEFAULT 'Pay on delivery'"),
                                ("orders", "razorpay_order_id", "TEXT"),
                                ("orders", "razorpay_payment_id", "TEXT"),
                                ("orders", "courier", "TEXT"),
                                ("orders", "tracking_no", "TEXT"),
                                ("orders", "eta", "TEXT"),
                                ("products", "brand", "TEXT"),
                                ("products", "highlights", "TEXT"),
                                ("products", "specs", "TEXT"),
                                ("reviews", "title", "TEXT"),
                                ("reviews", "is_demo", "INTEGER DEFAULT 0"),
                                ("products", "photo_credit", "TEXT"),
                                ("products", "photo_credit_url", "TEXT")]:
        have = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
        if column not in have:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    if db.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
        load_catalog(db, with_reviews=False)
    db.executemany("INSERT OR IGNORE INTO coupons (code, percent) VALUES (?,?)",
                   [("WELCOME10", 10), ("SAVE20", 20)])
    if db.execute("SELECT COUNT(*) FROM users WHERE is_admin = 1").fetchone()[0] == 0:
        db.execute("INSERT INTO users (name, email, password, is_admin) VALUES (?,?,?,1)",
                   ("Admin", "admin@shop.com", generate_password_hash(os.environ.get("ADMIN_PASSWORD", "admin123"))))
    db.commit()
    db.close()


# ------------------------------------------------------------------
# HELPERS
# ------------------------------------------------------------------
def online_payments_enabled():
    return bool(RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET)


def create_razorpay_order(amount_rupees, receipt):
    """Ask Razorpay to create a payment order (amount is sent in paise)."""
    payload = json.dumps({"amount": int(round(amount_rupees * 100)),
                          "currency": "INR", "receipt": receipt}).encode()
    token = base64.b64encode(f"{RAZORPAY_KEY_ID}:{RAZORPAY_KEY_SECRET}".encode()).decode()
    req = urllib.request.Request(
        "https://api.razorpay.com/v1/orders", data=payload,
        headers={"Content-Type": "application/json", "Authorization": "Basic " + token})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def signature_is_valid(razorpay_order_id, payment_id, signature):
    """Razorpay signs 'order_id|payment_id' with your secret key (HMAC-SHA256)."""
    expected = hmac.new(RAZORPAY_KEY_SECRET.encode(),
                        f"{razorpay_order_id}|{payment_id}".encode(),
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")


@app.template_filter("inr")
def inr(value):
    return f"₹{(value or 0):,.0f}"


@app.template_filter("stars")
def stars(value):
    n = int(round(value or 0))
    return "★" * n + "☆" * (5 - n)


def to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def slugify(text):
    """'SoundMax Bass+ Earbuds' -> 'soundmax-bass-earbuds' (used to match photo file names)."""
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


@app.template_filter("slug")
def slug_filter(value):
    return slugify(value)


def purchase_state(db, user_id, product_id):
    """'delivered' = may review, 'pending' = ordered but not delivered yet, 'none' = never bought."""
    statuses = {r[0] for r in db.execute(
        "SELECT o.status FROM orders o JOIN order_items i ON i.order_id = o.id "
        "WHERE o.user_id = ? AND i.product_id = ?", (user_id, product_id))}
    if "Delivered" in statuses:
        return "delivered"
    if statuses - {"Cancelled"}:
        return "pending"
    return "none"


@app.template_filter("bullets")
def bullets(value):
    return [line.strip() for line in (value or "").splitlines() if line.strip()]


@app.template_filter("spec_pairs")
def spec_pairs(value):
    pairs = []
    for line in bullets(value):
        key, _, val = line.partition(":")
        pairs.append((key.strip(), val.strip()))
    return pairs


def add_event(db, order_id, status, note):
    """Write one line into an order's tracking history."""
    db.execute("INSERT INTO order_events (order_id, status, note) VALUES (?,?,?)",
               (order_id, status, note))


@app.template_filter("ist")
def ist(value):
    """Show a stored UTC time as Indian time."""
    try:
        moment = datetime.strptime(value, "%Y-%m-%d %H:%M:%S") + timedelta(hours=5, minutes=30)
        return moment.strftime("%d %b %Y, %I:%M %p")
    except (TypeError, ValueError):
        return value or ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _is_public_host(host):
    """Only allow real internet addresses (blocks localhost and home/office network addresses)."""
    try:
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except (socket.gaierror, ValueError):
        return False


def download_image(url):
    """Download a picture from a web link. Returns (bytes, extension) or raises ValueError."""
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(4):                                   # follow a few redirects, re-checking each one
        parts = urllib.parse.urlparse(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or not _is_public_host(parts.hostname):
            raise ValueError("that link is not allowed")
        request_ = urllib.request.Request(url, headers={"User-Agent": "ShopKart/1.0"})
        try:
            response = opener.open(request_, timeout=20)
        except urllib.error.HTTPError as err:
            if err.code in (301, 302, 303, 307, 308) and err.headers.get("Location"):
                url = urllib.parse.urljoin(url, err.headers["Location"])
                continue
            raise ValueError(f"the website refused the download (error {err.code})")
        except Exception:
            raise ValueError("could not reach that link")
        with response:
            extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
                         "image/gif": "gif"}.get(response.headers.get_content_type())
            if not extension:
                raise ValueError("that link is not a jpg, png, webp or gif picture")
            data = response.read(MAX_PHOTO_BYTES + 1)
        if len(data) > MAX_PHOTO_BYTES:
            raise ValueError("the picture is bigger than 5 MB")
        return data, extension
    raise ValueError("too many redirects")


def write_image(data, extension):
    filename = f"{uuid.uuid4().hex}.{extension}"
    with open(os.path.join(UPLOAD_FOLDER, filename), "wb") as handle:
        handle.write(data)
    return filename


def store_downloaded_image(url):
    data, extension = download_image(url)
    return write_image(data, extension)


def remove_photo_file(filename):
    if filename:
        try:
            os.remove(os.path.join(UPLOAD_FOLDER, filename))
        except OSError:
            pass


def pexels_find(query):
    """Ask Pexels (free stock photos) for the best match. Returns the photo info or raises ValueError."""
    url = "https://api.pexels.com/v1/search?" + urllib.parse.urlencode(
        {"query": query, "per_page": 1, "orientation": "square"})
    req = urllib.request.Request(url, headers={"Authorization": PEXELS_API_KEY, "User-Agent": "ShopKart/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            photos = json.loads(response.read().decode()).get("photos", [])
    except Exception:
        raise ValueError("could not reach Pexels")
    if not photos:
        raise ValueError("no photo found")
    return photos[0]


def search_words(product):
    """'SoundMax Bass+ Wireless Earbuds' -> 'Bass Wireless Earbuds' (brand and symbols removed)."""
    name = product["name"]
    if product["brand"]:
        name = re.sub(re.escape(product["brand"]), "", name, flags=re.I)
    words = re.sub(r"[^A-Za-z ]+", " ", name).split()
    return " ".join(words[:4])


def save_image(file):
    if not file or file.filename == "" or "." not in file.filename:
        return None
    extension = file.filename.rsplit(".", 1)[-1].lower()
    if extension not in ALLOWED_EXTENSIONS:
        return None
    file.seek(0, os.SEEK_END)
    too_big = file.tell() > MAX_PHOTO_BYTES
    file.seek(0)
    if too_big:
        return None
    filename = f"{uuid.uuid4().hex}.{extension}"
    file.save(os.path.join(UPLOAD_FOLDER, filename))
    return filename


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.", "error")
            if request.method == "GET":
                return redirect(url_for("login", next=request.full_path.rstrip("?")))
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapper


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not session.get("is_admin"):
            flash("Admin access only.", "error")
            return redirect(url_for("index"))
        return view(*args, **kwargs)
    return wrapper


def get_cart():
    """Cart items plus the price summary (subtotal, coupon, delivery, total)."""
    db = get_db()
    items, subtotal = [], 0
    for product_id, qty in session.get("cart", {}).items():
        product = db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        if product:
            line = product["price"] * qty
            subtotal += line
            items.append({"product": product, "quantity": qty, "subtotal": line})

    coupon, discount = None, 0
    code = session.get("coupon")
    if code and items:
        row = db.execute("SELECT * FROM coupons WHERE code = ? AND active = 1", (code,)).fetchone()
        if row:
            coupon = row["code"]
            discount = round(subtotal * row["percent"] / 100)

    delivery = 0
    if items and (subtotal - discount) < FREE_DELIVERY_ABOVE:
        delivery = DELIVERY_FEE
    return {"items": items, "subtotal": subtotal, "discount": discount,
            "coupon": coupon, "delivery": delivery,
            "total": subtotal - discount + delivery}


@app.context_processor
def inject_globals():
    categories = [r[0] for r in get_db().execute(
        "SELECT DISTINCT category FROM products ORDER BY category")]
    return {"cart_count": sum(session.get("cart", {}).values()),
            "categories": categories, "shop_name": SHOP_NAME,
            "online_enabled": online_payments_enabled(),
            "pexels_ready": bool(PEXELS_API_KEY),
            "has_pexels": get_db().execute(
                "SELECT 1 FROM products WHERE photo_credit_url LIKE '%pexels.com%' LIMIT 1").fetchone() is not None,
            "free_delivery_above": FREE_DELIVERY_ABOVE}


# ------------------------------------------------------------------
# BROWSE PRODUCTS
# ------------------------------------------------------------------
@app.route("/")
def index():
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    sort = request.args.get("sort", "newest")
    if sort not in SORTS:
        sort = "newest"
    instock = request.args.get("instock") == "1"

    sql = ("SELECT p.*, COALESCE(AVG(r.rating), 0) AS avg_rating, COUNT(r.id) AS review_count "
           "FROM products p LEFT JOIN reviews r ON r.product_id = p.id WHERE 1 = 1")
    params = []
    if q:
        sql += " AND (p.name LIKE ? OR p.description LIKE ? OR p.category LIKE ? OR p.brand LIKE ?)"
        params += [f"%{q}%"] * 4
    if category:
        sql += " AND p.category = ?"
        params.append(category)
    if instock:
        sql += " AND p.stock > 0"
    sql += " GROUP BY p.id ORDER BY " + SORTS[sort][1]

    db = get_db()
    products = db.execute(sql, params).fetchall()
    wished = set()
    if "user_id" in session:
        wished = {r[0] for r in db.execute(
            "SELECT product_id FROM wishlist WHERE user_id = ?", (session["user_id"],))}
    return render_template("index.html", products=products, q=q, category=category,
                           sort=sort, sorts=SORTS, wished=wished, instock=instock)


@app.route("/product/<int:product_id>")
def product_detail(product_id):
    db = get_db()
    product = db.execute(
        "SELECT p.*, COALESCE((SELECT AVG(rating) FROM reviews WHERE product_id = p.id), 0) AS avg_rating, "
        "(SELECT COUNT(*) FROM reviews WHERE product_id = p.id) AS review_count "
        "FROM products p WHERE p.id = ?", (product_id,)).fetchone()
    if product is None:
        flash("Product not found.", "error")
        return redirect(url_for("index"))
    reviews = db.execute("SELECT * FROM reviews WHERE product_id = ? ORDER BY id DESC",
                         (product_id,)).fetchall()
    in_wishlist = False
    if "user_id" in session:
        in_wishlist = db.execute("SELECT 1 FROM wishlist WHERE user_id = ? AND product_id = ?",
                                 (session["user_id"], product_id)).fetchone() is not None
    state, my_review = "guest", None
    if "user_id" in session:
        state = purchase_state(db, session["user_id"], product_id)
        my_review = db.execute("SELECT * FROM reviews WHERE product_id = ? AND user_id = ?",
                               (product_id, session["user_id"])).fetchone()
    counts = {star: 0 for star in (5, 4, 3, 2, 1)}
    for r in reviews:
        counts[r["rating"]] = counts.get(r["rating"], 0) + 1
    verified = {r[0] for r in db.execute(
        "SELECT DISTINCT o.user_id FROM orders o JOIN order_items i ON i.order_id = o.id "
        "WHERE i.product_id = ? AND o.status != 'Cancelled'", (product_id,))}
    similar = db.execute("SELECT * FROM products WHERE category = ? AND id != ? ORDER BY RANDOM() LIMIT 4",
                         (product["category"], product_id)).fetchall()
    return render_template("product.html", product=product, reviews=reviews, in_wishlist=in_wishlist,
                           counts=counts, verified=verified, similar=similar,
                           purchase=state, my_review=my_review)


@app.route("/product/<int:product_id>/review", methods=["POST"])
@login_required
def add_review(product_id):
    if purchase_state(get_db(), session["user_id"], product_id) != "delivered":
        flash("Only customers who have bought and received this product can rate and review it.", "error")
        return redirect(url_for("product_detail", product_id=product_id))
    rating = to_int(request.form.get("rating"), 0)
    if rating < 1 or rating > 5:
        flash("Please choose a rating from 1 to 5.", "error")
        return redirect(url_for("product_detail", product_id=product_id))
    db = get_db()
    db.execute(
        "INSERT INTO reviews (product_id, user_id, user_name, rating, title, comment) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(product_id, user_id) DO UPDATE SET rating = excluded.rating, title = excluded.title, "
        "comment = excluded.comment, created_at = CURRENT_TIMESTAMP",
        (product_id, session["user_id"], session["user_name"], rating,
         request.form.get("title", "").strip()[:80], request.form.get("comment", "").strip()))
    db.commit()
    flash("Thanks for your review!", "success")
    return redirect(url_for("product_detail", product_id=product_id))


# ------------------------------------------------------------------
# WISHLIST
# ------------------------------------------------------------------
@app.route("/wishlist")
@login_required
def wishlist():
    products = get_db().execute(
        "SELECT p.* FROM products p JOIN wishlist w ON w.product_id = p.id "
        "WHERE w.user_id = ? ORDER BY p.id DESC", (session["user_id"],)).fetchall()
    return render_template("wishlist.html", products=products)


@app.route("/wishlist/toggle/<int:product_id>", methods=["POST"])
@login_required
def wishlist_toggle(product_id):
    db = get_db()
    exists = db.execute("SELECT 1 FROM wishlist WHERE user_id = ? AND product_id = ?",
                        (session["user_id"], product_id)).fetchone()
    if exists:
        db.execute("DELETE FROM wishlist WHERE user_id = ? AND product_id = ?",
                   (session["user_id"], product_id))
        flash("Removed from wishlist.", "success")
    else:
        db.execute("INSERT INTO wishlist (user_id, product_id) VALUES (?,?)",
                   (session["user_id"], product_id))
        flash("Saved to wishlist.", "success")
    db.commit()
    return redirect(request.referrer or url_for("wishlist"))


# ------------------------------------------------------------------
# CART AND COUPONS
# ------------------------------------------------------------------
@app.route("/cart")
def cart():
    return render_template("cart.html", cart=get_cart())


@app.route("/cart/add/<int:product_id>", methods=["POST"])
def cart_add(product_id):
    product = get_db().execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if product is None:
        flash("Product not found.", "error")
        return redirect(url_for("index"))
    qty = max(1, to_int(request.form.get("quantity"), 1))
    cart_data = session.get("cart", {})
    new_qty = cart_data.get(str(product_id), 0) + qty
    if product["stock"] <= 0:
        flash(f"Sorry, {product['name']} is out of stock.", "error")
        return redirect(request.referrer or url_for("index"))
    if new_qty > product["stock"]:
        flash(f"Only {product['stock']} of {product['name']} in stock.", "error")
        return redirect(request.referrer or url_for("index"))
    cart_data[str(product_id)] = new_qty
    session["cart"] = cart_data
    if request.form.get("buy_now"):
        return redirect(url_for("checkout"))
    flash(f"{product['name']} added to cart.", "success")
    return redirect(request.referrer or url_for("index"))


@app.route("/cart/update/<int:product_id>", methods=["POST"])
def cart_update(product_id):
    cart_data = session.get("cart", {})
    qty = to_int(request.form.get("quantity"), 1)
    product = get_db().execute("SELECT stock FROM products WHERE id = ?", (product_id,)).fetchone()
    if qty <= 0 or product is None:
        cart_data.pop(str(product_id), None)
    elif qty > product["stock"]:
        cart_data[str(product_id)] = product["stock"]
        flash(f"Only {product['stock']} available.", "error")
    else:
        cart_data[str(product_id)] = qty
    session["cart"] = cart_data
    return redirect(url_for("cart"))


@app.route("/cart/remove/<int:product_id>", methods=["POST"])
def cart_remove(product_id):
    cart_data = session.get("cart", {})
    cart_data.pop(str(product_id), None)
    session["cart"] = cart_data
    return redirect(url_for("cart"))


@app.route("/cart/coupon", methods=["POST"])
def cart_coupon():
    if request.form.get("remove"):
        session.pop("coupon", None)
        flash("Coupon removed.", "success")
        return redirect(url_for("cart"))
    code = request.form.get("code", "").strip().upper()
    row = get_db().execute("SELECT * FROM coupons WHERE code = ? AND active = 1", (code,)).fetchone()
    if row:
        session["coupon"] = code
        flash(f"Coupon {code} applied: {row['percent']}% off!", "success")
    else:
        flash("Invalid coupon code.", "error")
    return redirect(url_for("cart"))


# ------------------------------------------------------------------
# CHECKOUT AND ORDERS
# ------------------------------------------------------------------
@app.route("/checkout", methods=["GET", "POST"])
@login_required
def checkout():
    cart_data = get_cart()
    if not cart_data["items"]:
        flash("Your cart is empty.", "error")
        return redirect(url_for("index"))

    if request.method == "POST":
        address = request.form.get("address", "").strip()
        if not address:
            flash("Please enter a delivery address.", "error")
            return render_template("checkout.html", cart=cart_data)
        db = get_db()
        for item in cart_data["items"]:
            if item["quantity"] > item["product"]["stock"]:
                flash(f"Sorry, {item['product']['name']} is low on stock.", "error")
                return redirect(url_for("cart"))
        method = request.form.get("payment_method", "cod")
        rzp_order_id = None
        if method == "online":
            if not online_payments_enabled():
                flash("Online payment is not set up yet. Please choose cash on delivery.", "error")
                return render_template("checkout.html", cart=cart_data)
            try:
                rzp = create_razorpay_order(cart_data["total"], "rcpt_" + uuid.uuid4().hex[:16])
                rzp_order_id = rzp["id"]
            except Exception:
                flash("Could not start the payment. Please try again or choose cash on delivery.", "error")
                return render_template("checkout.html", cart=cart_data)

        cur = db.execute(
            "INSERT INTO orders (user_id, total, discount, coupon, address, "
            "payment_method, payment_status, razorpay_order_id, eta) VALUES (?,?,?,?,?,?,?,?,?)",
            (session["user_id"], cart_data["total"], cart_data["discount"], cart_data["coupon"], address,
             "Online" if rzp_order_id else "Cash on delivery",
             "Pending" if rzp_order_id else "Pay on delivery", rzp_order_id,
             (datetime.now() + timedelta(days=5)).strftime("%d %b %Y")))
        order_id = cur.lastrowid
        add_event(db, order_id, "Placed",
                  "Order placed - waiting for payment" if rzp_order_id else "Order placed")
        for item in cart_data["items"]:
            p = item["product"]
            db.execute("INSERT INTO order_items (order_id, product_id, name, price, quantity) VALUES (?,?,?,?,?)",
                       (order_id, p["id"], p["name"], p["price"], item["quantity"]))
            db.execute("UPDATE products SET stock = stock - ? WHERE id = ?", (item["quantity"], p["id"]))
        db.commit()
        session.pop("cart", None)
        session.pop("coupon", None)
        if rzp_order_id:
            return redirect(url_for("pay", order_id=order_id))
        flash(f"Order #{order_id} placed successfully!", "success")
        return redirect(url_for("orders"))
    return render_template("checkout.html", cart=cart_data)


@app.route("/pay/<int:order_id>")
@login_required
def pay(order_id):
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id = ? AND user_id = ?",
                       (order_id, session["user_id"])).fetchone()
    if (order is None or order["payment_method"] != "Online" or order["payment_status"] != "Pending"
            or order["status"] == "Cancelled" or not online_payments_enabled()):
        flash("This order does not need a payment.", "error")
        return redirect(url_for("orders"))
    user = db.execute("SELECT name, email FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    return render_template("pay.html", order=order, user=user, key_id=RAZORPAY_KEY_ID,
                           amount=int(round(order["total"] * 100)))


@app.route("/payment/verify", methods=["POST"])
@login_required
def payment_verify():
    rzp_order_id = request.form.get("razorpay_order_id", "")
    payment_id = request.form.get("razorpay_payment_id", "")
    signature = request.form.get("razorpay_signature", "")
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE razorpay_order_id = ? AND user_id = ?",
                       (rzp_order_id, session["user_id"])).fetchone()
    if order is None or not payment_id or not signature_is_valid(rzp_order_id, payment_id, signature):
        flash("We could not verify that payment. If money was deducted, contact the shop with your payment ID.", "error")
        return redirect(url_for("orders"))
    db.execute("UPDATE orders SET payment_status = 'Paid', razorpay_payment_id = ? WHERE id = ?",
               (payment_id, order["id"]))
    add_event(db, order["id"], order["status"], "Payment received")
    db.commit()
    flash(f"Payment received. Order #{order['id']} is confirmed!", "success")
    return redirect(url_for("orders"))


@app.route("/orders")
@login_required
def orders():
    db = get_db()
    rows = db.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC",
                      (session["user_id"],)).fetchall()
    result = []
    for order in rows:
        lines = db.execute("SELECT * FROM order_items WHERE order_id = ?", (order["id"],)).fetchall()
        result.append({"order": order, "lines": lines})
    return render_template("orders.html", orders=result, steps=STATUS_STEPS)


@app.route("/track/<int:order_id>")
@login_required
def track(order_id):
    db = get_db()
    if session.get("is_admin"):
        order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    else:
        order = db.execute("SELECT * FROM orders WHERE id = ? AND user_id = ?",
                           (order_id, session["user_id"])).fetchone()
    if order is None:
        flash("Order not found.", "error")
        return redirect(url_for("orders"))
    events = db.execute("SELECT * FROM order_events WHERE order_id = ? ORDER BY id DESC", (order_id,)).fetchall()
    lines = db.execute("SELECT * FROM order_items WHERE order_id = ?", (order_id,)).fetchall()
    return render_template("track.html", order=order, events=events, lines=lines, steps=STATUS_STEPS)


@app.route("/orders/cancel/<int:order_id>", methods=["POST"])
@login_required
def order_cancel(order_id):
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id = ? AND user_id = ?",
                       (order_id, session["user_id"])).fetchone()
    if order and order["status"] == "Placed":
        for it in db.execute("SELECT * FROM order_items WHERE order_id = ?", (order_id,)):
            db.execute("UPDATE products SET stock = stock + ? WHERE id = ?", (it["quantity"], it["product_id"]))
        db.execute(
            "UPDATE orders SET status = 'Cancelled', payment_status = CASE "
            "WHEN payment_status = 'Paid' THEN 'Refund due' "
            "WHEN payment_status = 'Pending' THEN 'Not paid' ELSE payment_status END WHERE id = ?",
            (order_id,))
        add_event(db, order_id, "Cancelled", "Cancelled by customer")
        db.commit()
        flash(f"Order #{order_id} cancelled."
              + (" The shop will refund your payment." if order["payment_status"] == "Paid" else ""), "success")
    else:
        flash("This order can no longer be cancelled.", "error")
    return redirect(url_for("orders"))


# ------------------------------------------------------------------
# ACCOUNTS
# ------------------------------------------------------------------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not name or not email or len(password) < 6:
            flash("Fill all fields. Password needs at least 6 characters.", "error")
            return render_template("register.html")
        db = get_db()
        try:
            db.execute("INSERT INTO users (name, email, password) VALUES (?,?,?)",
                       (name, email, generate_password_hash(password)))
            db.commit()
        except sqlite3.IntegrityError:
            flash("That email is already registered.", "error")
            return render_template("register.html")
        flash("Account created. Please log in.", "success")
        return redirect(url_for("login"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = get_db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user and check_password_hash(user["password"], password):
            cart_data, coupon = session.get("cart", {}), session.get("coupon")
            session.clear()
            session["cart"] = cart_data
            if coupon:
                session["coupon"] = coupon
            session["user_id"] = user["id"]
            session["user_name"] = user["name"]
            session["is_admin"] = bool(user["is_admin"])
            flash(f"Welcome back, {user['name']}!", "success")
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("index"))
        flash("Wrong email or password.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("index"))


# ------------------------------------------------------------------
# ADMIN PANEL
# ------------------------------------------------------------------
@app.route("/admin", methods=["GET", "POST"])
@admin_required
def admin():
    db = get_db()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        try:
            price = float(request.form.get("price", 0))
            mrp = float(request.form.get("mrp") or price)
            stock = int(request.form.get("stock", 0))
        except ValueError:
            flash("Price, MRP and stock must be numbers.", "error")
            return redirect(url_for("admin"))
        if not name or price <= 0 or stock < 0:
            flash("Enter a name, a price above 0 and a stock of 0 or more.", "error")
            return redirect(url_for("admin"))
        uploaded = request.files.get("image")
        image = save_image(uploaded)
        if uploaded and uploaded.filename and not image:
            flash("Photo was not saved. Use a png, jpg, webp or gif file (up to 5 MB).", "error")
        link = request.form.get("image_url", "").strip()
        if not image and link:
            try:
                image = store_downloaded_image(link)
            except ValueError as err:
                flash(f"Photo link problem: {err}.", "error")
        db.execute(
            "INSERT INTO products (name, brand, description, category, mrp, price, stock, emoji, image, "
            "highlights, specs) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (name, request.form.get("brand", "").strip(), request.form.get("description", ""),
             request.form.get("category", "").strip().title() or "General",
             max(mrp, price), price, stock,
             request.form.get("emoji", "").strip() or "📦", image,
             request.form.get("highlights", "").strip(), request.form.get("specs", "").strip()))
        db.commit()
        flash("Product added.", "success")
        return redirect(url_for("admin"))

    products = db.execute("SELECT * FROM products ORDER BY id DESC").fetchall()
    all_orders = db.execute(
        "SELECT orders.*, users.name AS customer FROM orders "
        "JOIN users ON users.id = orders.user_id ORDER BY orders.id DESC").fetchall()
    stats = {
        "products": len(products),
        "no_photo": sum(1 for p in products if not p["image"]),
        "out_of_stock": sum(1 for p in products if p["stock"] <= 0),
        "low_stock": sum(1 for p in products if 0 < p["stock"] < LOW_STOCK_BELOW),
        "orders": len(all_orders),
        "revenue": sum(o["total"] for o in all_orders if o["status"] != "Cancelled"),
        "customers": db.execute("SELECT COUNT(*) FROM users WHERE is_admin = 0").fetchone()[0],
    }
    cats = [r[0] for r in db.execute("SELECT DISTINCT category FROM products ORDER BY category")]
    return render_template("admin.html", products=products, orders=all_orders,
                           stats=stats, cats=cats, steps=STATUS_STEPS, sample_items=SAMPLE_ITEMS)


@app.route("/admin/update/<int:product_id>", methods=["POST"])
@admin_required
def admin_update(product_id):
    try:
        price = float(request.form.get("price"))
        mrp = float(request.form.get("mrp"))
        stock = int(request.form.get("stock"))
    except (TypeError, ValueError):
        flash("Price, MRP and stock must be numbers.", "error")
        return redirect(url_for("admin"))
    if price <= 0 or stock < 0:
        flash("Price must be above 0 and stock cannot be negative.", "error")
        return redirect(url_for("admin"))
    db = get_db()
    db.execute("UPDATE products SET price = ?, mrp = ?, stock = ? WHERE id = ?",
               (price, max(mrp, price), stock, product_id))
    db.commit()
    flash("Product updated.", "success")
    return redirect(url_for("admin"))


@app.route("/admin/delete/<int:product_id>", methods=["POST"])
@admin_required
def admin_delete(product_id):
    db = get_db()
    db.execute("DELETE FROM products WHERE id = ?", (product_id,))
    db.execute("DELETE FROM wishlist WHERE product_id = ?", (product_id,))
    db.execute("DELETE FROM reviews WHERE product_id = ?", (product_id,))
    db.commit()
    flash("Product deleted.", "success")
    return redirect(url_for("admin"))


@app.route("/admin/order/<int:order_id>", methods=["POST"])
@admin_required
def admin_order_status(order_id):
    status = request.form.get("status")
    note = request.form.get("note", "").strip()
    courier = request.form.get("courier", "").strip()
    tracking_no = request.form.get("tracking_no", "").strip()
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None or order["status"] == "Cancelled" or status not in STATUS_STEPS:
        flash("Could not update this order.", "error")
        return redirect(url_for("admin"))
    db.execute(
        "UPDATE orders SET status = ?, "
        "courier = CASE WHEN ? != '' THEN ? ELSE courier END, "
        "tracking_no = CASE WHEN ? != '' THEN ? ELSE tracking_no END WHERE id = ?",
        (status, courier, courier, tracking_no, tracking_no, order_id))
    if status == "Delivered" and order["payment_status"] == "Pay on delivery":
        db.execute("UPDATE orders SET payment_status = 'Paid' WHERE id = ?", (order_id,))
    if status != order["status"] or note:
        add_event(db, order_id, status, note or f"Status updated to {status}")
    db.commit()
    flash(f"Order #{order_id} updated.", "success")
    return redirect(url_for("admin"))


@app.route("/admin/catalog", methods=["POST"])
@admin_required
def admin_catalog():
    db = get_db()
    products_added, reviews_added = load_catalog(db, with_reviews=request.form.get("reviews") == "1")
    db.commit()
    flash(f"Added {products_added} product(s) and {reviews_added} sample review(s).", "success")
    return redirect(url_for("admin"))


@app.route("/admin/sample-reviews/delete", methods=["POST"])
@admin_required
def admin_delete_sample_reviews():
    db = get_db()
    cur = db.execute("DELETE FROM reviews WHERE is_demo = 1")
    db.commit()
    flash(f"Deleted {cur.rowcount} sample review(s).", "success")
    return redirect(url_for("admin"))


@app.route("/admin/edit/<int:product_id>", methods=["GET", "POST"])
@admin_required
def admin_edit(product_id):
    db = get_db()
    product = db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if product is None:
        flash("Product not found.", "error")
        return redirect(url_for("admin"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            flash("The product needs a name.", "error")
            return redirect(url_for("admin_edit", product_id=product_id))
        db.execute(
            "UPDATE products SET name = ?, brand = ?, category = ?, description = ?, highlights = ?, "
            "specs = ?, emoji = ? WHERE id = ?",
            (name, request.form.get("brand", "").strip(),
             request.form.get("category", "").strip().title() or "General",
             request.form.get("description", "").strip(), request.form.get("highlights", "").strip(),
             request.form.get("specs", "").strip(), request.form.get("emoji", "").strip() or "📦", product_id))
        image = save_image(request.files.get("image"))
        link = request.form.get("image_url", "").strip()
        if not image and link:
            try:
                image = store_downloaded_image(link)
            except ValueError as err:
                flash(f"Photo link problem: {err}.", "error")
        if image:
            remove_photo_file(product["image"])
            db.execute("UPDATE products SET image = ?, photo_credit = '', photo_credit_url = '' WHERE id = ?",
                       (image, product_id))
        db.commit()
        flash("Product details saved.", "success")
        return redirect(url_for("product_detail", product_id=product_id))
    return render_template("edit.html", product=product)


CATEGORY_ICONS = {"Electronics": "💻", "Fashion": "👕", "Home": "🏠", "Books": "📚",
                  "Sports": "⚽", "Toys": "🧸", "General": "📦"}


@app.template_filter("pic_emoji")
def pic_emoji(product):
    """The picture shown when a product has no uploaded photo: its own emoji, or one for its category."""
    own = (product["emoji"] or "").strip()
    if own and own != "📦":
        return own
    return CATEGORY_ICONS.get(product["category"], "📦")


@app.template_filter("photo_query")
def photo_query(product):
    """Search words for Google Images, e.g. 'Bass Wireless Earbuds' (brand removed, so you find the item type)."""
    return search_words(product) or product["name"]


@app.route("/admin/photo-manager", methods=["GET", "POST"])
@admin_required
def admin_photo_manager():
    """One row per product: choose a picture for each, then save them all together."""
    db = get_db()
    only_missing = request.values.get("missing") == "1"
    if request.method == "POST":
        done, problems = 0, []
        for key, file in request.files.items():
            if not key.startswith("photo_") or not file or not file.filename:
                continue
            product = db.execute("SELECT id, image FROM products WHERE id = ?", (to_int(key[6:], -1),)).fetchone()
            image = save_image(file) if product else None
            if not image:
                problems.append(file.filename)
                continue
            remove_photo_file(product["image"])
            db.execute("UPDATE products SET image = ?, photo_credit = '', photo_credit_url = '' WHERE id = ?",
                       (image, product["id"]))
            done += 1
        db.commit()
        flash(f"{done} photo(s) saved." if done else "No photos were chosen.", "success" if done else "error")
        if problems:
            flash("Not saved (wrong type or over 5 MB): " + ", ".join(problems[:5]), "error")
        return redirect(url_for("admin_photo_manager", missing="1" if only_missing else None))
    sql = "SELECT * FROM products " + ("WHERE image IS NULL OR image = '' " if only_missing else "") + "ORDER BY id"
    return render_template("photo_manager.html", products=db.execute(sql).fetchall(), only_missing=only_missing)


@app.route("/admin/photo-links", methods=["POST"])
@admin_required
def admin_photo_links():
    """Paste many picture links at once: one per line, written as  product number | link"""
    db = get_db()
    products = db.execute("SELECT id, name, image FROM products").fetchall()
    by_slug = {slugify(p["name"]): p for p in products}
    by_id = {str(p["id"]): p for p in products}
    done, problems = 0, []
    for number, raw in enumerate(request.form.get("links", "").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, _, link = line.partition("|")
        key, link = key.strip().lower(), link.strip()
        product = by_id.get(key) or by_slug.get(slugify(key))
        if not product or not link:
            problems.append(f"Line {number}: write it as   product number | picture link")
            continue
        try:
            image = store_downloaded_image(link)
        except ValueError as err:
            problems.append(f"Line {number}: {err}")
            continue
        remove_photo_file(product["image"])
        db.execute("UPDATE products SET image = ?, photo_credit = '', photo_credit_url = '' WHERE id = ?",
                   (image, product["id"]))
        done += 1
    db.commit()
    flash(f"{done} photo(s) added from links.", "success" if done else "error")
    for problem in problems[:5]:
        flash(problem, "error")
    return redirect(url_for("admin"))


@app.route("/admin/photos-auto", methods=["POST"])
@admin_required
def admin_photos_auto():
    """Fetch free stock photos from Pexels for products that have no photo (25 at a time)."""
    if not PEXELS_API_KEY:
        flash("Pexels is not connected. Get a free key at pexels.com/api and start the shop with PEXELS_API_KEY set.", "error")
        return redirect(url_for("admin"))
    db = get_db()
    rows = db.execute("SELECT * FROM products WHERE image IS NULL OR image = '' ORDER BY id LIMIT 25").fetchall()
    if not rows:
        flash("Every product already has a photo.", "success")
        return redirect(url_for("admin"))
    done, failed = 0, []
    for product in rows:
        photo = None
        for query in (search_words(product), product["category"]):
            if not query:
                continue
            try:
                photo = pexels_find(query)
                break
            except ValueError:
                continue
        try:
            if photo is None:
                raise ValueError("no photo")
            image = write_image(*download_image(photo["src"]["large"]))
        except (ValueError, KeyError):
            failed.append(product["name"])
            continue
        db.execute("UPDATE products SET image = ?, photo_credit = ?, photo_credit_url = ? WHERE id = ?",
                   (image, photo.get("photographer", "Pexels"), photo.get("url", "https://www.pexels.com"), product["id"]))
        done += 1
    db.commit()
    flash(f"Added free stock photos to {done} product(s). Photographer credit is shown on each product page.",
          "success" if done else "error")
    if failed:
        flash("No photo found for: " + ", ".join(failed[:5]), "error")
    return redirect(url_for("admin"))


@app.route("/admin/photos", methods=["POST"])
@admin_required
def admin_photos():
    """Upload many real product photos at once. File name = product id or product 'photo name'."""
    db = get_db()
    products = db.execute("SELECT id, name, image FROM products").fetchall()
    by_slug = {slugify(p["name"]): p for p in products}
    by_id = {str(p["id"]): p for p in products}
    matched, problems = 0, []
    for file in request.files.getlist("photos"):
        if not file or not file.filename:
            continue
        stem = file.filename.rsplit(".", 1)[0].strip().lower()
        product = by_id.get(stem) or by_slug.get(slugify(stem))
        image = save_image(file) if product else None
        if not product or not image:
            problems.append(file.filename)
            continue
        if product["image"]:
            try:
                os.remove(os.path.join(UPLOAD_FOLDER, product["image"]))
            except OSError:
                pass
        db.execute("UPDATE products SET image = ? WHERE id = ?", (image, product["id"]))
        matched += 1
    db.commit()
    flash(f"{matched} photo(s) added to products.", "success" if matched else "error")
    if problems:
        flash("Not used (name did not match a product, wrong type, or over 5 MB): " + ", ".join(problems[:6]), "error")
    return redirect(url_for("admin"))


@app.route("/admin/bulk", methods=["POST"])
@admin_required
def admin_bulk():
    """Add many products at once. One product per line, parts separated by |"""
    db = get_db()
    added, skipped, problems = 0, 0, []
    existing = {r[0].lower() for r in db.execute("SELECT name FROM products")}
    for number, raw in enumerate(request.form.get("items", "").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [x.strip() for x in line.split("|")]
        if len(parts) < 6:
            problems.append(f"Line {number}: needs Name | Brand | Category | MRP | Price | Stock")
            continue
        name = parts[0]
        try:
            mrp, price, stock = float(parts[3]), float(parts[4]), int(parts[5])
        except ValueError:
            problems.append(f"Line {number}: MRP, price and stock must be numbers")
            continue
        if not name or price <= 0 or stock < 0:
            problems.append(f"Line {number}: needs a name, a price above 0 and stock of 0 or more")
            continue
        if name.lower() in existing:
            skipped += 1
            continue
        db.execute(
            "INSERT INTO products (name, brand, description, category, mrp, price, stock) VALUES (?,?,?,?,?,?,?)",
            (name, parts[1], parts[6] if len(parts) > 6 else "", (parts[2] or "General").title(),
             max(mrp, price), price, stock))
        existing.add(name.lower())
        added += 1
    db.commit()
    message = f"{added} product(s) added."
    if skipped:
        message += f" {skipped} skipped because they already exist."
    flash(message, "success" if added or not problems else "error")
    for problem in problems[:3]:
        flash(problem, "error")
    return redirect(url_for("admin"))


@app.route("/admin/refunded/<int:order_id>", methods=["POST"])
@admin_required
def admin_refunded(order_id):
    db = get_db()
    db.execute("UPDATE orders SET payment_status = 'Refunded' WHERE id = ? AND payment_status = 'Refund due'",
               (order_id,))
    db.commit()
    flash("Marked as refunded.", "success")
    return redirect(url_for("admin"))


init_db()   # runs when the web server loads the app (online) or when you run it locally

if __name__ == "__main__":
    app.run(debug=True)
