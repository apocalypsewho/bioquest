# Single-container image for cloud hosting (Render, Koyeb, Fly…): FastAPI on 127.0.0.1:8000 (internal)
# + Next.js on $PORT (public). The browser only talks to Next; /api/* is proxied to FastAPI (same origin).

# ---- frontend build ----
FROM node:22-slim AS web
WORKDIR /web
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
ENV NEXT_PUBLIC_API_URL=""
RUN npm run build && npm prune --omit=dev

# ---- runtime ----
FROM python:3.11-slim
# libexpat1: rasterio's bundled GDAL needs it and the slim image lacks it (without it rasterio fails to import and
# real WorldClim modelling is unavailable).
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 && rm -rf /var/lib/apt/lists/*
COPY --from=web /usr/local/bin/node /usr/local/bin/node
WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt "psycopg[binary]>=3.1"
# Reference data baked into the image, because the free plan's disk is erased on every restart:
# - WorldClim v2.1 (bio1, bio4, bio12, bio15, elevation). 10m (~18 km) by default; 5m or 2.5m give finer
#   models but a bigger image and slower model runs. Override with the WORLDCLIM_RES build argument.
# - GLOBE 1-km land/sea mask for the QC sea test (bit-packed, memory-mapped).
ARG WORLDCLIM_RES=10m
COPY backend/scripts/download_worldclim.py backend/scripts/build_land_mask.py backend/scripts/
RUN python backend/scripts/download_worldclim.py --res "$WORLDCLIM_RES" --out backend/data/worldclim \
 && pip install --no-cache-dir global-land-mask==1.0.0 \
 && python backend/scripts/build_land_mask.py --out backend/data/landmask \
 && pip uninstall -y global-land-mask
COPY backend/ backend/
COPY --from=web /web /app/frontend
COPY start.sh ./
RUN chmod +x start.sh && mkdir -p backend/data
ENV PORT=10000 PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
EXPOSE 10000
CMD ["./start.sh"]
