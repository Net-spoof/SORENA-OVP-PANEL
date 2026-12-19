<div align="center">
  <img src="../webpanel/frontend/logo/surena.webp" alt="SURENA Node" width="115">
  <h1>SURENA Node</h1>
  <p><strong>Remote OpenVPN Node Agent &amp; Control API</strong></p>
  <p><a href="#persian">فارسی</a> · <a href="#english">English</a> · <a href="../README.md">Main README</a></p>
</div>

---

<a id="persian"></a>

<div dir="rtl" align="right">

## 🇮🇷 راهنمای فارسی نصب Node

Node سرور جداگانه‌ای است که با پنل مرکزی **SURENA Master** ارتباط برقرار می‌کند و برای ارائه سرویس از لوکیشن‌های مختلف استفاده می‌شود. برای نصب Master به [صفحه اصلی پروژه](../README.md) مراجعه کنید.

### پیش‌نیازها

- سرور تازه و مستقل با دسترسی `root` یا `sudo`
- سیستم‌عامل لینوکسی دارای `systemd` و دستگاه `TUN`
- اینترنت برای دریافت کد پروژه و بسته‌های موردنیاز
- پورت قابل دسترس برای OpenVPN؛ پیش‌فرض `1194/UDP`
- IP یا CIDR دقیق Master برای allowlist، یا تونل loopback/شبکه خصوصی
- ارتباط امن از Master به Agent و Control API؛ راهنمای کامل: [مهاجرت امنیت و حسابداری](MIGRATION.md)

### نصب آنلاین Node

روی **سرور تازهٔ Node**، کامیت کامل همان انتشار `readiness-*` را که برای Master انتخاب کرده‌اید وارد کنید. [نسخه‌ها](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases) · [نصب آفلاین](../docs/OFFLINE-RELEASE.md)

<div dir="ltr" align="left">

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates
git clone --branch fix/production-readiness-20261216 --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git
cd SORENA-OVP-PANEL
rev=COMMIT_SHA
git checkout --detach "$rev"
sudo bash node/install-node.sh --readiness "$rev"
```

</div>

**مهم:** نصب را از سورس کامل انجام دهید؛ نصاب به فایل‌های کمکی داخل پوشه `scripts/` وابسته است. روی سرور دارای کاربران، PKI یا OpenVPN فعال، بدون برنامه مهاجرت و بکاپ نصب تازه انجام ندهید.

### تنظیمات مرحله نصب

| گزینه | توضیح |
| --- | --- |
| Node display name | نام نمایشی، مانند `Germany 1` |
| Location code | کد کشور، مانند `DE`، `FI`، `TR` |
| Agent API port | درگاه مدیریتی؛ پیش‌فرض `8091/TCP` |
| Shared secret | کلید اختصاصی حداقل ۳۲ بایتی؛ پیش‌فرض ۶۴ hex تصادفی |
| Master allowlist | IP/CIDRهای مجاز Master؛ خالی/loopback یعنی فقط تونل محلی |
| API bind/TLS | IP bind و حالت TLS؛ `required` فقط پس از تنظیم CA/pinning در Master |
| OpenVPN listen port | پورت واقعی شنود نود؛ پیش‌فرض `1194/UDP` |
| IP/Domain inside config | آدرس مقصدی که کاربران در فایل `.ovpn` دریافت می‌کنند |
| Port inside config | پورت مقصد درج‌شده در فایل `.ovpn` |
| OpenVPN protocol | مقدار پروتکل کانفیگ؛ مقدار معمول `udp` |

**توجه:** آدرس و پورت داخل کانفیگ کاربران ممکن است با IP و پورت واقعی نود متفاوت باشد. به‌عنوان مثال، اگر کاربران ابتدا به یک سرور ورودی یا تونل متصل می‌شوند، آدرس درج‌شده در کانفیگ باید مربوط به همان ورودی باشد.

### اتصال Node به Master

پس از پایان نصب، خروجی شامل **Agent URL**، **Control URL**، کلید مشترک و مقصد کانفیگ کاربران است.

1. پنل مرکزی را باز کنید و وارد **Nodes → Add Node** شوید.
2. نام Node، کد کشور و IP واقعی سرور را وارد کنید.
3. آدرس **Agent URL** و کلید مشترک تولیدشده هنگام نصب را ثبت کنید.
4. وضعیت نود و مسیر اتصال کاربران را بررسی کنید.

| سرویس | پورت پیش‌فرض | محدوده دسترسی |
| --- | --- | --- |
| OpenVPN | `1194/UDP` | متناسب با مسیر اتصال کاربران |
| Node Agent | `8091/TCP` | فقط Master |
| Node Control | `5024/TCP` | فقط Master |

پورت‌های مدیریتی را هم با `NODE_MASTER_ALLOWLIST` و هم در فایروال به IP مستر محدود کنید. عملیات تغییردهنده Control فقط `POST` هستند. برای اینترنت عمومی از تونل امن یا HTTPS با CA/pinning استفاده کنید؛ جزئیات و ترتیب استقرار در [MIGRATION.md](MIGRATION.md) است.

### مدیریت Node

<div dir="ltr" align="left">

```bash
sudo Serena-node
```

</div>

این منو امکانات زیر را ارائه می‌دهد:

1. نمایش وضعیت سرویس‌ها
2. تغییر پورت Agent
3. تغییر Shared Secret
4. تغییر IP یا دامنه درج‌شده در کانفیگ‌ها
5. تغییر پورت مقصد کانفیگ‌ها
6. تغییر پورت واقعی OpenVPN
7. ساخت کانفیگ آزمایشی
8. حذف Node (عملیات مخرب)
9. تغییر Master IP allowlist

پس از تغییر پورت Agent یا کلید مشترک، مشخصات Node را در پنل Master هم به‌روزرسانی کنید.

### بررسی سرویس و لاگ‌ها

<div dir="ltr" align="left">

```bash
sudo systemctl status irangate-node-agent irangate-node-control openvpn-server@server --no-pager
sudo journalctl -u irangate-node-agent -n 50 --no-pager
sudo ss -tulnp
```

</div>

در صورت عدم اتصال، ابتدا وضعیت سرویس‌ها، فایروال سرور و محدودیت‌های شبکه بین مستر و نود را بررسی کنید.

### پشتیبان‌گیری و تغییرات

بخش Node از Snapshot برای پشتیبان‌گیری و بازیابی داده‌های پشتیبانی‌شده استفاده می‌کند. پیش از Restore، حذف Node یا تغییرات اساسی سرویس‌ها، بکاپ معتبر و برنامه بازیابی تهیه کنید. راهنمای تکمیلی: [عملیات روی سرورهای موجود](../docs/EXISTING-SERVER-OPERATIONS.md).

</div>

---

<a id="english"></a>

## 🌐 English Node Setup

A **SURENA Node** is a separate server managed through the central **SURENA Master**. Nodes allow you to extend your network with external VPN service locations. For Master installation, see the [main project README](../README.md).

### Requirements

- A fresh, separate Linux VPS with `root` or `sudo`
- `systemd` and an enabled `TUN` device
- Internet access for source files and package installation
- A reachable OpenVPN listener (default `1194/UDP`)
- the exact Master IP/CIDR for the allowlist, or a loopback/private tunnel
- a secure, restricted communication path from the Master to Node APIs; see [security/accounting migration](MIGRATION.md)

### Online Node Installation

On the fresh **Node server**, use the full source commit of the same `readiness-*` release as the Master. [Releases](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases) · [Offline installation](../docs/OFFLINE-RELEASE.md#english)

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates
git clone --branch fix/production-readiness-20261216 --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git
cd SORENA-OVP-PANEL
rev=COMMIT_SHA
git checkout --detach "$rev"
sudo bash node/install-node.sh --readiness "$rev"
```

Clone the **complete repository**. The Node installer requires helper files under `scripts/`. Do not run a fresh installation over existing VPN certificates, user profiles, or a production OpenVPN server without a migration and backup plan.

### Installation Parameters

| Parameter | Description |
| --- | --- |
| Node display name | Friendly name, e.g., `Germany 1` |
| Location code | Country/location identifier (`DE`, `FI`, `TR`) |
| Agent API port | Management API; default `8091/TCP` |
| Shared secret | At least 32 bytes; default is 64 random hex characters |
| Master allowlist | Allowed Master IPs/CIDRs; loopback means local tunnel only |
| API bind/TLS | Bind IP and TLS mode; use `required` only after Master CA/pinning is configured |
| OpenVPN listen port | Actual Node listener; default `1194/UDP` |
| IP/Domain inside config | Host advertised in generated `.ovpn` profiles |
| Port inside config | Port advertised in generated `.ovpn` profiles |
| OpenVPN protocol | Client profile setting, normally `udp` |

The **advertised client endpoint** and **actual Node listener** may be different. For traffic entering through a tunnel or ingress gateway, use the appropriate ingress host and port in the client profiles.

### Connect the Node to the Master

The installer prints the **Agent URL**, **Control URL**, shared secret, and advertised profile endpoint.

1. Open **Nodes → Add Node** in the Master dashboard.
2. Provide the Node name, location code, and public IP.
3. Enter the **Agent URL** and installation-generated shared secret.
4. Check Node connectivity and verify the client traffic path.

| Service | Default port | Recommended access |
| --- | --- | --- |
| OpenVPN | `1194/UDP` | According to your client ingress design |
| Node Agent | `8091/TCP` | Master only |
| Node Control | `5024/TCP` | Master only |

Restrict administrative API ports with both `NODE_MASTER_ALLOWLIST` and the host/cloud firewall. Control mutations are POST-only. Use a secure tunnel or HTTPS with CA/pinning on public networks; see [MIGRATION.md](MIGRATION.md) for deployment order.

### Node Management

```bash
sudo Serena-node
```

The interactive menu provides service status, Agent port settings, shared secret and Master allowlist changes, advertised host/port configuration, OpenVPN listener updates, test-profile generation, and Node removal. **Node removal is destructive.**

Changes to the Agent port or shared secret must also be reflected in the Master dashboard.

### Diagnostics

```bash
sudo systemctl status irangate-node-agent irangate-node-control openvpn-server@server --no-pager
sudo journalctl -u irangate-node-agent -n 50 --no-pager
sudo ss -tulnp
```

When connectivity fails, check service status, firewall restrictions, and network reachability between the Master and Node.

### Backups and Existing Deployments

Node snapshot workflows support export and restore of relevant service state. Keep verified backups before restoration, removal, or network changes. See the [existing-server operations guide](../docs/EXISTING-SERVER-OPERATIONS.md).

---

<div align="center">
  <a href="../README.md">SURENA Home</a> · <a href="https://t.me/NET_SPOOF">Support @NET_SPOOF</a>
</div>

### EasyRSA compatibility and existing node upgrade (l2tp-dev)

Use a complete checkout of this branch. Fresh online installation uses `sudo bash node/install-node.sh`; offline installation on a host with required packages already installed uses `sudo bash node/install-node.sh --offline`. The offline mode refuses missing dependencies/runtime files rather than fetching them. Install the matching Ubuntu local APT package bundle first when needed.

Existing nodes: do **not** rerun the full installer or initialize the PKI. Follow [MIGRATION.md](MIGRATION.md): run `sudo python3 node/upgrade-pki-safe.py --master-allowlist <MASTER_CIDR>` for a read-only preflight, then the same command with `--apply`. Production UUID/final accounting activation additionally requires `--activate-accounting --restart-openvpn` in a maintenance window. The upgrade also updates Agent/Control security, installs the accounting hook/spool, and keeps rollback material under `/root/surena-node-upgrade-*`. Only incompatible/derived `.cnf` files are repaired, with original copies under `/opt/irangate-node-agent/easyrsa-config-safety/`. The compatibility check generates and verifies a certificate in a disposable independent CA; no test certificate is issued by the production CA. A custom OpenSSL configuration with external paths/includes requires manual review. An incomplete existing key/request is never deleted to make issuance appear successful.

For node replacement keep the original node ID, change only its endpoint and credentials as needed, and upgrade the destination before importing a node snapshot. Validation checks destination EasyRSA before mutation; apply and rollback normalize the restored `.cnf` using the destination runtime. Keep the existing CA and keys by restoring the node snapshot; an empty newly installed node necessarily has a different CA. Master update is required for the new immutable node-ID handler. The master and node upgrades are separate. Check the Agent journal for redacted PKI failure stage, exit code and diagnostic categories; raw private material is not returned by the Agent.

The verified full offline bundle also accepts `--node` for a fresh node installation without installing Master services. Use a matching Ubuntu bundle. During snapshot restore the destination's explicitly configured `NODE_OPENVPN_LISTEN_PORT` is preserved; download profiles again if the advertised host/port changes. The existing upgrade preflight and apply remain `node/upgrade-pki-safe.py`; an unchanged repeat skips service restarts. See `node/MIGRATION.md` for token rotation, allowlist, TLS/mTLS, POST-only Control, final-accounting spool/ack, and node replacement.
