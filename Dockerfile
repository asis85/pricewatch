FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DB_PATH=/data/price-watch.sqlite3
WORKDIR /app
RUN pip install --no-cache-dir 'waitress==3.0.2' \
    && groupadd --gid 10001 pricewatch \
    && useradd --uid 10001 --gid 10001 --no-create-home pricewatch \
    && install -d -o 10001 -g 10001 /data
COPY app.py tracking.py style.css ./
USER 10001:10001
EXPOSE 8080
CMD ["waitress-serve", "--host=0.0.0.0", "--port=8080", "--max-request-body-size=16384", "--call", "app:make_dashboard"]
