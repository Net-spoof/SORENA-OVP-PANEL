<div align="center">
  <img src="webpanel/frontend/logo/surena.webp" alt="SURENA" width="140">
  <h1>SURENA VPN Panel</h1>
  <p>مدیریت متمرکز VPN، کاربران و نودها · Centralized VPN, user and node management</p>
  <p>OpenVPN · WireGuard · IKEv2/IPsec · PostgreSQL</p>
  <p><a href="#فارسی">فارسی</a> · <a href="#english">English</a> · <a href="https://github.com/Net-spoof/SORENA-OVP-PANEL/releases">Releases</a> · <a href="https://t.me/NET_SPOOF">Support</a></p>
</div>

## فارسی

سورنا مدیریت کاربران، سهمیه، لینک اشتراک، نمایندگی‌ها، مسیریابی و Backup V2 را در یک پنل وب جمع می‌کند. مستر پنل وب و PostgreSQL را اجرا می‌کند. نود روی سرور جداگانه نصب می‌شود و تنظیمات آن از مستر مدیریت می‌شود.

| کار | راهنما |
| --- | --- |
| نصب آنلاین مستر و نود با نسخهٔ یکسان | [فرمان‌های نصب و اتصال نود](docs/installation.md) |
| نصب آفلاین روی سرور ایران یا سرور بدون دسترسی به GitHub | [Ubuntu 22.04، 24.04 و 26.04، فایل نصب و SHA256](docs/OFFLINE-RELEASE.md) |
| ارتقای پنل نصب‌شده و بازیابی | [راهنمای عملیات سرور موجود](docs/EXISTING-SERVER-OPERATIONS.md) |
| وضعیت تست و آمادگی انتشار | [گزارش PR #36](docs/PRODUCTION-READINESS-PR36.md) |

### نصب سریع نسخهٔ کاندید

روی هر سرور تازه یک‌بار مرحلهٔ دریافت سورس را اجرا کنید. شناسهٔ کامل همان نسخهٔ `readiness-*` را از [Releases](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases) بردارید و روی مستر و همهٔ نودها استفاده کنید. نصب آنلاین به اینترنت و Ubuntu 22.04 یا 24.04 روی AMD64 نیاز دارد.

```bash
sudo apt-get update && sudo apt-get install -y git ca-certificates
git clone --branch fix/production-readiness-20261216 --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git
cd SORENA-OVP-PANEL
rev=COMMIT_SHA
git checkout --detach "$rev"
```

**روی مستر**

```bash
sudo bash install.sh --readiness "$rev"
```

**روی هر نود**

```bash
sudo bash node/install-node.sh --readiness "$rev"
```

مدیریت مستر با `sudo surena-panel` و مدیریت نود با `sudo surena-node` انجام می‌شود. از یک کانال خصوصی برای انتقال توکن نود استفاده کنید. جزئیات دامنهٔ HTTPS، پورت‌ها و بررسی نصب در [راهنمای نصب](docs/installation.md) آمده است.

## English

SURENA manages users, quotas, subscriptions, resellers, routes and Backup V2. Deploy the Master for the panel and PostgreSQL. Deploy each Node on its own host and register it in the Master.

| Task | Guide |
| --- | --- |
| Install the same pinned revision on Master and Nodes | [Online installation](docs/installation.md#english) |
| Install without GitHub or APT access on the destination | [Offline installation for Ubuntu 22.04, 24.04 and 26.04](docs/OFFLINE-RELEASE.md#english) |
| Upgrade or recover an existing deployment | [Existing server operations](docs/EXISTING-SERVER-OPERATIONS.md) |
| Check deployment and release gates | [PR #36 progress](docs/PRODUCTION-READINESS-PR36.md) |

This branch tracks the PR #36 candidate. Use the full source commit from the same `readiness-*` pre-release for all hosts. Each offline installer supports both roles and includes a SHA-256 file. [Candidate downloads](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases) · [Stable download channel](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases/latest)

[MIT License](MIT-LICENSE) · [Node administration](node/README.md) · [Telegram support](https://t.me/NET_SPOOF)
