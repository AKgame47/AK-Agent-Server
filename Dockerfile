FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt ak_agent_server.py ./
RUN pip install --no-cache-dir -r requirements.txt

ENV AK_AGENT_WORKDIR=/data \
    AK_AGENT_HOST=0.0.0.0 \
    AK_AGENT_PORT=8080

VOLUME ["/data"]
EXPOSE 8080

CMD ["python", "ak_agent_server.py"]
