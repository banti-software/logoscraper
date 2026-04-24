FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY logo_scraper.py .

ENV LOGO_SCRAPER_OUTPUT_DIR=/tmp/logos

CMD ["python", "logo_scraper.py", "--drive-folder", "SportsLogos.net"]
