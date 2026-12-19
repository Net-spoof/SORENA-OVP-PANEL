# SURENA — Existing Server Operations / مدیریت سرور موجود

[فارسی](#فارسی--مشاهده-تنظیمات-و-بهروزرسانی) · [English](#english--existing-deployment) · [@NET_SPOOF](https://t.me/NET_SPOOF)

<div dir="rtl" align="right">

## فارسی — مشاهده تنظیمات و به‌روزرسانی

### تشخیص اینکه سرور Master است یا Node

روی سرور فعلی **فقط برای مشاهده**:

<div dir="ltr" align="left">

```bash
echo "OS:"; . /etc/os-release; echo "$PRETTY_NAME"
for s in irangate-webpanel openvpn@server postgresql irangate-node-agent irangate-node-control openvpn-server@server; do
  printf '%-25s %s\n' "$s" "$(systemctl is-active "$s" 2>/dev/null || true)"
done
for f in /etc/irangate/webpanel.env /etc/irangate-node-agent.env; do
  if [ -s "$f" ]; then echo "FOUND: $f"; fi
done
```

</div>

اگر `irangate-webpanel` فعال است، معمولاً پنل Master روی آن سرور اجرا می‌شود. اگر `irangate-node-agent` فعال است، Node روی همان سرور نصب شده است. ممکن است هر دو نقش وجود داشته باشند.

### پنل Master — منوی مشاهده و تغییر

<div dir="ltr" align="left">

```bash
sudo surena-panel
```

</div>

منوی پنل از جمله این گزینه‌ها را دارد: 1 نمایش اطلاعات، 2 تغییر پورت پنل، 3 تغییر دامنه، 4 مسیر پنل، 5 دامنه سابسکریپشن، 6 پورت سابسکریپشن، 8 پورت OpenVPN، 9 آدرس عمومی، 10 وضعیت سرویس‌ها، 12 لاگ، 14 بکاپ. گزینه 13 روی مسترهای دارای دفتر نسخه `/opt/surena-releases/CURRENT` از مسیر ارتقای امن و کامیت دقیق شاخه `perf/pg-accounting-scale` استفاده می‌کند. دستور `sudo surena-panel --check-update` فقط نسخه را بررسی می‌کند. اگر پروب خارجی WireGuard در `/etc/irangate/update-wg-probe` نصب باشد، قبل و بعد از ارتقا اجرا می‌شود؛ در غیر این صورت ارتقا با بررسی اجباری دیتابیس، تایمر حسابداری، تمام اینترفیس‌های کرنل و سلامت پنل انجام می‌شود و اتصال WireGuard پس از نصب بازیابی خواهد شد. این حالت، آزمون اتصال خارجی یا تأیید آمادگی عملیاتی را جایگزین نمی‌کند. نصب‌های قدیمی ابتدا به مهاجرت کنترل‌شده نیاز دارند.

برای نصب آزمایشی کاندید PR #36 روی مستر مدیریت‌شده، اسکریپت منو را از همان کامیت مشخص بگیرید. مقدار `COMMIT_SHA` را با شناسهٔ کامل کامیتی جایگزین کنید که گزینهٔ `--update-readiness` را دارد.

<div dir="ltr" align="left">

```bash
sudo bash -c '
set -euo pipefail
rev="$1"
tmp="$(mktemp)"
cleanup() { rm -f -- "$tmp"; }
trap cleanup EXIT
curl -fsSL --proto "=https" --proto-redir "=https" --retry 2 --connect-timeout 15 --max-time 120 \
  "https://raw.githubusercontent.com/Net-spoof/SORENA-OVP-PANEL/$rev/scripts/ovp-panel" -o "$tmp"
bash -n "$tmp"
bash "$tmp" --update-readiness "$rev"
' bash COMMIT_SHA
```

</div>

این مسیر کامیت را با شاخهٔ `fix/production-readiness-20261216` و نسخهٔ نصب‌شده مقایسه می‌کند. پس از تأیید اپراتور، ارتقا بررسی سلامت و بکاپ رمزنگاری‌شده را اجرا می‌کند و در صورت شکست پس از تغییر کد، Rollback را آغاز می‌کند. بعد از موفقیت ارتقا، گزینهٔ ۱۳ همان شاخه را برای این نصب دنبال می‌کند. وضعیت آمادگی این کاندید برای Production در گزارش PR ثبت شده است. [گزارش پیشرفت](PRODUCTION-READINESS-PR36.md)

### ارتقای Master و Nodeها به کاندید PR #37

> **بله، همهٔ Nodeها هم باید در همان پنجرهٔ نگهداری ارتقا پیدا کنند.** Master جدید برای عملیات کنترلی Node فقط `POST` می‌فرستد و Node جدید درخواست تغییردهنده با `GET` را رد می‌کند؛ حسابداری نهایی UUID، توکن قوی و allowlist هم روی Node فعال می‌شود. تا وقتی هر دو طرف ارتقا پیدا نکرده‌اند، قطع/مسدودسازی روی Node ممکن است pending بماند. قبل از شروع از پنل بکاپ رمزنگاری‌شده بگیرید و روی هر Node ابتدا preflight بخش Node را اجرا کنید. این کاندید هنوز تست staging زندهٔ Master+Node را نگذرانده است.

روی **Master مدیریت‌شده**، این دستور آخرین کامیت شاخهٔ PR #37 را دقیق resolve و همان کامیت را نصب می‌کند؛ هنگام اجرا شناسهٔ کامل کامیت نمایش داده می‌شود و تأیید می‌خواهد:

<div dir="ltr" align="left">

```bash
sudo bash -c '
set -euo pipefail
rev="$(git ls-remote --exit-code https://github.com/Net-spoof/SORENA-OVP-PANEL.git refs/heads/fix/production-blockers-20261218 | awk "{print \$1}")"
[[ "$rev" =~ ^[0-9a-f]{40}$ ]]
echo "PR #37 commit: $rev"
tmp="$(mktemp)"
trap "rm -f -- \"$tmp\"" EXIT
curl -fsSL --proto "=https" --proto-redir "=https" --retry 2 --connect-timeout 15 --max-time 120 \
  "https://raw.githubusercontent.com/Net-spoof/SORENA-OVP-PANEL/$rev/scripts/ovp-panel" -o "$tmp"
bash -n "$tmp"
bash "$tmp" --update-production-blockers "$rev"
'
```

</div>

بلافاصله بعد از Master، روی **هر Node** همان شاخه را بگیرید. `<MASTER_IP_OR_CIDR>` را با IP یا CIDR دقیق Master جایگزین کنید. دستور اول فقط preflight خواندنی است؛ دستور دوم ارتقا را اعمال، حسابداری نهایی را فعال و OpenVPN نود را restart می‌کند، پس اتصال‌های فعال آن Node قطع و با اتصال دوباره UUID می‌گیرند:

<div dir="ltr" align="left">

```bash
sudo apt-get update && sudo apt-get install -y git ca-certificates python3
rm -rf /root/SORENA-OVP-PANEL-update
git clone --branch fix/production-blockers-20261218 --single-branch \
  https://github.com/Net-spoof/SORENA-OVP-PANEL.git /root/SORENA-OVP-PANEL-update
cd /root/SORENA-OVP-PANEL-update
sudo python3 node/upgrade-pki-safe.py --master-allowlist <MASTER_IP_OR_CIDR>
sudo python3 node/upgrade-pki-safe.py --apply \
  --master-allowlist <MASTER_IP_OR_CIDR> \
  --activate-accounting --restart-openvpn
```

</div>

اگر preflight به‌خاطر توکن ضعیف متوقف شد، طبق [راهنمای مهاجرت Node](../node/MIGRATION.md) توکن را بچرخانید و همان توکن جدید را فوراً در رکورد Node در Master ثبت کنید. برای تونل loopback به‌جای `--master-allowlist ...` از `--allow-loopback-only` استفاده کنید. بعد از ارتقای همهٔ Nodeها، سلامت Agent/Control، ثبت `NODE_INSTALLATION_ID` در Master، مصرف و قطع یک کاربر تست را بررسی کنید.

نمایش تنظیمات عمومی بدون افشای رمزهای ادمین.

<div dir="ltr" align="left">

```bash
sudo awk -F= '/^(WEBPANEL_PORT|PANEL_DOMAIN|WEBPANEL_BASEPATH|SUBSCRIPTION_PORT|SUBSCRIPTION_PUBLIC_HOST|SUBSCRIPTION_SCHEME)=/ {print}' /etc/irangate/webpanel.env
sudo systemctl status irangate-webpanel --no-pager
sudo journalctl -u irangate-webpanel -n 40 --no-pager
```

</div>

تنظیمات محرمانه `JWT_SECRET`، رمز ادمین، DB DSN و توکن‌ها را در چت یا لاگ عمومی ارسال نکنید.

### Node — مدیریت تنظیمات

<div dir="ltr" align="left">

```bash
sudo Serena-node
```

</div>

برای نود نصب‌شده، منوی مدیریت را با `sudo Serena-node` باز کنید. اگر این دستور روی نصب موجود در دسترس نبود، از اسکریپت `node/install-manager-aliases.sh` موجود در مخزن، برای فعال‌سازی امن فرمان مدیریت استفاده کنید؛ نصب کامل نود را روی سرور فعال تکرار نکنید.

گزینه‌های Node: 1 وضعیت، 2 پورت Agent، 3 تغییر توکن مشترک، 4 آدرس کانفیگ کاربران، 5 پورت کانفیگ کاربران، 6 پورت واقعی OpenVPN نود، 7 کانفیگ تست و 8 **حذف نود**. گزینه 8 مخرب است.

نمایش امن بدون توکن:

<div dir="ltr" align="left">

```bash
sudo awk -F= '/^(NODE_NAME|NODE_LOCATION|NODE_AGENT_PORT|NODE_PUBLIC_HOST|NODE_OVPN_PORT|NODE_OVPN_PROTO|NODE_OPENVPN_LISTEN_PORT)=/ {print}' /etc/irangate-node-agent.env
sudo systemctl is-active irangate-node-agent irangate-node-control openvpn-server@server
```

</div>

تغییر Agent port یا shared token باید در **Master → Nodes** نیز ثبت شود. پورت Agent به‌صورت پیش‌فرض 8091/TCP و Control 5024/TCP است؛ دسترسی این پورت‌های مدیریتی را به IP مستر محدود کنید.

### به‌روزرسانی سرور موجود — بدون حذف کاربران

**نصاب آفلاین Master `SURENA-offline-*.run` فقط برای نصب تازه است. آن را روی پنل موجود اجرا نکنید.** همچنین `--resume` یک ابزار ارتقا نیست.

اگر فقط می‌خواهید **لوگو، صفحه ورود، منوی مدیریتی و ترجمه‌های SURENA** به‌روزرسانی شوند، روی دستگاهی که دسترسی GitHub دارد سورس تازه را دریافت کرده و یک آرشیو UI بسازید:

<div dir="ltr" align="left">

```bash
git clone --branch l2tp-dev --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git surena-ui-src
tar -czf surena-ui-update.tar.gz -C surena-ui-src webpanel/frontend scripts/ovp-panel
scp surena-ui-update.tar.gz root@YOUR_SERVER_IP:/root/
```

</div>

روی سرور **Master موجود**، ابتدا مسیرهای نصب را بررسی کنید:

<div dir="ltr" align="left">

```bash
test -d /opt/irangate/webpanel/frontend
test -f /usr/local/bin/ovp-panel
```

</div>

در صورت تطبیق مسیرها، UI-only upgrade را با بکاپ اجرا کنید (بدون آپدیت Go/backend، دیتابیس، OpenVPN یا Node):

<div dir="ltr" align="left">

```bash
sudo bash <<'BASH'
set -Eeuo pipefail
umask 077
STAGE="$(mktemp -d)"
BACK="/root/surena-ui-rollback-$(date +%Y%m%d-%H%M%S)"
FRONT="/opt/irangate/webpanel/frontend"
mkdir -p "$BACK"
tar -xzf /root/surena-ui-update.tar.gz -C "$STAGE"
test -s "$STAGE/webpanel/frontend/logo/surena.webp"
test -f "$STAGE/webpanel/frontend/index.html"
bash -n "$STAGE/scripts/ovp-panel"
test -d "$FRONT"
cp -a "$FRONT" "$BACK/frontend"
cp -a /usr/local/bin/ovp-panel "$BACK/ovp-panel"
cp -a "$STAGE/webpanel/frontend/." "$FRONT/"
install -m 0755 "$STAGE/scripts/ovp-panel" /usr/local/bin/ovp-panel
ln -sfn /usr/local/bin/ovp-panel /usr/local/bin/surena-panel
rm -rf "$STAGE"
printf 'SURENA UI updated; rollback: %s\n' "$BACK"
BASH
```

</div>

این دستور سرویس‌ها را ری‌استارت نمی‌کند؛ صفحه مرورگر را با Hard Refresh باز کنید. **برای ارتقای هسته اجرایی و دیتابیس/نود روی سرور فعال، ابتدا نسخه فعلی، نوع نصب، بکاپ و تغییرات سفارشی را بررسی کنید.** این کار نیازمند برنامه ارتقا و Rollback مستقل است.

### اصلاح عنوان بکاپ‌های تلگرام به SURENA

برای مستر نصب‌شده‌ای که عنوان ارسال بکاپ آن هنوز صحیح نیست، می‌توانید **فقط فرستنده پیام Telegram و باینری پنل** را به‌روزرسانی کنید. اسکریپت از سورس واقعی نصب‌شده روی همان سرور استفاده می‌کند، بکاپ اجرایی و سورس می‌گیرد، پیش از جایگزینی تست و کامپایل انجام می‌دهد و در صورت شکست بررسی سلامت، Rollback می‌کند. به کاربران، دیتابیس و فایل‌های بکاپ دست نمی‌زند.

<div dir="ltr" align="left">

```bash
curl -fsSLo /root/surena-telegram-backup-fix.sh \
  https://raw.githubusercontent.com/Net-spoof/SORENA-OVP-PANEL/l2tp-dev/scripts/repair-surena-telegram-backup-branding.sh
bash -n /root/surena-telegram-backup-fix.sh
sudo bash /root/surena-telegram-backup-fix.sh
```

</div>

**پیش‌نیاز:** وجود Go سازگار، سورس Backend نصب‌شده و امکان دریافت وابستگی‌های لازم برای Build. در صورت نبود سورس یا ناموفق‌بودن تست/کامپایل، اسکریپت به باینری فعال دست نمی‌زند. عنوان جدید از **بکاپ بعدی** ظاهر می‌شود و فایل‌های قبلی تلگرام تغییر نمی‌کنند.

</div>

## English — Existing Deployment

**Identify the deployment:** check the systemd services `irangate-webpanel` (Master) and `irangate-node-agent` (Node).

**Master configuration:** `sudo surena-panel`. Use the manager for panel port/domain/subscription/OpenVPN edits; inspect non-secret fields in `/etc/irangate/webpanel.env`. Avoid displaying JWT secrets, database connection strings and passwords.

**Node configuration:** `sudo Serena-node`. It can show status and edit the Agent port, shared token, advertised client host/port and OpenVPN listen port. Check non-secret fields in `/etc/irangate-node-agent.env`. After changing the Agent port or token, update the pairing settings under **Master → Nodes**.

**Existing-install upgrades:** Fresh offline `.run` installers and the Node installer are **not in-place update mechanisms**. For a branding-only change, the preceding Persian section includes a backed-up, static-files-and-menu-only workflow. Do not update backend binaries, PKI, OpenVPN, IKEv2, databases or production nodes without inspecting current deployment state and preparing a tested rollback.

**Telegram backup branding on an existing Master:** For a targeted caption-only update, use [`scripts/repair-surena-telegram-backup-branding.sh`](../scripts/repair-surena-telegram-backup-branding.sh). It patches the locally deployed sender, compiles the installed source tree, verifies panel health, and rolls back if the new backend fails. Requires a suitable Go toolchain; previous Telegram messages and archive formats remain unchanged.

**Telegram support:** [@NET_SPOOF](https://t.me/NET_SPOOF)
