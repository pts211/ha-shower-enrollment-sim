FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir "aiohttp>=3.9,<4" "cryptography>=42" "paho-mqtt>=2,<3"
# The setup exchange shared with the phone app. No emulator and no firmware.
COPY emulator/__init__.py emulator/phone.py ./emulator/
COPY main.py service.py entities.py setup_flow.py updates.py keystore.py patching.py setup.html ./
# This project's firmware patches. A patch holds none of Moen's image.
COPY patches/ ./patches/
CMD ["python", "main.py"]
