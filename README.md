# Ledgerly

## Executive overview

Ledgerly is a private, multi-user income and expense tracker. It provides
transaction history, account and category summaries, recurring entries,
themes, and CSV/XLSX backup and restore. Each user's records are scoped to their
account. Email delivery requires an administrator-configured SMTP server.

Transactions can be edited individually, except generated recurring entries,
which are managed through their schedules. Schedules can be edited or completed,
and can run without an end date. Statistics include historical month, quarter,
six-month and year navigation, plus YTD, annual and monthly spending breakdowns.
The first registered user can manage other users and back up the database.

## Developer guide

### Requirements and startup

Install Python 3.10 or later. From the project directory in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:PORT = '8080'
python app.py
```

Open `http://127.0.0.1:8080`. Change `PORT` to use another port; the default
is `5000`. Set `HOST` to change the bind address. The Flask development server
is not intended for public production deployment; use a production WSGI
server behind HTTPS instead.

SQLite data and an automatically generated signing key are stored in the
`instance` directory. Back up both securely. For production, set a persistent,
unguessable `SECRET_KEY` environment variable and set `COOKIE_SECURE=1` when
serving over HTTPS. Passwords are stored as hashes; sessions expire after nine
days and are renewed on login. Logout invalidates the user's active sessions.

### Email configuration

Set `SMTP_HOST` and `SMTP_FROM` to enable email. Optional settings are
`SMTP_PORT` (default `587`), `SMTP_STARTTLS` (default `1`; set `0` to disable),
`SMTP_USER`, and `SMTP_PASSWORD`. Keep credentials outside source control.

For password recovery, also set `PUBLIC_BASE_URL` to the application's public
HTTPS origin (for example, `https://finance.example.com`, without a trailing
slash). HTTP is accepted only for localhost development. The login page accepts
the user ID, registered email or phone, and a case-insensitive partial name;
matching requests send a reset link to the registered email address. Existing
passwords cannot be emailed because only password hashes are stored. Links
expire after 30 minutes and become invalid after a password change or logout;
resetting a password signs out existing sessions. Recovery does not change blocked
or blacklisted status. Requests are limited to five per IP or user ID per 15
minutes; check server logs if SMTP delivery fails. Configure reverse-proxy rate
limiting as well, especially when all requests share a proxy IP.

### Data and reporting

The relational model stores users, transactions and recurring rules. The
reference spreadsheet's period, account, category, note, income/expense,
description, amount and currency correspond to transaction fields.
CSV and XLSX imports and exports use the 12-column layout in the reference
spreadsheet; older application backups are also accepted. Imports skip duplicates
within the file and against the selected user's existing transactions. Exports omit
duplicate rows without deleting stored transactions; identical genuine transactions
are indistinguishable and will also be omitted. Matching uses type, date, category,
numeric amount, currency, account, note and description. Full database backups are
not deduplicated. Categories from the spreadsheet are preserved, including
icons and custom category names. Subcategory and tag values are not supported and
are rejected rather than silently discarded. The reference EUR column is populated
for EUR transactions; for other currencies it is left blank because historical
converted values are not stored in the transaction record. Imports infer bounded
schedules from at least three matching,
consecutive daily, weekly, monthly or yearly entries; review and edit these
before extending them. Recurring entries are generated through the current date
when data is accessed, including missed historical occurrences. An omitted end
date continues until completion or an end date is set.

The transactions page can be searched and filtered by type, category, account and
date range. `GET /api/transactions` accepts the same optional filters as `q`,
`type`, `category`, `account`, `from` and `to` (inclusive ISO dates), alongside
`limit` and `offset`.

The first registered user is the administrator. The admin area provides
user data export, import and clearing, a complete database backup, and user
access controls. Database backups contain private data and password hashes and
must be stored securely. A database backup does not include the signing key.
The SQLite database backup requires a Python build with SQLite serialization
support (`sqlite3.Connection.serialize`, available in Python 3.11 and later).

In the admin area, select multiple users and export CSV or XLSX to download a
ZIP containing one transaction file per user. Extract the ZIP before importing:
select one or more CSV/XLSX files in the multi-user import control. Each filename
must be `<userid>_<YYYY-MM-DD>.csv` or `<userid>_<YYYY-MM-DD>.xlsx`; the date
is the export date, or the date assigned when preparing an import. User IDs in
filenames use URL percent-encoding for special characters (for example, `a/b`
becomes `a%2Fb`); preserve the exported filename when reimporting. Files are
matched to existing users by ID, and each file is imported independently: the
result lists imported and duplicate counts or an error for that file. A failed
file is rolled back without undoing other files. The existing per-user import
and export controls remain available. Imports retain the same validation,
duplicate detection and recurring-pattern inference described above. The upload
size limit applies to the whole request (10 MiB by default); split larger batches.
Exports contain private financial data, so protect the ZIP and extracted files.

Statistics and account totals include all currencies, converted into the
preferred currency using Frankfurter historical reference rates for each
transaction date (the latest available earlier rate on non-publication days).
Rates are cached in SQLite; an internet connection is needed for uncached rates.
If rates are unavailable, summaries report an error rather than omit entries.
Foreign-currency expenses are also displayed separately in their original currency.
Period reports only need rates for transactions inside the selected period.
Future-dated transactions do not appear in current summaries. Monthly averages
are year-to-date totals divided by the current month number; yearly averages
divide all historical totals by the number of calendar years represented,
including the current year.

### Production deployment on an Azure VM

This example uses one Ubuntu Server LTS VM, a persistent local SQLite database,
Gunicorn, Nginx and a domain with a public DNS record. Commands in this section
run on the Linux VM, not in Windows PowerShell. Replace `YOUR_DOMAIN`,
`YOUR_REPOSITORY_URL` and the SSH user and address with your own values.

1. In the Azure portal, create an Ubuntu Server LTS VM with SSH key authentication,
   a static public IP and persistent storage. Point an A record for your domain at
   the IP. In its network security group, allow inbound TCP 80 and 443 and restrict
   TCP 22 to trusted administrator IPs (or use Azure Bastion). Apply equivalent VM
   firewall rules. Do not expose Gunicorn's port 8000. Allow outbound HTTPS for
   historical exchange rates and the configured SMTP port if email is needed.
   See [Azure VM networking](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/nsg-quickstart-portal).
2. Connect with `ssh USER@VM_IP`. Install prerequisites and deploy the repository:

   ```bash
   sudo apt update
   sudo apt install -y python3 python3-venv python3-pip git nginx certbot python3-certbot-nginx
   sudo useradd --system --user-group --home-dir /opt/ledgerly --shell /usr/sbin/nologin ledgerly
   sudo git clone YOUR_REPOSITORY_URL /opt/ledgerly
   sudo chown -R ledgerly:ledgerly /opt/ledgerly
   sudo -u ledgerly python3 -m venv /opt/ledgerly/.venv
   sudo -u ledgerly /opt/ledgerly/.venv/bin/pip install -r /opt/ledgerly/requirements.txt gunicorn
   ```

   For an existing checkout, deploy its contents to `/opt/ledgerly` instead of
   cloning. Keep `/opt/ledgerly/instance` on persistent storage and writable by
   `ledgerly`; it contains `finance.sqlite3`. This example is for a single VM;
   do not share its SQLite file across independent hosts or network filesystems.
3. Create `/etc/ledgerly.env` as root, readable only by root, with a persistent
   random signing key and secure cookies. Generate a key with
   `python3 -c 'import secrets; print(secrets.token_hex(32))'` and insert it:

   ```ini
   SECRET_KEY=REPLACE_WITH_GENERATED_HEX_KEY
   COOKIE_SECURE=1
   PUBLIC_BASE_URL=https://YOUR_DOMAIN
   ```

   Set ownership and permissions with `sudo chown root:root /etc/ledgerly.env`
   and `sudo chmod 600 /etc/ledgerly.env`. Add the SMTP variables described above
   to this file if needed, using `NAME=value` lines without shell `export`.
   Never commit this file or rotate the key unintentionally: changing it signs
   out existing sessions. Secure cookies require HTTPS.
4. Create `/etc/systemd/system/ledgerly.service`:

   ```ini
   [Unit]
   Description=Ledgerly finance tracker
   After=network.target

   [Service]
   User=ledgerly
   Group=ledgerly
   WorkingDirectory=/opt/ledgerly
   EnvironmentFile=/etc/ledgerly.env
   ExecStart=/opt/ledgerly/.venv/bin/gunicorn --workers 2 --bind 127.0.0.1:8000 'app:create_app()'
   Restart=on-failure

   [Install]
   WantedBy=multi-user.target
   ```

   Enable and start it:

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now ledgerly
   sudo systemctl status ledgerly --no-pager
   ```

5. Create `/etc/nginx/sites-available/ledgerly`, replacing `YOUR_DOMAIN`:

   ```nginx
   server {
       listen 80;
       server_name YOUR_DOMAIN;
       client_max_body_size 10m;

       location / {
           proxy_pass http://127.0.0.1:8000;
           proxy_set_header Host $host;
           proxy_set_header X-Real-IP $remote_addr;
           proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
           proxy_set_header X-Forwarded-Proto $scheme;
       }
   }
   ```

   Enable the site, check the configuration, and obtain an HTTPS certificate.
   Certbot modifies the Nginx configuration and can configure HTTP-to-HTTPS
   redirection; DNS and inbound port 80 must already work.

   ```bash
   sudo ln -s /etc/nginx/sites-available/ledgerly /etc/nginx/sites-enabled/ledgerly
   sudo nginx -t
   sudo systemctl reload nginx
   sudo certbot --nginx -d YOUR_DOMAIN
   sudo certbot renew --dry-run
   ```

   Verify `https://YOUR_DOMAIN` in a browser and register the administrator account
   first. Registration is public, so restrict access at the network or proxy layer
   during initial setup if necessary. Check `sudo journalctl -u ledgerly -n 100 --no-pager`
   and Nginx logs if startup or requests fail.

For operations, keep the OS and dependencies patched, restrict SSH, protect secrets,
and monitor disk space and service logs. Schedule encrypted off-VM backups and test
restores: use the administrator database backup for a consistent SQLite snapshot,
and separately protect `/etc/ledgerly.env`. Restore a database with the service
stopped, correct ownership for `ledgerly`, and the original signing key if existing
sessions must remain valid. A VM disk backup alone should be application-consistent.
Before upgrades, back up the database, deploy the new code and dependencies, then
restart with `sudo systemctl restart ledgerly` and check its status and HTTPS access.
The built-in backup requires Python 3.11+ with SQLite serialization support.

### License

Free for personal and not-for-profit use only. See `LICENSE.txt`.