# Sklad potravin

Webová aplikace pro správu domácích zásob — špajz, lednice, mrazák, krabice.
Řekne vám **co máte, kde to je, kolik toho je a dokdy to vydrží**.

Je navržená primárně pro **mobilní telefon**: funguje jako PWA (lze nainstalovat na
plochu), umí číst čárové kódy kamerou a data si pamatuje i bez internetu.

---

## Co aplikace umí

### Evidence zásob
* **Ruční přidání** produktu s názvem, kategorií, skupinou, množstvím, velikostí
  balení, jednotkou, expirací a skladem.
* **Kategorie a skupiny** pro třídění (Potraviny/Drogerie → Těstoviny, Cukr a sladidla…).
  Skupiny lze přidávat i za běhu přímo ve formuláři.
* **Více skladů** (lednice, mrazák, špajz, krabice…) s možností smazat celý sklad
  včetně obsahu.
* **Rychlé změny množství** tlačítky − / + přímo v přehledu, bez načítání stránky.
  Při snížení na nulu se položka smaže.

### Přehled a hledání
* **Souhrnný panel**: počet položek, kusů celkem, počet skladů a datum poslední zálohy.
* **Živé vyhledávání** (bez načítání stránky) v názvu, EAN i skupině — ignoruje
  diakritiku.
* **Filtrování podle skladu a kategorie**, **řazení** kliknutím na hlavičku sloupce.
* **Hledání skenem**: tlačítko skeneru u vyhledávání naskenuje kód a najde ho
  **přímo ve vašem skladu** — zvýrazní odpovídající řádky a ukáže sklad, kusy
  a expiraci. Pokud produkt nemáte, nabídne jeho přidání.
* **Hlídání trvanlivosti**: položky s expirací do `EXPIRY_WARN_MONTHS` měsíců
  (výchozí 1) jsou žlutě, prošlé červeně. „Dnes" se počítá v zóně `APP_TIMEZONE`.

### Práce s čárovými kódy
* **Skenování kamerou** (knihovna `html5-qrcode`), optimalizované pro mobil.
* **Automatické doplňování názvu** z otevřených databází (viz níže).
* **Učení vlastních kódů**: co jednou vyplníte ručně (typicky české privátní
  značky), aplikace si zapamatuje podle EAN a příště doplní okamžitě — i offline.
* **Ochrana proti duplicitám**: když naskenujete kód, který už ve skladu máte,
  aplikace to ukáže (sklad, kusy, expirace) a nabídne
  **přičíst kusy k existující položce** nebo **otevřít existující položku**.
* **Změna názvu se propíše**: při editaci lze jedním zaškrtávátkem přejmenovat
  i všechny ostatní položky se stejným EAN a uložit nový název pro budoucí skenování.

### Automatické seskupení
* Stránka **Seskupit** navrhne skupiny podle názvů produktů — rozumí češtině
  i cizojazyčným názvům (*Tarhonya*, *Gulaschsuppe*, *Sedita polomacene*).
* Rozpozná i **nepotraviny** (`Jar`, `Ariel`, `Toaletní papír`, `Sůl do myčky` →
  Drogerie) dřív, než je zařadí mezi potraviny.
* Odvodí **zemi původu z EAN** (859 = Česko, 400 = Německo, 80 = Itálie…).
* **Nic se neukládá samo** — nejdřív se zobrazí náhled, vy zaškrtáte, co chcete,
  a potvrdíte.
* **Ruční seskupení**: kliknete na názvy produktů, napíšete vlastní skupinu —
  aplikace se naučí vzor a příště je zařadí sama.

### Data, zálohy, instalace
* **Export do CSV** (středník, UTF-8 s BOM — otevírá se správně v Excelu).
* **Import z CSV** (středník i čárka, UTF-8 i Windows-1250, expirace `MM/RRRR`,
  `RRRR-MM` i `DD/MM/RRRR`). Importované kódy si aplikace zároveň naučí.
* **Zálohy databáze** jedním tlačítkem, s názvem ve formátu
  `sklad-RRRRMMDD-HHMMSS-důvod.db` (čas v zóně `APP_TIMEZONE`), do složky `backups/`.
  Automaticky se zálohuje před importem, seskupením a smazáním celého skladu.
  Kolik záloh a jak dlouho se drží, řídí proměnné `BACKUP_KEEP_COUNT`
  a `BACKUP_KEEP_DAYS` (viz Konfigurace); nejnovější záloha se nikdy nesmaže.
* **Instalace na plochu** (PWA): tlačítko „Nainstalovat aplikaci“ se zobrazí,
  když to prohlížeč nabízí. Aplikace má vlastní ikony, manifest a service worker.
* **Offline režim**: service worker kešuje stránky a assety, po prvním načtení
  se aplikace otevře i bez připojení.

---

## Vyhledávání čárových kódů

`GET /api/lookup/<barcode>` prochází v tomto pořadí:

1. **Lokální paměť aplikace** (tabulka `barcode_cache`) — funguje i offline.
2. **Open Food Facts** (`cz.openfoodfacts.org`, pak `world.openfoodfacts.org`) — potraviny.
3. **Open Beauty Facts** — kosmetika.
4. **Open Products Facts** — drogerie a ostatní zboží.

Když produkt nenajde, vrátí srozumitelnou zprávu s rozlišením příčiny:

| `reason` | Význam |
|---|---|
| `not_found` | Kód je platný, ale produkt v databázích není (časté u českých privátních značek) |
| `offline` | Databázi se nepodařilo kontaktovat (výpadek internetu, timeout) |
| `rate_limit` | Open Food Facts dočasně omezuje počet dotazů |
| `unavailable` | Databáze vrátila chybu serveru nebo neplatná data |
| `short` / `empty` | Neplatný nebo příliš krátký kód |

U nalezených produktů odpověď obsahuje i `in_stock` — seznam existujících položek
se stejným EAN (sklad, kusy, expirace), který pohání upozornění na duplicitu.

---

## API (přehled)

| Metoda | Cesta | Popis |
|---|---|---|
| `GET` | `/` | Přehled skladu, filtry, souhrn |
| `GET/POST` | `/add` | Přidání produktu (`?barcode=` předvyplní kód) |
| `GET/POST` | `/edit/<id>` | Úprava položky (včetně přejmenování všech se stejným EAN) |
| `POST` | `/delete/<id>` | Smazání položky |
| `POST` | `/delete_location` | Smazání celého skladu (zálohuje se) |
| `POST` | `/update_count/<id>/<increase\|decrease>` | Změna počtu (AJAX) |
| `GET` | `/api/lookup/<barcode>` | Dohledání produktu + informace o stavu |
| `GET` | `/api/find_in_stock/<barcode>` | Hledání naskenovaného kódu ve skladu |
| `POST` | `/api/add_pieces/<id>` | Přičtení kusů k existující položce |
| `POST` | `/api/remember` | Uložení kódu do lokální paměti |
| `GET` | `/grouping` | Náhled automatického seskupení |
| `POST` | `/grouping/apply` | Uložení vybraných návrhů |
| `POST` | `/grouping/manual` | Ruční seskupení + naučení vzoru |
| `POST` | `/grouping/reset` | Smazání naučených pravidel |
| `GET` | `/export` | Export do CSV |
| `POST` | `/import` | Import z CSV |
| `GET` | `/backup` | Ruční vytvoření zálohy databáze |
| `GET` | `/manifest.json`, `/sw.js` | PWA manifest a service worker |

Všechny `POST` požadavky vyžadují CSRF token.

---

## Zabezpečení (CSRF)

* Každý `POST` formulář obsahuje skryté pole `csrf_token` (`{{ csrf_token() }}`).
* AJAX volání posílají token v hlavičce `X-CSRFToken`; v `base.html` je připravená
  pomocná funkce `window.csrfFetch(url, options)`.
* Neplatný token vrátí chybovou stránku (`templates/error.html`), u AJAX JSON
  s chybou.
* **Důležité:** `app.secret_key` musí být stabilní i po restartu, jinak se CSRF
  tokeny stanou neplatnými. Nastavte proměnnou prostředí `SECRET_KEY`.

---

## Technologický stack

* **Backend:** Python 3.11, Flask, SQLAlchemy (SQLite), Flask-WTF (CSRF)
* **Produkční server:** gunicorn (2 workeři × 4 vlákna)
* **Frontend:** HTML5, Bootstrap 5, Vanilla JS, html5-qrcode
* **Nasazení:** Docker & Docker Compose

## Struktura projektu

```text
sklad-potravin/
├── docker-compose.yml         # Konfigurace pro Docker
├── Dockerfile                 # Předpis pro sestavení obrazu
├── requirements.txt           # Python závislosti
├── app.py                     # Veškerá logika backendu
├── data/
│   └── sklad.db               # Databáze (vytvoří se automaticky)
│                              #   item          – zboží
│                              #   barcode_cache – naučené kódy EAN
│                              #   group_rule    – naučená pravidla seskupování
├── backups/                   # Zálohy sklad-RRRRMMDD-HHMMSS-*.db
├── static/
│   ├── manifest.json          # PWA manifest
│   ├── sw.js                  # Service worker (offline cache)
│   ├── icon-192.png           # Ikona (mobil)
│   ├── icon-512.png           # Ikona (PWA)
│   └── icon-maskable-512.png  # Maskovatelná ikona pro Android
└── templates/
    ├── base.html              # Hlavička, navigace, CSRF, instalace PWA
    ├── index.html             # Přehled, souhrn, skenování, import
    ├── add.html               # Přidání produktu + skener + duplicity
    ├── edit.html              # Úprava položky
    ├── grouping.html          # Automatické a ruční seskupení
    └── error.html             # Chybová stránka (např. neplatný CSRF token)
```

---

## Instalace a spuštění (Docker)

Databáze i zálohy se ukládají do namapovaných složek `data/` a `backups/`,
takže o ně nepřijdete při restartu ani aktualizaci kontejneru.

### 1. Příprava
Nainstalujte **Docker** a **Docker Compose**, naklonujte repozitář a spusťte:

```bash
docker compose up -d --build
```

### 2. Konfigurace

`docker-compose.yml`:

```yaml
services:
  sklad:
    build: .
    container_name: muj_sklad
    ports:
      - "5000:80"           # hostitel:kontejner (uvnitř aplikace běží na portu 80)
    volumes:
      - ./data:/app/data
      - ./backups:/app/backups
    environment:
      - SECRET_KEY=${SECRET_KEY:-zmen-me-na-nahodny-retezec}
      - PORT=80
      - BACKUP_KEEP_COUNT=30        # maximální počet záloh
      - BACKUP_KEEP_DAYS=0          # 0 = bez omezení stáří; např. 90 = držet 90 dní
      - APP_TIMEZONE=Europe/Prague  # časová zóna pro expirace a názvy záloh
      - TZ=Europe/Prague            # časová zóna kontejneru (logy)
      - EXPIRY_WARN_MONTHS=1        # kolik měsíců předem svítí žlutě
    restart: unless-stopped
```

#### Přehled proměnných prostředí

| Proměnná | Výchozí | Význam |
|---|---|---|
| `SECRET_KEY` | ukázková hodnota | Klíč pro CSRF tokeny a session. **V produkci vždy nastavte** (`openssl rand -hex 32`). Musí být stabilní i po restartu. |
| `PORT` | `80` | Port, na kterém gunicorn poslouchá **uvnitř** kontejneru. |
| `APP_TIMEZONE` | `Europe/Prague` | Zóna pro výpočet „dnes" u expirací a pro názvy záložních souborů. Neplatná zóna se bezpečně nahradí UTC. |
| `TZ` | – | Zóna celého kontejneru (logy, systémové nástroje). |
| `EXPIRY_WARN_MONTHS` | `1` | Kolik měsíců předem je položka žlutě. `0` = jen prošlé červeně. `3` = žlutě už 3 měsíce předem. |
| `BACKUP_KEEP_COUNT` | `30` | Maximální počet držených záloh. `0` = bez omezení počtu. |
| `BACKUP_KEEP_DAYS` | `0` | Jak staré zálohy držet (dny). `0` = bez omezení stáří. Nejnovější záloha se nesmaže nikdy. |

Doporučené `.env`:

```env
SECRET_KEY=tvuj_nahodny_retezec   # openssl rand -hex 32
```

Příklad: chci žlutě už 3 měsíce předem a držet půl roku historie:

```yaml
    environment:
      - EXPIRY_WARN_MONTHS=3
      - BACKUP_KEEP_COUNT=100
      - BACKUP_KEEP_DAYS=180
```

### 3. Port 80 na hostiteli

Uvnitř kontejneru gunicorn poslouchá na portu **80** (`PORT`). Publikování na portu
80 **na hostiteli** ale vyžaduje, aby to Docker umožnil:

* **Běžný (rootful) Docker** — `"80:80"` funguje.
* **Rootless Docker** — porty < 1024 nejsou povolené; je nutné jednorázově:

  ```bash
  echo 'net.ipv4.ip_unprivileged_port_start=80' | sudo tee /etc/sysctl.d/99-rootless-ports.conf
  sudo sysctl --system
  ```

  a potom v compose nastavit `"80:80"`. Bez toho použijte mapování jako výše
  (např. `"5000:80"`).

> **Tip (PWA):** instalace na plochu telefonu vyžaduje **HTTPS** nebo `localhost`.
> Přes `http://IP-serveru` prohlížeč instalaci nenabídne — pro domácí síť použijte
> reverzní proxy s HTTPS (Caddy, nginx, Traefik).

---

## Používání

1. **Přidat produkt** — naskenujte kód nebo vyplňte název, množství a sklad.
2. **Přehled** — hledejte, filtrujte, měňte kusy tlačítky − / +.
3. **Seskupit** — nechte aplikaci navrhnout skupiny, potvrďte nebo upravte ručně.
4. **Záloha** — čas od času klikněte na „Záloha“ a soubor zkopírujte mimo server.
