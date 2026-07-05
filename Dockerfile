FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY collect.py .

# Default mounts: user provides inventory/ commands/ and output/
VOLUME ["/app/inventory", "/app/commands", "/app/output"]

ENTRYPOINT ["python", "collect.py"]
CMD ["--help"]
