# The Vault runs on the standard library alone — no pip install, no lockfile,
# nothing to drift. A slim base and a copy is the whole build.
FROM python:3.12-slim

WORKDIR /app
COPY server.py paper.py fees.py feed.py candles.py watch.py ui.html app.js ./

# Where the account book lives. Mount a disk here to survive restarts; without
# one the container still runs, it just starts fresh after a redeploy.
ENV DATA_DIR=/data
RUN mkdir -p /data

ENV PYTHONUNBUFFERED=1
EXPOSE 8787
CMD ["python3", "server.py"]
