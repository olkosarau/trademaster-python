FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --system --no-create-home app
COPY app app
COPY migrations migrations
COPY tests tests
COPY alembic.ini .
USER app
CMD ["uvicorn","app.api:app","--host","0.0.0.0","--port","8000"]
