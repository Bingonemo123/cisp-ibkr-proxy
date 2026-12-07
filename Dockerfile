FROM python:3.12-slim

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin proxy
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt
COPY cisp_ibkr_proxy ./cisp_ibkr_proxy

USER proxy
ENV PYTHONUNBUFFERED=1
EXPOSE 8443
ENTRYPOINT ["python", "-m", "cisp_ibkr_proxy"]
CMD ["run"]
