FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/app/data
WORKDIR /opt/secret-santa
COPY secret_santa.py .

CMD ["python", "/opt/secret-santa/secret_santa.py"]
