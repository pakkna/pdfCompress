# pdfCompress — Techbro Bulk PDF Compressor & Panel API

FastAPI backend + web UI for bulk PDF compression **and** an ultra-fast, high-concurrency direct API (`POST /api/panel-compress`) designed for Auto/Manual browser panels hosted at **`https://pdfgenpro.xyz/`**.

## Features
- **Existing Web UI (`/`)**: Bulk folder upload, SSE progress, ZIP download (untouched).
- **Direct Panel API (`POST /api/panel-compress`)**:
  - In-memory **image-only compression** (`pikepdf` + `Pillow`, ~18–50 ms per PDF, pure PDF 1.4 output).
  - Protects 1D & PDF417 barcodes (`aspect >= 2.2`) while compressing large embedded images (e.g. top-left emblem + photo) into **55–65 KB**.
  - Auto-skips PDFs already `<= 80 KB` (`X-Compress-Status: already_compressed`).
  - Bounded `ThreadPoolExecutor` + `asyncio.Semaphore` for smooth multi-user concurrency.
  - Full CORS enabled for browser panel integration.

## Project Structure

```text
.
├── main.py              # FastAPI server (Web UI + /api/panel-health + /api/panel-compress)
├── compressor.py        # Fast in-memory image-only engine + Ghostscript fallback
├── requirements.txt     # Python dependencies (FastAPI, Uvicorn, pikepdf, Pillow)
├── Dockerfile           # Production python:3.11-slim + ghostscript image
├── docker-compose.yml   # One-command server deployment
├── static/
│   ├── index.html       # Web UI
│   └── app.js           # Web UI client
└── README.md
```

## API Endpoints (For Auto/Manual Panel)

- `GET /api/panel-health` — Health check & active mode (`fast-image-only`).
- `POST /api/panel-compress` — Multipart upload (`file`, optional `target_kb=65`, `skip_max_kb=80`). Returns raw `application/pdf` with headers:
  - `X-Original-Size`
  - `X-Compressed-Size`
  - `X-Compress-Status` (`compressed` | `already_compressed` | `target_not_reached` | `kept_original`)
  - `X-Saved-Pct`
  - `X-Strategy-Used`

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `PORT` | `8000` | Server port |
| `PANEL_DEFAULT_TARGET_KB` | `65` | Target max PDF size (KB) for panel API |
| `PANEL_DEFAULT_MIN_KB` | `55` | Target min PDF size (KB) for quality balance |
| `PANEL_SKIP_MAX_KB` | `80` | Skip compression if file is already `<= 80 KB` |
| `PANEL_MAX_WORKERS` | `8` (or `CPU * 2`) | Parallel worker threads for multi-user panel requests |
| `MAX_FILES_PER_BATCH` | `10` | Web UI max PDFs per batch |
| `MAX_FILE_SIZE_MB` | `50` | Max size per PDF |
| `MAX_WORKERS` | `4` | Web UI Ghostscript worker pool |
| `JOB_TTL_SECONDS` | `900` | Web UI job cleanup TTL (seconds) |

---

## Host Server Build & Deploy Commands (`https://pdfgenpro.xyz/`)

### Option A: Deploy with Docker Compose (Recommended)

#### 1. First-time server setup (Ubuntu/Debian VPS)
```bash
sudo apt-get update && sudo apt-get install -y git docker.io docker-compose-plugin nginx certbot python3-certbot-nginx
sudo systemctl enable --now docker
```

#### 2. Clone repo & build/start container
```bash
git clone https://github.com/pakkna/pdfCompress.git
cd pdfCompress
docker compose up -d --build
```

#### 3. Check container logs & health
```bash
docker compose ps
docker compose logs -f --tail=50
curl -s http://127.0.0.1:8000/api/panel-health
```

#### 4. Future updates (pull latest code & rebuild)
```bash
cd pdfCompress
git pull origin main
docker compose up -d --build
```

---

### Option B: Deploy with Plain Docker (without Compose)
```bash
git clone https://github.com/pakkna/pdfCompress.git
cd pdfCompress
docker build -t pdf-compressor .
docker rm -f pdf-compressor 2>/dev/null || true
docker run -d --name pdf-compressor --restart unless-stopped -p 8000:8000 -e PANEL_MAX_WORKERS=8 pdf-compressor
```

---

### Option C: Deploy Directly with Python + systemd (No Docker)
```bash
sudo apt-get update && sudo apt-get install -y python3 python3-venv python3-pip ghostscript git
git clone https://github.com/pakkna/pdfCompress.git
cd pdfCompress
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips='*'
```

---

### Nginx Reverse Proxy + SSL (`https://pdfgenpro.xyz/`)

Create `/etc/nginx/sites-available/pdfgenpro.xyz`:
```nginx
server {
    listen 80;
    server_name pdfgenpro.xyz www.pdfgenpro.xyz;

    client_max_body_size 50M;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_read_timeout 120s;
    }
}
```

Enable site & issue free Let's Encrypt HTTPS certificate:
```bash
sudo ln -sf /etc/nginx/sites-available/pdfgenpro.xyz /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d pdfgenpro.xyz -d www.pdfgenpro.xyz
```

### Verify Live Production API
```bash
# 1. Health check
curl -s https://pdfgenpro.xyz/api/panel-health

# 2. Test single PDF compression
curl -i -X POST https://pdfgenpro.xyz/api/panel-compress \
  -F "file=@sample.pdf" \
  -F "target_kb=65" \
  -F "skip_max_kb=80" \
  --output compressed_sample.pdf
```
