FROM python:3.11-slim

WORKDIR /app

# Zkopírování seznamu závislostí a jejich instalace
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Zkopírování samotného kódu, šablon vzhledu a statických souborů (PWA)
COPY app.py .
COPY templates/ templates/
COPY static/ static/

# Vytvoření složky pro databázi (která se pak přes docker-compose připojí ven)
RUN mkdir data backups

# Otevření komunikačního portu
EXPOSE 80

# Produkční server gunicorn (místo Flask vývojového serveru).
# PORT lze přepsat proměnnou prostředí, výchozí je 80.
ENV PORT=80
CMD ["sh", "-c", "exec gunicorn --bind 0.0.0.0:${PORT:-80} --workers 2 --threads 4 --timeout 60 --access-logfile - --error-logfile - 'app:app'"]
