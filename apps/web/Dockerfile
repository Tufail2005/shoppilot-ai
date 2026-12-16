FROM node:22-alpine AS dependencies

WORKDIR /app

COPY package*.json ./

RUN npm ci --no-audit

FROM dependencies AS verification

ARG NEXT_PUBLIC_API_URL
ARG NEXT_PUBLIC_SUPABASE_URL
ARG NEXT_PUBLIC_SUPABASE_ANON_KEY
ARG NEXT_PUBLIC_MAX_DOCUMENT_SIZE
ENV NEXT_TELEMETRY_DISABLED=1

COPY . .

RUN npm run build && npm prune --omit=dev --no-audit

EXPOSE 3000

CMD ["npm", "run", "start", "--", "--hostname", "0.0.0.0"]

FROM dependencies AS development

COPY . .

EXPOSE 3000

CMD ["npm", "run", "dev"]
