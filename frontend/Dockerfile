FROM node:26-alpine AS build

WORKDIR /app

COPY frontend/package.json frontend/package-lock.json frontend/.npmrc ./
COPY frontend/scripts ./scripts
RUN npm i -g npm@11.7.0
RUN npm ci --loglevel=error

COPY frontend/ ./
RUN npm run build

FROM nginx:1.31.7-alpine

# The image entrypoint renders /etc/nginx/templates/*.template into /etc/nginx/conf.d
# with envsubst, so the backend address comes from the environment.
# - BACKEND_UPSTREAM: host:port of the backend, without scheme (the nginx template adds
#   "http://"). The default is the Compose service.
# - NGINX_ENTRYPOINT_LOCAL_RESOLVERS: makes the image's 15-local-resolvers.envsh export
#   NGINX_LOCAL_RESOLVERS (the container's nameservers from /etc/resolv.conf). Required
#   because nginx resolves a hostname given through a variable at request time and has
#   no default resolver.
# - NGINX_ENVSUBST_FILTER: substitutes only these two variables, so no other environment
#   variable (for example one named like an nginx variable such as $uri) can alter the
#   rendered configuration.
ENV BACKEND_UPSTREAM=backend:8000 \
    NGINX_ENTRYPOINT_LOCAL_RESOLVERS=true \
    NGINX_ENVSUBST_FILTER="^(BACKEND_UPSTREAM|NGINX_LOCAL_RESOLVERS)$"

COPY frontend/nginx/default.conf.template /etc/nginx/templates/default.conf.template
# Fail the build, not the running container, if a future base image drops either
# script: without 15-local-resolvers.envsh the rendered "resolver" line is empty and
# invalid, and nginx refuses to start.
RUN test -f /docker-entrypoint.d/15-local-resolvers.envsh && \
    test -f /docker-entrypoint.d/20-envsubst-on-templates.sh
COPY frontend/nginx/99-runtime-config.sh /docker-entrypoint.d/99-runtime-config.sh
RUN chmod +x /docker-entrypoint.d/99-runtime-config.sh

COPY --from=build /app/dist/app/browser /usr/share/nginx/html

EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
