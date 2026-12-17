# SURENA online installation · نصب آنلاین سورنا

[فارسی](#فارسی) · [English](#english) · [نصب آفلاین / Offline](OFFLINE-RELEASE.md) · [Existing servers](EXISTING-SERVER-OPERATIONS.md)

## فارسی

### پیش‌نیازها

- برای مستر و هر نود یک سرور تازهٔ جدا با Ubuntu 22.04 یا 24.04 روی AMD64، دسترسی `sudo`، `systemd`، دستگاه `/dev/net/tun` و اینترنت فراهم کنید.
- برای مستر، رکورد DNS یک دامنه مانند `panel.example.com` را به IP عمومی خودتان متصل کنید. برای صدور گواهی و دسترسی HTTPS پورت‌های TCP 80 و 443 را طبق تنظیمات نصب باز کنید.
- پورت انتخابی OpenVPN، پورت UDP انتخابی WireGuard و UDP 500/4500 برای IKEv2 را بر اساس سرویس فعال در فایروال سرور و ارائه‌دهنده باز کنید. پورت داخلی API وب مستر روی loopback است.

<a id="readiness-fresh-install"></a>

### دریافت نسخهٔ دقیق

از [Releases](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases) یک نسخهٔ `readiness-*` را انتخاب کنید و مقدار کامل ۴۰ کاراکتری `Source commit` را به‌جای `COMMIT_SHA` بگذارید. روی هر سرور از همان شناسه استفاده کنید. این شاخه کاندید PR #36 است و آمادگی Production آن در [گزارش انتشار](PRODUCTION-READINESS-PR36.md) ثبت می‌شود.

```bash
sudo apt-get update && sudo apt-get install -y git ca-certificates
git clone --branch fix/production-readiness-20261216 --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git
cd SORENA-OVP-PANEL
rev=COMMIT_SHA
git checkout --detach "$rev"
```

### مستر

```bash
sudo bash install.sh --readiness "$rev"
sudo cat /opt/surena-releases/CURRENT
sudo surena-panel
```

دامنهٔ HTTPS و اطلاعات مدیر را طبق پرسش‌های نصاب تنظیم کنید. نشانی HTTPS گزارش‌شده در پایان نصب را باز کنید. بعد از ثبت نسخه، گزینهٔ ۱۳ در مستر همین شاخه را برای نسخه‌های بعدی بررسی می‌کند.

### نود

```bash
sudo bash node/install-node.sh --readiness "$rev"
sudo cat /opt/irangate-node-agent/INSTALL_REVISION
sudo surena-node
```

در مستر به **Nodes → Add Node** بروید. نشانی Agent، توکن مشترک، IP عمومی و پورت و پروتکل VPN گزارش‌شده توسط نصاب را وارد کنید. پورت‌های مدیریتی Agent و Control به‌ترتیب معمولاً TCP 8091 و TCP 5024 هستند. دسترسی را به مستر محدود کنید و از شبکهٔ خصوصی یا تونل امن استفاده کنید. برای جزئیات و عیب‌یابی به [راهنمای نود](../node/README.md) مراجعه کنید.

## English

Use a separate fresh Ubuntu 22.04 or 24.04 AMD64 host for each role, with internet access, `systemd`, `/dev/net/tun` and `sudo`. Point your own panel domain at the Master and allow TCP 80/443 for HTTPS setup. Open only your chosen VPN listener ports. Restrict Node Agent and Control traffic to the Master over a private network or secure tunnel. Their defaults are TCP 8091 and 5024.

1. Copy the full **Source commit** from one `readiness-*` [pre-release](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases). On each host, run the [checkout commands](#readiness-fresh-install) with that commit.
2. On the Master, run `sudo bash install.sh --readiness "$rev"`. Open the HTTPS address reported by the installer. Compare `/opt/surena-releases/CURRENT` with the source commit. Menu option 13 follows the enrolled branch.
3. On each Node, run `sudo bash node/install-node.sh --readiness "$rev"`. Compare `/opt/irangate-node-agent/INSTALL_REVISION` with the source commit. Enter the Agent URL, shared token and public VPN endpoint in **Nodes → Add Node** on the Master.

The `l2tp-dev` online channel is available separately. Its installers are `install.sh` for Master and `node/install-node.sh` for Node. [Node administration](../node/README.md) · [Offline bundles](OFFLINE-RELEASE.md) · [Upgrade and recovery](EXISTING-SERVER-OPERATIONS.md)
