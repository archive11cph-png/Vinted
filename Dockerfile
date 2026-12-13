FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && (pip install --no-cache-dir curl_cffi || true)
COPY app.py dashboard.html ./
CMD ["python", "app.py"]
