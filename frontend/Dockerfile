# CodeLens AI — frontend image.
#
#   docker build -t codelens/web:local --build-arg VITE_API_URL=/api/v1 ./frontend
#
# Stage 1 (deps)    resolves node_modules from the lockfile only, so the dependency layer
#                   is cached independently of source changes.
# Stage 2 (build)   type-checks + bundles with Vite.
# Stage 3 (runtime) nginx serving the static bundle with an SPA history fallback.

# ======================================================================================
# Stage 1 — dependencies
# ======================================================================================
FROM node:22-alpine AS deps

WORKDIR /app

ENV npm_config_update_notifier=false \
    npm_config_fund=false \
    npm_config_audit=false

COPY package.json package-lock.json* ./

# `npm ci` is the reproducible path; the fallback exists only for a checkout that has not
# committed a lockfile yet.
RUN set -eux; \
    if [ -f package-lock.json ]; then \
        npm ci; \
    else \
        echo "WARNING: no package-lock.json, falling back to npm install"; \
        npm install; \
    fi

# ======================================================================================
# Stage 2 — build
# ======================================================================================
FROM node:22-alpine AS build

WORKDIR /app

ENV npm_config_update_notifier=false \
    npm_config_fund=false \
    npm_config_audit=false \
    NODE_ENV=production

COPY . .

# Drop anything the build context may have carried in (a host-built node_modules would
# contain the wrong platform binaries for esbuild/rollup) and use the deps stage instead.
RUN rm -rf node_modules dist
COPY --from=deps /app/node_modules ./node_modules

# Baked into the bundle at build time by Vite. Defaults to the same-origin path served by
# the nginx reverse proxy.
ARG VITE_API_URL=/api/v1
ENV VITE_API_URL=${VITE_API_URL}

RUN npm run build && test -f dist/index.html

# ======================================================================================
# Stage 3 — runtime
# ======================================================================================
FROM nginx:1.27-alpine AS runtime

LABEL org.opencontainers.image.title="codelens-web" \
      org.opencontainers.image.description="CodeLens AI dashboard (static SPA)"

# SPA server config, baked in (no bind mount required at run time).
RUN printf '%s\n' \
    'server {' \
    '    listen 80 default_server;' \
    '    server_name _;' \
    '' \
    '    root /usr/share/nginx/html;' \
    '    index index.html;' \
    '' \
    '    server_tokens off;' \
    '    client_max_body_size 25m;' \
    '' \
    '    gzip on;' \
    '    gzip_vary on;' \
    '    gzip_proxied any;' \
    '    gzip_comp_level 6;' \
    '    gzip_min_length 1024;' \
    '    gzip_types text/plain text/css text/xml text/javascript application/javascript application/json application/xml image/svg+xml font/woff font/woff2;' \
    '' \
    '    add_header X-Content-Type-Options "nosniff" always;' \
    '    add_header X-Frame-Options "DENY" always;' \
    '    add_header Referrer-Policy "strict-origin-when-cross-origin" always;' \
    '' \
    '    location = /healthz {' \
    '        access_log off;' \
    '        default_type text/plain;' \
    '        return 200 "ok";' \
    '    }' \
    '' \
    '    # Content-hashed Vite output: safe to cache forever. ^~ so the generic extension' \
    '    # regex below cannot steal these requests and downgrade the cache policy.' \
    '    location ^~ /assets/ {' \
    '        access_log off;' \
    '        expires 1y;' \
    '        add_header Cache-Control "public, max-age=31536000, immutable" always;' \
    '        try_files $uri =404;' \
    '    }' \
    '' \
    '    location ~* \.(?:js|mjs|css|woff|woff2|ttf|eot|otf|svg|png|jpg|jpeg|gif|webp|avif|ico|map)$ {' \
    '        access_log off;' \
    '        expires 30d;' \
    '        add_header Cache-Control "public, max-age=2592000" always;' \
    '        try_files $uri =404;' \
    '    }' \
    '' \
    '    # History fallback: react-router owns every non-asset path.' \
    '    location / {' \
    '        add_header Cache-Control "no-cache, no-store, must-revalidate" always;' \
    '        try_files $uri $uri/ /index.html;' \
    '    }' \
    '}' \
    > /etc/nginx/conf.d/default.conf \
    && nginx -t -c /etc/nginx/nginx.conf

COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=5 \
    CMD wget -q -O /dev/null http://127.0.0.1/healthz || exit 1

STOPSIGNAL SIGQUIT

CMD ["nginx", "-g", "daemon off;"]
