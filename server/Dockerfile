FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
# Listening address and ports are set on the Settings page; see app/run.py.
CMD ["python", "-m", "app.run"]
