#!/usr/bin/env bash
# osrm-setup.sh
# ============================================================
# One-time OSRM graph preprocessing for South India (Geofabrik
# southern-zone extract: Tamil Nadu, Kerala, Karnataka, Andhra Pradesh,
# Telangana, and Puducherry).
# Run this ONCE before starting docker compose for the first time.
# Output: ./osrm_data/ directory with preprocessed routing graph.
#
# Runtime estimate: 20–60+ minutes depending on CPU/SSD speed.
# Hardware recommendation: 16 GB+ RAM (osrm-extract on southern-zone
# is memory-intensive) and ~15–25 GB free disk space for temporary +
# preprocessed MLD graph files.
#
# Usage:
#   chmod +x osrm-setup.sh
#   ./osrm-setup.sh
# ============================================================

set -euo pipefail

OSRM_IMAGE="ghcr.io/project-osrm/osrm-backend:v5.27.1"
DATA_DIR="$(pwd)/osrm_data"
# Geofabrik Southern Zone (India): TN, KL, KA, AP, TS, PY (includes Karur / Karudayampalayam)
PBF_BASE_URL="https://download.geofabrik.de/asia/india/southern-zone-latest.osm.pbf"
PBF_FILE="$DATA_DIR/southern-zone-latest.osm.pbf"
MD5_URL="${PBF_BASE_URL}.md5"
MD5_FILE="$DATA_DIR/southern-zone-latest.osm.pbf.md5"
BASE_NAME="karnataka-kerala-tamil-nadu"
DOCKER_USER="$(id -u):$(id -g)"

echo "==> Creating OSRM data directory: $DATA_DIR"
mkdir -p "$DATA_DIR"

# ── Step 1: Download South India OSM extract + checksum ──────────────────────
if [ ! -f "$PBF_FILE" ]; then
    echo "==> Downloading South India OSM PBF (southern-zone-latest.osm.pbf)..."
    curl -fL --progress-bar -o "$PBF_FILE" "$PBF_BASE_URL"
    echo "==> Download complete: $(du -sh "$PBF_FILE" | cut -f1)"
else
    echo "==> PBF file already exists, skipping download: $PBF_FILE"
fi

echo "==> Downloading Geofabrik MD5 checksum..."
curl -fsSL -o "$MD5_FILE" "$MD5_URL"

echo "==> Verifying PBF checksum..."
(
    cd "$DATA_DIR"
    if command -v md5sum >/dev/null 2>&1; then
        md5sum -c "$(basename "$MD5_FILE")"
    elif command -v md5 >/dev/null 2>&1; then
        EXPECTED_MD5="$(awk '{print $1}' "$(basename "$MD5_FILE")")"
        ACTUAL_MD5="$(md5 -q "$(basename "$PBF_FILE")")"
        if [ "$EXPECTED_MD5" != "$ACTUAL_MD5" ]; then
            echo "ERROR: MD5 mismatch! Expected $EXPECTED_MD5, got $ACTUAL_MD5" >&2
            exit 1
        fi
        echo "$(basename "$PBF_FILE"): OK"
    else
        echo "ERROR: Neither md5sum nor md5 is available to verify checksum." >&2
        exit 1
    fi
)

# ── Step 2: Extract OSRM graph (profile: car/bus driving) ────────────────────
echo "==> Running OSRM extraction (car profile for road bus routing)..."
docker run --rm \
    --user "$DOCKER_USER" \
    -v "$DATA_DIR:/data" \
    "$OSRM_IMAGE" \
    osrm-extract \
    -p /opt/car.lua \
    "/data/southern-zone-latest.osm.pbf"

# ── Step 3: Partition graph for MLD algorithm ─────────────────────────────────
echo "==> Running OSRM partition (MLD algorithm)..."
docker run --rm \
    --user "$DOCKER_USER" \
    -v "$DATA_DIR:/data" \
    "$OSRM_IMAGE" \
    osrm-partition /data/southern-zone-latest.osrm

# ── Step 4: Customize MLD routing weights ─────────────────────────────────────
echo "==> Running OSRM customize (MLD weights)..."
docker run --rm \
    --user "$DOCKER_USER" \
    -v "$DATA_DIR:/data" \
    "$OSRM_IMAGE" \
    osrm-customize /data/southern-zone-latest.osrm

# Rename generated graph files to match docker-compose.yml (fail loudly on error)
if [ ! -e "$DATA_DIR/southern-zone-latest.osrm" ] && ! compgen -G "$DATA_DIR/southern-zone-latest.osrm.*" >/dev/null; then
    echo "ERROR: Expected OSRM output files were not created in $DATA_DIR" >&2
    exit 1
fi

if [ -e "$DATA_DIR/southern-zone-latest.osrm" ]; then
    mv -f "$DATA_DIR/southern-zone-latest.osrm" "$DATA_DIR/$BASE_NAME.osrm"
fi

for f in "$DATA_DIR"/southern-zone-latest.osrm.*; do
    [ -e "$f" ] || continue
    mv -f "$f" "${f/southern-zone-latest.osrm/$BASE_NAME.osrm}"
done

echo ""
echo "==> OSRM preprocessing complete."
echo "    Graph files are in: $DATA_DIR/"
echo "    Now run: docker compose up -d"
echo ""
echo "    Verify OSRM is working inside the compose network with:"
echo "    docker compose exec backend curl -fsS 'http://osrm:5000/route/v1/driving/77.9546,10.9549;77.9600,10.9600?overview=false'"
