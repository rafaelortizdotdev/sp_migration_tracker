FROM python:3.12-slim

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application
COPY backend ./backend
COPY data ./data
COPY import_data.py .

# Expose port
EXPOSE 8000

# Load the sample dataset (idempotent), then serve
CMD ["sh", "-c", "python import_data.py && uvicorn backend.main:app --host 0.0.0.0 --port 8000"]
