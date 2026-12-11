FROM python:3.12-slim-bookworm
RUN apt-get update \
    && apt-get install --no-install-recommends -y ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir /data \
    && chown 10001:10001 /data
WORKDIR /app
COPY server.py style.css ./
RUN chmod 0755 /app && chmod 0644 /app/server.py /app/style.css
USER 10001:10001
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
EXPOSE 9192
CMD ["python", "server.py"]
