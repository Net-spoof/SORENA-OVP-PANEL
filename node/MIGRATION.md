# مهاجرت امنیت و حسابداری نهایی Node سورنا

این سند مسیر ارتقای Node موجود و Master متناظر را توضیح می‌دهد. نصب تازه همین تنظیمات را از نصاب می‌گیرد. هیچ توکن واقعی را در Git، تیکت یا لاگ عمومی قرار ندهید.

## خلاصه تغییرات

- `NODE_TOKEN` خالی، کوتاه‌تر از ۳۲ بایت یا دارای کاراکتر نامعتبر باعث **عدم شروع** Agent و Control می‌شود؛ هیچ مسیر fail-open وجود ندارد.
- مقایسه Bearer با digest و `hmac.compare_digest` انجام می‌شود.
- منبع Master با `NODE_MASTER_ALLOWLIST` محدود می‌شود. مقدار خالی یعنی فقط loopback؛ برای تونل loopback مقدار `127.0.0.1` و برای Master راه دور IP/CIDR دقیق آن را وارد کنید. `0.0.0.0/0` و `::/0` رد می‌شوند.
- `NODE_BIND_HOST` محل bind هر دو API است. IP خصوصی/تونل ترجیح دارد؛ `0.0.0.0` فقط همراه allowlist و فایروال میزبان/ابر قابل قبول است.
- عملیات تغییردهنده Control فقط `POST` هستند: `kick-session`، `deny-node-client`، `allow-node-client`، `block-client`، `block-client-if-present` و `unblock-client`. درخواست `GET` برای آن‌ها `405` می‌گیرد و هیچ تغییری نمی‌دهد.
- هر session OpenVPN یک UUID پایدار می‌گیرد. final هنگام disconnect در spool ماندگار Node ثبت می‌شود، Master آن را pull می‌کند و فقط پس از commit PostgreSQL ack می‌فرستد. حذف final از Node فقط پس از ack و ثبت receipt انجام می‌شود.
- HTTPS با `NODE_TLS_MODE=required` fail-closed است: نبودن cert/key، مجوز باز کلید، یا تنظیم ناقص mTLS مانع شروع سرویس می‌شود. Sync Master از CA، pin SHA-256 و client certificate پشتیبانی می‌کند.

## هشدار ترتیب استقرار

Callerهای Master در backend و enforcer برای mutationهای Control از `POST` استفاده می‌کنند. تنظیم TLS/pinning سمت backend/enforcer هنوز یکپارچه نشده است.

بنابراین پیش از استقرار production این Node:

1. Master و Node را با هم ارتقا دهید؛ Node جدید mutation با `GET` را با `405` رد می‌کند.
2. اگر `NODE_TLS_MODE=required` فعال می‌شود، backend و enforcer نیز باید همان CA/pin و در صورت mTLS همان client certificate را استفاده کنند. Sync به‌تنهایی کافی نیست.
3. تا تکمیل آن یکپارچه‌سازی، مسیر امن قابل استقرار فعلی شبکه خصوصی یا SSH tunnel + allowlist + فایروال + توکن قوی است. HTTP روی اینترنت عمومی توصیه نمی‌شود.

این محدودیت عمداً با نگه‌داشتن GET تغییردهنده یا TLS ناامن دور زده نشده است.

## تنظیمات Node

فایل `/etc/irangate-node-agent.env` باید `0600` باشد.

| متغیر | معنی |
| --- | --- |
| `NODE_TOKEN` | حداقل ۳۲ بایت، فقط `A-Za-z0-9._~:+/=-`؛ نصاب ۳۲ بایت تصادفی به صورت ۶۴ hex تولید می‌کند |
| `NODE_MASTER_ALLOWLIST` | IP/CIDRهای Master، جداشده با کاما؛ خالی یعنی loopback-only |
| `NODE_BIND_HOST` | IP bind مشترک Agent/Control |
| `NODE_AGENT_BIND_HOST` / `NODE_CONTROL_BIND_HOST` | override اختیاری هر سرویس |
| `NODE_TLS_MODE` | `off` یا `required` |
| `NODE_TLS_CERT_FILE` / `NODE_TLS_KEY_FILE` | الزامی در حالت required؛ کلید نباید group/world-writable یا world-readable باشد |
| `NODE_TLS_CLIENT_CA_FILE` | اختیاری؛ اگر تنظیم شود mTLS اجباری می‌شود |

Loopback همیشه برای تونل محلی مجاز است، اما توکن همچنان الزامی است. allowlist جای فایروال را نمی‌گیرد: پورت Agent و `5024/TCP` را در فایروال میزبان و ابر فقط از همان منابع باز کنید و از بقیه ببندید. نمونه برای هر CIDR مستر:

```bash
sudo ufw allow from <MASTER_CIDR> to any port 8091 proto tcp
sudo ufw allow from <MASTER_CIDR> to any port 5024 proto tcp
```

نصاب فایروال را خودکار بازنویسی نمی‌کند تا دسترسی اپراتور یا سیاست موجود سرور را خراب نکند.

## ارتقای Node موجود

ابتدا از checkout کامل همین نسخه، preflight خواندنی بگیرید. اگر توکن فعلی ضعیف است یا allowlist وجود ندارد، preflight عمداً متوقف می‌شود و چیزی را تغییر نمی‌دهد:

```bash
sudo python3 node/upgrade-pki-safe.py \
  --master-allowlist <MASTER_IP_OR_CIDR>
```

برای تونل loopback:

```bash
sudo python3 node/upgrade-pki-safe.py --allow-loopback-only
```

اگر توکن باید چرخانده شود، یا فایل root-only حاوی توکن هماهنگ‌شده بدهید:

```bash
sudo install -m 0600 /dev/null /root/node-token.new
# توکن جدید را فقط در همین فایل بنویسید و همان را در Master آماده کنید.
sudo python3 node/upgrade-pki-safe.py \
  --master-allowlist <MASTER_IP_OR_CIDR> \
  --token-file /root/node-token.new
```

یا تولید خودکار را انتخاب کنید؛ مقدار جدید فقط یک بار در خروجی ارتقا چاپ می‌شود و باید فوراً در Master ثبت شود:

```bash
sudo python3 node/upgrade-pki-safe.py \
  --master-allowlist <MASTER_IP_OR_CIDR> \
  --rotate-token
```

اعمال ارتقای API و نصب hook/spool بدون restart OpenVPN:

```bash
sudo python3 node/upgrade-pki-safe.py --apply \
  --master-allowlist <MASTER_IP_OR_CIDR>
```

در این حالت حسابداری UUID هنوز برای sessionهای جدید فعال نیست، چون `server.conf` تغییر نکرده است. فعال‌سازی production در پنجره نگهداری و با restart OpenVPN انجام می‌شود؛ sessionهای فعال قطع می‌شوند و پس از اتصال دوباره UUID می‌گیرند:

```bash
sudo python3 node/upgrade-pki-safe.py --apply \
  --master-allowlist <MASTER_IP_OR_CIDR> \
  --activate-accounting --restart-openvpn
```

اسکریپت hook سفارشی ناشناخته در `server.conf` را بازنویسی نمی‌کند. نسخه قبلی کد/env/config در `/root/surena-node-upgrade-*` با مجوز `0700` نگه داشته می‌شود و خطای ارتقا rollback خودکار دارد. خروجی `NODE_INSTALLATION_ID` را در رکورد Node در Master ثبت کنید تا جایگزینی اشتباه Node تشخیص داده شود.

## TLS و mTLS

نصاب تازه در حالت `required` یک گواهی self-signed با SAN برای localhost، IP عمومی و host اعلام‌شده می‌سازد و fingerprint را چاپ می‌کند. گواهی را از مسیر امن به Master منتقل کنید. برای Sync در `nodes.json` می‌توان این فیلدها را گذاشت:

```json
{
  "agent_url": "https://node.example:8091",
  "control_url": "https://node.example:5024",
  "installation_id": "<NODE_INSTALLATION_ID>",
  "tls_ca_file": "/etc/irangate/node-ca.pem",
  "tls_pin_sha256": "<SHA256_DER_FINGERPRINT_HEX>",
  "tls_client_cert_file": "/etc/irangate/master-client.crt",
  "tls_client_key_file": "/etc/irangate/master-client.key"
}
```

- اگر `tls_ca_file` باشد، زنجیره و hostname بررسی می‌شود.
- اگر فقط pin باشد، گواهی self-signed با fingerprint دقیق DER بررسی می‌شود؛ حالت insecure وجود ندارد.
- اگر هر دو باشند، هر دو بررسی انجام می‌شوند.
- برای mTLS، CA مشتری را در Node با `NODE_TLS_CLIENT_CA_FILE` تنظیم و cert/key مشتری را فقط روی Master نگه دارید.
- چرخش گواهی/pin باید هماهنگ انجام شود؛ pin قدیمی عمداً اتصال را رد می‌کند.

## حسابداری نهایی production

مسیرها:

- Node spool: `/var/lib/surena-node-accounting/{starts,finals,done,quarantine}`
- هویت نصب: `/var/lib/surena-node-accounting/installation-id`
- Master spool/state: `/opt/irangate/traffic/node_usage_state.json`
- snapshot مصرف tick: `/opt/irangate/traffic/node_current_stats.json`
- receiptهای commitشده برای ack: `/opt/irangate/traffic/node_final_ack_receipts.json`

جریان:

1. hook اتصال، پس از بررسی block/deny، UUID و start record را با fsync و atomic rename ثبت می‌کند. اگر spool در دسترس نباشد، اتصال رد می‌شود تا مصرف بدون هویت ساخته نشود.
2. Agent در `/usage` برای session فعال همان UUID را برمی‌گرداند. sessionهای پیش از فعال‌سازی hook تا reconnect با مسیر legacy شمرده می‌شوند.
3. hook قطع، final دقیق را با fsync و atomic rename در `finals/` می‌نویسد. قطعی sync یا restart سرویس آن را حذف نمی‌کند.
4. Sync، live و final را pull و در state ماندگار Master ادغام می‌کند. شمارنده‌ها watermark یکنواخت‌اند؛ regression شمارنده bytes قبلاً دیده‌شده را پاک نمی‌کند.
5. tick ردیف UUID را با source پایدار `node-uuid:<installation_id>@v7-<session_uuid>` در PostgreSQL ثبت می‌کند. تغییر `node_id` پیکربندی، همان installation/session را دوباره شارژ نمی‌کند.
6. فقط پس از `conn.commit()`، tick receipt ack را fsync می‌کند. Sync در اجرای بعدی receipt را به Node می‌فرستد؛ Node receipt خودش را fsync و سپس final را حذف می‌کند. replay ack idempotent است.
7. اگر OpenVPN/host ناگهان بمیرد و disconnect hook اجرا نشود، Sync پس از دو inventory کامل بدون session، آخرین watermark مشاهده‌شده را provisional final می‌کند. final دقیق بعدی فقط اختلاف افزایشی را اضافه می‌کند. bytes پس از آخرین نمونه و پیش از crash ناگهانی ذاتاً قابل بازیابی نیستند.
8. disconnect مبهم یا بدون start در `quarantine/` نگه داشته و در health/finals شمارش می‌شود؛ حدس زده و شارژ نمی‌شود. افزایش آن نیازمند بررسی عملیاتی است.

جایگزینی Node با همان `node_id` اما installation متفاوت، بدون ثبت صریح `installation_id` جدید یا `allow_installation_change: true` در Master رد می‌شود. این کار از ادغام اشتباه aggregate legacy و replay جلوگیری می‌کند.

## پایش و نگهداری

- `GET /health` روی Control و `GET /status`/`/capabilities` روی Agent وضعیت allowlist/TLS/accounting و installation ID را بدون secret نشان می‌دهند.
- `pending_finals` و `quarantined_disconnects` در health/finals باید پایش شوند. pending طولانی یعنی Master/tick/ack یا شبکه مشکل دارد؛ فایل‌ها را دستی حذف نکنید.
- receiptهای `done/` و start recordها برای replay نگه داشته می‌شوند. ظرفیت دیسک و inode spool باید alert داشته باشد؛ حذف دستی می‌تواند اثبات ack و جلوگیری از دوباره‌شماری را تضعیف کند.
- Snapshot فعلی Node هنوز spool حسابداری و installation ID را شامل نمی‌شود، چون مالکیت backup در این تغییر نبود. پیش از restore/replacement، spool را جداگانه و امن نگه دارید یا منتظر تکمیل backup باشید؛ در غیر این صورت finalهای ackنشده ممکن است از دست بروند و installation ID عوض شود.

## English summary

Node APIs now fail closed on empty/short tokens, enforce a Master IP allowlist (empty means loopback-only), support configurable bind and fail-closed HTTPS/mTLS, and accept Control mutations only via POST. OpenVPN sessions receive durable UUIDs; final counters are fsynced on the Node, pulled by Master sync, committed by the PostgreSQL tick, and acknowledged only after commit. Existing-node activation requires the explicit maintenance-window OpenVPN restart shown above. Backend/enforcer POST and TLS client updates are outside this branch and must land before production deployment of the POST-only/TLS-required Node.
