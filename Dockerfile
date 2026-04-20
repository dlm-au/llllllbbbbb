# Microsoft's Playwright image comes with Python 3, Playwright, and Chromium
# plus all the system libs Chromium needs. Saves ~200MB of apt + install steps.
FROM mcr.microsoft.com/playwright/python:v1.58.0-jammy

WORKDIR /app

# Only one pip dep — playwright itself. Everything else is stdlib.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py deep_scraper.py ./
COPY public/ ./public/

ENV HOST=0.0.0.0
ENV PORT=8000
EXPOSE 8000

CMD ["python3", "server.py"]
