FROM python:3.11-slim

WORKDIR /app

# System dependencies needed for faiss-cpu and pypdf
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Directories the app writes to at runtime — created here so volumes
# mount cleanly even on a fresh container
RUN mkdir -p faiss_indexes uploads

EXPOSE 5000

CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "2", "--timeout", "120", "app:app"]