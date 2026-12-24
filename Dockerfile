FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
RUN useradd -r -u 1000 farmhand && mkdir /data && chown farmhand /data
USER farmhand
ENV FARMHAND_DATA=/data
VOLUME /data
EXPOSE 8095
HEALTHCHECK CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8095/healthz', timeout=4)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8095"]
