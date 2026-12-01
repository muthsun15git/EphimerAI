# Stage 1: build the static Next.js export.
FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json* ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi
COPY . .
RUN npm run build

# Stage 2: Caddy serves /srv, terminates TLS and proxies /api + /ws to the backend.
# The Caddyfile is mounted from deploy/Caddyfile by docker-compose.
FROM caddy:2-alpine
COPY --from=build /app/out /srv
EXPOSE 80 443 8080
