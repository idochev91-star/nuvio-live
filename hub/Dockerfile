FROM python:3.12-alpine
RUN pip install --no-cache-dir "aiohttp>=3.9,<4" "async-timeout>=4"
WORKDIR /app
COPY elemental ./elemental
COPY homeassistant ./homeassistant
COPY hub.py .
ENV DATA_DIR=/data PYTHONUNBUFFERED=1
EXPOSE 7020
CMD ["python", "-u", "hub.py"]
