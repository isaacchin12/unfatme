# Stage 1: build the React webapp
FROM node:20-slim AS webapp-builder
WORKDIR /build
COPY webapp/package*.json ./
RUN npm ci
COPY webapp/ ./
RUN npm run build

# Stage 2: Python runtime
FROM python:3.12-slim
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./
COPY privacy.html ./
COPY food_reference.db ./food_reference.db
COPY docker-entrypoint.sh .
RUN chmod +x docker-entrypoint.sh

# Copy the compiled webapp so FastAPI can serve it
COPY --from=webapp-builder /build/dist ./webapp/dist

# See README.md for persistent storage and Mini App setup.
ENTRYPOINT ["./docker-entrypoint.sh"]
