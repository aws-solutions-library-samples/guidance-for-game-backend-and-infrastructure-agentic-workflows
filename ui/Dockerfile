# Multi-stage build for Next.js frontend
#
# Amazon Linux 2023 minimal + its nodejs24 package (#797). Unlike the official
# node images, AL2023's Node links the system OpenSSL, so OS security updates
# also patch Node's TLS stack (#799), and the image carries no busybox.
# `microdnf upgrade` takes any security errata newer than the base image.
FROM public.ecr.aws/amazonlinux/amazonlinux:2023-minimal AS base
RUN microdnf upgrade -y --refresh \
    && microdnf install -y --setopt=install_weak_deps=0 nodejs24 \
    && microdnf clean all \
    && node --version

# Build-only tooling: npm is not shipped in the runtime image.
FROM base AS build-base
RUN microdnf install -y --setopt=install_weak_deps=0 nodejs24-npm \
    && microdnf clean all

# Install dependencies only when needed
FROM build-base AS deps
WORKDIR /app

# Copy package files
COPY package.json package-lock.json* ./
RUN npm ci --ignore-scripts

# Rebuild the source code only when needed
FROM build-base AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .

# Build Next.js app
RUN npm run build

# Production image, copy all the files and run next
FROM base AS runner
WORKDIR /app

ENV NODE_ENV=production
# Default to 3000 for local dev, ECS Express overrides via task definition
ENV PORT=3000
ENV HOSTNAME=0.0.0.0

# The minimal image has no useradd; install it only long enough to create the
# unprivileged runtime user.
RUN microdnf install -y --setopt=install_weak_deps=0 shadow-utils \
    && groupadd --system --gid 1001 nodejs \
    && useradd --system --uid 1001 --gid nodejs --no-create-home nextjs \
    && microdnf remove -y shadow-utils \
    && microdnf clean all

# Copy built application
COPY --from=builder /app/public ./public
COPY --from=builder /app/.next/standalone ./
COPY --from=builder /app/.next/static ./.next/static

USER nextjs

EXPOSE 3000

CMD ["node", "server.js"]
