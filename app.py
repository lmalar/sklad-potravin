from flask import Flask, render_template, request, redirect, url_for, jsonify, session, Response, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect, CSRFError
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import requests
import os
import csv
import re
import sqlite3
import unicodedata
from io import StringIO
import glob

app = Flask(__name__)
# Secret key musí být stabilní, jinak se při každém restartu ztratí session
# a neplatí CSRF tokeny. Lze přepsat proměnnou prostředí SECRET_KEY.
app.secret_key = os.environ.get('SECRET_KEY') or 'sklad-potravin-zmenit-v-produkci-2024'

# --- Časová zóna (lze přepsat proměnnou prostředí) ---
# Databáze i logy používají UTC; "dnes" pro barevné podbarvení expirace se ale
# musí počítat v místní zóně, jinak se stav posune kolem půlnoci.
APP_TIMEZONE = os.environ.get('APP_TIMEZONE', 'Europe/Prague')

def local_now():
    """Aktuální čas v nakonfigurované zóně. Při neplatné zóně se použije UTC."""
    try:
        return datetime.now(ZoneInfo(APP_TIMEZONE))
    except Exception:
        return datetime.now(timezone.utc)

def local_today():
    return local_now().date()

# --- Zálohy ---
BACKUP_KEEP_COUNT = int(os.environ.get('BACKUP_KEEP_COUNT', 30))
BACKUP_KEEP_DAYS = int(os.environ.get('BACKUP_KEEP_DAYS', 0))

# --- Expirace ---
# Kolik měsíců předem má položka svítit žlutě („brzy vyprší").
EXPIRY_WARN_MONTHS = int(os.environ.get('EXPIRY_WARN_MONTHS', 1))
db_path = os.path.join(os.path.dirname(__file__), 'data', 'sklad.db')
os.makedirs(os.path.dirname(db_path), exist_ok=True)
app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)

# Ochrana proti CSRF (Cross-Site Request Forgery).
# Token se automaticky přidává do všech formulářů, které jej obsahují
# přes {{ csrf_token() }} (viz base.html) a do AJAX hlavičky X-CSRFToken.
csrf = CSRFProtect(app)

class Item(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    barcode = db.Column(db.String(50))
    name = db.Column(db.String(200), nullable=False)
    category = db.Column(db.String(50), nullable=False, default='Potraviny')
    group_name = db.Column(db.String(100), nullable=False, default='')
    count = db.Column(db.Integer, nullable=False, default=1)
    package_size = db.Column(db.Float, nullable=True)
    unit = db.Column(db.String(20), nullable=False)
    expiration = db.Column(db.Date, nullable=True)
    location = db.Column(db.String(100), nullable=False)
    added_date = db.Column(db.DateTime, default=datetime.utcnow)
    # Seskupování: group_auto=1 znamená, že skupinu/kategorii doplnila aplikace.
    group_auto = db.Column(db.Integer, nullable=False, default=0)
    auto_category = db.Column(db.Integer, nullable=False, default=0)
    group_learned = db.Column(db.Integer, nullable=False, default=0)

class BarcodeCache(db.Model):
    """Lokální 'naučené' čárové kódy: co uživatel jednou vyplnil ručně,
    aplikace si zapamatuje a příště doplní automaticky (funguje i offline)."""
    id = db.Column(db.Integer, primary_key=True)
    barcode = db.Column(db.String(50), nullable=False, unique=True, index=True)
    name = db.Column(db.String(200), nullable=False)
    category = db.Column(db.String(50), default='Potraviny')
    group_name = db.Column(db.String(100), nullable=False, default='')
    package_size = db.Column(db.Float, nullable=True)
    unit = db.Column(db.String(20), default='ks')
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


def remember_barcode(barcode, name, category, group_name, package_size, unit):
    """Uloží/aktualizuje naučený kód. Tichě ignoruje prázdné hodnoty a chyby."""
    barcode = (barcode or '').strip()
    name = (name or '').strip()
    if not barcode or not name:
        return
    try:
        entry = BarcodeCache.query.filter_by(barcode=barcode).first()
        if entry:
            entry.name = name
            entry.category = category or entry.category
            entry.group_name = group_name or entry.group_name
            entry.package_size = package_size if package_size is not None else entry.package_size
            entry.unit = unit or entry.unit
        else:
            db.session.add(BarcodeCache(
                barcode=barcode, name=name, category=category or 'Potraviny',
                group_name=group_name or '', package_size=package_size, unit=unit or 'ks'
            ))
        db.session.commit()
    except Exception:
        db.session.rollback()

# ============================================================
#  Automatické seskupení podle názvu (česky i cizojazyčně)
# ============================================================
# Slovník: kanonická skupina -> klíčová slova (v normalizovaném tvaru bez diakritiky).
# Pořadí rozhoduje: první shoda vyhrává, proto specifičtější pojmy jsou výš.
GROUP_RULES = [
    # --- Drogerie / domácnost (musí být před potravinami kvůli "Sůl do myčky" apod.) ---
    ('Drogerie', 'Čisticí prostředky', ['jar', 'sanytol', 'cilit', 'čistič', 'cistic', 'odmašt', 'savo', 'domestos']),
    ('Drogerie', 'Praní', ['ariel', 'persil', 'aviváž', 'avivaz', 'prášek na praní', 'prací prostř', 'praci prostredek', 'gel na prani', 'lenor']),
    ('Drogerie', 'Mycí tablety a sůl', ['tablety do myčky', 'tablety do mycky', 'sůl do myčky', 'sul do mycky', 'sůl do vany', 'sul do vany', 'leštidlo', 'lestidlo', 'finish']),
    ('Drogerie', 'Kosmetika', ['balea', 'sprcháč', 'sprchac', 'kondicionér', 'kondicioner', 'šampon', 'sampon', 'mýdlo', 'mydlo', 'mundspülung', 'mundspulung', 'sul a olej', 'sprchový', 'zubní']),
    ('Drogerie', 'Papírové zboží', ['toaletní papír', 'toaletni papir', 'kuchyňské role', 'kuchynske role', 'papírové utěrky', 'papirove uterky']),
    ('Drogerie', 'Dámská hygiena', ['vložky', 'vlozky', 'tampony']),
    ('Drogerie', 'Osvěžovače', ['vonné tyčinky', 'vonne tycinky', 'osvěžovač', 'osvezovac', 'passat', 'vonná svíčka']),
    # --- Potraviny ---
    ('Potraviny', 'Těstoviny', ['testovin', 'těstovin', 'spaghett', 'špaget', 'penne', 'fusilli', 'rigate', 'linguini', 'linguine', 'torti', 'coquillet', 'spiral', 'zavitk', 'závitk', 'tarhonya', 'tarhona', 'polenta', 'nudle', 'nudeltopf', 'makaron', 'kolínka', 'kolinka']),
    ('Potraviny', 'Rýže', ['rýže', 'ryze', 'basmati', 'jasmine', 'arborio']),
    ('Potraviny', 'Pelety, vločky, kaše', ['vločk', 'vlock', 'lupínk', 'lupink', 'müsli', 'musli', 'corn flakes', 'granol', 'cereal', 'caro']),
    ('Potraviny', 'Ořechy a sušené ovoce', ['ořech', 'orech', 'kešu', 'kesu', 'mandl', 'vlašsk', 'vlassk', 'cashew', 'nuts', 'pistácie', 'pistacie', 'sušené', 'susene', 'mrazem sušen', 'lyofiliz', 'rozink', 'brusink', 'datle', 'mango', 'ananas', 'borůvk', 'boruvk', 'malin', 'jabl', 'kokosové mléko', 'kokosove mleko', 'coconut milk']),
    ('Potraviny', 'Mléčné výrobky', ['mléko', 'mleko', 'smetan', 'jogurt', 'sýr', 'syr', 'masl', 'tvaroh', 'beurre', 'cacahuete', 'bryndza']),
    ('Potraviny', 'Mouky a krupice', ['mouka', 'múka', 'muka', 'hladk', 'polohrub', 'polohruba', 'hrubá', 'hruba', 'semolin', 'žitn', 'zitn']),
    ('Potraviny', 'Cukr a sladidla', ['cukr', 'krupice', 'třtinový', 'trtinovy', 'gelfix', 'sirupfix', 'sladidl', 'med', 'miel', 'javorov', 'sirup']),
    ('Potraviny', 'Koření a dochucovadla', ['sůl', 'sul', 'mák', 'mak ', 'pepř', 'pepr', 'paprik', 'gulyásk', 'gulyask', 'pörkölt', 'porkolt', 'ízesítő', 'izesito', 'pirosarany', 'zwiebelcreme', 'maggi', 'bujón', 'bujon', 'kakao', 'pek tin', 'pektin']),
    ('Potraviny', 'Oleje a octy', ['olej', 'oct', 'řepkov', 'repkov', 'slunečnic', 'slunecnic', 'olivov']),
    ('Potraviny', 'Konzervy a omáčky', ['pasta', 'passata', 'pomodoro', 'tomato', 'rajčat', 'rajcat', 'konzerv', 'kukuřic', 'kukurici', 'donaci', 'krema', 'creme']),
    ('Potraviny', 'Luštěniny', ['čočka', 'cocka', 'fazol', 'hrách', 'hrach', 'cizrna', 'beans', 'peas', 'sója', 'soja']),
    ('Potraviny', 'Pečivo a sladkosti', ['sušenk', 'susenk', 'keks', 'biscoff', 'pombar', 'čokolád', 'cokolad', 'kokosov', 'cukroví', 'cukrovi', 'vánoční', 'vanocni', 'granko']),
    ('Potraviny', 'Polévky a hotovky', ['polevk', 'polévk', 'sup', 'suppe', 'eintopf', 'vývar', 'vyvar']),
    ('Potraviny', 'Káva a čaj', ['kafe', 'káv', 'kav', 'espresso', 'čaj', 'caj', 'sierra']),
    ('Potraviny', 'Nápoje a voda', ['vincentka', 'voda', 'džus', 'dzus', 'cola', 'pivo', 'víno', 'vino', 'lihov', 'limonád', 'limonad']),
]

# Země původu se odvozuje z prefixu EAN (GS1).
NON_FOOD_GROUPS = {'Čisticí prostředky', 'Praní', 'Mycí tablety a sůl', 'Kosmetika',
                   'Papírové zboží', 'Dámská hygiena', 'Osvěžovače'}

# Značky (první slovo názvu), které nechceme jako skupinu, ale patří do kategorie.
BRAND_TO_GROUP = {
    'breakfast': 'Pelety, vločky, kaše', 'magnesia': 'Nápoje a voda', 'melta': 'Káva a čaj',
    'adriana': 'Těstoviny', 'barilla': 'Těstoviny', 'pernerka': 'Mouky a krupice',
    'sedita': 'Těstoviny', 'fermato': 'Ořechy a sušené ovoce', 'lyofilizovane': 'Ořechy a sušené ovoce',
    'kuvertura': 'Pečivo a sladkosti', 'babylove': 'Pelety, vločky, kaše',
}
EAN_PREFIX = {
    '859': 'Česko', '858': 'Slovensko', '855': 'Turecko', '869': 'Turecko',
    '380': 'Bulharsko', '383': 'Slovinsko', '385': 'Chorvatsko', '387': 'Bosna',
    '400': 'Německo', '401': 'Německo', '410': 'Německo', '420': 'Německo',
    '44': 'Německo', '471': 'Německo', '476': 'Německo',
    '45': 'Japonsko', '46': 'Rusko', '470': 'Kyrgyzstán',
    '30': 'Francie', '340': 'Francie', '376': 'Francie',
    '50': 'Velká Británie', '80': 'Itálie', '84': 'Španělsko',
    '90': 'Rakousko', '91': 'Rakousko', '76': 'Švýcarsko', '750': 'Mexiko',
    '599': 'Maďarsko', '594': 'Rumunsko', '590': 'Polsko', '591': 'Polsko',
    '61': 'Alžírsko', '690': 'Čína', '880': 'Jižní Korea',
}

def _fold(text):
    """Malá písmena, bez diakritiky, sjednocené mezery."""
    text = unicodedata.normalize('NFKD', (text or '').lower())
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r'\s+', ' ', text).strip()

def ean_country(barcode):
    code = _clean_out(barcode or '')
    if not code.isdigit() or len(code) not in (8, 12, 13, 14):
        return ''
    for ln in (3, 2):
        prefix = code[:ln]
        if prefix in EAN_PREFIX:
            return EAN_PREFIX[prefix]
    return ''

def guess_groups(items):
    """Vrátí seznam navržených skupin/kategorií pro dané položky (bez zápisu)."""
    proposals = []
    for item in items:
        folded = _fold(item.name)
        group = category = None
        # 1) Ručně naučené pravidlo má přednost před slovníkem.
        learned = learned_group_for(item.name)
        if learned:
            group = learned
            # Odvodit kategorii ze skupiny (čisticí/papírové zboží = Drogerie).
            category = 'Drogerie' if learned in NON_FOOD_GROUPS else 'Potraviny'
        if group is None:
            for cat, grp, keywords in GROUP_RULES:
                if any(k in folded for k in keywords):
                    category, group = cat, grp
                    break
        # 2) Značka: první slovo názvu, pokud položka nemá skupinu.
        if not group and folded:
            first = folded.split(' ')[0]
            if first in BRAND_TO_GROUP:
                group = BRAND_TO_GROUP[first]
            elif len(first) >= 3 and not first.isdigit():
                group = first.capitalize()
        country = ean_country(item.barcode)
        current_group = (item.group_name or '').strip()
        changes = []
        if group and group != current_group:
            changes.append(('skupina', current_group or '—', group))
        if category and category != (item.category or ''):
            changes.append(('kategorie', item.category or '—', category))
        if country:
            changes.append(('země', '', country))
        proposals.append({
            'id': item.id, 'name': item.name, 'barcode': item.barcode or '',
            'location': item.location,
            'current_group': current_group, 'current_category': item.category or '',
            'proposed_group': group or '', 'proposed_category': category or '',
            'country': country,
            'changes': [{'field': f, 'from': a, 'to': b} for f, a, b in changes],
        })
    return proposals

class GroupRule(db.Model):
    """Naučená pravidla z ručního seskupování: token názvu -> skupina."""
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(60), nullable=False, unique=True, index=True)
    group_name = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


STOPWORDS = {'super', 'extra', 'velky', 'velké', 'maly', 'malé', 'mix', 'bio', 'eco', 'premium',
             'xxl', 'xxx', 'tube', 'gr', 'kg', 'ml', 'ks', 'bal', 'vakuum', 'jemné', 'jemny'}

def _learn_rule(name, group):
    """Z názvu položky vytáhne nejcharakterističtější (nejdelší) slovo a zapíše pravidlo."""
    words = [w for w in _fold(name).replace('|', ' ').split()
             if len(w) >= 4 and not w.isdigit() and w not in STOPWORDS]
    if not words:
        return False
    token = max(words, key=len).rstrip('yáéěiou')
    if len(token) < 4:
        return False
    if GroupRule.query.filter_by(token=token).first():
        return False
    db.session.add(GroupRule(token=token, group_name=group))
    db.session.commit()
    return True

def learned_group_for(name):
    """Zjistí, zda pro název existuje naučené pravidlo z ručního seskupení."""
    folded = _fold(name)
    for rule in GroupRule.query.all():
        if rule.token in folded:
            return rule.group_name
    return None

with app.app_context():
    db.create_all()
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("PRAGMA table_info(item)")
    columns = [col[1] for col in cursor.fetchall()]
    if 'category' not in columns:
        cursor.execute("ALTER TABLE item ADD COLUMN category VARCHAR(50) DEFAULT 'Potraviny'")
    if 'group_name' not in columns:
        cursor.execute("ALTER TABLE item ADD COLUMN group_name VARCHAR(100) DEFAULT ''")
    for col in ('group_auto', 'auto_category', 'group_learned'):
        if col not in columns:
            cursor.execute(f"ALTER TABLE item ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
    # Jednorázové naplnění lokální paměti kódů z již uložených položek,
    # aby se "naučení" týkalo i produktů přidaných dříve.
    cursor.execute("SELECT COUNT(*) FROM barcode_cache")
    if cursor.fetchone()[0] == 0:
        cursor.execute("SELECT barcode, name, category, group_name, package_size, unit FROM item WHERE barcode IS NOT NULL AND barcode != '' AND id IN (SELECT MAX(id) FROM item WHERE barcode IS NOT NULL AND barcode != '' GROUP BY barcode)")
        for row in cursor.fetchall():
            cursor.execute(
                "INSERT OR IGNORE INTO barcode_cache (barcode, name, category, group_name, package_size, unit, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)", row)
    conn.commit()
    conn.close()

@app.route('/')
def index():
    loc_filter = request.args.get('location', '')
    cat_filter = request.args.get('category', '')
    search_q = request.args.get('q', '')
    sort_by = request.args.get('sort', 'expiration')
    
    if loc_filter in ('Všechny', 'None'): loc_filter = ''
    if cat_filter in ('Všechny', 'None'): cat_filter = ''
    
    query = Item.query
    if loc_filter:
        query = query.filter_by(location=loc_filter)
    if cat_filter:
        query = query.filter_by(category=cat_filter)
        
    if sort_by == 'name':
        query = query.order_by(Item.name.asc())
    elif sort_by == 'location':
        query = query.order_by(Item.location.asc())
    elif sort_by == 'category':
        query = query.order_by(Item.category.asc(), Item.group_name.asc())
    else:
        query = query.order_by(Item.expiration.asc())
        
    items = query.all()
    locations = [l[0] for l in db.session.query(Item.location).distinct().all() if l[0]]
    categories = [c[0] for c in db.session.query(Item.category).distinct().all() if c[0]]
    
    def format_size(size):
        if size is None: return ""
        return int(size) if size.is_integer() else size
        
    def get_expiration_status(exp_date):
        if not exp_date: return ""
        today = local_today()
        months_diff = (exp_date.year - today.year) * 12 + (exp_date.month - today.month)
        if months_diff < 0: return "table-danger"
        elif months_diff <= EXPIRY_WARN_MONTHS: return "table-warning"
        return ""
        
    return render_template(
        'index.html',
        items=items,
        locations=locations,
        categories=categories,
        selected_loc=loc_filter,
        selected_cat=cat_filter,
        search_q=search_q,
        sort_by=sort_by,
        message=request.args.get('msg', ''),
        message_type=request.args.get('msg_type', 'info'),
        format_size=format_size,
        get_expiration_status=get_expiration_status
    )

@app.route('/add', methods=['GET', 'POST'])
def add():
    if request.method == 'POST':
        location = request.form.get('location_select')
        if location == '_NEW_':
            location = request.form.get('location_new', '').strip()
        session['last_location'] = location
        
        category = request.form.get('category_select')
        if category == '_NEW_':
            category = request.form.get('category_new', '').strip() or 'Potraviny'
            
        group_name = request.form.get('group_select')
        if group_name == '_NEW_':
            group_name = request.form.get('group_new', '').strip()
        
        ps_str = request.form.get('package_size')
        exp_str = request.form.get('expiration')
        
        new_item = Item(
            barcode=request.form.get('barcode'),
            name=request.form.get('name'),
            category=category,
            group_name=group_name or '',
            count=request.form.get('count', type=int),
            package_size=float(ps_str) if ps_str else None,
            unit=request.form.get('unit'),
            expiration=datetime.strptime(exp_str, '%Y-%m').date() if exp_str else None,
            location=location
        )
        # Pokud uživatel skupinu neurčil, aplikace navrhne skupinu podle názvu
        # (zobrazí se jako "návrh k potvrzení" na stránce Seskupit).
        if not new_item.group_name:
            suggestion = guess_groups([new_item])[0]
            if suggestion['proposed_group']:
                new_item.group_auto = 1
                suggestion_msg = f' Návrh skupiny „{suggestion["proposed_group"]}" najdete v sekci Seskupit.'
            else:
                suggestion_msg = ''
        else:
            new_item.group_auto = 0
            suggestion_msg = ''
        db.session.add(new_item)
        db.session.commit()
        remember_barcode(new_item.barcode, new_item.name, new_item.category,
                         new_item.group_name, new_item.package_size, new_item.unit)
        if suggestion_msg:
            return redirect(url_for('index', msg='Položka uložena.' + suggestion_msg, msg_type='info'))
        return redirect(url_for('index'))
        
    locations = [l[0] for l in db.session.query(Item.location).distinct().all() if l[0]]
    categories = [c[0] for c in db.session.query(Item.category).distinct().all() if c[0]]
    groups = [g[0] for g in db.session.query(Item.group_name).distinct().all() if g[0]]
    
    if not locations: locations = ['Lednice', 'Mrazák', 'Špajz']
    if not categories: categories = ['Potraviny', 'Drogerie', 'Kosmetika']
    last_loc = session.get('last_location', locations[0] if locations else '')
    prefill_barcode = request.args.get('barcode', '').strip()
    
    return render_template('add.html', locations=locations, categories=categories, groups=groups, last_loc=last_loc, prefill_barcode=prefill_barcode)

@app.route('/edit/<int:id>', methods=['GET', 'POST'])
def edit(id):
    item = Item.query.get_or_404(id)
    if request.method == 'POST':
        location = request.form.get('location_select')
        if location == '_NEW_':
            location = request.form.get('location_new', '').strip()
            
        category = request.form.get('category_select')
        if category == '_NEW_':
            category = request.form.get('category_new', '').strip() or 'Potraviny'
            
        group_name = request.form.get('group_select')
        if group_name == '_NEW_':
            group_name = request.form.get('group_new', '').strip()

        old_barcode = (item.barcode or '').strip()
        old_name = item.name

        item.barcode = (request.form.get('barcode') or '').strip()
        item.name = request.form.get('name')
        item.category = category
        item.group_name = group_name or ''
        item.count = request.form.get('count', type=int)
        ps_str = request.form.get('package_size')
        item.package_size = float(ps_str) if ps_str else None
        item.unit = request.form.get('unit')
        exp_str = request.form.get('expiration')
        item.expiration = datetime.strptime(exp_str, '%Y-%m').date() if exp_str else None
        item.location = location

        # Synchronizace naučené databáze EAN:
        # 1) Pokud se kód změnil, smažeme starý záznam (jinak by zůstal zastaralý název).
        if old_barcode and old_barcode != item.barcode:
            stale = BarcodeCache.query.filter_by(barcode=old_barcode).first()
            if stale:
                db.session.delete(stale)
            db.session.flush()

        # 2) Volitelně přejmenujeme všechny ostatní položky se stejným EAN.
        renamed_others = 0
        if (request.form.get('rename_same_ean') == '1' and item.barcode
                and old_name != item.name):
            siblings = Item.query.filter(Item.barcode == item.barcode, Item.id != item.id).all()
            for sib in siblings:
                sib.name = item.name
                renamed_others += 1
            # 3) Uložíme nový název do paměti kódů (a přepíšeme starý).
            cached = BarcodeCache.query.filter_by(barcode=item.barcode).first()
            if cached:
                cached.name = item.name
                cached.category = item.category
                cached.group_name = item.group_name
                cached.package_size = item.package_size
                cached.unit = item.unit
                db.session.flush()

        db.session.commit()
        remember_barcode(item.barcode, item.name, item.category,
                         item.group_name, item.package_size, item.unit)
        if renamed_others:
            return redirect(url_for('index', msg=f'Uloženo. Přejmenováno {renamed_others} dalších položek se stejným EAN.',
                                    msg_type='success'))
        return redirect(url_for('index'))
        
    locations = [l[0] for l in db.session.query(Item.location).distinct().all() if l[0]]
    categories = [c[0] for c in db.session.query(Item.category).distinct().all() if c[0]]
    groups = [g[0] for g in db.session.query(Item.group_name).distinct().all() if g[0]]
    if not categories: categories = ['Potraviny', 'Drogerie', 'Kosmetika']
    return render_template('edit.html', item=item, locations=locations, categories=categories, groups=groups)

@app.route('/delete/<int:id>', methods=['POST'])
def delete(id):
    item = Item.query.get_or_404(id)
    db.session.delete(item)
    db.session.commit()
    return redirect(request.referrer or url_for('index'))

@app.route('/delete_location', methods=['POST'])
def delete_location():
    loc = request.form.get('location')
    if loc:
        create_backup(reason='smazani-skladu')
        Item.query.filter_by(location=loc).delete()
        db.session.commit()
    return redirect(url_for('index'))

@app.route('/update_count/<int:id>/<action>', methods=['POST'])
def update_count(id, action):
    item = Item.query.get_or_404(id)
    deleted = False
    if action == 'increase':
        item.count += 1
    elif action == 'decrease':
        item.count -= 1
        if item.count <= 0:
            db.session.delete(item)
            deleted = True
    db.session.commit()
    return jsonify({'success': True, 'count': 0 if deleted else item.count, 'deleted': deleted})
    
def _detect_barcode_type(barcode):
    digits = barcode.replace(' ', '')
    if not digits.isdigit():
        return 'EAN' if any(c.isdigit() for c in digits) else 'neznámý'
    return {8: 'EAN-8', 12: 'UPC-A', 13: 'EAN-13', 14: 'GTIN-14'}.get(len(digits), 'neznámý')

def _in_stock_payload(barcode):
    """Vrátí existující položky ve skladu se stejným EAN (pro upozornění při skenu)."""
    if not barcode:
        return []
    matches = Item.query.filter(Item.barcode == barcode).order_by(Item.expiration.asc()).all()
    return [{
        'id': i.id, 'name': i.name, 'location': i.location, 'count': i.count,
        'unit': i.unit, 'package_size': i.package_size,
        'expiration': i.expiration.strftime('%m/%Y') if i.expiration else None
    } for i in matches]

def _clean_out(barcode):
    return re.sub(r'[^0-9A-Za-z]', '', barcode or '')

@app.route('/api/lookup/<barcode>')
def lookup(barcode):
    barcode = _clean_out(barcode)
    if not barcode:
        return jsonify({'found': False, 'source': 'none', 'reason': 'empty',
                        'message': 'Nebyl zadán platný čárový kód.'}), 400
    if len(barcode) < 6:
        return jsonify({'found': False, 'source': 'none', 'reason': 'short',
                        'message': f'Kód „{barcode}" je příliš krátký (méně než 6 číslic). Zkontrolujte ho prosím.'}), 400

    # 1) Nejdřív lokální paměť ručně zadaných produktů (funguje i bez internetu).
    cached = BarcodeCache.query.filter_by(barcode=barcode).first()
    if cached:
        return jsonify({
            'found': True, 'source': 'local', 'offline': True,
            'name': cached.name, 'category': cached.category, 'group': cached.group_name or '',
            'package_size': cached.package_size, 'unit': cached.unit,
            'raw_quantity': f"{cached.package_size:g} {cached.unit}" if cached.package_size else '',
            'in_stock': _in_stock_payload(barcode)
        })

    # 2) Online databáze. Rozlišujeme "internet nejde" od "produkt neexistuje".
    endpoints = [
        ("cz.openfoodfacts.org", "Potraviny"),
        ("world.openfoodfacts.org", "Potraviny"),
        ("world.openbeautyfacts.org", "Kosmetika"),
        ("world.openproductsfacts.org", "Drogerie"),
    ]
    headers = {'User-Agent': 'MujSkladApp/1.0 - domaci_pouziti'}
    network_error = None
    responded_at_least_once = False

    for domain, default_category in endpoints:
        try:
            resp = requests.get(f"https://{domain}/api/v2/product/{barcode}.json?fields=product_name,product_name_cs,product_name_en,generic_name,generic_name_cs,brand_owner,categories,quantity,lang",
                                headers=headers, timeout=6)
        except requests.exceptions.Timeout:
            network_error = network_error or 'timeout'
            continue
        except requests.exceptions.ConnectionError:
            network_error = network_error or 'connection'
            continue
        except requests.exceptions.RequestException:
            network_error = network_error or 'network'
            continue

        responded_at_least_once = True
        if resp.status_code == 429:  # rate limit
            network_error = 'rate_limit'
            continue
        if resp.status_code >= 500:
            network_error = network_error or 'server'
            continue
        if not resp.ok:
            continue
        try:
            data = resp.json()
        except ValueError:
            network_error = network_error or 'bad_json'
            continue
        if data.get('status') != 1:
            continue

        product = data.get('product') or {}
        name = (product.get('product_name') or product.get('product_name_cs') or product.get('product_name_en')
                or product.get('generic_name') or product.get('generic_name_cs') or product.get('brand_owner') or '')
        if not name.strip():
            continue
        cats_str = product.get('categories', '')
        cats_list = [c.strip() for c in cats_str.split(',')] if cats_str else []
        category = cats_list[0] if cats_list else default_category
        group = cats_list[-1] if len(cats_list) > 1 else ''
        return jsonify({
            'found': True, 'source': 'openfoodfacts', 'offline': False,
            'name': name, 'raw_quantity': product.get('quantity', ''),
            'category': category, 'group': group,
            'in_stock': _in_stock_payload(barcode)
        })

    # 3) Nic nenalezeno - srozumitelná hláška podle příčiny.
    btype = _detect_barcode_type(barcode)
    if network_error in ('timeout', 'connection') or not responded_at_least_once:
        reason = 'offline'
        message = (f'Databázi se nepodařilo kontaktovat (možná nejste připojeni k internetu). '
                   f'Nejprve zkuste produkt uložit – kód {barcode} si ho zapamatuje a příště jej doplní i offline.')
    elif network_error == 'rate_limit':
        reason = 'rate_limit'
        message = ('Databáze Open Food Facts nás dočasně limituje (příliš mnoho dotazů). '
                   'Zkuste to prosím za minutu, nebo produkt zadejte ručně.')
    elif network_error in ('server', 'bad_json'):
        reason = 'unavailable'
        message = ('Databáze je dočasně nedostupná nebo vrátila neplatná data. '
                   'Zkuste to prosím později, nebo produkt zadejte ručně.')
    else:
        reason = 'not_found'
        message = (f'Produkt s kódem {barcode} ({btype}) nebyl v žádné databázi nalezen. '
                   'Může jít o českou privátní značku, která v Open Food Facts chybí. '
                   'Vyplňte název ručně – aplikace si ho pro tento kód zapamatuje.')
    return jsonify({'found': False, 'source': 'none', 'reason': reason, 'barcode_type': btype,
                    'message': message, 'raw_quantity': '',
                    'in_stock': _in_stock_payload(barcode)})

@app.route('/api/add_pieces/<int:id>', methods=['POST'])
def add_pieces(id):
    """Přičte kusy k existující položce (typicky po naskenování známého kódu)."""
    item = Item.query.get_or_404(id)
    data = request.get_json(silent=True) or request.form
    try:
        amount = int(data.get('amount') or 0)
    except (TypeError, ValueError):
        amount = 0
    if amount <= 0 or amount > 999:
        return jsonify({'success': False, 'message': 'Zadejte počet kusů (1–999).'}), 400
    exp_str = (data.get('expiration') or '').strip()
    if exp_str:
        try:
            item.expiration = datetime.strptime(exp_str, '%Y-%m').date()
        except ValueError:
            return jsonify({'success': False, 'message': 'Neplatné datum expirace (očekávám RRRR-MM).'}), 400
    item.count += amount
    db.session.commit()
    remember_barcode(item.barcode, item.name, item.category, item.group_name,
                     item.package_size, item.unit)
    return jsonify({'success': True, 'id': item.id, 'count': item.count,
                    'expiration': item.expiration.strftime('%m/%Y') if item.expiration else None})

@app.route('/api/remember', methods=['POST'])
def remember():
    """Uloží ručně zadaný produkt do lokální paměti (naučení kódu)."""
    data = request.get_json(silent=True) or request.form
    barcode = (data.get('barcode') or '').strip()
    name = (data.get('name') or '').strip()
    if not barcode or not name:
        return jsonify({'success': False, 'message': 'Chybí kód nebo název produktu.'}), 400
    ps = data.get('package_size')
    try:
        ps = float(ps) if ps not in (None, '') else None
    except (TypeError, ValueError):
        ps = None
    remember_barcode(barcode, name, data.get('category') or 'Potraviny',
                     data.get('group') or '', ps, data.get('unit') or 'ks')
    return jsonify({'success': True})

@app.route('/grouping')
def grouping():
    """Náhled automatického seskupení (nic se neuloží)."""
    items = Item.query.order_by(Item.name.asc()).all()
    learned_ids = {r.item_id for r in GroupRule.query.all()}
    proposals = guess_groups(items)
    groups = {}
    for p in proposals:
        if p['id'] in learned_ids:
            p['learned'] = True
        key = p['proposed_group'] or '(bez změny)'
        groups.setdefault(key, []).append(p)
    ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0].lower()))
    return render_template('grouping.html', ordered=ordered, proposals=proposals,
                           change_count=sum(1 for p in proposals if p['changes'] and not p.get('learned')),
                           learned_count=sum(1 for p in proposals if p.get('learned')),
                           rule_count=GroupRule.query.count())

@app.route('/grouping/apply', methods=['POST'])
def grouping_apply():
    """Aplikuje jen zaškrtnuté (potvrzené) položky; nastaví do DB.learned_group,
    aby je příští automatický návrh znovu neukazoval."""
    ids = request.form.getlist('apply_ids')
    if not ids:
        return redirect(url_for('grouping', msg='Nebyla vybrána žádná položka.', msg_type='warning'))
    try:
        id_set = {int(x) for x in ids}
    except ValueError:
        id_set = set()
    items = Item.query.filter(Item.id.in_(id_set)).all()
    by_id = {p['id']: p for p in guess_groups(items)}
    applied = 0
    for item in items:
        p = by_id.get(item.id)
        if not p:
            continue
        if p['proposed_group']:
            item.group_name = p['proposed_group']
            item.group_auto = 1
            item.group_learned = p['proposed_group']
        if p['proposed_category']:
            item.category = p['proposed_category']
            item.auto_category = 1
        applied += 1
    db.session.commit()
    create_backup(reason='seskupeni')
    return redirect(url_for('grouping', msg=f'Uloženo: {applied} položek.', msg_type='success'))

@app.route('/grouping/manual', methods=['POST'])
def grouping_manual():
    """Ruční seskupení vybraných položek do libovolné skupiny."""
    ids = request.form.getlist('manual_ids')
    group = request.form.get('manual_group', '').strip()
    if not ids or not group:
        return redirect(url_for('grouping', msg='Vyberte položky a zadejte název skupiny.', msg_type='warning'))
    try:
        id_set = {int(x) for x in ids}
    except ValueError:
        id_set = set()
    items = Item.query.filter(Item.id.in_(id_set)).all()
    for item in items:
        item.group_name = group
        item.group_auto = 1
        item.group_learned = group
    db.session.commit()

    # Naučit se páry (slovo z názvu -> skupina), aby se nové položky řadily samy.
    learned = 0
    for item in items:
        if _learn_rule(item.name, group):
            learned += 1
    return redirect(url_for('grouping', msg=f'Ručně seskupeno {len(items)} položek do „{group}". Učeno {learned} nových pravidel.', msg_type='success'))

@app.route('/grouping/reset', methods=['POST'])
def grouping_reset():
    """Zruší naučená ruční pravidla (auto-odvozené hodnoty nechá být)."""
    GroupRule.query.delete()
    db.session.commit()
    return redirect(url_for('grouping', msg='Naučená pravidla byla smazána.', msg_type='info'))

@app.route('/api/find_in_stock/<barcode>')
def find_in_stock(barcode):
    """Vyhledání naskenovaného kódu v aktuálním skladu (pro 'hledat skenem')."""
    barcode = _clean_out(barcode)
    if not barcode:
        return jsonify({'found': False, 'message': 'Neplatný čárový kód.'}), 400
    matches = Item.query.filter(Item.barcode == barcode).order_by(Item.expiration.asc()).all()
    if not matches:
        return jsonify({'found': False, 'barcode': barcode,
                        'message': f'Produkt s kódem {barcode} ve skladu nemáte.'})
    result = [{
        'id': i.id, 'name': i.name, 'location': i.location, 'category': i.category,
        'group': i.group_name, 'count': i.count, 'unit': i.unit,
        'package_size': i.package_size,
        'expiration': i.expiration.strftime('%m/%Y') if i.expiration else None
    } for i in matches]
    return jsonify({'found': True, 'barcode': barcode, 'items': result})

@app.route('/import', methods=['POST'])
def import_csv():
    """Import položek ze souboru CSV (stejný formát, jaký generuje export)."""
    file = request.files.get('csv_file')
    if not file or not file.filename:
        return redirect(url_for('index', msg='Nebyl vybrán žádný soubor.', msg_type='danger'))

    raw = file.read()
    text = None
    # Rozpoznání kódování a BOM (Excel exportuje UTF-8 s BOM nebo Windows-1250).
    for enc in ('utf-8-sig', 'utf-8', 'cp1250', 'latin-1'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return redirect(url_for('index', msg='Soubor se nepodařilo přečíst (neznámé kódování).', msg_type='danger'))

    # Rozpoznání oddělovače (středník nebo čárka).
    sample = text.splitlines()[0] if text.splitlines() else ''
    delimiter = ';' if sample.count(';') >= sample.count(',') else ','

    reader = csv.DictReader(StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        return redirect(url_for('index', msg='Soubor je prázdný nebo nemá hlavičku.', msg_type='danger'))

    # Mapování sloupců tolerantní k diakritice a velikosti písmen.
    def norm(s):
        s = (s or '').strip().lower()
        s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()
        return s.replace(' ', '')

    field_map = {}
    for f in reader.fieldnames:
        n = norm(f)
        if n in ('produkt', 'nazev', 'nazevproduktu', 'name'): field_map['name'] = f
        elif n in ('kategorie', 'category'): field_map['category'] = f
        elif n in ('skupina', 'group', 'groupname'): field_map['group'] = f
        elif n in ('ean', 'barcode', 'carovykod', 'kod'): field_map['barcode'] = f
        elif n in ('mnozstvi', 'pocet', 'count', 'ks'): field_map['count'] = f
        elif n in ('velikost', 'packagesize', 'baleni'): field_map['size'] = f
        elif n in ('jednotka', 'unit'): field_map['unit'] = f
        elif n in ('sklad', 'location', 'umisteni'): field_map['location'] = f
        elif n in ('expirace', 'expiration', 'trvanlivost'): field_map['expiration'] = f

    if 'name' not in field_map or 'location' not in field_map:
        return redirect(url_for('index', msg='CSV musí obsahovat sloupce "Produkt" a "Sklad".', msg_type='danger'))

    added, skipped, errors = 0, 0, []
    valid_units = {'ks', 'g', 'kg', 'ml', 'l'}

    def get(row, key, default=''):
        col = field_map.get(key)
        value = row.get(col) if col else None
        return value.strip() if isinstance(value, str) else (value if value is not None else default)

    for line_no, row in enumerate(reader, start=2):
        if not row or not any(v for v in row.values() if v):
            continue
        name = get(row, 'name')
        location = get(row, 'location')
        if not name or not location:
            skipped += 1
            continue

        count = 1
        try:
            c = get(row, 'count', '')
            if c not in ('', None): count = max(1, int(float(str(c).replace(',', '.'))))
        except (TypeError, ValueError):
            pass

        size = None
        try:
            s = get(row, 'size', '')
            if s not in ('', None): size = float(str(s).replace(',', '.'))
        except (TypeError, ValueError):
            pass

        unit = (get(row, 'unit', 'ks') or 'ks').lower()
        if unit not in valid_units: unit = 'ks'

        expiration = None
        exp_raw = get(row, 'expiration', '')
        if exp_raw:
            for fmt in ('%m/%Y', '%Y-%m', '%m-%Y', '%d/%m/%Y', '%Y-%m-%d'):
                try:
                    expiration = datetime.strptime(exp_raw, fmt).date()
                    break
                except ValueError:
                    continue
            if expiration is None:
                errors.append(f'řádek {line_no}: nerozpoznané datum „{exp_raw}"')

        barcode = get(row, 'barcode', '') or None
        category = get(row, 'category', '') or 'Potraviny'
        group = get(row, 'group', '') or ''

        db.session.add(Item(
            barcode=barcode, name=name, category=category, group_name=group,
            count=count, package_size=size, unit=unit,
            expiration=expiration, location=location
        ))
        remember_barcode(barcode, name, category, group, size, unit)
        added += 1

    db.session.commit()
    create_backup(reason='import')
    msg = f'Import dokončen: přidáno {added} položek'
    if skipped:
        msg += f', přeskočeno {skipped} neúplných řádků'
    if errors:
        msg += '. Pozor: ' + '; '.join(errors[:3])
    msg_type = 'warning' if (skipped or errors) else 'success'
    return redirect(url_for('index', msg=msg, msg_type=msg_type))

@app.route('/manifest.json')
def manifest():
    resp = send_from_directory(app.static_folder, 'manifest.json')
    resp.headers['Content-Type'] = 'application/manifest+json'
    return resp

@app.route('/sw.js')
def service_worker():
    resp = send_from_directory(app.static_folder, 'sw.js')
    resp.headers['Content-Type'] = 'application/javascript'
    # Service worker musí být vždy čerstvý a v rozsahu celé aplikace.
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp

@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    # Neplatný/chybějící CSRF token - typicky vypršelá session nebo cizí stránka.
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': False, 'error': 'Neplatný CSRF token. Obnovte stránku.'}), 400
    return render_template('error.html', message='Bezpečnostní token vypršel nebo je neplatný. Obnovte prosím stránku a zkuste to znovu.'), 400

@app.context_processor
def inject_csrf_token():
    # Zpřístupní csrf_token() ve všech šablonách (base.html, index.html, ...).
    from flask_wtf.csrf import generate_csrf
    return dict(csrf_token=generate_csrf)

def _backup_dir():
    """Adresář pro zálohy (projektová složka backups/)."""
    base = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(base, 'backups')
    os.makedirs(path, exist_ok=True)
    return path

def create_backup(reason='auto'):
    """Vytvoří zálohu SQLite databáze. Název: sklad-YYYYMMDD-HHMMSS-<reason>.db
    (consolidovaný soubor, ne WAAL/JOURNAL soubory - bezpečné i za běhu)."""
    stamp = local_now().strftime('%Y%m%d-%H%M%S')
    target = os.path.join(_backup_dir(), f'sklad-{stamp}-{reason}.db')
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    _prune_backups(keep=BACKUP_KEEP_COUNT, days=BACKUP_KEEP_DAYS)
    return target

def _prune_backups(keep=None, days=None):
    """Drží jen posledních `keep` záloh (BACKUP_KEEP_COUNT) a smaže zálohy
    starší než `days` dní (BACKUP_KEEP_DAYS; 0 = bez omezení stáří).
    Vždy se ale nechá alespoň jedna (nejnovější) záloha."""
    keep = BACKUP_KEEP_COUNT if keep is None else keep
    days = BACKUP_KEEP_DAYS if days is None else days
    files = sorted(glob.glob(os.path.join(_backup_dir(), 'sklad-*.db')))
    if not files:
        return
    to_delete = set()
    # 1) limit počtu
    if keep > 0 and len(files) > keep:
        to_delete.update(files[:-keep])
    # 2) limit stáří
    if days > 0:
        cutoff = local_now().timestamp() - days * 86400
        for f in files:
            try:
                if os.path.getmtime(f) < cutoff:
                    to_delete.add(f)
            except OSError:
                pass
    # poslední zálohu nikdy nesmazat
    to_delete.discard(files[-1])
    for old in sorted(to_delete):
        try:
            os.remove(old)
        except OSError:
            pass

@app.route('/backup')
def backup_now():
    """Ruční vytvoření zálohy databáze (jméno obsahuje datum YYYYMMDD)."""
    try:
        path = create_backup(reason='manual')
        name = os.path.basename(path)
        return redirect(url_for('index', msg=f'Záloha vytvořena: {name}', msg_type='success'))
    except Exception as e:
        return redirect(url_for('index', msg=f'Zálohu se nepodařilo vytvořit: {e}', msg_type='danger'))

@app.context_processor
def inject_stats():
    """Celkový počet položek (produktů), kusů a počet záloh pro zobrazení v UI."""
    try:
        total_items = Item.query.count()
        total_units = db.session.query(db.func.coalesce(db.func.sum(Item.count), 0)).scalar() or 0
        backups = sorted(glob.glob(os.path.join(_backup_dir(), 'sklad-*.db')), reverse=True)
        last_backup = os.path.basename(backups[0]) if backups else ''
        backup_count = len(backups)
    except Exception:
        total_items = total_units = backup_count = 0
        last_backup = ''
    return dict(total_items=total_items, total_units=total_units,
                backup_count=backup_count, last_backup=last_backup,
                today_stamp=local_now().strftime('%Y%m%d'))

@app.route('/export')
def export_csv():
    items = Item.query.order_by(Item.location.asc(), Item.category.asc(), Item.name.asc()).all()
    si = StringIO()
    cw = csv.writer(si, delimiter=';')
    cw.writerow(['Produkt', 'Kategorie', 'Skupina', 'EAN', 'Mnozstvi', 'Velikost', 'Jednotka', 'Sklad', 'Expirace'])
    
    for item in items:
        exp = item.expiration.strftime('%m/%Y') if item.expiration else ''
        cw.writerow([item.name, item.category, item.group_name, item.barcode, item.count, item.package_size, item.unit, item.location, exp])
        
    output = '\ufeff' + si.getvalue()
    return Response(output, mimetype="text/csv", headers={"Content-Disposition": "attachment;filename=sklad_export.csv"})

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 80))
    app.run(host='0.0.0.0', port=port)
