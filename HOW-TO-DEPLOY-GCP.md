# Migrating from Render.com to Google Cloud Always Free (`e2-micro`)

This guide moves both **`news-bot`** (including `cadbury_bot`) and **`junior-researcher-bot`** (including Playwright/Chromium) onto a single **\$0/month** Google Cloud Always Free `e2-micro` VM using the existing `docker-compose.yml`.

---

## Step 1: Create the Always Free VM in Google Cloud

1. Go to [Google Cloud Console → Compute Engine → VM instances](https://console.cloud.google.com/compute/instances) (enable Compute Engine API if prompted).
2. Click **Create Instance** and set these **exact Always Free values**:
   - **Name:** `barrenwuffet-bots`
   - **Region:** Pick **`us-west1` (Oregon)**, **`us-central1` (Iowa)**, or **`us-east1` (South Carolina)** *(only these 3 regions are Always Free)*.
   - **Machine configuration:** Series **E2** → Machine type **`e2-micro`** (2 vCPU shared, 1 GB RAM).
   - **OS and storage:** Click **Change**:
     - **Operating system:** **Ubuntu** → **Ubuntu 24.04 LTS** (x86/64)
     - **Boot disk type:** **Standard persistent disk** *(IMPORTANT: change from Balanced → Standard so the disk is \$0/mo!)*
     - **Size (GB):** **`30`** (Always Free allows up to 30 GB Standard Persistent Disk)
   - **Firewall:** Leave HTTP/HTTPS **unchecked** (both bots are outbound-only).
   - **Networking (optional):** Leave External IPv4 as **Ephemeral** (free while attached to a running VM).
3. Click **Create** (~15 seconds).

*(Note: GCP's monthly cost estimate sidebar may show ~$7/mo before the Always Free discount is applied at billing time — as long as you used `e2-micro`, `us-west1`/`us-central1`/`us-east1`, and `≤30 GB Standard persistent disk`, the Always Free credit zeroes it out to \$0/mo.)*

---

## Step 2: Open SSH & Add a 2 GB Swap File + Docker

On the **VM instances** page, click the **SSH** button next to `barrenwuffet-bots` (opens a terminal right in your browser — no `.key` file needed).

### 2a. Add a 2 GB swap file (gives Chromium plenty of headroom on 1 GB RAM)

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
free -h
```

### 2b. Install Docker + Docker Compose

```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER
newgrp docker
docker --version && docker compose version
```

---

## Step 3: Clone the Repo & Configure `.env`

```bash
git clone https://github.com/<YOUR_USER>/<YOUR_REPO>.git barrenwuffet
cd barrenwuffet
cp .env.example .env
nano .env
```

Paste your secrets into `.env` (`GEMINI_API_KEY`, the 3 refreshed OpenRouter keys, `FINVIZ_AUTH_TOKEN`, `DATABASE_URL`, `DATA_PROVIDER=hybrid`, `TIINGO_API_KEY`, `FINNHUB_API_KEY`, `SEC_EDGAR_USER_AGENT`, Discord webhooks + `DISCORD_BOT_TOKEN`, `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`, `GITHUB_TOKEN`), then save (`Ctrl+O`, `Enter`, `Ctrl+X`).

### 3b. Ensure the external `stockdb-net` Docker network exists

`docker-compose.yml` attaches `junior-researcher-bot` to the external `stockdb-net` network so it can reach the `stockdb` Postgres container. If you have not already brought up your `stockdb` stack on this VM, create the network first (otherwise `docker compose up` will fail for both bots):

```bash
docker network create stockdb-net
```

---

## Step 4: Build & Start Both Bots

```bash
docker compose up -d --build
```

*(First build takes ~3–5 minutes to install Chromium + Playwright deps.)*

Verify both containers are running:

```bash
docker compose ps
docker compose logs -f --tail=50
```

Test `!research NVDA` in Discord to confirm PDF generation works cleanly.

---

## Step 5: Turn Off Render.com

Once both bots are confirmed running on Google Cloud:
1. Open the **Render Dashboard**.
2. Suspend or delete **`news-bot`** and **`junior-researcher-bot`** (and delete the 1 GB `news-bot-data` disk).

---

## Day-2 Maintenance Commands

```bash
# Pull updates and rebuild
cd ~/barrenwuffet && git pull && docker compose up -d --build

# View logs
docker compose logs -f news-bot
docker compose logs -f junior-researcher-bot

# Restart after editing .env or config.yaml
docker compose up -d --force-recreate
```
