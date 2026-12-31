# Migrating from Render.com to Oracle Cloud Always Free

This guide moves both **`news-bot`** (including `cadbury_bot`) and **`junior-researcher-bot`** (including Playwright/Chromium) onto a single **\$0/month** Oracle Cloud Always Free ARM VM using Docker Compose.

No inbound ports or firewall rules are needed — both bots only make outbound connections.

---

## Step 1: Create the Always Free VM in Oracle Cloud

1. Sign up or sign in at [cloud.oracle.com](https://cloud.oracle.com/).
2. Go to **Compute → Instances → Create Instance**.
3. Configure (staying strictly inside the Always Free limits):
   - **Name:** `barrenwuffet-bots`
   - **Image:** **Ubuntu 24.04** (Canonical Ubuntu)
   - **Shape:** Click **Change Shape** → **Ampere** → **`VM.Standard.A1.Flex`**
     - **OCPUs:** `2` (or up to `4` Always Free)
     - **Memory:** `12 GB` (or up to `24 GB` Always Free — plenty for Chromium)
   - **SSH Keys:** Download the generated private key (`.key`), or paste your existing public key.
   - **Boot Volume:** Default (~47 GB, well within the 200 GB Always Free limit).
4. Click **Create** and note the instance's **Public IP address**.

*(Tip: If `VM.Standard.A1.Flex` says "Out of capacity" in your region, try another Availability Domain in the same form, or upgrade your account to Pay-As-You-Go — Oracle does not charge anything as long as you stay within Always Free limits of ≤4 OCPUs, ≤24 GB RAM, ≤200 GB total storage.)*

---

## Step 2: SSH in & Install Docker

From PowerShell on your Windows machine:

```powershell
ssh -i path\to\your-oracle-key.key ubuntu@<YOUR_VM_PUBLIC_IP>
```

Once inside the VM, install Docker and the Docker Compose plugin:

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

Fill in your secrets in `.env` (copy them from your Render Dashboard + your new Google AI Studio key + refreshed OpenRouter keys):
- `GEMINI_API_KEY`
- `OR_NewsFilterAPI`, `OR_CadburySummaryAPI`, `OR_JuniorResearcherAPI`
- `FINVIZ_AUTH_TOKEN`
- `DISCORD_NEWS_WEBHOOK_URL`, `DISCORD_STOCKS_WEBHOOK_URL`, `DISCORD_INSIDERS_WEBHOOK_URL`
- `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`
- `DISCORD_BOT_TOKEN`
- `GITHUB_TOKEN` (PAT with read access to `HirkshireBathaway---Database`)
- `DATABASE_URL` (Postgres connection string for `stockdb`, e.g. `postgresql://stockdb:<pass>@stockdb-postgres:5432/stockdb`)

Save and exit (`Ctrl+O`, `Enter`, `Ctrl+X`).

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

*(The first build takes ~3–5 minutes because it installs Chromium + Playwright dependencies inside the `junior-researcher-bot` container.)*

Verify both containers are running and check their logs:

```bash
docker compose ps
docker compose logs -f --tail=50
```

You should see:
- `news-bot`: warm-start poll completing cleanly (`DEDUPE_PATH=/var/data/seen.db` persisted in the `news-bot-data` Docker volume).
- `junior-researcher-bot`: `Logged in as ...` and `Primary LLM: Google AI Studio (gemini-4-neon); Fallback: OpenRouter (~deepseek/deepseek-pro-latest).`

Test `!research NVDA` (or any ticker) in Discord to confirm Chromium PDF generation works end-to-end.

---

## Step 5: Turn Off Render.com

Once both bots are confirmed working on Oracle Cloud:
1. Open the **Render Dashboard**.
2. Suspend (or delete) **`news-bot`** and **`junior-researcher-bot`**.
3. Delete the 1 GB disk (`news-bot-data`) if you deleted `news-bot` so Render stops billing for it.

---

## Day-2 Maintenance Commands (on the Oracle VM)

```bash
# Deploy new code after a git push
cd ~/barrenwuffet && git pull && docker compose up -d --build

# View live logs for one bot
docker compose logs -f news-bot
docker compose logs -f junior-researcher-bot

# Restart after editing .env or config.yaml
docker compose up -d --force-recreate

# Check disk & memory usage
df -h && free -h
```
