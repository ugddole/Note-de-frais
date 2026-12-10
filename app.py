"""
Notes de frais - application Flask pour association
=====================================================

Fonctionnalités :
- Comptes membres / trésorier
- Soumission d'une note de frais avec photo du justificatif
- Extraction automatique (OCR) du montant et de la date depuis la photo
- Validation / refus par le trésorier
- Export CSV des notes validées

Lancement local :
    pip install -r requirements.txt
    python app.py
Puis ouvrir http://127.0.0.1:5000

Le premier compte créé devient automatiquement trésorier.
"""

import csv
import io
import json
import os
import re
import sqlite3
import uuid
from datetime import datetime
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, send_from_directory, Response, g
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

from cerfa import build_receipt

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# STORAGE_DIR pointe vers le volume persistant Railway (ex: /data).
# En local (pas de volume), on retombe sur le dossier du projet.
STORAGE_DIR = os.environ.get("STORAGE_DIR", BASE_DIR)
os.makedirs(STORAGE_DIR, exist_ok=True)
DB_PATH = os.path.join(STORAGE_DIR, "notes_de_frais.db")
UPLOAD_DIR = os.path.join(STORAGE_DIR, "uploads")
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "heic", "pdf"}
MAX_CONTENT_LENGTH = 12 * 1024 * 1024  # 12 Mo par photo
RECEIPT_DIR = os.path.join(STORAGE_DIR, "recus_fiscaux")
# Tampon + signature : sur le volume uniquement, jamais dans le dépôt (public)
SIGNATURE_PATH = os.path.join(STORAGE_DIR, "signature.png")

# Informations de l'association reportées sur le reçu fiscal (Cerfa 2041-RD)
ORG_FIELDS = ("name", "registration", "street_number", "street", "zip", "city", "country", "purpose")
# Valeurs par défaut (avis SIRENE + objet déclaré au RNA), modifiables dans « Reçus fiscaux »
ORG_DEFAULTS = {
    "name": "Union Gymnique Doloise",
    "registration": "SIREN 445 382 948 - RNA W391000333",
    "street_number": "8 bis", "street": "rue des Vergers",
    "zip": "39100", "city": "Crissey", "country": "France",
    "purpose": "Développer, par les activités physiques, sportives et culturelles, l'équilibre, la santé, "
               "l'épanouissement de chacun et créer entre tous ses membres des liens d'amitié, "
               "de solidarité et de fraternité.",
}
DONOR_FIELDS = ("last_name", "first_name", "street_number", "street", "zip", "city", "country")

CATEGORIES = [
    "Fournitures", "Déplacement", "Repas", "Matériel sportif",
    "Communication", "Événement", "Adhésion / licence", "Autre",
]

# Catégorie attribuée automatiquement aux remboursements kilométriques
MILEAGE_CATEGORY = "Frais kilométriques"

# Barème kilométrique fiscal (voitures, tranche « jusqu'à 5 000 km / an »), en €/km.
# Valeurs par défaut au premier lancement : le trésorier peut les modifier
# depuis la page « Barème km » sans toucher au code.
DEFAULT_MILEAGE_RATES = [
    ("3", "3 CV et moins", 0.529),
    ("4", "4 CV", 0.606),
    ("5", "5 CV", 0.636),
    ("6", "6 CV", 0.665),
    ("7", "7 CV et plus", 0.697),
]

# Barème au-delà de 5 000 km par an : (taux 5 001-20 000, forfait ajouté, taux au-delà de 20 000)
# Source : service-public.gouv.fr/particuliers/vosdroits/F1132
HIGH_MILEAGE_RATES = {
    "3": (0.316, 1065, 0.370),
    "4": (0.340, 1330, 0.407),
    "5": (0.357, 1395, 0.427),
    "6": (0.374, 1457, 0.447),
    "7": (0.394, 1515, 0.470),
}
WEEK_DAYS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "change-moi-en-production")
app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
os.makedirs(RECEIPT_DIR, exist_ok=True)
os.makedirs(UPLOAD_DIR, exist_ok=True)


# ----------------------------------------------------------------------------
# Base de données (sqlite3 brut, sans ORM)
# ----------------------------------------------------------------------------

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'member',  -- 'member' ou 'treasurer'
            rib TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            category TEXT NOT NULL,
            description TEXT,
            amount REAL,
            expense_date TEXT,
            photo_filename TEXT,
            ocr_raw_text TEXT,
            status TEXT NOT NULL DEFAULT 'pending',  -- pending / approved / rejected / reimbursed
            reviewer_comment TEXT,
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            FOREIGN KEY (user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS mileage_rates (
            code TEXT PRIMARY KEY,      -- puissance fiscale ('3' .. '7')
            label TEXT NOT NULL,
            rate REAL NOT NULL,         -- €/km
            sort_order INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    # Migration : ajoute la colonne rib si la base existait déjà (avant cette fonctionnalité)
    existing_cols = [row[1] for row in db.execute("PRAGMA table_info(users)").fetchall()]
    if "rib" not in existing_cols:
        db.execute("ALTER TABLE users ADD COLUMN rib TEXT")

    # Migration : colonnes des frais kilométriques sur une base existante
    expense_cols = [row[1] for row in db.execute("PRAGMA table_info(expenses)").fetchall()]
    mileage_cols = {
        "expense_type": "TEXT NOT NULL DEFAULT 'receipt'",  # 'receipt' (justificatif) ou 'mileage'
        "departure": "TEXT",
        "arrival": "TEXT",
        "distance_km": "REAL",       # distance d'un trajet simple
        "round_trip": "INTEGER NOT NULL DEFAULT 0",
        "fiscal_power": "TEXT",      # code du barème (ex : '5')
        "rate_per_km": "REAL",       # taux appliqué au moment de la saisie
    }
    for col, ddl in mileage_cols.items():
        if col not in expense_cols:
            db.execute(f"ALTER TABLE expenses ADD COLUMN {col} {ddl}")

    # Migration : abandon de frais et reçus fiscaux
    expense_cols = [row[1] for row in db.execute("PRAGMA table_info(expenses)").fetchall()]
    for col, ddl in {
        "waived": "INTEGER NOT NULL DEFAULT 0",  # 1 = renonce au remboursement (don)
        "waived_at": "TEXT",
        "electric": "INTEGER NOT NULL DEFAULT 0",
        "receipt_id": "INTEGER",
        "details": "TEXT",  # déclaration annuelle (JSON)
    }.items():
        if col not in expense_cols:
            db.execute(f"ALTER TABLE expenses ADD COLUMN {col} {ddl}")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS organisation (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS donors (
            user_id INTEGER PRIMARY KEY, last_name TEXT, first_name TEXT, street_number TEXT,
            street TEXT, zip TEXT, city TEXT, country TEXT
        );
        CREATE TABLE IF NOT EXISTS receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            number TEXT UNIQUE NOT NULL,
            user_id INTEGER NOT NULL,
            year INTEGER NOT NULL,
            amount REAL NOT NULL,
            issued_at TEXT NOT NULL,
            cancelled_at TEXT
        );
        """
    )

    # Barème par défaut au premier lancement
    if db.execute("SELECT COUNT(*) FROM mileage_rates").fetchone()[0] == 0:
        db.executemany(
            "INSERT INTO mileage_rates (code, label, rate, sort_order) VALUES (?, ?, ?, ?)",
            [(code, label, rate, i) for i, (code, label, rate) in enumerate(DEFAULT_MILEAGE_RATES)],
        )
    db.commit()
    db.close()


# ----------------------------------------------------------------------------
# Auth helpers
# ----------------------------------------------------------------------------

def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    return get_db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()


@app.context_processor
def inject_user():
    return {"current_user": current_user()}


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            flash("Merci de te connecter.", "warning")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def treasurer_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user or user["role"] != "treasurer":
            flash("Accès réservé au trésorier.", "danger")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def get_mileage_rates():
    return get_db().execute(
        "SELECT * FROM mileage_rates ORDER BY sort_order, code"
    ).fetchall()


def get_organisation():
    rows = get_db().execute("SELECT key, value FROM organisation").fetchall()
    org = dict(ORG_DEFAULTS)
    org.update({r["key"]: r["value"] for r in rows if r["value"]})
    return org


def get_donor(user_id):
    row = get_db().execute("SELECT * FROM donors WHERE user_id = ?", (user_id,)).fetchone()
    donor = {k: (row[k] if row else "") or "" for k in DONOR_FIELDS}
    donor["country"] = donor["country"] or "France"
    return donor


def parse_number(raw):
    """Convertit '12,5' ou '12.5' en float ; None si vide ou invalide."""
    try:
        return float((raw or "").replace(",", ".").strip())
    except ValueError:
        return None


# ----------------------------------------------------------------------------
# OCR : extraction du montant et de la date depuis la photo du justificatif
# ----------------------------------------------------------------------------

AMOUNT_RE = re.compile(r"(\d{1,4}[.,]\d{2})")
TOTAL_KEYWORDS = ("total", "ttc", "net a payer", "net à payer", "montant")
DATE_PATTERNS = [
    re.compile(r"\b(\d{2})[/.\-](\d{2})[/.\-](\d{4})\b"),
    re.compile(r"\b(\d{2})[/.\-](\d{2})[/.\-](\d{2})\b"),
    re.compile(r"\b(\d{4})[/.\-](\d{2})[/.\-](\d{2})\b"),
]


def _ocr_image_file(image_path_or_pil):
    """Fait tourner Tesseract sur une image (chemin ou objet PIL déjà ouvert)."""
    import pytesseract
    from PIL import Image, ImageOps

    if isinstance(image_path_or_pil, str):
        img = Image.open(image_path_or_pil)
        img = ImageOps.exif_transpose(img)  # corrige l'orientation des photos de téléphone
    else:
        img = image_path_or_pil
    img = img.convert("L")  # niveaux de gris, améliore l'OCR sur tickets
    try:
        return pytesseract.image_to_string(img, lang="fra")  # pack français si installé
    except pytesseract.TesseractError:
        return pytesseract.image_to_string(img, lang="eng")  # repli si "fra" absent


def _extract_pdf(pdf_path):
    """Lit un PDF : texte natif si dispo (facture numérique), sinon OCR sur les pages rasterisées (PDF scanné)."""
    import fitz  # PyMuPDF

    text_parts = []
    doc = fitz.open(pdf_path)
    try:
        # 1) Facture numérique : le texte est déjà présent dans le PDF
        for page in doc:
            page_text = page.get_text().strip()
            if page_text:
                text_parts.append(page_text)

        native_text = "\n".join(text_parts).strip()
        if len(native_text) >= 20:
            return native_text

        # 2) PDF scanné (image sans couche texte) : on rasterise et on passe par l'OCR
        from PIL import Image

        ocr_parts = []
        for page in doc[:3]:  # 3 premières pages suffisent pour une facture/ticket
            pix = page.get_pixmap(dpi=300)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            ocr_parts.append(_ocr_image_file(img))
        return "\n".join(ocr_parts)
    finally:
        doc.close()


def run_ocr(file_path):
    """Retourne (texte_brut, montant_detecte, date_detectee_iso). Gère images et PDF."""
    is_pdf = file_path.lower().endswith(".pdf")
    try:
        if is_pdf:
            text = _extract_pdf(file_path)
        else:
            text = _ocr_image_file(file_path)
    except ImportError:
        return "", None, None
    except Exception:
        return "", None, None

    amount = _guess_amount(text)
    date_iso = _guess_date(text)
    return text, amount, date_iso


def _guess_amount(text):
    lines = text.splitlines()
    candidates = []
    for line in lines:
        low = line.lower()
        matches = AMOUNT_RE.findall(line)
        for m in matches:
            value = float(m.replace(",", "."))
            weight = 1
            if any(k in low for k in TOTAL_KEYWORDS):
                weight = 3
            candidates.append((weight, value))
    if not candidates:
        return None
    # Priorité aux lignes contenant "total", puis au montant le plus élevé
    candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
    return round(candidates[0][1], 2)


def _guess_date(text):
    for pattern in DATE_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        groups = m.groups()
        try:
            if len(groups[0]) == 4:  # yyyy-mm-dd
                y, mo, d = groups
            elif len(groups[2]) == 4:  # dd-mm-yyyy
                d, mo, y = groups
            else:  # dd-mm-yy
                d, mo, y = groups
                y = "20" + y
            date_obj = datetime(int(y), int(mo), int(d))
            return date_obj.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


# ----------------------------------------------------------------------------
# Routes : authentification
# ----------------------------------------------------------------------------

@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user():
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        rib = request.form.get("rib", "").strip().upper().replace(" ", "")

        if not full_name or not email or len(password) < 6:
            flash("Merci de remplir tous les champs (mot de passe : 6 caractères minimum).", "danger")
            return render_template("register.html")

        # RIB (IBAN) : format simple, obligatoire pour permettre le remboursement
        if not rib or len(rib) < 14:
            flash("Merci de renseigner un RIB / IBAN valide pour être remboursé(e).", "danger")
            return render_template("register.html")

        db = get_db()
        existing = db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if existing:
            flash("Un compte existe déjà avec cet email.", "danger")
            return render_template("register.html")

        nb_users = db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        role = "treasurer" if nb_users == 0 else "member"

        db.execute(
            "INSERT INTO users (full_name, email, password_hash, role, rib, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (full_name, email, generate_password_hash(password), role, rib, datetime.utcnow().isoformat()),
        )
        db.commit()

        if role == "treasurer":
            flash("Compte créé ! En tant que premier inscrit, tu es le trésorier de l'association.", "success")
        else:
            flash("Compte créé, tu peux te connecter.", "success")
        return redirect(url_for("login"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user():
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session["user_id"] = user["id"]
            flash(f"Bienvenue, {user['full_name']} !", "success")
            target = request.args.get("next", "")
            # uniquement une page de cette appli (pas d'adresse externe)
            if re.fullmatch(r"/[A-Za-z0-9\-]+(/[A-Za-z0-9\-]+)*", target):
                return redirect(target)
            return redirect(url_for("dashboard"))
        flash("Email ou mot de passe incorrect.", "danger")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("Tu es déconnecté(e).", "success")
    return redirect(url_for("login"))


# ----------------------------------------------------------------------------
# Routes : tableau de bord
# ----------------------------------------------------------------------------

@app.route("/")
@login_required
def dashboard():
    user = current_user()
    if user["role"] == "treasurer":
        return redirect(url_for("treasurer_dashboard"))
    return redirect(url_for("member_dashboard"))


@app.route("/mes-notes")
@login_required
def member_dashboard():
    user = current_user()
    db = get_db()
    expenses = db.execute(
        "SELECT * FROM expenses WHERE user_id = ? ORDER BY created_at DESC", (user["id"],)
    ).fetchall()

    totals = {"pending": 0.0, "approved": 0.0, "reimbursed": 0.0}
    for e in expenses:
        if e["status"] in totals and e["amount"]:
            totals[e["status"]] += e["amount"]

    return render_template("member_dashboard.html", expenses=expenses, totals=totals)


# ----------------------------------------------------------------------------
# Routes : soumission d'une note de frais
# ----------------------------------------------------------------------------

@app.route("/nouvelle-note", methods=["GET", "POST"])
@login_required
def submit_expense():
    user = current_user()
    db = get_db()

    ocr_result = None

    if request.method == "POST":
        action = request.form.get("action")

        # Étape 1 : upload de la photo -> OCR -> pré-remplissage du formulaire
        if action == "scan":
            file = request.files.get("photo")
            if not file or file.filename == "":
                flash("Choisis une photo du justificatif.", "danger")
                return render_template("submit_expense.html", categories=CATEGORIES)
            if not allowed_file(file.filename):
                flash("Format de fichier non supporté (photo JPG/PNG/WEBP ou PDF attendu).", "danger")
                return render_template("submit_expense.html", categories=CATEGORIES)

            filename = f"{uuid.uuid4().hex}_{secure_filename(file.filename)}"
            filepath = os.path.join(UPLOAD_DIR, filename)
            file.save(filepath)

            raw_text, amount, date_iso = run_ocr(filepath)
            ocr_result = {
                "filename": filename,
                "amount": amount,
                "date": date_iso,
                "raw_text": raw_text,
            }
            flash(
                "Photo analysée. Vérifie le montant et la date détectés avant de valider.",
                "success",
            )
            return render_template(
                "submit_expense.html", categories=CATEGORIES, ocr=ocr_result
            )

        # Étape 2 : confirmation des champs -> enregistrement en base
        if action == "confirm":
            filename = request.form.get("photo_filename")
            category = request.form.get("category")
            description = request.form.get("description", "").strip()
            amount_raw = request.form.get("amount", "").replace(",", ".")
            expense_date = request.form.get("expense_date")
            raw_text = request.form.get("raw_text", "")

            try:
                amount = round(float(amount_raw), 2)
            except ValueError:
                amount = None

            if not category or amount is None or not expense_date:
                flash("Merci de renseigner la catégorie, le montant et la date.", "danger")
                ocr_result = {
                    "filename": filename, "amount": amount_raw,
                    "date": expense_date, "raw_text": raw_text,
                }
                return render_template("submit_expense.html", categories=CATEGORIES, ocr=ocr_result)

            db.execute(
                """INSERT INTO expenses
                   (user_id, category, description, amount, expense_date,
                    photo_filename, ocr_raw_text, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (
                    user["id"], category, description, amount, expense_date,
                    filename, raw_text, datetime.utcnow().isoformat(),
                ),
            )
            db.commit()
            flash("Note de frais envoyée au trésorier. ✅", "success")
            return redirect(url_for("member_dashboard"))

    return render_template("submit_expense.html", categories=CATEGORIES, ocr=ocr_result)


@app.route("/nouvelle-note/kilometrique", methods=["GET", "POST"])
@login_required
def submit_mileage():
    """Remboursement de frais kilométriques : pas de justificatif, montant calculé avec le barème."""
    user = current_user()
    db = get_db()
    rates = get_mileage_rates()
    rates_by_code = {r["code"]: r for r in rates}

    # Pré-remplit la puissance fiscale avec celle utilisée la dernière fois
    last = db.execute(
        "SELECT fiscal_power FROM expenses WHERE user_id = ? AND expense_type = 'mileage' "
        "ORDER BY created_at DESC LIMIT 1",
        (user["id"],),
    ).fetchone()
    form = {
        "expense_date": datetime.now().strftime("%Y-%m-%d"),
        "departure": "", "arrival": "", "distance_km": "",
        "round_trip": True, "fiscal_power": last["fiscal_power"] if last else "",
        "description": "", "electric": False, "waived": False,
    }
    donor = get_donor(user["id"])

    if request.method == "POST":
        donor = {k: request.form.get(f"donor_{k}", "").strip() for k in DONOR_FIELDS}
        form = {
            "expense_date": request.form.get("expense_date", ""),
            "departure": request.form.get("departure", "").strip(),
            "arrival": request.form.get("arrival", "").strip(),
            "distance_km": request.form.get("distance_km", ""),
            "round_trip": request.form.get("round_trip") == "1",
            "fiscal_power": request.form.get("fiscal_power", ""),
            "description": request.form.get("description", "").strip(),
            "electric": request.form.get("electric") == "1",
            "waived": request.form.get("waived") == "1",
        }
        distance = parse_number(form["distance_km"])
        rate_row = rates_by_code.get(form["fiscal_power"])

        errors = []
        if not form["expense_date"]:
            errors.append("la date")
        if not form["departure"] or not form["arrival"]:
            errors.append("le lieu de départ et d'arrivée")
        if distance is None or distance <= 0 or distance > 5000:
            errors.append("une distance valide (en km)")
        if not rate_row:
            errors.append("la puissance fiscale du véhicule")
        if form["waived"] and not all(donor[k] for k in ("last_name", "first_name", "street", "zip", "city")):
            errors.append("ton nom, prénom et adresse (pour le reçu fiscal)")

        if errors:
            flash("Merci de renseigner " + ", ".join(errors) + ".", "danger")
        else:
            total_km = distance * (2 if form["round_trip"] else 1)
            rate = rate_row["rate"]
            if form["electric"]:
                rate = round(rate * 1.2, 4)  # majoration de 20 % des véhicules électriques
            amount = round(total_km * rate, 2)
            db.execute(
                """INSERT INTO expenses
                   (user_id, category, description, amount, expense_date, status, created_at,
                    expense_type, departure, arrival, distance_km, round_trip, fiscal_power, rate_per_km)
                   VALUES (?, ?, ?, ?, ?, 'pending', ?, 'mileage', ?, ?, ?, ?, ?, ?)""",
                (
                    user["id"], MILEAGE_CATEGORY, form["description"], amount, form["expense_date"],
                    datetime.utcnow().isoformat(), form["departure"], form["arrival"],
                    round(distance, 1), 1 if form["round_trip"] else 0, form["fiscal_power"], rate,
                ),
            )
            expense_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            if form["electric"]:
                db.execute("UPDATE expenses SET electric = 1 WHERE id = ?", (expense_id,))
            if form["waived"]:
                db.execute(
                    "UPDATE expenses SET waived = 1, waived_at = ? WHERE id = ?",
                    (datetime.now().strftime("%Y-%m-%d"), expense_id),
                )
                db.execute(
                    f"INSERT OR REPLACE INTO donors (user_id, {', '.join(DONOR_FIELDS)}) "
                    f"VALUES (?{', ?' * len(DONOR_FIELDS)})",
                    (user["id"], *[donor[k] for k in DONOR_FIELDS]),
                )
            db.commit()
            flash(f"Frais kilométriques envoyés au trésorier : {amount:.2f} € ✅", "success")
            return redirect(url_for("member_dashboard"))

    return render_template("submit_mileage.html", rates=rates, form=form, donor=donor)


def annual_amount(km, code, base_rate, electric):
    """Indemnité annuelle selon la tranche de kilométrage."""
    mid_rate, mid_fixed, top_rate = HIGH_MILEAGE_RATES[code]
    if km <= 5000:
        amount = km * base_rate
    elif km <= 20000:
        amount = km * mid_rate + mid_fixed
    else:
        amount = km * top_rate
    return round(amount * (1.2 if electric else 1), 2)


@app.route("/declaration-annuelle", methods=["GET", "POST"])
@login_required
def annual_declaration():
    user = current_user()
    db = get_db()
    rates = get_mileage_rates()
    rates_by_code = {r["code"]: r for r in rates}
    this_year = datetime.now().year
    years = [this_year, this_year - 1]
    donor = get_donor(user["id"])
    form = {"year": this_year, "role": "", "days": [], "weekly_km": "", "weeks": "",
            "trips": [], "fiscal_power": "", "electric": False, "waived": False}

    if request.method == "POST":
        donor = {k: request.form.get(f"donor_{k}", "").strip() for k in DONOR_FIELDS}
        # Correction des coordonnées seules : aucune déclaration n'est créée
        if request.form.get("action") == "save_donor":
            if not all(donor[k] for k in ("last_name", "first_name", "street", "zip", "city")):
                flash("Merci de renseigner ton nom, prénom et adresse.", "danger")
            else:
                db.execute(
                    f"INSERT OR REPLACE INTO donors (user_id, {', '.join(DONOR_FIELDS)}) "
                    f"VALUES (?{', ?' * len(DONOR_FIELDS)})",
                    (user["id"], *[donor[k] for k in DONOR_FIELDS]),
                )
                db.commit()
                flash("Coordonnées enregistrées ✅ Un reçu déjà créé ne change pas : "
                      "le trésorier doit l'annuler puis le recréer.", "success")
            return redirect(url_for("annual_declaration"))
        columns = ("date", "reason", "departure", "arrival", "km")
        trips = [
            dict(zip(columns, (value.strip() for value in row)))
            for row in zip(*(request.form.getlist(f"trip_{c}") for c in columns))
            if any(value.strip() for value in row)
        ]
        form = {
            "year": request.form.get("year", type=int),
            "role": request.form.get("role", "").strip(),
            "days": [d for d in WEEK_DAYS if d in request.form.getlist("days")],
            "weekly_km": request.form.get("weekly_km", "").strip(),
            "weeks": request.form.get("weeks", "").strip(),
            "trips": trips,
            "fiscal_power": request.form.get("fiscal_power", ""),
            "electric": request.form.get("electric") == "1",
            "waived": request.form.get("waived") == "1",
        }
        wants_cerfa = request.form.get("action") != "reimburse"
        if not wants_cerfa:
            form["waived"] = False
        errors = []
        weekly = parse_number(form["weekly_km"]) if form["weekly_km"] else 0.0
        weeks = parse_number(form["weeks"]) if form["weeks"] else 0.0
        if form["year"] not in years:
            errors.append("l'année")
        if not all(donor[k] for k in ("last_name", "first_name", "street", "zip", "city")):
            errors.append("ton nom, prénom et adresse")
        if not form["role"]:
            errors.append("ta fonction dans l'association")
        if weekly is None or weeks is None or not 0 <= weekly <= 5000 or not 0 <= weeks <= 52 or weeks % 1:
            errors.append("des km par semaine et un nombre de semaines (0 à 52) valides")
            weekly = weeks = 0.0
        elif bool(weekly) != bool(weeks):
            errors.append("à la fois les km par semaine et le nombre de semaines")
        elif weekly and not form["days"]:
            errors.append("tes jours de présence")
        other_km = 0.0
        for t in trips:
            km = parse_number(t["km"])
            if not t["departure"] or not t["arrival"] or km is None or not 0 < km <= 20000:
                errors.append("départ, arrivée et km de chaque autre déplacement")
                break
            if not t["reason"] or not t["date"].startswith(f"{form['year']}-"):
                errors.append("le motif et une date de l'année déclarée pour chaque autre déplacement")
                break
            other_km += km
        total_km = round(weekly * weeks + other_km, 1)
        if total_km <= 0 and not errors:
            errors.append("au moins un déplacement")
        if form["fiscal_power"] not in rates_by_code:
            errors.append("la puissance fiscale du véhicule")

        # Une seule déclaration annuelle active : la tranche du barème dépend du total
        already = db.execute(
            "SELECT 1 FROM expenses WHERE user_id = ? AND details IS NOT NULL "
            "AND status != 'rejected' AND substr(expense_date, 1, 4) = ?",
            (user["id"], str(form["year"])),
        ).fetchone()

        if wants_cerfa and not form["waived"]:
            errors.append("la case de renonciation au remboursement (obligatoire pour un Cerfa)")

        if already:
            flash(f"Tu as déjà envoyé ta déclaration {form['year']}. Pour la corriger, "
                  "demande au trésorier de la refuser.", "danger")
        elif errors:
            flash("Merci de renseigner " + ", ".join(errors) + ".", "danger")
        else:
            code = form["fiscal_power"]
            amount = annual_amount(total_km, code, rates_by_code[code]["rate"], form["electric"])
            details = json.dumps({
                "year": form["year"], "role": form["role"], "days": form["days"],
                "weekly_km": weekly, "weeks": int(weeks), "trips": trips,
                "other_km": round(other_km, 1), "total_km": total_km,
            }, ensure_ascii=False)
            today = datetime.now().strftime("%Y-%m-%d")
            expense_id = db.execute(
                """INSERT INTO expenses
                   (user_id, category, description, amount, expense_date, status, created_at,
                    expense_type, distance_km, round_trip, fiscal_power, rate_per_km,
                    electric, waived, waived_at, details)
                   VALUES (?, ?, ?, ?, ?, 'pending', ?, 'mileage', ?, 0, ?, ?, ?, ?, ?, ?)""",
                (
                    user["id"], MILEAGE_CATEGORY,
                    f"Déclaration annuelle {form['year']} ({form['role']})", amount,
                    today if form["year"] == this_year else f"{form['year']}-12-31",
                    datetime.utcnow().isoformat(), total_km, code, round(amount / total_km, 4),
                    int(form["electric"]), int(form["waived"]),
                    today if form["waived"] else None, details,
                ),
            ).lastrowid
            db.execute(
                f"INSERT OR REPLACE INTO donors (user_id, {', '.join(DONOR_FIELDS)}) "
                f"VALUES (?{', ?' * len(DONOR_FIELDS)})",
                (user["id"], *[donor[k] for k in DONOR_FIELDS]),
            )
            db.commit()
            summary = f"{total_km:g} km, {amount:.2f} €"
            # Seul le trésorier obtient un reçu signé immédiatement ; les autres
            # déclarations sont vérifiées avant que la signature soit apposée.
            if (wants_cerfa and user["role"] == "treasurer" and os.path.exists(SIGNATURE_PATH)
                    and organisation_complete(get_organisation())):
                db.execute(
                    "UPDATE expenses SET status = 'approved', reviewed_at = ? WHERE id = ?",
                    (datetime.utcnow().isoformat(), expense_id),
                )
                db.commit()
                create_receipt(user["id"], int(today[:4]))
                flash(f"Ton Cerfa est prêt ({summary}) ✅", "success")
            elif wants_cerfa and user["role"] == "treasurer":
                flash("Déclaration enregistrée. Pour obtenir le Cerfa signé, complète l'association et "
                      "ajoute ta signature dans « Reçus fiscaux », puis valide la note et crée le reçu.", "warning")
            elif wants_cerfa:
                flash(f"Demande de Cerfa enregistrée ({summary}). Il sera téléchargeable ici "
                      "après vérification par le trésorier ✅", "success")
            else:
                flash(f"Déclaration envoyée au trésorier : {summary} ✅", "success")
            return redirect(url_for("expense_detail", expense_id=expense_id))

    return render_template(
        "annual_declaration.html", rates=rates, form=form, donor=donor, years=years,
        week_days=WEEK_DAYS, high_rates=HIGH_MILEAGE_RATES,
    )


@app.route("/bareme-km", methods=["GET", "POST"])
@treasurer_required
def mileage_rates():
    db = get_db()
    rates = get_mileage_rates()
    if request.method == "POST":
        updated = 0
        for r in rates:
            value = parse_number(request.form.get(f"rate_{r['code']}"))
            if value is None or value < 0 or value > 5:
                flash(f"Taux invalide pour « {r['label']} ».", "danger")
                return render_template("mileage_rates.html", rates=rates)
            db.execute("UPDATE mileage_rates SET rate = ? WHERE code = ?", (round(value, 3), r["code"]))
            updated += 1
        db.commit()
        flash("Barème kilométrique mis à jour (s'applique aux prochaines saisies).", "success")
        return redirect(url_for("mileage_rates"))
    return render_template("mileage_rates.html", rates=rates)


@app.route("/note/<int:expense_id>")
@login_required
def expense_detail(expense_id):
    user = current_user()
    db = get_db()
    expense = db.execute(
        "SELECT e.*, u.full_name, u.email FROM expenses e JOIN users u ON u.id = e.user_id WHERE e.id = ?",
        (expense_id,),
    ).fetchone()

    if not expense:
        flash("Note de frais introuvable.", "danger")
        return redirect(url_for("dashboard"))

    if user["role"] != "treasurer" and expense["user_id"] != user["id"]:
        flash("Tu n'as pas accès à cette note de frais.", "danger")
        return redirect(url_for("dashboard"))

    receipt = db.execute(
        "SELECT * FROM receipts WHERE id = ? AND cancelled_at IS NULL", (expense["receipt_id"],)
    ).fetchone()
    return render_template(
        "expense_detail.html", expense=expense, receipt=receipt,
        details=json.loads(expense["details"]) if expense["details"] else None,
    )


@app.route("/uploads/<path:filename>")
@login_required
def uploaded_file(filename):
    return send_from_directory(UPLOAD_DIR, filename)


# ----------------------------------------------------------------------------
# Routes : espace trésorier
# ----------------------------------------------------------------------------

@app.route("/tresorerie")
@treasurer_required
def treasurer_dashboard():
    db = get_db()
    status_filter = request.args.get("status", "pending")
    category_filter = request.args.get("category", "")
    member_filter = request.args.get("member_id", "")

    query = """SELECT e.*, u.full_name FROM expenses e JOIN users u ON u.id = e.user_id WHERE 1 = 1"""
    params = []

    if status_filter != "all":
        query += " AND e.status = ?"
        params.append(status_filter)

    if category_filter:
        query += " AND e.category = ?"
        params.append(category_filter)

    if member_filter:
        query += " AND e.user_id = ?"
        params.append(member_filter)

    query += " ORDER BY e.created_at DESC"
    expenses = db.execute(query, params).fetchall()

    counts = db.execute(
        "SELECT status, COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total FROM expenses GROUP BY status"
    ).fetchall()

    members = db.execute("SELECT id, full_name FROM users ORDER BY full_name ASC").fetchall()

    return render_template(
        "treasurer_dashboard.html",
        expenses=expenses,
        counts=counts,
        status_filter=status_filter,
        category_filter=category_filter,
        member_filter=member_filter,
        categories=CATEGORIES + [MILEAGE_CATEGORY],
        members=members,
    )


@app.route("/note/<int:expense_id>/statut", methods=["POST"])
@treasurer_required
def update_expense_status(expense_id):
    new_status = request.form.get("status")
    comment = request.form.get("comment", "").strip()

    if new_status not in ("approved", "rejected", "reimbursed", "pending"):
        flash("Statut invalide.", "danger")
        return redirect(url_for("treasurer_dashboard"))

    db = get_db()
    expense = db.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if expense and expense["receipt_id"]:
        flash("Un reçu fiscal a été émis pour cette note : annule d'abord le reçu.", "danger")
        return redirect(url_for("expense_detail", expense_id=expense_id))
    if expense and expense["waived"] and new_status == "reimbursed":
        flash("Le bénévole a renoncé au remboursement : cette note ne peut pas être remboursée.", "danger")
        return redirect(url_for("expense_detail", expense_id=expense_id))
    db.execute(
        "UPDATE expenses SET status = ?, reviewer_comment = ?, reviewed_at = ? WHERE id = ?",
        (new_status, comment, datetime.utcnow().isoformat(), expense_id),
    )
    db.commit()
    flash("Statut mis à jour.", "success")
    return redirect(url_for("expense_detail", expense_id=expense_id))


@app.route("/tresorerie/export.csv")
@treasurer_required
def export_csv():
    db = get_db()
    expenses = db.execute(
        """SELECT e.*, u.full_name, u.email, u.rib FROM expenses e JOIN users u ON u.id = e.user_id
           ORDER BY e.expense_date ASC"""
    ).fetchall()

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow([
        "Date", "Membre", "Email", "RIB", "Catégorie", "Description",
        "Trajet", "Km total", "Puissance (CV)", "Taux (€/km)",
        "Montant (€)", "Statut", "Commentaire", "Abandon de frais", "N° reçu fiscal",
    ])
    numbers = {r["id"]: r["number"] for r in db.execute("SELECT id, number FROM receipts")}
    for e in expenses:
        is_mileage = e["expense_type"] == "mileage"
        if is_mileage:
            km_total = (e["distance_km"] or 0) * (2 if e["round_trip"] else 1)
            if e["details"]:
                d = json.loads(e["details"])
                parts = [f"{d['weekly_km']:g} km x {d['weeks']} semaines"] if d["weeks"] else []
                parts += [
                    " ".join(filter(None, [t.get("date"), t.get("reason")]))
                    + f" : {t['departure']} → {t['arrival']} ({t['km']} km)"
                    for t in d["trips"]
                ]
                trajet = " ; ".join(parts)
            else:
                trajet = f"{e['departure']} → {e['arrival']}" + (" (aller-retour)" if e["round_trip"] else "")
        writer.writerow([
            e["expense_date"], e["full_name"], e["email"], "" if e["waived"] else e["rib"] or "", e["category"],
            e["description"] or "",
            trajet if is_mileage else "",
            f"{km_total:.1f}".replace(".", ",") if is_mileage else "",
            e["fiscal_power"] or "" if is_mileage else "",
            f"{e['rate_per_km']:.3f}".replace(".", ",") if is_mileage and e["rate_per_km"] is not None else "",
            f"{e['amount']:.2f}" if e["amount"] else "",
            e["status"], e["reviewer_comment"] or "",
            "oui" if e["waived"] else "", numbers.get(e["receipt_id"], ""),
        ])

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=notes_de_frais.csv"},
    )


# ----------------------------------------------------------------------------
# Routes : reçus fiscaux (Cerfa 2041-RD)
# ----------------------------------------------------------------------------

@app.route("/recus-fiscaux")
@treasurer_required
def receipts():
    db = get_db()
    to_issue = db.execute(
        """SELECT e.user_id, u.full_name, substr(e.waived_at, 1, 4) AS year,
                  COUNT(*) AS n, SUM(e.amount) AS total
           FROM expenses e JOIN users u ON u.id = e.user_id
           WHERE e.waived = 1 AND e.status = 'approved' AND e.receipt_id IS NULL
           GROUP BY e.user_id, year ORDER BY year, u.full_name"""
    ).fetchall()
    issued = db.execute(
        """SELECT r.*, u.full_name FROM receipts r JOIN users u ON u.id = r.user_id
           ORDER BY r.id DESC"""
    ).fetchall()
    # Au-delà de 5 000 km dans l'année, le barème change
    over_limit = db.execute(
        """SELECT u.full_name, substr(e.expense_date, 1, 4) AS year,
                  SUM(e.distance_km * (CASE WHEN e.round_trip THEN 2 ELSE 1 END)) AS km
           FROM expenses e JOIN users u ON u.id = e.user_id
           WHERE e.expense_type = 'mileage' AND e.status != 'rejected'
           GROUP BY e.user_id, year HAVING km > 5000 AND SUM(e.details IS NULL) > 0"""
    ).fetchall()
    return render_template(
        "receipts.html", to_issue=to_issue, issued=issued, over_limit=over_limit,
        org=get_organisation(), has_signature=os.path.exists(SIGNATURE_PATH),
    )


@app.route("/recus-fiscaux/association", methods=["POST"])
@treasurer_required
def save_organisation():
    db = get_db()
    for key in ORG_FIELDS:
        db.execute(
            "INSERT OR REPLACE INTO organisation (key, value) VALUES (?, ?)",
            (key, request.form.get(key, "").strip()),
        )
    db.commit()
    flash("Informations de l'association enregistrées.", "success")
    return redirect(url_for("receipts"))


def organisation_complete(org):
    return all(org[k] for k in ("name", "registration", "street", "zip", "city", "purpose"))


def create_receipt(user_id, year):
    """Crée le reçu des notes abandonnées et validées ; retourne (id, numéro) ou None."""
    db = get_db()
    db.execute("BEGIN IMMEDIATE")  # évite deux reçus pour les mêmes notes (double clic)
    notes = db.execute(
        """SELECT * FROM expenses WHERE user_id = ? AND waived = 1 AND status = 'approved'
           AND receipt_id IS NULL AND substr(waived_at, 1, 4) = ?""",
        (user_id, str(year)),
    ).fetchall()
    if not notes:
        db.rollback()
        return None

    amount = round(sum(n["amount"] for n in notes), 2)
    seq = db.execute("SELECT COUNT(*) FROM receipts WHERE year = ?", (year,)).fetchone()[0] + 1
    number = f"{year}-{seq:03d}"
    today = datetime.now().strftime("%Y-%m-%d")
    pdf = build_receipt(
        get_organisation(), get_donor(user_id), number, amount, max(n["waived_at"] for n in notes),
        signature=SIGNATURE_PATH if os.path.exists(SIGNATURE_PATH) else None, signed_on=today,
    )
    with open(os.path.join(RECEIPT_DIR, f"{number}.pdf"), "wb") as f:
        f.write(pdf)
    receipt_id = db.execute(
        "INSERT INTO receipts (number, user_id, year, amount, issued_at) VALUES (?, ?, ?, ?, ?)",
        (number, user_id, year, amount, today),
    ).lastrowid
    db.executemany(
        "UPDATE expenses SET receipt_id = ? WHERE id = ?", [(receipt_id, n["id"]) for n in notes]
    )
    db.commit()
    return receipt_id, number


@app.route("/recus-fiscaux/emettre", methods=["POST"])
@treasurer_required
def issue_receipt():
    user_id = request.form.get("user_id", type=int)
    year = request.form.get("year", type=int)
    if not organisation_complete(get_organisation()):
        flash("Complète d'abord les informations de l'association.", "danger")
        return redirect(url_for("receipts"))
    receipt = create_receipt(user_id, year)
    if not receipt:
        flash("Aucune note validée à inclure dans un reçu.", "warning")
    elif os.path.exists(SIGNATURE_PATH):
        flash(f"Reçu {receipt[1]} créé et signé. Le bénévole peut le télécharger depuis sa note.", "success")
    else:
        flash(f"Reçu {receipt[1]} créé. Télécharge-le, signe-le et remets-le au bénévole.", "success")
    return redirect(url_for("receipts"))


@app.route("/recus-fiscaux/signature", methods=["POST"])
@treasurer_required
def save_signature():
    from PIL import Image, ImageOps

    file = request.files.get("signature")
    try:
        src = ImageOps.exif_transpose(Image.open(file.stream)).convert("RGBA")
        # un PNG déjà détouré est d'abord reposé sur du blanc
        img = Image.alpha_composite(Image.new("RGBA", src.size, "white"), src).convert("RGB")
        img.thumbnail((1200, 1200))
        # fond blanc rendu transparent pour ne pas masquer le formulaire
        alpha = img.convert("L").point(lambda v: 0 if v > 215 else 255)
        box = alpha.getbbox()
        img.putalpha(alpha)
        img.crop(box).save(SIGNATURE_PATH, "PNG")
    except Exception:
        flash("Image illisible : choisis une photo ou un PNG/JPG de ta signature.", "danger")
    else:
        flash("Signature enregistrée : elle sera apposée sur les prochains reçus.", "success")
    return redirect(url_for("receipts"))


@app.route("/recus-fiscaux/<int:receipt_id>.pdf")
@login_required
def download_receipt(receipt_id):
    user = current_user()
    row = get_db().execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
    if not row or (user["role"] != "treasurer"
                   and (row["user_id"] != user["id"] or row["cancelled_at"])):
        flash("Reçu introuvable.", "danger")
        return redirect(url_for("dashboard"))
    return send_from_directory(RECEIPT_DIR, f"{row['number']}.pdf", as_attachment=True,
                               download_name=f"recu-fiscal-{row['number']}.pdf")


@app.route("/recus-fiscaux/<int:receipt_id>/annuler", methods=["POST"])
@treasurer_required
def cancel_receipt(receipt_id):
    db = get_db()
    db.execute("UPDATE receipts SET cancelled_at = ? WHERE id = ?",
               (datetime.now().strftime("%Y-%m-%d"), receipt_id))
    db.execute("UPDATE expenses SET receipt_id = NULL WHERE receipt_id = ?", (receipt_id,))
    db.commit()
    flash("Reçu annulé (son numéro n'est pas réutilisé).", "success")
    return redirect(url_for("receipts"))


# ----------------------------------------------------------------------------
# Routes : gestion des membres (trésorier uniquement)
# ----------------------------------------------------------------------------

@app.route("/membres")
@treasurer_required
def admin_users():
    db = get_db()
    users = db.execute("SELECT * FROM users ORDER BY full_name ASC").fetchall()
    return render_template("admin_users.html", users=users)


@app.route("/membres/<int:user_id>/role", methods=["POST"])
@treasurer_required
def toggle_role(user_id):
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user:
        flash("Membre introuvable.", "danger")
        return redirect(url_for("admin_users"))

    if user["id"] == current_user()["id"]:
        flash("Tu ne peux pas changer ton propre rôle depuis cette page.", "warning")
        return redirect(url_for("admin_users"))

    new_role = "member" if user["role"] == "treasurer" else "treasurer"
    db.execute("UPDATE users SET role = ? WHERE id = ?", (new_role, user_id))
    db.commit()
    flash(f"{user['full_name']} est maintenant {'trésorier' if new_role == 'treasurer' else 'membre'}.", "success")
    return redirect(url_for("admin_users"))


# ----------------------------------------------------------------------------
# Lancement
# ----------------------------------------------------------------------------

if __name__ == "__main__":
    init_db()
    app.run(debug=True, host="0.0.0.0", port=5000)
else:
    # Assure que la base existe aussi quand l'app est lancée via un serveur WSGI
    init_db()
