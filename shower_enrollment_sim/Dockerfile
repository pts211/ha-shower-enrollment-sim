FROM python:3.12-slim
WORKDIR /sim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY emulator/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt "aiohttp>=3.9,<4" "cryptography>=42" "paho-mqtt>=2,<3"
COPY emulator/ ./emulator/
COPY run.py service.py entities.py setup_flow.py updates.py keystore.py setup.html ./
CMD ["python", "run.py"]
