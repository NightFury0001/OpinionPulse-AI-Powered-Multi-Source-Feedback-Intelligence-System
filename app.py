import os, re, json, time
from datetime import datetime
from functools import wraps
from collections import Counter, defaultdict

from flask import Flask, render_template, request, redirect, url_for, session, flash
from werkzeug.security import generate_password_hash, check_password_hash
import psycopg2
from psycopg2.extras import RealDictCursor
from dotenv import load_dotenv
import requests
import csv, io

load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "change-this-development-secret")
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": os.getenv("DB_PORT", "5432"),
    "dbname": os.getenv("DB_NAME", "ai_analyser"),
    "user": os.getenv("DB_USER", "postgres"),
    "password": os.getenv("DB_PASSWORD", ""),
}

def get_conn():
    return psycopg2.connect(**DB_CONFIG)

def query(sql, params=(), one=False, commit=False):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            result = cur.fetchone() if one else (cur.fetchall() if cur.description else None)
        if commit:
            conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db():
    """Create the application schema without inserting demonstration products or reviews."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
            CREATE TABLE IF NOT EXISTS app_users (
                user_id SERIAL PRIMARY KEY,
                full_name VARCHAR(120) NOT NULL,
                email VARCHAR(180) UNIQUE NOT NULL,
                company_name VARCHAR(160) NOT NULL,
                job_title VARCHAR(120) DEFAULT '',
                password_hash TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS categories (
                category_id SERIAL PRIMARY KEY,
                name VARCHAR(100) UNIQUE NOT NULL
            );
            CREATE TABLE IF NOT EXISTS products (
                product_id SERIAL PRIMARY KEY,
                category_id INT REFERENCES categories(category_id) ON DELETE CASCADE,
                name VARCHAR(160) NOT NULL,
                description TEXT DEFAULT '',
                company_name VARCHAR(160) DEFAULT '',
                product_url TEXT DEFAULT '',
                source_name VARCHAR(100) DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS product_features (
                feature_id SERIAL PRIMARY KEY,
                product_id INT REFERENCES products(product_id) ON DELETE CASCADE,
                name VARCHAR(100) NOT NULL,
                UNIQUE(product_id, name)
            );
            CREATE TABLE IF NOT EXISTS review_sources (
                source_id SERIAL PRIMARY KEY,
                name VARCHAR(100) UNIQUE NOT NULL,
                source_url TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS reviews (
                review_id SERIAL PRIMARY KEY,
                product_id INT REFERENCES products(product_id) ON DELETE CASCADE,
                feature_id INT REFERENCES product_features(feature_id) ON DELETE SET NULL,
                source_id INT REFERENCES review_sources(source_id) ON DELETE SET NULL,
                reviewer_name VARCHAR(100) DEFAULT 'Customer',
                review_text TEXT NOT NULL,
                rating NUMERIC(2,1),
                review_date DATE DEFAULT CURRENT_DATE,
                external_review_id VARCHAR(220),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            ALTER TABLE products ADD COLUMN IF NOT EXISTS company_name VARCHAR(160) DEFAULT '';
            ALTER TABLE products ADD COLUMN IF NOT EXISTS product_url TEXT DEFAULT '';
            ALTER TABLE products ADD COLUMN IF NOT EXISTS source_name VARCHAR(100) DEFAULT '';
            ALTER TABLE reviews ADD COLUMN IF NOT EXISTS external_review_id VARCHAR(220);
            CREATE UNIQUE INDEX IF NOT EXISTS uq_reviews_source_external
                ON reviews(source_id, external_review_id) WHERE external_review_id IS NOT NULL;
            CREATE TABLE IF NOT EXISTS analyses (
                analysis_id SERIAL PRIMARY KEY,
                user_id INT REFERENCES app_users(user_id) ON DELETE CASCADE,
                product_id INT REFERENCES products(product_id) ON DELETE CASCADE,
                suggestion TEXT NOT NULL,
                total_reviews INT DEFAULT 0,
                positive_count INT DEFAULT 0,
                negative_count INT DEFAULT 0,
                neutral_count INT DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS analysis_results (
                result_id SERIAL PRIMARY KEY,
                analysis_id INT REFERENCES analyses(analysis_id) ON DELETE CASCADE,
                feature_id INT REFERENCES product_features(feature_id) ON DELETE CASCADE,
                positive_count INT DEFAULT 0,
                negative_count INT DEFAULT 0,
                neutral_count INT DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS review_aspects (
                review_aspect_id SERIAL PRIMARY KEY,
                review_id INT NOT NULL REFERENCES reviews(review_id) ON DELETE CASCADE,
                feature_id INT NOT NULL REFERENCES product_features(feature_id) ON DELETE CASCADE,
                sentiment VARCHAR(10) NOT NULL CHECK (sentiment IN ('positive','negative','neutral')),
                confidence NUMERIC(5,4) DEFAULT 0,
                evidence TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(review_id, feature_id)
            );
            CREATE INDEX IF NOT EXISTS idx_reviews_product ON reviews(product_id);
            CREATE INDEX IF NOT EXISTS idx_review_aspects_feature ON review_aspects(feature_id);
            """)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def _json_env(name, default):
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{name} must contain valid JSON") from exc

def _replace_tokens(value, values):
    if isinstance(value, dict):
        return {k: _replace_tokens(v, values) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_tokens(v, values) for v in value]
    if isinstance(value, str):
        for key, val in values.items():
            value = value.replace("{{" + key + "}}", str(val))
    return value

def run_apify_actor(actor_id, actor_input):
    token = os.getenv("APIFY_TOKEN", "").strip()
    if not token or not actor_id:
        raise RuntimeError("Apify is not configured yet. Add APIFY_TOKEN and the required Actor ID to your .env file.")
    endpoint = f"https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items"
    response = requests.post(endpoint, params={"token": token, "clean": "true", "format": "json"},
                             json=actor_input, timeout=180)
    if response.status_code >= 400:
        detail = response.text[:700]
        raise RuntimeError(f"Apify returned HTTP {response.status_code}: {detail}")
    data = response.json()
    if not isinstance(data, list):
        raise RuntimeError("Apify response was not a dataset item list. Check the selected Actor/API endpoint.")
    return data

def get_path(item, path):
    value = item
    for part in (path or "").split("."):
        if not part:
            continue
        if isinstance(value, dict):
            value = value.get(part)
        else:
            return None
    return value
def normalize_review_date(value):
    if not value:
        return None

    value = str(value).strip()

    match = re.search(
        r'\d{1,2}\s+[A-Za-z]+\s+\d{4}',
        value
    )

    if match:
        value = match.group()

    for fmt in (
        "%d %B %Y",
        "%d %b %Y",
        "%Y-%m-%d",
        "%d-%m-%Y"
    ):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue

    return None

def create_or_get_product(name, category, company="", product_url="", source=""):
    category = (category or "Other").strip() or "Other"
    name = (name or "Imported product").strip()[:160]
    cat = query("INSERT INTO categories(name) VALUES (%s) ON CONFLICT(name) DO UPDATE SET name=EXCLUDED.name RETURNING category_id",
                (category,), one=True, commit=True)
    existing = query("""SELECT product_id FROM products WHERE lower(name)=lower(%s)
                       AND category_id=%s ORDER BY product_id LIMIT 1""", (name, cat["category_id"]), one=True)
    if existing:
        query("""UPDATE products SET company_name=COALESCE(NULLIF(%s,''),company_name),
                  product_url=COALESCE(NULLIF(%s,''),product_url), source_name=COALESCE(NULLIF(%s,''),source_name)
                  WHERE product_id=%s""", (company, product_url, source, existing["product_id"]), commit=True)
        return existing["product_id"]
    row = query("""INSERT INTO products(category_id,name,company_name,product_url,source_name)
                  VALUES (%s,%s,%s,%s,%s) RETURNING product_id""",
                (cat["category_id"], name, company, product_url, source), one=True, commit=True)
    return row["product_id"]

def ensure_feature(product_id, feature_name="Overall feedback"):
    row = query("SELECT feature_id FROM product_features WHERE product_id=%s AND lower(name)=lower(%s) LIMIT 1",
                (product_id, feature_name), one=True)
    if row:
        return row["feature_id"]
    return query("INSERT INTO product_features(product_id,name) VALUES (%s,%s) RETURNING feature_id",
                 (product_id, feature_name), one=True, commit=True)["feature_id"]

def import_review_rows(product_id, source_name, rows):
    source = query("INSERT INTO review_sources(name,source_url) VALUES (%s,%s) ON CONFLICT(name) DO UPDATE SET source_url=EXCLUDED.source_url RETURNING source_id",
                   (source_name, source_name.lower()), one=True, commit=True)
    feature_id = ensure_feature(product_id)
    inserted = 0
    for item in rows:
        text_value = str(item.get("review_text") or "").strip()
        if not text_value:
            continue
        ext = str(item.get("external_id") or "").strip()[:220] or None
        rating = item.get("rating")
        try:
            rating = float(rating) if rating not in (None, "") else None
            if rating is not None and not (0 <= rating <= 5): rating = None
        except (TypeError, ValueError):
            rating = None
        date_value = normalize_review_date(
            item.get("review_date")
        )
        params = (product_id, feature_id, source["source_id"],
                  str(item.get("reviewer_name") or "Customer")[:100], text_value,
                  rating, date_value, ext)
        result = query("""INSERT INTO reviews(product_id,feature_id,source_id,reviewer_name,review_text,rating,review_date,external_review_id)
                        VALUES (%s,%s,%s,%s,%s,COALESCE(%s,0),COALESCE(%s,CURRENT_DATE),%s)
                        ON CONFLICT DO NOTHING RETURNING review_id""", params, one=True, commit=True)
        inserted += bool(result)
    return inserted

def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapped

# Aspect lexicon: phrase aliases map to canonical product attributes.
# The dictionaries are deliberately extensible and work across several product categories.
ASPECT_ALIASES = {
    "Camera": ["camera", "photo quality", "picture quality", "selfie", "video quality", "lens", "photography"],
    "Battery": ["battery", "battery life", "battery backup", "charging", "charge speed", "fast charging", "power consumption"],
    "Display": ["display", "screen", "brightness", "resolution", "refresh rate", "touchscreen"],
    "Performance": ["performance", "processor", "cpu", "speed", "lag", "slow", "multitasking", "gaming", "overheating", "heating"],
    "Build quality": ["build quality", "build", "material", "durability", "durable", "plastic body", "metal body"],
    "Design": ["design", "look", "appearance", "style", "finish", "colour", "color"],
    "Sound quality": ["sound", "audio", "speaker", "speakers", "bass", "volume", "microphone", "mic"],
    "Connectivity": ["connectivity", "bluetooth", "wifi", "wi-fi", "network", "signal", "pairing", "connection"],
    "Comfort": ["comfort", "comfortable", "fit", "ear tips", "weight", "ergonomic"],
    "Software": ["software", " operating system", " os ", "interface", "ui", "updates", "update", "app", "apps", "bugs"],
    "Cooling": ["cooling", "cool", "temperature", "airflow", "fan"],
    "Noise level": ["noise", "noisy", "quiet", "sound level", "vibration"],
    "Energy efficiency": ["energy efficiency", "electricity", "power usage", "power consumption", "energy use"],
    "Installation": ["installation", "setup", "fitting", "technician"],
    "Cleaning effectiveness": ["cleaning", "cleans", "cleanser", "removes dirt", "removes oil", "lather"],
    "Skin feel": ["skin", "dryness", "drying", "irritation", "softness", "moisturizing", "moisturising"],
    "Fragrance": ["fragrance", "smell", "scent", "perfume"],
    "Packaging": ["packaging", "package", "box", "bottle", "cap", "pump"],
    "Fabric quality": ["fabric", "cloth", "stitching", "seams", "material quality"],
    "Comfort and fit": ["shoe", "shoes", "fit", "size", "sole", "cushioning", "comfort"],
    "Grip and traction": ["grip", "traction", "slippery", "slip resistance"],
    "Delivery": ["delivery", "shipping", "courier", "arrived", "late", "delayed"],
    "Customer service": ["customer service", "support", "service", "replacement", "refund", "return"],
    "Value for money": ["price", "cost", "value", "expensive", "overpriced", "affordable", "worth"],
    "Quality": ["product quality", "overall quality", "workmanship"],
    "Keyboard": ["keyboard", "key travel", "keys", "typing"],
    "Trackpad": ["trackpad", "touchpad", "mouse pad"],
    "Portability": ["portable", "portability", "lightweight", "heavy", "weight"],
    "Storage": ["storage", "ssd", "hard drive", "disk space"],
    "Memory": ["memory", "ram"],
    "Heating and fan": ["fan", "overheating", "overheats", "heat", "gets hot", "heating"],
    "Texture": ["texture", "consistency", "thickness", "greasy", "sticky"],
    "Ingredients": ["ingredients", "ingredient", "formula", "chemical", "alcohol-free"],
    "Size": ["size", "sizing", "dimensions", "length", "width"],
    "Water resistance": ["waterproof", "water resistance", "water resistant"],
    "Braking": ["brakes", "braking", "brake"],
    "Mileage": ["mileage", "fuel economy", "range", "fuel efficiency"],
}
try:
    from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
    _vader = SentimentIntensityAnalyzer()
except Exception:
    _vader = None

def _sentiment_score(text):
    """Return (label, confidence) using VADER when installed, with a conservative fallback."""
    text = (text or "").strip()
    if not text:
        return "neutral", 0.0
    if _vader:
        compound = _vader.polarity_scores(text)["compound"]
        label = "positive" if compound >= 0.05 else ("negative" if compound <= -0.05 else "neutral")
        # Domain-specific cues catch common review complaints that a general lexicon may miss.
        negative_cues = (
            r"\bdrains?\b", r"\bdisconnects?\b", r"\boverheat(?:s|ing)?\b",
            r"\bgets? hot\b", r"\bleaks?\b", r"\bbreaks?\b", r"\bcracks?\b",
            r"\bdoes not work\b", r"\bnot working\b", r"\bkeeps? crashing\b",
            r"\btoo slow\b", r"\bpoor fit\b", r"\bnot worth\b"
        )
        positive_cues = (r"\bworks perfectly\b", r"\blasts? all day\b",
                         r"\bexcellent quality\b", r"\bvery comfortable\b")
        if abs(compound) < 0.35 and any(re.search(p, text, re.I) for p in negative_cues):
            return "negative", max(0.4, abs(compound))
        if abs(compound) < 0.35 and any(re.search(p, text, re.I) for p in positive_cues):
            return "positive", max(0.4, abs(compound))
        return label, min(1.0, abs(compound))
    positive = set("excellent great good love amazing crisp clear comfortable reliable easy stable bright vivid smooth quiet professional convenient pleasant soft effective natural fast".split())
    negative = set("bad poor terrible hate muddy drains quickly hurt drops blurry noisy disappointing scratches hot delayed tight dry leaked slow worst issue problem".split())
    words = re.findall(r"[a-z']+", text.lower())
    score = sum(w in positive for w in words) - sum(w in negative for w in words)
    label = "positive" if score > 0 else ("negative" if score < 0 else "neutral")
    return label, min(1.0, abs(score) / max(1, len(words)) * 5)

def sentiment(text):
    return _sentiment_score(text)[0]

def detect_aspects(text, rating=None):
    """Detect mentioned aspects and score the clause that mentions each aspect."""
    text = (text or "").strip()
    if not text:
        return [{"feature": "Overall feedback", "sentiment": "neutral", "confidence": 0.0, "evidence": ""}]
    # Clause-level scoring helps distinguish 'camera is good BUT battery is poor'.
    clauses = re.split(r'(?i)\b(?:but|however|although|whereas|while|yet)\b|[.;!?]+', text)
    found = {}
    for clause in clauses:
        normalized = " " + re.sub(r"\s+", " ", clause.lower()).strip() + " "
        for feature, aliases in ASPECT_ALIASES.items():
            matched = []
            for alias in aliases:
                pattern = r"(?<![a-z0-9])" + re.escape(alias.strip()) + r"(?![a-z0-9])"
                if re.search(pattern, normalized):
                    matched.append(alias)
            if matched:
                label, confidence = _sentiment_score(clause)
                # Star ratings are used only when text has no clear polarity.
                if label == "neutral" and rating not in (None, ""):
                    try:
                        stars = float(rating)
                        if stars >= 4:
                            label, confidence = "positive", max(confidence, 0.35)
                        elif stars <= 2:
                            label, confidence = "negative", max(confidence, 0.35)
                    except (TypeError, ValueError):
                        pass
                current = found.get(feature)
                candidate = {"feature": feature, "sentiment": label,
                             "confidence": round(confidence, 4), "evidence": clause.strip()[:500]}
                if current is None or candidate["confidence"] > current["confidence"]:
                    found[feature] = candidate
    if not found:
        label, confidence = _sentiment_score(text)
        if label == "neutral" and rating not in (None, ""):
            try:
                stars = float(rating)
                if stars >= 4: label, confidence = "positive", 0.35
                elif stars <= 2: label, confidence = "negative", 0.35
            except (TypeError, ValueError):
                pass
        found["Overall feedback"] = {"feature": "Overall feedback", "sentiment": label,
                                     "confidence": round(confidence, 4), "evidence": text[:500]}
    return list(found.values())

def persist_review_aspects(review_id, product_id, aspects):
    for aspect in aspects:
        fid = ensure_feature(product_id, aspect["feature"])
        query("""INSERT INTO review_aspects(review_id,feature_id,sentiment,confidence,evidence)
                 VALUES (%s,%s,%s,%s,%s)
                 ON CONFLICT(review_id,feature_id) DO UPDATE SET
                   sentiment=EXCLUDED.sentiment, confidence=EXCLUDED.confidence,
                   evidence=EXCLUDED.evidence""",
              (review_id, fid, aspect["sentiment"], aspect["confidence"], aspect["evidence"]),
              commit=True)

def priority_schedule(review_rows):
    """Priority scheduling with aging: negative reviews get higher initial priority.
    Simulates an OS ready queue and returns reviews in processing order."""
    tasks = []
    for i, row in enumerate(review_rows):
        label = sentiment(row["review_text"])
        # Lower number = higher priority; aging reduces priority value as wait increases.
        base = 0 if label == "negative" else (1 if label == "neutral" else 2)
        tasks.append({"row": row, "label": label, "base": base, "arrival": i})
    completed, waiting, clock = [], tasks[:], 0
    while waiting:
        # Aging: each waiting task's effective priority improves over time.
        chosen = min(waiting, key=lambda t: max(0, t["base"] - (clock - t["arrival"]) // 4))
        waiting.remove(chosen)
        chosen["processed_order"] = clock + 1
        completed.append(chosen)
        clock += 1
    return completed

@app.route("/")
def index():
    return redirect(url_for("dashboard") if session.get("user_id") else url_for("login"))

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        company = request.form.get("company_name", "").strip()
        title = request.form.get("job_title", "").strip()
        password = request.form.get("password", "")
        if not all([name, email, company, password]):
            flash("Please complete all required fields.", "error")
            return render_template("register.html")
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            flash("Enter a valid company email address.", "error")
            return render_template("register.html")
        try:
            query("""INSERT INTO app_users(full_name,email,company_name,job_title,password_hash)
                     VALUES (%s,%s,%s,%s,%s)""",
                  (name, email, company, title, generate_password_hash(password)), commit=True)
            user = query("SELECT * FROM app_users WHERE email=%s", (email,), one=True)
            session["user_id"] = user["user_id"]
            session["user_name"] = user["full_name"]
            flash("Account created. Welcome!", "success")
            return redirect(url_for("dashboard"))
        except psycopg2.errors.UniqueViolation:
            flash("An account with that email already exists.", "error")
        except Exception as exc:
            flash("Could not create account. Check database settings and try again.", "error")
            app.logger.exception(exc)
    return render_template("register.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = query("SELECT * FROM app_users WHERE email=%s", (email,), one=True)
        if user and check_password_hash(user["password_hash"], password):
            session["user_id"] = user["user_id"]
            session["user_name"] = user["full_name"]
            return redirect(url_for("dashboard"))
        flash("Email or password is incorrect.", "error")
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/dashboard")
@login_required
def dashboard():
    categories = query("SELECT * FROM categories ORDER BY name")
    recent = query("""SELECT a.*, p.name AS product_name FROM analyses a
                      JOIN products p ON p.product_id=a.product_id
                      WHERE a.user_id=%s ORDER BY a.created_at DESC LIMIT 5""", (session["user_id"],))
    total_products = query("SELECT COUNT(*) AS n FROM products", one=True)["n"]
    total_reviews = query("SELECT COUNT(*) AS n FROM reviews", one=True)["n"]
    return render_template("dashboard.html", categories=categories, recent=recent,
                           total_products=total_products, total_reviews=total_reviews)

@app.route("/products/<int:category_id>")
@login_required
def products(category_id):
    category = query("SELECT * FROM categories WHERE category_id=%s", (category_id,), one=True)
    if not category:
        return redirect(url_for("dashboard"))
    rows = query("SELECT * FROM products WHERE category_id=%s ORDER BY name", (category_id,))
    return render_template("products.html", category=category, products=rows)

@app.route("/analyser", methods=["GET", "POST"])
@login_required
def analyser():
    categories = query("SELECT * FROM categories ORDER BY name")
    selected_product = None
    category_id = request.values.get("category_id", type=int)
    product_id = request.values.get("product_id", type=int)
    product_list = query("SELECT * FROM products WHERE category_id=%s ORDER BY name", (category_id,)) if category_id else []
    if product_id:
        selected_product = query("SELECT p.*, c.name AS category_name FROM products p JOIN categories c ON c.category_id=p.category_id WHERE p.product_id=%s", (product_id,), one=True)
    if request.method == "POST" and request.form.get("action") == "analyse_existing" and selected_product:
        return perform_analysis(selected_product)
    return render_template("analyser.html", categories=categories, product_list=product_list,
                           category_id=category_id, selected_product=selected_product,
                           apify_ready=bool(os.getenv("APIFY_TOKEN")), search_results=session.get("product_search_results", []), search_source=session.get("product_search_source", "Amazon"))

def perform_analysis(selected_product):
    product_id = selected_product["product_id"]
    reviews = query("""SELECT r.*, f.name AS feature_name, s.name AS source_name
                       FROM reviews r LEFT JOIN product_features f ON f.feature_id=r.feature_id
                       LEFT JOIN review_sources s ON s.source_id=r.source_id
                       WHERE r.product_id=%s ORDER BY r.created_at, r.review_id""", (product_id,))
    if not reviews:
        flash("No reviews are available for this product yet. Use Amazon product search, direct URL extraction or CSV upload first.", "error")
        return redirect(url_for("analyser", product_id=product_id, category_id=selected_product["category_id"]))

    processed = priority_schedule(reviews)
    totals = Counter()
    feature_counts = defaultdict(Counter)
    for task in processed:
        row = task["row"]
        label = task["label"]
        totals[label] += 1
        aspects = detect_aspects(row["review_text"], row.get("rating"))
        persist_review_aspects(row["review_id"], product_id, aspects)
        task["aspects"] = aspects
        for aspect in aspects:
            feature_counts[aspect["feature"]][aspect["sentiment"]] += 1

    feature_rows = [{"feature": name, "positive": counts["positive"],
                     "negative": counts["negative"], "neutral": counts["neutral"],
                     "total": sum(counts.values())}
                    for name, counts in feature_counts.items()]
    feature_rows.sort(key=lambda item: (item["negative"], item["total"]), reverse=True)
    weakest = max(feature_rows, key=lambda item: (item["negative"], item["total"]), default=None)
    if weakest and weakest["negative"]:
        suggestion = (f"Prioritise {weakest['feature']}: {weakest['negative']} negative aspect mention(s) "
                      f"were detected. Review the cited customer feedback, identify recurring causes, "
                      f"and validate improvements with another review cycle.")
    else:
        suggestion = ("No clearly negative product aspect was detected in this review set. "
                      "Continue monitoring feature-level feedback and collect a larger, representative sample.")
    aid = query("""INSERT INTO analyses(user_id,product_id,suggestion,total_reviews,positive_count,negative_count,neutral_count)
                   VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING analysis_id""",
                (session["user_id"], product_id, suggestion, len(reviews), totals["positive"],
                 totals["negative"], totals["neutral"]), one=True, commit=True)["analysis_id"]
    for item in feature_rows:
        fid = ensure_feature(product_id, item["feature"])
        query("""INSERT INTO analysis_results(analysis_id,feature_id,positive_count,negative_count,neutral_count)
                 VALUES (%s,%s,%s,%s,%s)""",
              (aid, fid, item["positive"], item["negative"], item["neutral"]), commit=True)
    return render_template("analysis_result.html", product=selected_product, features=feature_rows,
                           totals=dict(totals), suggestion=suggestion, processed=processed)

@app.route("/product-search", methods=["POST"])
@login_required
def product_search():
    search_term = request.form.get("search_term", "").strip()
    source = "Amazon"
    if not search_term:
        flash("Enter a product name to search.", "error")
        return redirect(url_for("analyser"))
    actor_id = os.getenv("APIFY_PRODUCT_SEARCH_ACTOR_ID", "").strip()
    if not actor_id:
        flash("Product discovery Actor is not configured. You can still use Direct URL or CSV import below.", "error")
        return redirect(url_for("analyser"))
    try:
        template = _json_env("APIFY_PRODUCT_SEARCH_INPUT_JSON", {"search": "{{query}}"})
        items = run_apify_actor(actor_id, _replace_tokens(template, {"query": search_term, "source": source}))
        title_path = os.getenv("APIFY_PRODUCT_TITLE_FIELD", "title")
        url_path = os.getenv("APIFY_PRODUCT_URL_FIELD", "url")
        price_path = os.getenv("APIFY_PRODUCT_PRICE_FIELD", "price")
        rating_path = os.getenv("APIFY_PRODUCT_RATING_FIELD", "rating")
        products_found = []
        for item in items[:12]:
            title = get_path(item, title_path)
            url = get_path(item, url_path)
            if title and url:
                products_found.append({"title": str(title), "url": str(url), "price": get_path(item, price_path), "rating": get_path(item, rating_path)})
        session["product_search_results"] = products_found
        session["product_search_source"] = source
        if not products_found:
            flash("The Actor ran, but no products matched the configured title/URL fields. Check the field mappings in .env.", "error")
    except Exception as exc:
        app.logger.exception("Apify product search failed")
        flash(str(exc), "error")
    return redirect(url_for("analyser"))

@app.route("/extract-url", methods=["POST"])
@login_required
def extract_url():
    product_url = request.form.get("product_url", "").strip()
    product_name = request.form.get("product_name", "").strip()
    company = request.form.get("company_name", "").strip()
    category = request.form.get("category_name", "Other").strip()
    source = "Amazon"
    if not product_url.startswith(("https://", "http://")) or not product_name:
        flash("Enter a product name and a valid http/https product URL.", "error")
        return redirect(url_for("analyser"))
    actor_id = os.getenv("APIFY_REVIEW_ACTOR_ID", "").strip()
    try:
        if not actor_id:
            raise RuntimeError("Review extraction Actor is not configured. Add APIFY_REVIEW_ACTOR_ID to .env.")
        template = _json_env("APIFY_REVIEW_INPUT_JSON", {"startUrls": [{"url": "{{url}}"}]})
        actor_input = _replace_tokens(template, {"url": product_url, "product_url": product_url, "source": source})
        items = run_apify_actor(actor_id, actor_input)
        paths = {
            "review_text": os.getenv("APIFY_REVIEW_TEXT_FIELD", "reviewText"),
            "reviewer_name": os.getenv("APIFY_REVIEWER_FIELD", "reviewerName"),
            "rating": os.getenv("APIFY_RATING_FIELD", "rating"),
            "review_date": os.getenv("APIFY_REVIEW_DATE_FIELD", "date"),
            "external_id": os.getenv("APIFY_REVIEW_ID_FIELD", "id")
        }
        normalized = [{key: get_path(item, path) for key, path in paths.items()} for item in items]
        pid = create_or_get_product(product_name, category, company, product_url, source)
        inserted = import_review_rows(pid, source, normalized)
        flash(f"Extraction finished: {len(normalized)} dataset item(s), {inserted} new review(s) saved. Existing duplicates were skipped.", "success")
        product = query("SELECT p.*, c.name AS category_name FROM products p JOIN categories c ON c.category_id=p.category_id WHERE p.product_id=%s", (pid,), one=True)
        return perform_analysis(product)
    except Exception as exc:
        app.logger.exception("Review extraction failed")
        flash(str(exc), "error")
        return redirect(url_for("analyser"))

@app.route("/select-search-result", methods=["POST"])
@login_required
def select_search_result():
    try:
        index = int(request.form.get("result_index", "-1"))
        found = session.get("product_search_results", [])
        selected = found[index]
        return render_template("analyser.html", categories=query("SELECT * FROM categories ORDER BY name"),
                               product_list=[], category_id=None, selected_product=None,
                               apify_ready=bool(os.getenv("APIFY_TOKEN")), selected_search=selected,
                               selected_source=session.get("product_search_source", "Amazon"))
    except (ValueError, IndexError, TypeError):
        flash("Please select a valid search result.", "error")
        return redirect(url_for("analyser"))

@app.route("/extract-search-result", methods=["POST"])
@login_required
def extract_search_result():
    try:
        index = int(request.form.get("result_index", "-1"))
        found = session.get("product_search_results", [])
        selected = found[index]
        actor_id = os.getenv("APIFY_REVIEW_ACTOR_ID", "").strip()
        if not actor_id:
            raise RuntimeError("Review extraction Actor is not configured. Add APIFY_REVIEW_ACTOR_ID to .env.")
        source = session.get("product_search_source", "Amazon")
        template = _json_env("APIFY_REVIEW_INPUT_JSON", {"startUrls": [{"url": "{{url}}"}]})
        items = run_apify_actor(actor_id, _replace_tokens(template, {"url": selected["url"], "product_url": selected["url"], "source": source}))
        paths = {"review_text": os.getenv("APIFY_REVIEW_TEXT_FIELD", "reviewText"),
                 "reviewer_name": os.getenv("APIFY_REVIEWER_FIELD", "reviewerName"),
                 "rating": os.getenv("APIFY_RATING_FIELD", "rating"),
                 "review_date": os.getenv("APIFY_REVIEW_DATE_FIELD", "date"),
                 "external_id": os.getenv("APIFY_REVIEW_ID_FIELD", "id")}
        normalized = [{key: get_path(item, path) for key, path in paths.items()} for item in items]
        category = request.form.get("category_name", "Other")
        company = request.form.get("company_name", "")
        pid = create_or_get_product(selected["title"], category, company, selected["url"], source)
        inserted = import_review_rows(pid, source, normalized)
        flash(f"Extraction finished: {len(normalized)} item(s), {inserted} new review(s) saved. Duplicates were skipped.", "success")
        product = query("SELECT p.*, c.name AS category_name FROM products p JOIN categories c ON c.category_id=p.category_id WHERE p.product_id=%s", (pid,), one=True)
        return perform_analysis(product)
    except Exception as exc:
        app.logger.exception("Review extraction from search result failed")
        flash(str(exc), "error")
        return redirect(url_for("analyser"))

@app.route("/upload-reviews", methods=["POST"])
@login_required
def upload_reviews():
    file = request.files.get("reviews_file")
    product_name = request.form.get("product_name", "").strip()
    category = request.form.get("category_name", "Other").strip()
    company = request.form.get("company_name", "").strip()
    if not file or not file.filename.lower().endswith(".csv") or not product_name:
        flash("Upload a CSV file and provide a product name.", "error")
        return redirect(url_for("analyser"))
    try:
        decoded = file.stream.read().decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(decoded))
        normalized = []
        for row in reader:
            normalized.append({
                "review_text": row.get("review_text") or row.get("review") or row.get("text"),
                "reviewer_name": row.get("reviewer_name") or row.get("reviewer") or "Customer",
                "rating": row.get("rating") or row.get("stars"),
                "review_date": row.get("review_date") or row.get("date"),
                "external_id": row.get("review_id") or row.get("id")
            })
        pid = create_or_get_product(product_name, category, company, source="CSV Upload")
        inserted = import_review_rows(pid, "CSV Upload", normalized)
        product = query("SELECT p.*, c.name AS category_name FROM products p JOIN categories c ON c.category_id=p.category_id WHERE p.product_id=%s", (pid,), one=True)
        flash(f"CSV import finished: {inserted} new review(s) saved.", "success")
        return perform_analysis(product)
    except Exception as exc:
        app.logger.exception("CSV import failed")
        flash(f"Could not import CSV: {exc}", "error")
        return redirect(url_for("analyser"))

@app.route("/reviews")
@login_required
def reviews():
    categories = query("SELECT * FROM categories ORDER BY name")
    category_id = request.args.get("category_id", type=int)
    product_id = request.args.get("product_id", type=int)
    product_list = query("SELECT * FROM products WHERE category_id=%s ORDER BY name", (category_id,)) if category_id else []
    selected_product = query("SELECT * FROM products WHERE product_id=%s", (product_id,), one=True) if product_id else None
    review_rows = []
    if product_id:
        review_rows = query("""SELECT r.*, COALESCE(af.name, f.name, 'Overall feedback') AS feature_name,
            COALESCE(ra.sentiment, 'neutral') AS sentiment, ra.confidence AS aspect_confidence,
            s.name AS source_name
            FROM reviews r
            LEFT JOIN product_features f ON f.feature_id=r.feature_id
            LEFT JOIN review_aspects ra ON ra.review_id=r.review_id
            LEFT JOIN product_features af ON af.feature_id=ra.feature_id
            LEFT JOIN review_sources s ON s.source_id=r.source_id
            WHERE r.product_id=%s
            ORDER BY feature_name, r.review_date DESC, r.review_id DESC""", (product_id,))
    return render_template("reviews.html", categories=categories, category_id=category_id,
                           product_list=product_list, selected_product=selected_product, review_rows=review_rows)

@app.route("/history")
@login_required
def history():
    user = query("SELECT * FROM app_users WHERE user_id=%s", (session["user_id"],), one=True)
    analyses = query("""SELECT a.*, p.name AS product_name, c.name AS category_name
        FROM analyses a JOIN products p ON p.product_id=a.product_id
        JOIN categories c ON c.category_id=p.category_id
        WHERE a.user_id=%s ORDER BY a.created_at DESC""", (session["user_id"],))
    return render_template("history.html", user=user, analyses=analyses)

@app.route("/history/<int:analysis_id>")
@login_required
def history_detail(analysis_id):
    analysis = query("""SELECT a.*, p.name AS product_name FROM analyses a JOIN products p ON p.product_id=a.product_id
        WHERE a.analysis_id=%s AND a.user_id=%s""", (analysis_id, session["user_id"]), one=True)
    if not analysis:
        return redirect(url_for("history"))
    features = query("""SELECT f.name AS feature, ar.positive_count AS positive, ar.negative_count AS negative,
        ar.neutral_count AS neutral FROM analysis_results ar JOIN product_features f ON f.feature_id=ar.feature_id
        WHERE ar.analysis_id=%s ORDER BY ar.negative_count DESC""", (analysis_id,))
    return render_template("history_detail.html", analysis=analysis, features=features)

@app.route("/health")
def health():
    return {"status": "ok", "database": DB_CONFIG["dbname"]}

if __name__ == "__main__":
    try:
        init_db()
        print("Database schema checked; no demo data was inserted.")
    except Exception as exc:
        print("\\nDATABASE CONNECTION FAILED")
        print("Check .env values and confirm PostgreSQL is running.")
        print(f"Details: {exc}\\n")
        raise
    app.run(debug=os.getenv("FLASK_DEBUG", "false").lower() == "true")
