FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir confluent-kafka==2.13.2

COPY init.py .

CMD ["python", "-u", "init.py"]
