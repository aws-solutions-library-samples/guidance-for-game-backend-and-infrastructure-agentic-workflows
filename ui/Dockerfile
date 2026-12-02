# Multi-stage build for Next.js frontend
FROM node:24-alpine AS base
# Take Alpine's zlib, libcrypto3, libssl3 and busybox security fixes before the
# upstream node image picks them up (#767: CVE-2026-4738; #797: OpenSSL CVEs in
# libcrypto3/libssl3 and CVE-2026-140044 in busybox).
# Name the installed binary packages, not their source package (openssl):
# apk upgrade silently skips names that aren't installed.
# Once the base image ships patched packages these upgrades become no-ops.
RUN apk upgrade --no-cache zlib libcrypto3 libssl3 busybox busybox-binsh ssl_client

# Install dependencies only when needed
FROM base AS deps
RUN apk add --no-cache libc6-compat
WORKDIR /app

# Copy package files
COPY package.json package-lock.json* ./
RUN npm ci --ignore-scripts

# Rebuild the source code only when needed
FROM base AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .

# Build Next.js app
RUN npm run build

# Production image, copy all the files and run next
FROM base AS runner
WORKDIR /app

# The standalone server runs Node directly; package managers are build tooling.
RUN rm -rf /usr/local/lib/node_modules/npm \
    /usr/local/lib/node_modules/corepack /opt/yarn-* \
    && rm -f /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack \
        /usr/local/bin/yarn /usr/local/bin/yarnpkg

ENV NODE_ENV=production
# Default to 3000 for local dev, ECS Express overrides via task definition
ENV PORT=3000
ENV HOSTNAME=0.0.0.0

RUN addgroup --system --gid 1001 nodejs
RUN adduser --system --uid 1001 nextjs

# Copy built application (fixed - removed duplicates)
COPY --from=builder /app/public ./public
COPY --from=builder /app/.next/standalone ./
COPY --from=builder /app/.next/static ./.next/static

USER nextjs

EXPOSE 3000

CMD ["node", "server.js"]
