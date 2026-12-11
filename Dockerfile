FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg aria2 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
# الرفع عبر واجهة GitHub يضع index.html في الجذر أحياناً — وحّد المسار المتوقع للتطبيق
RUN if [ ! -f static/index.html ] && [ -f index.html ]; then mkdir -p static && cp index.html static/index.html; fi

EXPOSE 7860
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-7860}"]
