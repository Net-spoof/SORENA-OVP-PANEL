<div align="center">
  <img src="docs/assets/sorena-ovp-panel-banner.svg" alt="SORENA OVP Panel — OpenVPN · WireGuard · IKEv2" width="100%">
</div>

<div align="center">
  <img src="webpanel/frontend/logo/surena.webp" alt="SURENA" width="140">
  <h1>SURENA VPN Panel</h1>
  <p>مدیریت متمرکز VPN، کاربران و نودها · Centralized VPN, user and node management</p>
  <p>OpenVPN · WireGuard · IKEv2/IPsec · PostgreSQL</p>
  <p><a href="#فارسی">فارسی</a> · <a href="#english">English</a> · <a href="https://github.com/Net-spoof/SORENA-OVP-PANEL/releases/latest">Releases</a> · <a href="https://t.me/NET_SPOOF">Support</a></p>
</div>

## فارسی

سورنا یک پنل مدیریت VPN است: کاربران، سهمیه و تاریخ انقضا، لینک اشتراک، نمایندگی‌ها (ادمین‌ها)، مسیریابی و بکاپ رمزنگاری‌شده را در یک پنل وب جمع می‌کند. **مستر** پنل وب و PostgreSQL را اجرا می‌کند و خودش هم یک لوکیشن VPN است؛ **نودها** روی سرورهای جداگانه نصب می‌شوند و از مستر مدیریت می‌شوند تا کاربران به چند لوکیشن وصل شوند.

### امکانات

- سه پروتکل **OpenVPN، WireGuard و IKEv2/IPsec** با حسابداری دقیق مصرف روی مستر و همهٔ نودها.
- قطع خودکار و فوری همهٔ کانفیگ‌های کاربر هنگام پایان سهمیه یا انقضا؛ پایان سهمیهٔ ادمین، همهٔ کاربرانش را قطع می‌کند؛ افزودن سهمیه، کاربر را دوباره فعال می‌کند.
- لیمیت اتصال هم‌زمان به‌صورت سراسری روی همهٔ لوکیشن‌ها و پروتکل‌ها؛ اتصال جدید، قدیمی‌ترین نشست را قطع می‌کند.
- تغییر لینک اشتراک با چرخش کامل اعتبارنامه‌ها؛ لینک قبلی بلافاصله از کار می‌افتد.
- صفحهٔ اشتراک NetStyle v32 واکنش‌گرا با تب‌های WireGuard/OpenVPN/IKEv2، QR و حالت روشن/تیره.
- بکاپ رمزنگاری‌شدهٔ **exact-clone** (دستی، زمان‌بندی‌شده و تلگرام): بازیابی روی سرور جدید، کاربران و کانفیگ‌ها، مصرف و سهمیه، ادمین‌ها، نودها، کلیدها و تنظیمات دامنه/IP قبلی را عیناً برمی‌گرداند.
- مدیریت نودها با توکن قوی و allowlist مستر، حسابداری نهایی مقاوم در برابر قطعی، و ظرفیت بالا برای هزاران کاربر ثبت‌شده.

### پیش‌نیازها

- برای مستر و هر نود یک سرور تازهٔ جدا با Ubuntu 22.04 یا 24.04 روی AMD64، دسترسی `sudo`، `systemd`، دستگاه `/dev/net/tun` و اینترنت.
- یک دامنه برای پنل مستر (مثل `panel.example.com`) با رکورد DNS به IP عمومی سرور و پورت‌های TCP 80 و 443 برای HTTPS.
- پورت‌های VPN انتخابی (OpenVPN، WireGuard و UDP 500/4500 برای IKEv2) در فایروال باز باشند.

### نصب سریع (نسخهٔ نهایی)

نسخهٔ نهایی روی شاخهٔ `l2tp-dev` است. روی هر سرور تازه، آخرین کامیت همان شاخه را بگیرید و روی مستر و همهٔ نودها از همان شناسه استفاده کنید:

```bash
sudo apt-get update && sudo apt-get install -y git ca-certificates
git clone --branch l2tp-dev --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git
cd SORENA-OVP-PANEL
rev="$(git rev-parse HEAD)"
echo "$rev"
```

**روی مستر**

```bash
sudo bash install.sh --readiness "$rev"
sudo surena-panel
```

**روی هر نود**

```bash
sudo bash node/install-node.sh --readiness "$rev"
sudo surena-node
```

سپس در پنل مستر به **Nodes → Add Node** بروید و نشانی Agent، توکن مشترک و endpoint عمومی نود را وارد کنید. توکن نود را فقط از کانال خصوصی منتقل کنید. جزئیات کامل در [راهنمای نصب](docs/installation.md) آمده است.

### دستور مدیریت پنل

روی سرور مستر، منوی مدیریت سورنا با دستور زیر باز می‌شود:

```bash
sudo surena-panel
```

| شماره | کار |
| ---: | --- |
| 1 | نمایش اطلاعات پنل |
| 2 | تغییر پورت پنل |
| 3 | تغییر دامنهٔ پنل |
| 4 | تغییر مسیر پایهٔ پنل |
| 5 | تغییر دامنهٔ اشتراک |
| 6 | تغییر پورت اشتراک |
| 7 | تغییر پروتکل اشتراک (HTTP/HTTPS) |
| 8 | تغییر پورت OpenVPN |
| 9 | تغییر هاست عمومی OpenVPN |
| 10 | وضعیت سرویس‌ها |
| 11 | ری‌استارت سرویس‌ها |
| 12 | مشاهدهٔ لاگ‌ها |
| 13 | آپدیت پنل |
| 14 | بکاپ پنل |
| 15 | بازیابی بکاپ |
| 16 | بازیابی نود جایگزین‌شده |
| 17 | حذف سورنا |
| 0 | خروج |

### آپدیت سرور موجود

قبل از آپدیت از پنل بکاپ رمزنگاری‌شده بگیرید. مستر و همهٔ نودها باید در یک پنجرهٔ نگهداری به‌روز شوند.

**مستر** (آخرین کامیت نسخهٔ نهایی را دقیق نصب می‌کند):

```bash
sudo bash -c '
set -euo pipefail
rev="$(git ls-remote --exit-code https://github.com/Net-spoof/SORENA-OVP-PANEL.git refs/heads/l2tp-dev | awk "{print \$1}")"
[[ "$rev" =~ ^[0-9a-f]{40}$ ]]
echo "Final commit: $rev"
tmp="$(mktemp)"
trap "rm -f -- \"$tmp\"" EXIT
curl -fsSL --proto "=https" --proto-redir "=https" --retry 2 --connect-timeout 15 --max-time 120 \
  "https://raw.githubusercontent.com/Net-spoof/SORENA-OVP-PANEL/$rev/scripts/ovp-panel" -o "$tmp"
bash -n "$tmp"
bash "$tmp" --update-readiness "$rev"
'
```

**هر نود** (`<MASTER_IP_OR_CIDR>` را با IP مستر جایگزین کنید؛ دستور اول فقط بررسی است، دستور دوم اعمال می‌کند و OpenVPN نود را restart می‌کند):

```bash
sudo apt-get update && sudo apt-get install -y git ca-certificates python3
rm -rf /root/SORENA-OVP-PANEL-update
git clone --branch l2tp-dev --single-branch \
  https://github.com/Net-spoof/SORENA-OVP-PANEL.git /root/SORENA-OVP-PANEL-update
cd /root/SORENA-OVP-PANEL-update
sudo python3 node/upgrade-pki-safe.py --master-allowlist <MASTER_IP_OR_CIDR>
sudo python3 node/upgrade-pki-safe.py --apply \
  --master-allowlist <MASTER_IP_OR_CIDR> \
  --activate-accounting --restart-openvpn
```

جزئیات ارتقا و بازیابی در [راهنمای عملیات سرور موجود](docs/EXISTING-SERVER-OPERATIONS.md) آمده است.

### نصب آفلاین

برای سرور بدون دسترسی به GitHub و مخزن Ubuntu، از [آخرین انتشار](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases/latest) فایل نصب آفلاین متناسب با Ubuntu 22.04، 24.04 یا 26.04 و فایل SHA256 آن را دانلود و منتقل کنید. هر فایل هر دو نقش مستر و نود را دارد. راهنمای کامل: [نصب آفلاین](docs/OFFLINE-RELEASE.md).

### مستندات

| موضوع | راهنما |
| --- | --- |
| نصب آنلاین مستر و نود | [docs/installation.md](docs/installation.md) |
| نصب آفلاین Ubuntu 22.04 / 24.04 / 26.04 | [docs/OFFLINE-RELEASE.md](docs/OFFLINE-RELEASE.md) |
| ارتقا و بازیابی سرور موجود | [docs/EXISTING-SERVER-OPERATIONS.md](docs/EXISTING-SERVER-OPERATIONS.md) |
| بکاپ و بازیابی exact-clone | [docs/EXACT-CLONE-BACKUP-RESTORE.md](docs/EXACT-CLONE-BACKUP-RESTORE.md) |
| مدیریت نود | [node/README.md](node/README.md) |
| پیکربندی و استفاده | [docs/configuration.md](docs/configuration.md) · [docs/usage.md](docs/usage.md) |
| عیب‌یابی | [docs/troubleshooting.md](docs/troubleshooting.md) |

پشتیبانی: [تلگرام](https://t.me/NET_SPOOF) · مجوز: [MIT](MIT-LICENSE)

## English

SURENA is a VPN management panel: users, quotas and expiry, subscription links, resellers (admins), routing and encrypted backups in one web panel. The **Master** runs the web panel and PostgreSQL and is itself a VPN location; **Nodes** run on separate servers, are managed from the Master, and give users additional locations.

### Features

- **OpenVPN, WireGuard and IKEv2/IPsec** with exact traffic accounting on the Master and every Node.
- Immediate cutoff of all of a user's configs when quota or expiry ends; an admin's quota end cuts off all of that admin's users; adding quota reactivates the user.
- Global simultaneous-connection limit across locations and protocols — the newest connection kicks the oldest session.
- Subscription-link change with full credential rotation; the old link stops working immediately.
- Responsive NetStyle v32 subscription page with WireGuard/OpenVPN/IKEv2 tabs, QR codes and light/dark themes.
- Encrypted **exact-clone** backup (manual, scheduled and Telegram): restoring onto a new server brings back users and configs, usage and quotas, admins, nodes, keys, and the previous domain/IP settings exactly.
- Node management with strong tokens and a Master allowlist, outage-resistant final accounting, and capacity for thousands of registered users.

### Requirements

- A separate fresh Ubuntu 22.04 or 24.04 AMD64 host for the Master and each Node, with `sudo`, `systemd`, `/dev/net/tun` and internet access.
- A panel domain (e.g. `panel.example.com`) pointing at the Master's public IP, with TCP 80/443 open for HTTPS.
- Your chosen VPN ports (OpenVPN, WireGuard, UDP 500/4500 for IKEv2) open in the firewall.

### Quick install (final release)

The final release is on the `l2tp-dev` branch. On each fresh host, take that branch's latest commit and use the same revision on the Master and all Nodes:

```bash
sudo apt-get update && sudo apt-get install -y git ca-certificates
git clone --branch l2tp-dev --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git
cd SORENA-OVP-PANEL
rev="$(git rev-parse HEAD)"
echo "$rev"
```

**Master**

```bash
sudo bash install.sh --readiness "$rev"
sudo surena-panel
```

**Each Node**

```bash
sudo bash node/install-node.sh --readiness "$rev"
sudo surena-node
```

Then register the Node in the Master under **Nodes → Add Node** with its Agent URL, shared token and public endpoint; transfer the node token only over a private channel. Full details: [installation guide](docs/installation.md).

### Panel management command

On the Master server, open the SURENA management menu with:

```bash
sudo surena-panel
```

| Number | Action |
| ---: | --- |
| 1 | Show Panel Information |
| 2 | Change Panel Port |
| 3 | Change Panel Domain |
| 4 | Change Panel Base Path |
| 5 | Change Subscription Domain |
| 6 | Change Subscription Port |
| 7 | Change Subscription Scheme |
| 8 | Change OpenVPN Port |
| 9 | Change OpenVPN Public Host |
| 10 | Service Status |
| 11 | Restart Services |
| 12 | View Logs |
| 13 | Update Panel |
| 14 | Backup Panel |
| 15 | Restore Backup |
| 16 | Restore Replaced Node |
| 17 | Uninstall SURENA |
| 0 | Exit |

### Updating an existing deployment

Take an encrypted backup first. Update the Master and all Nodes in the same maintenance window, using the Master and Node commands in the Persian section above; details and recovery are in [Existing server operations](docs/EXISTING-SERVER-OPERATIONS.md).

### Offline installation

For hosts without GitHub or Ubuntu repository access, download the offline installer matching Ubuntu 22.04, 24.04 or 26.04 plus its SHA-256 file from the [latest release](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases/latest). Each bundle supports both Master and Node roles. Full guide: [Offline installation](docs/OFFLINE-RELEASE.md).

### Documentation

| Topic | Guide |
| --- | --- |
| Online Master/Node installation | [docs/installation.md](docs/installation.md) |
| Offline Ubuntu 22.04 / 24.04 / 26.04 | [docs/OFFLINE-RELEASE.md](docs/OFFLINE-RELEASE.md) |
| Upgrade and recovery | [docs/EXISTING-SERVER-OPERATIONS.md](docs/EXISTING-SERVER-OPERATIONS.md) |
| Exact-clone backup/restore | [docs/EXACT-CLONE-BACKUP-RESTORE.md](docs/EXACT-CLONE-BACKUP-RESTORE.md) |
| Node administration | [node/README.md](node/README.md) |
| Configuration and usage | [docs/configuration.md](docs/configuration.md) · [docs/usage.md](docs/usage.md) |
| Troubleshooting | [docs/troubleshooting.md](docs/troubleshooting.md) |

Support: [Telegram](https://t.me/NET_SPOOF) · License: [MIT](MIT-LICENSE)
