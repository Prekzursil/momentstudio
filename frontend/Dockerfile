FROM node:26-alpine AS build

WORKDIR /app

COPY frontend/package.json frontend/package-lock.json frontend/.npmrc ./
COPY frontend/scripts ./scripts
RUN npm i -g npm@11.7.0
RUN npm ci --loglevel=error

COPY frontend/ ./
RUN npm run build

FROM nginx:1.31.10-alpine

COPY frontend/nginx/default.conf /etc/nginx/conf.d/default.conf
COPY frontend/nginx/99-runtime-config.sh /docker-entrypoint.d/99-runtime-config.sh
RUN chmod +x /docker-entrypoint.d/99-runtime-config.sh

COPY --from=build /app/dist/app/browser /usr/share/nginx/html

EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
