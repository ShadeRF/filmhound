"""Start the web server. HTTPS and reverse-proxy trust come from environment variables:

  TLS_CERT / TLS_KEY             serve HTTPS directly with this certificate (paths inside the container,
                                 e.g. /data/certs/cert.pem). Leave empty for plain HTTP.
  TRUSTED_PROXIES                which addresses may tell the app the original request was HTTPS
                                 (X-Forwarded-Proto) and who the visitor was (X-Forwarded-For).
                                 Defaults to private networks, which covers a reverse proxy or
                                 Tailscale on the same server. Use "*" to trust everyone, or a single
                                 address to lock it down.
"""
import os
import sys

import uvicorn

PORT = int(os.environ.get("PORT", "8788"))
PRIVATE = "127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,fc00::/7"


def tls():
    cert, key = os.environ.get("TLS_CERT", "").strip(), os.environ.get("TLS_KEY", "").strip()
    if not cert and not key:
        return {}
    missing = [p for p in (cert, key) if not p or not os.path.isfile(p)]
    if missing:
        sys.exit(f"HTTPS is set up but these files are missing: {', '.join(m or '(empty path)' for m in missing)}. "
                 "Check TLS_CERT and TLS_KEY, or clear both to use plain HTTP.")
    return {"ssl_certfile": cert, "ssl_keyfile": key}


def check_data_dir():
    """Stop with a clear message when the data folder can't be written, instead of a database error later."""
    d = os.environ.get("DATA_DIR", "/data")
    try:
        os.makedirs(d, exist_ok=True)
        probe = os.path.join(d, ".write-test")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
    except OSError as e:
        who = (f"user {os.getuid()}, group {os.getgid()}" if hasattr(os, "getuid") else "the current user")
        fix = (f" (for example `chown -R {os.getuid()}:{os.getgid()}` on the folder)" if hasattr(os, "getuid") else "")
        sys.exit(f"Can't write to the data folder {d}: {e.strerror or e}. The app is running as {who}. "
                 f"Give that user write access to the folder on the host{fix}, "
                 "or set PUID and PGID to a user that already has it.")


def main():
    check_data_dir()
    opts = tls()
    print(f"Serving on {'https' if opts else 'http'}://0.0.0.0:{PORT}", flush=True)
    uvicorn.run("app.main:app", host="0.0.0.0", port=PORT, proxy_headers=True,
                forwarded_allow_ips=os.environ.get("TRUSTED_PROXIES", "").strip() or PRIVATE, **opts)


if __name__ == "__main__":
    main()
