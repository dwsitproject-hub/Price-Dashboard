# AASTAR frontend image — build the SPA, serve it with Nginx and reverse-proxy /api to the backend.
FROM node:22-alpine AS build
WORKDIR /src
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
ARG VITE_GIT_SHA=docker
ARG VITE_HUB_SDK_URL=
ARG VITE_HUB_SDK_KEY=
ENV VITE_GIT_SHA=$VITE_GIT_SHA VITE_HUB_SDK_URL=$VITE_HUB_SDK_URL VITE_HUB_SDK_KEY=$VITE_HUB_SDK_KEY
RUN npm run build

FROM nginx:1.27-alpine
COPY --from=build /src/dist /usr/share/nginx/html
RUN rm -f /usr/share/nginx/html/assets/*.map /etc/nginx/conf.d/default.conf
# Rendered into /etc/nginx/conf.d/ at start; only variables that are set are substituted.
COPY nginx/default.conf.template nginx/security-headers.inc.template /etc/nginx/templates/
# Renders the /api upstream list and the trusted-proxy list before the templates (BACKEND_SERVERS etc.).
COPY nginx/12-aastar-upstream.sh /docker-entrypoint.d/
RUN chmod 755 /docker-entrypoint.d/12-aastar-upstream.sh
# TRUSTED_*: no proxy in front unless the deployment says so (production: deploy/production/fe.compose.yml).
ENV API_UPSTREAM=api:8000 HUB_ORIGIN=http://localhost:4000 TRUSTED_PROXY_CIDR=127.0.0.1/32 TRUSTED_HOST_IP=127.0.0.1
EXPOSE 80
HEALTHCHECK --interval=15s --timeout=5s --retries=5 CMD wget -q -O /dev/null http://127.0.0.1/healthz || exit 1
