# Remote Access & Cloudflare Access Setup (PocketVault Pattern)

PocketTunes uses the exact same **Cloudflare Zero Trust Access** security model as **PocketVault** — zero passwords to manage, one-time secure codes sent to approved family emails, plus an in-app **Parent PIN** so kids using a desktop shortcut can browse and request songs safely without accessing Parent Approvals or settings.

---

## 1. Expose PocketTunes via Cloudflare Tunnel

In **Cloudflare Zero Trust → Networks → Tunnels**, add a Public Hostname to your existing tunnel:

- **Subdomain**: e.g. `tunes` (on your domain, e.g. `tunes.burks.pro`)
- **Service**: `HTTP` → `http://<DOCKER_HOST_IP>:8484` (or `http://pockettunes:8484` if `cloudflared` shares the Docker network)

---

## 2. Create a Cloudflare Access Application (Email One-Time Codes)

1. Go to **Zero Trust → Access → Applications → Add an application → Self-hosted**.
2. Set:
   - **Application name**: `PocketTunes`
   - **Application domain**: `tunes.burks.pro`
   - **Session Duration**: `1 week` or `1 month` (convenient for a kid's desktop shortcut!)
3. Add an **Allow Policy**:
   - **Policy name**: `Invited Families`
   - **Include → Emails**: add your own admin email + each invited parent's email (e.g. Dax's parent's email).
4. Under **Authentication**, enable **One-time PIN** (no Google/GitHub account needed — parents just enter their email and type the 6-digit code sent to their inbox).
5. Save the application and copy the **Application Audience (AUD) Tag** from the Overview tab.

---

## 3. Configure PocketTunes `.env`

```env
AUTH_MODE=cloudflare
CF_TEAM_DOMAIN=https://your-team.cloudflareaccess.com
CF_AUD_TAG=<paste-your-AUD-tag-here>
ADMIN_EMAILS=you@example.com
PUBLIC_BASE_URL=https://tunes.burks.pro
```

Restart PocketTunes:

```bash
docker compose up -d --build
```

---

## 4. Invite a Family Inside PocketTunes

1. Visit `https://tunes.burks.pro`, verify your email code, and open **⚙️ Super Admin → Families**.
2. Click **Create Family**:
   - **Family Name**: e.g. `Dax's Family`
   - **Parent Email(s)**: the exact email you added in Cloudflare Access
   - **Initial Kid(s)**: `Dax`
   - **Starting Parent PIN**: e.g. `1234` (they can change it immediately)
   - **Default Approval Mode**: `Strict` (or `Hybrid`)
3. Send Dax's parent the URL `https://tunes.burks.pro`.
   - On Dax's desktop computer, they sign in once with their email code, create a desktop shortcut to `https://tunes.burks.pro`, and leave **Parent Mode locked** — Dax can search songs/lyrics, preview, and request music, while approvals stay behind the Parent PIN!

---

## 5. Optional: Allowing Desktop WebDAV Folder Mounting Behind Cloudflare Access

Windows Explorer ("Map Network Drive") and macOS Finder ("Connect to Server") use HTTP Basic Auth and cannot display a Cloudflare Access web login page.

PocketTunes protects `/webdav/<family-slug>/` with its own **per-family hashed Basic Auth password** (generated in **Parent Mode → MP3 & WebDAV**). To allow desktop WebDAV clients to connect directly:

1. In Cloudflare Zero Trust → Access → Applications, add a second Self-Hosted application for:
   - **Domain**: `tunes.burks.pro`
   - **Path**: `/webdav/*`
2. Set a **Bypass** policy for `/webdav/*` (PocketTunes still enforces strong per-family Basic Auth credentials and strictly read-only isolation on every WebDAV request!).
3. Leave `/api/*` and `/` protected by your main Cloudflare Access One-Time PIN policy.
