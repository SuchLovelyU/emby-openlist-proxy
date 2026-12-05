import os
import uvicorn

if __name__ == "__main__":
    level = os.getenv("LOG_LEVEL", "info").lower()
    if level not in {"debug", "info", "warning", "error", "critical"}:
        raise SystemExit("LOG_LEVEL 仅支持 debug/info/warning/error/critical；禁用可能记录凭证的 trace")
    uvicorn.run("app.main:app", host=os.getenv("APP_HOST", "0.0.0.0"), port=int(os.getenv("APP_PORT", "8080")),
                log_level=level, access_log=False,
                proxy_headers=False, timeout_graceful_shutdown=15,
                limit_concurrency=int(os.getenv("MAX_CONCURRENCY", "16")) * 2,
                backlog=64)
