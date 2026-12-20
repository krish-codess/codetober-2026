# The report is built against the warehouse (it extracts the marts), so the build cannot happen
# at image-build time. `builder` is the image that does it as a one-shot job; `site` is what
# serves the result: nginx and static files, no Node, no credentials.

FROM node:22-slim AS builder
WORKDIR /report
COPY package.json package-lock.json .npmrc ./
RUN npm ci
COPY . .
# extract the marts as mim_reporter, build the static site, hand it to the shared volume
CMD ["sh", "-c", "npm run sources && npm run build && cp -r build/. /site/"]

FROM nginx:1.27-alpine AS site
COPY nginx.conf /etc/nginx/conf.d/default.conf
HEALTHCHECK --interval=10s --timeout=3s --retries=6 CMD wget -q -O /dev/null http://127.0.0.1:8080/ || exit 1
EXPOSE 8080
