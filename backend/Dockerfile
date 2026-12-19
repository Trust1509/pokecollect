FROM python:3.12-slim

WORKDIR /app

# tesseract-ocr + deutsches Sprachpaket für die lokale Scan-Variante (OCR-Fallback)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev gcc \
    tesseract-ocr tesseract-ocr-deu \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
# #146: --require-hashes — jede Zeile der Sperrdatei hat eine Prüfsumme, ein
# fehlendes oder verändertes Paket bricht den Bau ab (statt still nachzuladen).
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

COPY app/ ./app/

RUN mkdir -p /app/images

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
