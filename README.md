# Roblox Stories Cross-Poster (`memoxz`)

Minimal Telegram-controlled video cross-posting pipeline for **Azure for Students** (`Standard B2ats v2`, 2 vCPUs, 1 GiB RAM, Ubuntu 24.04 LTS, East Asia).

**Workflow:** Send video link in Telegram → tap account (`Roblox IG` / `Roblox YT` / `Both`) → download (≤1080p) → low-RAM FFmpeg 9:16 H.264/AAC normalize (no branding, no captions, clean container tags) → upload via official APIs → auto-delete temp files.

## 1. One-Time VM Setup (`memoxz`)
```bash
# Add 2 GB swap (required for 1 GiB RAM)
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# Install system packages
sudo apt update && sudo apt upgrade -y
sudo apt install -y python3 python3-venv python3-pip ffmpeg sqlite3 git

# Clone repo & install Python venv
git clone <YOUR_GITHUB_REPO_URL> /home/azureuser/roblox-reposter
cd /home/azureuser/roblox-reposter
python3 -m venv venv
venv/bin/pip install --no-cache-dir -r requirements.txt
chmod +x update.sh

# Configure secrets
cp .env.example .env
chmod 600 .env
nano .env
```

## 2. Azure Blob Storage Staging (Free Tier)
1. Create a **Standard LRS** Storage account in **East Asia** (same region as `memoxz`).
2. Create a private container named `ig-staging`.
3. Add a **Lifecycle Management** rule to delete blobs in `ig-staging/` older than **1 day**.
4. Paste its connection string into `.env` (`AZURE_STORAGE_CONNECTION_STRING`).

## 3. YouTube One-Time OAuth
On your local PC (with a browser):
```bash
pip install google-auth-oauthlib
python scripts/yt_auth.py path/to/client_secret.json yt_roblox.json
scp yt_roblox.json azureuser@<VM_PUBLIC_IP>:/home/azureuser/roblox-reposter/secrets/yt_roblox.json
```

## 4. Enable 24/7 Services
```bash
sudo cp systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now roblox-bot.service roblox-worker.service
sudo systemctl status roblox-bot.service roblox-worker.service
```

## 5. Updating Later
Push your changes to GitHub, then either:
- Run `./update.sh` on `memoxz`,
- Send `/update` to your Telegram bot, or
- Configure GitHub Actions secrets (`VM_HOST`, `VM_USER`, `VM_SSH_KEY`) for automatic push-to-deploy.

`update.sh` pulls `origin/main`, installs dependencies only if `requirements.txt` changed, checks syntax, restarts services, verifies health, and automatically rolls back on failure.
