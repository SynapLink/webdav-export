# WebDAV Export

A small Python utility for exporting a Yandex Disk account to a local folder.

The default path uses WebDAV, so it only needs your Yandex login and a WebDAV app password. There are no package dependencies; Python's standard library is enough.

## Quick Start

Copy the example config and fill in your credentials:

```powershell
Copy-Item .env.example .env
notepad .env
```

Minimum `.env`:

```text
YANDEX_DISK_METHOD=webdav
YANDEX_DISK_WEBDAV_USERNAME=your-yandex-login-or-email
YANDEX_DISK_WEBDAV_PASSWORD=your-webdav-app-password
YANDEX_DISK_WEBDAV_URL=https://webdav.yandex.com/
YANDEX_DISK_OUTPUT=yandex-disk-export
YANDEX_DISK_ROOT=/
```

Run the export:

```powershell
python .\export_yandex_disk.py
```

Preview the export without downloading files:

```powershell
python .\export_yandex_disk.py --dry-run
```

## WebDAV Password

Use an app password, not your normal Yandex account password.

1. Open <https://id.yandex.com/security>.
2. Go to "Access to your data" and open "App passwords".
3. Create a password for a WebDAV client for Yandex Disk.
4. Copy the password immediately. Yandex shows it only once.
5. Put it in `.env` as `YANDEX_DISK_WEBDAV_PASSWORD`.

Yandex notes that a new app password can take 2 to 3 hours to become active. If `https://webdav.yandex.com/` does not work for your account, try:

```text
YANDEX_DISK_WEBDAV_URL=https://webdav.yandex.ru/
```

## Output

Files are written to:

```text
<output>\files\
```

The run manifest is written to:

```text
<output>\manifest.jsonl
```

The manifest records the remote path, local path, size, modification metadata, and final status for each file or directory.

## Options

Common examples:

```powershell
python .\export_yandex_disk.py --verify-md5
python .\export_yandex_disk.py --overwrite
python .\export_yandex_disk.py --remote-root "/Documents"
python .\export_yandex_disk.py --output "C:\Backups\YandexDisk"
```

Supported `.env` keys:

```text
YANDEX_DISK_METHOD=webdav
YANDEX_DISK_WEBDAV_USERNAME=your-yandex-login-or-email
YANDEX_DISK_WEBDAV_PASSWORD=your-webdav-app-password
YANDEX_DISK_WEBDAV_URL=https://webdav.yandex.com/
YANDEX_DISK_OUTPUT=yandex-disk-export
YANDEX_DISK_ROOT=/
YANDEX_DISK_PAGE_SIZE=1000
YANDEX_DISK_TIMEOUT=60
YANDEX_DISK_RETRIES=5
YANDEX_DISK_VERIFY_MD5=false
YANDEX_DISK_DRY_RUN=false
YANDEX_DISK_OVERWRITE=false
YANDEX_DISK_NO_RESUME=false
YANDEX_DISK_QUIET=false
YANDEX_DISK_STOP_ON_ERROR=false
```

Command-line arguments override `.env` values. A custom env file can be passed with:

```powershell
python .\export_yandex_disk.py --env-file ".env.yandex"
```

## Notes

- Existing files are skipped when their size matches the remote file size.
- Interrupted downloads use `.part` files and resume by default.
- Windows-incompatible filename characters are replaced with `_`.
- Name collisions after cleanup get suffixes like `~1`.
- The script continues after individual file failures unless `--stop-on-error` is set.
- Trash and old versions are not exported unless they are restored first.

## REST Fallback

WebDAV is the default. REST API mode is still available when needed:

```text
YANDEX_DISK_METHOD=rest
YANDEX_DISK_TOKEN=your-oauth-token
YANDEX_DISK_ROOT=disk:/
```
